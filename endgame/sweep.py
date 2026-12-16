"""One sweep: read every shop, store what it showed, rank what is new, mail it.

The order matters. Listings are marked seen only after the mail that carried them went, so a
failed send leaves them new for the next sweep; a shop read for the first time is recorded at
once and announces nothing.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from fieldkit import collect, design, images, mail, notify, runs, seen, verdict
from fieldkit.db import DB
from fieldkit.llm import LLM
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import collection, groupbuys, judge, sources
from .config import Settings

log = logging.getLogger(__name__)
ENV = Environment(
    loader=FileSystemLoader([Path(__file__).parent / "templates", design.PATH]),
    autoescape=select_autoescape(["html"]),
)
MAX_PICKS, MAX_REST = 20, 40
HEARTBEAT = "heartbeat_week"
FAILING = "failing_sources"  # the names an alert has said are failing
LIKES = "likes"  # {"notes": str, "never": [words]}, edited on the Likes page


def likes(db: DB) -> dict:
    return likes_from(db.get(LIKES, {}))


def likes_from(got: dict) -> dict:
    never = [str(w).strip().lower() for w in got.get("never", []) if str(w).strip()]
    return {"notes": str(got.get("notes", "")), "never": never}


def likes_version(stored: dict) -> str:
    """What a Likes form was drawn from; a save from an older drawing is refused."""
    return hashlib.sha256(json.dumps(stored, sort_keys=True).encode()).hexdigest()[:16]


def save_likes(db: DB, was: str, notes: str, never: str) -> bool:
    """Store the likes if they are still as the form saw them; False when they changed since.
    The check and the write are one transaction. A field sent back unchanged keeps its stored
    value."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT value FROM kv WHERE key = ?", (LIKES,)).fetchone()
        stored = json.loads(row["value"]) if row else {}
        if likes_version(stored) != was:
            return False
        new = dict(stored)
        text = notes.replace("\r\n", "\n").strip()[:4000]
        if text != str(stored.get("notes", "")).strip():
            new["notes"] = text
        words = [w.strip().lower() for w in never.replace("\n", ",").split(",") if w.strip()][:200]
        if words != likes_from(stored)["never"]:
            new["never"] = words
        if new != stored:
            c.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (LIKES, json.dumps(new)),
            )
    return True


def unwanted(name: str, tags: list[str], never: list[str]) -> bool:
    """True if a word on the never list appears in the title or tags as a whole word."""
    text = " ".join([name] + tags).lower()
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text) for w in never)


def store(db: DB, items: list[collect.Item]) -> None:
    stamp = runs.now()
    with db.tx() as c:
        c.executemany(
            "INSERT INTO listings (source, key, name, url, price, image, tags, first_seen,"
            " last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(source, key) DO UPDATE SET name = excluded.name, url = excluded.url,"
            " price = excluded.price, image = excluded.image, tags = excluded.tags,"
            " last_seen = excluded.last_seen",
            [
                (i.source, i.key, i.name, i.url, i.price, i.image, json.dumps(i.tags), stamp, stamp)
                for i in items
            ],
        )


def rank(db: DB, s: Settings, new: list[collect.Item]) -> tuple[list[dict], list[dict]]:
    """Sort this sweep's new listings into (picks, rest), each a list of listing rows."""
    c = s.common
    model = LLM(c.llm_url, c.llm_key, c.llm_model)
    mine, owned = likes(db), collection.owned(db)
    picks: list[dict] = []
    rest: list[dict] = []
    asked = 0
    for i in new:
        r = dict(db.one("SELECT * FROM listings WHERE source = ? AND key = ?", i.source, i.key))
        # Hidden for good once the sweep succeeds: a Never word removed later applies to
        # listings from then on, since an old one would be shown without a verdict.
        if unwanted(i.name, i.tags, mine["never"]):
            db.run("UPDATE listings SET dropped = 1, judged = ? WHERE id = ?", runs.now(), r["id"])
            continue
        if not (r["photo"] and (s.img_dir / r["photo"]).is_file()):  # a kept file can be gone
            r["photo"] = images.download(i.image, s.img_dir, referer=i.url)
        got = None
        if model.on and asked < s.judge_cap:  # past the cap a listing is shown unranked
            asked += 1
            jpeg = None
            if r["photo"]:
                jpeg = images.as_jpeg((s.img_dir / r["photo"]).read_bytes(), 768)
            told = {"name": i.name, "shop": i.source, "tags": i.tags, "price": i.price}
            got = judge.listing(db, model, owned, mine["notes"], told, jpeg)
        r["liked"], r["reason"] = got or (0, "")
        db.run(
            # dropped = 0: hidden by a Never word since removed, it is shown again.
            "UPDATE listings SET dropped = 0, liked = ?, reason = ?, photo = ?, judged = ? WHERE id = ?",
            r["liked"],
            r["reason"],
            r["photo"],
            runs.now(),
            r["id"],
        )
        (picks if r["liked"] >= 2 else rest).append(r)
    log.info("ranked %s new, model calls %s", len(new), model.usage.calls)
    return sorted(picks, key=lambda r: -r["liked"]), rest


