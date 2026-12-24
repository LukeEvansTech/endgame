"""Browser form recovery and collection navigation using synthetic pieces."""

from html import unescape

import pytest
from endgame import collection, config, groupbuys, sweep, web
from endgame.db import open_db
from fastapi.testclient import TestClient
from test_app import TODAY, buy, jpeg

HTML = {"accept": "text/html"}
SHELF = "/collection"
FILTERS = "?show=have&category=Series&vendor=Shop+%26+Co&q=Piece+%231"


@pytest.fixture
def collection_page(tmp_path, monkeypatch):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    monkeypatch.setenv("ENDGAME_PUBLIC_URL", "https://app.example.test")
    s = config.load()
    db = open_db(s.common.db_path)
    collection.replace(
        db,
        [
            {
                "id": "P1",
                "item": "Piece #1",
                "category": "Series",
                "state": "received",
                "vendor": "Shop & Co",
            }
        ],
    )
    return TestClient(web.create_app(s, db), base_url=s.common.public_url), db


def test_the_filtered_grid_round_trips_through_detail_and_photo_upload(collection_page):
    client, db = collection_page
    unwanted = "&return=https://elsewhere.invalid/&next=//elsewhere.invalid"
    item = "/item/P1" + FILTERS
    photo = "/item/P1/photo" + FILTERS
    shelf = unescape(client.get(SHELF + FILTERS + unwanted).text)
    assert 'id="piece-P1"' in shelf and f'href="{item}"' in shelf
    assert "elsewhere.invalid" not in shelf and "s.form.submit()" not in shelf
    detail = unescape(client.get(item + unwanted).text)
    assert f'href="{SHELF}{FILTERS}#piece-P1"' in detail and f'action="{photo}"' in detail
    assert "elsewhere.invalid" not in detail
    invalid = client.post(
        photo + unwanted, files={"file": ("bad.jpg", b"not a photo")}, headers=HTML
    )
    assert invalid.status_code == 400 and f'href="{item}#photo"' in unescape(invalid.text)
    assert not collection.find(db)[0]["photo"]
    saved = client.post(photo + unwanted, files={"file": ("a.jpg", jpeg())}, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"] == item
    shown = client.get(item).text
    assert 'popovertarget="fk-zoom-piece"' in shown and 'aria-label="Enlarge Piece #1"' in shown
    db.run("DELETE FROM collection")
    for missing in (
        client.get(item + unwanted, headers=HTML),
        client.post(photo + unwanted, headers=HTML, files={"file": ("a.jpg", b"photo")}),
    ):
        assert missing.status_code == 404 and f'href="{SHELF}{FILTERS}"' in unescape(missing.text)
        assert "elsewhere.invalid" not in missing.text


@pytest.mark.parametrize("status", [400, 413, 422])
def test_import_errors_offer_correction_without_echoing_the_uploaded_file(
    collection_page, monkeypatch, status
):
    client, db = collection_page
    if status == 413:
        monkeypatch.setattr(web, "MAX_UPLOAD", 3)
    files = (
        {"file": ("sensitive.txt", b"private-payload")}
        if status != 422
        else {"file": (None, "private-payload")}
    )
    data = {"kind": "collection"}
    response = client.post("/import", files=files, data=data, headers=HTML)
    assert response.status_code == status and 'href="/runs"' in response.text
    assert (
        "Back to Runs" in response.text
        and "private-payload" not in response.text
        and "sensitive" not in response.text
    )
    assert "ValueError" not in response.text and "JSONDecodeError" not in response.text
    raw = client.post("/import", files=files, data=data)
    assert raw.status_code == status and "detail" in raw.json()
    assert collection.find(db)[0]["item"] == "Piece #1"


def test_a_stale_draft_is_readonly_and_only_current_values_will_be_submitted(collection_page):
    client, db = collection_page
    path = "/likes"
    start = {"was": sweep.likes_version(db.get(sweep.LIKES, {}))}
    client.post(path, data=start | {"notes": "Someone saved this", "never": "Wheels"})
    draft = start | {"notes": "My unsaved <script> draft", "never": "Stamps"}
    conflict = client.post(path, data=draft, headers=HTML)
    assert conflict.status_code == 409 and "Your unsaved edits" in conflict.text
    outside, current = conflict.text.split('<form class="stack"', 1)
    assert (
        "My unsaved &lt;script&gt; draft" in outside
        and "Stamps" in outside
        and "readonly" in outside
    )
    assert "My unsaved" not in current and "Someone saved this" in current and "wheels" in current
    assert f'name="was" value="{sweep.likes_version(db.get(sweep.LIKES, {}))}"' in current
    assert "My unsaved" not in client.get(path).text


def test_the_largest_combined_digest_keeps_its_last_buy_and_both_links(
    collection_page, monkeypatch
):
    _, db = collection_page
    monkeypatch.setenv("ENDGAME_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("ENDGAME_MAIL_FROM", "noreply@example.test")
    monkeypatch.setenv("ENDGAME_MAIL_TO", "me@example.test")
    s = config.load()
    sent = []
    monkeypatch.setattr(sweep.mail, "send", lambda *args: sent.append(args) or "sent")
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **k: "off")
    rows = [
        {
            "id": i,
            "name": f"Kit {i} " + "北" * 125,
            "price": "£120",
            "photo": "",
            "reason": "One for you",
            "source": "Shop",
            "url": f"https://shop.example.test/kit/{i}",
        }
        for i in range(60)
    ]
    # One over the existing group-buy cap stays unannounced until the next delivery.
    baseline = buy("old", "Earlier", 30)
    groupbuys.store(db, [baseline], TODAY.isoformat())
    buys = [buy(f"k{i}", f"Buy {i:02d} " + "北" * 125, 20) for i in range(1, 42)]
    groupbuys.store(db, [baseline, *buys], TODAY.isoformat())
    monkeypatch.setattr(sweep.sources, "jobs", lambda _: [])
    monkeypatch.setattr(sweep, "read_buys", lambda *_: {(groupbuys.SOURCE, b["key"]) for b in buys})
    monkeypatch.setattr(sweep, "rank", lambda *_: (rows[:20], rows[20:], 0))
    sweep.run(db, s)
    html, text = sent[0][5:7]
    assert "Compact view · 100 items" in html and len(html.encode()) <= sweep.mail.CLIPPED
    assert html.count('class="fk-btn"') == 1
    for body in (html, text):
        assert "Kit 59" in body and "Buy 40" in body and "Buy 41" not in body
        assert "https://near.example/k40" in body and "https://ic.example/k40" in body
    assert [r["key"] for r in db.all("SELECT key FROM buys WHERE announced IS NULL")] == ["k41"]
    rows.clear()
    sweep.run(db, s)
    assert "Buy 41" in sent[1][5] and not db.one("SELECT key FROM buys WHERE announced IS NULL")
