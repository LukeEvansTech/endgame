"""The phone's JSON under /api/v1: what the pages show, in the pages' words. It writes a
piece's state and photo, the likes, the verdict on a group buy, and fieldkit's own, a phone adding or removing itself for alerts
(``/api/v1/devices/{token}``). Sign-in is the gateway's, as for the pages. Photos are the pages' own ``/img/<name>``,
sent as paths on this server."""

from __future__ import annotations

import base64
import binascii
import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Body, FastAPI, Path, Request
from fieldkit import api, images, photos, scheduler, verdict
from fieldkit.db import DB

from . import collection, groupbuys, sweep
from .config import Settings

NEW_GROUPS = {"picks": "For you", "other": "Other new listings"}
NO_LISTINGS = (
    "No new listings to show yet. A shop's first read is a baseline, so listings appear from"
    " the first sweep after it that finds something new."
)
WATCH_OFF = "The watch for new listings is off, so no shop is being read."
NOT_LOADED = ("No collection yet", "The collection is loaded on the web app's Runs page.")
HIDDEN = ("Nothing to show", "Cancelled and lost orders are hidden. Settings shows them again.")
NO_MATCH = ("Nothing matches", "Reset the filters or clear the search to see more.")
# A tile's badge has room for two words; the piece screen keeps the whole state.
BADGE = {
    "check: shipped, no delivery record": "check delivery",
    "group buy, not yet shipped": "in group buy",
}
PHOTO_UPLOAD = 25_000_000
PHOTO_HELP = (
    "Choose a JPEG, PNG, WebP or GIF up to 40 megapixels. "
    "For a larger photo, upload a smaller copy."
)
NO_ORDERS = ("Nothing on order", "Nothing is on order or waiting to be chased.")


def empty(title: str, text: str = "") -> dict[str, str]:
    """What a screen with nothing to list says."""
    return {"title": title, "text": text}


def gbp(value: float | None) -> str:
    if value is None:
        return "–"
    return f"£{value:,.0f}" if value == int(value) else f"£{value:,.2f}"


def paid(i: dict) -> str:
    return gbp(i["gbp_paid"]) + (" est." if i["gbp_is_estimate"] else "")


def total(items: list[dict]) -> tuple[str, str]:
    """What was paid for ``items``, and a note on the ones with no price."""
    unpriced = sum(1 for i in items if i["gbp_paid"] is None)
    note = f"{unpriced} with no price on record" if unpriced else ""
    return gbp(sum(i["gbp_paid"] or 0 for i in items)), note


def photo(name: str) -> str | None:
    return f"/img/{name}" if name else None


def piece(i: dict) -> dict[str, Any]:
    return {
        "id": i["id"],
        "item": i["item"],
        "line": " · ".join(x for x in (i["category"], i["maker"], i["variant"]) if x),
        "seller": i["vendor"] or "Seller not known",
        "bought": i["bought"] or "No date",
        "paid": paid(i),
        "state": BADGE.get(i["state"], i["state"]),
        "tone": "warn" if i["group"] == "open" else "plain",
        "photo": photo(i["photo"]),
    }


def facts(i: dict) -> list[dict[str, str]]:
    """The piece page's facts, worded as that page words them."""
    rows = [
        ("Record", i["id"]),
        ("Kind", i["category"] or "Not set"),
        ("Variant", i["variant"] or "Not set"),
        ("Maker", i["maker"] or "Not set"),
        ("Seller", i["vendor"] or "Not known"),
        ("Order", i["order_ref"] or "No reference"),
        ("Bought", i["bought"] or "No date"),
        ("Paid", gbp(i["gbp_paid"]) + (" (estimate)" if i["gbp_is_estimate"] else "")),
        ("Seller says", i["seller_status"] or "Nothing on record"),
        ("Ships", i["projected_ship"] or "No estimate on record"),
    ]
    return [{"label": k, "value": v} for k, v in rows]


