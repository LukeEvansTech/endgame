"""endgame command line.

python -m endgame serve                 # web UI on :8080 plus the scheduled sweeps
python -m endgame sweep [--no-notify]   # one sweep now
python -m endgame sweep --sample N      # rank the first N per shop; no mail, nothing marked
python -m endgame load FILE             # replace the collection from collection.json
python -m endgame push-test             # one test alert to every registered phone
python -m endgame push-forget DEVICE    # remove one, by the characters push-test shows
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from fieldkit import logs, push
from fieldkit.db import DB

from . import collection, config, sweep
from .db import open_db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="endgame")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sw = sub.add_parser("sweep")
    sw.add_argument("--no-notify", action="store_true")
    sw.add_argument("--sample", type=int, default=0)
    sub.add_parser("load").add_argument("file", type=Path)
    sub.add_parser("push-test")
    sub.add_parser("push-forget").add_argument("device")
    a = ap.parse_args(argv)
    logs.setup()
    s = config.load()
    db = open_db(s.common.db_path)

    if a.cmd == "serve":
        import uvicorn  # pylint: disable=import-outside-toplevel

        from .web import create_app  # pylint: disable=import-outside-toplevel

        app = create_app(s, db, start_scheduler=True)
        port = int(os.environ.get("PORT", "8080"))
        uvicorn.run(app, host=s.bind_address, port=port, log_config=None)
        return 0
    if a.cmd == "push-test":
        return push_test(db, s)
    if a.cmd == "push-forget":
        return push_forget(db, a.device)
    if a.cmd == "load":
        print(f"{collection.replace(db, json.loads(a.file.read_text(encoding='utf-8')))} loaded")
        return 0
    run_id = sweep.run(db, s, trigger="cli", notify_on=not a.no_notify, sample=a.sample)
    row = db.one("SELECT status, alerts FROM runs WHERE id = ?", run_id)
    if row is None or row["status"] not in ("success", "partial"):
        return 1
    return 1 if row["alerts"].startswith("failed") else 0


def push_test(db: DB, s: config.Settings) -> int:
    """0 when every phone took the alert, or none is registered."""
    with db.tx() as c:
        c.executescript(push.SCHEMA)  # the table the phone's first registration would make
    results = push.test(db, s.common)
    if not results and not db.all("SELECT 1 FROM fk_devices LIMIT 1"):
        print("No devices registered.")
        return 0
    print(push.report(results))
    return 0 if results and all(r.status == 200 for r in results) else 1


def push_forget(db: DB, device: str) -> int:
    """0 when the one phone whose token starts with ``device`` was removed."""
    said = push.forget_device(db, device)
    print(said)
    return 0 if said == "removed" else 1


if __name__ == "__main__":
    sys.exit(main())
