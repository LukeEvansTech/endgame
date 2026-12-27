"""All incoming photos use the same readers, regardless of the installed codecs."""

import base64

import pytest
from endgame import collection, groupbuys, sweep, web
from fieldkit import collect, images, runs
from PIL import Image
from test_app import buy
from test_photo_limits import LINK, NEWER, app, start, stored

__all__ = ["app"]  # the fixture, used by name


@pytest.fixture
def avif(monkeypatch):
    """Offer a reader even on builds without the optional codec."""
    raw = b"test photo"

    def read(*_args):
        pytest.fail("AVIF reader selected")

    Image.init()
    monkeypatch.setitem(Image.OPEN, "AVIF", (read, lambda prefix: prefix.startswith(raw)))
    asked = []

    def fetch(url, _referer=""):
        asked.append(url)
        return raw

    monkeypatch.setattr(images, "fetch", fetch)
    return raw, asked


def test_link_and_uploads_skip_avif(app, avif):
    s, db = app
    raw, asked = avif
    collection.photo_links(db, {"K1": LINK})
    client = start(app)
    assert asked == [LINK]
    assert stored(db) == ("", web.photo_try(1, LINK))

    collection.set_photo(db, "K2", "mine.jpg")
    page = client.post("/item/K2/photo", files={"file": ("photo.avif", raw)})
    assert page.status_code == 400
    advice = page.json()["detail"]
    assert "JPEG, PNG, WebP or GIF" in advice and "AVIF" not in advice
    body = {"image": base64.b64encode(raw).decode()}
    phone = client.put("/api/v1/collection/K2/photo", json=body)
    assert (phone.status_code, phone.json()["error"]) == (400, advice)
    assert stored(db, "K2") == ("mine.jpg", "")
    assert not list(s.img_dir.iterdir())


def test_shop_and_group_buy_skip_avif(app, avif, monkeypatch):
    s, db = app
    _, asked = avif
    item = collect.Item("1", "Item", LINK, image=LINK, source="Shop")
    sweep.store(db, [item])
    monkeypatch.setattr(sweep.LLM, "on", property(lambda _self: False))
    sweep.rank(db, s, [item], set())
    row = buy("new", "Set", 10, image=NEWER)
    monkeypatch.setattr(groupbuys, "trackers", lambda _: {groupbuys.SOURCE: lambda _day: [row]})
    assert sweep.read_buys(db, s, runs.start(db), 0)
    assert asked == [LINK, NEWER]
    assert db.one("SELECT photo FROM listings")["photo"] == ""
    assert db.one("SELECT photo FROM buys")["photo"] == ""
    assert not list(s.img_dir.iterdir())
