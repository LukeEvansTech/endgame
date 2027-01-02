"""Pages. Sign-in is the cluster's job (the route sits behind Pocket ID); /img is served on a
second, open route so a mail client can load photos without a session."""

from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Form, HTTPException
from fastapi import Path as InPath
from fastapi import Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import (
    design,
    guard,
    images,
    mail,
    metrics,
    pages,
    people,
    photos,
    read_sizes,
    runs,
    scheduler,
    verdict,
    views,
)
from fieldkit.db import DB

from . import collection, groupbuys, phone, reports, sweep
from .config import Settings
from .db import open_db

SHELF_FILTERS = ("show", "category", "vendor", "q")
HERE = Path(__file__).parent
MAX_UPLOAD = 5_000_000

BUYS = "/buys"
TABS = [
    ("today", "Today", "/today"),
    ("buys", "Group buys", BUYS),
    ("shelf", "Collection", "/collection"),
    ("orders", "On order", "/orders"),
    ("new", "New", "/new"),
    ("likes", "Likes", "/likes"),
    ("reports", "Reports", "/reports"),
    ("runs", "Runs", "/runs"),
    ("notifications", "Notifications", "/notifications"),
    ("settings", "Settings", "/settings"),
]
# The pages of pictures, each with how it opens until one is chosen on Settings, and the pages
# / may open, the first until one is chosen.
BROWSE = [("today", "Today", "viewer", views.BROWSE), ("new", "New", "cards", views.BROWSE)]
HOMES = [("/today", "Today"), (BUYS, "Group buys"), ("/new", "New"), ("/collection", "Collection")]
# Shown on New and Today: judged, and not hidden by a Never word.
SHOWN = "SELECT * FROM listings WHERE judged IS NOT NULL AND dropped = 0"


def address(url: str, other: str = "/new") -> str:
    """A listing's address as a page links it. It is the shop's own text: whitespace in it is
    encoded, and one that is no web address opens ``other`` and never stops the page."""
    try:
        return pages.href(quote(url, safe=":/?#[]@!$&'()*+,;=%~"))
    except ValueError:
        return other


def buy_link(b: dict) -> str:
    """Where Group buys links a buy: the shop's page or its own, else its place on that page."""
    place = pages.href(BUYS, show="" if b["open"] else "coming") + f"#buy-{b['id']}"
    return address(b["link"], place)


def piece_path(request: Request) -> str:
    """An item link keeps only its list filters, never a caller-supplied destination."""
    key = quote(request.path_params["item_id"], safe="")
    return pages.href(f"/item/{key}", pages.list_filters(request, SHELF_FILTERS))


