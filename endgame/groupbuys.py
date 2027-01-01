"""Group buys and their deadlines from KeycapLendar, keyboard shops and trackers.

A buy is shown from its first read; only the mail holds back. The first read is a baseline,
so its buys are never announced as new, and a buy is marked announced only after the mail
that carried it went."""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any, Callable
from urllib.parse import quote

from fieldkit import collect, reminders, runs, verdict
from fieldkit.db import DB

from . import boards

SOURCE = "KeycapLendar"
KEYBOARDS = "alexotos"
RADAR = "https://www.alexotos.com/group-buy-tracker/"
LIST = (
    "https://firestore.googleapis.com/v1/projects/keycaplendar/databases/(default)/documents"
    "/keysets?pageSize=300&orderBy="
)
PAGES = 8  # of 300; the undated fill three
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
SOON = 7  # days left at which a buy he would want is called out in the mail
WINDOWS = {
    SOON: reminders.Window("soon", "7 days before"),
    3: reminders.Window("three_days", "3 days before", False),
    2: reminders.Window("two_days", "2 days before", False),
    1: reminders.Window("last", "1 day before"),
    0: reminders.Window("today", "On the closing date"),
}
DAYS = {w.id: n for n, w in WINDOWS.items()}
FRESH = 30  # days an opened buy with no end date is still shown
# The UK shop on the tracker, as it and the shop's own feed (sources.py) name it. A buy of its with
# no address yet opens its page of live group buys.
UK, UK_SHOP, UK_SOURCE = "United Kingdom", "proto[Typist]", "Prototypist"
UK_BUYS = "https://prototypist.net/collections/live-group-buys"
OWN_PAGE = "Open group buy"  # the words on the link to a buy's own page
RATE_PATH = "/rate"  # the buys a mail listed, each with Good and Bad
SHOWS = {
    "": "Open now",
    "mine": "For you",
    "fav": "Favourites",
    "coming": "Coming up",
    "interest": "Interest checks",
    "closing": "Closing soon",
}
KINDS = {"": "All", "keyboard": "Keyboards", "keycap": "Keycaps"}
# shortcut: for links in mails sent before 2026-12-16; remove after 2027-01-15, with its route.
MAIL_PATH = "/mail/want"


def _plain(v: dict) -> Any:
    """A Firestore value as plain Python."""
    kind, x = next(iter(v.items()))
    if kind == "arrayValue":
        return [_plain(i) for i in x.get("values", [])]
    if kind == "mapValue":
        return {k: _plain(i) for k, i in x.get("fields", {}).items()}
    return x


def _web(link: Any) -> str:
    """The list is other people's text: only a web address is kept as a link."""
    return link if isinstance(link, str) and link.startswith(("https://", "http://")) else ""


def _day(text: str) -> str:
    """A real calendar day as the list writes it, or empty: a bad date is no date."""
    try:
        return text if DAY.fullmatch(text) and dt.date.fromisoformat(text) else ""
    except ValueError:
        return ""


def _coming(launch: str, today: str) -> bool:
    """Whether an undated buy is still to open, or opened so lately that its end may only
    be unrecorded. Its launch can be a day, a month or "Q1 2027"; one from a past year never
    opened."""
    if DAY.fullmatch(launch):
        return launch > (dt.date.fromisoformat(today) - dt.timedelta(days=FRESH)).isoformat()
    year = re.search(r"\d{4}", launch)
    return year is not None and year.group() >= today[:4]


