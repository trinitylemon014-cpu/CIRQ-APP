"""CIRQ FLIP: pick the developer's card out of a deck of real CIRQ students.

Security model: when a round starts the server shuffles a deck (real approved, non-private students plus the
developer, VEX) with `secrets`, stores the deck and the developer's position ONLY in the database, and sends the
browser nothing but the number of face-down cards. A card's identity is revealed only after the player flips it,
and the answer position is revealed only when the round ends. Every guess is validated here.
"""
import secrets
from flask import Blueprint, render_template, request, jsonify, g, current_app, abort
from app.decorators import login_required
from app.extensions import limiter, db
from app.services import supabase_service as sb, social, coin_service, cloudinary_service as cs
from app.utils import iso, utcnow, short_count

bp = Blueprint("games", __name__)

MAX_CARDS, MIN_CARDS, MAX_GUESSES = 12, 6, 5
_rng = secrets.SystemRandom()


def _developer_card(settings=None):
    """The game-only developer card, edited by admins and independent of any user account."""
    cfg = current_app.config
    if settings is None:
        settings = sb.get("developer_card_settings", id="developer") or {}
    image = {"url": settings.get("image_url"), "public_id": settings.get("image_public_id"), "media_type": "image"}
    return {"developer": True, "name": settings.get("display_name") or cfg["DEVELOPER_DISPLAY_NAME"],
            "username": None, "school": None, "avatar": cs.media_src(image, 400) if image["url"] else "",
            "followers": 0, "tier": "Developer", "tier_index": 99}


def _student_card(p, school=None, followers=0):
    if not p:
        return {"developer": False, "name": "Former student", "username": None, "school": None, "avatar": "", "followers": 0, "tier": "Rookie", "tier_index": 0}
    from app.utils import tier_for
    t = tier_for(followers)
    return {"developer": False, "name": p["display_name"], "username": p["username"], "school": school["name"] if school else None,
            "avatar": cs.avatar_src(p, 400), "followers": followers, "tier": t["name"], "tier_index": t["index"]}


def _cards_for(rnd, indexes):
    """{deck position: card} for the given positions. Profiles, schools, follower counts and the developer settings are fetched
    together (a few round trips in total) instead of one card at a time, which used to be 3-4 lookups per card."""
    entries = {i: rnd["deck"][i] for i in set(indexes)}
    uids = [e["user_id"] for e in entries.values() if not e["developer"]]
    need_dev = any(e["developer"] for e in entries.values())
    profiles, dev_settings = sb.parallel(lambda: sb.by_id("profiles", uids) if uids else {},
                                         lambda: (sb.get("developer_card_settings", id="developer") or {}) if need_dev else None)
    found = [u for u in uids if u in profiles]
    school_ids = [profiles[u]["school_id"] for u in found if profiles[u].get("school_id")]
    results = sb.parallel(lambda: sb.by_id("schools", school_ids) if school_ids else {},
                          *[(lambda u=u: social.follower_count(u)) for u in found])
    schools, counts = results[0], dict(zip(found, results[1:]))
    out = {}
    for i, e in entries.items():
        if e["developer"]:
            out[i] = _developer_card(dev_settings)
        else:
            p = profiles.get(e["user_id"])
            out[i] = _student_card(p, schools.get(p.get("school_id")) if p else None, counts.get(e["user_id"], 0))
    return out


def _build_deck(me_id):
    """Return (deck, answer_index) or None when there aren't enough real students yet. Never invents users."""
    hidden, rows = sb.parallel(lambda: social.blocked_between(me_id),
                               lambda: db().table("profiles").select("id,is_private,account_status").eq("account_status", "approved").limit(400).execute().data or [])
    pool = [r["id"] for r in rows if r["id"] != me_id and r["id"] not in hidden and not r["is_private"]]
    if len(pool) + 1 < MIN_CARDS:
        return None
    entries = [{"user_id": uid, "developer": False} for uid in _rng.sample(pool, min(MAX_CARDS - 1, len(pool)))]
    entries.append({"user_id": None, "developer": True})
    _rng.shuffle(entries)
    return entries, next(i for i, e in enumerate(entries) if e["developer"])


def _active_round(uid):
    rows = sb.select("game_rounds", user_id=uid, status="active", limit=1)
    return rows[0] if rows else None


def _public_state(rnd, guesses):
    want = [gu["card_index"] for gu in guesses] + ([rnd["answer_index"]] if rnd["status"] != "active" else [])
    cards = _cards_for(rnd, want) if want else {}
    out = {"round_id": rnd["id"], "status": rnd["status"], "cards": len(rnd["deck"]), "guesses_used": rnd["guesses_used"],
           "guesses_left": MAX_GUESSES - rnd["guesses_used"],
           "flipped": [{"card": gu["card_index"], "correct": gu["correct"], "profile": cards[gu["card_index"]]} for gu in guesses]}
    if rnd["status"] != "active":      # the answer is only ever revealed once the round is over
        out["answer_index"] = rnd["answer_index"]
        out["developer"] = cards[rnd["answer_index"]]
    return out


