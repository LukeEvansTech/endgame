"""The Reports page: each section's figures on a small invented collection, and its empty words.
``tests/fixtures/phone/reports.json`` is the phone's exact answer to the same data; every name,
shop and price here is made up."""

import datetime as dt
import functools

import pytest
from endgame import collection, config, reports
from endgame.db import open_db
from endgame.web import create_app
from fastapi.testclient import TestClient
from test_phone import same

NOW = dt.datetime(2026, 3, 18, 12, tzinfo=dt.timezone.utc)  # a Wednesday
RECORDS = [
    {"id": "K1", "item": "Board One", "category": "keyboard", "vendor": "Sample Keys"}
    | {"date": "2024-05-01", "gbp_paid": 400, "state": "received"},
    {"id": "K2", "item": "Board Two", "category": "keyboard", "vendor": "Example Works"}
    | {"date": "2025-01-10", "gbp_paid": 600, "gbp_is_estimate": True}
    | {"state": "chase: not shipped", "seller_status": "ordered"},
    {"id": "K3", "item": "GMK Made Up", "category": "keycaps", "vendor": "Example Caps"}
    | {"date": "2025-12-20", "gbp_paid": 145, "gbp_is_estimate": True}
    | {"state": "group buy, not yet shipped", "seller_status": "paid"},
    # on order with no price and no date: in the count, in no sum and not in the table
    {"id": "K4", "item": "Linear Sample switches", "category": "switches"}
    | {"vendor": "Sample Keys", "state": "chase: not shipped"},
    {"id": "K5", "item": "Cancelled Board", "category": "keyboard", "date": "2025-06-01"}
    | {"gbp_paid": 300, "state": "cancelled"},
    {"id": "K6", "item": "Cancelled Caps", "category": "keycaps", "state": "cancelled"},
    {"id": "K7", "item": "Refunded Plate", "category": "plate", "date": "2025-07-01"}
    | {"gbp_paid": 50, "gbp_is_estimate": True, "state": "refunded"},
    {"id": "K8", "item": "Sample Plate", "category": "plate", "date": "2022-02-02"}
    | {"gbp_paid": 40, "state": "received"},
    # received in the dataset, lost on the phone: the phone's word is the later one
    {"id": "K9", "item": "Lost Caps", "category": "keycaps", "date": "2024-08-08"}
    | {"gbp_paid": 120, "state": "received"},
    {"id": "K10", "item": "Desk mat", "vendor": "Sample Keys", "date": "2026-03-10"}
    | {"gbp_paid": 20, "state": "check: shipped, no delivery record", "seller_status": "shipped"},
]
UP = "2026-03-17 08:00:00"  # still on the list at the last sweep
BUYS = [  # source, key, name, launch, first seen, last seen, interest, gone
    ("alexotos", "a1", "Example Board", "2026-02-10", "2026-02-03 08:00:00", UP, 0, 0),
    # the same sale as another shop listed it, joined since: one launch, not two
    ("alexotos", "a4", "Example Board keyboard kit", "2026-02-10", "2026-02-04 08:00:00")
    + ("2026-02-12 08:00:00", 0, 1),
    ("alexotos", "a2", "Example IC", "", "2026-02-03 08:00:00", UP, 1, 0),  # no sale yet
    ("alexotos", "a3", "Example Undated", "", "2026-02-04 08:00:00", UP, 0, 0),
    ("KeycapLendar", "k1", "GMK Example", "2026-01-15", "2026-01-20 08:00:00", UP, 0, 0),
    ("KeycapLendar", "k2", "GMK Sample", "2026-02", "2026-01-20 08:00:00", UP, 0, 0),
    # off the list after its launch, as a buy with no closing date is when it ends: it launched
    ("KeycapLendar", "k3", "GMK Ended", "2026-02-20", "2026-01-21 08:00:00")
    + ("2026-02-25 08:00:00", 0, 1),
    # off the list before its launch month: cancelled or put back, and no launch
    ("KeycapLendar", "k5", "GMK Withdrawn", "2026-04-10", "2026-01-21 08:00:00")
    + ("2026-02-25 08:00:00", 0, 1),
    ("KeycapLendar", "k4", "GMK Quarter", "Q2 2026", "2026-01-21 08:00:00", UP, 0, 0),
]
BASELINED = [("Sample Keys", "2026-02-24 09:05:00"), ("Example Caps", "2026-03-05 09:05:00")]
LISTINGS = [  # shop, key, first seen, judged, dropped
    ("Sample Keys", "base", "2026-02-24 09:00:00", None, 0),  # the first read: a part week
    # a baseline's listing that a sample sweep judged later is a baseline's all the same
    ("Sample Keys", "sampled", "2026-02-24 09:00:00", "2026-03-01 10:00:00", 0),
    ("Example Caps", "late", "2026-03-05 09:00:00", None, 0),  # a shop added later: its first read
    ("Sample Keys", "n1", "2026-03-03 09:00:00", "2026-03-03 09:01:00", 0),
    ("Sample Keys", "n2", "2026-03-03 09:00:00", None, 0),  # new, and not judged yet
    ("Sample Keys", "never", "2026-03-04 09:00:00", "2026-03-04 09:01:00", 1),  # a Never word
    ("Example Caps", "n3", "2026-03-10 09:00:00", "2026-03-10 09:01:00", 0),
    ("Sample Keys", "n4", "2026-03-17 09:00:00", "2026-03-17 09:01:00", 0),  # the week in progress
]
SWEEPS = ["2026-02-24 09:00:00", "2026-03-03 09:00:00", "2026-03-10 09:00:00"]


