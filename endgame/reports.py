"""The Reports page's figures, as the sections ``fieldkit.reports`` draws and the phone reads.

Every pound here is a price paid as the dataset records it, and most of those are estimates.
Nothing here knows a resale value, a refund amount or the day a piece arrived: an age is the
time since a piece was bought, and a cancelled or refunded figure is what the order cost."""

from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

from fieldkit import pages
from fieldkit import reports as fk

from . import collection
from .db import DB

OLDEST = 10  # the rows of the oldest orders table: the On order page lists every one
BACK = ("cancel", "refund")  # how a state starts when the order is off: not spending


def pounds(value: float) -> str:
    # whole pounds: most prices are estimates, and pence would claim more than the sums know
    return f"£{round(value):,}"


def day(text: str, tz: str) -> dt.date | None:
    """The day of one of the dataset's dates as the pages show it: a day as written, a time in
    the app's zone. None for text that is neither, and for a time at the calendar's edge that
    has no day in that zone."""
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        pass
    try:
        at = dt.datetime.fromisoformat(text)
        at = at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)
        return at.astimezone(ZoneInfo(tz)).date()
    except (ValueError, OverflowError):
        return None


def dmy(date: dt.date) -> str:
    return f"{date.day} {date:%b %Y}"


def months(since: dt.date, today: dt.date) -> int:
    """Whole months from one day to another: twelve on the anniversary, not the day before."""
    return (today.year - since.year) * 12 + today.month - since.month - (today.day < since.day)


def pieces(con: sqlite3.Connection, tz: str, today: dt.date) -> list[dict[str, Any]]:
    """Every piece with the state the phone last gave it, else the dataset's, and the day it
    was bought. A day still to come is a mistake in the dataset, and no date to count from."""
    rows = con.execute(
        "SELECT c.item, c.category, c.vendor, c.bought, c.gbp_paid paid, c.gbp_is_estimate est,"
        " c.seller_status, COALESCE(s.state, c.state) state"
        " FROM collection c LEFT JOIN piece_states s ON s.id = c.id"
    )
    out = []
    for row in rows:
        bought = day(row["bought"], tz)
        out.append(dict(row) | {"day": bought if bought and bought <= today else None})
    return out


def paid(some: list[dict[str, Any]]) -> float:
    # a float with no piece too: the phone reads every bar's value as one
    return sum((p["paid"] or 0 for p in some), 0.0)


def covered(some: list[dict[str, Any]]) -> str:
    """What a sum of prices stands on: "13 pieces, 4 with no price, 6 estimated"."""
    said = [pages.count(len(some), "piece")]
    unpriced = sum(1 for p in some if p["paid"] is None)
    if unpriced:
        said.append(f"{unpriced} with no price")
    estimated = sum(1 for p in some if p["est"] and p["paid"] is not None)
    if estimated:
        said.append(f"{estimated} estimated")
    return ", ".join(said)


def outstanding(
    every: list[dict[str, Any]], waiting: list[dict[str, Any]], today: dt.date
) -> dict[str, Any]:
    """The tiles: what is paid for and not on the shelf, and what orders that ended cost."""

    def starting(word: str) -> list[dict[str, Any]]:
        return [p for p in every if p["state"].lower().startswith(word)]

    long_ago = [p for p in waiting if p["day"] and months(p["day"], today) >= 12]
    undated = sum(1 for p in waiting if not p["day"])
    # a piece with no date bought may be older still: the tile says how many it cannot place
    unplaced = f"{undated} more undated" if undated else ""
    tiles = [
        ("On order", waiting, "", ""),
        ("Waiting a year or more", long_ago, "warn", unplaced),
        ("In cancelled orders", starting("cancel"), "", ""),
        ("In refunded orders", starting("refund"), "", ""),
        ("At risk in lost orders", starting("lost"), "bad", ""),
    ]
    if not any(some for _, some, _, _ in tiles):
        tiles = []

    def summed(some: list[dict[str, Any]]) -> str:
        """£0 is a price of nothing on record; with no price at all the sum is not known."""
        return pounds(paid(some)) if any(p["paid"] is not None for p in some) else "unknown"

    def tile(label: str, some: list[dict[str, Any]], tone: str, more: str) -> tuple[Any, ...]:
        if not some:
            return label, None, ", ".join(filter(None, ["no pieces", more]))
        return label, summed(some), ", ".join(filter(None, [covered(some), more])), tone

    return fk.stats(
        "Money outstanding",
        [tile(*one) for one in tiles],
        note="The price paid for each piece, as recorded. No refund amount is stored: a cancelled"
        " or refunded figure is what those orders cost, not what came back, and a lost order's"
        " is money at risk.",
        empty="No order is open, cancelled, refunded or lost.",
    )


