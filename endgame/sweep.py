"""One sweep: read every shop, store what it showed, rank what is new, mail it.

The order matters. Listings are marked seen only after the mail that carried them went, so a
failed send leaves them new for the next sweep; a shop read for the first time is recorded at
once and announces nothing. A source whose listings cannot be stored is recorded as failed, and
the others go on. A listing the Never words cannot be checked against is held: it stays new for the
next sweep, and the run says how many it held.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fieldkit import (
    collect,
    design,
    health,
    images,
    mail,
    notify,
    people,
    read_sizes,
    runs,
    seen,
    verdict,
)
from fieldkit.db import DB
from fieldkit.llm import LLM
from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image

from . import boards, collection, groupbuys, judge, sources
from .config import Settings

log = logging.getLogger(__name__)
# Whether each shop still works: the alert, the Runs pages, the phone and the metrics.
SOURCES = health.Watch(items=("listing", "listings"))
ENV = Environment(
    loader=FileSystemLoader([Path(__file__).parent / "templates", design.PATH]),
    autoescape=select_autoescape(["html"]),
)
# Pillow warns above this many pixels, width times height, and raises above twice it. The shared
# library (fieldkit) opens every picture here and takes at most 40 million (``images.MAX_PIXELS``),
# so a 48-megapixel phone photo is refused. Set here because the sweep, the pages and the phone's
# routes all load this module before they open a picture.
PHOTO_PIXELS = 25_000_000
Image.MAX_IMAGE_PIXELS = PHOTO_PIXELS
# Use the same four readers for incoming photos as for browser images. Set this
# once before the first sweep or upload, until fieldkit uses them for both.
images.PHOTOS = images.DRAWN
MAX_PICKS, MAX_REST = 20, 40
REFUSED_DAYS = 7  # before a group buy's image that was no usable photo is downloaded again
HEARTBEAT = "heartbeat_week"
SAVED = "Saved. The next sweep ranks new listings against these."
MAX_NOTES, MAX_NEVER = 4000, 200
LIKES = "likes"  # {"notes": str, "never": [words]}, edited on the Likes page


def likes(db: DB) -> dict:
    return likes_from(db.get(LIKES, {}))


def likes_from(got: dict) -> dict:
    never = [str(w).strip().lower() for w in got.get("never", []) if str(w).strip()]
    return {"notes": str(got.get("notes", "")), "never": never}


def likes_version(stored: dict) -> str:
    """What a Likes form was drawn from; a save from an older drawing is refused."""
    return hashlib.sha256(json.dumps(stored, sort_keys=True).encode()).hexdigest()[:16]


class TooLong(ValueError):
    """More than the likes hold. ``field`` is the one to shorten."""

    def __init__(self, field: str, error: str) -> None:
        super().__init__(error)
        self.field = field


def save_likes(db: DB, was: str, notes: str, never: str) -> bool:
    """Store the likes if they are still as the form saw them; False when they changed since.
    The check and the write are one transaction. A field sent back unchanged keeps its stored
    value. Raises ``TooLong`` and stores nothing when there is more than fits: cut short, his words
    would be lost behind a "Saved"."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT value FROM kv WHERE key = ?", (LIKES,)).fetchone()
        stored = json.loads(row["value"]) if row else {}
        if likes_version(stored) != was:
            return False
        new = dict(stored)
        text = notes.replace("\r\n", "\n").strip()
        if text != str(stored.get("notes", "")).strip():
            if len(text) > MAX_NOTES:
                size = f"{len(text):,} characters and can be {MAX_NOTES:,} at most"
                raise TooLong("notes", f"Not saved: the notes are {size}.")
            new["notes"] = text
        words = [w.strip().lower() for w in never.replace("\n", ",").split(",") if w.strip()]
        if words != likes_from(stored)["never"]:
            if len(words) > MAX_NEVER:
                size = f"{len(words):,} Never words and there can be {MAX_NEVER:,} at most"
                raise TooLong("never", f"Not saved: there are {size}.")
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


