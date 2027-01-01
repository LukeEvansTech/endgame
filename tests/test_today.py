"""Today, the page / opens until Settings says otherwise: the last mail's listings, drawn in the
same four views as New. Every record here is made up."""

import datetime as dt
import itertools

from endgame import sweep
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import runs
from test_app import BASE, buy, env, item  # noqa: F401  # pylint: disable=unused-import


def test_today_is_home_and_shows_the_last_mail_in_each_view(env, monkeypatch):  # noqa: F811
    s, db, state = env
    sweep.run(db, s)  # the baseline: nothing is mailed
    client = TestClient(create_app(s, db), base_url=BASE)
    home = client.get("/", follow_redirects=False)
    assert (home.status_code, home.headers["location"]) == (307, "/today")
    assert "No listings mailed yet" in client.get("/today").text
    state["like"] = {"A Pick": (3, "a made-up reason")}
    state["shop"].append(item("3", "Older One"))
    sweep.run(db, s)
    # A clock that moves on at every reading: one mail is still one stamp.
    clock = itertools.count(1)
    start = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setattr(
        runs, "now", lambda: (start + dt.timedelta(seconds=next(clock))).strftime(runs.FORMAT)
    )
    state["shop"] += [item("4", "Plain One"), item("5", "A Pick")]
    sweep.run(db, s)
    db.run("UPDATE listings SET photo = 'made-up.jpg' WHERE key = '5'")
    page = client.get("/today").text
    # the viewer over the cards: the mail's listings once each, the pick first, nothing to rate
    assert 'class="loupe loupe-whole"' in page and page.count('class="loupe-slide"') == 2
    assert page.index("A Pick") < page.index("Plain One") and "Older One" not in page
    assert '<h2><a href="https://shop.example/5">A Pick</a></h2>' in page
    assert 'src="/img/made-up.jpg"' in page and "/design/loupe.js" in page
    assert '<form class="rating"' not in page and "<kbd>G</kbd>" not in page
    # the tabs in their order, and the switch with the view the page opens in first
    tabs = [page.index(f'href="{path}"') for path in ("/today", "/buys", "/collection")]
    assert tabs == sorted(tabs)
    assert '<a href="/today" aria-current="true">Viewer</a>' in page
    assert 'href="/today?view=list"' in page
    # each view draws the same listings
    cards = client.get("/today?view=cards").text
    assert "loupe-whole" not in cards and cards.count("grid-big") == 1
    assert 'data-find="picks rest"' in cards and 'data-find="picks rest"' not in page
    assert client.get("/today?view=photos").text.count("grid-big") == 2
    listed = client.get("/today?view=list").text
    assert "<table" in listed and 'class="scroll"' in listed and "grid-big" not in listed
    assert "a made-up reason" in listed and "Plain One" in listed
    # New opens as cards, with the month's listings, and has the same views
    new = client.get("/new").text
    assert "loupe-whole" not in new and "Older One" in new and 'href="/new?view=viewer"' in new
    assert client.get("/new?view=viewer").text.count('class="loupe-slide"') == 3
    assert "<table" in client.get("/new?view=list").text
    # a shop's address is its own text: spaces in one are kept, and one that is no web address
    # is never a link, in any view
    db.run("UPDATE listings SET url = 'https://shop.example/a  b?c=d' WHERE key = '4'")
    db.run("UPDATE listings SET url = 'javascript:alert(1)' WHERE key = '5'")
    for view in ("viewer", "photos", "cards", "list"):
        drawn = client.get(f"/today?view={view}").text
        assert 'href="https://shop.example/a%20%20b?c=d"' in drawn and "javascript:" not in drawn


def test_settings_choose_the_home_page_and_each_view_and_old_links_open_group_buys(
    env,  # noqa: F811
):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["shop"].append(item("3", "Plain One"))
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    # the history opens the page a mail was about: its listings on Today, or its group buys
    assert f'href="{BASE}/today"' in client.get("/notifications").text
    state["buys"].append(buy("new", "GMK Fresh", 25))
    sweep.run(db, s)
    assert f'href="{BASE}/buys"' in client.get("/notifications").text

    def opens(path="/"):
        return client.get(path, follow_redirects=False).headers["location"]

    settings = client.get("/settings").text
    assert "Home page" in settings and ">Viewer</option>" in settings
    assert ">Group buys</option>" in settings
    saved = client.post(
        "/settings",
        data={"new": "viewer", "today": "list", "_home": "/buys"},
        follow_redirects=False,
    )
    assert saved.status_code == 303 and opens() == "/buys"
    assert "loupe-whole" in client.get("/new").text and "<table" in client.get("/today").text
    assert "loupe-whole" in client.get("/today?view=viewer").text  # the switch, for one visit
    client.post("/settings", data={"_home": "/", "new": "nope"})  # neither is a choice
    assert opens() == "/buys" and "loupe-whole" in client.get("/new").text
    # Group buys was at /: a link to it that carries its filters or its search still opens it
    assert opens("/?show=fav&q=gmk") == "/buys?show=fav&q=gmk"
    assert opens("/?kind=keyboard&conflict=3") == "/buys?kind=keyboard&conflict=3"
    assert client.get("/?show=nope").status_code == 404