def spent(label: str, some: list[dict[str, Any]], more: str = "") -> tuple[str, float, str]:
    """A bar of pounds that also says how many pieces they bought."""
    return label, paid(some), f"{pounds(paid(some))} · {pages.count(len(some), 'piece')}{more}"


def covers(groups: dict[Any, list[dict[str, Any]]], of: int, what: str) -> str:
    """The note under a spend chart: how many of the ``of`` pieces it counts, and why those."""
    counted = [p for some in groups.values() for p in some]
    if not counted:
        return ""
    return (
        f"Covers {len(counted):,} of {of:,} pieces: the ones with {what}."
        f" {sum(1 for p in counted if p['est']):,} of those prices are estimates."
        " Cancelled and refunded orders are left out."
    )


def by_kind(priced: list[dict[str, Any]], of: int) -> dict[str, Any]:
    """What each kind of piece cost, the dearest kind first."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for p in priced:
        groups.setdefault(p["category"] or "no kind set", []).append(p)
    return fk.bars(
        "Spend by kind",
        [spent(k, groups[k]) for k in sorted(groups, key=lambda k: (-paid(groups[k]), k))],
        note=covers(groups, of, "a price paid"),
        empty="No piece has a price paid yet, cancelled and refunded orders aside.",
    )


def by_year(priced: list[dict[str, Any]], of: int, today: dt.date) -> dict[str, Any]:
    """What was spent in each year, by the date bought. A year with nothing is a bar too, and
    the year in progress says it is one."""
    groups: dict[int, list[dict[str, Any]]] = {}
    for p in priced:
        if p["day"]:
            groups.setdefault(p["day"].year, []).append(p)
    # shortcut: every year from the first to the last is a bar, so one date mistyped long ago
    # (1017) draws the empty years after it; bound the span if the dataset ever holds one.
    years = range(min(groups), max(groups) + 1) if groups else ()
    return fk.bars(
        "Spend by year",
        [spent(str(y), groups.get(y, []), " so far" if y == today.year else "") for y in years],
        note=covers(groups, of, "a price paid and a date bought"),
        empty="No piece has a price paid and a date bought yet, cancelled and refunded orders"
        " aside.",
    )


def age(since: dt.date, today: dt.date) -> str:
    """How long ago, in the largest whole unit: "6 years", "8 months", "12 days"."""
    whole = months(since, today)
    if whole >= 12:
        return pages.count(whole // 12, "year")
    if whole >= 1:
        return pages.count(whole, "month")
    return pages.count((today - since).days, "day")


def oldest(waiting: list[dict[str, Any]], today: dt.date) -> dict[str, Any]:
    """The pieces on order bought longest ago. An age is no delivery time: none is recorded."""
    dated = sorted((p for p in waiting if p["day"]), key=lambda p: (p["day"], p["item"]))
    note = (
        f"The {min(OLDEST, len(dated))} bought longest ago of {pages.count(len(waiting), 'piece')}"
        " on order. It says how long ago each was bought, not how long a delivery takes: no"
        " arrival date is recorded."
    )
    undated = len(waiting) - len(dated)
    if undated:
        note += f" {undated} more {'has' if undated == 1 else 'have'} no date bought."
    return fk.table(
        "Oldest orders",
        ["Piece", "Bought", "Seller", "Status"],
        [
            (
                p["item"],
                f"{dmy(p['day'])}, {age(p['day'], today)} ago",
                p["vendor"],
                p["seller_status"],
            )
            for p in dated[:OLDEST]
        ],
        note=note if dated else "",
        empty="Nothing on order has a date bought." if waiting else "Nothing is on order.",
    )


def new_listings(con: sqlite3.Connection, tz: str, now: dt.datetime) -> dict[str, Any]:
    """Listings first seen in each whole week: a sweep stamps a listing when it stores it, not
    when the shop put it up. One stored before its shop's first read was marked seen is the
    baseline's, whatever has judged it since, and one a Never word hides is not on the New
    page, so neither is counted."""
    # The first baseline says when the count began. weekly leaves that week out as a part
    # week, so the stamp is never a point, and the first whole week is not lost.
    began = con.execute("SELECT MIN(baselined) t FROM seen_sources").fetchone()["t"]
    first = [began] if began else []
    added = con.execute(
        "SELECT l.first_seen FROM listings l JOIN seen_sources b ON b.source = l.source"
        " WHERE l.first_seen > b.baselined AND l.dropped = 0"
    )
    one = fk.weekly(
        "New listings each week",
        first + [r["first_seen"] for r in added],
        noun="listing",
        tz=tz,
        now=now,
        note="Listings first seen in each whole week, Monday to Sunday. What a shop already had"
        " when it was first read is left out, and so are listings a Never word hides.",
        empty="No whole week of watching the shops yet.",
    )
    # The same weeks, counted over the sweeps that read a listing from a shop (runs.listings
    # counts the group buy trackers too): a week with none was not watched, and its nought is
    # no quiet week.
    read = con.execute(
        "SELECT r.started, r.finished FROM runs r JOIN run_sources s ON s.run_id = r.id"
        " JOIN seen_sources b ON b.source = s.name WHERE s.count > 0"
    )
    # a sweep that began on Sunday night and ended on Monday read its shops in both weeks
    ran = [at for r in read for at in (r["started"], r["finished"]) if at]
    sweeps = fk.weekly("", first + ran, tz=tz, now=now)
    watched = {p["at"] for panel in sweeps["panels"] for p in panel["points"] if p["value"]}
    for panel in one["panels"]:
        unread = [p for p in panel["points"] if not p["value"] and p["at"] not in watched]
        for point in unread:  # "Week of 2 Mar 2026 · 0 listings" would call it a quiet week
            point["label"] = point["label"].rsplit(" · ", 1)[0] + " · no shop read"
        if unread:
            # weekly's sentence compares the weeks as counted: not one to make across a gap
            shows = "it shows" if len(unread) == 1 else "they show"
            panel["sentence"] = (
                f"No sweep read a shop in {len(unread)} of these weeks, so {shows} none and the"
                " weeks are not compared."
            )
    return one


def build(
    con: sqlite3.Connection, *, tz: str = "UTC", now: dt.datetime | None = None
) -> list[dict[str, Any]]:
    """Every section, the most telling first, each read on the one connection ``mount`` gives.
    ``now`` is for a test that must not hang on the clock."""
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(ZoneInfo(tz)).date()
    every = pieces(con, tz, today)
    waiting = [p for p in every if collection.group(p["state"]) == "open"]
    kept = [p for p in every if not p["state"].lower().startswith(BACK)]
    priced = [p for p in kept if p["paid"] is not None]
    return [
        outstanding(every, waiting, today),
        by_kind(priced, len(kept)),
        by_year(priced, len(kept), today),
        oldest(waiting, today),
        new_listings(con, tz, now),
    ]


def mount(app: Any, templates: Any, db: DB, tz: str, context: Any) -> None:
    """The Reports page and the phone's route. fieldkit calls ``build`` inside one read
    transaction, so every query runs on the connection it is given."""
    fk.mount(app, templates, build=lambda con: build(con, tz=tz), db=db, context=context)
