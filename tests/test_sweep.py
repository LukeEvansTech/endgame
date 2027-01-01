"""What a sweep marks, and when: the order of its steps, a mail or a tracker that fails, and two
edits of the likes at once. The shops, the model and the mail are stubbed; every record is made up.
"""

import datetime as dt

import pytest
from endgame import groupbuys, sweep
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import runs
from test_app import BASE, TODAY, buy, env, item, subject

__all__ = ["env"]  # the fixture, used by name
WEEKLY = sweep.heartbeat  # which that fixture turns off


def mailed(db):
    return [
        r["key"] for r in db.all("SELECT key FROM listings WHERE mailed IS NOT NULL ORDER BY key")
    ]


def test_the_mail_goes_before_anything_is_marked_and_a_crash_in_it_loses_nothing(env, monkeypatch):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["shop"].append(item("3"))
    state["buys"].append(buy("new", "GMK Fresh", 25))
    working, at_send = sweep.mail.send, []

    def crash(*_args):
        at_send.append((mailed(db), sweep.seen.fresh(db, "Shop", ["3"])))
        raise OSError("connection reset")

    monkeypatch.setattr(sweep.mail, "send", crash)
    run_id = sweep.run(db, s)
    assert at_send == [([], ["3"])]
    row = db.one("SELECT status, error FROM runs WHERE id = ?", run_id)
    assert tuple(row) == ("failed", "OSError")
    assert mailed(db) == [] and sweep.seen.fresh(db, "Shop", ["3"]) == ["3"]
    assert db.one("SELECT announced FROM buys WHERE key = 'new'")["announced"] is None
    monkeypatch.setattr(sweep.mail, "send", working)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy, 0 for you, 1 other new"]
    assert mailed(db) == ["3"] and sweep.seen.fresh(db, "Shop", ["3"]) == []


def test_picks_come_best_first_and_a_burst_past_the_mails_room_is_told_once(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] += [item("p2", "Close one"), item("p3", "Best one")]
    state["like"] = {"Close one": (2, "close"), "Best one": (3, "best")}
    state["shop"] += [item(f"r{n:02d}", f"Other {n:02d}") for n in range(sweep.MAX_REST + 3)]
    sweep.run(db, s)
    text = state["text"]
    assert text.index("Best one") < text.index("Close one") < text.index("Other 00")
    assert "3 more new on the New page." in text and "Other 40" not in text
    # The three are not marked as mailed, and are not new again: the mail said where they are.
    assert len(mailed(db)) == 2 + sweep.MAX_REST and "r40" not in mailed(db)
    sweep.run(db, s)
    assert len(state["sent"]) == 1
    page = TestClient(create_app(s, db), base_url=BASE).get("/new").text
    assert "Other 42" in page


