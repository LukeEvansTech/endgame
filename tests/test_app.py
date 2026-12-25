"""The behaviours every collector keeps, and this app's own, with the shops, the model and
the mail stubbed. Every record here is made up."""

import datetime as dt
import html
import io
import re
import secrets
import sqlite3
import time
from urllib.parse import parse_qsl, urlsplit

import pytest
from endgame import collection, config, groupbuys, judge, sweep
from endgame.db import open_db
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import collect, pages, runs
from PIL import Image

RECORDS = [
    {
        "id": "K1",
        "item": "Board One",
        "category": "keyboard",
        "vendor": "Shop",
        "date": "2024-01-02",
    }
    | {"gbp_paid": 400, "state": "received"},
    {"id": "K2", "item": "GMK Made Up", "category": "keycaps", "order_ref": "#77"}
    | {"gbp_paid": "Infinity", "state": "chase: not shipped", "projected_ship": "Q1 2027"},
    {"id": "K3", "item": "Sold Board", "category": "keyboard", "state": "refunded"},
]


def item(key, name=""):
    return collect.Item(key, name or f"Item {key}", f"https://shop.example/{key}", "10.00 USD")


BASE = "https://endgame.example.test"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    monkeypatch.setenv("ENDGAME_PUBLIC_URL", "https://endgame.example.test")
    monkeypatch.setenv("ENDGAME_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("ENDGAME_MAIL_FROM", "noreply@example.test")
    monkeypatch.setenv("ENDGAME_MAIL_TO", "me@example.test")
    monkeypatch.setenv("ENDGAME_LLM_URL", "https://llm.example.test")
    monkeypatch.setenv("ENDGAME_LLM_KEY", "k")
    s = config.load()
    state = {"shop": [item("1"), item("2")], "mail": "sent", "sent": [], "like": {}, "buys": []}

    def jobs(_catalogs):
        def read():
            if state["shop"] is None:
                raise TimeoutError("shop down")
            return list(state["shop"])

        return [("Shop", read)]

    def send(*args):
        if state["mail"] == "sent":
            state["sent"].append(args[4])  # the subject
            state["html"], state["text"] = args[5], args[6]
        return state["mail"]

    def listing(_db, _model, _owned, _notes, told, _photo):
        return state["like"].get(told["name"])

    def buys(_today):
        if state["buys"] is None:
            raise TimeoutError("list down")
        return list(state["buys"])

    monkeypatch.setattr(sweep.sources, "jobs", jobs)
    monkeypatch.setattr(groupbuys, "trackers", lambda _: {groupbuys.SOURCE: groupbuys.read})
    monkeypatch.setattr(sweep.groupbuys, "read", buys)
    monkeypatch.setattr(sweep.mail, "send", send)
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: "off")
    monkeypatch.setattr(sweep.judge, "listing", listing)
    monkeypatch.setattr(sweep.images, "download", lambda *a, **k: "")
    # The weekly mail goes on Mondays only; without this, mail counts depend on the day.
    monkeypatch.setattr(sweep, "heartbeat", lambda *a: "nothing new")
    return s, open_db(s.common.db_path), state


def subject(state):
    return [x.split(" (")[0] for x in state["sent"]]


def test_the_first_sweep_is_a_baseline_and_new_listings_are_mailed_once(env):
    s, db, state = env
    sweep.run(db, s)
    assert state["sent"] == []
    state["shop"] = [item("1"), item("2"), item("3", "GMK New"), item("4")]
    state["like"] = {"GMK New": (3, "a GMK set")}
    sweep.run(db, s)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 for you, 1 other new"]
    assert db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL")["n"] == 2


def test_a_failed_send_leaves_the_listing_new(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"], state["mail"] = [item("1"), item("3")], "failed: SMTPConnectError"
    run_id = sweep.run(db, s)
    assert db.one("SELECT alerts FROM runs WHERE id = ?", run_id)["alerts"].startswith("failed")
    assert db.one("SELECT COUNT(*) n FROM listings WHERE mailed IS NOT NULL")["n"] == 0
    state["mail"] = "sent"
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 0 for you, 1 other new"]


def test_a_failed_source_is_not_a_success_and_retires_nothing(env):
    s, db, state = env
    sweep.run(db, s)
    before = runs.last_success(db)
    state["shop"] = state["buys"] = None
    run_id = sweep.run(db, s)
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "failed"
    assert runs.coverage(db, run_id) == [
        "KeycapLendar: FAILED (TimeoutError)",
        "Shop: FAILED (TimeoutError)",
    ]
    assert runs.last_success(db) == before
    assert db.one("SELECT COUNT(*) n FROM listings")["n"] == 2


def test_a_source_that_fails_for_three_days_is_one_quiet_alert(env, monkeypatch):
    s, db, state = env
    alerts = []

    def took(*a):
        alerts.append((a[1], a[5]))
        return "sent", True

    monkeypatch.setattr(sweep.notify, "_send", took)
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: took(*a)[0])

    def next_day(**how):
        # midday, so a change of the clocks never puts two of them on one date
        db.run("UPDATE runs SET started = datetime(date(started, '-1 day'), '+12 hours')")
        sweep.run(db, s, **how)

    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["shop"] = None
    next_day()
    next_day()
    sweep.run(db, s)  # a second sweep on a day is not another day
    assert not alerts
    next_day(notify_on=False)  # quiet when asked to be
    assert not alerts
    state["buys"] += [buy("new", "GMK Fresh", 25)]  # a mail goes, and says nothing of the failure
    next_day()
    next_day()
    assert alerts == [("Problem: Shop has failed for 4 days", sweep.notify.QUIET)]
    assert "GMK Fresh" in state["html"]
    assert not re.search("fail|timeout", state["html"] + state["text"], re.I)
    state["buys"] = None  # now nothing is read at all
    next_day()
    next_day()
    assert alerts[1:] == [("Problem: the sweep failed", sweep.notify.QUIET)]


