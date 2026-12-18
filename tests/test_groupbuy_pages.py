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
    monkeypatch.setattr(groupbuys, "trackers", lambda _: {groupbuys.SOURCE: groupbuys.read})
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


def test_keyboard_tracker_uses_vendor_links_and_keeps_unknown_dates_unknown(monkeypatch):
    board = {
        "id": "board",
        "name": "Example 65",
        "type": "keyboard",
        "kind": "gb",
        "added": day(-2),
        "vendors": [{"n": "Shop", "r": "UK", "u": "https://example.test/board"}],
    }
    data = {
        "updated": day(-1),
        "items": [
            board,
            board | {"kind": "preorder"},
            board | {"type": "keycaps"},
            board | {"kind": "ic"},
            board | {"added": day(-31)},
            board | {"id": "later", "start": day(3), "end": day(20)},
            board | {"id": "past", "end": day(-1)},
        ],
    }
    monkeypatch.setattr(
        groupbuys.collect,
        "http_get",
        lambda _: f'<script id="agb-data">{json.dumps(data)}</script>',
    )
    boards = groupbuys.keyboards(day(0))
    assert len(boards) == 3
    first, later, past = boards[0], boards[1], boards[2]
    assert first["launch"] == first["ends"] == "" and first["live"]
    assert first["vendors"] == [{"name": "Shop", "region": groupbuys.UK, "url": first["url"]}]
    assert later["launch"] == day(3) and later["ends"] == day(20)
    assert not past["live"]
    data["updated"] = day(-31)
    with pytest.raises(ValueError):
        groupbuys.keyboards(day(0))
    data.update(updated=day(0), items=[])
    with pytest.raises(ValueError):
        groupbuys.keyboards(day(0))


def test_the_list_is_walked_from_both_ends_and_a_vague_launch_does_not_hold_a_buy_back(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    s = config.load()
    db = open_db(s.common.db_path)
    asked = []

    def page(url):
        asked.append(url.split("orderBy=")[1])
        if "pageToken=two" in url:  # the undated end's second page reaches the dated
            docs = [
                doc("u2", profile="KAT", colorway="Later", gbLaunch=f"December {TODAY.year + 1}")
            ]
            docs += [doc("old", profile="GMK", colorway="Long Gone", gbEnd="2020-02-22")]
        elif "desc" in url:
            docs = [doc("o", profile="GMK", colorway="Open", gbLaunch="Q4 2020", gbEnd=day(3))]
            docs += [doc("c", profile="GMK", colorway="Closed", gbEnd=day(-2))]
        else:
            docs = [doc("u1", profile="SA", colorway="Soon", gbLaunch=day(20), gbEnd="")]
        return json.dumps({"documents": docs, "nextPageToken": "two"})

    monkeypatch.setattr(groupbuys.collect, "http_get", page)
    buys = groupbuys.read(TODAY.isoformat())
    assert asked == ["gbEnd", "gbEnd&pageToken=two", "gbEnd%20desc"]
    assert sorted(b["key"] for b in buys if b["live"]) == ["o", "u1", "u2"]
    groupbuys.store(db, buys, TODAY.isoformat())
    assert [b["name"] for b in groupbuys.find(db, TODAY, s.regions)] == ["GMK Open"]
    coming = [b["when"] for b in groupbuys.find(db, TODAY, s.regions, "coming")]
    assert f"Opens December {TODAY.year + 1}" in coming and len(coming) == 2
    monkeypatch.setattr(groupbuys.collect, "http_get", lambda url: page("orderBy=gbEnd"))
    with pytest.raises(ValueError):  # a list that never ends is a failed read
        groupbuys.read(TODAY.isoformat())