@bp.get("/games")
@login_required
def hub():
    def build():
        wins = {}
        for r in sb.select("coin_ledger", "user_id", reason="dev_card", limit=500):
            wins[r["user_id"]] = wins.get(r["user_id"], 0) + 1
        people = sb.by_id("profiles", list(wins))
        return sorted(({"user": people[u], "wins": n} for u, n in wins.items() if u in people), key=lambda r: -r["wins"])[:5]
    return render_template("games/hub.html", board=sb.ttl_cache("games-hub-board", 60, build))


def _flip_board():
    allwins = {}
    for r in db().table("game_rounds").select("user_id").eq("status", "won").limit(2000).execute().data or []:
        allwins[r["user_id"]] = allwins.get(r["user_id"], 0) + 1
    people = sb.by_id("profiles", list(allwins))
    return sorted(({"user": people[u], "wins": n} for u, n in allwins.items() if u in people and people[u]["account_status"] == "approved"),
                  key=lambda r: -r["wins"])[:5]


@bp.get("/games/flip")
@login_required
def flip():
    me = g.user["id"]
    # independent lookups run together; only the columns the page shows are read (never the secret deck of every past round)
    won, lost, recent, board, dev_settings = sb.parallel(
        lambda: sb.count("game_rounds", user_id=me, status="won"),
        lambda: sb.count("game_rounds", user_id=me, status="lost"),
        lambda: sb.select("game_rounds", "status,guesses_used,created_at", order="created_at", limit=40, user_id=me),
        lambda: sb.ttl_cache("flip-board", 60, _flip_board),
        lambda: sb.get("developer_card_settings", id="developer") or {})
    history = [r for r in recent if r["status"] != "active"][:6]
    dev = _developer_card(dev_settings)
    return render_template("games/flip.html", max_guesses=MAX_GUESSES, history=history, wins=won, rounds=won + lost,
                           dev_coins=current_app.config["DEV_CARD_COINS"], dev_name=dev["name"],
                           daily_cap=current_app.config["DEV_CARD_REWARDS_PER_DAY"], board=board)


@bp.get("/api/games/flip/state")
@login_required
def state():
    rnd = _active_round(g.user["id"])
    if not rnd:
        return jsonify(active=False, pending_claim=_pending_claim(g.user["id"]))
    return jsonify(active=True, **_public_state(rnd, sb.select("game_guesses", order="created_at", desc=False, round_id=rnd["id"])))


@bp.post("/api/games/flip/start")
@login_required
@limiter.limit("60 per hour")
def start():
    me = g.user["id"]
    rnd = _active_round(me)
    if not rnd:
        pending, built = sb.parallel(lambda: _pending_claim(me), lambda: _build_deck(me))
        if pending:
            return jsonify(error="Claim your developer reward before starting another round."), 409
        if not built:
            return jsonify(error="CIRQ FLIP needs a few more students on CIRQ before it can deal a deck. Check back soon!"), 409
        deck, answer = built
        rnd = sb.insert("game_rounds", {"user_id": me, "answer_index": answer, "deck": deck, "status": "active", "guesses_used": 0})
        return jsonify(**_public_state(rnd, []))                 # a brand-new round has no guesses to look up
    return jsonify(**_public_state(rnd, sb.select("game_guesses", order="created_at", desc=False, round_id=rnd["id"])))


@bp.post("/api/games/flip/guess")
@login_required
@limiter.limit("60 per minute")
def guess():
    me = g.user["id"]
    body = request.get_json(silent=True) or {}
    idx, lean = body.get("card"), body.get("lean") is True     # lean: the browser already shows earlier cards, send only the new one
    rnd = _active_round(me)
    if not rnd:
        return jsonify(error="Start a round first."), 409
    if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < len(rnd["deck"]):
        return jsonify(error="Pick one of the cards on the table."), 400
    if rnd["guesses_used"] >= MAX_GUESSES:
        return jsonify(error="No guesses left in this round."), 409
    correct = idx == rnd["answer_index"]
    used = rnd["guesses_used"] + 1
    status = "won" if correct else ("lost" if used >= MAX_GUESSES else "active")
    values = {"guesses_used": used, "status": status}
    if status != "active":
        values["ended_at"] = iso()

    def save():
        try:       # unique(round_id, card_index) stops a repeated card and a double-click race
            sb.insert("game_guesses", {"round_id": rnd["id"], "user_id": me, "card_index": idx, "correct": correct})
        except Exception:
            return None
        sb.update("game_rounds", values, id=rnd["id"])
        return _finish(me, status) if status != "active" else dict(_NO_REWARD)

    # saving the guess and looking up who is behind the card don't depend on each other, so they run at the same time
    wanted = {idx} | ({rnd["answer_index"]} if status == "lost" else set())
    reward, cards = sb.parallel(save, lambda: _cards_for(rnd, wanted) if lean else None)
    if reward is None:
        return jsonify(error="You already flipped that card this round."), 409
    rnd = {**rnd, **values}
    if not lean:
        guesses = sb.select("game_guesses", order="created_at", desc=False, round_id=rnd["id"])
        return jsonify(**_public_state(rnd, guesses), reward=reward)
    out = {"round_id": rnd["id"], "status": status, "cards": len(rnd["deck"]), "guesses_used": used, "guesses_left": MAX_GUESSES - used,
           "guess": {"card": idx, "correct": correct, "profile": cards[idx]}, "reward": reward}
    if status != "active":
        out["answer_index"] = rnd["answer_index"]
        out["developer"] = cards[rnd["answer_index"]]
    return jsonify(**out)


