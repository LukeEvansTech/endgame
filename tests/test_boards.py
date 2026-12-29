"""Keyboard calendars use synthetic projects and dates."""

import json
import sqlite3

import pytest
from endgame import boards, config, groupbuys, web
from endgame.db import open_db
from fastapi.testclient import TestClient
from test_app import BASE, TODAY, buy, day


@pytest.fixture
def calendar(tmp_path, monkeypatch):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    monkeypatch.setenv("ENDGAME_PUBLIC_URL", BASE)
    s = config.load()
    return s, open_db(s.common.db_path)


def board(name, shop=boards.PT, start=-2, end=5):
    return boards.entry(
        name,
        "https://example.test/products/" + boards.identity(name),
        (day(start), day(end)),
        day(0),
        shop=shop,
    )


def test_shop_windows_do_not_treat_a_delivery_estimate_as_a_launch(monkeypatch):
    assert boards.window("December 23 - January 5, 2027") == ("2026-12-23", "2027-01-05")
    assert boards.window("Dec 15th, 2026 – Jan 15th, 2027") == ("2026-12-15", "2027-01-15")
    assert boards.window("Expected delivery Q2 2027") == ("", "")
    product = {
        "title": "Example Keyboard Kit (Group Buy)",
        "handle": "example",
        "product_type": "Keyboard Kit",
        "tags": ["Live GB"],
        "published_at": day(-1),
    }
    catalogs = {
        boards.SHOPS[boards.PT][0]: [
            product,
            product | {"title": "Example Keyboard Kit Addons (Group Buy)"},
        ]
    }
    page = b"Group Buy start date:&nbsp;<time>Dec 24, 2026</time> Group Buy end date: Jan 4, 2027"
    monkeypatch.setattr(boards.sources, "fetch", lambda _: page)
    rows = boards.vendor(boards.PT, day(0), catalogs)
    assert len(rows) == 1 and rows[0]["name"] == "Example"
    assert (rows[0]["launch"], rows[0]["ends"]) == ("2026-12-24", "2027-01-04")
    page = b"Unavailable"
    with pytest.raises(ValueError):
        boards.vendor(boards.PT, day(0), catalogs)
    product["tags"] = ["Closed GB"]
    assert not boards.vendor(boards.PT, day(0), catalogs)[0]["live"]


def test_community_sources_keep_interest_checks_separate(monkeypatch):
    page = (
        b'<span id="msg_123"><a href="index.php?topic=42.0">[IC] Example TKL | 80% board</a></span>'
    )
    page += page.replace(b"Example TKL", b"GMK Example")
    monkeypatch.setattr(boards.sources, "fetch", lambda _: page)
    assert [r["name"] for r in boards.geek(day(0))] == ["Example TKL"]
    page = page.replace(b"[IC]", b"[GB]").replace(b"80% board", b"Dec 25 - Jan 15, 2027")
    assert boards.geek(day(0), False)[0]["ends"] == "2027-01-15"
    projects = [
        {
            "category": "KEYBOARDS",
            "status": "GROUP_BUY",
            "title": "Example | Dates",
            "slug": "example",
            "gbStartDate": "$D" + day(1) + "T00:00:00Z",
            "gbEndDate": "$D" + day(9),
        }
    ]
    chunk = json.dumps(json.dumps({"initialProjects": projects}, separators=(",", ":")))
    pages = {
        boards.ATLAS: f"<script>self.__next_f.push([1,{chunk}])</script>",
        boards.KEEB: 'const GBS = [{"name":"One","phase":"IC","vendorUrl":"javascript:bad","closeDate":"TBD"}];',
        boards.UPDATES: "<span>KEYBOARDS</span><h3>Two</h3>Group Buy Date: Jan 2, 2027 - Jan 30, 2027</summary>",
    }
    monkeypatch.setattr(boards.collect, "http_get", pages.__getitem__)
    assert boards.atlas(day(0))[0]["launch"] == day(1)
    assert boards.keeb(day(0))[0]["url"] == ""
    assert boards.updates(day(0))[0]["ends"] == "2027-01-30"


