import hashlib
import hmac
import ipaddress
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, g, current_app, abort, jsonify
from app.extensions import db, limiter, csrf
from app.services import supabase_service as sb, auth_service, recovery_service
from app.services import account_service
from app.services.account_service import auto_approve_if_due, approve_account, send_verification_email
from app.services.audit_service import audit
from app.services.mail_service import send_mail
from app.services.notification_service import notify
from app.utils import (normalize_username, valid_username, valid_email, password_problems, new_token, hash_token,
                       iso, utcnow, parse_dt, hours_from_now, clean_text, clean_school_name, normalize_school_name)

bp = Blueprint("auth", __name__)

GENERIC_LOGIN_ERROR = "Invalid username/email or password"
SCHOOL_NOT_LISTED = "My school isn't listed"


def _login_identifier_key():
    identifier = (request.form.get("identifier") or request.form.get("username") or "").strip().lower()
    return identifier or (request.remote_addr or "unknown")


def _claim_school_submission_slot():
    address = request.remote_addr or "unknown"
    secret = current_app.config["SECRET_KEY"].encode()
    ip_hash = hmac.new(secret, address.encode(), hashlib.sha256).hexdigest()
    result = db().rpc("cirq_claim_school_submission_slot", {
        "p_ip_hash": ip_hash,
        "p_limit": current_app.config["NEW_SCHOOL_SUBMISSIONS_PER_IP_PER_DAY"],
    }).execute().data
    return result is True or result == [True]


def _registration_school(choice, submitted_name, schools):
    if choice == SCHOOL_NOT_LISTED:
        name = clean_school_name(submitted_name)
        if not name:
            return None, None, None, None, "Enter a school name using 3–100 letters, numbers, spaces or basic punctuation."
        normalized = normalize_school_name(name)
        existing = next((school for school in schools
                         if normalize_school_name(school["name"]) == normalized), None)
        if existing:
            return existing, None, None, None, None
        pending = sb.get("school_submissions", normalized_name=normalized, status="pending")
        return None, name, normalized, pending, None

    normalized = normalize_school_name(choice)
    existing = next((school for school in schools
                     if normalize_school_name(school["name"]) == normalized), None)
    if existing:
        return existing, None, None, None, None
    return None, None, None, None, "Choose a listed school or select “My school isn't listed”."


def _auto_approval_blocked(email):
    domain = email.rsplit("@", 1)[-1].lower()
    blocked_domains = current_app.config["AUTO_APPROVAL_BLOCKED_EMAIL_DOMAINS"]
    if any(domain == item or domain.endswith("." + item) for item in blocked_domains):
        return True

    address = request.remote_addr
    if not address:
        return bool(current_app.config["AUTO_APPROVAL_BLOCKED_IPS"])
    try:
        parsed_address = ipaddress.ip_address(address)
        networks = [ipaddress.ip_network(item, strict=False)
                    for item in current_app.config["AUTO_APPROVAL_BLOCKED_IPS"]]
    except ValueError:
        current_app.logger.error("invalid IP address or AUTO_APPROVAL_BLOCKED_IPS configuration; disabling automatic approval")
        return True
    return any(parsed_address in network for network in networks)


def _safe_next(target):
    return target if target and target.startswith("/") and not target.startswith("//") else None


def _start_session(profile, remember):
    session.clear()
    session["uid"] = profile["id"]
    session["epoch"] = profile.get("session_epoch", 0)
    session.permanent = bool(remember)
    current_app.permanent_session_lifetime = __import__("datetime").timedelta(days=current_app.config["REMEMBER_DAYS"])


@bp.get("/")
def landing():
    if g.user:
        return redirect(url_for("feed.home"))
    return render_template("auth/landing.html")