def test_a_never_word_hides_a_listing_and_a_sample_marks_nothing(env):
    s, db, state = env
    db.put(sweep.LIKES, {"notes": "", "never": ["Deskmat"]})
    sweep.run(db, s)
    state["shop"] = [item("5", "Big deskmat"), item("6", "Deskmats are not the word")]
    sweep.run(db, s, sample=2)
    assert state["sent"] == []
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 0 for you, 1 other new"]
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "Big deskmat" not in client.get("/new").text
    assert "Deskmats are not the word" in client.get("/new").text


def test_only_a_well_formed_answer_is_a_verdict():
    assert judge.verdict({"like": 3, "reason": "x"}) == (3, "x")
    shapes = ({"like": 3}, {"like": 3, "reason": ["x"]}, {"like": 3, "reason": "x", "more": 1})
    for bad in (None, {}, {"like": True}, {"like": 4}, {"like": "2"}, [1], *shapes):
        assert judge.verdict(bad) is None


def test_the_collection_loads_and_its_pages_show_it(env):
    s, db, _ = env
    assert collection.replace(db, RECORDS) == 3
    with pytest.raises(ValueError):
        collection.replace(db, [{"id": "K1"}])
    assert db.one("SELECT COUNT(*) n FROM collection")["n"] == 3  # a bad file replaces nothing
    assert collection.owned(db) == {"keyboard": ["Board One"], "keycaps": ["GMK Made Up"]}
    client = TestClient(create_app(s, db), base_url=BASE)
    home = client.get("/collection").text
    assert "Board One" in home and "£400" in home and "2 with no price" in home
    assert "Sold Board" not in client.get("/collection?show=have").text
    orders = client.get("/orders").text
    assert "GMK Made Up" in orders and "#77" in orders and "Q1 2027" in orders
    assert "Board One" not in orders
    was = sweep.likes_version({})
    form = {"notes": "GMK", "never": "a, b", "was": was}
    assert client.post("/likes", data=form).status_code == 200
    assert client.post("/likes", data=form | {"notes": "late"}).status_code == 409  # a stale form
    assert sweep.likes(db) == {"notes": "GMK", "never": ["a", "b"]}


def test_pages_health_and_metrics(env):
    s, db, _ = env
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    for path in ("/", "/collection", "/orders", "/new", "/likes", "/runs"):
        assert client.get(path).status_code == 200
    assert client.get("/health").json()["ok"] is True
    body = client.get("/metrics").text
    assert "endgame_listings 2" in body
    assert "endgame_last_success_timestamp_seconds 0" not in body
    # The series every app shares: the last run from the ledger, the wait from the schedule.
    assert 'fieldkit_run_last_status{status="success"} 1' in body
    assert "fieldkit_schedule_interval_seconds " in body  # a day, give or take a clock change
    assert client.get("/img/..%2Fendgame.db").status_code == 404


def test_a_crashed_sweep_is_failed_says_so_once_and_shows_in_the_metrics(env, monkeypatch):
    s, db, _ = env
    alerts = []
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: alerts.append((a, k)) or "sent")
    monkeypatch.setattr(sweep, "rank", lambda *a: 1 / 0)
    sweep.run(db, s, notify_on=False)  # quiet when asked to be
    assert not alerts
    run_id = sweep.run(db, s)
    row = db.one("SELECT status, error FROM runs WHERE id = ?", run_id)
    assert (row["status"], row["error"]) == ("failed", "ZeroDivisionError")
    args, kwargs = alerts[0]
    # The error's name only: its message may quote a shop.
    assert args[1:4] == ("Problem: the sweep crashed", "ZeroDivisionError", s.common.link("/runs"))
    assert kwargs["collapse"] == "sweep-crashed" and len(alerts) == 1
    body = TestClient(create_app(s, db), base_url=BASE).get("/metrics").text
    assert 'fieldkit_run_last_status{status="failed"} 1' in body
    assert "fieldkit_run_last_failure_timestamp_seconds " in body
    assert "endgame_last_success_timestamp_seconds 0" in body  # a failed run is no success


def test_pages_and_mail_use_the_shared_design_and_load_nothing_from_elsewhere(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"].append(item("3"))
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    home = client.get("/").text
    assert 'data-app="endgame"' in home
    assert "//fonts." not in home and "cdn" not in home.lower()
    assert client.get("/design/app.css").status_code == 200
    assert client.get("/design/icons/endgame.svg").status_code == 200
    assert "prefers-color-scheme: light" in state["html"]  # the shared frame's light colours
    assert "Item 3" in state["html"]


def jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 30), "navy").save(out, "JPEG")
    return out.getvalue()


def test_a_piece_has_a_page_and_a_photo_that_a_reload_keeps(env):
    s, db, _ = env
    collection.replace(db, RECORDS)
    client = TestClient(create_app(s, db), base_url=BASE)
    first = RECORDS[0]["id"]
    assert "No photo yet" in client.get("/collection").text
    assert RECORDS[0]["item"] in client.get(f"/item/{first}").text
    assert client.get("/item/nope").status_code == 404
    bad = client.post(f"/item/{first}/photo", files={"file": ("a.jpg", b"not a photo")})
    assert bad.status_code == 400
    ok = client.post(
        f"/item/{first}/photo", files={"file": ("a.jpg", jpeg())}, follow_redirects=False
    )
    assert ok.status_code == 303
    name = db.one("SELECT photo FROM piece_photos WHERE id = ?", first)["photo"]
    got = client.get(f"/img/{name}")
    assert got.status_code == 200
    # a browser and the phone keep it: private, a year, and unchanged is a 304 with no bytes
    assert got.headers["cache-control"] == "private, max-age=31536000, immutable"
    again = client.get(f"/img/{name}", headers={"If-None-Match": got.headers["etag"]})
    assert (again.status_code, again.content) == (304, b"")
    collection.replace(db, RECORDS)  # the records are reloaded; the photo stays
    assert f"/img/{name}" in client.get("/collection").text