def parse(data: Any, today: str) -> list[dict]:
    """Every named buy in one answer; ``live`` marks the ones open or still to open. Raises
    ValueError when the answer is not the list."""
    if not isinstance(data, dict) or not isinstance(data.get("documents"), list):
        raise ValueError("not a keyset list")
    out = []
    for doc in data["documents"]:
        f = {k: _plain(v) for k, v in doc.get("fields", {}).items()}
        ends, launch = _day(str(f.get("gbEnd") or "")), str(f.get("gbLaunch") or "")
        name = " ".join(str(f.get(k) or "").strip() for k in ("profile", "colorway")).strip()
        # A cancelled buy stays on the tracker with its dates; left out here, it is marked gone.
        if not name or re.search(r"cancel+ed", name, re.I):
            continue
        vendors = [
            {
                "name": str(v.get("name", "")),
                "region": str(v.get("region", "")),
                "url": _web(v.get("storeLink")),
            }
            for v in f.get("vendors") or []
            if isinstance(v, dict)
        ]
        designers = f.get("designer")
        designers = designers if isinstance(designers, list) else []
        out.append(
            {
                "key": doc["name"].rsplit("/", 1)[-1],
                "name": name[:200],
                "designer": ", ".join(str(d) for d in designers)[:200],
                "launch": launch[:40],
                "ends": ends,
                "url": _web(f.get("details")),
                # The stored picture is the original, which is not served; the tracker's own
                # page asks for this smaller copy.
                "image": _web(f.get("image")).replace("/o/keysets%2F", "/o/thumbs%2F", 1),
                "vendors": vendors,
                "notes": str(f.get("notes") or "")[:2000],
                "live": ends >= today if ends else _coming(launch, today),
            }
        )
    return out


def read(today: str) -> list[dict]:
    """Every buy that is open or announced, with the closed ones met on the way so a stored
    buy that closed is brought up to date. Sorted by end date the undated come first and the
    open ones last, so the list is walked from each end until a page goes past them."""
    found: dict[str, dict] = {}
    walks = (("gbEnd", lambda end: end != ""), ("gbEnd%20desc", lambda end: end < today))
    for order, past in walks:
        cursor = collect.Cursor()
        for _ in range(PAGES):
            token = "&pageToken=" + quote(cursor.current, safe="") if cursor.current else ""
            data = json.loads(collect.http_get(LIST + order + token))
            if cursor.current and data == {}:
                data = {"documents": []}  # the final Firestore page may be empty
            buys = parse(data, today)
            docs = data["documents"]
            end = docs[-1].get("fields", {}).get("gbEnd", {"stringValue": ""}) if docs else {}
            # Once past the date boundary this walk is complete, regardless of the next token.
            more = not (docs and past(str(_plain(end) or ""))) and cursor.advance(
                data.get("nextPageToken"), count=len(docs)
            )
            for buy in buys:
                found.setdefault(buy["key"], buy)
            if not more:
                break
        else:
            raise ValueError("the list did not end")  # not the whole of it: a failed read
    if not any(b["live"] for b in found.values()):
        raise ValueError("no group buys in the list")  # an empty read is a failed one here
    return list(found.values())


def keyboards(today: str) -> list[dict]:
    """The JSON behind Group Buy Radar. One entry covers all the vendors for a board.
    The date it was added to the tracker is not its launch date."""
    page = collect.http_get(RADAR)
    match = re.search(r"""<script\b[^>]*\bid=["']agb-data["'][^>]*>(.*?)</script>""", page, re.S)
    if not match:
        raise ValueError("missing Group Buy Radar data")
    data = json.loads(match[1])
    if not _coming(_day(data["updated"]), today):
        raise ValueError("stale Group Buy Radar data")
    out = []
    for item in data["items"]:
        if item["type"] != "keyboard" or item["kind"] != "gb":
            continue
        launch, ends = item.get("start") or "", item.get("end") or ""
        if (launch and not _day(launch)) or (ends and not _day(ends)):
            raise ValueError("invalid keyboard dates")
        if not ends and not _coming(launch or _day(item["added"]), today):
            continue
        vendors = [
            {
                "name": str(v["n"]),
                "region": {"UK": UK, "EU": "Europe"}.get(v["r"], str(v["r"])),
                "url": _web(v.get("u")),
            }
            for v in item["vendors"]
        ]
        url = next((v["url"] for v in vendors if v["url"]), "")
        if (
            not url
            or not isinstance(item["id"], str)
            or not item["id"]
            or not boards.identity(item["name"])
        ):
            raise ValueError("incomplete keyboard group buy")
        out.append(
            {
                "key": item["id"],
                "name": item["name"][:200],
                "designer": "",
                "launch": launch,
                "ends": ends,
                "url": url,
                "image": _web(item.get("img")),
                "vendors": vendors,
                "notes": str(item.get("price") or "")[:200],
                "live": not ends or ends >= today,
            }
        )
    if not any(b["live"] for b in out):
        raise ValueError("no keyboard group buys in the list")
    return out