def read_buys(db: DB, s: Settings, run_id: int, asks: int) -> bool:
    """Read the group-buy list, store it and rank what has no verdict yet, with at most
    ``asks`` model calls: what the shops left of the sweep's cap. A failed read is recorded
    and changes nothing; False then, so nothing is mailed from an old read."""
    began = dt.datetime.now()
    try:
        today = dt.datetime.now(ZoneInfo(s.common.timezone)).date().isoformat()
        buys = groupbuys.read(today)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("group buys not read: %s", type(e).__name__)
        runs.source(db, run_id, groupbuys.SOURCE, error=type(e).__name__)
        return False
    seconds = (dt.datetime.now() - began).total_seconds()
    count = groupbuys.store(db, buys, today)
    runs.source(db, run_id, groupbuys.SOURCE, count=count, seconds=seconds)
    c = s.common
    model = LLM(c.llm_url, c.llm_key, c.llm_model)
    mine, owned = likes(db), collection.owned(db)
    said = groupbuys.said(db)
    live = db.all(
        "SELECT * FROM buys WHERE gone = 0 AND (ends = '' OR ends >= ?) ORDER BY ends = '', ends",
        today,
    )
    for r in live:
        # A Never word turns a buy down as he would have: listed still, never mailed or ranked.
        if not r["vote"] and unwanted(r["name"], [], mine["never"]):
            groupbuys.rate(db, r["id"], "bad")
            continue
        # Every open buy is owed a photo, whether or not the model has spoken; a failed
        # download is tried again by the next sweep.
        photo = r["photo"]
        if not (photo and (s.img_dir / photo).is_file()):
            photo = images.download(r["image"], s.img_dir, referer=r["url"])
            db.run("UPDATE buys SET photo = ? WHERE id = ?", photo, r["id"])
        # Turned down, it is never ranked; unjudged otherwise, it waits for a later sweep.
        if r["vote"] == "bad" or r["judged"] or not model.on or asks <= 0:
            continue
        asks -= 1
        jpeg = images.as_jpeg((s.img_dir / photo).read_bytes(), 768) if photo else None
        told = {
            "name": r["name"],
            "kind": "keycap set group buy",
            "designer": r["designer"],
            "shops": [v["name"] for v in json.loads(r["vendors"])],
            "notes": r["notes"][:600],
        } | said
        got = judge.listing(db, model, owned, mine["notes"], told, jpeg)
        if got:
            db.run(
                "UPDATE buys SET liked = ?, reason = ?, judged = ? WHERE id = ?",
                *(got[0], got[1], runs.now(), r["id"]),
            )
    return True


