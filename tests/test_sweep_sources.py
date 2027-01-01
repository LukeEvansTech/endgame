"""One source that cannot be stored, and one listing that cannot be checked, cost a sweep only
themselves. The shops, the model and the mail are stubbed; every record is made up."""

from endgame import groupbuys, sweep
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import collect, runs
from test_app import BASE, buy, env, item, subject

__all__ = ["env"]  # the fixture, used by name
HALF = chr(0xD800)  # half of a surrogate pair, which UTF-8 cannot hold


def outcome(db, run_id):
    return tuple(db.one("SELECT status, alerts FROM runs WHERE id = ?", run_id))


def refuse(monkeypatch, word):
    """The Never words cannot be checked against a name with ``word`` in it."""
    unwanted = sweep.unwanted

    def check(name, tags, never):
        if word in name:
            raise ValueError("private text")
        return unwanted(name, tags, never)

    monkeypatch.setattr(sweep, "unwanted", check)
    return unwanted


def test_a_shop_that_cannot_be_stored_is_failed_and_the_others_are_read(env, monkeypatch):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]

    def shop():
        return [item(i.key, i.name) for i in state["shop"]]

    monkeypatch.setattr(sweep.sources, "jobs", lambda _: [("Other", shop), ("Shop", shop)])
    sweep.run(db, s)
    state["shop"].append(item("3", "A Pick"))
    state["like"] = {"A Pick": (3, "a made-up reason")}
    store = sweep.store

    def broken(into, items):
        if items[0].source == "Other":
            raise ValueError("private text")
        store(into, items)

    monkeypatch.setattr(sweep, "store", broken)
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 for you, 0 other new"]
    assert outcome(db, run_id) == ("partial", "sent")
    assert runs.coverage(db, run_id) == [
        "KeycapLendar: ok, 1 listing",
        "Other: FAILED (ValueError)",
        "Shop: ok, 3 listings",
    ]
    liked = db.all("SELECT source, liked FROM listings WHERE key = '3'")
    assert [tuple(r) for r in liked] == [("Shop", 3)]
    monkeypatch.setattr(sweep, "store", store)
    sweep.run(db, s)  # nothing of the refused shop was marked seen
    assert subject(state) == ["Endgame: 1 for you, 0 other new"] * 2


def test_a_shop_whose_seen_listings_cannot_be_read_is_failed_too(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)

    def shop():
        return [item("1"), item("3")]

    fresh = sweep.seen.fresh

    def broken(into, source, keys):
        if source == "Other":
            raise ValueError("private text")
        return fresh(into, source, keys)

    monkeypatch.setattr(sweep.seen, "fresh", broken)
    monkeypatch.setattr(sweep.sources, "jobs", lambda _: [("Other", shop), ("Shop", shop)])
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 0 for you, 1 other new"]
    assert "Other: FAILED (ValueError)" in runs.coverage(db, run_id)
    assert not sweep.seen.baselined(db, "Other")


def test_a_listing_that_cannot_be_checked_is_held_for_the_next_sweep(env, monkeypatch):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] += [item("3", "Odd one"), item("4", "Plain one")]
    state["like"] = {"Odd one": (3, "a made-up reason")}
    unwanted = refuse(monkeypatch, "Odd")
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 0 for you, 1 other new"]
    assert "Plain one" in state["text"] and "Odd one" not in state["text"]
    assert outcome(db, run_id) == ("success", "sent, 1 held: no verdict")
    assert sweep.seen.fresh(db, "Shop", ["3", "4"]) == ["3"]
    run_id = sweep.run(db, s)  # with nothing else new it is held again, and no mail goes
    assert outcome(db, run_id) == ("success", "nothing new, 1 held: no verdict")
    monkeypatch.setattr(sweep, "unwanted", unwanted)
    run_id = sweep.run(db, s)
    assert subject(state)[1:] == ["Endgame: 1 for you, 0 other new"]
    assert outcome(db, run_id) == ("success", "sent")