def trackers(catalogs: dict) -> dict[str, Callable[[str], list[dict]]]:
    return {SOURCE: read, KEYBOARDS: keyboards, **boards.readers(catalogs)}


def combine(db: DB, results: dict[str, list[dict]], today: str) -> set[str]:
    """Keep a failed source's last complete list for display only. A new source gets
    its own baseline even when other sources have been running for months."""
    saved = db.get("keyboard_feeds", {})
    previous = [
        dict(r) | {"vendors": json.loads(r["vendors"])}
        for r in db.all("SELECT key,name,vendors,interest FROM buys WHERE source = ?", KEYBOARDS)
    ]
    # A database upgraded from the single keyboard feed may not have a snapshot yet.
    if previous and KEYBOARDS not in saved and KEYBOARDS not in results:
        saved[KEYBOARDS] = [
            dict(r) | {"vendors": json.loads(r["vendors"]), "live": True}
            for r in db.all("SELECT * FROM buys WHERE source = ? AND gone = 0", KEYBOARDS)
        ]
    for source, rows in results.items():
        first = source not in saved and not (source == KEYBOARDS and previous)
        kept = []
        if isinstance(rows, boards.Cut):  # what it did not reach is kept as a failed read keeps it
            shown = {a for r in rows for a in boards.aliases(r)}
            kept = [
                r | {"kept": True}
                for r in saved.get(source, [])
                if shown.isdisjoint(boards.aliases(r))
            ]
        saved[source] = [r | {"baseline": first} for r in rows] + kept
    merged = boards.merge(previous, saved, set(results))
    # An older forum post can outlive the sale. Do not turn a sold board back
    # into an interest check or announce the same sale again on its return.
    sold = {r["key"] for r in previous if not r["interest"]}
    merged = [r for r in merged if not r.get("interest") or r["key"] not in sold]
    store(db, merged, today, KEYBOARDS, keyboard_feeds=saved)
    return {r["key"] for r in merged if r["fresh"] and r["live"]}


def _sells_in(vendor: dict, region: str) -> bool:
    """The tracker gives a shop one region or several, as "Europe, Germany"."""
    return region in re.split(r",\s*", vendor["region"])


def _same(text: str) -> str:
    """A set's name without what one list writes and the other leaves out."""
    text = re.sub(r"\((?:group buy|coming soon)\)|keycap set|keycaps|\bcyl\b", " ", text.lower())
    return " ".join(re.split(r"[\s()\[\]:;,.'\"/–-]+", text)).strip()


def in_stock(db: DB) -> dict[str, str]:
    """The UK shop's pages for buys that are open or coming, by name, from its feed as last
    read. An open buy's page wins over its "coming soon" one."""
    found: dict[str, str] = {}
    rows = db.all(
        "SELECT name, url, tags FROM listings WHERE source = ?1"
        " AND last_seen = (SELECT MAX(last_seen) FROM listings WHERE source = ?1)",
        UK_SOURCE,
    )
    for word, tag in (("(coming soon)", ""), ("(group buy)", "Live GB")):
        for r in rows:
            if word in r["name"].lower() and (not tag or tag in json.loads(r["tags"])):
                found[_same(r["name"])] = r["url"]
    return found


def with_uk(buy: dict, pages: dict[str, str]) -> list[dict]:
    """The buy's shops, with the UK shop's own page where the tracker gives no address for a UK
    shop or names none. Only the same name is a match: a wrong page is worse than none."""
    page = pages.get(_same(buy["name"]), "")
    uk = [v for v in buy["vendors"] if _sells_in(v, UK)]
    if not page or any(v["url"] for v in uk):
        return buy["vendors"]
    rest = [v for v in buy["vendors"] if v["name"] != UK_SHOP]
    return rest + [{"name": UK_SHOP, "region": UK, "url": page}]


