"""A broken page must leave the last complete group-buy snapshot intact."""

import json

import pytest
from endgame import config, groupbuys, sweep
from endgame.db import open_db
from fieldkit import runs
from test_app import TODAY, buy, day, doc


@pytest.mark.parametrize(
    "last",
    [
        {"documents": [], "nextPageToken": "continue"},
        {"documents": [doc("other")], "nextPageToken": 123},
        {"documents": [doc("other")], "nextPageToken": " "},
        {"documents": [doc("other")], "nextPageToken": "cursor/1?"},
        {"error": "incomplete"},
    ],
)
def test_a_broken_continuation_never_retires_a_group_buy_or_stores_the_first_page(
    tmp_path, monkeypatch, last
):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    s = config.load()
    db = open_db(s.common.db_path)
    groupbuys.store(db, [buy("kept", "GMK Kept", 10)], TODAY.isoformat())
    asked = []
    first = doc("new", profile="SA", colorway="New", gbLaunch=day(1), gbEnd="")

    def page(url):
        asked.append(url)
        if len(asked) == 1:
            return json.dumps({"documents": [first], "nextPageToken": "cursor/1?"})
        return json.dumps(last)

    monkeypatch.setattr(groupbuys.collect, "http_get", page)
    run = runs.start(db)
    assert not sweep.read_buys(db, s, run, 0)
    assert len(asked) == 2 and asked[-1].endswith("&pageToken=cursor%2F1%3F")
    assert runs.finish(db, run) == "failed"
    assert [tuple(row) for row in db.all("SELECT name, gone FROM buys")] == [("GMK Kept", 0)]


def test_the_two_group_buy_walks_can_use_the_same_token_and_end_with_an_empty_page(monkeypatch):
    calls = []

    def page(url):
        calls.append(url)
        if "pageToken" in url:
            return "{}"
        row = doc("soon", profile="SA", colorway="Soon", gbLaunch=day(1), gbEnd="")
        if "desc" in url:
            row = doc("open", profile="GMK", colorway="Open", gbEnd=day(2))
        return json.dumps({"documents": [row], "nextPageToken": "next"})

    monkeypatch.setattr(groupbuys.collect, "http_get", page)
    assert {b["key"] for b in groupbuys.read(TODAY.isoformat())} == {"soon", "open"}
    assert len(calls) == 4


def test_unique_continuations_never_expand_the_page_budget(monkeypatch):
    calls = []

    def page(url):
        calls.append(url)
        row = doc("soon", profile="SA", colorway="Soon", gbLaunch=day(1), gbEnd="")
        return json.dumps({"documents": [row], "nextPageToken": str(len(calls))})

    monkeypatch.setattr(groupbuys.collect, "http_get", page)
    with pytest.raises(ValueError, match="list did not end"):
        groupbuys.read(TODAY.isoformat())
    assert len(calls) == groupbuys.PAGES