def sweep(db, started, shop=40, tracker=0):
    """A sweep, and what it read from a shop and from a group buy tracker."""
    run_id = db.run(
        "INSERT INTO runs (started, status, listings) VALUES (?, 'success', ?)",
        *(started, shop + tracker),
    )
    for name, count in (("Sample Keys", shop), ("KeycapLendar", tracker)):
        db.run(
            "INSERT INTO run_sources (run_id, name, count) VALUES (?, ?, ?)", run_id, name, count
        )


@pytest.fixture
def blank(tmp_path, monkeypatch):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    s = config.load()
    return s, open_db(s.common.db_path)


@pytest.fixture
def seeded(blank):
    _, db = blank
    collection.replace(db, RECORDS)
    assert collection.set_state(db, "K9", collection.LOST, collection.version(0, "received"))
    for source, key, name, launch, first, last, interest, gone in BUYS:
        db.run(
            "INSERT INTO buys (source, key, name, launch, first_seen, last_seen, interest, gone)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            *(source, key, name, launch, first, last, interest, gone),
        )
    for shop, at in BASELINED:
        db.run("INSERT INTO seen_sources (source, baselined) VALUES (?, ?)", shop, at)
    for shop, key, first, judged, dropped in LISTINGS:
        db.run(
            "INSERT INTO listings (source, key, name, url, first_seen, last_seen, judged, dropped)"
            " VALUES (?, ?, ?, 'https://shop.example/', ?, ?, ?, ?)",
            *(shop, key, f"Example {key}", first, first, judged, dropped),
        )
    for started in SWEEPS:
        sweep(db, started)
    return blank


def built(db, now=NOW):
    with db.tx() as con:
        return reports.build(con, now=now)


def section(db, title, now=NOW):
    return next(s for s in built(db, now) if s["title"] == title)


def drawn(one):
    """What a section has to draw, whatever its kind."""
    if one["kind"] == "trend":
        return [p for panel in one["panels"] for p in panel["points"]]
    return one["items"] if one["kind"] == "stats" else one["rows"]


def test_the_tiles_say_what_each_sum_stands_on(seeded):
    assert section(seeded[1], "Money outstanding")["items"] == [
        {
            "label": "On order",
            "value": "£765",
            "note": "4 pieces, 1 with no price, 2 estimated",
        },
        {
            "label": "On order for a year or more",
            "value": "£600",
            "note": "1 piece, 1 estimated, 1 more undated",
            "tone": "warn",
        },
        {"label": "In cancelled orders", "value": "£300", "note": "2 pieces, 1 with no price"},
        {"label": "In refunded orders", "value": "£50", "note": "1 piece, 1 estimated"},
        # the piece the phone marked lost, whatever the dataset still says of it
        {"label": "At risk in lost orders", "value": "£120", "note": "1 piece", "tone": "bad"},
    ]