def test_a_shop_first_read_beside_a_failed_mail_is_still_only_a_baseline(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"].append(item("3"))
    state["mail"] = "failed: SMTPConnectError"
    old, second = sweep.sources.jobs({}), [item("a"), item("b")]
    monkeypatch.setattr(sweep.sources, "jobs", lambda _: old + [("New Shop", lambda: list(second))])
    sweep.run(db, s)
    second.append(item("c"))
    state["mail"] = "sent"
    sweep.run(db, s)
    # Its first read was kept, though the mail failed: only what came after it is new.
    assert subject(state) == ["Endgame: 0 for you, 2 other new"]
    assert mailed(db) == ["3", "c"]


def test_the_quiet_week_mail_goes_on_a_monday_once_and_again_after_a_failure(env, monkeypatch):
    s, db, state = env
    sent = []
    monkeypatch.setattr(sweep, "send", lambda *_: sent.append(1) or state["mail"])

    def on(day):
        class Day(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat(day).replace(tzinfo=tz)

        monkeypatch.setattr(sweep.dt, "datetime", Day)
        return WEEKLY(db, s)

    assert on("2026-01-04T07:00") == "nothing new" and not sent  # a Sunday
    state["mail"] = "failed: SMTPConnectError"
    assert on("2026-01-05T07:00").startswith("failed")
    state["mail"] = "sent"
    assert on("2026-01-05T08:00") == "nothing new" and len(sent) == 2
    assert on("2026-01-05T09:00") == "nothing new" and len(sent) == 2
    assert on("2026-01-12T07:00") == "nothing new" and len(sent) == 3


@pytest.mark.parametrize("failed_read", [True, False])
def test_failed_sources_leave_the_monday_mail_for_a_readable_sweep(env, monkeypatch, failed_read):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sent = []

    class Monday(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 5, 8, tzinfo=tz)

    def refuse(*_args):
        raise ValueError("not stored")

    monkeypatch.setattr(sweep.dt, "datetime", Monday)
    monkeypatch.setattr(sweep, "heartbeat", WEEKLY)
    monkeypatch.setattr(sweep, "send", lambda *_: sent.append(1) or "sent")
    with monkeypatch.context() as failed:
        if failed_read:
            state["shop"] = state["buys"] = None
        else:
            failed.setattr(sweep, "store", refuse)
            failed.setattr(groupbuys, "store", refuse)
        run_id = sweep.run(db, s)
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "failed"
    assert not sent and not db.get(sweep.HEARTBEAT, "")
    state["shop"] = None  # the tracker alone can confirm a quiet week
    if failed_read:
        state["buys"] = []  # a successful read with no open buys
    sweep.run(db, s)
    sweep.run(db, s)
    assert sent == [1] and db.get(sweep.HEARTBEAT, "") == "2026-2"


@pytest.mark.parametrize("clear", [False, True])
def test_a_never_word_cannot_replace_a_newer_manual_rating(env, monkeypatch, clear):
    s, db, state = env
    db.put(sweep.LIKES, {"never": ["novelties"]})
    state["buys"] = [buy("old", "Previous", 30)]
    sweep.run(db, s)
    state["buys"] += [buy("a", "Novelties A", 3), buy("b", "Novelties B", 4)]
    state["like"] = {"Novelties A": (3, "wanted")}
    client = TestClient(create_app(s, db), base_url=BASE)
    unwanted = sweep.unwanted
    recorded = []

    def rate_during_check(name, tags, never):
        if name == "Novelties A":
            row = db.one("SELECT id, vote_rev FROM buys WHERE key = 'a'")
            path = f"/buy/{row['id']}/want"
            client.post(path, data={"rating": "good", "version": row["vote_rev"]})
            if clear:
                client.post(path, data={"rating": "clear", "version": row["vote_rev"] + 1})
            recorded.append(db.one("SELECT vote_rev FROM buys WHERE key = 'a'")["vote_rev"])
        return unwanted(name, tags, never)

    monkeypatch.setattr(sweep, "unwanted", rate_during_check)
    sweep.run(db, s)
    a = db.one("SELECT vote, vote_rev, judged, announced FROM buys WHERE key = 'a'")
    assert (a["vote"], a["vote_rev"]) == (None if clear else "good", recorded[0])
    assert bool(a["judged"]) == bool(a["announced"]) == bool(state["sent"]) == (not clear)
    assert db.one("SELECT vote FROM buys WHERE key = 'b'")["vote"] == "bad"


def test_an_unannounced_favourite_gets_one_card_and_leaves_room_for_another_buy(env, monkeypatch):
    s, db, state = env
    monkeypatch.setattr(sweep, "MAX_REST", 1)
    state["buys"] = [buy("old", "Previous", 30)]
    sweep.run(db, s)
    state["buys"] += [buy("a", "Closing set", 3), buy("b", "Later set", 25)]
    state["mail"] = "failed: down"
    sweep.run(db, s)
    groupbuys.favourite(db, db.one("SELECT id FROM buys WHERE key = 'a'")["id"], True)
    sweep.run(db, s)
    assert tuple(db.one("SELECT announced, called FROM buys WHERE key = 'a'")) == (None, None)

    state["mail"] = "sent"
    sweep.run(db, s)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 closing soon, 1 new group buy"]
    for part in ("html", "text"):
        assert state[part].count("Closing set") == 1
        assert "Later set" in state[part]
    announced, called = db.one("SELECT announced, called FROM buys WHERE key = 'a'")
    assert announced and called == "soon"

    class TwoDaysLater(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + dt.timedelta(days=2)

    monkeypatch.setattr(sweep.dt, "datetime", TwoDaysLater)
    sweep.run(db, s)
    sweep.run(db, s)
    assert subject(state)[1:] == ["Endgame: 1 closing soon"]
    row = db.one("SELECT announced, called FROM buys WHERE key = 'a'")
    assert tuple(row) == (announced, "last")


def test_a_failed_mail_leaves_a_deadline_reminder_owed(env):
    s, db, state = env
    state["buys"] = [buy("w", "GMK Wanted", 5)]
    sweep.run(db, s)
    groupbuys.favourite(db, db.one("SELECT id FROM buys")["id"], True)
    state["mail"] = "failed: SMTPConnectError"
    sweep.run(db, s)
    assert db.one("SELECT called FROM buys")["called"] is None
    state["mail"] = "sent"
    sweep.run(db, s)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 closing soon"]
    assert db.one("SELECT called FROM buys")["called"] == "soon"


def test_a_favourite_is_alerted_a_week_and_a_day_before_it_closes_and_once_each(env, monkeypatch):
    s, db, state = env
    alerts, answer = [], ["failed: down"]
    monkeypatch.setattr(
        sweep.notify, "send", lambda *a, **k: alerts.append((a[1], a[2], k)) or answer[0]
    )
    state["buys"] = [buy("f", "GMK Favourite", 5), buy("o", "GMK Other", 5)]
    sweep.run(db, s)
    assert not alerts  # neither is a favourite
    buy_id = db.one("SELECT id FROM buys WHERE key = 'f'")["id"]
    assert groupbuys.favourite(db, buy_id, True) and not groupbuys.favourite(db, 999, True)
    sweep.run(db, s)
    assert db.one("SELECT nudged FROM buys WHERE key = 'f'")["nudged"] is None  # it failed: owed
    answer[0] = "sent"
    sweep.run(db, s)
    sweep.run(db, s)
    sweep.run(db, s, notify_on=False)
    assert [a[:2] for a in alerts[1:]] == [
        ("Closing soon: GMK Favourite", "5 days left · Near Shop, Far Shop")
    ]
    assert alerts[1][2]["open"] == "buys" and alerts[1][2]["collapse"] == f"buy-{buy_id}"
    assert "GMK Favourite" in state["html"] and "GMK Other" not in state["html"]  # the mail too
    state["buys"] = [buy("f", "GMK Favourite", 1), buy("o", "GMK Other", 1)]
    sweep.run(db, s)
    sweep.run(db, s)
    assert [a[1] for a in alerts[2:]] == ["1 day left · Near Shop, Far Shop"]
    names = [b["name"] for b in groupbuys.find(db, TODAY, s.regions, "fav")]
    assert names == ["GMK Favourite"]
    groupbuys.favourite(db, buy_id, False)
    assert not groupbuys.find(db, TODAY, s.regions, "fav")


def test_a_favourite_is_owed_again_when_its_deadline_moves_and_waits_for_its_tracker(
    env, monkeypatch
):
    s, db, state = env
    alerts = []

    class Took(str):  # a channel refused and a phone took it: it arrived, so it is marked
        took = True

    monkeypatch.setattr(
        sweep.notify, "send", lambda *a, **k: alerts.append(a[2]) or Took("failed: a channel")
    )
    state["buys"] = [buy("f", "GMK Favourite", 5)]
    sweep.run(db, s)
    groupbuys.favourite(db, db.one("SELECT id FROM buys")["id"], True)
    sweep.run(db, s)
    sweep.run(db, s)
    assert len(alerts) == 1 and db.one("SELECT nudged FROM buys")["nudged"] == "soon"
    state["buys"] = None  # its list is down on the day the deadline moved: nothing is said
    db.run("UPDATE buys SET nudged = NULL")
    sweep.run(db, s)
    assert len(alerts) == 1
    db.run("UPDATE buys SET nudged = 'soon'")
    state["buys"] = [buy("f", "GMK Favourite", 6)]
    sweep.run(db, s)
    assert [a.split(" · ")[0] for a in alerts] == ["5 days left", "6 days left"]


def test_a_favourite_is_set_from_the_page_and_listed_on_its_own(env):
    s, db, _ = env
    groupbuys.store(
        db, [buy("f", "GMK Favourite", 20), buy("o", "GMK Other", 20)], TODAY.isoformat()
    )
    key = db.one("SELECT id FROM buys WHERE key = 'f'")["id"]
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "No favourites yet" in client.get("/buys?show=fav").text
    assert f'formaction="/buy/{key}/fav" name="fav" value="on"' in client.get("/buys").text
    for _ in range(2):  # a set, so a second press of an old page changes nothing
        went = client.post(f"/buy/{key}/fav", data={"fav": "on", "back": "fav"})
        assert went.url.path == "/buys" and went.url.query == b"show=fav"
        assert "GMK Favourite" in went.text and "GMK Other" not in went.text
    assert f'formaction="/buy/{key}/fav" name="fav" value="off"' in went.text
    client.post(f"/buy/{key}/fav", data={"fav": "off"})
    assert db.one("SELECT fav FROM buys WHERE id = ?", key)["fav"] == 0
    assert client.post(f"/buy/{key}/fav", data={"fav": "perhaps"}).status_code == 404
    assert client.post("/buy/999/fav", data={"fav": "on"}).status_code == 404
    assert client.post(f"/buy/{2**63}/fav", data={"fav": "on"}).is_client_error
    cross = client.post(f"/buy/{key}/fav", data={"fav": "on"}, headers={"origin": "https://x.test"})
    assert cross.status_code == 403 and db.one("SELECT fav FROM buys WHERE id = ?", key)["fav"] == 0


def test_a_tracker_that_fails_holds_back_only_its_own_buys(env, monkeypatch):
    s, db, state = env
    boards = [buy("b", "Example Board", 30)]

    def keyboards(_today):
        if not boards:
            raise TimeoutError("tracker down")
        return boards

    monkeypatch.setattr(
        groupbuys,
        "trackers",
        lambda _: {groupbuys.SOURCE: groupbuys.read, groupbuys.KEYBOARDS: keyboards},
    )
    state["buys"] = [buy("w", "GMK Wanted", 30)]
    sweep.run(db, s)
    groupbuys.favourite(db, db.one("SELECT id FROM buys WHERE key = 'w'")["id"], True)
    # The keyset list is down on the day its reminder is due; the shop and the boards are not.
    db.run("UPDATE buys SET ends = ? WHERE key = 'w'", buy("w", "", 1)["ends"])
    state["buys"] = None
    state["shop"].append(item("3"))
    boards.append(buy("n", "New Board", 20))
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy, 0 for you, 1 other new"]
    assert "New Board" in state["html"] and "GMK Wanted" not in state["html"]
    assert "KeycapLendar: FAILED (TimeoutError)" in runs.coverage(db, run_id)
    kept = db.one("SELECT called, gone FROM buys WHERE key = 'w'")
    assert tuple(kept) == (None, 0)
    names = [b["name"] for b in groupbuys.find(db, TODAY, s.regions)]
    assert names == ["GMK Wanted", "New Board", "Example Board"]  # its last list stays on the page
    # Both down: the shops alone make the mail, and nothing on the page is lost.
    boards.clear()
    state["shop"].append(item("4"))
    sweep.run(db, s)
    assert subject(state)[1:] == ["Endgame: 0 for you, 1 other new"]
    assert len(groupbuys.find(db, TODAY, s.regions)) == 3
    state["buys"] = [buy("w", "GMK Wanted", 1)]
    sweep.run(db, s)
    assert subject(state)[2:] == ["Endgame: 1 closing soon"]  # still owed, so it goes now


def test_an_edit_of_the_likes_from_an_old_page_is_refused_and_handed_back(env):
    s, db, _ = env
    db.put(sweep.LIKES, {"notes": "GMK sets", "never": ["Deskmat"], "kept": 1})
    client = TestClient(create_app(s, db), base_url=BASE, headers={"accept": "text/html"})
    was = sweep.likes_version(db.get(sweep.LIKES, {}))
    assert was in client.get("/likes").text
    # A save that changes one field leaves the other, and any key it does not know, as stored.
    assert sweep.save_likes(db, was, "GMK sets\r\nand SA", "deskmat")
    stored = {"notes": "GMK sets\nand SA", "never": ["Deskmat"], "kept": 1}
    assert db.get(sweep.LIKES, {}) == stored
    late = client.post("/likes", data={"was": was, "notes": "My late words", "never": "cable"})
    assert late.status_code == 409 and db.get(sweep.LIKES, {}) == stored
    assert "Your edits were not saved because Likes changed elsewhere." in late.text
    # Both are on the page: what was typed, to copy, and what is stored now, with its version.
    for words in ("My late words", "cable", "and SA", sweep.likes_version(stored)):
        assert words in late.text
    # Saving what is already there is no change, so another open page is still current.
    now = sweep.likes_version(stored)
    assert sweep.save_likes(db, now, "GMK sets\nand SA", "deskmat")
    assert sweep.likes_version(db.get(sweep.LIKES, {})) == now
    assert sweep.save_likes(db, now, "", "")
    assert sweep.likes(db) == {"notes": "", "never": []}


@pytest.mark.parametrize(
    "field, words", [("notes", "x" * 4001), ("never", ", ".join(f"w{n}" for n in range(201)))]
)
def test_likes_too_long_to_keep_are_refused_and_never_cut_short(env, field, words):
    s, db, _ = env
    db.put(sweep.LIKES, {"notes": "GMK sets", "never": ["deskmat"]})
    was = sweep.likes_version(db.get(sweep.LIKES, {}))
    client = TestClient(create_app(s, db), base_url=BASE)
    body = {"notes": "GMK sets", "never": "deskmat"} | {field: words}
    phone = client.put("/api/v1/likes", json=body | {"seen": was})
    assert phone.status_code == 400 and phone.json()["field"] == field
    assert "at most" in phone.json()["error"]
    page = client.post("/likes", data=body | {"was": was}, headers={"accept": "text/html"})
    assert page.status_code == 400 and words in page.text and "at most" in page.text
    assert client.post("/likes", data=body | {"was": was}).status_code == 400
    assert sweep.likes(db) == {"notes": "GMK sets", "never": ["deskmat"]}
    # As much as fits is kept whole.
    assert sweep.save_likes(db, was, "x" * 4000, ",".join(f"w{n}" for n in range(200)))
    assert len(sweep.likes(db)["notes"]) == 4000 and len(sweep.likes(db)["never"]) == 200


@pytest.mark.parametrize("never", ["a\nb, A ,, ", "a,b,a"])
def test_never_words_are_kept_as_a_list_however_they_are_typed(env, never):
    _, db, _ = env
    assert sweep.save_likes(db, sweep.likes_version({}), "", never)
    assert set(sweep.likes(db)["never"]) == {"a", "b"}


def test_closing_day_and_server_switch(env):
    s, db, state = env
    state["buys"] = [buy("w", "GMK Wanted", 0)]
    sweep.run(db, s)
    db.run("UPDATE buys SET fav=1, called='last', nudged='last'")
    client = TestClient(create_app(s, db), base_url=BASE)
    path = "/api/v1/reminders"
    assert client.get(path).json()["enabled"]
    assert client.put(path, json={"enabled": False, "seen": True}).is_success
    assert not groupbuys.due(db, TODAY, s.regions)[1]
    assert not groupbuys.nudges(db, TODAY, s.regions)
    assert client.put(path, json={"enabled": True, "seen": False}).is_success
    assert len(groupbuys.due(db, TODAY, s.regions)[1]) == 1
    assert len(groupbuys.nudges(db, TODAY, s.regions)) == 1
    db.run("UPDATE buys SET called='today', nudged='today'")
    assert not groupbuys.due(db, TODAY, s.regions)[1]
    assert not groupbuys.nudges(db, TODAY, s.regions)


def test_selected_group_buy_times(env):
    s, db, state = env
    state["buys"] = [buy("w", "GMK Wanted", 3)]
    sweep.run(db, s)
    db.run("UPDATE buys SET fav=1")
    client = TestClient(create_app(s, db), base_url=BASE)
    path = "/api/v1/reminders"
    assert client.put(path, json={"enabled": False, "seen": True, "window": "soon"}).is_success
    assert not groupbuys.nudges(db, TODAY, s.regions)
    assert not groupbuys.due(db, TODAY, s.regions)[1]
    on = {"enabled": True, "seen": False, "window": "three_days"}
    assert client.put(path, json=on).is_success
    assert groupbuys.nudges(db, TODAY, s.regions)[0]["reminder_stage"] == "three_days"
    sweep.run(db, s)
    assert db.one("SELECT called FROM buys")["called"] == "three_days"
    assert not groupbuys.due(db, TODAY, s.regions)[1]