def test_a_buy_that_cannot_be_checked_is_held_for_the_next_sweep(env, monkeypatch):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["buys"] += [buy("odd", "GMK Odd", 25), buy("new", "GMK Fresh", 25)]
    unwanted = refuse(monkeypatch, "Odd")
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy"]
    assert "GMK Fresh" in state["html"] and "GMK Odd" not in state["html"]
    assert outcome(db, run_id) == ("success", "sent, 1 held: no verdict")
    monkeypatch.setattr(sweep, "unwanted", unwanted)
    sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy"] * 2 and "GMK Odd" in state["html"]


def test_the_runs_page_says_how_many_listings_were_left_out(env):
    s, db, state = env
    sweep.run(db, s)
    state["shop"] += [item("3"), collect.Item("4", "Item 4", "https://[x")]
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 0 for you, 1 other new"]
    assert outcome(db, run_id) == ("success", "sent, 1 dropped: malformed")
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "sent, 1 dropped: malformed" in client.get("/runs").text
    # Mail switched off with a listing waiting is no success, whatever was left out.
    db.run("UPDATE runs SET alerts = 'off'")
    state["shop"].append(item("5"))
    assert outcome(db, sweep.run(db, s, notify_on=False)) == ("success", "off")
    assert "endgame_last_success_timestamp_seconds 0" in client.get("/metrics").text


def test_a_tracker_that_cannot_be_stored_holds_back_only_its_own_buys(env, monkeypatch):
    s, db, state = env
    lists = {"One": [buy("a", "Board A", 30)], "Two": [buy("b", "Board B", 30)]}
    monkeypatch.setattr(
        groupbuys,
        "trackers",
        lambda _: {groupbuys.SOURCE: groupbuys.read}
        | {name: lambda _today, n=name: list(lists[n]) for name in lists},
    )
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["shop"].append(item("3"))
    state["buys"].append(buy("bad", f"GMK {HALF}", 25))
    lists["One"].append(buy("c", f"Board {HALF}", 25))
    lists["Two"].append(buy("d", "Board D", 25))
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy, 0 for you, 1 other new"]
    assert "Board D" in state["html"]
    assert runs.coverage(db, run_id) == [
        "KeycapLendar: FAILED (UnicodeEncodeError)",
        "One: FAILED (UnicodeEncodeError)",
        "Shop: ok, 3 listings",
        "Two: ok, 2 listings",
    ]


def test_keycap_vendor_text_is_checked_before_replacing_the_list(env):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    changed = buy("new", "GMK New", 25)
    changed["vendors"][0]["name"] = HALF
    state["buys"] = [changed]
    run_id = sweep.run(db, s)
    assert "KeycapLendar: FAILED (UnicodeEncodeError)" in runs.coverage(db, run_id)
    assert not db.one("SELECT 1 FROM buys WHERE key = 'new'")
    page = TestClient(create_app(s, db), base_url=BASE).get("/buys")
    assert page.status_code == 200 and "GMK Old" in page.text


def test_keyboard_lists_that_cannot_be_joined_are_failed_and_the_rest_is_mailed(env, monkeypatch):
    s, db, state = env
    monkeypatch.setattr(
        groupbuys,
        "trackers",
        lambda _: {
            groupbuys.SOURCE: groupbuys.read,
            groupbuys.KEYBOARDS: lambda _today: [buy("a", "Board A", 30)],
        },
    )
    monkeypatch.setattr(groupbuys, "combine", lambda *_: 1 / 0)
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    state["buys"].append(buy("new", "GMK Fresh", 25))
    run_id = sweep.run(db, s)
    assert subject(state) == ["Endgame: 1 new group buy"]
    assert runs.coverage(db, run_id) == [
        "KeycapLendar: ok, 2 listings",
        "Shop: ok, 2 listings",
        "alexotos: FAILED (ZeroDivisionError)",
    ]


def test_every_shop_and_tracker_says_whether_it_works(env):
    s, db, state = env
    state["buys"] = [buy("old", "GMK Old", 30)]
    sweep.run(db, s)
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "See each source" in client.get("/runs").text
    assert "KeycapLendar" in client.get("/runs/sources").text
    shop = client.get("/api/v1/source-health/shop").json()
    assert (shop["state"], shop["latest"]) == ("ok", len(state["shop"]))
    assert 'fieldkit_source_state{source="Shop",state="ok"} 1' in client.get("/metrics").text