def store(
    db: DB,
    buys: list[dict],
    today: str,
    source: str = SOURCE,
    *,
    keyboard_feeds: dict | None = None,
) -> int:
    """Record what the list showed and return how many are live. The first read's buys are a
    baseline: never announced. A closed buy is not added, but one already stored is brought
    up to date, and one the list no longer has is marked gone while it still looks open."""
    stamp = runs.now()
    pages = in_stock(db) if source == SOURCE else {}
    # Cached reports keep their rows visible but are not a new sighting.
    live = [b | {"vendors": with_uk(b, pages)} for b in buys if b["live"] and b.get("fresh", True)]
    first = db.one("SELECT 1 FROM buys WHERE source = ? LIMIT 1", source) is None
    with db.tx() as c:
        c.executemany(
            "INSERT INTO buys (source, key, name, designer, launch, ends, url, image, vendors,"
            " notes, first_seen, last_seen, announced, interest, vote_rev)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " CAST(strftime('%s', 'now') AS INTEGER))"
            " ON CONFLICT(source, key) DO UPDATE SET name = excluded.name,"
            " designer = excluded.designer, launch = excluded.launch, ends = excluded.ends,"
            " url = excluded.url, image = excluded.image, vendors = excluded.vendors,"
            " notes = excluded.notes, last_seen = excluded.last_seen, gone = 0,"
            " interest = excluded.interest,"
            " announced = CASE WHEN buys.interest AND NOT excluded.interest"
            " THEN excluded.announced ELSE buys.announced END,"
            # A moved deadline is owed its own reminders.
            " called = CASE WHEN buys.ends = excluded.ends THEN buys.called END,"
            " nudged = CASE WHEN buys.ends = excluded.ends THEN buys.nudged END",
            [
                (source, b["key"], b["name"], b["designer"], b["launch"], b["ends"], b["url"])
                + (b["image"], json.dumps(b["vendors"]), b["notes"], stamp, stamp)
                + ("baseline" if first or b.get("baseline") else None, b.get("interest", False))
                for b in live
            ],
        )
        c.executemany(
            "UPDATE buys SET launch = ?, ends = ?, last_seen = ? WHERE source = ? AND key = ?",
            [
                (b["launch"], b["ends"], stamp, source, b["key"])
                for b in buys
                if not b["live"] and b.get("fresh", True)
            ],
        )
        keys = {b["key"] for b in buys if b["live"]}
        cached = {b["key"] for b in buys if not b.get("fresh", True)}
        looks_open = c.execute(
            "SELECT id, key FROM buys WHERE source = ? AND (ends = '' OR ends >= ?)",
            (source, today),
        ).fetchall()
        c.executemany(
            "UPDATE buys SET gone = ? WHERE id = ?",
            [(r["key"] not in keys, r["id"]) for r in looks_open if r["key"] not in cached],
        )
        if keyboard_feeds is not None:
            # Keep the displayed rows and the lists for the next merge in step.
            c.execute(
                "INSERT INTO kv (key, value) VALUES ('keyboard_feeds', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(keyboard_feeds),),
            )
    return len(live)


def left(ends: str, today: dt.date) -> int | None:
    """Whole days until a buy closes; None when it has no end date."""
    return (dt.date.fromisoformat(ends) - today).days if DAY.fullmatch(ends) else None


