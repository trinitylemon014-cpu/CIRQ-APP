"""Device notifications (Web Push): who gets a pop-up, what it says, and that it can't be abused."""
import base64
import json
import os
import subprocess
import sys
import uuid
from unittest import mock

import pytest

from app.services import push_service
from app.services.notification_service import notify
from tests.test_chat_ticks import FETCH, open_dm

b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
GEN = os.path.join(os.path.dirname(__file__), "..", "scripts", "generate_vapid_keys.py")
KEYS = dict(l.split("=", 1) for l in subprocess.check_output([sys.executable, GEN], text=True).splitlines() if "=" in l)


def sub(n=1, host="fcm.googleapis.com"):
    return {"endpoint": f"https://{host}/fcm/send/device-{n}", "keys": {"p256dh": b64(os.urandom(65)), "auth": b64(os.urandom(16))}}


@pytest.fixture
def push_on(app):
    app.config.update(VAPID_PUBLIC_KEY=KEYS["VAPID_PUBLIC_KEY"], VAPID_PRIVATE_KEY=KEYS["VAPID_PRIVATE_KEY"], VAPID_SUBJECT="mailto:team@example.com")


@pytest.fixture
def sent(monkeypatch):
    """Captures what would be sent to devices instead of calling the real push services."""
    calls = []
    monkeypatch.setattr(push_service, "_send_one", lambda s, payload, ttl: calls.append((s["endpoint"], payload)) or "ok")
    return calls


def post(c, path, data=None):
    return c.post(path, json=data or {}, headers=FETCH)


# ------------------------------------------------------------------ switched off by default
def test_everything_is_off_until_keys_are_set(as_user, db):
    c, _ = as_user("alice")
    assert post(c, "/api/push/subscribe", sub()).status_code == 503
    page = c.get("/settings").get_data(as_text=True)
    assert "data-push-card" not in page and "cirq-vapid" not in page and "push.js" not in page


def test_with_keys_the_card_and_public_key_appear_but_never_the_private_key(as_user, push_on):
    c, p = as_user("alice")
    page = c.get("/settings").get_data(as_text=True)
    assert "data-push-card" in page and KEYS["VAPID_PUBLIC_KEY"] in page and "push.js" in page
    assert f'data-uid="{p["id"]}"' in page
    assert KEYS["VAPID_PRIVATE_KEY"] not in page
    assert "data-push-banner" in c.get("/notifications").get_data(as_text=True)


# ------------------------------------------------------------------ subscribing
def test_subscribe_needs_a_login(client, push_on):
    r = client.post("/api/push/subscribe", json=sub(), headers=FETCH)
    assert r.status_code in (302, 401, 403)


def test_a_device_can_subscribe_and_unsubscribe(as_user, db, push_on):
    c, p = as_user("alice")
    s = sub()
    assert post(c, "/api/push/subscribe", s).status_code == 200
    rows = db.data["push_subscriptions"]
    assert len(rows) == 1 and rows[0]["user_id"] == p["id"] and rows[0]["endpoint"] == s["endpoint"]
    assert post(c, "/api/push/subscribe", s).status_code == 200 and len(db.data["push_subscriptions"]) == 1, "the same device twice is one row"
    assert post(c, "/api/push/unsubscribe", {"endpoint": s["endpoint"]}).status_code == 200
    assert db.data["push_subscriptions"] == []


@pytest.mark.parametrize("bad", [
    {"endpoint": "http://fcm.googleapis.com/fcm/send/x"},                                   # not https
    {"endpoint": "https://evil.example.com/steal"},                                         # not a browser push service
    {"endpoint": "https://fcm.googleapis.com.evil.example/x"},                              # look-alike host
    {"endpoint": "https://127.0.0.1/x"}, {"endpoint": "https://169.254.169.254/latest"},    # the server must never be pointed at itself or the cloud
    {"endpoint": "https://fcm.googleapis.com/" + "a" * 1100},                               # too long
])
def test_addresses_that_arent_real_push_services_are_refused(as_user, db, push_on, bad):
    c, _ = as_user("alice")
    assert post(c, "/api/push/subscribe", {**sub(), **bad}).status_code == 400
    assert not db.data.get("push_subscriptions")


@pytest.mark.parametrize("keys", [{}, {"p256dh": "x", "auth": "y"}, {"p256dh": b64(os.urandom(10)), "auth": b64(os.urandom(16))},
                                  {"p256dh": b64(os.urandom(65)), "auth": "***"}])