def test_photo_links_must_be_https_and_a_write_from_another_site_is_refused(env):
    s, db, _ = env
    collection.replace(db, RECORDS)
    assert collection.photo_links(db, {"K1": "https://img.example.test/a.jpg"}) == 1
    assert collection.photo_links(db, {"K1": "https://img.example.test/a.jpg"}) == 0
    with pytest.raises(ValueError):
        collection.photo_links(db, {"K1": "http://img.example.test/a.jpg"})
    client = TestClient(create_app(s, db), base_url=BASE)
    data = {"notes": "x", "never": "", "was": sweep.likes_version({})}
    assert (
        client.post("/likes", data=data, headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        client.post("/likes", data=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code
        == 403
    )
    assert client.post("/likes", data=data, headers={"Origin": BASE}).status_code == 200
    # A name that is not ours is refused outright; the probe path answers under any name.
    assert TestClient(create_app(s, db)).get("/").status_code == 400
    assert TestClient(create_app(s, db)).get("/health").status_code == 200
    assert sweep.likes(db)["notes"] == "x"


def test_with_the_watch_off_no_sweep_starts_and_the_pages_say_so(env, monkeypatch):
    _, db, _ = env
    monkeypatch.setenv("ENDGAME_SCHEDULE", "off")
    off = config.load()
    monkeypatch.setattr(sweep, "run", lambda *a, **k: pytest.fail("a sweep started"))
    client = TestClient(create_app(off, db, start_scheduler=True), base_url=BASE)
    assert "The watch for new listings is off" in client.get("/runs").text
    assert "Run now" not in client.get("/runs").text
    assert client.post("/runs/now").status_code in (404, 405)


def test_run_now_starts_a_sweep_once_and_a_missing_page_is_the_shared_one(env):
    s, db, _ = env
    client = TestClient(create_app(s, db), base_url=BASE)
    assert client.post("/runs/now", follow_redirects=False).headers["location"] == (
        "/runs?run=started"
    )
    for _ in range(100):  # the sweep is on its own thread
        if db.one("SELECT 1 FROM runs WHERE finished IS NOT NULL"):
            break
        time.sleep(0.05)
    assert db.one("SELECT trigger FROM runs")["trigger"] == "manual"
    # While a sweep holds the lock a second press starts nothing.
    with runs.only(db) as mine:
        assert mine
        busy = client.post("/runs/now", follow_redirects=False)
    assert busy.headers["location"] == "/runs?run=busy"
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 1
    assert client.get("/log", follow_redirects=False).headers["location"] == "/runs"
    missing = client.get("/item/none", headers={"accept": "text/html"})
    assert missing.status_code == 404 and "Piece not found" in missing.text
    assert "Open the Collection" in missing.text


def test_a_mail_and_its_alert_are_kept_in_the_history_and_a_failed_mail_as_failed(env, monkeypatch):
    s, db, state = env
    alerts = []
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: alerts.append((a, k)) or "sent")
    sweep.run(db, s)  # the baseline: nothing mailed, nothing kept
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "Endgame:" not in client.get("/notifications").text
    state["shop"].append(item("3", "A Pick"))
    state["like"] = {"A Pick": (3, "a made-up reason")}
    sweep.run(db, s)
    page = client.get("/notifications").text
    assert "Endgame: 1 for you, 0 other new" in page
    args, kwargs = alerts[0]
    assert args[1] == "New for you: A Pick"
    assert kwargs["db"] is db and kwargs["common"] is s.common
    pick = db.one("SELECT id FROM listings WHERE key = '3'")["id"]
    assert kwargs["open"] == f"listings/{pick}"
    state["shop"].append(item("4", "Another"))
    state["mail"] = "failed: SMTPException"
    sweep.run(db, s)
    kept = client.get("/api/v1/notifications").json()["items"]
    assert [k["tone"] for k in kept] == ["bad", "ok"]
    assert [a[1] for a, _ in alerts[1:]] == ["Problem: the mail failed"]  # and not of the pick


def test_a_failed_mail_is_one_alert_until_a_mail_has_gone_out(env, monkeypatch):
    s, db, state = env
    alerts = []
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: alerts.append(a) or "sent")
    sweep.run(db, s)
    state["shop"].append(item("3"))
    state["mail"] = "failed: SMTPException"
    sweep.run(db, s, notify_on=False)  # quiet when asked to be
    assert not alerts
    sweep.run(db, s)
    sweep.run(db, s)
    assert [a[1] for a in alerts] == ["Problem: the mail failed"]
    assert "SMTPException" in alerts[0][2]
    state["mail"] = "sent"
    sweep.run(db, s)
    assert len(alerts) == 1
    state["shop"].append(item("4"))
    state["mail"] = "failed: SMTPException"
    sweep.run(db, s)
    assert [a[1] for a in alerts] == ["Problem: the mail failed"] * 2


def test_a_crash_is_told_even_when_the_run_cannot_be_recorded(env, monkeypatch):
    s, db, _ = env
    alerts = []

    def full(*_a, **_k):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: alerts.append(a) or "sent")
    monkeypatch.setattr(sweep.runs, "finish", full)
    with pytest.raises(sqlite3.OperationalError):
        sweep.run(db, s)
    assert [a[1] for a in alerts] == ["Problem: the sweep crashed"]


def test_sign_out_shows_only_when_set_and_no_page_shows_a_credential(env, monkeypatch):
    _, db, _ = env
    key, password = secrets.token_hex(12), secrets.token_hex(12)
    monkeypatch.setenv("ENDGAME_LLM_KEY", key)
    monkeypatch.setenv("APPRISE_URLS", f"json://user:{password}@notify.example.test")
    monkeypatch.setenv("ENDGAME_LLM_URL", f"https://llm.example.test/v1/{key}")
    plain = TestClient(create_app(config.load(), db), base_url=BASE)
    assert "Sign out" not in plain.get("/").text
    monkeypatch.setenv("ENDGAME_SIGN_OUT_URL", "/oauth2/logout")
    collection.replace(db, RECORDS)
    client = TestClient(create_app(config.load(), db), base_url=BASE)
    assert '<a href="/oauth2/logout">Sign out</a>' in client.get("/").text
    paths = (
        "/",
        "/collection",
        "/orders",
        "/new",
        "/likes",
        "/runs",
        "/item/K1",
        "/metrics",
        "/health",
    )
    for path in paths:
        body = client.get(path).text
        assert key not in body and password not in body, path


