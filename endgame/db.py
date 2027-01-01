"""The app's schema. The run ledger, the seen-before store, the model answer cache and the
pieces' photos come from fieldkit."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fieldkit import llm_cache, photos, runs, seen
from fieldkit.db import DB, add_column

from .judge import to_you

SCHEMA = runs.SCHEMA + seen.SCHEMA + llm_cache.SCHEMA + photos.SCHEMA + """
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    price TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    -- NULL for a listing no sweep has sorted: a baseline's, which is never announced.
    judged TEXT,
    liked INTEGER NOT NULL DEFAULT 0,
    dropped INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    mailed TEXT,
    photo TEXT NOT NULL DEFAULT '',
    UNIQUE (source, key)
);
-- A group buy and its deadline, from a tracker's list.
CREATE TABLE IF NOT EXISTS buys (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    designer TEXT NOT NULL DEFAULT '',
    -- Dates as the tracker gives them: a day, or empty when not yet known.
    launch TEXT NOT NULL DEFAULT '',
    ends TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    vendors TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    judged TEXT,
    liked INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    photo TEXT NOT NULL DEFAULT '',
    -- His word before the shared verdict store: 1 good, -1 bad. Copied into vote once by
    -- migrate and neither read nor written since: a record of what was there, not a copy.
    want INTEGER NOT NULL DEFAULT 0,
    -- When a mail announced it as new ('baseline' for a first read's); NULL until then.
    announced TEXT,
    -- The last deadline reminder a mail carried: 'soon' or 'last'.
    called TEXT,
    -- The list no longer has it. Kept, so his word on it and its mail history survive.
    gone INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source, key)
);
-- A state given to a piece on the phone. Kept apart from the loaded rows, as photos are, so a
-- load of the dataset never undoes it; version counts the changes, for a stale screen's 409.
CREATE TABLE IF NOT EXISTS piece_states (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    version INTEGER NOT NULL,
    set_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collection (
    id TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    variant TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    maker TEXT NOT NULL DEFAULT '',
    vendor TEXT NOT NULL DEFAULT '',
    order_ref TEXT NOT NULL DEFAULT '',
    bought TEXT NOT NULL DEFAULT '',
    gbp_paid REAL,
    gbp_is_estimate INTEGER NOT NULL DEFAULT 0,
    seller_status TEXT NOT NULL DEFAULT '',
    projected_ship TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT ''
);
"""


def migrate(c: sqlite3.Connection) -> None:
    """Columns added after the first release go here, one ``add_column`` each."""
    # His verdict on a buy as fieldkit's store keeps it: 'good', 'bad' or NULL, its version
    # (from the clock, so no old write fits a later row) and when it last changed.
    c.execute("BEGIN IMMEDIATE")  # two processes starting together must not both add a column
    add_column(c, "buys", "interest", "INTEGER NOT NULL DEFAULT 0")
    add_column(c, "buys", "vote", "TEXT")
    add_column(c, "buys", "voted", "TEXT")
    add_column(c, "buys", "vote_rev", "INTEGER NOT NULL DEFAULT 0")
    # A favourite: a buy he means to join, apart from his verdict on it. nudged is the last
    # deadline alert it was sent, 'soon' or 'last', as called is for the mail.
    add_column(c, "buys", "fav", "INTEGER NOT NULL DEFAULT 0")
    add_column(c, "buys", "nudged", "TEXT")
    # The image address whose bytes were last refused as a photo, and the day: sweep.buy_photo.
    add_column(c, "buys", "refused_image", "TEXT NOT NULL DEFAULT ''")
    add_column(c, "buys", "refused_on", "TEXT NOT NULL DEFAULT ''")
    # A row still at version 0 has not been carried over: his old word is copied once. Asked of
    # the rows, not of the column having just been added, so a start cut short is finished.
    c.execute(
        "UPDATE buys SET vote_rev = CAST(strftime('%s', 'now') AS INTEGER),"
        " vote = CASE want WHEN 1 THEN 'good' WHEN -1 THEN 'bad' END WHERE vote_rev = 0"
    )
    # 1 once the model has answered for a listing, even with a 0 and no reason. A liking or a
    # reason stored without it was an answer; marked here, before a reason below can be emptied.
    add_column(c, "listings", "ranked", "INTEGER NOT NULL DEFAULT 0")
    c.execute("UPDATE listings SET ranked = 1 WHERE ranked = 0 AND (liked != 0 OR reason != '')")
    # Reasons stored before judge.to_you checked them.
    for table in ("buys", "listings"):
        for row_id, reason in c.execute(f"SELECT id, reason FROM {table}").fetchall():  # nosec B608
            if to_you(reason) != reason:
                c.execute(
                    f"UPDATE {table} SET reason = ? WHERE id = ?",  # nosec B608
                    (to_you(reason), row_id),
                )


def open_db(path: Path) -> DB:
    db = DB(path, SCHEMA, migrate)
    with runs.only(db):  # marks a sweep a restart cut off, unless one is alive right now
        pass
    return db
