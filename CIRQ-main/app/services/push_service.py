"""Device notifications (Web Push): pop-ups on a phone, computer or installed CIRQ app, even when CIRQ is closed.

How it fits together
  * A device agrees once (Settings > Device notifications). The browser gives us a private address (the "endpoint") plus two keys.
    They are stored in `push_subscriptions`.
  * When something happens for a user (notify(), or a new chat message) we send a small encrypted message to each of that user's
    devices through the browser maker's push service (Google, Apple, Mozilla, Microsoft). The service worker (sw.js) shows the pop-up.
  * Sending happens in a background thread, so liking a post or sending a message never waits on it.
  * It is off until VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY are set (see scripts/generate_vapid_keys.py), and everything here fails quietly:
    a push problem must never break the action that caused it.
"""
import base64
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from flask import current_app

from app.services import supabase_service as sb
from app.utils import iso

log = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="push")
MAX_DEVICES_PER_USER = 8
# The server will connect to whatever address a device gives us, so only the real browser push services are accepted.
ALLOWED_HOSTS = ("googleapis.com", "push.services.mozilla.com", "mozilla.com", "push.apple.com", "notify.windows.com", "windows.com")
_B64URL = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
DEFAULT_ICON = "/static/images/icon-192.png"


# ---------------------------------------------------------------- setup
def configured():
    cfg = current_app.config
    return bool(cfg.get("VAPID_PUBLIC_KEY") and cfg.get("VAPID_PRIVATE_KEY"))


def public_key():
    return current_app.config.get("VAPID_PUBLIC_KEY", "")


def _subject():
    cfg = current_app.config
    subject = cfg.get("VAPID_SUBJECT") or ""
    if subject.startswith(("mailto:", "https://")):
        return subject
    base = cfg.get("APP_BASE_URL", "")
    return base if base.startswith("https://") else "mailto:admin@cirq.invalid"


# ---------------------------------------------------------------- devices
def _b64_len(value):
    return len(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))


def clean_subscription(data):
    """Check what the browser sent. Returns (endpoint, p256dh, auth) or raises ValueError with a message that is safe to show."""
    if not isinstance(data, dict):
        raise ValueError("Invalid subscription.")
    endpoint, keys = data.get("endpoint"), data.get("keys") or {}
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not all(isinstance(v, str) and v for v in (endpoint, p256dh, auth)):
        raise ValueError("Invalid subscription.")
    url = urlparse(endpoint)
    host = (url.hostname or "").lower()
    if url.scheme != "https" or len(endpoint) > 1000 or not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise ValueError("This browser's notification service isn't supported.")
    try:
        if not (_B64URL.match(p256dh) and _B64URL.match(auth) and _b64_len(p256dh) == 65 and _b64_len(auth) >= 16):
            raise ValueError
    except Exception:
        raise ValueError("Invalid subscription keys.")
    return endpoint, p256dh, auth


def save_subscription(user_id, data, user_agent=""):
    endpoint, p256dh, auth = clean_subscription(data)
    row = {"user_id": user_id, "p256dh": p256dh, "auth": auth, "user_agent": (user_agent or "")[:300]}
    existing = sb.get("push_subscriptions", endpoint=endpoint)
    if existing:                                   # same device again, or someone else signed in on it: it now belongs to this user
        sb.update("push_subscriptions", row, id=existing["id"])
    else:
        sb.insert("push_subscriptions", {**row, "endpoint": endpoint})
    mine = sb.select("push_subscriptions", "id", order="created_at", user_id=user_id)       # newest first
    for old in mine[MAX_DEVICES_PER_USER:]:
        sb.delete("push_subscriptions", id=old["id"])


def remove_subscription(user_id, endpoint):
    if endpoint and isinstance(endpoint, str):
        sb.delete("push_subscriptions", endpoint=endpoint, user_id=user_id)