@bp.post("/api/games/flip/claim")
@login_required
def claim():
    me = g.user["id"]
    round_id = (request.get_json(silent=True) or {}).get("round_id")
    rnd = sb.get("game_rounds", id=round_id, user_id=me) if isinstance(round_id, str) else None
    if not rnd:
        return jsonify(error="That game round could not be found."), 404
    if rnd["status"] != "won":
        return jsonify(error="Find the developer before claiming a reward."), 409

    entry = sb.get("coin_ledger", user_id=me, reason="dev_card", ref=round_id)
    if entry:
        return jsonify(claimed=True, coins=entry["amount"], balance=coin_service.balance(me))

    reward = _reward_preview(me)
    if not reward["claimable"]:
        return jsonify(claimed=False, coins=0, note=reward["note"])

    cfg = current_app.config
    amount = cfg["DEV_CARD_COINS"]
    bal = coin_service.award(me, amount, "dev_card", rnd["id"],
                             message=f"+{amount} app coins for finding the developer!")
    if bal == coin_service.DUPLICATE:
        entry = sb.get("coin_ledger", user_id=me, reason="dev_card", ref=round_id)
        if entry:
            return jsonify(claimed=True, coins=entry["amount"], balance=coin_service.balance(me))
    if bal < 0:
        current_app.logger.error("Could not claim developer-card reward for round %s (result %s)", round_id, bal)
        return jsonify(error="Your coins could not be claimed. Please try again."), 500
    return jsonify(claimed=True, coins=amount, balance=bal)


_NO_REWARD = {"coins": 0, "claimable": False, "note": None}


def _finish(me, status):
    """Runs once when a round ends: achievements and the reward preview are looked up together. Returns the reward info."""
    def achievements():
        if status == "won":
            social.grant_achievement(me, "dev_finder")
            social.grant_achievement(me, "flip_first_win")
        _after_round(me)
    _, reward = sb.parallel(achievements, lambda: _reward_preview(me) if status == "won" else dict(_NO_REWARD))
    return reward


def _reward_preview(me):
    cfg = current_app.config
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    rewarded_today = db().table("coin_ledger").select("id", count="exact").eq("user_id", me).eq("reason", "dev_card") \
        .gte("created_at", iso(today)).limit(1).execute().count or 0
    if rewarded_today >= cfg["DEV_CARD_REWARDS_PER_DAY"]:
        return {"coins": 0, "claimable": False,
                "note": f"Great find! The daily coin reward ({cfg['DEV_CARD_REWARDS_PER_DAY']} per day) is used up. Come back tomorrow."}
    return {"coins": cfg["DEV_CARD_COINS"], "claimable": True,
            "note": f"Claim your {cfg['DEV_CARD_COINS']} app coins!"}


def _pending_claim(me):
    rounds = sb.select("game_rounds", order="ended_at", desc=True, limit=20, user_id=me, status="won")
    if not rounds:
        return None
    ids = [r["id"] for r in rounds]
    claimed = {r["ref"] for r in db().table("coin_ledger").select("ref").eq("user_id", me).eq("reason", "dev_card").in_("ref", ids).execute().data or []}
    rnd = next((r for r in rounds if r["id"] not in claimed), None)      # one lookup for all 20 rounds, not one per round
    if not rnd:
        return None
    reward = _reward_preview(me)
    if not reward["claimable"]:
        return None
    guesses = sb.select("game_guesses", order="created_at", desc=False, round_id=rnd["id"])
    return {**_public_state(rnd, guesses), "reward": reward}


def _after_round(me):
    won, lost = sb.parallel(lambda: sb.count("game_rounds", user_id=me, status="won"), lambda: sb.count("game_rounds", user_id=me, status="lost"))
    if won + lost >= 5:
        social.grant_achievement(me, "flip_five")
    if won >= 3:
        social.grant_achievement(me, "flip_streak")


@bp.post("/games/flip/paid")
@login_required
def paid():
    """Paid FLIP rounds are not offered. The flag is enforced here on the server, not just in the UI."""
    if not current_app.config["PAID_COMPETITIONS_ENABLED"]:
        abort(403)
    return jsonify(error="Paid CIRQ FLIP rounds are not implemented."), 501
