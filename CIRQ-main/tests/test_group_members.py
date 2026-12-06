"""Event group chat: everyone in it can see who else is in it (like WhatsApp's group info), and messages say who sent them."""
import re
import uuid

from tests.test_chat_ticks import FETCH
from tests.test_media_events_messages import make_event


def setup_event(as_user, db, *names):
    host, ph = as_user("host")
    make_event(host)
    eid, cid = db.data["events"][0]["id"], db.data["conversations"][0]["id"]
    people = {"host": (host, ph)}
    for n in names:
        c, p = as_user(n)
        c.post(f"/linkup/{eid}/rsvp", data={"status": "going"})
        people[n] = (c, p)
    return eid, cid, people


def sheet(client, cid):
    page = client.get(f"/messages/{cid}").get_data(as_text=True)
    return page[page.index('id="group-info-dialog"'):page.index("</dialog>", page.index('id="group-info-dialog"'))]


def names_in(html):
    return re.findall(r'class="gi-who"><b>([^<]+)', html)


def test_everyone_in_the_chat_sees_everyone_else(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "alice", "bob")
    for who, (c, p) in ppl.items():
        s = sheet(c, cid)
        for other in ppl.values():
            assert other[1]["display_name"] in s and f"@{other[1]['username']}" in s, f"{who} should see {other[1]['username']}"


def test_host_first_then_you_then_everyone_a_to_z(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "zed", "alice", "mia")
    zed, pz = ppl["zed"]
    order = names_in(sheet(zed, cid))
    assert order[0] == ppl["host"][1]["display_name"] and order[1] == pz["display_name"]
    assert order[2:] == sorted(order[2:], key=str.lower)
    host_sheet = sheet(ppl["host"][0], cid)
    assert host_sheet.count("chip gi-tag\">Host<") == 1 and host_sheet.count("gi-you\">You<") == 1


def test_the_header_names_a_few_members_like_whatsapp(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "alice", "bob", "carol", "dave")
    page = ppl["alice"][0].get(f"/messages/{cid}").get_data(as_text=True)
    preview = re.search(r'data-members-preview>([^<]*)<', page).group(1)
    assert preview.startswith("You,") and preview.endswith("and 3 more"), preview
    assert 'data-members-count>5</span>' in page


def test_the_list_follows_who_is_going_live(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "alice", "bob")
    host = ppl["host"][0]
    r = host.get(f"/messages/{cid}/members", headers=FETCH).get_json()
    assert r["count"] == 3 and "Alice" in r["html"] or "alice" in r["html"].lower()
    ppl["bob"][0].post(f"/linkup/{eid}/rsvp", data={"status": "interested"})              # bob leaves the chat
    after = host.get(f"/messages/{cid}/members", headers=FETCH).get_json()
    assert after["count"] == 2 and ppl["bob"][1]["display_name"] not in after["html"]
    ppl["bob"][0].post(f"/linkup/{eid}/rsvp", data={"status": "going"})                   # ...and comes back
    assert host.get(f"/messages/{cid}/members", headers=FETCH).get_json()["count"] == 3


def test_only_members_can_see_the_list(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "alice")
    outsider, _ = as_user("zoe")
    assert outsider.get(f"/messages/{cid}/members", headers=FETCH).status_code == 404
    assert outsider.get(f"/messages/{cid}").status_code == 404


def test_direct_chats_have_no_group_info(as_user, db):
    from tests.test_chat_ticks import open_dm
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    assert a.get(f"/messages/{cid}/members", headers=FETCH).status_code == 404
    assert "group-info-dialog" not in a.get(f"/messages/{cid}").get_data(as_text=True)


def test_inactive_blocked_and_private_people_follow_the_same_rules_as_whos_going(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "alice", "bob", "carol", "dave")
    viewer = ppl["alice"][0]
    db.table("profiles").update({"account_status": "suspended"}).eq("id", ppl["bob"][1]["id"]).execute()
    db.table("profiles").update({"is_private": True}).eq("id", ppl["carol"][1]["id"]).execute()
    db.table("blocks").insert({"blocker_id": ppl["alice"][1]["id"], "blocked_id": ppl["dave"][1]["id"]}).execute()
    s = sheet(viewer, cid)
    shown = names_in(s)
    assert ppl["bob"][1]["display_name"] not in shown, "suspended people aren't listed"
    assert ppl["dave"][1]["display_name"] not in shown, "people you have a block with aren't listed"
    assert ppl["carol"][1]["display_name"] not in shown and "1 more person with private accounts" in s
    db.table("follows").insert({"follower_id": ppl["alice"][1]["id"], "followee_id": ppl["carol"][1]["id"]}).execute()
    assert ppl["carol"][1]["display_name"] in names_in(sheet(viewer, cid)), "followers of a private account can see it"


def send(c, cid, text):
    return c.post(f"/messages/{cid}/send", data={"body": text, "message_id": str(uuid.uuid4())}, headers=FETCH)


def test_group_messages_name_the_sender_once_per_run_in_a_steady_colour(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "alice", "bob")
    alice, bob = ppl["alice"], ppl["bob"]
    send(alice[0], cid, "one"); send(alice[0], cid, "two"); send(bob[0], cid, "three"); send(alice[0], cid, "four")
    page = ppl["host"][0].get(f"/messages/{cid}").get_data(as_text=True)
    labels = re.findall(r'class="sender group-sender" style="--h:(\d+)">([^<]+)<', page)
    assert [n for _, n in labels] == [alice[1]["display_name"], bob[1]["display_name"], alice[1]["display_name"]], "name only at the start of each run"
    assert labels[0][0] == labels[2][0], "the same person keeps the same colour"
    assert "@" + alice[1]["username"] not in "".join(n for _, n in labels)
    mine = alice[0].get(f"/messages/{cid}").get_data(as_text=True)
    assert alice[1]["display_name"] not in "".join(n for _, n in re.findall(r'class="sender group-sender" style="--h:(\d+)">([^<]+)<', mine)), "no label on your own messages"


def test_live_updates_label_senders_too(as_user, db):
    eid, cid, ppl = setup_event(as_user, db, "alice")
    send(ppl["alice"][0], cid, "hello team")
    r = ppl["host"][0].get(f"/messages/{cid}/poll?after=2000-01-01T00:00:00%2B00:00", headers=FETCH).get_json()
    assert 'group-sender' in r["html"] and ppl["alice"][1]["display_name"] in r["html"]


def test_direct_chats_keep_their_old_labels(as_user, db):
    from tests.test_chat_ticks import open_dm
    a, pa = as_user("alice"); b, pb = as_user("bob")
    cid = open_dm(a, pa, pb, db)
    send(b, cid, "hi"); send(b, cid, "again")
    page = a.get(f"/messages/{cid}").get_data(as_text=True)
    assert "group-sender" not in page and page.count('class="sender">bob<') == 2
