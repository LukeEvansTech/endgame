"""Pages. Sign-in is the cluster's job (the route sits behind Pocket ID); /img is served on a
second, open route so a mail client can load photos without a session."""

from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fieldkit import design, metrics, runs, scheduler
from fieldkit.db import DB

from . import collection, sweep
from .config import Settings
from .db import open_db

HERE = Path(__file__).parent
MAX_UPLOAD = 5_000_000


def ago(stamp: str | None) -> str:
    if not stamp:
        return "never"
    mins = int((dt.datetime.now(dt.timezone.utc) - runs.parse(stamp)).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 60 * 36:
        return f"{mins // 60} h ago"
    return f"{mins // 1440} days ago"


def gbp(value: float | None) -> str:
    if value is None:
        return "–"
    return f"£{value:,.0f}" if value == int(value) else f"£{value:,.2f}"


def create_app(s: Settings, opened: DB | None = None, start_scheduler: bool = False) -> FastAPI:
    db = opened or open_db(s.common.db_path)
    app = FastAPI(title="endgame", docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    design.mount(app)
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(ago=ago, gbp=gbp)

    def page(request: Request, name: str, nav: str, **ctx):
        base = {
            "nav": nav,
            "version": s.common.version,
            "running": sweep.BUSY.is_set(),
            "last_run": db.one("SELECT * FROM runs WHERE finished IS NOT NULL ORDER BY id DESC"),
            "open_count": len(collection.find(db, show="open")),
        }
        return tpl.TemplateResponse(request, name, base | ctx)

    @app.get("/", response_class=HTMLResponse)
    def shelf(request: Request, show: str = "", category: str = "", vendor: str = "", q: str = ""):
        everything = collection.find(db)
        items = collection.find(db, show, category, vendor, q.strip())
        return page(
            request,
            "shelf.html",
            "shelf",
            items=items,
            total=sum(i["gbp_paid"] or 0 for i in items),
            unpriced=sum(1 for i in items if i["gbp_paid"] is None),
            f={"show": show, "category": category, "vendor": vendor, "q": q},
            groups=collection.GROUPS,
            categories=sorted({i["category"] for i in everything if i["category"]}),
            vendors=sorted({i["vendor"] for i in everything if i["vendor"]}),
            empty=not everything,
        )

    @app.get("/orders", response_class=HTMLResponse)
    def orders(request: Request):
        items = collection.find(db, show="open")
        by_state: dict[str, list[dict]] = {}
        for i in sorted(items, key=lambda i: (i["state"], i["vendor"], i["bought"])):
            by_state.setdefault(i["state"], []).append(i)
        return page(
            request,
            "orders.html",
            "orders",
            by_state=by_state,
            count=len(items),
            total=sum(i["gbp_paid"] or 0 for i in items),
        )

    @app.get("/new", response_class=HTMLResponse)
    def new(request: Request):
        shown = db.all(
            "SELECT * FROM listings WHERE judged IS NOT NULL AND dropped = 0"
            " ORDER BY first_seen DESC, liked DESC, name LIMIT 300"
        )
        return page(
            request,
            "new.html",
            "new",
            picks=[r for r in shown if r["liked"] >= 2],
            rest=[r for r in shown if r["liked"] < 2],
        )

    @app.get("/likes", response_class=HTMLResponse)
    def likes_page(request: Request, saved: str = ""):
        return page(request, "likes.html", "likes", p=sweep.likes(db), saved=saved)

    @app.post("/likes")
    def likes_save(notes: str = Form(""), never: str = Form("")):
        words = [w.strip() for w in never.replace("\n", ",").split(",") if w.strip()]
        db.put(sweep.LIKES, {"notes": notes.strip()[:4000], "never": words[:200]})
        return RedirectResponse("/likes?saved=1", status_code=303)

    @app.get("/log", response_class=HTMLResponse)
    def log_page(request: Request):
        recent = db.all("SELECT * FROM runs ORDER BY id DESC LIMIT 30")
        return page(
            request,
            "log.html",
            "log",
            recent=[(r, runs.coverage(db, r["id"])) for r in recent],
            next_at=scheduler.next_time(s.schedule, s.common.timezone),
            counts={
                "collection": db.one("SELECT COUNT(*) n FROM collection")["n"],
                "listings": db.one("SELECT COUNT(*) n FROM listings")["n"],
            },
        )

    @app.post("/import")
    async def import_data(file: UploadFile | None = None):
        if file is None:
            raise HTTPException(400, "no file")
        raw = await file.read(MAX_UPLOAD + 1)
        if len(raw) > MAX_UPLOAD:
            raise HTTPException(413, "file too large")
        try:
            collection.replace(db, json.loads(raw))
        except ValueError as e:  # JSONDecodeError is one
            raise HTTPException(400, f"not loaded: {type(e).__name__}") from e
        return RedirectResponse("/log", status_code=303)

    @app.post("/sweep")
    def sweep_now():
        threading.Thread(target=sweep.run, args=(db, s, "manual"), daemon=True).start()
        return RedirectResponse("/log", status_code=303)

    @app.get("/img/{name}")
    def img(name: str):
        path = s.img_dir / name
        if "/" in name or ".." in name or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/jpeg")

    # The alert reads this gauge: a sweep counts only when it read listings and its mail
    # neither failed nor was switched off with listings waiting.
    delivered = runs.DELIVERED + " AND alerts NOT LIKE 'failed%' AND alerts != 'off'"
    metrics.mount(
        app,
        "endgame",
        s.common.version,
        lambda: runs.last_success(db, delivered),
        lambda: {"listings": db.one("SELECT COUNT(*) n FROM listings")["n"]},
    )

    if start_scheduler:
        scheduler.start(s.schedule, s.common.timezone, lambda: sweep.run(db, s), "sweep")
        if db.one("SELECT 1 FROM runs LIMIT 1") is None:
            # A fresh volume: take the baseline now, so the last-success gauge is set well
            # before the stale alert's wait runs out, not at the first scheduled time.
            threading.Thread(target=sweep.run, args=(db, s, "first"), daemon=True).start()
    return app
