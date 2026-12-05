import logging
import os
import click
import httpx
from urllib.parse import urlparse
from flask import Flask, Response, g, session, render_template, request, jsonify, url_for, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix
from config import Config, DevConfig, TestConfig, validate_config
from app.extensions import csrf, limiter
from app.services import supabase_service as sb, cloudinary_service as cs
from app.services.coin_service import is_boosted
from app.services.notification_service import unread_count
from app.navigation import admin_navigation, main_navigation
from app.utils import time_ago, fmt_event_dt, short_count, utcnow, iso, tier_for


def _unread_messages(uid):
    from app.blueprints.messages import routes as message_routes      # looked up at call time so it can be swapped in tests
    return message_routes.unread_total(uid)


def _is_page_request():
    """True when a browser is opening a page (which draws the nav badges). Background fetch() calls, live search swaps,
    "load more" fragments and JSON APIs don't draw them, so they never pay for the badge lookups."""
    return (request.method == "GET" and "text/html" in request.headers.get("Accept", "")
            and not request.args.get("partial") and not request.args.get("more")
            and not request.path.startswith(("/api/", "/live/api/")))


def _enable_compression(app):
    """gzip/brotli for HTML, CSS, JS and JSON. A 100 KB stylesheet becomes ~20 KB, which is most of the wait on a phone connection."""
    try:
        from flask_compress import Compress
    except ImportError:
        app.logger.warning("Flask-Compress is not installed, so pages are sent uncompressed. Run: pip install Flask-Compress")
        return
    app.config.setdefault("COMPRESS_MIN_SIZE", 500)
    try:
        # Static files are sent as streams, and newer Flask-Compress leaves gzip off for streams unless asked. Ask.
        from flask_compress.flask_compress import SUPPORTED_ALGORITHMS
        app.config.setdefault("COMPRESS_ALGORITHM_STREAMING", list(SUPPORTED_ALGORITHMS))
    except ImportError:
        pass                                           # an older version compresses static files without this
    Compress(app)


def _version_static_files(app):
    """Add ?v=<file modified time> to every url_for('static', ...) link so the browser can cache files for a year and still
    pick up a changed file at once (a new time is a new address). Stat results are remembered outside debug/testing."""
    seen = {}

    def stamp(filename):
        if filename in seen:
            return seen[filename]
        try:
            value = int(os.stat(os.path.join(app.static_folder, filename)).st_mtime)
        except (OSError, TypeError, ValueError):
            return None
        if not (app.debug or app.testing):
            seen[filename] = value
        return value

    @app.url_defaults
    def add_version(endpoint, values):
        if endpoint == "static" and "v" not in values and values.get("filename"):
            v = stamp(values["filename"])
            if v:
                values["v"] = v