def listing(r: Any) -> dict[str, Any]:
    return {
        "id": r["id"],
        "name": r["name"],
        "source": r["source"],
        "caption": " · ".join(x for x in (r["source"], r["reason"]) if x),
        # Shop text is data: only a web address is sent as something to open.
        "url": r["url"] if r["url"].startswith(("https://", "http://")) else "",
        "price": r["price"] or "No price shown",
        "reason": r["reason"],
        "first_seen": api.iso(r["first_seen"]),
        "photo": photo(r["photo"]),
    }


def group_buy(b: dict) -> dict[str, Any]:
    """A buy as ``groupbuys.shape`` gives it, in the words of its cell on the page."""
    kind = "Keyboard" if b["kind"] == "keyboard" else "Keycaps"
    links = {url: word for word, url in b["links"]}
    if b["kind"] == "keyboard":  # the page links each of a board's shops by name
        links = {v["url"]: f"Open at {v['name']}" for v in b["vendors"] if v["url"]} | links
    return {
        "id": b["id"],
        "name": b["name"],
        # The date a countdown runs to, which the page prints beside it.
        "when": b["when"] if b["ends"] in b["when"] else f"{b['when']} · {b['ends']}",
        "mine": b["mine"],
        "line": " · ".join(x for x in (kind, b["designer"]) if x),
        "shops": ", ".join(v["name"] for v in b["vendors"]),
        "reason": b["reason"],
        "photo": photo(b["photo"]),
        "links": [{"label": word, "url": url} for url, word in links.items()],
        "rating": b["vote"] or "",
        "version": b["vote_rev"],
        "fav": bool(b["fav"]),
    }


def choices(first: str, values: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"value": v, "word": w} for v, w in [("", first), *values]]