def test_a_tile_with_no_piece_says_none(blank):
    _, db = blank
    collection.replace(db, [RECORDS[1]])
    assert section(db, "Money outstanding")["items"][2:] == [
        {"label": "In cancelled orders", "value": "none", "note": "no pieces"},
        {"label": "In refunded orders", "value": "none", "note": "no pieces"},
        {"label": "At risk in lost orders", "value": "none", "note": "no pieces"},
    ]


def test_a_sum_of_no_price_at_all_is_unknown_and_not_nothing(blank):
    _, db = blank
    collection.replace(db, [RECORDS[3]])
    assert section(db, "Money outstanding")["items"][:2] == [
        {"label": "On order", "value": "unknown", "note": "1 piece, 1 with no price"},
        # with no date bought it may be a year old or a day: the tile says it cannot tell
        {
            "label": "On order for a year or more",
            "value": "none",
            "note": "no pieces, 1 more undated",
        },
    ]


def test_a_year_on_order_starts_on_the_anniversary(blank):
    _, db = blank
    collection.replace(
        db,
        [
            {"id": f"P{day}", "item": "Piece", "date": f"2025-03-{day}", "gbp_paid": day}
            | {"state": "chase: not shipped"}
            for day in (18, 19)
        ],
    )
    assert section(db, "Money outstanding")["items"][1] == {
        "label": "On order for a year or more",
        "value": "£18",
        "note": "1 piece",
        "tone": "warn",
    }
    assert [r[1] for r in section(db, "Oldest orders")["rows"]] == [
        "18 Mar 2025, 1 year ago",
        "19 Mar 2025, 11 months ago",
    ]


def test_spend_by_kind_leaves_out_cancelled_and_refunded_orders(seeded):
    one = section(seeded[1], "Spend by kind")
    assert [(r["label"], r["value"], r["text"]) for r in one["rows"]] == [
        ("keyboard", 1000, "£1,000 · 2 pieces"),
        ("keycaps", 265, "£265 · 2 pieces"),  # the lost set was paid for
        ("plate", 40, "£40 · 1 piece"),
        ("no kind set", 20, "£20 · 1 piece"),
    ]
    assert one["note"] == (
        "Covers 6 of 7 pieces: the ones with a price paid. 2 of those prices are estimates."
        " Cancelled and refunded orders are left out."
    )


def test_spend_by_year_is_in_year_order_with_the_empty_year(seeded):
    one = section(seeded[1], "Spend by year")
    assert [(r["label"], r["text"]) for r in one["rows"]] == [
        ("2022", "£40 · 1 piece"),
        ("2023", "£0 · 0 pieces"),
        ("2024", "£520 · 2 pieces"),
        ("2025", "£745 · 2 pieces"),
        ("2026", "£20 · 1 piece so far"),
    ]
    assert one["note"].startswith("Covers 6 of 7 pieces: the ones with a price paid and a date")


def test_the_oldest_orders_are_the_open_ones_by_the_date_bought(seeded):
    one = section(seeded[1], "Oldest orders")
    assert one["head"] == ["Piece", "Bought", "Seller", "Status"]
    assert one["rows"] == [
        ["Board Two", "10 Jan 2025, 1 year ago", "Example Works", "ordered"],
        ["GMK Made Up", "20 Dec 2025, 2 months ago", "Example Caps", "paid"],
        ["Desk mat", "10 Mar 2026, 8 days ago", "Sample Keys", "shipped"],
    ]
    assert one["note"].startswith("The 3 bought longest ago of 4 pieces on order.")
    assert one["note"].endswith("no arrival date is recorded. 1 more has no date bought.")


def test_the_table_stops_at_the_ten_oldest(blank):
    _, db = blank
    collection.replace(
        db,
        [
            {"id": f"P{n}", "item": f"Piece {n:02}", "date": f"2025-01-{n:02}"}
            | {"state": "chase: not shipped"}
            for n in range(1, 13)
        ],
    )
    one = section(db, "Oldest orders")
    assert [r[0] for r in one["rows"]] == [f"Piece {n:02}" for n in range(1, 11)]
    assert one["note"].startswith("The 10 bought longest ago of 12 pieces on order.")


