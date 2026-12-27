"""The phone's JSON. ``tests/fixtures/phone/*.json`` are the exact answers to invented data; the
phone app decodes copies of the same files. Every name, shop and price here is made up.

``ENDGAME_WRITE_FIXTURES=1 python -m pytest tests/test_phone.py`` writes them again."""

import base64
import datetime as dt
import json
import os
from pathlib import Path

import pytest
from endgame import __main__ as cli
from endgame import collection, config, groupbuys
from endgame import phone as api_module
from endgame import sweep
from endgame.db import open_db
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import push, runs
from test_app import jpeg

FIXTURES = Path(__file__).parent / "fixtures" / "phone"
SEEN = "2026-01-02T07:00:00Z"  # stands in for a listing's first sight, which moves with the day
RECORDS = [
    {"id": "K1", "item": "Board One", "variant": "Navy, WKL", "category": "keyboard"}
    | {"maker": "Example Works", "vendor": "Sample Keys", "order_ref": "SK-1001"}
    | {"date": "2025-11-02", "gbp_paid": 400, "state": "received"},
    {"id": "K2", "item": "GMK Made Up", "category": "keycaps", "vendor": "Example Caps"}
    | {
        "order_ref": "#77",
        "date": "2025-12-20",
        "gbp_paid": 145.5,
        "gbp_is_estimate": True,
    }
    | {"state": "group buy: in production", "seller_status": "Moulds are being made."}
    | {"projected_ship": "Q1 2027"},
    {"id": "K3", "item": "Linear Sample switches", "category": "switches"}
    | {"vendor": "Sample Keys", "state": "chase: not shipped"},
    {"id": "K4", "item": "Sold Board", "category": "keyboard", "state": "refunded"},
]
LISTINGS = [
    (
        "Sample Keys",
        "a",
        "GMK Invented R2",
        "https://shop.example/a",
        "£120.00",
        3,
        "a GMK set",
    ),
    ("Sample Keys", "b", "Board Two", "https://shop.example/b", "", 1, ""),
    ("Example Caps", "c", "Odd link", "javascript:alert(1)", "$40", 0, ""),
]


@pytest.fixture
def phone(tmp_path, monkeypatch):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    monkeypatch.setenv("ENDGAME_PUBLIC_URL", "https://endgame.example.test")
    s = config.load()
    db = open_db(s.common.db_path)
    collection.replace(db, RECORDS)
    collection.set_photo(db, "K1", "k1.jpg")
    for source, key, name, url, price, liked, reason in LISTINGS:
        db.run(
            "INSERT INTO listings (source, key, name, url, price, first_seen, last_seen,"
            " judged, liked, reason) VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'),"
            " datetime('now'), ?, ?)",
            *(source, key, name, url, price, liked, reason),
        )
    # A baseline's listing is never judged, so never shown.
    db.run(
        "INSERT INTO listings (source, key, name, url, first_seen, last_seen)"
        " VALUES ('Sample Keys', 'z', 'Baseline', 'https://shop.example/z',"
        " datetime('now'), datetime('now'))"
    )
    run_id = runs.start(db, "schedule")
    runs.source(db, run_id, "Sample Keys", count=2, seconds=1.5)
    runs.finish(db, run_id, alerts="sent")
    return TestClient(create_app(s, db), base_url="https://endgame.example.test"), db


