"""How large a photo may be, and how often a photo link is tried. Every record is made up."""

import asyncio
import base64
import io
import json
import sqlite3
import struct
import warnings
import zlib
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from endgame import collection, config, sweep, web
from endgame.db import open_db
from fastapi.testclient import TestClient
from fieldkit import images
from PIL import Image
from test_app import jpeg

BASE = "https://endgame.example.test"
LINK, NEWER = "https://img.example.test/a.png", "https://img.example.test/b.png"
RECORDS = [{"id": k, "item": f"Piece {k}", "state": "received"} for k in ("K1", "K2")]
OVER = (10_000, 5_001)  # 50.01 million pixels
PHONE = (8_064, 6_048)  # a 48-megapixel phone photo


def png(width: int, height: int, rows: int = 0) -> bytes:
    """A black picture of one bit a pixel. With fewer ``rows`` than its height it is a header that
    declares a size and little else."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        check = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", check)

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    pixels = zlib.compress(bytes((1 + (width + 7) // 8) * rows))
    parts = chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + parts


class Inline:
    """A thread that runs where it is started, so a test sees what it did and what ended it."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args, self.daemon = target, args, daemon

    def start(self):
        self.target(*self.args)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("ENDGAME_DATA", str(tmp_path))
    monkeypatch.setenv("ENDGAME_PUBLIC_URL", BASE)
    monkeypatch.setenv("ENDGAME_SCHEDULE", "off")  # a start then fetches the owed photos alone
    monkeypatch.setattr(web, "threading", SimpleNamespace(Thread=Inline))
    s = config.load()
    db = open_db(s.common.db_path)
    collection.replace(db, RECORDS)
    return s, db


def start(app) -> TestClient:
    s, db = app
    return TestClient(web.create_app(s, db, start_scheduler=True), base_url=BASE)


def stored(db, piece="K1") -> tuple[str, str]:
    row = db.one("SELECT photo, fetched FROM piece_photos WHERE id = ?", piece)
    return row["photo"], row["fetched"]


def downloads(monkeypatch, answer="") -> list[str]:
    """The links that are fetched from here on; each fetch ends with ``answer``."""
    asked: list[str] = []

    def download(url, _img_dir, referer=""):
        assert referer == url
        asked.append(url)
        return answer

    monkeypatch.setattr(web.images, "download", download)
    return asked


def test_the_limit_is_forty_million_pixels_and_a_48_megapixel_photo_is_over_it():
    assert Image.MAX_IMAGE_PIXELS == sweep.PHOTO_PIXELS == 25_000_000
    assert images.MAX_PIXELS == 40_000_000
    assert images.MAX_PIXELS < PHONE[0] * PHONE[1] < 2 * sweep.PHOTO_PIXELS < OVER[0] * OVER[1]


def test_a_picture_over_the_limit_is_not_an_image_and_its_pixels_are_not_read(monkeypatch):
    raw = png(*OVER)
    assert len(raw) < 300
    with pytest.raises(Image.DecompressionBombError):
        Image.open(io.BytesIO(raw))
    monkeypatch.setattr("PIL.ImageFile.ImageFile.load", lambda _img: pytest.fail("read"))
    assert images.as_jpeg(raw) is None


def test_a_picture_between_the_warning_and_the_limit_is_stored(tmp_path):
    raw = png(5_001, 5_000, rows=5_000)
    with pytest.warns(Image.DecompressionBombWarning):
        name = images.store(raw, tmp_path)
    with Image.open(tmp_path / name) as img:
        assert (img.format, max(img.size)) == ("JPEG", images.MAX_SIDE)
    with pytest.warns(Image.DecompressionBombWarning):  # the most that Pillow opens
        assert Image.open(io.BytesIO(png(10_000, 5_000))).size == (10_000, 5_000)


def test_an_ordinary_picture_is_stored_without_a_warning(tmp_path):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert (tmp_path / images.store(jpeg(), tmp_path)).is_file()


@pytest.mark.parametrize("size", [OVER, PHONE])
def test_an_upload_over_the_limit_is_refused_and_the_piece_keeps_its_photo(app, size):
    _, db = app
    client = start(app)
    collection.set_photo(db, "K1", "mine.jpg")
    raw = png(*size, rows=size[1])  # a whole picture: only its size is against it
    page = client.post("/item/K1/photo", files={"file": ("a.png", raw)})
    help_text = (
        "Choose a JPEG, PNG, WebP or GIF up to 40 megapixels. "
        "For a larger photo, upload a smaller copy."
    )
    assert help_text in client.get("/item/K1").text
    assert page.status_code == 400 and page.json()["detail"] == help_text
    body = {"image": base64.b64encode(raw).decode()}
    phone = client.put("/api/v1/collection/K1/photo", json=body)
    assert (phone.status_code, phone.json()["error"]) == (400, help_text)
    assert stored(db) == ("mine.jpg", "")


def test_a_link_to_a_picture_over_the_limit_leaves_the_piece_without_a_photo(app, monkeypatch):
    s, db = app
    monkeypatch.setattr(images, "fetch", lambda _url, _referer="": png(*OVER))
    collection.photo_links(db, {"K1": LINK})
    start(app)
    assert stored(db) == ("", web.photo_try(1, LINK))
    assert not list(s.img_dir.iterdir())