def shape(r: Any, today: dt.date, regions: tuple[str, ...]) -> dict:
    """A row as the pages and the mail show it."""
    d = dict(r)
    vendors = json.loads(d["vendors"])
    # His own regions first: where he would order from.
    vendors.sort(key=lambda v: regions.index(v["region"]) if v["region"] in regions else 99)
    days = left(d["ends"], today)
    # Only a real day in the future holds a dated buy back: "Q4 2026" says nothing of today.
    waits = bool(DAY.fullmatch(d["launch"])) and d["launch"] > today.isoformat()
    opened = bool(DAY.fullmatch(d["launch"])) and not waits
    undated = d["source"] == KEYBOARDS and not d["launch"] and days is None
    d["kind"] = "keyboard" if d["source"] == KEYBOARDS else "keycap"
    if d["interest"]:
        d["when"] = "Interest check"
    elif undated:
        d["when"] = "Open, no end date yet"
    elif days is None and opened:
        d["when"] = f"Opened {d['launch']}, no end date yet"
    elif days is None:
        d["when"] = f"Opens {d['launch']}" if d["launch"] else "No dates yet"
    elif waits:
        d["when"] = f"Opens {d['launch']}, ends {d['ends']}"
    else:
        d["when"] = "Ends today" if days == 0 else f"{days} day{'' if days == 1 else 's'} left"
    d["vendors"], d["days"] = vendors, days
    d["open"] = (days is not None or opened or undated) and not waits and not d["interest"]
    # Where he orders: a shop in his first region. Never another region's in its place.
    near = [v for v in vendors if regions and _sells_in(v, regions[0])]
    shops = [(v["name"], v["url"]) for v in near if v["url"]]
    shops += [(UK_SHOP, UK_BUYS) for v in near if v["name"] == UK_SHOP]
    name, store_url = shops[0] if shops else ("", "")
    d["links"] = [(f"Open at {name}", store_url)] if store_url else []
    if d["url"] and d["url"] != store_url:
        d["links"].append((OWN_PAGE, d["url"]))
    # Where there is room for one: the shop's page for this buy, else the buy's own, else any.
    d["link"] = (shops[0][1] if shops and store_url != UK_BUYS else "") or d["url"] or store_url
    if d["interest"]:
        d["links"] = [("View interest check", d["url"])] if d["url"] else []
    d["shops"] = ", ".join(v["name"] for v in vendors[:3])
    d["mine"] = d["vote"] == "good" or (d["liked"] >= 2 and d["vote"] != "bad")
    return d


def listed(row: Any, day: str) -> bool:
    """A buy still listed by the tracker, before applying any personal filter."""
    return bool(
        row["interest"]
        or row["ends"]
        or _coming(row["launch"], day)
        or (
            row["source"] == KEYBOARDS
            and not row["launch"]
            and _coming(row["first_seen"][:10], day)
        )
    )


def find(db: DB, today: dt.date, regions: tuple[str, ...], show: str = "") -> list[dict]:
    """Buys not yet closed, soonest deadline first, undated last. ``show`` is "mine" (wanted,
    or picked by the model and not turned down), "coming" (not open yet) or everything open."""
    rows = db.all(
        "SELECT * FROM buys WHERE gone = 0 AND (ends = '' OR ends >= ?)"
        " ORDER BY ends = '', ends, launch, name",
        today.isoformat(),
    )
    day = today.isoformat()
    out = [shape(r, today, regions) for r in rows if listed(r, day)]
    if show == "mine":
        return [b for b in out if b["mine"]]
    if show == "fav":  # open or not: a favourite that has not opened yet is still his
        return [b for b in out if b["fav"]]
    if show == "interest":
        return [b for b in out if b["interest"]]
    if show == "closing":
        return [b for b in out if b["open"] and b["days"] is not None and b["days"] <= SOON]
    if show == "coming":
        return sorted(
            (b for b in out if not b["open"] and not b["interest"]), key=lambda b: b["launch"]
        )
    return [b for b in out if b["open"]]


def nothing(show: str, kind: str) -> str:
    """What a list with no buys on it says."""
    if kind or show in ("interest", "closing"):
        return "No matches for these filters. Try All or check back after the next sweep."
    if show == "mine":
        return "No group buy is for you yet. Rate one Good, or wait for the model to pick one."
    if show == "fav":
        return "No favourites yet. Add one to be reminded before it closes."
    if show == "coming":
        return "No upcoming group buys have been announced."
    return "No group buys are open yet. The calendar updates with each sweep."


def due(db: DB, today: dt.date, regions: tuple[str, ...]) -> tuple[list[dict], list[dict]]:
    """New since the last mail and favourites owed a reminder at the current stage."""
    everything = find(db, today, regions) + find(db, today, regions, "coming")
    closing = _reminders(db, today, regions, "called")
    closing_ids = {b["id"] for b in closing}
    new = [
        b
        for b in everything
        if b["announced"] is None and b["vote"] != "bad" and b["id"] not in closing_ids
    ]
    return new, closing