def same(name, answer, check=True):
    """``answer`` is the fixture ``name``; with ENDGAME_WRITE_FIXTURES set, it becomes it."""
    path = FIXTURES / f"{name}.json"
    if os.environ.get("ENDGAME_WRITE_FIXTURES"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(answer, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if check:
        assert answer == json.loads(path.read_text(encoding="utf-8")), name


def test_the_collection_reads_as_the_pages_show_it(phone):
    client, _ = phone
    shelf = client.get("/api/v1/shelf").json()
    same("shelf", shelf)
    assert (shelf["pieces"], shelf["paid"]) == (4, "£545.50")
    assert shelf["paid_note"] == "2 with no price on record"
    page = client.get("/api/v1/collection").json()
    same("collection", page)
    assert [i["id"] for i in page["items"]] == ["K2", "K1", "K3", "K4"]  # undated last
    assert page["items"][0]["paid"] == "£145.50 est." and page["items"][0]["tone"] == "warn"
    assert page["items"][1]["photo"] == "/img/k1.jpg"
    found = client.get("/api/v1/collection?show=open&q=sample").json()
    assert [i["id"] for i in found["items"]] == ["K3"]
    one = client.get("/api/v1/shelf?show=open&q=sample").json()
    assert (one["pieces"], one["pieces_label"], shelf["pieces_label"]) == (1, "Piece", "Pieces")
    # The words for a screen with nothing on it are the server's.
    nothing = client.get("/api/v1/shelf?q=nowhere").json()
    same("shelf-nomatch", nothing)
    assert nothing["empty"]["title"] == "Nothing matches “nowhere”"
    unmatched = client.get("/api/v1/shelf?category=none").json()
    assert unmatched["empty"]["title"] == "Nothing matches"
    piece = client.get("/api/v1/collection/K2").json()
    same("piece", piece)
    assert {"label": "Ships", "value": "Q1 2027"} in piece["facts"]


def test_cancelled_orders_can_be_left_out_unless_their_group_is_asked_for(phone):
    client, db = phone
    cancelled = {"id": "K5", "item": "Never Came", "category": "keyboard", "state": "cancelled"}
    collection.replace(db, RECORDS + [cancelled])
    assert client.get("/api/v1/shelf").json()["pieces"] == 5
    assert client.get("/api/v1/shelf?hide=cancelled").json()["pieces"] == 4
    ids = [i["id"] for i in client.get("/api/v1/collection?hide=cancelled").json()["items"]]
    assert "K5" not in ids and "K4" in ids  # a refund is not a cancelled order
    closed = client.get("/api/v1/collection?hide=cancelled&show=closed").json()["items"]
    assert sorted(i["id"] for i in closed) == ["K4", "K5"]
    # Nothing but cancelled orders: the empty screen says they are hidden, not that there are none.
    collection.replace(db, [cancelled])
    assert "hidden" in client.get("/api/v1/shelf?hide=cancelled").json()["empty"]["text"]


def test_orders_are_grouped_by_state(phone):
    client, _ = phone
    orders = client.get("/api/v1/orders").json()
    same("orders", orders)
    assert (orders["count"], orders["count_label"], orders["paid"]) == (2, "Orders", "£145.50")
    lines = [i["order_line"] for g in orders["groups"] for i in g["items"]]
    assert lines == ["Sample Keys", "Example Caps · ships Q1 2027"]
    assert [g["state"] for g in orders["groups"]] == [
        "chase: not shipped",
        "group buy: in production",
    ]


def test_group_buys_read_and_are_rated_as_on_the_home_page(phone, monkeypatch):
    client, db = phone

    class Day(dt.datetime):  # the fixture's deadlines are counted from one day
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 12, tzinfo=tz)

    monkeypatch.setattr(api_module.dt, "datetime", Day)
    nothing = client.get("/api/v1/buys").json()
    assert nothing["items"] == [] and nothing["empty"]["title"] == "No group buys here"
    row = {"designer": "Someone", "launch": "2025-12-20", "ends": "2026-01-08", "image": ""}
    row |= {"url": "https://ic.example/one", "notes": "", "live": True}
    near = {"name": "Near Shop", "region": "United Kingdom", "url": "https://near.example/one"}
    far = {"name": "Far Shop", "region": "America", "url": ""}
    caps = [row | {"key": "one", "name": "GMK Invented R3", "vendors": [far, near]}]
    caps += [row | {"key": "later", "name": "KAT Later", "vendors": [], "launch": "Q3 2026"}]
    caps[1] |= {"ends": "", "url": "javascript:alert(1)", "designer": ""}
    groupbuys.store(db, caps, "2026-01-02")
    board = row | {"key": "b", "name": "Board Three", "ends": "", "launch": ""}
    board["vendors"] = [far | {"url": "https://ic.example/one"}, near | {"region": "Europe"}]
    groupbuys.store(db, [board | {"designer": ""}], "2026-01-02", groupbuys.KEYBOARDS)
    db.run("UPDATE buys SET vote_rev = 7, first_seen = '2026-01-02 07:00:00'")
    db.run(
        "UPDATE buys SET liked = 3, reason = 'a GMK set', photo = 'b.jpg', fav = 1 WHERE key = 'one'"
    )
    page = client.get("/api/v1/buys").json()
    same("buys", page)
    one, undated = page["items"]
    detail = f"/api/v1/buys/{one['id']}"
    same("buy", client.get(detail).json())
    assert client.get(detail).json() == one
    assert client.get("/api/v1/buys/999").status_code == 404
    assert (one["name"], one["when"], one["mine"]) == (
        "GMK Invented R3",
        "6 days left · 2026-01-08",
        True,
    )
    assert one["shops"] == "Near Shop, Far Shop" and one["line"] == "Keycaps · Someone"
    assert [x["label"] for x in one["links"]] == ["Open at Near Shop", "Open group buy"]
    assert undated["when"] == "Open, no end date yet" and undated["line"] == "Keyboard"
    # A board's shops are each linked, one address once.
    assert [x["label"] for x in undated["links"]] == ["Open at Near Shop", "Open group buy"]
    names = {
        q: [i["name"] for i in client.get(f"/api/v1/buys?{q}").json()["items"]]
        for q in ("kind=keyboard", "show=mine", "show=coming")
    }
    assert names == {
        "kind=keyboard": ["Board Three"],
        "show=mine": ["GMK Invented R3"],
        "show=coming": ["KAT Later"],
    }
    assert client.get("/api/v1/buys?show=nope").status_code == 404
    url = f"/api/v1/buys/{one['id']}/rating"
    bad = client.put(url, json={"rating": "bad", "seen": one["version"]}).json()
    assert (bad["rating"], bad["version"], bad["mine"]) == ("bad", 8, False)
    # A refusal can be reconciled without asking for each list, even after leaving For you.
    assert client.get(detail).json() == bad
    # A screen loaded before that change does not overwrite it.
    stale = client.put(url, json={"rating": "good", "seen": one["version"]})
    assert stale.status_code == 409 and stale.json()["current"] == 8
    assert client.put(url, json={"rating": "", "seen": 8}).json()["rating"] == ""
    assert client.put(url, json={"rating": "five", "seen": 9}).status_code == 400
    gone = client.put("/api/v1/buys/999/rating", json={"rating": "good", "seen": 0})
    assert gone.status_code == 404
    fav = f"/api/v1/buys/{one['id']}/fav"
    listed = client.get("/api/v1/buys?show=fav").json()["items"]
    assert one["fav"] and not undated["fav"] and [b["name"] for b in listed] == ["GMK Invented R3"]
    assert not client.put(fav, json={"on": False}).json()["fav"]
    assert not client.put(fav, json={"on": False}).json()["fav"]  # a set, not a toggle
    assert client.put(fav, json={"on": True}).json()["fav"]
    assert client.put("/api/v1/buys/999/fav", json={"on": True}).status_code == 404
    assert client.put(fav, json={"on": "perhaps"}).is_client_error
    assert client.put(
        f"/api/v1/buys/{2**63}/rating", json={"rating": "", "seen": 0}
    ).is_client_error

    db.run("UPDATE buys SET ends='2026-01-02' WHERE id=?", one["id"])
    assert client.get(f"/api/v1/buys/{-(2**63) - 1}").is_client_error
    assert client.get(detail).json()["when"] == "Ends today · 2026-01-02"
    db.run("UPDATE buys SET ends='2026-01-01' WHERE id=?", one["id"])
    closed = client.get(detail)
    assert closed.status_code == 410 and "closed on 2026-01-01" in closed.text
    db.run("UPDATE buys SET gone=1 WHERE id=?", undated["id"])
    gone = client.get(f"/api/v1/buys/{undated['id']}")
    assert gone.status_code == 410 and "no longer listed" in gone.text


def test_page_and_detail_shape_only_the_requested_pieces(phone, monkeypatch):
    client, db = phone
    records = [{**RECORDS[0], "id": f"P{i}", "item": f"Board {i:04d}"} for i in range(1000)]
    collection.replace(db, records)
    shaped = []
    original = collection.shape

    def track(row):
        shaped.append(row["id"])
        return original(row)

    monkeypatch.setattr(collection, "shape", track)
    assert client.get("/api/v1/collection/P899").json()["id"] == "P899"
    assert shaped == ["P899"]
    shaped.clear()
    page = client.get("/api/v1/collection?page=2").json()
    assert page["total"] == 1000 and len(shaped) == page["per_page"]
    assert shaped == [f"P{i}" for i in range(50, 100)]
    shaped.clear()
    assert client.get("/api/v1/shelf").json()["pieces"] == 1000
    assert len(shaped) == 1000


def test_new_shows_judged_listings_and_only_web_links(phone):
    client, db = phone
    new = client.get("/api/v1/new").json()
    for group in new["groups"]:
        for item in group["items"]:
            assert item.pop("first_seen").endswith("Z")
            item["first_seen"] = SEEN
    same("new", new)
    assert new["missing"]["title"] == "This listing is no longer here"
    assert "30 days" in new["missing"]["text"]
    picks, other = new["groups"]
    assert [i["name"] for i in picks["items"]] == ["GMK Invented R2"]
    assert {i["name"]: i["url"] for i in other["items"]} == {
        "Board Two": "https://shop.example/b",
        "Odd link": "",
    }
    assert other["items"][0]["price"] == "No price shown"
    assert picks["items"][0]["caption"] == "Sample Keys · a GMK set"
    assert other["items"][0]["caption"] == "Sample Keys"
    db.run("DELETE FROM listings")
    nothing = client.get("/api/v1/new").json()
    assert nothing["missing"] == new["missing"]
    assert "baseline" in nothing["note"] and nothing["empty"]["text"] == nothing["note"]
    db.run("DELETE FROM collection")
    assert client.get("/api/v1/shelf").json()["empty"]["title"] == "No collection yet"
    assert client.get("/api/v1/orders").json()["empty"]["title"] == "Nothing on order"


def test_push_test_after_the_last_phone_expires(phone, monkeypatch, capsys):
    _, db = phone
    monkeypatch.setenv("APNS_KEEP_DAYS", "90")
    s = config.load()
    monkeypatch.setattr(type(s.common), "push_on", True)
    push.register(db, "ab" * 32, "production")
    db.run("UPDATE fk_devices SET last_seen = 0")
    assert cli.push_test(db, s) == 0
    assert capsys.readouterr().out.strip() == "No devices registered."
    assert not db.all("SELECT 1 FROM fk_devices")


def test_push_test_says_when_no_phone_is_registered(phone, capsys):
    _, db = phone
    assert cli.push_test(db, config.load()) == 0
    assert "No devices registered." in capsys.readouterr().out
    # Opening the database beside a sweep that is alive leaves its run alone.
    with runs.only(db):
        run_id = runs.start(db, "schedule")
        open_db(config.load().common.db_path)
        assert db.one("SELECT finished FROM runs WHERE id = ?", run_id)["finished"] is None
    open_db(config.load().common.db_path)
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "interrupted"


def test_push_forget_removes_one_phone_and_no_other(phone, monkeypatch, capsys):
    _, db = phone
    monkeypatch.setattr(cli.logs, "setup", lambda: None)
    first, twin, other = "ab" * 32, "ab" * 4 + "ef" * 28, "cd" * 32
    for token in (first, twin, other):
        push.register(db, token, "production")

    def forget(device):
        code = cli.main(["push-forget", device])
        said = capsys.readouterr().out
        return code, said.strip(), {r["token"] for r in db.all("SELECT token FROM fk_devices")}

    for device, why in [
        (first[:8], "2 phones start with that"),
        ("ffff", "no phone starts with that"),
        ("", "no device given"),
    ]:
        code, said, left = forget(device)
        assert code == 1 and why in said and left == {first, twin, other}
    assert forget(other[:8]) == (0, "removed", {first, twin})


def test_the_shared_routes_and_the_refusals(phone, monkeypatch):
    client, db = phone
    status = client.get("/api/v1/status").json()
    same("status", status, check=False)  # its times are the test's own
    assert status["name"] == "endgame" and status["api"] == 1 and not status["running"]
    assert status["next_run_at"] is not None
    listed = client.get("/api/v1/runs").json()
    same("runs", listed, check=False)
    assert [r["status"] for r in listed["items"]] == ["success"]
    missing = client.get("/api/v1/collection/NOPE")
    same("refused", missing.json())
    assert missing.status_code == 404
    assert client.get("/api/v1/collection?page=0").status_code == 400
    # The phone is offered no write.
    assert client.put("/api/v1/collection/K1", json={}).status_code == 405
    monkeypatch.setenv("ENDGAME_SCHEDULE", "off")
    off = TestClient(create_app(config.load(), db), base_url="https://endgame.example.test")
    assert off.get("/api/v1/status").json()["next_run_at"] is None
    assert "watch for new listings is off" in off.get("/api/v1/new").json()["note"]
    assert runs.busy(db) is False


def test_a_piece_is_given_a_state_from_the_phone_that_a_reload_keeps(phone):
    client, db = phone
    url = "/api/v1/collection/K3/state"
    before = client.get("/api/v1/collection/K3").json()
    assert "lost: seller gone" in before["states"] and before["version"] == "0:chase: not shipped"
    given = client.put(url, json={"state": "lost: seller gone", "seen": before["version"]})
    assert given.status_code == 200
    assert (given.json()["state"], given.json()["version"]) == (
        "lost: seller gone",
        "1:lost: seller gone",
    )
    # A screen loaded before that change does not overwrite it, even with a state it offered.
    for word in ("received", "chase: not shipped"):
        stale = client.put(url, json={"state": word, "seen": before["version"]})
        assert stale.status_code == 409 and stale.json()["current"] == "1:lost: seller gone"
    assert (
        client.put(url, json={"state": "on fire", "seen": "1:lost: seller gone"}).status_code == 400
    )
    nobody = client.put("/api/v1/collection/K9/state", json={"state": "sold", "seen": "0:sold"})
    assert nobody.status_code == 404
    # Lost is closed, so off the On order page, and hidden with the cancelled orders.
    assert [g["state"] for g in client.get("/api/v1/orders").json()["groups"]] == [
        "group buy: in production"
    ]
    ids = [i["id"] for i in client.get("/api/v1/collection?hide=cancelled").json()["items"]]
    assert "K3" not in ids
    # A load of the dataset never undoes it, even a load that left the piece out for a while.
    collection.replace(db, RECORDS[:2])
    collection.replace(db, [r | {"state": "received"} for r in RECORDS])
    states = {i["id"]: i["state"] for i in collection.find(db)}
    assert states == {
        "K1": "received",
        "K2": "received",
        "K3": "lost: seller gone",
        "K4": "received",
    }
    assert "Linear Sample switches" not in collection.owned(db).get("switches", [])
    # A load that changed a piece's state is a change: the screen from before it is refused.
    k2 = client.get("/api/v1/collection/K2").json()
    collection.replace(db, RECORDS)
    late = client.put("/api/v1/collection/K2/state", json={"state": "sold", "seen": k2["version"]})
    assert late.status_code == 409
    # The dataset's own word stays on offer after the phone changed it.
    k2 = client.get("/api/v1/collection/K2").json()
    sold = client.put("/api/v1/collection/K2/state", json={"state": "sold", "seen": k2["version"]})
    back = {"state": "group buy: in production", "seen": sold.json()["version"]}
    assert client.put("/api/v1/collection/K2/state", json=back).status_code == 200
    assert client.put(url, json={"state": "sold", "seen": True}).status_code == 422


def test_a_piece_is_given_a_photo_from_the_phone(phone):
    client, db = phone
    url = "/api/v1/collection/K2/photo"
    given = client.put(url, json={"image": base64.b64encode(jpeg()).decode()})
    assert given.status_code == 200 and given.json()["id"] == "K2"
    photo = given.json()["photo"]
    assert client.get(photo).headers["content-type"] == "image/jpeg"
    for bad in ("not base64!", base64.b64encode(b"not a photo").decode()):
        refused = client.put(url, json={"image": bad})
        assert (refused.status_code, refused.json()["error"]) == (400, "That is not a photo.")
    assert client.put(url, json={"image": "A" * 33_333_340}).status_code == 413
    assert client.get("/api/v1/collection/K2").json()["photo"] == photo
    missing = client.put("/api/v1/collection/K9/photo", json={"image": ""})
    assert missing.status_code == 404
    collection.replace(db, RECORDS)  # a load of the dataset keeps it
    assert client.get("/api/v1/collection/K2").json()["photo"] == photo


def test_the_likes_are_edited_on_the_phone_and_a_stale_edit_is_handed_the_newer_form(phone):
    client, db = phone
    db.put(sweep.LIKES, {"notes": "GMK sets", "never": ["deskmat", "cable"]})
    form = client.get("/api/v1/likes").json()
    same("likes", form)
    assert [f["value"] for f in form["groups"][0]["fields"]] == ["GMK sets", "deskmat, cable"]
    saved = client.put("/api/v1/likes", json={"seen": form["seen"], "notes": "SA too"})
    assert saved.json() == {"message": sweep.SAVED}
    assert sweep.likes(db) == {"notes": "SA too", "never": []}  # a field left out was emptied
    stale = client.put("/api/v1/likes", json={"seen": form["seen"], "notes": "late"})
    assert stale.status_code == 409 and "changed elsewhere" in stale.json()["error"]
    assert stale.json()["form"] == client.get("/api/v1/likes").json()
    assert sweep.likes(db)["notes"] == "SA too"
    assert client.put("/api/v1/likes", json={"notes": "no version"}).status_code == 422


def test_a_tile_has_a_short_badge_and_the_piece_screen_the_whole_state(phone):
    client, db = phone
    long = "check: shipped, no delivery record"
    collection.replace(db, [RECORDS[0] | {"state": long}])
    assert client.get("/api/v1/collection").json()["items"][0]["state"] == "check delivery"
    assert client.get("/api/v1/collection/K1").json()["state"] == long


def test_an_uploaded_photo_is_never_replaced_by_an_imported_link(phone):
    _, db = phone
    link, newer = "https://img.example.test/a.jpg", "https://img.example.test/b.jpg"
    owed = "SELECT id FROM piece_photos WHERE url != '' AND fetched != url"  # what is fetched next
    collection.set_photo(db, "K1", "mine.jpg")  # a piece that had no link
    collection.photo_links(db, {"K2": link})
    db.run("UPDATE piece_photos SET photo = 'shop.jpg', fetched = url WHERE id = 'K2'")
    collection.set_photo(db, "K2", "mine.jpg")  # over a photo a link brought
    assert collection.photo_links(db, {"K1": link, "K2": newer}) == 0
    assert db.all(owed) == []
    # a photo that came from a link still gives way to a newer link
    collection.photo_links(db, {"K3": link})
    db.run("UPDATE piece_photos SET photo = 'shop.jpg', fetched = url WHERE id = 'K3'")
    assert collection.photo_links(db, {"K3": newer}) == 1
    assert [r["id"] for r in db.all(owed)] == ["K3"]