def test_bad_keys_are_refused(as_user, db, push_on, keys):
    c, _ = as_user("alice")
    assert post(c, "/api/push/subscribe", {"endpoint": sub()["endpoint"], "keys": keys}).status_code == 400
    assert post(c, "/api/push/subscribe", "not an object").status_code == 400


def test_a_shared_phone_hands_the_device_to_whoever_signs_in(as_user, db, push_on):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    s = sub()
    post(a, "/api/push/subscribe", s); post(b, "/api/push/subscribe", s)
    rows = db.data["push_subscriptions"]
    assert len(rows) == 1 and rows[0]["user_id"] == pb["id"], "alice no longer gets pop-ups on a phone bob is now using"


def test_you_cannot_remove_someone_elses_device(as_user, db, push_on):
    a, _ = as_user("alice"); b, _ = as_user("bob")
    s = sub(); post(a, "/api/push/subscribe", s)
    post(b, "/api/push/unsubscribe", {"endpoint": s["endpoint"]})
    assert len(db.data["push_subscriptions"]) == 1


def test_only_the_newest_devices_are_kept(as_user, db, push_on):
    c, _ = as_user("alice")
    for n in range(push_service.MAX_DEVICES_PER_USER + 3):
        post(c, "/api/push/subscribe", sub(n))
    assert len(db.data["push_subscriptions"]) == push_service.MAX_DEVICES_PER_USER


def test_logging_out_forgets_this_device_only(as_user, db, push_on):
    c, p = as_user("alice")
    mine, other = sub(1), sub(2)
    post(c, "/api/push/subscribe", mine); post(c, "/api/push/subscribe", other)
    c.post("/logout", data={"push_endpoint": mine["endpoint"]})
    assert [r["endpoint"] for r in db.data["push_subscriptions"]] == [other["endpoint"]], "her other phone keeps working"


# ------------------------------------------------------------------ what gets sent
def test_a_like_pops_up_on_the_owners_devices(app, as_user, db, push_on, sent):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    post(a, "/api/push/subscribe", sub(1)); post(a, "/api/push/subscribe", sub(2))
    with app.app_context():
        row = notify(pa["id"], "like", pb["id"], "post", str(uuid.uuid4()))
    assert len(sent) == 2, "one pop-up per device"
    payload = sent[0][1]
    assert payload["title"] == pb["display_name"] and payload["body"] == "liked your post"
    assert payload["url"] == f"/notifications/{row['id']}/open" and payload["kind"] == "like" and payload["count"] == 1


def test_no_pop_up_for_your_own_actions_unsubscribed_people_or_repeats(app, as_user, db, push_on, sent):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    post(a, "/api/push/subscribe", sub())
    post_id = str(uuid.uuid4())
    with app.app_context():
        notify(pa["id"], "like", pa["id"], "post", post_id)          # alice liked her own post
        notify(pb["id"], "like", pa["id"], "post", post_id)          # bob never turned notifications on
        assert sent == []
        notify(pa["id"], "like", pb["id"], "post", post_id)
        notify(pa["id"], "like", pb["id"], "post", post_id)          # same unread like again: not a new notification
    assert len(sent) == 1


def test_people_who_arent_approved_get_nothing(app, as_user, db, push_on, sent):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    post(a, "/api/push/subscribe", sub())
    db.table("profiles").update({"account_status": "suspended"}).eq("id", pa["id"]).execute()
    with app.app_context():
        notify(pa["id"], "follow", pb["id"], "profile", pb["id"])
    assert sent == []


def test_every_chat_message_pops_up_even_when_the_unread_notice_is_only_kept_once(as_user, db, push_on, sent):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    post(b, "/api/push/subscribe", sub())
    for text in ("hi", "are you there?", "hello??"):
        a.post(f"/messages/{cid}/send", data={"body": text, "message_id": str(uuid.uuid4())}, headers=FETCH)
    assert [p["body"] for _, p in sent] == ["hi", "are you there?", "hello??"]
    first = sent[0][1]
    assert first["title"] == pa["display_name"] and first["url"] == f"/messages/{cid}" and first["tag"] == f"chat-{cid}"
    assert len(db.table("notifications").select("*").eq("user_id", pb["id"]).execute().data) == 1, "the bell still shows one"