def rank(
    db: DB, s: Settings, new: list[collect.Item], held: set[tuple[str, str]]
) -> tuple[list[dict], list[dict], int]:
    """Sort this sweep's new listings into (picks, rest), each a list of listing rows, then ask
    again about earlier ones shown without a verdict. Last, the asks the cap has left. The
    (source, key) of each one the Never words cannot be checked against is added to ``held``."""
    c = s.common
    model = LLM(c.llm_url, c.llm_key, c.llm_model)
    mine, owned = likes(db), collection.owned(db)
    asks = s.judge_cap if model.on else 0
    picks: list[dict] = []
    rest: list[dict] = []
    find = "SELECT * FROM listings WHERE source = ? AND key = ?"
    rows = [dict(db.one(find, i.source, i.key)) for i in new]
    ids = {r["id"] for r in rows}
    # Shown unranked, since the model failed or the cap was spent; a 0 without a reason is an answer.
    # Asked about while New shows them, the longest since last asked first, so none blocks the others.
    owed = db.all(
        "SELECT * FROM listings WHERE judged IS NOT NULL AND dropped = 0 AND ranked = 0"
        " AND first_seen >= datetime('now', '-30 days') ORDER BY judged, id"
    )
    for r in rows + [dict(r) for r in owed if r["id"] not in ids]:
        try:
            tags = json.loads(r["tags"])
            hide = unwanted(r["name"], tags, mine["never"])
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("held a listing from %s: %s", r["source"], type(e).__name__)
            held.add((r["source"], r["key"]))
            continue
        # Hidden for good once the sweep succeeds: a Never word removed later applies to
        # listings from then on, since an old one would be shown without a verdict.
        if hide:
            db.run("UPDATE listings SET dropped = 1, judged = ? WHERE id = ?", runs.now(), r["id"])
            continue
        if r["id"] not in ids and asks <= 0:
            continue
        if not (r["photo"] and (s.img_dir / r["photo"]).is_file()):  # a kept file can be gone
            r["photo"] = images.download(r["image"], s.img_dir, referer=r["url"])
        got = None
        if asks > 0:
            asks -= 1
            jpeg = None
            if r["photo"]:
                jpeg = images.as_jpeg((s.img_dir / r["photo"]).read_bytes(), 768)
            told = {"name": r["name"], "shop": r["source"], "tags": tags, "price": r["price"]}
            got = judge.listing(db, model, owned, mine["notes"], told, jpeg)
        r["liked"], r["reason"] = got or (0, "")
        db.run(
            # dropped = 0: hidden by a Never word since removed, it is shown again.
            "UPDATE listings SET dropped = 0, liked = ?, reason = ?, ranked = ?, photo = ?, judged = ?"
            " WHERE id = ?",
            r["liked"],
            r["reason"],
            int(got is not None),
            r["photo"],
            runs.now(),
            r["id"],
        )
        if r["id"] in ids:
            (picks if r["liked"] >= 2 else rest).append(r)
    log.info("ranked %s new, model calls %s", len(new), model.usage.calls)
    return sorted(picks, key=lambda r: -r["liked"]), rest, asks


def buy_photo(db: DB, s: Settings, r: Any, today: str) -> str:
    """The stored photo of a group buy, downloaded when it is owed one, or ''. A download that
    fails is tried again by the next sweep. Bytes that are no usable photo are most likely the
    same tomorrow, so that address rests for ``REFUSED_DAYS``; a new address is tried at once."""
    if r["photo"] and (s.img_dir / r["photo"]).is_file():
        return r["photo"]
    since = (dt.date.fromisoformat(today) - dt.timedelta(days=REFUSED_DAYS)).isoformat()
    resting = r["image"] == r["refused_image"] and r["refused_on"] > since
    photo = ""
    if r["image"] and not resting:
        try:
            raw = images.fetch(r["image"], r["url"])
            try:
                photo = images.store(raw, s.img_dir)
            except ValueError:  # not a photo, or too large a one
                log.warning("photo of group buy %s refused", r["id"])
                db.run(
                    "UPDATE buys SET refused_image = ?, refused_on = ? WHERE id = ?",
                    *(r["image"], today, r["id"]),
                )
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("photo of group buy %s: %s", r["id"], type(e).__name__)
    db.run("UPDATE buys SET photo = ? WHERE id = ?", photo, r["id"])
    return photo


