"""Listings the model did not rank at first: shown at once, and asked about again by later sweeps.
Every record is made up."""

import dataclasses

import pytest
from endgame import judge, sweep
from endgame.db import open_db
from test_app import buy, env, item, subject

__all__ = ["env"]  # the fixture, used by name


def test_a_listing_the_model_did_not_reach_is_shown_at_once_and_ranked_by_a_later_sweep(env):
    s, db, state = env
    s = dataclasses.replace(s, judge_cap=2)
    sweep.run(db, s)
    state["shop"] += [item(k, f"GMK {k}") for k in "abc"]
    state["like"] = {"GMK a": (3, "a GMK set"), "GMK c": (2, "past the cap")}  # none for b
    sweep.run(db, s)

    def liked():
        return {r["key"]: r["liked"] for r in db.all("SELECT * FROM listings WHERE judged > ''")}

    assert liked() == {"a": 3, "b": 0, "c": 0}
    assert subject(state) == ["Endgame: 1 for you, 2 other new"]
    state["like"]["GMK b"] = (1, "the model is back")
    db.run("UPDATE listings SET first_seen = '2020-01-01' WHERE key = 'c'")  # off the New page
    sweep.run(db, s)
    assert liked() == {"a": 3, "b": 1, "c": 0}
    db.run("UPDATE listings SET first_seen = datetime('now') WHERE key = 'c'")
    state["shop"] += [item(k, f"GMK {k}") for k in "de"]
    state["like"] |= {"GMK d": (1, "new"), "GMK e": (1, "new")}
    sweep.run(db, s)  # what is new goes before what is owed
    assert liked() == {"a": 3, "b": 1, "c": 0, "d": 1, "e": 1}
    sweep.run(db, s)
    assert liked()["c"] == 2 and len(state["sent"]) == 2  # mailed once, as the others were


def test_owed_listings_share_the_cap_take_turns_and_obey_never_words(env, monkeypatch):
    s, db, state = env
    s = dataclasses.replace(s, judge_cap=2)
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    asked = []

    def silent(_db, _model, _owned, _notes, told, _photo):
        asked.append(told["name"])

    monkeypatch.setattr(sweep.judge, "listing", silent)
    db.run("UPDATE buys SET judged = NULL")
    state["shop"] += [item(k, f"GMK {k}") for k in "abc"]
    state["mail"] = "failed: SMTPConnectError"
    sweep.run(db, s)
    sweep.run(db, s)  # still new, as the mail failed: each is asked about once, not as owed too
    assert asked == ["GMK a", "GMK b"] * 2
    state["mail"] = "sent"
    sweep.run(db, s)
    # A second apart, as sweeps are: c was never reached, so is the longest without an answer.
    db.run("UPDATE listings SET judged = datetime('now', '-1 day') WHERE key IN ('a', 'c')")
    asked.clear()
    sweep.run(db, s)
    assert asked == ["GMK a", "GMK c"]  # the cap is spent, so the group buy waits
    db.put(sweep.LIKES, {"notes": "", "never": ["a", "b"]})
    asked.clear()
    sweep.run(db, s)
    assert asked == ["GMK c", "GMK Old"]
    hidden = db.all("SELECT key FROM listings WHERE dropped = 1 ORDER BY key")
    assert [r["key"] for r in hidden] == ["a", "b"]


@pytest.fixture
def answers(monkeypatch):
    """What the model says of each listing by name, None for a failure, and who it was asked about."""
    given, asked = {}, []

    def listing(_db, _model, _owned, _notes, told, _photo):
        asked.append(told["name"])
        return judge.verdict(given.get(told["name"]))

    monkeypatch.setattr(sweep.judge, "listing", listing)
    return given, asked


def test_a_zero_without_a_reason_is_an_answer_and_a_failure_is_not(env, answers):
    s, db, state = env
    given, asked = answers
    sweep.run(db, s)
    state["shop"] += [item(k, f"GMK {k}") for k in "abc"]
    given["GMK a"] = {"like": 0, "reason": ""}
    given["GMK b"] = {"like": 0, "reason": "close to one of his"}  # cannot be put right: left out
    sweep.run(db, s)
    assert asked == ["GMK a", "GMK b", "GMK c"]
    rows = db.all("SELECT liked, reason FROM listings WHERE judged IS NOT NULL")
    assert [tuple(r) for r in rows] == [(0, "")] * 3  # all look the same on the page
    asked.clear()
    sweep.run(db, s)
    assert asked == ["GMK c"]
    given["GMK c"] = {"like": 0, "reason": ""}
    sweep.run(db, s)
    asked.clear()
    sweep.run(db, s)
    assert not asked


def test_a_listing_still_new_whose_second_ask_fails_is_owed_again(env, answers):
    s, db, state = env
    given, asked = answers
    sweep.run(db, s)
    state["shop"].append(item("a", "GMK a"))
    given["GMK a"], state["mail"] = {"like": 0, "reason": ""}, "failed: SMTPConnectError"
    sweep.run(db, s)
    given["GMK a"], state["mail"] = None, "sent"
    sweep.run(db, s)
    asked.clear()
    sweep.run(db, s)
    assert asked == ["GMK a"]


def test_a_database_from_before_the_ranked_column_keeps_what_the_model_said(env, answers):
    s, db, state = env
    given, asked = answers
    sweep.run(db, s)
    state["shop"] += [item(k, f"GMK {k}") for k in "abcd"]
    sweep.run(db, s)
    if any(r["name"] == "ranked" for r in db.all("PRAGMA table_info(listings)")):
        db.run("ALTER TABLE listings DROP COLUMN ranked")
    db.run("UPDATE listings SET reason = 'not your thing' WHERE key = 'a'")
    db.run("UPDATE listings SET reason = 'close to one of his' WHERE key = 'b'")
    db.run("UPDATE listings SET liked = 2 WHERE key = 'c'")
    db = open_db(s.common.db_path)
    said = {r["key"]: (r["liked"], r["reason"]) for r in db.all("SELECT * FROM listings")}
    assert said["a"] == (0, "not your thing") and said["b"] == (0, "") and said["c"] == (2, "")
    # Nothing tells what d was, an answer or a failure, so it is asked about until it has one.
    given["GMK d"] = {"like": 0, "reason": ""}
    asked.clear()
    sweep.run(db, s)
    sweep.run(open_db(s.common.db_path), s)
    assert asked == ["GMK d"]
