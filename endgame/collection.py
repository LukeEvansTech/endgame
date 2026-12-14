"""What Luke owns and has on order. The records are built outside the app and loaded as a
whole; the app's database is the only copy the cluster holds."""

from __future__ import annotations

import math

from fieldkit.db import DB

# The dataset's states, grouped the way the pages show them.
GROUPS = {
    "open": "On order",
    "have": "On the shelf",
    "closed": "Cancelled, refunded, sold or lost",
}
# What a piece can be given from the phone: the dataset's states, and one for a seller that is gone.
LOST = "lost: seller gone"
STATES = (
    "received",
    "assumed received",
    "group buy, not yet shipped",
    "chase: balance/ETA",
    "chase: not shipped",
    "check: shipped, no delivery record",
    "cancelled",
    "refunded",
    "sold",
    LOST,
)
GONE = ("cancel", "lost")  # the states the phone's hide setting leaves out
COLUMNS = (
    "id, item, variant, category, maker, vendor, order_ref, bought, gbp_paid,"
    " gbp_is_estimate, seller_status, projected_ship, state"
)


def group(state: str) -> str:
    s = state.lower()
    if s.startswith(("chase", "check", "group buy")):
        return "open"
    if s.startswith(("received", "assumed")):
        return "have"
    return "closed"


def _num(v) -> float | None:
    try:
        n = None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None
    return n if n is not None and math.isfinite(n) else None  # "Infinity" is not a price


def _text(v) -> str:
    return "" if v is None else str(v).strip()


def rows(records: list) -> list[tuple]:
    """Rows for the collection table. Raises ValueError when the file is not the dataset."""
    if not isinstance(records, list) or not records:
        raise ValueError("expected a list of records")
    out, ids = [], set()
    for r in records:
        if not isinstance(r, dict) or not _text(r.get("id")) or not _text(r.get("item")):
            raise ValueError("a record has no id or no item")
        if r["id"] in ids:
            raise ValueError(f"id {r['id']} appears twice")
        ids.add(r["id"])
        out.append(
            (
                _text(r["id"]),
                _text(r["item"]),
                _text(r.get("variant")),
                _text(r.get("category")),
                _text(r.get("maker")),
                _text(r.get("vendor")),
                _text(r.get("order_ref")),
                _text(r.get("date")),
                _num(r.get("gbp_paid")),
                int(bool(r.get("gbp_is_estimate"))),
                _text(r.get("seller_status")),
                _text(r.get("projected_ship")),
                _text(r.get("state")),
            )
        )
    return out


def replace(db: DB, records: list) -> int:
    """Swap the whole collection for ``records`` in one transaction; returns how many. A state
    given in the app outlives the swap: the app's word is the later one."""
    new = rows(records)
    with db.tx() as c:
        c.execute(
            "BEGIN IMMEDIATE"
        )  # a state given while this runs must not fall between read and swap
        kept = c.execute("SELECT state, state_set, id FROM collection WHERE state_set != ''")
        kept = [tuple(r) for r in kept.fetchall()]
        c.execute("DELETE FROM collection")
        marks = ", ".join("?" * 13)
        c.executemany(f"INSERT INTO collection ({COLUMNS}) VALUES ({marks})", new)  # nosec B608
        c.executemany("UPDATE collection SET state = ?, state_set = ? WHERE id = ?", kept)
    return len(new)


def set_state(db: DB, piece: str, state: str, seen: str) -> str | None:
    """Give a piece ``state`` if it still has the state ``seen``. Returns the state it has now,
    which is ``seen``'s replacement when it had changed; None when there is no such piece."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT state FROM collection WHERE id = ?", (piece,)).fetchone()
        if row is None or row["state"] != seen:
            return row and row["state"]
        c.execute(
            "UPDATE collection SET state = ?, state_set = datetime('now') WHERE id = ?",
            (state, piece),
        )
        return state


def owned(db: DB) -> dict[str, list[str]]:
    """What is owned or on order, as names per category: what the judge ranks against."""
    out: dict[str, list[str]] = {}
    for r in db.all("SELECT category, item, state FROM collection ORDER BY bought DESC"):
        names = out.setdefault(r["category"] or "other", [])
        if group(r["state"]) != "closed" and r["item"] not in names:
            names.append(r["item"])
    return out


def photo_links(db: DB, links: dict) -> int:
    """Record where each piece's photo is to be fetched from; returns how many changed. A
    piece keeps the photo it has until the new link's photo has been fetched."""
    if not isinstance(links, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.startswith("https://")
        for k, v in links.items()
    ):
        raise ValueError("expected record ids mapped to https links")
    changed = 0
    for k, v in links.items():
        old = db.one("SELECT url FROM piece_photos WHERE id = ?", k)
        if old is None or old["url"] != v:
            db.run(
                "INSERT INTO piece_photos (id, url) VALUES (?, ?)"
                " ON CONFLICT(id) DO UPDATE SET url = excluded.url",
                k,
                v,
            )
            changed += 1
    return changed


def set_photo(db: DB, piece: str, name: str) -> None:
    """An uploaded photo. It settles the piece's link too, so a fetch still queued for that
    link does not replace it."""
    db.run(
        "INSERT INTO piece_photos (id, photo) VALUES (?, ?)"
        " ON CONFLICT(id) DO UPDATE SET photo = excluded.photo, fetched = url",
        piece,
        name,
    )


def find(
    db: DB, show: str = "", category: str = "", vendor: str = "", q: str = "", hide: str = ""
) -> list[dict]:
    """Records for a page, newest purchase first, undated last. `hide="cancelled"` leaves the
    cancelled and lost ones out, unless the page asked for the group they are in."""
    out = []
    for r in db.all(
        "SELECT c.*, COALESCE(p.photo, '') photo FROM collection c LEFT JOIN piece_photos p"
        " ON p.id = c.id ORDER BY c.bought = '', c.bought DESC, c.item"
    ):
        d = dict(r)
        d["group"] = group(d["state"])
        if show and d["group"] != show:
            continue
        if hide == "cancelled" and show != "closed" and d["state"].lower().startswith(GONE):
            continue
        if category and d["category"] != category:
            continue
        if vendor and d["vendor"] != vendor:
            continue
        words = " ".join(
            [d["item"], d["variant"], d["maker"], d["vendor"], d["order_ref"], d["id"]]
        ).lower()
        if q and not all(w in words for w in q.lower().split()):
            continue
        out.append(d)
    return out