def send(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    db: DB,
    s: Settings,
    picks: list[dict],
    rest: list[dict],
    more: int = 0,
    new_buys: list[dict] | None = None,
    closing: list[dict] | None = None,
    failing: list[str] | None = None,
) -> str:
    """Mail the picks and the rest, or the weekly heartbeat when both are empty; 'sent',
    'off' or 'failed: <reason>'."""
    c = s.common
    if not c.mail_on:
        return "off"
    day = dt.datetime.now(ZoneInfo(c.timezone))
    heading = f"{len(picks)} for you, {len(rest)} other new"
    subject = f"Endgame: {heading} ({day:%d %b})"
    new_buys, closing = new_buys or [], closing or []
    # One mail carries only so many; the others stay unannounced, for the next one.
    more_buys, new_buys = len(new_buys[MAX_REST:]), new_buys[:MAX_REST]
    buys = [f"{len(closing)} closing soon"] if closing else []
    buys += (
        [f"{len(new_buys)} new group buy{'' if len(new_buys) == 1 else 's'}"] if new_buys else []
    )
    if buys:
        heading = ", ".join(buys + ([heading] if picks or rest else []))
        subject = f"Endgame: {heading} ({day:%d %b})"
    elif not picks and not rest:
        heading = "Nothing new, still running"
        subject = f"Endgame: nothing new, still running ({day:%d %b})"
    limit = MAX_PICKS + MAX_REST + 1 + len(new_buys) + len(closing)
    photos = mail.Photos(domain=c.name, limit=limit)
    photos.add("icon", design.icon_jpeg("endgame"))
    for r, side in [(r, 640) for r in picks + closing + new_buys] + [(r, 320) for r in rest]:
        if r["photo"]:
            photos.add(r["photo"], mail.thumb(s.img_dir / r["photo"], side))
    notes = [f"Failing: {', '.join(failing)}. The Runs page says why."] if failing else []
    notes += [f"{more} more new on the New page."] if more else []
    notes += [f"{more_buys} more new group buys on the home page."] if more_buys else []
    html = ENV.get_template("mail.html").render(
        picks=picks,
        rest=rest,
        grid=[
            {
                "name": r["name"],
                "url": r["url"],
                "photo": photos.src(r["photo"]),
                "facts": " · ".join(x for x in (r["source"], r["price"]) if x),
            }
            for r in rest
        ],
        new_buys=new_buys,
        closing=closing,
        notes=notes,
        src=photos.src,
        icon=photos.src("icon"),
        title=subject,
        heading=heading,
        summary="",
        date=f"{day:%a %d %b}",
        d=design.mail("endgame"),
        # The group buys it lists, to rate; a mail with none is about the New page.
        open=verdict.rate_app_link(
            db, c, groupbuys.RATE_PATH, [b["id"] for b in closing + new_buys]
        )
        or mail.open_link(c, "/new", "new"),
    )
    lines = [
        "  ".join([b["name"], b["when"], *(url for _, url in b["links"])])
        for b in closing + new_buys
    ]
    lines += [f"{r['name']}  {r['price']}  {r['url']}" for r in picks + rest]
    text = "\n".join([subject, ""] + notes + lines)
    result = mail.send(
        c.smtp_host, c.smtp_port, c.mail_from, c.mail_to, subject, html, text, photos, "Endgame"
    )
    # With common=, a mail that failed is one quiet alert until one has gone out.
    notify.keep(db, subject, "", result, link=c.link("/"), common=c)
    if result == "sent" and picks:
        first, extra = picks[0], len(picks) - 1
        title, body, button = notify.compose(
            "New for you",
            first["name"],
            [first["price"], first["source"], f"{extra} more" if extra else ""],
            "listing",
        )
        # One call: the channels, then the phones (off unless APNS_* is set), then the history.
        pushed = notify.send(
            c.apprise_urls,
            title,
            body,
            c.link("/new"),
            button,
            db=db,
            common=c,
            open=f"listings/{first['id']}",
        )
        log.info("alert: %s", pushed)
    return result


def alert_failing(db: DB, s: Settings, run_id: int, notify_on: bool) -> list[str]:
    """One alert naming the sources that began to fail, not one a sweep while they stay down. One
    that recovers can alert again, whether or not that sweep was a quiet one.
    Returns every source failing now, for the mail."""
    down = {
        r["name"]: r["error"]
        for r in db.all(
            "SELECT name, error FROM run_sources"
            " WHERE run_id = ? AND error IS NOT NULL ORDER BY name",
            run_id,
        )
    }
    told = [n for n in db.get(FAILING, []) if n in down]
    new = [n for n in down if n not in told]
    if new and notify_on:
        sent = notify.send(
            s.common.apprise_urls,
            (
                f"Problem: {new[0]} is failing"
                if len(new) == 1
                else f"Problem: {len(new)} sources are failing"
            ),
            down[new[0]] if len(new) == 1 else ", ".join(new),
            s.common.link("/runs"),
            "Open the runs",
            db=db,
            common=s.common,
        )
        log.info("failing sources alert: %s", sent)
        if sent == "sent":
            told += new
    db.put(FAILING, told)
    return list(down)


