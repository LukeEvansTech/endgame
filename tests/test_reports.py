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
BUYS = [  # source, key, launch, first seen, interest, gone
    ("alexotos", "a1", "2026-02-10", "2026-02-03 08:00:00", 0, 0),
    ("alexotos", "a2", "", "2026-02-03 08:00:00", 1, 0),  # an interest check is no sale yet
    ("alexotos", "a3", "", "2026-02-04 08:00:00", 0, 0),  # a sale with no date yet
    ("KeycapLendar", "k1", "2026-01-15", "2026-01-20 08:00:00", 0, 0),
    ("KeycapLendar", "k2", "2026-02", "2026-01-20 08:00:00", 0, 0),  # a month and no day
    ("KeycapLendar", "k3", "2026-02-20", "2026-01-21 08:00:00", 0, 1),  # off the list since
    ("KeycapLendar", "k4", "Q2 2026", "2026-01-21 08:00:00", 0, 0),  # a quarter has no month
]
LISTINGS = [  # key, first seen, judged, dropped
    ("base1", "2026-02-24 09:00:00", None, 0),  # the first read: its week is a part week
    ("base2", "2026-02-24 09:00:00", None, 0),
    ("late", "2026-03-05 09:00:00", None, 0),  # the first read of a shop added later
    ("n1", "2026-03-03 09:00:00", "2026-03-03 09:01:00", 0),
    ("n2", "2026-03-03 09:00:00", "2026-03-03 09:01:00", 0),
    ("never", "2026-03-04 09:00:00", "2026-03-04 09:01:00", 1),  # hidden by a Never word
    ("n3", "2026-03-10 09:00:00", "2026-03-10 09:01:00", 0),
    ("n4", "2026-03-17 09:00:00", "2026-03-17 09:01:00", 0),  # the week in progress
]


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
    for source, key, launch, first, interest, gone in BUYS:
        db.run(
            "INSERT INTO buys (source, key, name, launch, first_seen, last_seen, interest, gone)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            *(source, key, f"Example {key}", launch, first, first, interest, gone),
        )
    for key, first, judged, dropped in LISTINGS:
        db.run(
            "INSERT INTO listings (source, key, name, url, first_seen, last_seen, judged, dropped)"
            " VALUES ('Sample Keys', ?, ?, 'https://shop.example/', ?, ?, ?, ?)",
            *(key, f"Example {key}", first, first, judged, dropped),
        )
    return blank


def built(db):
    with db.tx() as con:
        return reports.build(con, now=NOW)


def section(db, title):
    return next(s for s in built(db) if s["title"] == title)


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
            "label": "Ordered over a year ago",
            "value": "£600",
            "note": "1 piece, 1 estimated",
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
        ("Feb 2026 keycaps", 2),  # the one since taken off the list launched all the same
    ]
    assert one["note"] == (
        "Covers 4 of 6 group buys tracked, by launch month: 2 have only a quarter or no date yet."
        " Tracking covers keyboards since 3 Feb 2026 and keycaps since 20 Jan 2026, so earlier"
        " months show only what was still listed then. Interest checks are left out."
    )


def test_new_listings_are_counted_in_whole_weeks_without_a_first_read(seeded):
    (panel,) = section(seeded[1], "New listings each week")["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-03-02", 2.0),  # not the later shop's first read, nor the hidden listing
        ("2026-03-09", 1.0),
    ]
    assert panel["sentence"] == "1 listing in the last whole week, against 2 in the week before."


def test_the_week_after_the_first_read_counts_even_with_nothing_new_in_it(blank):
    _, db = blank
    db.run(
        "INSERT INTO listings (source, key, name, url, first_seen, last_seen) VALUES"
        " ('Sample Keys', 'base', 'Example', 'https://shop.example/', ?, ?)",
        *["2026-02-24 09:00:00"] * 2,
    )
    (panel,) = section(db, "New listings each week")["panels"]
    assert [(p["at"], p["value"]) for p in panel["points"]] == [
        ("2026-03-02", 0.0),
        ("2026-03-09", 0.0),
    ]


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
