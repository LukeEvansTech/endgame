"""Today, the page / opens until Settings says otherwise: what the last sweep saw for the first
time, group buys and listings, drawn in the same four views as New. Every record here is made up."""

import datetime as dt
import itertools

from endgame import groupbuys, sweep
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import collect, runs
from test_app import BASE, buy, env, item  # noqa: F401  # pylint: disable=unused-import


def test_today_is_home_and_shows_what_the_last_sweep_found_new(env, monkeypatch):  # noqa: F811
    s, db, state = env
    # A clock that moves on at every reading, so each sweep has its own stretch of time.
    clock = itertools.count(1)
    start = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setattr(
        runs, "now", lambda: (start + dt.timedelta(seconds=next(clock))).strftime(runs.FORMAT)
    )
    client = TestClient(create_app(s, db), base_url=BASE)
    home = client.get("/", follow_redirects=False)
    assert (home.status_code, home.headers["location"]) == (307, "/today")
    assert "No sweep has read anything yet" in client.get("/today").text
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)  # the baseline: it saw everything for the first time, and none of it is new
    empty = client.get("/today").text
    assert "The last sweep found nothing new" in empty and "GMK Old" not in empty
    assert '<a class="btn" href="/buys">Open Group buys</a>' in empty
    assert '<a class="btn" href="/new">Open New</a>' in empty
    state["shop"].append(item("3", "Older One"))
    state["buys"] += [buy("earlier", "GMK Earlier", 20), buy("check", "Board Check", None)]
    state["buys"][-1]["interest"] = True
    sweep.run(db, s)
    earlier = client.get("/today").text
    assert "Older One" in earlier and "GMK Earlier" in earlier and "Board Check" not in earlier
    state["like"] = {"A Pick": (3, "a made-up reason")}
    state["shop"] += [item("4", "Plain One"), item("5", "A Pick")]
    # a shop's own page for a buy: one new today, one turned down, one an earlier sweep found
    state["shop"] += [
        collect.Item(key, f"{key} At The Shop", f"https://near.example/{key}", "10.00 USD")
        for key in ("fresh", "no", "earlier")
    ]
    # an interest check that became a sale is a new group buy, whenever it was first listed
    state["buys"][-1] = buy("check", "Board Check", 35)
    state["buys"] += [
        buy("soon", "GMK Soon", 40, launch=3),
        buy("fresh", "GMK Fresh", 25),
        buy("no", "GMK Turned Down", 25),
    ]
    # the sweep that first stores the listings crashes before it ranks them: it changes nothing,
    # and the next sweep that reads finds them new
    with monkeypatch.context() as crashing:
        crashing.setattr(sweep, "rank", lambda *a: 1 / 0)
        sweep.run(db, s)
    assert "Older One" in client.get("/today").text
    sweep.run(db, s)
    db.run("UPDATE listings SET photo = 'made-up.jpg' WHERE key = '5'")
    # a tracker's link to a shop's page can carry more than the shop's own address for it
    db.run("UPDATE buys SET vendors = replace(vendors, '/no\"', '/no/?variant=1#top\"')")
    soon, no = (db.one("SELECT id FROM buys WHERE key = ?", k)["id"] for k in ("soon", "no"))
    db.run("UPDATE buys SET url = '', vendors = '[]' WHERE id = ?", soon)  # no address at all
    groupbuys.rate(db, no, "bad")
    page = client.get("/today").text
    # one viewer over both kinds: the group buys, open then coming, then the listings, the pick
    # first; nothing an earlier sweep found
    assert 'class="loupe loupe-whole"' in page and page.count('class="loupe-slide"') == 6
    names = ("GMK Fresh", "Board Check", "GMK Soon", "A Pick", "Plain One", "earlier At The Shop")
    order = [page.index(f">{name}</a></h2>") for name in names]
    assert order == sorted(order)
    assert not any(old in page for old in ("Older One", "GMK Earlier", "GMK Old", "Turned Down"))
    # a shop's page for a buy on Today is that buy, and one for a buy he turned down is nothing;
    # one for an older buy is a listing: the shop has it from today
    assert "fresh At The Shop" not in page and "no At The Shop" not in page
    # a buy links where Group buys links it, and one with no photo still has its slide
    assert '<h2><a href="https://near.example/fresh">GMK Fresh</a></h2>' in page
    assert f'<h2><a href="/buys?show=coming#buy-{soon}">GMK Soon</a></h2>' in page
    assert '<p class="loupe-price">25 days left</p>' in page
    assert '<h2><a href="https://shop.example/5">A Pick</a></h2>' in page
    assert 'src="/img/made-up.jpg"' in page and "/design/loupe.js" in page
    # the group buys are rated in the viewer and on their cards, the listings nowhere
    assert page.count('name="at"') == 3 and page.count(">Favourite</button>") == 3
    assert page.count('<form class="rating"') == 6 and "<kbd>G</kbd>" in page
    # the tabs in their order, and the switch with the view the page opens in first
    tabs = [page.index(f'href="{path}"') for path in ("/today", "/buys", "/collection")]
    assert tabs == sorted(tabs)
    assert '<a href="/today" aria-current="true">Viewer</a>' in page
    assert 'href="/today?view=list"' in page
    # each view draws one part for each kind, under its heading with its count
    cards = client.get("/today?view=cards").text
    assert "loupe-whole" not in cards and cards.count("grid-big") == 1
    assert 'data-find="buys listings"' in cards and 'data-find="buys listings"' not in page
    heads = [
        cards.index('<h2>Group buys</h2><span class="muted num">3</span>'),
        cards.index('<h2>Pre-orders and in stock</h2><span class="muted num">3</span>'),
    ]
    assert heads == sorted(heads) and cards.count('<form class="rating"') == 3
    assert client.get("/today?view=photos").text.count("grid-big") == 2
    listed = client.get("/today?view=list").text
    assert listed.count('<form class="rating"') == 3
    assert listed.count("<table") == 2 and 'class="scroll"' in listed and "grid-big" not in listed
    assert "a made-up reason" in listed and "Plain One" in listed and "25 days left" in listed
    # New opens as cards, with the month's listings, and has the same views
    new = client.get("/new").text
    assert "loupe-whole" not in new and "Older One" in new and 'href="/new?view=viewer"' in new
    assert client.get("/new?view=viewer").text.count('class="loupe-slide"') == 6
    assert "<table" in client.get("/new?view=list").text
    # a shop's address is its own text, and so is a tracker's: spaces in one are kept, and one
    # that is no web address is never a link, in any view
    db.run("UPDATE listings SET url = 'https://shop.example/a  b?c=d' WHERE key = '4'")
    db.run("UPDATE listings SET url = 'javascript:alert(1)' WHERE key = '5'")
    db.run("UPDATE buys SET url = 'https://ic.example/a b' WHERE id = ?", soon)
    for view in ("viewer", "photos", "cards", "list"):
        drawn = client.get(f"/today?view={view}").text
        assert 'href="https://shop.example/a%20%20b?c=d"' in drawn and "javascript:" not in drawn
        assert 'href="https://ic.example/a%20b"' in drawn
    # a sweep that read nothing did not look: Today keeps what the last one that read found
    shop, buys = state["shop"], state["buys"]
    state["shop"] = state["buys"] = None
    sweep.run(db, s)
    assert client.get("/today").text.count('class="loupe-slide"') == 6
    # a sweep that found nothing new empties Today: nothing older takes its place
    state["shop"], state["buys"] = shop, buys
    sweep.run(db, s)
    empty = client.get("/today").text
    assert "The last sweep found nothing new" in empty and "loupe-slide" not in empty
    assert not any(name in empty for name in names)
    assert "A Pick" in client.get("/new").text and "GMK Fresh" in client.get("/buys").text