def test_keyboard_snapshot_and_buys_are_saved_together(calendar):
    _, db = calendar
    original = [board("Example 65"), board("Other 80")]
    groupbuys.combine(db, {boards.PT: original}, day(0))
    db.run("UPDATE buys SET called = 'soon', nudged = 'soon'")
    rows = db.all("SELECT * FROM buys ORDER BY id")
    assert len(rows) == 2
    saved = db.get("keyboard_feeds", None)
    db.run(
        "CREATE TRIGGER refuse_snapshot BEFORE UPDATE ON kv "
        "WHEN NEW.key = 'keyboard_feeds' BEGIN SELECT RAISE(ABORT, 'snapshot'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="snapshot"):
        groupbuys.combine(db, {boards.PT: [board("Example 65", end=9)]}, day(0))
    assert db.all("SELECT * FROM buys ORDER BY id") == rows
    assert db.get("keyboard_feeds", None) == saved


def test_one_vote_and_one_deadline_across_shops_and_failed_reads(calendar):
    s, db = calendar
    uk = board("Example 65")
    us = board("Example65", boards.DIV, end=9) | {"url": "https://us.example/products/65"}
    us["vendors"][0]["url"] = us["url"]
    tracker = board("Different title", boards.PT, end=12)
    tracker["vendors"] = uk["vendors"] + us["vendors"]
    groupbuys.combine(db, {"tracker": [tracker], boards.PT: [uk], boards.DIV: [us]}, day(0))
    found = groupbuys.find(db, TODAY, s.regions)
    assert len(found) == 1 and found[0]["days"] == 5 and found[0]["link"] == uk["url"]
    assert len(found[0]["vendors"]) == 2
    groupbuys.rate(db, found[0]["id"], "good")
    assert not groupbuys.combine(db, {boards.DIV: [us]}, day(0))
    assert groupbuys.find(db, TODAY, s.regions, "mine")[0]["days"] == 5
    groupbuys.combine(db, {boards.PT: [uk | {"live": False, "ends": ""}]}, day(0))
    assert not groupbuys.find(db, TODAY, s.regions)
    groupbuys.combine(db, {"tracker": [tracker]}, day(0))
    assert not groupbuys.find(db, TODAY, s.regions)
    groupbuys.combine(db, {boards.PT: [uk]}, day(0))
    assert groupbuys.find(db, TODAY, s.regions, "mine")[0]["id"] == found[0]["id"]


def test_filters_and_rating_follow_a_board_from_interest_to_sale(calendar):
    s, db = calendar
    idea = boards.entry(
        "Example TKL", "https://example.test/topic", ("", ""), day(0), interest=True
    )
    groupbuys.store(db, [buy("caps", "Example Caps", 2)], day(0))
    groupbuys.combine(db, {"forum": [idea], boards.PT: [board("Other", end=14)]}, day(0))
    client = TestClient(web.create_app(s, db), base_url=BASE)
    assert "Example TKL" not in client.get("/").text
    assert "Example Caps" not in client.get("/?kind=keyboard").text
    assert "Other" not in client.get("/?kind=keycap").text
    assert client.get("/?kind=unknown").status_code == 404
    path = "/?show=interest&kind=keyboard"
    assert "Example TKL" in client.get(path).text
    assert "Example TKL" not in client.get("/?show=coming").text
    key, rev = db.one("SELECT id,vote_rev FROM buys WHERE interest=1")
    response = client.post(
        f"/buy/{key}/want",
        data={"back": "interest", "kind": "keyboard", "rating": "good", "version": rev},
        follow_redirects=False,
    )
    assert response.headers["location"] == path + f"#buy-{key}"
    assert groupbuys.due(db, TODAY, s.regions) == ([], [])
    sale = board("Example TKL", start=2, end=7)
    groupbuys.combine(db, {boards.PT: [sale]}, day(0))
    assert "Example TKL" in client.get("/?show=coming&kind=keyboard").text
    assert "Example TKL" not in client.get(path).text
    new, closing = groupbuys.due(db, TODAY, s.regions)
    assert not closing and [r["id"] for r in new] == [key]
    groupbuys.sent(db, new, [])
    groupbuys.combine(db, {boards.PT: [sale | {"launch": day(0)}]}, day(0))
    new, closing = groupbuys.due(db, TODAY, s.regions)
    assert not new and not closing  # a rating alone is not a reminder
    groupbuys.favourite(db, key, True)
    _, closing = groupbuys.due(db, TODAY, s.regions)
    assert [r["id"] for r in closing] == [key]
    assert "Example TKL" in client.get("/?show=closing&kind=keyboard").text
    groupbuys.combine(db, {boards.PT: []}, day(0))
    assert "Example TKL" not in client.get(path).text
    assert not groupbuys.find(db, TODAY, s.regions, "mine")