def create_app(s: Settings, opened: DB | None = None, start_scheduler: bool = False) -> FastAPI:
    db = opened or open_db(s.common.db_path)
    # Every write is taken only from the app's own pages; the guard lets reads through.
    app = FastAPI(
        title="endgame", docs_url=None, redoc_url=None, dependencies=[Depends(guard.same_origin)]
    )
    design.mount(app)

    guard.warn_if_open(s.hosts)
    app.add_middleware(guard.HostGuard, hosts=s.hosts)

    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(gbp=phone.gbp, piece_words=collection.words, address=address)
    pages.register(tpl.env, "endgame", TABS, tz=s.common.timezone)
    pages.errors(
        app,
        tpl,
        version=s.common.version,
        forms={
            "/import": ("Back to Runs", "/runs"),
            "/item/{item_id}/photo": lambda req: (
                "Choose another photo",
                piece_path(req) + "#photo",
            ),
            "/likes": ("Back to Likes", "/likes"),
            "/buy/{buy_id}/want": ("Open Group buys", BUYS),
            "/buy/{buy_id}/fav": ("Open Group buys", BUYS),
        },
    )

    off = ("", "The watch for new listings is off")

    def mail_tone(row) -> str | None:
        """A sweep whose mail failed is a failure to the owner, whatever it read."""
        return "bad" if row is not None and (row["alerts"] or "").startswith("failed") else None

    def sweep_item() -> tuple[str, str]:
        """The status line's one item: the watch is off, running, or how the last sweep ended."""
        if not s.watch_on:
            return off
        last = db.one("SELECT * FROM runs WHERE finished IS NOT NULL ORDER BY id DESC")
        return pages.run_item(
            last,
            runs.busy(db),
            "Shops checked",
            "Sweeping now",
            "Shops not checked yet",
            tone=mail_tone(last),
        )

    def base(nav: str) -> dict:
        return {
            "nav": nav,
            "version": s.common.version,
            "sign_out_url": s.common.sign_out_url,
            "sweep_item": sweep_item(),
            "counts": {"orders": len(collection.find(db, show="open")) or None},
        }

    def page(request: Request, name: str, nav: str, *, status_code: int = 200, **ctx):
        return tpl.TemplateResponse(request, name, base(nav) | ctx, status_code=status_code)

    def today() -> dt.date:
        return dt.datetime.now(ZoneInfo(s.common.timezone)).date()

    shows, kinds = groupbuys.SHOWS, groupbuys.KINDS

    @app.get("/")
    def home(request: Request):
        # Group buys was here: a link to it with its filters or its search still opens it.
        filters = pages.list_filters(request, ("show", "kind", "conflict", "q"))
        target = pages.href(BUYS, filters) if filters else views.home(db, HOMES)
        return RedirectResponse(target, status_code=307)

    def not_saved(conflict: int, rows: list[dict]) -> list[tuple[str, str]]:
        """What a page says when a rating was refused because the buy had changed since."""
        if not 0 < conflict < 2**63:
            return []
        # The row the page draws, so the two agree; a Bad vote may have taken it off the page.
        current = next((r for r in rows if r["id"] == conflict), None) or db.one(
            "SELECT name, vote FROM buys WHERE id = ?", conflict
        )
        if not current:
            return []
        choice = (current["vote"] or "no rating").capitalize()
        return [
            (
                "bad",
                f"Your change was not saved. {current['name']} now shows {choice}. Review the refreshed list before rating again.",
            )
        ]

    def pressed(  # pylint: disable=too-many-arguments
        buy_id: int,
        back: str,
        kind: str,
        view: str,
        at: int | None,
        conflict: bool = False,
        gone: bool = False,
    ) -> RedirectResponse:
        """Back to the page a buy was rated on: Today in the view it was drawn in, and at its
        place in the viewer when that sent one, else the list on Group buys."""
        refused = buy_id if conflict else None
        if back == "today":
            view = "viewer" if at is not None else view if view in dict(views.BROWSE) else ""
            target = pages.href("/today", view=view, conflict=refused)
        else:
            show, kind = back if back in shows else "", kind if kind in kinds else ""
            target = pages.href(BUYS, show=show, kind=kind, conflict=refused)
        # A buy rated Bad has left Today: back to the group buys it was among.
        place = "#buys" if gone and back == "today" else f"#buy-{buy_id}"
        place = f"#at{at}" if at is not None else "" if conflict else place
        return RedirectResponse(target + place, 303)

    @app.get(BUYS, response_class=HTMLResponse)
    def buys(request: Request, show: str = "", conflict: int = 0, kind: str = ""):
        """Group buys, the soonest deadline first."""
        if show not in shows or kind not in kinds:
            raise pages.not_found("No such list of group buys", "Open Group buys", BUYS)
        rows = groupbuys.find(db, today(), s.regions, show)
        if kind:
            rows = [r for r in rows if r["kind"] == kind]
        return page(
            request,
            "buys.html",
            "buys",
            buys=rows,
            kind=kind,
            kinds=kinds,
            show=show,
            shows=shows,
            nothing=groupbuys.nothing(show, kind),
            notices=not_saved(conflict, rows),
        )

    @app.post("/buy/{buy_id}/want")
    def buy_want(
        buy_id: int,
        rating: str = Form(""),
        value: str = Form(""),
        back: str = Form(""),
        kind: str = Form(""),
        version: int = Form(-1),
        view: str = Form(""),
        at: int | None = Form(None, ge=0),
    ):
        if value:  # a page opened before the shared store posts value=1, 0 or -1
            rating = {"1": "good", "-1": "bad", "0": "clear"}.get(value, "")
        if at is not None:  # the viewer always sends the word: one already given takes it off
            had = db.one("SELECT vote FROM buys WHERE id = ?", buy_id)
            rating = "clear" if had and had["vote"] == rating else rating
        if rating in ("clear", "good", "bad"):
            try:
                # Versions are non-negative. An old, unversioned form can only reload the list.
                if groupbuys.rate(db, buy_id, "" if rating == "clear" else rating, seen=version):
                    return pressed(buy_id, back, kind, view, at, gone=rating == "bad")
            except verdict.Stale:
                return pressed(buy_id, back, kind, view, at, conflict=True)
        raise pages.not_found("Group buy not found", "Open Group buys", BUYS)

    @app.post("/buy/{buy_id}/fav")
    def buy_fav(
        buy_id: int = InPath(lt=2**63),
        fav: str = Form(""),
        back: str = Form(""),
        kind: str = Form(""),
        view: str = Form(""),
    ):
        if fav in ("on", "off") and groupbuys.favourite(db, buy_id, fav == "on"):
            return pressed(buy_id, back, kind, view, None)
        raise pages.not_found("Group buy not found", "Open Group buys", BUYS)

    def mail_want(fields: dict[str, str], undo: bool = False):
        """A Good or Bad pressed in a mail already sent, set through the page's own write. Undo puts back
        what the press replaced, and only while the buy is at the version that press left."""
        # a mail sent before the shared store said want=1 or want=-1
        rating = fields.get("rating") or {"1": "good", "-1": "bad"}.get(fields.get("want", ""), "")
        was = fields.get("was", "")
        try:
            buy_id, seen = int(fields.get("buy", "")), int(fields.get("version", "0"))
        except ValueError as e:
            raise HTTPException(400) from e
        if rating not in ("good", "bad"):
            raise HTTPException(400)
        row = db.one("SELECT * FROM buys WHERE id = ?", buy_id)
        if row is None:
            raise pages.not_found("Group buy not found", "Open Group buys", BUYS)
        # the Open button goes to the list that shows the buy: one not open yet is on Coming up
        coming = not groupbuys.shape(row, today(), s.regions)["open"]
        show = "interest" if row["interest"] else "coming" if coming else ""
        name, back = row["name"], pages.href(BUYS, show=show) + f"#buy-{buy_id}"
        if not undo:
            replaced, rev = groupbuys.rate(db, buy_id, rating) or ("", 0)
            title = verdict.WORDS[rating][0]
            return title, f"{name} is rated {rating}.", back, {"was": replaced, "version": rev}
        try:
            groupbuys.rate(db, buy_id, was, seen)
        except (verdict.Stale, ValueError):  # ValueError: an Undo page from before the store
            return "Left as it is", f"{name} has changed since, so nothing was changed.", back
        if not was:
            return "Rating removed", f"{name} is unrated again.", back
        return "Rating put back", f"{name} is rated {was} again.", back

    pages.mail_action(
        app,
        tpl,
        db=db,
        path=groupbuys.MAIL_PATH,
        act=mail_want,
        undo=lambda fields: mail_want(fields, undo=True),
    )

    def mailed(keys: list[str]) -> list[dict]:
        """The buys a mail listed that have not closed or left the list, as the rate page draws them."""
        sql = "SELECT * FROM buys WHERE id = ? AND gone = 0 AND (ends = '' OR ends >= ?)"
        found = [db.one(sql, k, today().isoformat()) for k in keys]
        return [
            {
                # The shop is the extra link; one that is also the buy's own page is the only one.
                "links": [{"label": w, "url": u} for w, u in b["links"] if w != groupbuys.OWN_PAGE],
                "key": b["id"],
                "name": b["name"],
                "url": dict(b["links"]).get(groupbuys.OWN_PAGE, ""),
                "photo": f"/img/{b['photo']}" if b["photo"] else "",
                "facts": " · ".join(x for x in (b["when"], b["shops"], b["reason"]) if x),
                "rating": b["vote"] or "",
                "version": b["vote_rev"],
            }
            for b in (groupbuys.shape(r, today(), s.regions) for r in found if r)
        ]

    verdict.rate_page(
        app,
        tpl,
        db=db,
        path=groupbuys.RATE_PATH,
        items=mailed,
        rate=lambda key, rating, seen: groupbuys.rate(db, int(key), rating, seen),
        context=lambda _request: base("buys"),
    )
    # 0.5.0 is the first phone build that opens a mail's link; an older one gets the page.
    mail.open_page(app, tpl, db=db, since="0.5.0")

    @app.get("/collection", response_class=HTMLResponse)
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
            f={"show": show, "category": category, "vendor": vendor, "q": q.strip()},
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

    def browse(request: Request, nav: str, *parts: tuple, **ctx):
        """New and Today: one page of parts, each (title, rows, id, large in Cards, of group
        buys). A part with no rows is not drawn."""
        return page(request, "new.html", nav, parts=[p for p in parts if p[1]], **ctx)

    @app.get("/new", response_class=HTMLResponse)
    def new(request: Request):
        shown = db.all(
            # A month, not a count: the mail sends a burst's overflow here, all of it.
            f"{SHOWN} AND first_seen >= datetime('now', '-30 days')"
            " ORDER BY first_seen DESC, liked DESC, name"
        )
        picks = [r for r in shown if r["liked"] >= 2]
        rest = [r for r in shown if r["liked"] < 2]
        return browse(
            request,
            "new",
            ("For you", picks, "picks", True, False),
            ("Other new listings", rest, "rest", False, False),
        )

    @app.get("/today", response_class=HTMLResponse)
    def new_today(request: Request, conflict: int = 0):
        """What the last sweep that read anything saw for the first time: the group buys, then
        the shops' listings. A sweep that read nothing did not look, so it empties nothing; one
        that found nothing new leaves the page empty, with nothing older in its place."""
        good = db.all(
            f"SELECT id, finished FROM runs WHERE {runs.DELIVERED} ORDER BY id DESC LIMIT 2"
        )
        since = until = ""
        if good:
            # From the first run after the sweep before it: what a run stored and then crashed
            # with is found new by the next sweep that reads.
            after = good[1]["id"] if len(good) > 1 else 0
            since = db.one("SELECT MIN(started) at FROM runs WHERE id > ?", after)["at"]
            until = good[0]["finished"]
        buys, theirs = groupbuys.new_in(db, today(), s.regions, since, until)
        found = db.all(
            f"{SHOWN} AND first_seen BETWEEN ? AND ? ORDER BY liked DESC, name", since, until
        )
        shown = [r for r in found if groupbuys.bare(r["url"]) not in theirs]
        return browse(
            request,
            "today",
            ("Group buys", [b | {"href": buy_link(b)} for b in buys], "buys", True, True),
            # One part: a shop's tags do not say which of the two a listing is.
            ("Pre-orders and in stock", shown, "listings", False, False),
            swept=until,
            notices=not_saved(conflict, buys),
        )

    @app.get("/likes", response_class=HTMLResponse)
    def likes_page(request: Request, saved: str = ""):
        return show_likes(request, saved)

    def show_likes(request: Request, saved="", draft=None, too_long=""):
        stored = db.get(sweep.LIKES, {})  # one read: the form and its version must agree
        return page(
            request,
            "likes.html",
            "likes",
            p=sweep.likes_from(stored),
            was=sweep.likes_version(stored),
            notices=(
                [("bad", too_long or "Your edits were not saved because Likes changed elsewhere.")]
                if draft is not None
                else ([("ok", sweep.SAVED)] if saved else [])
            ),
            status_code=400 if too_long else 409 if draft is not None else 200,
            draft=draft,
        )

    @app.post("/likes")
    def likes_save(
        request: Request, was: str = Form(...), notes: str = Form(""), never: str = Form("")
    ):
        draft = [("Notes", notes), ("Never", never)]
        try:
            saved = sweep.save_likes(db, was, notes, never)
        except sweep.TooLong as e:
            if pages.browser_form(request):
                return show_likes(request, draft=draft, too_long=str(e))
            raise HTTPException(400, str(e)) from e
        if not saved:
            if pages.browser_form(request):
                return show_likes(request, draft=draft)
            raise HTTPException(409, "the likes changed since this page was opened; reload it")
        return RedirectResponse("/likes?saved=1", status_code=303)

    @app.get("/item/{item_id}", response_class=HTMLResponse)
    def item(request: Request, item_id: str):
        filters = pages.list_filters(request, SHELF_FILTERS)
        back = pages.href("/collection", filters)
        found = next((i for i in collection.find(db) if i["id"] == item_id), None)
        if not found:
            raise pages.not_found("Piece not found", "Open the Collection", back)
        return page(
            request,
            "item.html",
            "shelf",
            i=found,
            back=back + "#piece-" + quote(item_id, safe=""),
            upload=pages.href(f"/item/{quote(item_id, safe='')}/photo", filters),
            photo_help=phone.PHOTO_HELP,
        )

    @app.post("/item/{item_id}/photo")
    async def item_photo(request: Request, item_id: str, file: UploadFile | None = None):
        if db.one("SELECT 1 FROM collection WHERE id = ?", item_id) is None:
            if pages.browser_form(request):
                back = pages.href("/collection", pages.list_filters(request, SHELF_FILTERS))
                raise pages.not_found("Piece not found", "Open the Collection", back)
            raise HTTPException(404)
        if file is None:
            if pages.browser_form(request):
                raise HTTPException(400, "no file")
            raise HTTPException(404)
        raw = await file.read(phone.PHOTO_UPLOAD + 1)
        if len(raw) > phone.PHOTO_UPLOAD:
            raise HTTPException(413, "file too large")
        try:
            photos.give(db, item_id, images.store(raw, s.img_dir, 1600))
        except ValueError as e:
            raise HTTPException(400, phone.PHOTO_HELP) from e
        return RedirectResponse(piece_path(request), status_code=303)

    reports.mount(app, tpl, db, s.common.timezone, context=lambda _request: base("reports"))

    def runs_context(_request: Request) -> dict:
        return base("runs") | {
            "stored": {
                "collection": db.one("SELECT COUNT(*) n FROM collection")["n"],
                "listings": db.one("SELECT COUNT(*) n FROM listings")["n"],
            },
            "sizes": read_sizes.text().splitlines() if read_sizes.summary() else [],
        }

    pages.runs_page(
        app,
        tpl,
        db=db,
        # The mail's outcome, as the old Log showed it beside each sweep.
        columns=[("Mail", lambda r: r["alerts"] or "")],
        schedule=s.schedule if s.watch_on else None,
        tz=s.common.timezone,
        tone=mail_tone,
        template="runs.html",
        context=runs_context,
        run_now="/runs/now" if s.watch_on else None,
        status=None if s.watch_on else lambda _request: [off],
        sources=sweep.SOURCES,
    )

    def job(trigger: str) -> bool:
        """The sweep takes the lock itself; 0 back means another sweep holds it."""
        return bool(sweep.run(db, s, trigger))

    if s.watch_on:
        pages.run_now(app, start=lambda trigger: runs.begin(db, job, trigger))

    pages.notifications_page(app, tpl, db=db, context=lambda _request: base("notifications"))
    # everybody gets the mail until they turn it off; the page itself is the one below
    people.mount(app, db=db, common=s.common, default=True)
    views.mount(
        app, tpl, db=db, pages=BROWSE, homes=HOMES, context=lambda _request: base("settings")
    )

    @app.get("/log")
    def old_log():
        return RedirectResponse("/runs", status_code=301)

    @app.post("/import")
    def import_data(kind: str = Form("collection"), file: UploadFile | None = None):
        if file is None:
            raise HTTPException(400, "no file")
        raw = file.file.read(MAX_UPLOAD + 1)
        if len(raw) > MAX_UPLOAD:
            raise HTTPException(413, "file too large")
        try:
            data = json.loads(raw)
            if kind == "collection":
                collection.replace(db, data)
            elif kind == "photos":
                photos.links(db, data)
                threading.Thread(target=photos.fetch, args=(db, s.img_dir), daemon=True).start()
            else:
                raise ValueError("unknown kind")
        except ValueError as e:  # JSONDecodeError is one
            raise HTTPException(400, f"not loaded: {type(e).__name__}") from e
        return RedirectResponse("/runs", status_code=303)

    # every stored picture is named by the hash of its bytes, so a copy never goes stale
    images.mount(app, s.img_dir)

    # The alert reads this gauge: a sweep counts only when it read listings and its mail
    # neither failed nor was switched off with listings waiting.
    delivered = runs.DELIVERED + " AND alerts NOT LIKE 'failed%' AND alerts != 'off'"
    metrics.mount(
        app,
        "endgame",
        s.common.version,
        lambda: runs.last_success(db, delivered),
        lambda: {"listings": db.one("SELECT COUNT(*) n FROM listings")["n"]},
        db=db,
        schedule=s.schedule if s.watch_on else "",
        tz=s.common.timezone,
        sources=sweep.SOURCES,
    )
    phone.mount(app, db, s, delivered)

    if start_scheduler:
        # Photos owed from a load that a restart cut short.
        threading.Thread(target=photos.fetch, args=(db, s.img_dir), daemon=True).start()
    if start_scheduler and s.watch_on:
        # Waits for a sweep someone started by hand, instead of losing the scheduled one.
        scheduler.start(
            s.schedule,
            s.common.timezone,
            lambda: runs.scheduled(db, s.common, s.schedule, job),
            "sweep",
        )
        if scheduler.missed(s.schedule, s.common.timezone, runs.last_started(db)):
            # A fresh volume, or a restart that cost the last scheduled sweep: run it now, not
            # at the next scheduled time, so one badly timed deploy does not lose a day.
            threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app