def read_buys(
    db: DB,
    s: Settings,
    run_id: int,
    asks: int,
    catalogs: dict | None = None,
    held: set[tuple[str, str]] | None = None,
) -> set[tuple[str, str]]:
    """Only rank and mail buys from trackers that returned a complete list this sweep. A buy the
    Never words cannot be checked against is added to ``held`` and is not in the answer."""
    today = dt.datetime.now(ZoneInfo(s.common.timezone)).date().isoformat()
    fresh: set[tuple[str, str]] = set()
    results = {}
    for source, read in groupbuys.trackers(catalogs or {}).items():
        began = dt.datetime.now()
        try:
            buys = read(today)
            seconds = (dt.datetime.now() - began).total_seconds()
            # Check nested text such as vendor names before either list is stored.
            json.dumps(buys, ensure_ascii=False).encode()
            if source == groupbuys.SOURCE:
                count = groupbuys.store(db, buys, today, source)
                fresh.update((source, b["key"]) for b in buys if b["live"])
            else:
                count = sum(b["live"] for b in buys)
                results[source] = buys
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("source %s failed: %s", source, type(e).__name__)
            health.fault(db, run_id, source, e)
            runs.source(db, run_id, source, error=type(e).__name__)
            continue
        partial = isinstance(buys, boards.Cut)
        runs.source(db, run_id, source, count=count, seconds=seconds, partial=partial)
    if results:
        try:
            keys = groupbuys.combine(db, results, today)
            fresh.update((groupbuys.KEYBOARDS, key) for key in keys)
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("keyboard lists not stored: %s", type(e).__name__)
            for source in results:  # none of them was
                runs.source(db, run_id, source, error=type(e).__name__)
    if not fresh:
        return fresh
    c = s.common
    model = LLM(c.llm_url, c.llm_key, c.llm_model)
    mine, owned = likes(db), collection.owned(db)
    said = groupbuys.said(db)
    live = db.all(
        "SELECT * FROM buys WHERE gone = 0 AND (ends = '' OR ends >= ?) ORDER BY ends = '', ends",
        today,
    )
    for r in live:
        if (r["source"], r["key"]) not in fresh:
            continue
        # A Never word turns a buy down as he would have: listed still, never mailed or ranked.
        try:
            hide = not r["vote"] and unwanted(r["name"], [], mine["never"])
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("held a buy from %s: %s", r["source"], type(e).__name__)
            fresh.discard((r["source"], r["key"]))  # so no mail carries it, or marks it
            if held is not None:
                held.add((r["source"], r["key"]))
            continue
        if hide:
            try:
                groupbuys.rate(db, r["id"], "bad", seen=r["vote_rev"])
                continue
            except verdict.Stale:
                # Rank a new Good normally. If the rating was cleared, leave the
                # Never check for next time without mailing or marking the buy.
                current = db.one("SELECT vote FROM buys WHERE id = ?", r["id"])
                if not current or not current["vote"]:
                    fresh.discard((r["source"], r["key"]))
                    continue
                if current["vote"] == "bad":
                    continue
        # Every open buy is owed a photo, whether or not the model has spoken.
        photo = buy_photo(db, s, r, today)
        # Turned down, it is never ranked; unjudged otherwise, it waits for a later sweep.
        if r["vote"] == "bad" or r["judged"] or not model.on or asks <= 0:
            continue
        asks -= 1
        jpeg = images.as_jpeg((s.img_dir / photo).read_bytes(), 768) if photo else None
        told = {
            "name": r["name"],
            "kind": (
                "keyboard interest check"
                if r["interest"]
                else (
                    "keyboard group buy"
                    if r["source"] == groupbuys.KEYBOARDS
                    else "keycap set group buy"
                )
            ),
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
    return fresh


def send(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    db: DB,
    s: Settings,
    picks: list[dict],
    rest: list[dict],
    more: int = 0,
    new_buys: list[dict] | None = None,
    closing: list[dict] | None = None,
) -> str:
    """Mail the picks and the rest, or the weekly heartbeat when both are empty; 'sent',
    'off', ``people.NOBODY`` when only the alert was wanted, or 'failed: <reason>'."""
    c = s.common
    if not people.ready(c):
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
    notes = [f"{more} more new on the New page."] if more else []
    notes += [f"{more_buys} more new group buys on the Group buys page."] if more_buys else []
    html = mail.render(
        ENV.get_template("mail.html"),
        count=len(picks) + len(rest) + len(new_buys) + len(closing),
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
    result = people.NOBODY
    to = people.addressed(db, c)  # whoever opted in, as of now
    if to.mail_on:
        result = mail.send(
            *(c.smtp_host, c.smtp_port, c.mail_from, to.mail_to),
            *(subject, html, text, photos, "Endgame"),
        )
        # With common=, a mail that failed is one quiet alert until one has gone out.
        # The history opens the page the mail is about: its buys, or New for its listings. Not
        # Today, which a later sweep empties.
        about = "/buys" if new_buys or closing else "/new"
        notify.keep(db, subject, "", result, link=c.link(about), common=c)
    if result in ("sent", people.NOBODY) and picks:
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
        reached = getattr(pushed, "took", False)  # a phone has it, whatever the channels said
        if result == people.NOBODY and pushed.startswith("failed") and not reached:
            return pushed  # it was all there was to send, so the listings stay new
    return result


def nudge(db: DB, s: Settings, buys: list[dict]) -> None:
    """One alert for each favourite at a deadline stage, marked only when it went."""
    c = s.common
    for b in buys:
        title, body, button = notify.compose(
            "Closing soon", b["name"], [b["when"], b["shops"]], "group buy"
        )
        pushed = notify.send(
            c.apprise_urls,
            title,
            body,
            c.link(f"/buys?show=fav#buy-{b['id']}"),
            button,
            db=db,
            common=c,
            open="buys",
            collapse=f"buy-{b['id']}",  # the last day's takes the place of the week's
        )
        log.info("favourite alert: %s", pushed)
        # A phone may have taken what a channel refused: it arrived, so it is not sent again.
        if getattr(pushed, "took", pushed == "sent"):
            db.run("UPDATE buys SET nudged = ? WHERE id = ?", b["reminder_stage"], b["id"])


def heartbeat(db: DB, s: Settings) -> str:
    """On a Monday with nothing to show, one short mail a week says the watch still runs."""
    day = dt.datetime.now(ZoneInfo(s.common.timezone))
    week = f"{day.isocalendar().year}-{day.isocalendar().week}"
    on = people.addressed(db, s.common).mail_on
    if not on or day.weekday() != 0 or db.get(HEARTBEAT, "") == week:
        return "nothing new"
    result = send(db, s, [], [])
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
        held: set[tuple[str, str]] = set()  # left new, for the next sweep
        catalogs: dict = {}
        dropped = 0
        for got in collect.run(sources.jobs(catalogs)):
            dropped += got.dropped
            if got.items is None:  # a failed read is not an empty one
                runs.source(db, run_id, got.name, error=got.error, seconds=got.seconds)
                continue
            try:
                store(db, got.items)
                fresh = set(seen.fresh(db, got.name, [i.key for i in got.items]))
            except Exception as e:  # pylint: disable=broad-exception-caught
                log.warning("source %s failed: %s", got.name, type(e).__name__)
                runs.source(db, run_id, got.name, error=type(e).__name__, seconds=got.seconds)
                continue
            # everything the shop shows, new or not: a list that collapses is a broken read
            health.note(
                db, run_id, got.name, listed=len(got.items), links=[i.key for i in got.items]
            )
            runs.source(db, run_id, got.name, count=len(got.items), seconds=got.seconds)
            new += got.items[:sample] if sample else [i for i in got.items if i.key in fresh]
            read[got.name] = [i.key for i in got.items]
        picks, rest, asks = rank(db, s, new, held)
        new_buys: list[dict] = []
        closing: list[dict] = []
        if not sample and (trackers := read_buys(db, s, run_id, asks, catalogs, held)):
            today = dt.datetime.now(ZoneInfo(s.common.timezone)).date()
            new_buys, closing = groupbuys.due(db, today, s.regions)
            new_buys = [b for b in new_buys if (b["source"], b["key"]) in trackers]
            closing = [b for b in closing if (b["source"], b["key"]) in trackers]
            if notify_on:  # not behind the mail: an alert is owed whether or not one went
                owed = groupbuys.nudges(db, today, s.regions)
                nudge(db, s, [b for b in owed if (b["source"], b["key"]) in trackers])
        call = bool(new_buys or closing)
        # One mail carries only so many; the others are on the New page, and are not marked
        # as mailed.
        more = len(picks[MAX_PICKS:]) + len(rest[MAX_REST:])
        picks, rest = picks[:MAX_PICKS], rest[:MAX_REST]
        if not notify_on:
            result = "off" if new or call else "nothing new"
        elif picks or rest or call:
            result = send(db, s, picks, rest, more, new_buys, closing if call else [])
        elif db.one(
            "SELECT 1 FROM run_sources WHERE run_id = ? AND error IS NULL AND count IS NOT NULL",
            run_id,
        ):
            result = heartbeat(db, s)
        else:
            result = "nothing read"
        if result in ("sent", people.NOBODY):
            stamp = runs.now()  # one for the whole mail
            ids = [(stamp, r["id"]) for r in picks + rest]
            with db.tx() as c:
                c.executemany("UPDATE listings SET mailed = ? WHERE id = ?", ids)
            if call:
                groupbuys.sent(db, new_buys[:MAX_REST], closing)
        for name, keys in read.items():
            if sample:
                break
            if result in ("sent", "nothing new", people.NOBODY) or not seen.baselined(db, name):
                seen.commit(db, name, [k for k in keys if (name, k) not in held])
        # Held and dropped listings are on the Runs page. "off" stays as it is: the last-success
        # gauge (web.py) looks for that one word.
        if result != "off":
            result += f", {len(held)} held: no verdict" if held else ""
            result += f", {dropped} dropped: malformed" if dropped else ""
        common = s.common if notify_on else None
        runs.finish(db, run_id, alerts=result, common=common, sources=SOURCES)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.exception("sweep crashed")
        if notify_on:
            # Says why at once, before a write that a full disk could refuse; the cluster's alert
            # on the age of the last success is the net under it.
            notify.crashed(db, s.common, e)
        runs.finish(db, run_id, status="failed", error=type(e).__name__)
    log.info("reads by size since the start: %s", read_sizes.text())
    return run_id