def test_a_message_sent_twice_by_a_slow_connection_pops_up_once(as_user, db, push_on, sent):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db); post(b, "/api/push/subscribe", sub())
    mid = str(uuid.uuid4())
    for _ in range(3):
        a.post(f"/messages/{cid}/send", data={"body": "once", "message_id": mid}, headers=FETCH)
    assert len(sent) == 1


def test_group_messages_name_the_group_and_the_sender(app, as_user, db, push_on, sent):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    post(b, "/api/push/subscribe", sub())
    with app.app_context():
        push_service.queue_message({"id": "c1", "kind": "group", "title": "Physics club"}, pa, {"body": "see you at 4"}, [pb["id"]])
        push_service.queue_message({"id": "c1", "kind": "group", "title": "Physics club"}, pa, {"media_type": "image"}, [pb["id"]])
    assert sent[0][1]["title"] == "Physics club" and sent[0][1]["body"] == f"{pa['display_name']}: see you at 4"
    assert sent[1][1]["body"].endswith("Sent a photo")


def test_long_messages_are_shortened_for_the_lock_screen(app, as_user, db, push_on, sent):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    post(b, "/api/push/subscribe", sub())
    with app.app_context():
        push_service.queue_message({"id": "c1", "kind": "dm"}, pa, {"body": "x" * 500}, [pb["id"]])
    assert len(sent[0][1]["body"]) <= 92


# ------------------------------------------------------------------ dead devices, the test button, real encryption
def test_a_device_the_push_service_says_is_gone_is_forgotten(app, as_user, db, push_on, monkeypatch):
    a, pa = as_user("alice")
    gone, alive = sub(1), sub(2)
    post(a, "/api/push/subscribe", gone); post(a, "/api/push/subscribe", alive)
    monkeypatch.setattr(push_service, "_send_one", lambda s, payload, ttl: "gone" if s["endpoint"] == gone["endpoint"] else "ok")
    with app.app_context():
        assert push_service.send_to_user(pa["id"], {"title": "x"}) == 1
    assert [r["endpoint"] for r in db.data["push_subscriptions"]] == [alive["endpoint"]]


def test_a_temporary_failure_keeps_the_device(app, as_user, db, push_on, monkeypatch):
    a, pa = as_user("alice"); post(a, "/api/push/subscribe", sub())
    monkeypatch.setattr(push_service, "_send_one", lambda s, payload, ttl: "error")
    with app.app_context():
        assert push_service.send_to_user(pa["id"], {"title": "x"}) == 0
    assert len(db.data["push_subscriptions"]) == 1


def test_the_test_button(as_user, db, push_on, sent):
    c, _ = as_user("alice")
    assert post(c, "/api/push/test").status_code == 502, "no device yet: say so instead of pretending"
    post(c, "/api/push/subscribe", sub())
    r = post(c, "/api/push/test")
    assert r.status_code == 200 and r.get_json()["sent"] == 1 and sent[-1][1]["kind"] == "test"


def test_the_real_library_produces_a_message_the_device_can_read(app, as_user, db, push_on):
    """No fakes: encrypt with pywebpush, then decrypt the way a browser would with its own private key."""
    import http_ece
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    a, pa = as_user("alice")
    browser, auth = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
    p256dh = browser.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    s = {"endpoint": "https://fcm.googleapis.com/fcm/send/real", "keys": {"p256dh": b64(p256dh), "auth": b64(auth)}}
    assert post(a, "/api/push/subscribe", s).status_code == 200
    seen = {}

    def fake_post(url, data=None, headers=None, **kw):
        seen.update(url=url, data=data, headers=headers)
        return mock.Mock(status_code=201, ok=True)
    with mock.patch("requests.post", fake_post), mock.patch("requests.Session.post", lambda self, url, **kw: fake_post(url, **kw)):
        with app.app_context():
            assert push_service.send_to_user(pa["id"], {"title": "Bob", "body": "liked your post"}) == 1
    assert seen["url"] == s["endpoint"]
    assert json.loads(http_ece.decrypt(seen["data"], private_key=browser, auth_secret=auth, version="aes128gcm")) == {"title": "Bob", "body": "liked your post"}
    assert ("k=" + KEYS["VAPID_PUBLIC_KEY"]) in seen["headers"]["authorization"], "signed with our key, so the push service accepts it"


def test_the_service_worker_has_the_popup_handlers(client):
    js = client.get("/sw.js").get_data(as_text=True)
    assert 'addEventListener("push"' in js and 'addEventListener("notificationclick"' in js and "showNotification" in js
