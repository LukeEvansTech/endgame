"""What Luke owns and has on order. The records are built outside the app and loaded as a
whole; the app's database is the only copy the cluster holds."""

from __future__ import annotations

import math

from fieldkit.db import DB
from fieldkit.find import matches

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


LOADED = ", ".join(f"c.{n.strip()}" for n in COLUMNS.split(",") if n.strip() != "state")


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
    given on the phone is kept apart (``piece_states``) and outlives the swap."""
    new = rows(records)
    with db.tx() as c:
        c.execute("DELETE FROM collection")
        marks = ", ".join("?" * 13)
        c.executemany(f"INSERT INTO collection ({COLUMNS}) VALUES ({marks})", new)  # nosec B608
    return len(new)


def version(changes: int, state: str) -> str:
    """What a screen saw of a piece's state: how often the phone changed it, and the state, so
    a load of the dataset that changed it counts as a change too."""
    return f"{changes}:{state}"


def set_state(db: DB, piece: str, state: str, seen: str) -> str | None:
    """Give a piece ``state`` if its version is still ``seen``. Returns the version it had, which
    is not ``seen`` when nothing was written; None when there is no such piece."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT COALESCE(s.state, c.state) state, COALESCE(s.version, 0) changes"
            " FROM collection c LEFT JOIN piece_states s ON s.id = c.id WHERE c.id = ?",
            (piece,),
        ).fetchone()
        if row is None:
            return None
        had = version(row["changes"], row["state"])
        if had == seen:
            c.execute(
                "INSERT INTO piece_states (id, state, version, set_at)"
                " VALUES (?, ?, ?, datetime('now')) ON CONFLICT(id) DO UPDATE SET"
                " state = excluded.state, version = excluded.version, set_at = excluded.set_at",
                (piece, state, row["changes"] + 1),
            )
        return had


def owned(db: DB) -> dict[str, list[str]]:
    """What is owned or on order, as names per category: what the judge ranks against."""
    out: dict[str, list[str]] = {}
    for r in find(db):
        names = out.setdefault(r["category"] or "other", [])
        if group(r["state"]) != "closed" and r["item"] not in names:
            names.append(r["item"])
    return out


def photo_links(db: DB, links: dict) -> int:
    """Record where each piece's photo is to be fetched from; returns how many changed. A
    piece keeps the photo it has until the new link's photo has been fetched, and an uploaded
    photo (one with no link, see ``set_photo``) for good."""
    if not isinstance(links, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.startswith("https://")
        for k, v in links.items()
    ):
        raise ValueError("expected record ids mapped to https links")
    changed = 0
    for k, v in links.items():
        old = db.one("SELECT url, photo FROM piece_photos WHERE id = ?", k)
        if old and old["photo"] and not old["url"]:
            continue
        if old is None or old["url"] != v:
            db.run(
                "INSERT INTO piece_photos (id, url) VALUES (?, ?)"
                " ON CONFLICT(id) DO UPDATE SET url = excluded.url"
                " WHERE url != '' OR photo = ''",  # an upload may have landed since the read
                k,
                v,
            )
            changed += 1
    return changed


def set_photo(db: DB, piece: str, name: str) -> None:
    """An uploaded photo. It drops the piece's link, which marks the photo as his own: no fetch,
    queued or from a later import, replaces it."""
    db.run(
        "INSERT INTO piece_photos (id, photo) VALUES (?, ?)"
        " ON CONFLICT(id) DO UPDATE SET photo = excluded.photo, url = '', fetched = ''",
        piece,
        name,
    )


def words(i: dict) -> str:
    """What a piece is searched by: its row but the price and date, and its order number."""
    keys = ("id", "item", "variant", "category", "maker", "vendor", "order_ref", "state")
    return " ".join([*(i[k] for k in keys), i["projected_ship"]])


_PIECES = (
    f"SELECT {LOADED}, c.state loaded, COALESCE(s.state, c.state) state,"  # nosec B608
    " COALESCE(s.version, 0) changes, COALESCE(p.photo, '') photo FROM collection c"
    " LEFT JOIN piece_photos p ON p.id = c.id LEFT JOIN piece_states s ON s.id = c.id"
)
_ORDER = " ORDER BY c.bought = '', c.bought DESC, c.item, c.rowid"


def shape(row) -> dict:
    item = dict(row)
    item["group"] = group(item["state"])
    item["version"] = version(item.pop("changes"), item["state"])
    return item


def one(db: DB, piece_id: str) -> dict | None:
    row = db.one(_PIECES + " WHERE c.id = ?", piece_id)
    return shape(row) if row is not None else None


def page(db: DB, start: int, limit: int) -> tuple[list[dict], int]:
    """An unfiltered page and its count from one snapshot."""
    with db.tx() as c:
        c.execute("BEGIN")
        count = c.execute("SELECT COUNT(*) FROM collection").fetchone()[0]
        rows = c.execute(_PIECES + _ORDER + " LIMIT ? OFFSET ?", (limit, start))
        return [shape(r) for r in rows], count


def find(
    db: DB, show: str = "", category: str = "", vendor: str = "", q: str = "", hide: str = ""
) -> list[dict]:
    """Records for a page, newest purchase first, undated last."""
    pieces = [shape(r) for r in db.all(_PIECES + _ORDER)]
    return select(pieces, show, category, vendor, q, hide)


def select(
    pieces: list[dict], show: str, category: str, vendor: str, q: str, hide: str
) -> list[dict]:
    """Reuse the shelf read. Hiding cancelled and lost pieces still allows their own group."""
    if not (show or category or vendor or q or hide):
        return pieces
    out = []
    for d in pieces:
        if show and d["group"] != show:
            continue
        if hide == "cancelled" and show != "closed" and d["state"].lower().startswith(GONE):
            continue
        if category and d["category"] != category:
            continue
        if vendor and d["vendor"] != vendor:
            continue
        if not matches(q, words(d)):
            continue
        out.append(d)
    return out