def mount(app: FastAPI, db: DB, s: Settings, delivered: str) -> None:
    api.deadline_reminders(
        app,
        db,
        windows=groupbuys.WINDOWS,
        schedule=(
            "Email and phone alerts for favourite group buys on the first successful "
            "check at each selected time."
        ),
    )
    api.mount(
        app,
        name="endgame",
        version=s.common.version,
        db=db,
        next_run=lambda: (
            scheduler.next_time(s.schedule, s.common.timezone) if s.watch_on else None
        ),
        delivered=delivered,
        common=s.common,
        sources=sweep.SOURCES,
    )

    def today() -> dt.date:
        return dt.datetime.now(ZoneInfo(s.common.timezone)).date()

    @app.get("/api/v1/buys")
    def buys(show: str = "", kind: str = "") -> dict[str, Any]:
        """The home page: group buys, the soonest deadline first."""
        if show not in groupbuys.SHOWS or kind not in groupbuys.KINDS:
            raise api.Problem(404, "No such list of group buys.")
        found = groupbuys.find(db, today(), s.regions, show)
        return {
            "filters": {
                "show": [{"value": v, "word": w} for v, w in groupbuys.SHOWS.items()],
                "kind": [{"value": v, "word": w} for v, w in groupbuys.KINDS.items()],
            },
            "empty": empty("No group buys here", groupbuys.nothing(show, kind)),
            "items": [group_buy(b) for b in found if not kind or b["kind"] == kind],
        }

    @app.get("/api/v1/buys/{buy_id}")
    def one_buy(buy_id: int = Path(ge=1, lt=2**63)) -> dict[str, Any]:
        """Recheck a detail even when the buy no longer matches the list filters."""
        row = db.one("SELECT * FROM buys WHERE id = ?", buy_id)
        if row is None:
            raise api.Problem(404, "Group buy not found.")
        day = today()
        if row["ends"] and row["ends"] < day.isoformat():
            raise api.Problem(410, f"This group buy closed on {row['ends']}.")
        if row["gone"] or not groupbuys.listed(row, day.isoformat()):
            raise api.Problem(410, "This group buy is no longer listed.")
        return group_buy(groupbuys.shape(row, day, s.regions))

    @app.put("/api/v1/buys/{buy_id}/rating")
    def rate_buy(
        buy_id: int = Path(lt=2**63), rating: str = Body(...), seen: int = Body(...)
    ) -> dict[str, Any]:
        """ "good", "bad" or "" for none; ``seen`` is the version the phone showed."""
        try:
            done = groupbuys.rate(db, buy_id, rating, seen)
        except verdict.Stale as e:
            raise api.Problem(
                409, "This has changed since it was loaded. Reload it.", current=e.current
            ) from e
        except ValueError as e:
            raise api.Problem(400, "That is not a rating a group buy can have.") from e
        if done is None:
            raise api.Problem(404, "Group buy not found.")
        row = db.one("SELECT * FROM buys WHERE id = ?", buy_id)
        return group_buy(groupbuys.shape(row, today(), s.regions))

    @app.put("/api/v1/buys/{buy_id}/fav")
    def favourite_buy(
        buy_id: int = Path(lt=2**63), on: bool = Body(..., embed=True)
    ) -> dict[str, Any]:
        """A favourite is reminded of before it closes."""
        if not groupbuys.favourite(db, buy_id, on):
            raise api.Problem(404, "Group buy not found.")
        row = db.one("SELECT * FROM buys WHERE id = ?", buy_id)
        return group_buy(groupbuys.shape(row, today(), s.regions))

    @app.get("/api/v1/shelf")
    def shelf(
        show: str = "", category: str = "", vendor: str = "", q: str = "", hide: str = ""
    ) -> dict:
        everything = collection.find(db)
        items = collection.select(everything, show, category, vendor, q.strip(), hide)
        figure, note = total(items)
        filtered = bool(show or category or vendor or q.strip())
        nothing = NO_MATCH if filtered else ("No pieces", "")
        if q.strip():
            nothing = (f"{NO_MATCH[0]} “{q.strip()}”", NO_MATCH[1])
        if hide == "cancelled" and not filtered:
            nothing = HIDDEN
        return {
            "loaded": bool(everything),
            "pieces": len(items),
            "pieces_label": "Piece" if len(items) == 1 else "Pieces",
            "empty": empty(*(nothing if everything else NOT_LOADED)),
            "paid": figure,
            "paid_note": note,
            "filters": {
                "show": choices("Everything", list(collection.GROUPS.items())),
                "category": choices(
                    "All",
                    [(x, x) for x in sorted({i["category"] for i in everything} - {""})],
                ),
                "vendor": choices(
                    "All",
                    [(x, x) for x in sorted({i["vendor"] for i in everything} - {""})],
                ),
            },
        }

    @app.get("/api/v1/collection")
    def pieces(
        request: Request,
        show: str = "",
        category: str = "",
        vendor: str = "",
        q: str = "",
        hide: str = "",
    ) -> dict[str, Any]:
        page = api.page_number(request)
        start = (page - 1) * api.PER_PAGE
        if not (show or category or vendor or q.strip() or hide):
            rows, count = collection.page(db, start, api.PER_PAGE)
        else:
            items = collection.find(db, show, category, vendor, q.strip(), hide)
            rows, count = items[start : start + api.PER_PAGE], len(items)
        return api.paged([piece(i) for i in rows], page, count)

    @app.get("/api/v1/collection/{piece_id}")
    def one_piece(piece_id: str) -> dict[str, Any]:
        i = collection.one(db, piece_id)
        if i is None:
            raise api.Problem(404, "No piece by that record id.")
        # the dataset's word and the piece's own are offered too, so neither is lost to a change
        return piece(i) | {
            "state": i["state"],
            "facts": facts(i),
            "states": list(
                dict.fromkeys(x for x in (*collection.STATES, i["loaded"], i["state"]) if x)
            ),
            "version": i["version"],
        }

    @app.put("/api/v1/collection/{piece_id}/state")
    def give_state(piece_id: str, state: str = Body(...), seen: str = Body(...)) -> dict[str, Any]:
        """``seen`` is the version the phone showed: a piece changed since is not overwritten."""
        now = one_piece(piece_id)
        api.check_seen(seen, now["version"])
        if state not in now["states"]:
            raise api.Problem(400, "That is not a state a piece can have.")
        had = collection.set_state(db, piece_id, state, seen)
        if had is None:
            raise api.Problem(404, "No piece by that record id.")
        api.check_seen(seen, had)
        return one_piece(piece_id)

    @app.put("/api/v1/collection/{piece_id}/photo")
    def give_photo(piece_id: str, image: str = Body(..., embed=True)) -> dict[str, Any]:
        """``image`` is the picture's bytes in base64, as the phone's JSON calls send data."""
        one_piece(piece_id)
        if len(image) > PHOTO_UPLOAD * 4 // 3 + 4:
            raise api.Problem(413, "That photo is too large.")
        try:
            name = images.store(base64.b64decode(image, validate=True), s.img_dir, 1600)
        except (binascii.Error, ValueError) as e:
            raise api.Problem(400, PHOTO_HELP) from e
        photos.give(db, piece_id, name)
        return one_piece(piece_id)

    @app.get("/api/v1/likes")
    def likes() -> dict[str, Any]:
        """The Likes page as a form the phone draws."""
        stored = db.get(sweep.LIKES, {})  # one read: the form and its version must agree
        now = sweep.likes_from(stored)
        notes = {
            "name": "notes",
            "label": "Notes for the judge",
            "kind": "long",
            "value": now["notes"],
            "help": "What you buy and what you do not. New listings are ranked against these.",
        }
        never = {
            "name": "never",
            "label": "Never",
            "kind": "long",
            "value": ", ".join(now["never"]),
            "help": "Words that hide a listing when its title or tags carry one, separated by commas.",
        }
        return {
            "title": "Likes",
            "groups": [{"fields": [notes, never]}],
            "submit_label": "Save",
            "seen": sweep.likes_version(stored),
        }

    @app.put("/api/v1/likes")
    def save_likes(
        seen: str = Body(...), notes: str = Body(""), never: str = Body("")
    ) -> dict[str, str]:
        """A field left out is empty, as the phone sends a form."""
        try:
            saved = sweep.save_likes(db, seen, notes, never)
        except sweep.TooLong as e:
            raise api.Problem(400, str(e), field=e.field) from e
        if not saved:
            raise api.Problem(
                409, "Your edits were not saved because Likes changed elsewhere.", form=likes()
            )
        return {"message": sweep.SAVED}

    @app.get("/api/v1/orders")
    def orders() -> dict[str, Any]:
        """The On order page: what is not yet on the shelf, by state."""
        items = collection.find(db, show="open")
        by_state: dict[str, list[dict]] = {}
        for i in sorted(items, key=lambda i: (i["state"], i["vendor"], i["bought"])):
            ships, seller = i["projected_ship"], i["vendor"] or "Seller not known"
            by_state.setdefault(i["state"], []).append(
                piece(i)
                | {"ships": ships, "order_line": f"{seller} · ships {ships}" if ships else seller}
            )
        figure, _ = total(items)
        return {
            "count": len(items),
            "count_label": "Order" if len(items) == 1 else "Orders",
            "empty": empty(*NO_ORDERS),
            "paid": figure,
            "groups": [{"state": k, "items": v} for k, v in by_state.items()],
        }

    @app.get("/api/v1/new")
    def new() -> dict[str, Any]:
        """The New page: a month of judged listings, the picks first."""
        shown = db.all(
            "SELECT * FROM listings WHERE judged IS NOT NULL AND dropped = 0"
            " AND first_seen >= datetime('now', '-30 days')"
            " ORDER BY first_seen DESC, liked DESC, name"
        )
        parts = {
            "picks": [listing(r) for r in shown if r["liked"] >= 2],
            "other": [listing(r) for r in shown if r["liked"] < 2],
        }
        return {
            "groups": [{"key": k, "word": w, "items": parts[k]} for k, w in NEW_GROUPS.items()],
            "missing": empty(
                "This listing is no longer here",
                "New shows the last 30 days. The shop may also have removed the listing.",
            ),
            # What to say when both parts are empty.
            "note": NO_LISTINGS if s.watch_on else WATCH_OFF,
            "empty": empty("Nothing new yet", NO_LISTINGS if s.watch_on else WATCH_OFF),
        }
