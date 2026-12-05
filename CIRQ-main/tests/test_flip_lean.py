"""The browser asks for the lean answer (only the card it just flipped), so a guess stays fast however many cards are already face up."""
from tests.test_games_coins_trivia_admin import table, start, rnd, answer_index  # noqa: F401  (table is a fixture)


def lean(c, i):
    return c.post("/api/games/flip/guess", json={"card": i, "lean": True})


def test_wrong_guess_returns_only_the_new_card(table, db):
    c, _ = table
    start(c)
    wrong = (answer_index(db) + 1) % len(rnd(db)["deck"])
    r = lean(c, wrong)
    assert r.status_code == 200
    d = r.get_json()
    assert d["status"] == "active" and d["guess"]["card"] == wrong and d["guess"]["correct"] is False
    assert d["guess"]["profile"]["name"] and "flipped" not in d
    assert "answer_index" not in d and "developer" not in d, "the answer must stay secret while the round is live"


def test_winning_guess_reveals_developer_and_reward(table, db):
    c, _ = table
    start(c)
    d = lean(c, answer_index(db)).get_json()
    assert d["status"] == "won" and d["guess"]["correct"] is True
    assert d["developer"]["name"] and d["answer_index"] == answer_index(db) and d["reward"]["claimable"] is True


def test_losing_reveals_where_the_developer_was(table, db):
    c, _ = table
    start(c)
    ans, d = answer_index(db), None
    for i in [k for k in range(len(rnd(db)["deck"])) if k != ans][:5]:
        d = lean(c, i).get_json()
    assert d["status"] == "lost" and d["answer_index"] == ans and d["developer"]["name"]
    assert rnd(db)["status"] == "lost"


def test_same_card_twice_is_refused(table, db):
    c, _ = table
    start(c)
    wrong = (answer_index(db) + 1) % len(rnd(db)["deck"])
    assert lean(c, wrong).status_code == 200
    assert lean(c, wrong).status_code == 409