# ---------------------------------------------------------------- sending
def _send_one(sub, payload, ttl):
    """'ok' | 'gone' (the device unsubscribed or was uninstalled: forget it) | 'error'."""
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        log.warning("pywebpush is not installed, so device notifications are off. Run: pip install pywebpush")
        return "error"
    try:
        webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}}, json.dumps(payload),
                vapid_private_key=current_app.config["VAPID_PRIVATE_KEY"], vapid_claims={"sub": _subject()}, ttl=ttl, timeout=10)
        return "ok"
    except WebPushException as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if code in (404, 410):
            return "gone"
        log.warning("push to %s failed: %s", urlparse(sub["endpoint"]).hostname, exc)
    except Exception as exc:                        # network trouble, bad key... never let it escape
        log.warning("push failed: %s", exc)
    return "error"


def send_to_user(user_id, payload, ttl=86400):
    """Send now (blocking) to every device of this user. Returns how many devices accepted it."""
    if not configured():
        return 0
    subs = sb.select("push_subscriptions", user_id=user_id)
    sent = 0
    for sub in subs:
        result = _send_one(sub, payload, ttl)
        if result == "ok":
            sent += 1
            sb.update("push_subscriptions", {"last_success_at": iso()}, id=sub["id"])
        elif result == "gone":
            sb.delete("push_subscriptions", id=sub["id"])
    return sent


def _later(fn):
    """Run fn() off the request (in tests: right away, so results can be checked)."""
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            try:
                fn()
            except Exception:
                log.exception("push task failed")
    if app.testing:
        run()
    else:
        _pool.submit(run)


# ---------------------------------------------------------------- what gets sent
def _can_receive(user_id):
    p = sb.get("profiles", "account_status", id=user_id)
    return bool(p) and p.get("account_status") == "approved"


def _actor_icon(actor):
    try:
        from app.services import cloudinary_service as cs
        src = cs.avatar_src(actor, 128)
        return src if isinstance(src, str) and src.startswith("https://") else None
    except Exception:
        return None


def queue_notification(row):
    """Called for every new in-app notification: also pop it up on the person's devices."""
    if not configured() or not row or row.get("kind") == "message":          # chat messages are pushed per message, see queue_message
        return

    def go():
        uid = row["user_id"]
        if not sb.count("push_subscriptions", user_id=uid) or not _can_receive(uid):
            return
        actor = sb.get("profiles", "display_name,username,avatar_url,avatar_public_id", id=row["actor_id"]) if row.get("actor_id") else None
        from app.services.notification_service import unread_count
        send_to_user(uid, {
            "title": (actor or {}).get("display_name") or "CIRQ",
            "body": row.get("body") or "You have a new notification",
            "url": f"/notifications/{row['id']}/open",                     # opens the right page and marks it read
            "tag": f"n-{row['kind']}-{row.get('ref_id') or row['id']}",
            "kind": row["kind"], "count": unread_count(uid),
            "icon": _actor_icon(actor) if actor else None,
        })
    _later(go)


def queue_message(conv, sender, msg, recipient_ids):
    """A new chat message: one pop-up per message for everyone else in the conversation."""
    if not configured() or not recipient_ids:
        return
    text = (msg.get("body") or "").strip()
    snippet = (text[:90] + "…") if len(text) > 90 else text
    if not snippet:
        snippet = "Sent a video" if msg.get("media_type") == "video" else "Sent a photo" if msg.get("media_type") == "image" else "Sent an attachment"
    if msg.get("story_reply"):
        snippet = "Replied to your story: " + snippet
    group = conv.get("kind") != "dm"
    title = (conv.get("title") or "Group chat") if group else sender["display_name"]
    body = f"{sender['display_name']}: {snippet}" if group else snippet

    def go():
        from app.services.notification_service import unread_count
        for uid in recipient_ids:
            if sb.count("push_subscriptions", user_id=uid) and _can_receive(uid):
                send_to_user(uid, {"title": title, "body": body, "url": f"/messages/{conv['id']}", "tag": f"chat-{conv['id']}",
                                   "kind": "message", "count": unread_count(uid), "icon": _actor_icon(sender)}, ttl=3600)
    _later(go)