# Group buys: the tracker's list read, shown by deadline, ranked and mailed. Every buy is made up.
TODAY = dt.date.today()
PIC = "https://pics.example/v0/b/x/o/keysets%2Fa.png?alt=media"


def day(n):
    return (TODAY + dt.timedelta(days=n)).isoformat()


def buy(key, name, ends, launch=-5, **more):
    vendors = [
        {"name": "Far Shop", "region": "America", "url": "https://far.example/" + key},
        {"name": "Near Shop", "region": "United Kingdom", "url": "https://near.example/" + key},
    ]
    row = {"key": key, "name": name, "designer": "Someone", "launch": day(launch)}
    row |= {"ends": day(ends) if ends is not None else "", "url": "https://ic.example/" + key}
    return row | {"image": "", "vendors": vendors, "notes": "Base £100", "live": True} | more


def value(v):
    if isinstance(v, list):
        return {"arrayValue": {"values": [value(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: value(x) for k, x in v.items()}}}
    return {"stringValue": v}


def doc(key, **fields):
    return {
        "name": f"projects/x/documents/keysets/{key}",
        "fields": value(fields)["mapValue"]["fields"],
    }


def test_a_shop_is_read_under_this_apps_name_and_a_refusal_is_a_failed_read(monkeypatch):
    asked = {}

    class Answer:
        status_code = 200

        body = b'{"products": [{"id": 7, "title": "A Board", "handle": "a-board"}]}'

        def iter_content(self):
            yield from (self.body[:9], self.body[9:])

        def close(self):
            asked["closed"] = True

    def get(url, **kw):
        asked.update(kw, url=url)
        return Answer()

    monkeypatch.setattr(sweep.sources.browser, "get", get)
    monkeypatch.setattr(sweep.sources, "PAUSE", 0)
    got = sweep.sources.jobs()[0][1]()
    assert [(i.key, i.name) for i in got] == [("7", "A Board")]
    assert asked["headers"] == {"User-Agent": sweep.sources.UA}
    assert asked["url"].endswith("/products.json?limit=250")
    assert asked["closed"]
    # A refusal and a feed past the size limit are failed reads.
    for change in ({"status_code": 429}, {"status_code": 200, "body": b"x" * 99}):
        monkeypatch.setattr(collect, "MAX_BODY", 50)
        for k, v in change.items():
            monkeypatch.setattr(Answer, k, v)
        try:
            sweep.sources.jobs()[0][1]()
        except collect.CollectError:
            continue
        raise AssertionError(change)
    # So is one that is still trickling in after a minute.
    monkeypatch.setattr(Answer, "body", b"{}")
    ticks = iter([0.0, 61.0, 61.0])
    monkeypatch.setattr(sweep.sources.time, "monotonic", lambda: next(ticks))
    try:
        sweep.sources.jobs()[0][1]()
    except collect.CollectError:
        return
    raise AssertionError("a slow feed was read")


def test_the_list_is_parsed_to_open_and_coming_buys_with_web_links_only():
    shop = {"name": "Near Shop", "region": "United Kingdom", "storeLink": "javascript:alert(1)"}
    data = {
        "documents": [
            doc(
                "a",
                profile="GMK",
                colorway="Open",
                gbLaunch=day(-3),
                gbEnd=day(4),
                vendors=[shop],
                image=PIC,
            ),
            doc("b", profile="GMK", colorway="Closed", gbLaunch=day(-30), gbEnd=day(-1)),
            doc(
                "c", profile="KAT", colorway="Coming", gbLaunch=day(9), gbEnd="", details="ftp://x"
            ),
            doc("d", profile="", colorway="", gbEnd=day(4)),
            doc("e", profile="SA", colorway="Stale", gbLaunch="Q1 2021", gbEnd=""),
            doc("f", profile="SA", colorway="Vague", gbLaunch=f"Q4 {TODAY.year + 1}", gbEnd=""),
        ]
    }
    data["documents"].append(doc("g", profile="GMK", colorway="No Day", gbEnd="2099-12-32"))
    # A cancelled buy keeps its dates on the tracker; it is not a buy any more.
    data["documents"].append(doc("h", profile="SA", colorway="Off - CANCELED", gbEnd=day(4)))
    data["documents"].append(doc("i", profile="SA", colorway="Off (cancelled)", gbEnd=day(4)))
    got = groupbuys.parse(data, TODAY.isoformat())
    live = [(b["key"], b["name"]) for b in got if b["live"]]
    assert live == [("a", "GMK Open"), ("c", "KAT Coming"), ("f", "SA Vague")]
    # Closed and stale ones are kept, to bring a stored buy up to date; a bad date is no date.
    assert [b["key"] for b in got if not b["live"]] == ["b", "e", "g"]
    assert got[-1]["ends"] == ""
    assert got[0]["vendors"] == [{"name": "Near Shop", "region": "United Kingdom", "url": ""}]
    assert got[2]["url"] == "" and got[0]["image"] == PIC.replace("keysets", "thumbs")
    for bad in ({}, {"documents": "x"}, []):
        try:
            groupbuys.parse(bad, TODAY.isoformat())
        except ValueError:
            continue
        raise AssertionError(bad)


def test_a_favourite_is_set_from_the_page_and_listed_on_its_own(env):
    s, db, _ = env
    groupbuys.store(
        db, [buy("f", "GMK Favourite", 20), buy("o", "GMK Other", 20)], TODAY.isoformat()
    )
    key = db.one("SELECT id FROM buys WHERE key = 'f'")["id"]
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "No favourites yet" in client.get("/?show=fav").text
    assert f'formaction="/buy/{key}/fav" name="fav" value="on"' in client.get("/").text
    for _ in range(2):  # a set, so a second press of an old page changes nothing
        went = client.post(f"/buy/{key}/fav", data={"fav": "on", "back": "fav"})
        assert went.url.path == "/" and went.url.query == b"show=fav"
        assert "GMK Favourite" in went.text and "GMK Other" not in went.text
    assert f'formaction="/buy/{key}/fav" name="fav" value="off"' in went.text
    client.post(f"/buy/{key}/fav", data={"fav": "off"})
    assert db.one("SELECT fav FROM buys WHERE id = ?", key)["fav"] == 0
    assert client.post(f"/buy/{key}/fav", data={"fav": "perhaps"}).status_code == 404
    assert client.post("/buy/999/fav", data={"fav": "on"}).status_code == 404
    cross = client.post(f"/buy/{key}/fav", data={"fav": "on"}, headers={"origin": "https://x.test"})
    assert cross.status_code == 403 and db.one("SELECT fav FROM buys WHERE id = ?", key)["fav"] == 0


def test_newer_rating_survives_old_tabs_and_unversioned_pages(env):
    s, db, _ = env
    groupbuys.store(db, [buy("late", "GMK Late", 20)], TODAY.isoformat())
    key, version = db.one("SELECT id, vote_rev FROM buys")
    path = f"/buy/{key}/want"
    client = TestClient(create_app(s, db), base_url=BASE)
    assert f'name="version" value="{version}"' in client.get("/").text
    client.post(path, data={"rating": "good", "version": version})
    assert f'name="version" value="{version + 1}"' in client.get("/?show=mine").text
    client.post(path, data={"rating": "bad", "version": version + 1})
    for old in [{"rating": r, "version": version + 1} for r in ("clear", "good", "bad")] + [
        {"rating": "good"}
    ]:
        conflict = client.post(path, data=old | {"back": "mine"})
        assert conflict.history[0].status_code == 303
        assert conflict.url.params["show"] == "mine"
        assert "Your change was not saved. GMK Late now shows Bad" in conflict.text
        assert "No group buys here" in conflict.text  # Bad has left For you.
        assert tuple(db.one("SELECT vote, vote_rev FROM buys")) == ("bad", version + 2)
    visible = client.post(path, data={"rating": "clear", "version": version})
    assert "GMK Late now shows Bad" in visible.text and 'aria-pressed="true">Bad<' in visible.text
    assert f'name="version" value="{version + 2}"' in visible.text
    clear = client.post(
        path,
        data={"rating": "clear", "version": version + 2, "back": "//elsewhere.test"},
        follow_redirects=False,
    )
    assert clear.headers["location"] == f"/#buy-{key}"
    assert tuple(db.one("SELECT vote, vote_rev FROM buys")) == (None, version + 3)


def test_the_home_page_lists_open_buys_by_deadline_and_a_word_on_one_is_kept(env):
    s, db, state = env
    state["buys"] = [buy("late", "GMK Late", 20), buy("soon", "GMK Soon", 2)]
    state["buys"] += [
        buy("coming", "KAT Coming", 40, launch=10),
        buy("undated", "KAT No End", None, launch=-2),
        buy("ic", "SA Idea", None, launch=30),
    ]
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    home = client.get("/").text
    assert home.index("GMK Soon") < home.index("GMK Late") and "KAT Coming" not in home
    assert "2 days left" in home and "https://near.example/soon" in home  # his own region first
    coming = client.get("/?show=coming").text
    assert "KAT Coming" in coming and "SA Idea" in coming and "GMK Soon" not in coming
    # Opened with no end date recorded: open, after the dated ones.
    assert home.index("GMK Late") < home.index("KAT No End") and "KAT No End" not in coming
    assert "no end date yet" in home
    assert "GMK" not in client.get("/?show=mine").text
    late, version = db.one("SELECT id, vote_rev FROM buys WHERE key = 'late'")
    path = f"/buy/{late}/want"
    assert client.post(path, data={"rating": "good", "version": version}).status_code == 200
    mine = client.get("/?show=mine").text
    assert "GMK Late" in mine
    # The Good buy's button stands pressed and, with no value, would clear it; Bad would set.
    assert 'name="rating" value="clear" aria-pressed="true">Good<' in mine
    assert 'name="rating" value="bad" aria-pressed="false">Bad<' in mine
    assert client.post(path, data={"rating": "five"}).status_code == 404
    assert client.post(path, data={"back": "mine"}).status_code == 404
    assert db.one("SELECT vote FROM buys WHERE id = ?", late)["vote"] == "good"  # no verdict named
    assert client.post(path, data={"rating": "clear", "version": version + 1}).status_code == 200
    assert db.one("SELECT vote FROM buys WHERE id = ?", late)["vote"] is None
    old = client.post(path, data={"value": "1"})  # no revision on an old page
    assert "GMK Late now shows No rating" in old.text
    assert db.one("SELECT vote FROM buys WHERE id = ?", late)["vote"] is None
    assert client.post(path, data={"value": "5"}).status_code == 404
    assert client.post("/buy/999/want", data={"rating": "good"}).status_code == 404
    assert client.get("/?show=nope").status_code == 404
    # A closed buy leaves the pages; a failed read changes nothing.
    state["buys"] = None
    sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM buys")["n"] == 5
    assert ">Good<" in client.get("/").text


def test_the_first_read_is_a_baseline_and_a_new_buy_is_mailed_once(env):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    assert state["sent"] == []  # a first read announces nothing
    state["buys"] += [buy("new", "GMK Fresh", 25)]
    state["like"] = {"GMK Fresh": (3, "a GMK set")}
    state["mail"] = "failed: SMTPConnectError"
    sweep.run(db, s)
    assert db.one("SELECT announced FROM buys WHERE key = 'new'")["announced"] is None
    state["mail"] = "sent"
    sweep.run(db, s)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy"]
    assert "GMK Fresh" in state["html"] and "GMK Old" not in state["html"]
    assert "a GMK set" in state["html"] and "https://near.example/new" in state["html"]


def test_a_word_pressed_in_a_mail_already_sent_is_kept_once_and_undo_puts_it_back(env):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["buys"] += [buy("new", "GMK Fresh", 25), buy("later", "KAT Later", 40, launch=10)]
    sweep.run(db, s)
    ids = {r["key"]: r["id"] for r in db.all("SELECT id, key FROM buys")}
    want, no, later = [
        pages.mail_link(db, s.common, "/mail/want", buy=ids[k], rating=r).removeprefix(BASE)
        for k, r in (("new", "good"), ("new", "bad"), ("later", "good"))
    ]
    client = TestClient(create_app(s, db), base_url=BASE)

    def word():
        return db.one("SELECT vote FROM buys WHERE key = 'new'")["vote"]

    press = {"sec-fetch-mode": "navigate", "sec-fetch-dest": "document", "sec-fetch-user": "?1"}
    press["sec-fetch-site"] = "cross-site"
    # A scanner or a prefetch that opens the link records nothing; it gets a button.
    assert "Record it" in client.get(want).text and word() is None
    assert client.get(want.replace("rating=good", "rating=bad")).status_code == 400  # not as signed
    page = client.get(want, headers=press).text
    assert "GMK Fresh is rated good." in page and word() == "good"
    assert 'href="/#buy-' in page  # Open goes to the list the buy is on
    assert 'href="/?show=coming#buy-' in client.get(later, headers=press).text
    client.get(want, headers=press)  # pressed twice: still the one word
    assert word() == "good" and "GMK Fresh" in client.get("/?show=mine").text
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', page)) | {"undo": "1"}
    undone = client.post("/mail/want", data=form, headers={"origin": BASE})
    assert "GMK Fresh is unrated again." in undone.text and word() is None
    # An Undo from an older press changes nothing once the buy has moved on, even when the
    # buy is back at the word that press set: its version is no longer the one it left.
    client.get(no, headers=press)
    client.get(want, headers=press)
    stale = client.post("/mail/want", data=form, headers={"origin": BASE})
    assert "nothing was changed" in stale.text and word() == "good"
    # Nor does an Undo page left open from before the store, whose was is a number.
    old = {"buy": form["buy"], "want": "1", "was": "0"}  # the fields that release signed
    sig = pages.mail_link(db, s.common, "/mail/want", **old).split("sig=")[1]
    form = old | {"sig": sig, "undo": "1"}
    stale = client.post("/mail/want", data=form, headers={"origin": BASE})
    assert "nothing was changed" in stale.text and word() == "good"


IPHONE = {"user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X)"}


def phone_calls(client, version):
    agent = {"user-agent": f"Endgame/{version} (10; iOS 27.2)"}
    assert client.get("/api/v1/status", headers=agent).status_code == 200


def button(state):
    return html.unescape(re.search(r'href="([^"]+)"[^>]*>\s*Open in Endgame', state["html"])[1])


def test_the_mails_button_opens_the_buys_it_lists_to_rate(env):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["buys"] += [buy("new", "GMK Fresh", 25), buy("later", "KAT Later", 40, launch=10)]
    sweep.run(db, s)
    assert "/mail/want" not in state["html"]  # nothing is pressed in the mail
    client = TestClient(create_app(s, db), base_url=BASE, follow_redirects=False)
    link = button(state).removeprefix(BASE)
    page = client.get(link).text
    assert "GMK Fresh" in page and "KAT Later" in page and "GMK Old" not in page
    for version in (None, "0.4.0", "0.5.0"):
        if version:
            phone_calls(client, version)
        mobile = client.get(link, headers=IPHONE)
        assert mobile.status_code == 200 and "GMK Fresh" in mobile.text
        there = html.unescape(re.search(r'href="(endgame://rate[?]k=[^"]+)"', mobile.text)[1])
    signed = dict(parse_qsl(urlsplit(there).query))
    sheet = client.get("/api/v1/rate", params=signed).json()
    assert [i["name"] for i in sheet["items"]] == ["GMK Fresh", "KAT Later"]
    press = signed | {"rating": "good", "seen": sheet["items"][0]["version"]}
    assert client.post("/api/v1/rate/0", json=press).json()["rating"] == "good"
    assert db.one("SELECT vote FROM buys WHERE key = 'new'")["vote"] == "good"
    assert client.post("/api/v1/rate/0", json=press | {"rating": "bad"}).status_code == 409
    db.run("UPDATE buys SET ends = ? WHERE key = 'new'", day(-1))  # closed since the mail
    assert client.post("/api/v1/rate/0", json=press).status_code == 404


def test_the_button_of_a_mail_with_no_buys_opens_new(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"].append(item("3"))
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE, follow_redirects=False)
    link = button(state).removeprefix(BASE)
    assert client.get(link).headers["location"] == "/new"
    # This device may not have the app even if another one does.
    for version in (None, "0.4.0", "0.5.0"):
        if version:
            phone_calls(client, version)
        page = client.get(link, headers=IPHONE).headers["location"]
        assert page == "/new?fk_open=new"
        assert 'href="endgame://open?path=new"' in client.get(page).text


def test_a_buy_links_to_the_uk_shop_and_to_its_own_page(env):
    s, db, state = env

    def at(*vendors, **more):
        keys = ("name", "region", "url")
        return {"vendors": [dict(zip(keys, v)) for v in vendors]} | more

    uk, far = ("proto[Typist]", "United Kingdom"), ("Far", "America", "https://far.example/x")
    state["buys"] = [
        buy("has", "GMK Has", 30, **at(far, (*uk, "https://uk.example/has"))),
        buy(
            "same", "GMK Same", 30, **at((*uk, "https://uk.example/s"), url="https://uk.example/s")
        ),
        buy("listed", "GMK Listed R2", 30, **at(far, (*uk, ""))),
        buy("missed", "DCS Missed", 30, **at(far)),
        buy("nearly", "GMK Listed R3", 30, **at(far, (*uk, ""))),
        buy("none", "GMK None", 30, **at(far)),
        buy("late", "GMK 春", 30, **at((*uk, ""), ("Other UK", uk[1], "https://other.example/l"))),
        buy("old", "GMK Old", 30, **at(far)),
    ]
    shop = [
        ("GMK CYL Listed R2 Keycap Set (Coming Soon)", "soon", ["Keycaps"]),
        ("GMK CYL Listed R2 Keycap Set (Group Buy)", "live", ["Keycaps", "Live GB"]),
        ("DCS Missed Keycaps (Group Buy)", "missed", ["Live GB"]),
        ("GMK None Keycap Set (Group Buy)", "last-year", ["Closed GB"]),
        ("GMK None Keycap Set", "in-stock", []),
        ("GMK 夏 Keycap Set (Group Buy)", "summer", ["Live GB"]),
    ]
    items = [collect.Item(k, n, f"https://uk.example/{k}", tags=t) for n, k, t in shop]
    for i in items:
        i.source = groupbuys.UK_SOURCE
    old = "https://uk.example/old"
    sweep.store(
        db, [collect.Item("old", "GMK Old (Group Buy)", old, "", "", ["Live GB"], "Prototypist")]
    )
    db.run("UPDATE listings SET last_seen = '2026-01-01 07:00:00'")  # since taken off the shop
    sweep.store(db, items)
    sweep.run(db, s)
    today = dt.date.fromisoformat(day(0))
    found = groupbuys.find(db, today, s.regions)
    links = {b["key"]: b["links"] for b in found}
    store = "Open at proto[Typist]"

    def own(key):
        return ("Open group buy", "https://ic.example/" + key)

    assert links == {
        "has": [(store, "https://uk.example/has"), own("has")],
        "same": [(store, "https://uk.example/s")],  # one address, one link
        "listed": [(store, "https://uk.example/live"), own("listed")],
        "missed": [(store, "https://uk.example/missed"), own("missed")],
        "nearly": [(store, groupbuys.UK_BUYS), own("nearly")],  # no page of its own yet
        "none": [own("none")],  # and not the shop of another region
        "late": [("Open at Other UK", "https://other.example/l"), own("late")],
        "old": [own("old")],
    }
    home = TestClient(create_app(s, db), base_url=BASE).get("/").text
    db.run("UPDATE buys SET announced = NULL")
    sweep.run(db, s)
    for text in (home, state["html"]):
        assert text.count(f">{store}</a>") == 5 and text.count(">Open group buy</a>") == 7
        assert "far.example" not in text
    client = TestClient(create_app(s, db), base_url=BASE)
    link = button(state).removeprefix(BASE)
    assert client.get(link).text.count(f">{store}</a>") == 5  # the rate page, and the phone's
    signed = dict(parse_qsl(urlsplit(link).query))
    sheet = client.get("/api/v1/rate", params={k: signed[k] for k in ("k", "sig")}).json()
    phone = {i["name"]: (i["url"], i.get("links", [])) for i in sheet["items"]}
    at_has = [{"label": store, "url": "https://uk.example/has"}]
    assert phone["GMK Has"] == ("https://ic.example/has", at_has)
    assert phone["GMK Same"] == ("", [{"label": store, "url": "https://uk.example/s"}])
    assert phone["GMK None"] == ("https://ic.example/none", [])


def test_a_reason_speaks_to_its_reader(env):
    said = {
        "New set; he owns dozens, like his GMK One": "New set; you own dozens, like your GMK One",
        "He already has two, and it is new to him": "You already have two, and it is new to you",
        "a shop he rated Good": "a shop you rated Good",
        "His boards": "Your boards",
        "HE switches, close to this and the rest": "HE switches, close to this and the rest",
        "He doesn't own this line": "",
        "he sometimes buys these": "",
        "He still doesn't own one": "",
        "close to one of his": "",
        "a line he's fond of": "",  # not put right, so left out
    }
    assert {k: judge.to_you(k) for k in said} == said
    assert judge.verdict({"like": 3, "reason": "he owns dozens"}) == (3, "you own dozens")
    s, db, state = env
    state["buys"] = [buy("a", "GMK A", 30)]
    sweep.run(db, s)
    db.run("UPDATE buys SET reason = 'like his GMK One'")
    db.run("UPDATE listings SET reason = 'he buys many' WHERE key = '1'")
    again = open_db(s.common.db_path)  # what was stored before the check is put right at a start
    assert again.one("SELECT reason FROM buys")["reason"] == "like your GMK One"
    assert again.one("SELECT reason FROM listings WHERE key = '1'")["reason"] == "you buy many"


def test_words_stored_before_the_shared_store_are_kept_and_an_old_mail_link_still_works(env):
    s, db, state = env
    state["buys"] = [buy(k, f"GMK {k}", 30) for k in "abcde"]
    sweep.run(db, s)
    # The table as the release before left it: no verdict columns, his words in want.
    with db.tx() as c:
        # vote_rev stays, at 0: a start cut short after adding the columns is finished too
        for column in ("vote", "voted"):
            c.execute(f"ALTER TABLE buys DROP COLUMN {column}")
        c.execute("UPDATE buys SET vote_rev = 0")
        c.execute("UPDATE buys SET want = 1 WHERE key IN ('a', 'b')")
        c.execute("UPDATE buys SET want = -1 WHERE key = 'c'")
    assert db.one("SELECT COUNT(*) n FROM buys WHERE want != 0")["n"] == 3
    db = open_db(s.common.db_path)
    votes = {r["key"]: r["vote"] for r in db.all("SELECT key, vote FROM buys")}
    assert votes == {"a": "good", "b": "good", "c": "bad", "d": None, "e": None}
    assert db.one("SELECT COUNT(*) n FROM buys WHERE vote_rev = 0")["n"] == 0
    # Cleared, a word is not copied in again by the next start.
    a = db.one("SELECT id FROM buys WHERE key = 'a'")["id"]
    assert groupbuys.rate(db, a, "")[0] == "good"
    db = open_db(s.common.db_path)
    assert db.one("SELECT COUNT(*) n FROM buys WHERE vote IS NOT NULL")["n"] == 2
    # A link from a mail sent before the change says want=-1, and is still his Bad.
    old = pages.mail_link(db, s.common, "/mail/want", buy=a, want=-1).removeprefix(BASE)
    client = TestClient(create_app(s, db), base_url=BASE)
    press = {"sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
    assert "GMK a is rated bad." in client.get(old, headers=press).text
    assert db.one("SELECT vote FROM buys WHERE id = ?", a)["vote"] == "bad"


def test_a_wanted_buy_is_called_out_a_week_before_and_on_its_last_day(env):
    s, db, state = env
    state["buys"] = [buy("w", "GMK Wanted", 10), buy("n", "GMK Not", 3)]
    sweep.run(db, s)
    groupbuys.rate(db, db.one("SELECT id FROM buys WHERE key = 'w'")["id"], "good")
    sweep.run(db, s)
    assert state["sent"] == []  # ten days left: not yet
    state["buys"] = [buy("w", "GMK Wanted", 6), buy("n", "GMK Not", 3)]
    sweep.run(db, s)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 closing soon"]
    assert "GMK Wanted" in state["html"] and "GMK Not" not in state["html"]
    state["buys"] = [buy("w", "GMK Wanted", 1)]
    sweep.run(db, s)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 closing soon"] * 2
    assert "1 day left" in state["html"]


def test_what_he_said_is_told_to_the_model(env):
    s, db, state = env
    state["buys"] = [buy("a", "GMK Yes", 9), buy("b", "GMK No", 9)]
    sweep.run(db, s)
    ids = {r["key"]: r["id"] for r in db.all("SELECT id, key FROM buys")}
    groupbuys.rate(db, ids["a"], "good")
    groupbuys.rate(db, ids["b"], "bad")
    assert groupbuys.said(db) == {"you_wanted": ["GMK Yes"], "you_turned_down": ["GMK No"]}


def test_a_closed_or_removed_buy_leaves_and_a_failed_read_mails_nothing(env):
    s, db, state = env
    state["buys"] = [
        buy("a", "GMK Closes", 9),
        buy("b", "GMK Vanishes", 9),
        buy("c", "GMK Stays", 9),
    ]
    sweep.run(db, s)
    for r in db.all("SELECT id FROM buys"):
        groupbuys.rate(db, r["id"], "good")
    # The list now shows one closed early and no longer has another.
    state["buys"] = [buy("a", "GMK Closes", -1, live=False), buy("c", "GMK Stays", 5)]
    sweep.run(db, s)
    home = TestClient(create_app(s, db), base_url=BASE).get("/").text
    assert "GMK Stays" in home and "GMK Closes" not in home and "GMK Vanishes" not in home
    # Gone from the list, not from the record: his word on it is kept, and it can come back.
    assert db.one("SELECT vote, gone FROM buys WHERE key = 'b'")["vote"] == "good"
    assert subject(state) == ["Endgame: 1 closing soon"]
    # A reminder is owed on the last day, but the list cannot be read: nothing goes.
    db.run("UPDATE buys SET ends = ? WHERE key = 'c'", day(1))
    state["buys"] = None
    sweep.run(db, s)
    assert len(state["sent"]) == 1


def test_a_moved_deadline_is_reminded_again(env):
    s, db, state = env
    state["buys"] = [buy("w", "GMK Wanted", 1)]
    sweep.run(db, s)
    groupbuys.rate(db, db.one("SELECT id FROM buys")["id"], "good")
    sweep.run(db, s)
    state["buys"] = [buy("w", "GMK Wanted", 30)]
    sweep.run(db, s)
    state["buys"] = [buy("w", "GMK Wanted", 1)]
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 closing soon"] * 2


def test_a_never_word_turns_a_buy_down(env):
    s, db, state = env
    db.put(sweep.LIKES, {"notes": "", "never": ["novelties"]})
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["buys"] += [buy("n", "GMK Novelties Only", 5), buy("y", "GMK Fine", 5)]
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy"]
    assert "GMK Fine" in state["html"] and "Novelties" not in state["html"]
    assert db.one("SELECT vote FROM buys WHERE key = 'n'")["vote"] == "bad"


def test_keyboard_baseline_and_reminders_are_independent_of_keysets(env, monkeypatch):
    s, db, state = env
    state["buys"] = [buy("same", "Example Caps", 10)]
    sweep.run(db, s)
    boards = [buy("same", "Example Board", 4), buy("unknown", "No dates", None, launch=0)]
    boards[1]["launch"] = ""

    def keyboards(_today):
        if not boards:
            raise TimeoutError
        return boards

    monkeypatch.setattr(
        groupbuys,
        "trackers",
        lambda _: {groupbuys.SOURCE: groupbuys.read, groupbuys.KEYBOARDS: keyboards},
    )
    sweep.run(db, s)
    assert not state["sent"]
    found = groupbuys.find(db, TODAY, s.regions)
    assert [b["name"] for b in found] == ["Example Board", "Example Caps", "No dates"]
    assert found[-1]["when"] == "Open, no end date yet"
    groupbuys.rate(db, found[0]["id"], "good")
    boards.clear()
    state["buys"].append(buy("new", "Fresh Caps", 12))
    sweep.run(db, s)
    assert "Fresh Caps" in state["html"] and "Example Board" not in state["html"]
    assert len(groupbuys.find(db, TODAY, s.regions)) == 4
    state["buys"] = None
    boards.extend([buy("same", "Example Board", 4), buy("new", "Fresh Board", 12)])
    sweep.run(db, s)
    assert "Fresh Board" in state["html"] and "Example Board" in state["html"]
    assert len(state["sent"]) == 2
