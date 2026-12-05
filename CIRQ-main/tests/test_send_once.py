"""A message the browser sends again (slow connection, retry) is saved once, never twice."""
import uuid
from tests.test_chat_ticks import FETCH, open_dm


def post(client, cid, body, mid=None):
    data = {"body": body}
    if mid:
        data["message_id"] = mid
    return client.post(f"/messages/{cid}/send", data=data, headers=FETCH)


def saved(db, cid):
    return [m for m in db.data.get("messages", []) if m["conversation_id"] == cid]


def test_same_message_sent_three_times_is_saved_once(as_user, db):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    mid = str(uuid.uuid4())
    replies = [post(a, cid, "hello bob", mid) for _ in range(3)]
    assert [r.status_code for r in replies] == [200, 200, 200]
    assert len(saved(db, cid)) == 1 and saved(db, cid)[0]["id"] == mid
    assert all(mid in r.get_json()["html"] for r in replies), "a repeat gets the same message back, so the browser can still show it"
    assert len([n for n in db.data.get("notifications", []) if n["user_id"] == pb["id"] and n["kind"] == "message"]) == 1, "bob is notified once"


def test_two_different_messages_are_both_saved(as_user, db):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    post(a, cid, "one", str(uuid.uuid4())); post(a, cid, "two", str(uuid.uuid4()))
    assert [m["body"] for m in saved(db, cid)] == ["one", "two"]


def test_older_pages_without_an_id_still_work(as_user, db):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    assert post(a, cid, "no id").status_code == 200 and len(saved(db, cid)) == 1


def test_a_bad_id_is_refused(as_user, db):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    assert post(a, cid, "hi", "not-a-uuid").status_code == 400 and not saved(db, cid)


def test_someone_elses_id_cannot_be_reused(as_user, db):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    mid = str(uuid.uuid4())
    assert post(a, cid, "from alice", mid).status_code == 200
    assert post(b, cid, "from bob", mid).status_code == 409
    assert [m["body"] for m in saved(db, cid)] == ["from alice"]


def test_a_blocked_sender_is_still_refused_with_an_id(as_user, db):
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    b.post(f"/messages/{cid}/block", data={"action": "block"})
    r = post(a, cid, "let me in", str(uuid.uuid4()))
    assert r.status_code == 403 and not saved(db, cid)
