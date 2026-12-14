"""Group buys and their deadlines. They are read from KeycapLendar's public keyset list, the
same one its own page reads: the open ones and the announced ones, a few requests in all.

A buy is shown from its first read; only the mail holds back. The first read is a baseline,
so its buys are never announced as new, and a buy is marked announced only after the mail
that carried it went."""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any
from urllib.parse import quote

from fieldkit import collect, design, runs
from fieldkit.db import DB

SOURCE = "KeycapLendar"
LIST = (
    "https://firestore.googleapis.com/v1/projects/keycaplendar/databases/(default)/documents"
    "/keysets?pageSize=300&orderBy="
)
PAGES = 8  # of 300; the undated fill three
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
SOON = 7  # days left at which a buy he would want is called out in the mail
LAST = 1  # and again
FRESH = 30  # days an opened buy with no end date is still shown
MAIL_PATH = "/mail/want"  # a word on a buy, pressed in the mail
# The home page's two buttons, in the family's words: label, the value it sets, tone.
WORDS = ((design.VERDICT["good"][0], 1, "ok"), (design.VERDICT["bad"][0], -1, "bad"))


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
        token = ""
        for _ in range(PAGES):
            data = json.loads(collect.http_get(LIST + order + token))
            if token and isinstance(data, dict):
                data.setdefault("documents", [])  # a last page can be empty
            for buy in parse(data, today):
                found.setdefault(buy["key"], buy)
            docs, more = data["documents"], data.get("nextPageToken")
            end = docs[-1].get("fields", {}).get("gbEnd", {"stringValue": ""}) if docs else {}
            if not docs or not more or past(str(_plain(end) or "")):
                break
            token = "&pageToken=" + quote(str(more))
        else:
            raise ValueError("the list did not end")  # not the whole of it: a failed read
    if not any(b["live"] for b in found.values()):
        raise ValueError("no group buys in the list")  # an empty read is a failed one here
    return list(found.values())


def store(db: DB, buys: list[dict], today: str) -> int:
    """Record what the list showed and return how many are live. The first read's buys are a
    baseline: never announced. A closed buy is not added, but one already stored is brought
    up to date, and one the list no longer has is marked gone while it still looks open."""
    stamp = runs.now()
    live = [b for b in buys if b["live"]]
    first = db.one("SELECT 1 FROM buys WHERE source = ? LIMIT 1", SOURCE) is None
    with db.tx() as c:
        c.executemany(
            "INSERT INTO buys (source, key, name, designer, launch, ends, url, image, vendors,"
            " notes, first_seen, last_seen, announced)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(source, key) DO UPDATE SET name = excluded.name,"
            " designer = excluded.designer, launch = excluded.launch, ends = excluded.ends,"
            " url = excluded.url, image = excluded.image, vendors = excluded.vendors,"
            " notes = excluded.notes, last_seen = excluded.last_seen,"
            # A moved deadline is owed its own reminders.
            " called = CASE WHEN buys.ends = excluded.ends THEN buys.called END",
            [
                (SOURCE, b["key"], b["name"], b["designer"], b["launch"], b["ends"], b["url"])
                + (b["image"], json.dumps(b["vendors"]), b["notes"], stamp, stamp)
                + ("baseline" if first else None,)
                for b in live
            ],
        )
        c.executemany(
            "UPDATE buys SET launch = ?, ends = ?, last_seen = ? WHERE source = ? AND key = ?",
            [(b["launch"], b["ends"], stamp, SOURCE, b["key"]) for b in buys if not b["live"]],
        )
        keys = {b["key"] for b in buys}
        looks_open = c.execute(
            "SELECT id, key FROM buys WHERE source = ? AND (ends = '' OR ends >= ?)",
            (SOURCE, today),
        ).fetchall()
        c.executemany(
            "UPDATE buys SET gone = ? WHERE id = ?",
            [(r["key"] not in keys, r["id"]) for r in looks_open],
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
    if days is None and opened:
        d["when"] = f"Opened {d['launch']}, no end date yet"
    elif days is None:
        d["when"] = f"Opens {d['launch']}" if d["launch"] else "No dates yet"
    elif waits:
        d["when"] = f"Opens {d['launch']}, ends {d['ends']}"
    else:
        d["when"] = "Ends today" if days == 0 else f"{days} day{'' if days == 1 else 's'} left"
    d["vendors"], d["days"] = vendors, days
    d["open"] = (days is not None or opened) and not waits
    d["link"] = next((v["url"] for v in vendors if v["url"]), "") or d["url"]
    d["shops"] = ", ".join(v["name"] for v in vendors[:3])
    d["mine"] = d["want"] == 1 or (d["liked"] >= 2 and d["want"] != -1)
    return d


def find(db: DB, today: dt.date, regions: tuple[str, ...], show: str = "") -> list[dict]:
    """Buys not yet closed, soonest deadline first, undated last. ``show`` is "mine" (wanted,
    or picked by the model and not turned down), "coming" (not open yet) or everything open."""
    rows = db.all(
        "SELECT * FROM buys WHERE gone = 0 AND (ends = '' OR ends >= ?)"
        " ORDER BY ends = '', ends, launch, name",
        today.isoformat(),
    )
    day = today.isoformat()
    out = [shape(r, today, regions) for r in rows if r["ends"] or _coming(r["launch"], day)]
    if show == "mine":
        return [b for b in out if b["mine"]]
    if show == "coming":
        return [b for b in out if not b["open"]]
    return [b for b in out if b["open"]]


def due(db: DB, today: dt.date, regions: tuple[str, ...]) -> tuple[list[dict], list[dict]]:
    """What a mail carries: (new since the last mail, his own closing within a week). The
    second is a reason to send only when one of them has not been called out at this stage."""
    everything = find(db, today, regions) + find(db, today, regions, "coming")
    new = [b for b in everything if b["announced"] is None and b["want"] != -1]
    closing = [
        b
        for b in find(db, today, regions, "mine")
        if b["days"] is not None and b["open"] and b["days"] <= SOON
    ]
    return new, closing


def stage(buy: dict) -> str:
    return "last" if buy["days"] <= LAST else "soon"


def uncalled(closing: list[dict]) -> bool:
    return any(b["called"] != stage(b) and b["called"] != "last" for b in closing)


def sent(db: DB, new: list[dict], closing: list[dict]) -> None:
    """The mail went: what it announced and called out is marked, and only that."""
    with db.tx() as c:
        c.executemany(
            "UPDATE buys SET announced = ? WHERE id = ?", [(runs.now(), b["id"]) for b in new]
        )
        c.executemany(
            "UPDATE buys SET called = ? WHERE id = ?", [(stage(b), b["id"]) for b in closing]
        )


def want(db: DB, buy_id: int, value: int, held: int | None = None) -> bool:
    """His own word on a buy: 1 wanted, -1 not for him, 0 unsaid. False when there is none.
    With ``held`` (an Undo), only a buy that still holds that word is changed, in one step."""
    sql, args = "UPDATE buys SET want = ? WHERE id = ?", [value, buy_id]
    if held is not None:
        sql, args = sql + " AND want = ?", args + [held]
    with db.tx() as c:
        return c.execute(sql, args).rowcount == 1


def said(db: DB) -> dict:
    """What he has said about past buys, for the model to rank the next ones against. The
    names are the tracker's text, so they go in the prompt's data, never among his notes."""
    out = {}
    for label, value in (("he_wanted", 1), ("he_turned_down", -1)):
        rows = db.all("SELECT name FROM buys WHERE want = ? ORDER BY id DESC LIMIT 40", value)
        if rows:
            out[label] = [r["name"] for r in rows]
    return out
