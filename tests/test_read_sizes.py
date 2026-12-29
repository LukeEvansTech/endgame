"""Each read of a shop feed or a page, by this app or by fieldkit, is counted once by its size, and
nothing else about it is kept."""

import gzip
import http.server
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import pytest
from endgame import boards, groupbuys, sources, sweep
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import collect, read_sizes
from test_app import BASE, env

__all__ = ["env"]  # the fixture, used by name
FIRST = read_sizes.EDGES[0]
FEED = json.dumps(
    {
        "products": [
            {"id": n, "title": "Walnut " + "board " * 20, "handle": f"walnut-{n}"}
            for n in range(1_700)
        ]
    }
).encode()
KB_500 = 500_000  # the bucket FEED is in ends here; compressed, it is in the first


def counted(label):
    """The buckets with a read in them, by largest size, and the reads stopped at the limit."""
    got = read_sizes.summary()[label]
    return {edge: count for edge, count in got["sizes"] if count}, got["stopped"]


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(sources, "PAUSE", 0)


@pytest.fixture(name="shop", params=["gzip", "identity"])
def _shop(request):
    """A real server on this machine, whose feed comes compressed or as it is."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # pylint: disable=invalid-name
            zipped = request.param == "gzip"
            body = gzip.compress(FEED) if zipped else FEED
            self.send_response(200)
            if zipped:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass  # the reader stopped at its limit

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(name="answers")
def _answers(monkeypatch):
    """What the next reads get, in place of the browser client."""
    bodies = []

    class Answer:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def iter_content(self):
            yield from (self.body[:1], self.body[1:])

        def close(self):
            pass

    monkeypatch.setattr(sources.browser, "get", lambda _url, **_kw: Answer(bodies.pop(0)))
    return bodies


def test_a_feed_is_counted_by_its_size_after_decompression(shop, monkeypatch):
    monkeypatch.setattr(sources, "SHOPS", [("Shop", shop, "GBP")])
    assert len(gzip.compress(FEED)) < FIRST < len(FEED) < KB_500
    ((_, read),) = sources.jobs()
    assert len(read()) == 1_700
    assert counted(sources.FEED) == ({KB_500: 1}, 0)
    said = read_sizes.text()
    assert said == "shop feed: 250 kB to 500 kB: 1, stopped at the limit: 0"
    for word in ("http", "127.0.0.1", "products", "Walnut", "walnut"):
        assert word not in said + json.dumps(read_sizes.summary())


def test_a_read_stopped_at_the_limit_is_counted_apart(shop, monkeypatch):
    monkeypatch.setattr(collect, "MAX_BODY", len(FEED) - 1)
    with pytest.raises(collect.CollectError, match="size limit"):
        sources.fetch(shop)
    assert counted(sources.PAGE) == ({}, 1)
    monkeypatch.setattr(collect, "MAX_BODY", len(FEED))
    assert sources.fetch(shop) == FEED
    assert counted(sources.PAGE) == ({KB_500: 1}, 1)


def test_a_refused_read_is_not_counted(answers, monkeypatch):
    answers.append(b"no")
    get = sources.browser.get

    def refuse(url, **kw):
        got = get(url, **kw)
        got.status_code = 429
        return got

    monkeypatch.setattr(sources.browser, "get", refuse)
    with pytest.raises(collect.CollectError, match="HTTP 429"):
        sources.fetch("https://shop.example/feed")
    assert not read_sizes.summary()


def test_a_shop_feed_the_calendar_reads_is_counted_with_the_feeds(answers):
    feed = {"id": 1, "title": "Desk mat", "tags": [], "product_type": "Mats"}
    answers.append(json.dumps({"products": [feed]}).encode())
    assert not boards.vendor(boards.UNI, "2026-12-01", {})
    assert counted(sources.FEED) == ({FIRST: 1}, 0)


@pytest.mark.parametrize("place, edge", list(enumerate(read_sizes.EDGES)))
def test_a_bucket_ends_with_its_largest_size(place, edge):
    after = [*read_sizes.EDGES, None][place + 1]
    read_sizes.record(edge, "page")
    read_sizes.record(edge + 1, "page")
    assert counted("page") == ({edge: 1, after: 1}, 0)


def test_the_first_and_the_last_bucket_are_written_out():
    assert read_sizes.text() == "No feed read since the start."
    for size in (0, 1_000_000, 20_000_001, None):
        read_sizes.record(size, "page")
    assert read_sizes.text() == (
        "page: 0 kB to 250 kB: 1, 500 kB to 1 MB: 1, over 20 MB: 1, stopped at the limit: 1"
    )


@pytest.mark.parametrize("label", ["", "shop.example", "https://shop.example/a", "a" * 31, None])
def test_a_label_of_another_form_is_counted_as_other(answers, label):
    answers.append(b"whole")
    assert sources.fetch("https://shop.example/feed", label) == b"whole"
    assert list(read_sizes.summary()) == [read_sizes.OTHER]


def test_the_number_of_labels_is_capped():
    for n in range(read_sizes.MAX_LABELS + 5):
        read_sizes.record(1, f"feed {n}")
    assert len(read_sizes.summary()) == read_sizes.MAX_LABELS + 1
    assert counted(read_sizes.OTHER) == ({FIRST: 5}, 0)


def test_reads_on_several_threads_are_all_counted(answers, monkeypatch):
    monkeypatch.setattr(collect, "MAX_BODY", 3)
    answers += [b"four" if n % 4 == 0 else b"two" for n in range(400)]

    def read(_):
        try:
            sources.fetch("https://shop.example/feed")
        except collect.CollectError:
            pass
        read_sizes.summary()

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(read, range(400)))
    assert counted("page") == ({FIRST: 300}, 100)


def test_the_runs_page_and_the_log_show_the_sizes_of_a_sweep(env, answers, monkeypatch, caplog):
    s, db, _ = env
    client = TestClient(create_app(s, db), base_url=BASE)
    assert "Reads by size" not in client.get("/runs").text  # nothing read yet
    answers.append(b'{"products": [{"id": 7, "title": "A Board", "handle": "a-board"}]}')

    def jobs(_catalogs):
        return [("Shop", lambda: collect.shopify_items(feed(), "https://shop.example"))]

    def feed():
        return json.loads(sources.fetch("https://shop.example/products.json", sources.FEED))

    monkeypatch.setattr(sweep.sources, "jobs", jobs)
    with caplog.at_level(logging.INFO, logger="endgame.sweep"):
        sweep.run(db, s)
    said = "shop feed: 0 kB to 250 kB: 1, stopped at the limit: 0"
    assert f"reads by size since the start: {said}" in caplog.messages
    assert f"Reads by size since the app started, {said}." in client.get("/runs").text


def test_reads_by_fieldkit_and_by_the_app_are_each_counted_once(env, answers, monkeypatch, caplog):
    s, db, _ = env
    # fieldkit's own reader, without curl and with its network calls replaced.
    monkeypatch.setattr(collect.shutil, "which", lambda _name: None)
    monkeypatch.setattr(collect.net, "open_public", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(collect.net, "read_public", lambda *_a, **_kw: b"[]")
    answers += [b'{"products": []}', b"a page"]

    def shop():
        sources.fetch("https://shop.example/products.json", sources.FEED)
        sources.fetch("https://shop.example/news")
        return [collect.Item("7", "A Board", "https://shop.example/7")]

    def buys(_today):
        return json.loads(collect.http_get("https://list.example/buys"))

    monkeypatch.setattr(sweep.sources, "jobs", lambda _catalogs: [("Shop", shop)])
    monkeypatch.setattr(groupbuys, "read", buys)
    with caplog.at_level(logging.INFO, logger="endgame.sweep"):
        sweep.run(db, s)
    assert list(read_sizes.summary()) == [read_sizes.LABEL, sources.PAGE, sources.FEED]
    for label in read_sizes.summary():
        assert counted(label) == ({FIRST: 1}, 0)
    said = read_sizes.text()
    assert f"reads by size since the start: {said}" in caplog.messages
    page = TestClient(create_app(s, db), base_url=BASE).get("/runs").text
    for line in said.splitlines():
        assert page.count(f"Reads by size since the app started, {line}.") == 1