def heartbeat(db: DB, s: Settings, failing: list[str]) -> str:
    """On a Monday with nothing to show, one short mail a week says the watch still runs."""
    day = dt.datetime.now(ZoneInfo(s.common.timezone))
    week = f"{day.isocalendar().year}-{day.isocalendar().week}"
    if not s.common.mail_on or day.weekday() != 0 or db.get(HEARTBEAT, "") == week:
        return "nothing new"
    result = send(db, s, [], [], failing=failing)
    if result == "sent":
        db.put(HEARTBEAT, week)
        return "nothing new"
    return result


def run(
    db: DB, s: Settings, trigger: str = "schedule", notify_on: bool = True, sample: int = 0
) -> int:
    """Run one sweep; returns its run id, or 0 when another sweep is still going.

    ``sample`` treats the first N listings of each shop as new and marks nothing seen: a
    preview of the ranking, with no mail."""
    with runs.only(db) as mine:  # sweeps never overlap, across processes too
        if not mine:
            return 0
        return _run(db, s, trigger, notify_on and not sample, sample)


def _run(db: DB, s: Settings, trigger: str, notify_on: bool, sample: int) -> int:
    run_id = runs.start(db, trigger)
    try:
        new: list[collect.Item] = []
        read: dict[str, list[str]] = {}  # the keys each shop showed this sweep
        for got in collect.run(sources.jobs()):
            if got.items is None:  # a failed read is not an empty one
                runs.source(db, run_id, got.name, error=got.error, seconds=got.seconds)
                continue
            runs.source(db, run_id, got.name, count=len(got.items), seconds=got.seconds)
            store(db, got.items)
            fresh = set(seen.fresh(db, got.name, [i.key for i in got.items]))
            new += got.items[:sample] if sample else [i for i in got.items if i.key in fresh]
            read[got.name] = [i.key for i in got.items]
        picks, rest = rank(db, s, new)
        new_buys: list[dict] = []
        closing: list[dict] = []
        # The shops asked the model once for each listing no Never word hid, up to the cap.
        if not sample and read_buys(db, s, run_id, s.judge_cap - len(picks) - len(rest)):
            today = dt.datetime.now(ZoneInfo(s.common.timezone)).date()
            new_buys, closing = groupbuys.due(db, today, s.regions)
        # a sample does not read every source
        failing = [] if sample else alert_failing(db, s, run_id, notify_on)
        call = bool(new_buys) or groupbuys.uncalled(closing)
        # One mail carries only so many; the others are on the New page, and are not marked
        # as mailed.
        more = len(picks[MAX_PICKS:]) + len(rest[MAX_REST:])
        picks, rest = picks[:MAX_PICKS], rest[:MAX_REST]
        if not notify_on:
            result = "off" if new or call else "nothing new"
        elif picks or rest or call:
            result = send(db, s, picks, rest, more, new_buys, closing if call else [], failing)
        else:
            result = heartbeat(db, s, failing)
        if result == "sent":
            ids = [(runs.now(), r["id"]) for r in picks + rest]
            with db.tx() as c:
                c.executemany("UPDATE listings SET mailed = ? WHERE id = ?", ids)
            if call:
                groupbuys.sent(db, new_buys[:MAX_REST], closing)
        for name, keys in read.items():
            if sample:
                break
            if result in ("sent", "nothing new") or not seen.baselined(db, name):
                seen.commit(db, name, keys)
        # No common=: alert_failing has already named the sources that failed.
        runs.finish(db, run_id, alerts=result)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.exception("sweep crashed")
        if notify_on:
            # Says why at once, before a write that a full disk could refuse; the cluster's alert
            # on the age of the last success is the net under it.
            notify.crashed(db, s.common, e)
        runs.finish(db, run_id, status="failed", error=type(e).__name__)
    return run_id