def test_a_try_is_recorded_before_the_download_so_one_that_never_ends_counts(app, monkeypatch):
    _, db = app
    seen = []

    def ends(_url, _img_dir, referer=""):
        seen.append((referer, stored(db)[1]))
        raise SystemExit

    monkeypatch.setattr(web.images, "download", ends)
    collection.photo_links(db, {"K1": LINK})
    for _ in range(web.PHOTO_TRIES):
        with pytest.raises(SystemExit):
            start(app)
    assert seen == [(LINK, web.photo_try(n, LINK)) for n in (1, 2, 3)]
    asked = downloads(monkeypatch, "b.jpg")
    collection.photo_links(db, {"K2": NEWER})
    start(app)  # the link is left alone, and the others are fetched
    assert asked == [NEWER] and stored(db, "K2") == ("b.jpg", NEWER)


def test_photo_links_count_only_changes_in_one_transaction(app):
    _, db = app
    collection.photo_links(db, {"same": LINK, "replace": LINK})
    db.run("UPDATE piece_photos SET photo = 'shop.jpg', fetched = url")
    collection.set_photo(db, "manual", "mine.jpg")
    new = {f"P{i}": f"https://img.example.test/{i}.png" for i in range(100)}
    links = new | {"same": LINK, "replace": NEWER, "manual": NEWER}
    with patch.object(db, "tx", wraps=db.tx) as transactions:
        assert collection.photo_links(db, links) == 101
        transactions.assert_called_once_with()
    assert dict(db.all("SELECT id, url FROM piece_photos")) == links | {"manual": ""}
    assert stored(db, "replace") == ("shop.jpg", LINK)
    assert stored(db, "manual") == ("mine.jpg", "")
    assert collection.photo_links(db, links) == 0


def test_import_runs_off_the_event_loop_and_commits_before_fetching(app, monkeypatch):
    s, _ = app
    client = start(app)
    links = {"K1": LINK, "K2": NEWER}
    asked = []
    save = collection.photo_links

    def save_off_loop(db, data):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return save(db, data)

    def download(url, _img_dir, referer=""):
        assert referer == url
        with closing(sqlite3.connect(s.common.db_path)) as other:
            assert dict(other.execute("SELECT id, url FROM piece_photos")) == links
        asked.append(url)
        return ""

    monkeypatch.setattr(collection, "photo_links", save_off_loop)
    monkeypatch.setattr(web.images, "download", download)
    files = {"file": ("photos.json", json.dumps(links))}
    loaded = client.post("/import", data={"kind": "photos"}, files=files, follow_redirects=False)
    assert loaded.status_code == 303 and sorted(asked) == sorted(links.values())


def test_a_failed_photo_import_rolls_back_and_fetches_nothing(app, monkeypatch):
    _, db = app
    client = start(app)
    asked = downloads(monkeypatch)
    collection.photo_links(db, {"K1": LINK})  # still owed even if the import rolls back
    db.run(
        "CREATE TRIGGER refuse_link BEFORE INSERT ON piece_photos "
        "WHEN NEW.id = 'K3' BEGIN SELECT RAISE(ABORT, 'bad link'); END"
    )
    links = {"K1": NEWER, "K2": LINK, "K3": LINK, "K4": LINK}
    files = {"file": ("photos.json", json.dumps(links))}
    with pytest.raises(sqlite3.IntegrityError, match="bad link"):
        client.post("/import", data={"kind": "photos"}, files=files)
    assert dict(db.all("SELECT id, url FROM piece_photos")) == {"K1": LINK}
    assert not asked


def test_a_failed_link_is_tried_at_the_next_start_or_load_and_three_times_at_most(
    app, monkeypatch, caplog
):
    _, db = app
    collection.photo_links(db, {"K1": LINK})
    asked = downloads(monkeypatch)
    client = start(app)
    links = {"file": ("photos.json", json.dumps({"K1": LINK}))}
    loaded = client.post("/import", data={"kind": "photos"}, files=links, follow_redirects=False)
    assert loaded.status_code == 303 and asked == [LINK] * 2
    start(app)
    assert "no more tries" not in caplog.text
    start(app)
    assert asked == [LINK] * 3 and "Photo links with no more tries: 1" in caplog.text
    assert "No photo yet" in client.get("/collection").text
    collection.photo_links(db, {"K1": NEWER})  # another link starts again
    asked = downloads(monkeypatch, "b.jpg")
    start(app)
    start(app)
    assert asked == [NEWER] and stored(db) == ("b.jpg", NEWER)


def test_exhausted_links_are_counted_once_per_fetch_without_piece_names(app, monkeypatch, caplog):
    _, db = app
    key = "unused item " * 20
    collection.photo_links(db, {"K1": LINK, key: NEWER})
    asked = downloads(monkeypatch)
    for _ in range(web.PHOTO_TRIES):
        start(app)
    caplog.clear()
    for _ in range(2):
        start(app)
    assert len(asked) == 2 * web.PHOTO_TRIES
    assert caplog.messages.count("Photo links with no more tries: 2") == 2
    assert key not in caplog.text


def test_a_link_that_failed_once_is_done_when_a_later_try_brings_the_photo(app, monkeypatch):
    _, db = app
    collection.photo_links(db, {"K1": LINK})
    downloads(monkeypatch)
    start(app)
    asked = downloads(monkeypatch, "a.jpg")
    start(app)
    start(app)
    assert asked == [LINK] and stored(db) == ("a.jpg", LINK)


def test_a_photo_uploaded_while_the_others_are_fetched_is_left_as_it_is(app, monkeypatch):
    _, db = app
    asked = []

    def download(url, _img_dir, referer=""):
        asked.append((url, referer))
        collection.set_photo(db, "K2", "mine.jpg")
        return "a.jpg"

    monkeypatch.setattr(web.images, "download", download)
    collection.photo_links(db, {"K1": LINK, "K2": NEWER})
    start(app)
    assert asked == [(LINK, LINK)]
    assert stored(db) == ("a.jpg", LINK) and stored(db, "K2") == ("mine.jpg", "")