def test_group_buys_are_counted_by_launch_month_and_kind(seeded):
    one = section(seeded[1], "Group buys by month")
    assert [(r["label"], r["value"]) for r in one["rows"]] == [
        ("Jan 2026 keycaps", 1),
        ("Feb 2026 keyboards", 1),
        ("Feb 2026 keycaps", 2),  # with the one that left the list once it had launched
    ]
    assert one["note"] == (
        "Covers 4 of 6 group buys tracked, by launch month: 2 have only a quarter or no date yet."
        " Tracking covers keyboards since Tue 3 Feb 2026 and keycaps since Tue 20 Jan 2026, so"
        " earlier months show only what was still listed then. Interest checks are left out, and"
        " so is a buy that left the list before its launch month."
    )


def test_new_listings_are_counted_in_whole_weeks_without_a_first_read(seeded):
    one = section(seeded[1], "New listings each week")
    (panel,) = one["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-03-02", 2.0),  # not the later shop's first read, nor the hidden listing
        ("2026-03-09", 1.0),
    ]
    assert panel["sentence"] == "1 listing in the last whole week, against 2 in the week before."
    assert one["note"].endswith("and so are listings a Never word hides.")


def test_a_week_no_sweep_read_a_shop_in_is_not_a_quiet_week(blank):
    _, db = blank
    db.run("INSERT INTO seen_sources (source, baselined) VALUES (?, ?)", *BASELINED[0])
    sweep(db, "2026-02-10 09:00:00")  # a sample before the first baseline starts no count
    sweep(db, "2026-03-03 09:00:00", shop=0, tracker=12)  # it ran, and read no shop
    sweep(db, "2026-03-15 23:59:00")  # it began on Sunday and stored what it read on Monday
    db.run(
        "INSERT INTO listings (source, key, name, url, first_seen, last_seen) VALUES"
        " ('Sample Keys', 'n', 'Example', 'https://shop.example/', ?, ?)",
        *["2026-03-16 00:01:00"] * 2,
    )
    one = section(db, "New listings each week", now=NOW + dt.timedelta(days=7))
    # the week after the first read is a whole week, with or without a new listing in it
    assert [(p["at"], p["value"]) for p in one["panels"][0]["points"]] == [
        ("2026-03-02", 0.0),
        ("2026-03-09", 0.0),
        ("2026-03-16", 1.0),  # a week with a listing in it was watched
    ]
    assert one["note"].endswith(" No sweep read a shop in 1 of these weeks, so it shows none.")


def test_a_date_that_is_not_one_is_no_date(blank):
    _, db = blank
    collection.replace(
        db,
        [
            {"id": "P1", "item": "Piece", "date": "spring 2025", "gbp_paid": 10}
            | {"state": "chase: not shipped"}
        ],
    )
    db.run(
        "INSERT INTO buys (source, key, name, launch, first_seen, last_seen)"
        " VALUES ('alexotos', 'a', 'Example', '2026-13', ?, ?)",
        *["2026-02-03 08:00:00"] * 2,
    )
    sections = built(db)
    assert [drawn(one) for one in sections[2:]] == [[]] * 4
    assert sections[3]["empty"] == "Nothing on order has a date bought."
    assert sections[1]["rows"][0]["text"] == "£10 · 1 piece"


def test_an_empty_database_says_so_in_every_section(blank):
    s, db = blank
    sections = built(db)
    assert [drawn(one) for one in sections] == [[]] * 6
    page = TestClient(create_app(s, db)).get("/reports")
    assert page.status_code == 200
    for one in sections:
        assert one["empty"] != "Nothing to show yet." and one["empty"] in page.text


def test_the_page_has_its_tab_and_the_phone_is_sent_the_same_sections(seeded, monkeypatch):
    s, db = seeded
    monkeypatch.setattr(reports, "build", functools.partial(reports.build, now=NOW))
    c = TestClient(create_app(s, db))
    page = c.get("/reports")
    assert page.status_code == 200
    assert page.text.index('href="/likes"') < page.text.index('href="/reports"')
    assert page.text.index('href="/reports"') < page.text.index('href="/runs"')
    marked = page.text[page.text.index('aria-current="page"') - 80 :][:200]
    assert "/reports" in marked
    assert "£1,000 · 2 pieces" in page.text and "10 Jan 2025, 1 year ago" in page.text
    sent = c.get("/api/v1/reports").json()
    assert dt.datetime.fromisoformat(sent["generated"])
    assert sent["sections"] == built(db)
    same("reports", sent | {"generated": "2026-03-18T12:00:00Z"})