@bp.route("/register", methods=["GET", "POST"])
@limiter.limit("8 per hour", methods=["POST"])
def register():
    if g.user:
        return redirect(url_for("feed.home"))
    flag = sb.get("feature_flags", key="registrations_open")
    if flag and not flag["enabled"]:
        return render_template("auth/closed.html")
    schools = sb.select("schools", order="name", desc=False)
    form = {}
    if request.method == "POST":
        f = request.form
        form = {k: f.get(k, "") for k in ("username", "display_name", "email", "school_choice", "submitted_school_name")}
        raw_username = (f.get("username") or "").strip()
        username = normalize_username(raw_username)
        email = (f.get("email") or "").strip().lower()
        display = clean_text(f.get("display_name"), 40)
        school, submitted_school, normalized_school, school_submission, school_error = _registration_school(
            f.get("school_choice", ""), f.get("submitted_school_name", ""), schools)
        pw, pw2 = f.get("password", ""), f.get("password2", "")
        errors = []
        if "@" in raw_username or not valid_username(username):
            errors.append("Username: 3-24 characters; letters, numbers, dots or underscores only (no @).")
        elif sb.get("profiles", "id", username=username):
            errors.append("That username is taken.")
        if len(display) < 2:
            errors.append("Enter your name (at least 2 characters).")
        if not valid_email(email):
            errors.append("Enter a valid email address.")
        if school_error:
            errors.append(school_error)
        errors += password_problems(pw)
        if pw != pw2:
            errors.append("Passwords don't match.")
        if not f.get("terms"):
            errors.append("Please accept the Community Guidelines and Privacy Notice.")
        if not f.get("age_ok"):
            errors.append("CIRQ is for students aged 13 and over.")
        is_new_school_submission = bool(submitted_school and not school_submission)
        if not errors and is_new_school_submission and not _claim_school_submission_slot():
            flash("Too many new school suggestions from this connection today. Try again tomorrow.", "error")
            return render_template("auth/register.html", schools=schools, form=form), 429
        if not errors:
            try:
                uid = auth_service.create_auth_user(email, pw)
            except Exception:
                errors.append("We couldn't create an account with those details. If you already have one, log in instead.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("auth/register.html", schools=schools, form=form), 400
        profile_values = {
            "id": uid, "username": username, "display_name": display,
            "school_id": school["id"] if school else None,
            "school_verified": bool(school),
            "submitted_school_name": submitted_school,
            "auto_approval_blocked": _auto_approval_blocked(email),
            "account_status": "pending", "terms_accepted_at": iso(),
        }
        try:
            sb.insert("profiles", profile_values)
            if submitted_school:
                if not school_submission:
                    try:
                        school_submission = sb.insert("school_submissions", {
                            "name": submitted_school,
                            "normalized_name": normalized_school,
                            "submitted_by": uid,
                            "status": "pending",
                        })
                    except Exception as exc:
                        if getattr(exc, "code", None) != "23505":
                            raise
                        school_submission = sb.get("school_submissions", normalized_name=normalized_school, status="pending")
                        if not school_submission:
                            raise
                sb.update("profiles", {"school_submission_id": school_submission["id"]}, id=uid)
            recovery_service.issue(uid)
        except Exception:
            sb.delete("profiles", id=uid)
            auth_service.delete_auth_user(uid)
            raise
        verification_sent = send_verification_email(uid, email)
        profile = sb.get("profiles", id=uid)
        instant = account_service.approve_on_signup(profile)
        if instant:
            profile = sb.get("profiles", id=uid)
        _start_session(profile, False)
        session["email_verification_sent"] = bool(verification_sent)
        session["recovery_first_view"] = True            # the next page shows the new recovery code without asking for the password
        if instant:
            flash("Welcome to CIRQ! Your account is ready. Verify your email when you can so you can recover your account.", "success")
        else:
            flash("Account created! Verify your email to enable automatic approval after five minutes. An administrator may approve it sooner.", "success")
        return redirect(url_for("auth.recovery_code"))
    return render_template("auth/register.html", schools=schools, form=form)


@bp.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute; 20 per hour", methods=["POST"])
@limiter.limit("5 per minute; 20 per hour", key_func=_login_identifier_key, methods=["POST"])
def login():
    if g.user:
        return redirect(url_for("feed.home"))
    if request.method == "POST":
        identifier = (request.form.get("identifier") or request.form.get("username") or "").strip()
        password = request.form.get("password", "")
        profile = auth_service.profile_by_identifier(identifier)
        email = identifier.lower() if "@" in identifier else (auth_service.email_for(profile["id"]) if profile else None)
        authenticated_id = auth_service.authenticate_email(email, password)
        if not profile or authenticated_id != profile["id"]:
            flash(GENERIC_LOGIN_ERROR, "error")
            return render_template("auth/login.html", identifier=identifier), 401
        if profile["account_status"] == "suspended":
            flash("This account is suspended. Contact your school coordinator or CIRQ support.", "error")
            return render_template("auth/login.html", identifier=identifier), 403
        if profile["account_status"] == "rejected":
            flash("This account wasn't approved. Contact your school coordinator or CIRQ support.", "error")
            return render_template("auth/login.html", identifier=identifier), 403
        _start_session(profile, request.form.get("remember"))
        dest = _safe_next(request.args.get("next"))
        return redirect(dest or (url_for("feed.home") if profile["account_status"] == "approved" else url_for("auth.pending")))
    return render_template("auth/login.html", identifier="")


@bp.post("/logout")
def logout():
    if g.get("user"):       # the page sends this device's push address, so its pop-ups stop for this account
        from app.services import push_service
        push_service.remove_subscription(g.user["id"], request.form.get("push_endpoint"))
    session.clear()
    flash("You've been logged out.", "info")
    return redirect(url_for("auth.landing"))


@bp.get("/pending")
def pending():
    if not g.user:
        return redirect(url_for("auth.login"))
    if g.user["account_status"] == "approved":
        return redirect(url_for("feed.home"))
    created = parse_dt(g.user.get("created_at"))
    deadline = created.timestamp() + current_app.config["AUTO_APPROVE_AFTER_MINUTES"] * 60 if created else utcnow().timestamp()
    remaining = max(0, int(deadline - utcnow().timestamp()))
    return render_template("auth/pending.html",
                           email_verified=bool(g.user.get("email_verified_at")),
                           verification_sent=session.get("email_verification_sent"),
                           auto_approve_minutes=current_app.config["AUTO_APPROVE_AFTER_MINUTES"],
                           seconds_remaining=remaining)


@bp.get("/api/auth/approval-status")
@limiter.limit("15 per minute", key_func=lambda: g.user["id"] if g.get("user") else (request.remote_addr or "unknown"))
def approval_status():
    if not g.user:
        return jsonify(error="Please log in to continue."), 401
    profile = sb.get("profiles", id=g.user["id"])
    if not profile:
        session.clear()
        return jsonify(error="Please log in to continue."), 401
    if profile["account_status"] == "pending":
        auto_approve_if_due(profile)
        profile = sb.get("profiles", id=profile["id"])

    status = profile["account_status"]
    created = parse_dt(profile.get("created_at"))
    deadline = created.timestamp() + current_app.config["AUTO_APPROVE_AFTER_MINUTES"] * 60 if created else None
    remaining = max(0, int(deadline - utcnow().timestamp())) if deadline else 0
    if status == "approved" and not session.get("approval_welcome_shown"):
        flash("Welcome to CIRQ! Your account is ready.", "success")
        session["approval_welcome_shown"] = True
    return jsonify(
        status=status,
        status_note=profile.get("status_note"),
        email_verified=bool(profile.get("email_verified_at")),
        auto_approval_blocked=bool(profile.get("auto_approval_blocked")),
        seconds_remaining=remaining,
    )


@bp.get("/verify-email/<token>")
def verify_email(token):
    row = sb.get("email_verifications", token_hash=hash_token(token))
    exp = parse_dt(row["expires_at"]) if row else None
    if not row or row.get("used_at") or not exp or exp < utcnow():
        flash("That verification link is invalid or has expired.", "error")
        return redirect(url_for("auth.landing"))
    sb.update("email_verifications", {"used_at": iso()}, id=row["id"])
    sb.update("profiles", {"email_verified_at": iso()}, id=row["user_id"])
    flash("Email verified. Thank you!", "success")
    if session.get("uid") == row["user_id"]:
        profile = sb.get("profiles", id=row["user_id"])
        if profile and profile["account_status"] == "pending":
            return redirect(url_for("auth.pending"))
        if profile and profile["account_status"] == "approved":
            return redirect(url_for("feed.home"))
    return redirect(url_for("auth.login"))


# ---------------------------------------------------------------- password recovery (admin-approved)
@bp.route("/recover", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
@limiter.limit("10 per hour", key_func=_login_identifier_key, methods=["POST"])
def recover():
    """Forgot your password? Username (or email) + your recovery code + a new password. No admin needed."""
    if g.user:
        return redirect(url_for("profiles.settings"))
    if request.method == "POST":
        f = request.form
        identifier, code = (f.get("identifier") or "").strip(), f.get("code", "")
        pw, pw2 = f.get("password", ""), f.get("password2", "")
        errors = password_problems(pw) + (["Passwords don't match."] if pw != pw2 else [])
        if errors:                                    # checked first so a typo in the new password never counts as a wrong code
            for e in errors:
                flash(e, "error")
            return render_template("auth/recover.html", identifier=identifier, code=code), 400
        profile = auth_service.profile_by_identifier(identifier)
        if profile and profile["account_status"] not in ("approved", "pending"):
            profile = None                            # suspended / rejected accounts go through support, never this page
        result = recovery_service.check(profile, code)
        if result == "locked":
            flash(f"Too many wrong codes. Recovery is paused for {current_app.config['RECOVERY_LOCK_MINUTES']} minutes. "
                  "You can also ask an administrator to review your account from the Forgot password page.", "error")
            return render_template("auth/recover.html", identifier=identifier, code=""), 429
        if result != "ok":
            flash("That username (or email) and recovery code don't match. Check the code and try again.", "error")
            return render_template("auth/recover.html", identifier=identifier, code=""), 401
        old_email = auth_service.email_for(profile["id"])
        auth_service.set_password(profile["id"], pw)
        sb.update("profiles", {"session_epoch": profile.get("session_epoch", 0) + 1}, id=profile["id"])    # signs out every device
        new_code = recovery_service.issue(profile["id"])                                                    # single-use: a fresh code replaces it
        sb.update("recovery_codes", {"last_used_at": iso()}, user_id=profile["id"])
        audit(profile["id"], "password_reset_with_recovery_code", "profile", profile["id"])
        notify(profile["id"], "account", body="Your password was reset with your recovery code, and a new recovery code was created. "
                                               "If this wasn't you, contact CIRQ support.", dedupe=False)
        if old_email:
            send_mail(old_email, "Your CIRQ password was changed",
                      "Your CIRQ password was just reset using your recovery code. If this wasn't you, contact your school coordinator or CIRQ support right away.")
        session.clear()
        return render_template("auth/recovered.html", code=new_code)
    return render_template("auth/recover.html", identifier="", code="")


@bp.route("/recovery-code", methods=["GET", "POST"])
@limiter.limit("15 per hour", methods=["POST"])
def recovery_code():
    """Your own recovery code. Shown straight after sign-up; afterwards it is revealed (or renewed) only after re-entering your password."""
    if not g.user:
        return redirect(url_for("auth.login", next=url_for("auth.recovery_code")))
    uid = g.user["id"]
    has = recovery_service.has_code(uid)
    code, renewed = None, False
    if request.method == "POST":
        action = request.form.get("action")
        if action not in ("reveal", "renew") or not auth_service.verify_password(uid, request.form.get("password", "")):
            flash("That password isn't right.", "error")
            return render_template("auth/recovery_code.html", code=None, has=has, saved=bool(g.user.get("recovery_saved_at")), mask=recovery_service.mask()), 400
        if action == "renew" or not has:
            code, renewed = recovery_service.issue(uid), True
            audit(uid, "recovery_code_renewed", "profile", uid)
            notify(uid, "account", body="Your recovery code was changed. The old one no longer works.", dedupe=False)
            g.user["recovery_saved_at"] = None
        else:
            code = recovery_service.reveal(uid)
            if code is None:
                flash("We couldn't show your old code. Please make a new one.", "error")
    elif session.get("recovery_first_view") and has:
        code = recovery_service.reveal(uid)
    return render_template("auth/recovery_code.html", code=code, has=has or bool(code), renewed=renewed,
                           saved=bool(g.user.get("recovery_saved_at")), first=bool(session.get("recovery_first_view")), mask=recovery_service.mask())


@bp.post("/recovery-code/saved")
@limiter.limit("30 per hour")
def recovery_code_saved():
    if not g.user:
        return redirect(url_for("auth.login"))
    if not request.form.get("saved"):
        flash("Tick the box to confirm you've saved your code.", "error")
        return redirect(url_for("auth.recovery_code"))
    recovery_service.mark_saved(g.user["id"])
    session.pop("recovery_first_view", None)
    flash("Great. Keep your recovery code somewhere safe.", "success")
    return redirect(url_for("feed.home") if g.user["account_status"] == "approved" else url_for("auth.pending"))


@bp.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
@limiter.limit("5 per hour", key_func=_login_identifier_key, methods=["POST"])
def forgot_password():
    schools = sb.select("schools", order="name", desc=False)
    if request.method == "POST":
        f = request.form
        identifier = f.get("identifier") or f.get("username")
        school_id = f.get("school_id")
        email = (f.get("email") or "").strip().lower()
        display = clean_text(f.get("display_name"), 40).lower()
        no_access = bool(f.get("no_email_access"))
        note = clean_text(f.get("note"), 300)
        profile = auth_service.profile_by_identifier(identifier)
        if profile and profile["account_status"] == "approved" and profile.get("school_id") == school_id:
            matches = (display and display == (profile["display_name"] or "").lower()) if no_access else \
                      (email and email == (auth_service.email_for(profile["id"]) or "").lower())
            if matches:
                open_reqs = [r for r in sb.select("password_reset_requests", user_id=profile["id"]) if r["status"] in ("pending", "approved")]
                recent = [r for r in sb.select("password_reset_requests", user_id=profile["id"])
                          if (parse_dt(r["created_at"]) or utcnow()) > utcnow() - __import__("datetime").timedelta(days=1)]
                if not open_reqs and len(recent) < 3:
                    ip_hash = hashlib.sha256((request.remote_addr or "").encode()).hexdigest()[:32]
                    sb.insert("password_reset_requests", {
                        "user_id": profile["id"], "status": "pending", "request_ip_hash": ip_hash,
                        "manual_review": no_access or not profile.get("email_verified_at"),
                        "submitted_details": {"no_email_access": no_access, "note": note}})
        # Same response whatever happened, so usernames can't be enumerated.
        return render_template("auth/forgot_submitted.html")
    return render_template("auth/forgot.html", schools=schools)


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def reset_password(token):
    req = sb.get("password_reset_requests", token_hash=hash_token(token))
    exp = parse_dt(req["token_expires_at"]) if req and req.get("token_expires_at") else None
    valid = bool(req and req["status"] == "approved" and not req.get("token_used_at") and exp and exp > utcnow())
    if not valid:
        return render_template("auth/reset_invalid.html"), 400
    profile = sb.get("profiles", id=req["user_id"])
    if request.method == "POST":
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        errors = password_problems(pw) + (["Passwords don't match."] if pw != pw2 else [])
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("auth/reset.html", token=token), 400
        # Single-use: burn the token first, then change the password.
        claimed = sb.update("password_reset_requests", {"token_used_at": iso(), "status": "completed", "completed_at": iso()},
                            id=req["id"], token_used_at=None)
        if not claimed:
            return render_template("auth/reset_invalid.html"), 400
        old_email = auth_service.email_for(profile["id"])
        auth_service.set_password(profile["id"], pw)
        new_email = (req.get("submitted_details") or {}).get("replacement_email")
        if req.get("manual_review") and new_email:   # contact verified out-of-band by an admin
            auth_service.set_email(profile["id"], new_email)
        sb.update("profiles", {"session_epoch": profile.get("session_epoch", 0) + 1}, id=profile["id"])  # signs out every device
        audit(profile["id"], "password_reset_completed", "password_reset_request", req["id"])
        notify(profile["id"], "account", body="Your password was changed. If this wasn't you, contact CIRQ support.", dedupe=False)
        for email in {e for e in (old_email, new_email) if e}:
            send_mail(email, "Your CIRQ password was changed",
                      "Your CIRQ password was just changed using an approved reset link. If this wasn't you, contact your school coordinator or CIRQ support right away.")
        session.clear()
        flash("Password updated. Log in with your new password.", "success")
        return redirect(url_for("auth.login"))
    return render_template("auth/reset.html", token=token)