def test_settings_choose_the_home_page_and_each_view_and_old_links_open_group_buys(
    env,  # noqa: F811
):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["shop"].append(item("3", "Plain One"))
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    # the history opens the page a mail was about: its listings on New, or its group buys
    assert f'href="{BASE}/new"' in client.get("/notifications").text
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


def test_a_group_buy_is_rated_on_today_and_the_press_comes_back_there(env):  # noqa: F811
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["buys"] += [buy("a", "GMK First", 20), buy("b", "GMK Second", 25)]
    db.run("UPDATE runs SET started = '2020-01-01 00:00:00', finished = '2020-01-01 00:00:01'")
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    first = db.one("SELECT id FROM buys WHERE key = 'a'")["id"]

    def press(where="want", **form):
        row = db.one("SELECT vote_rev FROM buys WHERE id = ?", first)
        sent = {"back": "today", "version": row["vote_rev"]} | form
        went = client.post(f"/buy/{first}/{where}", data=sent, follow_redirects=False)
        now = db.one("SELECT vote, fav FROM buys WHERE id = ?", first)
        assert went.status_code == 303
        return went.headers["location"], now["vote"] or "", now["fav"]

    # the viewer sends its place, and the same press again takes the rating off
    assert press(rating="good", at=0) == ("/today?view=viewer#at0", "good", 0)
    assert press(rating="good", at=0) == ("/today?view=viewer#at0", "", 0)
    # a card comes back in the view it was drawn in, and never in one that does not exist
    assert press(rating="good", view="list") == (f"/today?view=list#buy-{first}", "good", 0)
    assert press("fav", fav="on", view="cards") == (f"/today?view=cards#buy-{first}", "good", 1)
    assert press(rating="clear", view="nope") == (f"/today#buy-{first}", "", 1)
    for view in ("viewer", "photos", "cards", "list"):
        assert f'id="buy-{first}"' in client.get(f"/today?view={view}").text
    # a press on a page that has gone stale saves nothing, and Today says so
    where, vote, _ = press(rating="bad", version=0, at=0)
    assert (where, vote) == (f"/today?view=viewer&conflict={first}#at0", "")
    said = client.get(where).text
    assert "Your change was not saved. GMK First now shows No rating." in said
    # Bad puts it away, and goes back to the group buys it was among
    assert press(rating="bad", view="cards") == ("/today?view=cards#buys", "bad", 1)
    assert 'id="buys"' in client.get("/today?view=cards").text
    assert press(rating="clear")[1] == ""
    # Group buys still lists it, where the rating comes off
    assert press(rating="bad", at=0) == ("/today?view=viewer#at0", "bad", 1)
    assert "GMK First" not in client.get("/today").text
    assert "GMK Second" in client.get("/today").text and "GMK First" in client.get("/buys").text