def bare(url: str) -> str:
    """An address without its query, its fragment and a last slash, so a tracker's link to a
    shop's page reads as the shop's own address for it."""
    return url.split("#")[0].split("?")[0].rstrip("/")


def new_in(
    db: DB, today: dt.date, regions: tuple[str, ...], since: str, until: str
) -> tuple[list[dict], set[str]]:
    """Today's group buys: first listed between two ledger times, or first announced then, as an
    interest check that became a sale is. Open or coming and, as in the mail, never a
    baseline's, an interest check or one he turned down. With them, the addresses (``bare``)
    Today shows no shop listing at: a shop's page for one of these is that buy, not a listing as
    well, and one for any interest check or buy he turned down is neither."""

    def then(stamp: str | None) -> bool:
        return stamp is not None and since <= stamp <= until

    new = [
        b
        for b in find(db, today, regions) + find(db, today, regions, "coming")
        if (then(b["first_seen"]) or then(b["announced"]))
        and b["announced"] != "baseline"
        and b["vote"] != "bad"
    ]
    rows = db.all("SELECT url, vendors FROM buys WHERE vote = 'bad' OR interest")
    skip = new + [{"url": r["url"], "vendors": json.loads(r["vendors"])} for r in rows]
    return new, {bare(u) for b in skip for u in [b["url"], *(v["url"] for v in b["vendors"])]}


def nudges(db: DB, today: dt.date, regions: tuple[str, ...]) -> list[dict]:
    """Favourites still owed a phone alert at this stage."""
    return _reminders(db, today, regions, "nudged")


def _reminders(db: DB, today: dt.date, regions: tuple[str, ...], field: str) -> list[dict]:
    if not reminders.enabled(db):
        return []
    windows = reminders.selected(db, WINDOWS)
    due_now = []
    for buy in find(db, today, regions):
        if not buy["fav"] or buy["days"] is None:
            continue
        stage = reminders.stage(buy["days"], windows)
        if stage and DAYS[stage] < DAYS.get(buy[field], SOON + 1):
            # Mark exactly the stage attempted even if settings change during delivery.
            due_now.append(buy | {"reminder_stage": stage})
    return due_now


def favourite(db: DB, buy_id: int, on: bool) -> bool:
    """Makes a buy a favourite or not; False when there is no such buy. A set, never a toggle,
    so a press sent twice changes nothing. One taken away and put back is owed no alert again."""
    with db.tx() as c:
        return c.execute("UPDATE buys SET fav = ? WHERE id = ?", (on, buy_id)).rowcount == 1


def sent(db: DB, new: list[dict], closing: list[dict]) -> None:
    """The mail went: what it announced and called out is marked, and only that."""
    with db.tx() as c:
        c.executemany(
            "UPDATE buys SET announced = ? WHERE id = ?", [(runs.now(), b["id"]) for b in new]
        )
        c.executemany(
            "UPDATE buys SET called = ?, announced = COALESCE(announced, ?) WHERE id = ?",
            [(b["reminder_stage"], runs.now(), b["id"]) for b in closing],
        )


def rate(db: DB, buy_id: int, rating: str, seen: int | None = None) -> tuple[str, int] | None:
    """His verdict on a buy, "good", "bad" or "" for none, the one write the page, the rate page and
    a Never word use: what it replaced and the version it left, or None when there is no buy."""
    return verdict.put(db, "buys", buy_id, rating, seen)


def said(db: DB) -> dict:
    """What he has said about past buys, for the model to rank the next ones against. The
    names are the tracker's text, so they go in the prompt's data, never among his notes."""
    out = {}
    for label, value in (("you_wanted", "good"), ("you_turned_down", "bad")):
        rows = db.all("SELECT name FROM buys WHERE vote = ? ORDER BY id DESC LIMIT 40", value)
        if rows:
            out[label] = [r["name"] for r in rows]
    return out