def create_app(config_object=None, clients=None):
    """Application factory. `clients` = (service_client, anon_factory) lets tests inject a fake database."""
    app = Flask(__name__)
    if config_object is None:
        config_object = DevConfig if os.environ.get("FLASK_ENV") == "development" else Config
    app.config.from_object(config_object)
    if app.config["ENV"] == "production":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if not app.config["TESTING"]:
        validate_config(app.config) if app.config["ENV"] == "production" else None
        if app.config["ENV"] != "production" and not app.config["SECRET_KEY"]:
            app.config["SECRET_KEY"] = "dev-only-secret-change-me-" + "x" * 16

    if clients:
        app.extensions["cirq_db"], app.extensions["cirq_anon_factory"] = clients
    else:
        url, svc, anon = app.config["SUPABASE_URL"], app.config["SUPABASE_SERVICE_ROLE_KEY"], app.config["SUPABASE_ANON_KEY"]
        if url and svc:
            app.extensions["cirq_db"] = sb.make_client(url, svc)
            app.extensions["cirq_anon_factory"] = lambda: sb.make_client(url, anon)
        else:
            app.logger.warning("Supabase is not configured; database features will fail until it is.")
    cs.configure(app)
    csrf.init_app(app)
    limiter.init_app(app)
    _enable_compression(app)
    _version_static_files(app)

    from app.blueprints.auth.routes import bp as auth_bp
    from app.blueprints.feed.routes import bp as feed_bp
    from app.blueprints.profiles.routes import bp as profiles_bp
    from app.blueprints.discover.routes import bp as discover_bp
    from app.blueprints.reels.routes import bp as reels_bp
    from app.blueprints.stories.routes import bp as stories_bp
    from app.blueprints.linkup.routes import bp as linkup_bp
    from app.blueprints.messages.routes import bp as messages_bp
    from app.blueprints.messages.routes import attachments_bp
    from app.blueprints.notifications.routes import bp as notifications_bp
    from app.blueprints.games.routes import bp as games_bp
    from app.blueprints.schools.routes import bp as schools_bp
    from app.blueprints.admin.routes import bp as admin_bp
    from app.blueprints.wallet.routes import bp as wallet_bp
    from app.blueprints.lending.routes import bp as lending_bp
    from app.blueprints.legal.routes import bp as legal_bp
    from app.blueprints.trivia.routes import bp as trivia_bp
    from app.blueprints.recs.routes import bp as recs_bp
    from app.blueprints.live.routes import bp as live_bp
    from app.blueprints.pwa.routes import bp as pwa_bp
    from app.blueprints.push.routes import bp as push_bp
    for b in (pwa_bp, auth_bp, feed_bp, profiles_bp, discover_bp, reels_bp, stories_bp, linkup_bp, messages_bp,
              notifications_bp, push_bp, attachments_bp, games_bp, schools_bp, admin_bp, wallet_bp, lending_bp, trivia_bp, recs_bp, live_bp, legal_bp):
        app.register_blueprint(b)

    @app.before_request
    def load_user():
        g.user = None
        if request.endpoint in (None, "static", "health", "favicon", "robots", "pwa.manifest", "pwa.service_worker", "pwa.offline", "pwa.assetlinks", "pwa.icon", "pwa.apple_touch_icon"):
            return
        uid = session.get("uid")
        if not uid or "cirq_db" not in app.extensions:
            return
        if _is_page_request():
            # The two nav badges only need the user's id, so they are fetched now, at the same time as the profile and
            # the page's own data, instead of one after another once the page is already being drawn.
            g._prefetch = {"notifs": sb.background(lambda: unread_count(uid)), "msgs": sb.background(lambda: _unread_messages(uid))}
        p = sb.get("profiles", id=uid)
        if not p or p.get("session_epoch", 0) != session.get("epoch") or p["account_status"] == "suspended":
            session.clear()
            return
        g.user = p

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(self), camera=(self), display-capture=(self)")
        # CIRQ LIVE: the browser may open a WebSocket/HTTPS connection to the configured LiveKit project and to nothing else new.
        lk_ws = app.config.get("LIVEKIT_URL", "")
        lk_origins = f"{lk_ws} https://{lk_ws.split('://', 1)[1]}" if lk_ws.startswith("wss://") else ""
        parsed_storage_url = urlparse(app.config.get("SUPABASE_URL", ""))
        storage_origin = f"{parsed_storage_url.scheme}://{parsed_storage_url.netloc}" if parsed_storage_url.netloc else ""
        resp.headers.setdefault("Content-Security-Policy",
            f"default-src 'self'; img-src 'self' data: blob: https://res.cloudinary.com {storage_origin}; "
            f"media-src 'self' blob: https://res.cloudinary.com {storage_origin}; frame-src 'self' {storage_origin}; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            f"font-src https://fonts.gstatic.com; script-src 'self'; connect-src 'self' {lk_origins}; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        if request.endpoint == "static" and resp.status_code in (200, 304):
            # Static links carry ?v=<file time> (see _version_static_files), so a changed file always has a new address:
            # a versioned file can be kept for a year and never re-checked. A plain link is only kept for an hour.
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable" if request.args.get("v") else "public, max-age=3600"
        elif g.get("user"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def inject():
        def _badge(name, compute):
            # One lookup per badge per page: the template asks several times (nav, menu, top bar) but the answer is kept.
            key = "_badge_" + name
            if key not in g.__dict__:
                value, early = None, (g.get("_prefetch") or {}).get(name)
                if early is not None:
                    try:
                        value = early.result()
                    except Exception:
                        value = None                  # the early lookup failed: fall back to asking again below
                g.__dict__[key] = value if value is not None else compute()
            return g.__dict__[key]

        def unread_notifs():
            if not g.get("user"):
                return 0
            return _badge("notifs", lambda: unread_count(g.user["id"]))

        def unread_msgs():
            if not g.get("user"):
                return 0
            return _badge("msgs", lambda: _unread_messages(g.user["id"]))
        def nav_items():
            if not g.get("user"):
                return []
            return main_navigation(g.user, request.endpoint, unread_msgs(), unread_notifs())
        def admin_nav_items():
            if not g.get("user"):
                return []
            return admin_navigation(g.user, request.endpoint)
        theme = request.cookies.get("cirq_theme")
        theme = theme if theme in ("dark", "light") else "dark"      # dark is the default look; light is the original
        return {"theme": theme, "cur": g.get("user"), "unread_notifs": unread_notifs, "unread_msgs": unread_msgs,
                "avatar_src": cs.avatar_src, "media_src": cs.media_src, "audio_src": cs.audio_src,
                "school_logo_src": cs.school_logo_src, "is_boosted": is_boosted,
                "paid_enabled": app.config["PAID_COMPETITIONS_ENABLED"], "tier_for": tier_for,
                "push_enabled": bool(app.config.get("VAPID_PUBLIC_KEY") and app.config.get("VAPID_PRIVATE_KEY")),
                "vapid_public_key": app.config.get("VAPID_PUBLIC_KEY", ""),
                "nav_items": nav_items, "admin_nav_items": admin_nav_items}

    app.jinja_env.globals.update(avatar_src=cs.avatar_src, media_src=cs.media_src, audio_src=cs.audio_src,
                                 school_logo_src=cs.school_logo_src, is_boosted=is_boosted, tier_for=tier_for)
    app.jinja_env.filters["ago"] = time_ago
    app.jinja_env.filters["event_dt"] = fmt_event_dt
    app.jinja_env.filters["short"] = short_count

    @app.get("/favicon.ico")
    def favicon():
        # Served from the site root so Google and browsers always find it.
        resp = send_from_directory(app.static_folder, "favicon.ico", mimetype="image/vnd.microsoft.icon")
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @app.get("/robots.txt")
    def robots():
        body = "User-agent: *\nAllow: /\nDisallow: /admin/\nDisallow: /messages/\nDisallow: /api/\n"
        return Response(body, mimetype="text/plain")

    @app.get("/health")
    def health():
        return jsonify(status="ok", time=iso())

    def _err(code, title, msg):
        if request.path.startswith("/api/") or request.headers.get("X-Requested-With") == "fetch" or request.is_json:
            return jsonify(error=msg), code
        return render_template("errors/error.html", code=code, title=title, msg=msg), code

    @app.errorhandler(403)
    def e403(e): return _err(403, "No access", "You don't have permission to open this page.")

    @app.errorhandler(404)
    def e404(e): return _err(404, "Lost in orbit", "We couldn't find that page.")

    @app.errorhandler(413)
    def e413(e): return _err(413, "File too large", "That upload is bigger than CIRQ allows.")

    @app.errorhandler(429)
    def e429(e): return _err(429, "Slow down", "Too many attempts. Please wait a moment and try again.")

    @app.errorhandler(httpx.TransportError)
    def e_database_unavailable(e):
        app.logger.warning("database transport failed after retries: %s", type(e).__name__)
        return _err(503, "Temporarily unavailable", "The service is temporarily unavailable. Please try again.")

    @app.errorhandler(500)
    def e500(e):
        app.logger.exception("unhandled error")
        return _err(500, "Something broke", "Something went wrong on our side. Please try again.")

    from app.csrf_errors import register_csrf_handler
    register_csrf_handler(app)
    register_cli(app)
    return app


def register_cli(app):
    @app.cli.command("create-admin")
    @click.option("--username", prompt=True)
    @click.option("--email", prompt=True)
    @click.option("--display-name", prompt=True)
    @click.password_option()
    def create_admin(username, email, display_name, password):
        """Create the first administrator securely (password is typed, never stored in files)."""
        from app.services import auth_service
        from app.utils import normalize_username, valid_username, password_problems
        username = normalize_username(username)
        if not valid_username(username):
            raise click.ClickException("Invalid username.")
        probs = password_problems(password)
        if probs:
            raise click.ClickException(" ".join(probs))
        uid = auth_service.create_auth_user(email.strip().lower(), password)
        sb.insert("profiles", {"id": uid, "username": username, "display_name": display_name, "role": "admin",
                               "account_status": "approved", "email_verified_at": iso(),
                               "approval_source": "admin", "approved_at": iso()})
        from app.services.audit_service import audit
        audit(None, "bootstrap_admin_approved", "profile", uid, username=username)
        click.echo(f"Administrator '{username}' created.")

    @app.cli.command("cleanup-expired")
    def cleanup_expired():
        """Delete expired stories (rows + Cloudinary files) and expire old reset tokens."""
        click.echo(run_cleanup())


def run_cleanup():
    from app.extensions import db
    now = iso()
    expired = db().table("stories").select("*").lt("expires_at", now).limit(500).execute().data or []
    for s in expired:
        cs.destroy(s["public_id"], s["media_type"], s.get("delivery_type", "upload"))
        cs.destroy(s.get("audio_public_id"), "audio")          # the story's music clip, if it had one
        sb.delete("stories", id=s["id"])
    stale = db().table("password_reset_requests").select("id").eq("status", "approved").lt("token_expires_at", now).execute().data or []
    for r in stale:
        sb.update("password_reset_requests", {"status": "expired"}, id=r["id"])
    try:
        from app.services import recommender
        old_signals = recommender.cleanup_old_signals()
    except Exception:
        old_signals = 0
    return f"removed {len(expired)} expired stories; expired {len(stale)} reset tokens; pruned {old_signals} old viewing signals"
