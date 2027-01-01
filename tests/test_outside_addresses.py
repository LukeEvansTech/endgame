"""Where a read may be sent on to, and how often a group buy's photo is asked for. The server is on
this machine and every record is made up."""

import datetime as dt
import http.server
import threading
import urllib.error
from email.message import Message
from types import SimpleNamespace

import pytest
from curl_cffi.requests.exceptions import RequestException
from endgame import groupbuys, sources, sweep
from fieldkit import images, runs
from test_app import buy
from test_photo_limits import LINK, NEWER, app, png

__all__ = ["app"]  # the fixture, used by name


@pytest.fixture(name="server")
def _server(monkeypatch):
    """A server whose ``/to/`` redirects to itself; and the paths it was asked for."""
    monkeypatch.setattr(sources, "PAUSE", 0)
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # pylint: disable=invalid-name
            asked.append(self.path)
            self.send_response(302 if self.path.startswith("/to/") else 200)
            if self.path == "/to/name":
                self.send_header("Location", f"http://localhost:{self.server.server_port}/inside")
            elif self.path == "/to/address":
                self.send_header("Location", "/inside")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", asked
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("path", ["/to/name", "/to/address"])
def test_a_redirect_to_a_local_address_is_a_failed_read(server, path):
    base, asked = server
    with pytest.raises(RequestException):
        sources.fetch(base + path)
    assert asked == [path]


@pytest.fixture(name="photo")
def _photo(app, monkeypatch):
    """Sweep one open buy's list some days from now; what its image address answers; the
    addresses asked for."""
    s, db = app
    answer, asked = {"raw": b"not a photo", "errors": []}, []

    def fetch(url, _referer=""):
        asked.append(url)
        for error in answer["errors"]:
            raise error
        return answer["raw"]

    monkeypatch.setattr(images, "fetch", fetch)
    monkeypatch.setattr(sweep.LLM, "on", property(lambda _self: False))

    def read(days, image=LINK):
        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return super().now(tz) + dt.timedelta(days=days)

        row = buy("one", "Set", 60, image=image)
        trackers = {groupbuys.SOURCE: lambda _day: [row]}
        with monkeypatch.context() as patch:
            patch.setattr(sweep, "dt", SimpleNamespace(**vars(dt) | {"datetime": Clock}))
            patch.setattr(groupbuys, "trackers", lambda _: trackers)
            assert sweep.read_buys(db, s, runs.start(db), 0)
        return db.one("SELECT photo FROM buys")["photo"]

    return read, answer, asked


def test_a_refused_photo_rests_for_a_week(photo):
    read, answer, asked = photo
    for days in range(sweep.REFUSED_DAYS):
        assert read(days) == ""
    assert asked == [LINK]
    answer["raw"] = png(8, 8, 8)
    assert read(sweep.REFUSED_DAYS) and len(asked) == 2
    assert read(sweep.REFUSED_DAYS + 1) and len(asked) == 2  # kept, so not asked for again


def test_a_new_address_is_tried_at_once(photo):
    read, answer, asked = photo
    read(0)
    answer["raw"] = png(8, 8, 8)
    assert read(1, NEWER) and asked == [LINK, NEWER]


@pytest.mark.parametrize(
    "error", [TimeoutError(), urllib.error.HTTPError(LINK, 503, "", Message(), None)]
)
def test_a_failed_download_is_tried_by_the_next_sweep(photo, error):
    read, answer, asked = photo
    answer["errors"] = [error]
    assert read(0) == read(1) == "" and asked == [LINK] * 2


def test_a_photo_the_disk_could_not_take_is_not_refused(photo, monkeypatch):
    read, answer, asked = photo
    answer["raw"] = png(8, 8, 8)
    with monkeypatch.context() as patch:
        patch.setattr(images, "store", lambda *_: (_ for _ in ()).throw(OSError("full")))
        assert read(0) == ""
    assert read(1) and len(asked) == 2
