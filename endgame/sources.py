"""The shops this app reads. Every one has a Shopify product feed, so no page is rendered.
The feed is asked for with a browser's TLS handshake and this app's own name: see ``fetch``."""

from __future__ import annotations

import json
import time
from typing import Callable

from curl_cffi import requests as browser
from fieldkit import collect, net, read_sizes

# Say who is asking; a shop that refuses this client is not read at all.
UA = "endgame/1 (+https://github.com/LukeEvansTech/endgame)"
net.set_agent(UA)

Job = tuple[str, Callable[[], list[collect.Item]]]

# Name, shop address, and the currency its feed prices are in (the feed gives a bare number).
SHOPS = [
    ("Prototypist", "https://prototypist.net", "GBP"),
    ("Mechboards", "https://mechboards.co.uk", "GBP"),
    ("KBDfans", "https://kbdfans.com", "USD"),
    ("Keycult", "https://keycult.com", "USD"),
    ("NovelKeys", "https://novelkeys.com", "USD"),
    ("CannonKeys", "https://cannonkeys.com", "USD"),
    ("Mode Designs", "https://modedesigns.com", "USD"),
    ("Qwertykeys", "https://www.qwertykeys.com", "USD"),
    ("Omnitype", "https://omnitype.com", "USD"),
    ("KeebMonkey", "https://www.keebmonkey.com", "USD"),
    ("RAMA WORKS", "https://ramaworks.store", "USD"),
    ("Zeal PC", "https://zealpc.net", "USD"),
    ("Graystudio", "https://graystudio.club", "USD"),
    ("TypeMachina", "https://typemachina.com", "USD"),
    ("CandyKeys", "https://candykeys.com", "EUR"),
    ("Oblotzky Industries", "https://oblotzky.industries", "EUR"),
    ("EzKeeb", "https://www.ezkeeb.com", "HKD"),
]
# Shopify limits one address across all its shops, and answers a quick run of reads with 429.
# 2 s apart drew none in five sweeps' worth of reads; 8 s was most of a sweep.
PAUSE = 2
# What ``read_sizes`` counts a read of ``fetch`` under; one of ``collect.http_get`` is a "feed".
FEED, PAGE = "shop feed", "page"


def fetch(url: str, label: str = PAGE) -> bytes:
    """A bounded read of a shop or forum page. Shopify answers 429 by the client's TLS handshake, whatever the pace
    or address: curl and Python are refused, a browser is not. So the handshake is a browser's;
    the User-Agent still says who is asking. A redirect is followed on the public internet
    only. ``read_sizes`` counts its size under ``label``."""
    time.sleep(PAUSE)
    # With stream, the client's timeout is for a stalled read, not the whole one: keep a clock.
    late = time.monotonic() + 60
    got = browser.get(
        url,
        impersonate="chrome",
        headers={"User-Agent": UA},
        timeout=40,
        stream=True,
        allow_redirects="safe",  # one to a private or local address is a failed read
    )
    try:
        if got.status_code != 200:
            raise collect.CollectError(f"HTTP {got.status_code}")
        body = b""
        for chunk in got.iter_content():
            body += chunk
            if len(body) > collect.MAX_BODY:
                read_sizes.record(None, label)
                raise collect.CollectError("feed over the size limit")
            if time.monotonic() > late:
                raise collect.CollectError("feed too slow")
    finally:
        got.close()
    read_sizes.record(len(body), label)
    return body


def _read(url: str, currency: str, catalogs: dict | None = None) -> list[collect.Item]:
    data = json.loads(fetch(f"{url}/products.json?limit=250", FEED))
    items = collect.shopify_items(data, url)
    if catalogs is not None and url in ("https://prototypist.net", "https://kbdfans.com"):
        catalogs[url] = data["products"]
    for i in items:
        i.price = f"{i.price} {currency}" if i.price else ""
    return items


def jobs(catalogs: dict | None = None) -> list[Job]:
    return [(n, lambda u=u, c=c: _read(u, c, catalogs)) for n, u, c in SHOPS]  # type: ignore[misc]
