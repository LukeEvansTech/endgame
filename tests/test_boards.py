"""Keyboard calendars use synthetic projects and dates."""

import datetime as dt
import json
import sqlite3
from urllib.parse import parse_qsl, urlsplit

import pytest
from endgame import boards, config, groupbuys, sweep, web
from endgame.db import open_db
from fastapi.testclient import TestClient
from fieldkit import collect, runs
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
        "id": 1,
        "title": "Example Keyboard Kit (Group Buy)",
        "handle": "example",
        "product_type": "Keyboard Kit",
        "tags": ["Live GB"],
        "published_at": day(-1),
    }
    catalogs = {
        boards.SHOPS[boards.PT][0]: [
            product,
            product | {"id": 2, "title": "Example Keyboard Kit Addons (Group Buy)"},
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
    assert "Example TKL" not in client.get("/buys").text
    assert "Example Caps" not in client.get("/buys?kind=keyboard").text
    assert "Other" not in client.get("/buys?kind=keycap").text
    assert client.get("/buys?kind=unknown").status_code == 404
    path = "/buys?show=interest&kind=keyboard"
    assert "Example TKL" in client.get(path).text
    assert "Example TKL" not in client.get("/buys?show=coming").text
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
    assert "Example TKL" in client.get("/buys?show=coming&kind=keyboard").text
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
    assert "Example TKL" in client.get("/buys?show=closing&kind=keyboard").text
    groupbuys.combine(db, {boards.PT: []}, day(0))
    assert "Example TKL" not in client.get(path).text
    assert not groupbuys.find(db, TODAY, s.regions, "mine")


def listing(name, age=0, **more):
    """A product in a shop's feed, published ``age`` days ago."""
    base = {"id": name, "title": name, "handle": boards.identity(name), "product_type": "Switches"}
    return base | {"tags": [], "published_at": day(-age)} | more


def switches(count):
    return [listing(f"Switch {n}") for n in range(count)]


def kit(name, age=300):
    """A board on sale at KBDfans from a week ago to a month from now."""
    start, end = (f"{TODAY + dt.timedelta(days=n):%b %d, %Y}" for n in (-7, 30))
    more = {"tags": ["Live", "Group Buy"], "body_html": f"{start} - {end}"}
    return listing(name, age, product_type="Keyboard", **more)


def serve(monkeypatch, feed, broken=0):
    """A shop's feed, cut into pages as Shopify does. Page ``broken`` is refused. Returns the
    numbers of the pages asked for."""
    asked = []

    def fetch(url, _label=""):
        query = dict(parse_qsl(urlsplit(url).query))
        size, number = int(query["limit"]), int(query.get("page", 1))
        asked.append(number)
        if number == broken:
            raise collect.CollectError("HTTP 429")
        return json.dumps({"products": feed[size * (number - 1) : size * number]}).encode()

    monkeypatch.setattr(boards.sources, "fetch", fetch)
    return asked


def gone(db):
    return {r["name"]: r["gone"] for r in db.all("SELECT name, gone FROM buys")}


def sweep_kb(db, monkeypatch, feed, broken=0, first=None):
    """One sweep's read of KBDfans. The shop's own read hands over the first page, which is
    ``first`` when the feed has changed since."""
    if not db.get("keyboard_feeds", {}):  # as after a tracker's first read
        db.put("keyboard_feeds", {groupbuys.KEYBOARDS: []})
    asked = serve(monkeypatch, feed, broken)
    catalogs = {boards.SHOPS[boards.KB][0]: (first or feed)[: boards.PAGE]}
    monkeypatch.setattr(
        groupbuys, "trackers", lambda _: {boards.KB: boards.readers(catalogs)[boards.KB]}
    )
    monkeypatch.setattr(sweep.images, "download", lambda *_, **__: "")
    run_id = runs.start(db, "test")
    sweep.read_buys(db, config.load(), run_id, 0, catalogs)
    row = db.one("SELECT count, error, partial FROM run_sources WHERE run_id = ?", run_id)
    return asked, tuple(row)


@pytest.mark.parametrize("before, pages", [(249, [2]), (250, [2]), (600, [2, 3])])
def test_a_board_past_the_first_250_products_is_read_and_not_retired(
    calendar, monkeypatch, before, pages
):
    _, db = calendar
    sweep_kb(db, monkeypatch, [kit("Example 65")])
    assert gone(db) == {"Example 65": 0}
    asked, row = sweep_kb(db, monkeypatch, switches(before) + [kit("Example 65")])
    assert asked == pages
    assert row == (1, None, 0)
    assert gone(db) == {"Example 65": 0}
    sweep_kb(db, monkeypatch, switches(before + 1))  # the whole feed, without it
    assert gone(db) == {"Example 65": 1}


def test_a_product_withdrawn_between_two_pages_cannot_hide_a_board(calendar, monkeypatch):
    _, db = calendar
    before = switches(250) + [kit("Example 65"), listing("Last")]
    sweep_kb(db, monkeypatch, before)
    # With two gone the board is the 249th, on neither page.
    assert sweep_kb(db, monkeypatch, before[2:], first=before) == ([2], (0, None, 1))
    assert gone(db) == {"Example 65": 0}
    # One published in between moves the rest down: read twice, counted once.
    before = switches(249) + [kit("Example 65"), listing("Last")]
    after = [listing("Newest"), *before]
    assert sweep_kb(db, monkeypatch, after, first=before) == ([2], (1, None, 0))


def test_a_failed_later_page_is_a_failed_read_and_retires_nothing(calendar, monkeypatch):
    _, db = calendar
    sweep_kb(db, monkeypatch, [kit("Example 65")])
    feed = switches(250) + [kit("Example 65")]
    assert sweep_kb(db, monkeypatch, feed, broken=2)[1] == (None, "CollectError", 0)
    assert gone(db) == {"Example 65": 0}


@pytest.mark.parametrize("limit, value, asked", [("PAGES", 2, [2]), ("SECONDS", -1, [])])
def test_a_read_a_limit_cut_is_partial_and_retires_nothing(
    calendar, monkeypatch, limit, value, asked
):
    _, db = calendar
    sweep_kb(db, monkeypatch, [kit("Example 65")])
    monkeypatch.setattr(boards, limit, value)
    feed = [kit("New 75"), *switches(600), kit("Example 65")]
    for _ in range(2):  # a second cut read keeps it too
        assert sweep_kb(db, monkeypatch, feed) == (asked, (1, None, 1))
        assert gone(db) == {"Example 65": 0, "New 75": 0}


def test_a_shop_read_by_age_stops_at_the_page_that_passes_it(monkeypatch):
    feed = switches(300) + [listing(f"Old {n}", age=101) for n in range(500)]
    asked = serve(monkeypatch, feed)
    assert boards.vendor(boards.UNI, day(0), {}) == []
    assert asked == [1, 2]


def test_a_board_kept_from_an_earlier_read_is_not_counted_as_seen(calendar):
    """So no mail and no reminder goes out for a board this sweep did not read."""
    _, db = calendar
    groupbuys.combine(db, {boards.KB: [board("Example 65")]}, day(0))
    seen = groupbuys.combine(db, {boards.KB: boards.Cut([board("New 75")])}, day(0))
    assert seen == {boards.identity("New 75")}
