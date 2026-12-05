"""Device notifications: a phone / browser / installed app agrees (or stops agreeing) to receive pop-ups."""
from flask import Blueprint, current_app, g, jsonify, request

from app.decorators import login_required
from app.extensions import limiter
from app.services import push_service

bp = Blueprint("push", __name__)


def _off():
    return jsonify(error="Device notifications aren't switched on for this app yet."), 503


@bp.post("/api/push/subscribe")
@login_required
@limiter.limit("30 per hour")
def subscribe():
    if not push_service.configured():
        return _off()
    try:
        push_service.save_subscription(g.user["id"], request.get_json(silent=True), request.headers.get("User-Agent", ""))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@bp.post("/api/push/unsubscribe")
@login_required
@limiter.limit("60 per hour")
def unsubscribe():
    data = request.get_json(silent=True) or {}
    push_service.remove_subscription(g.user["id"], data.get("endpoint"))
    return jsonify(ok=True)


@bp.post("/api/push/test")
@login_required
@limiter.limit("6 per hour")
def test():
    """The "Send me a test" button: proves the whole chain works on this person's devices."""
    if not push_service.configured():
        return _off()
    sent = push_service.send_to_user(g.user["id"], {
        "title": "CIRQ notifications are on", "body": "You'll get a pop-up like this for messages, likes, follows and event updates.",
        "url": "/notifications", "tag": "push-test", "kind": "test"}, ttl=600)
    if not sent:
        return jsonify(error="We couldn't reach this device. Turn notifications off and on again, then retry."), 502
    return jsonify(ok=True, sent=sent)
