"""The shops this app reads. Every one has a Shopify product feed, so no page is rendered.
Shops behind a bot check are not listed: they are not worked around."""

from __future__ import annotations

import time
from typing import Callable

from collectorkit import collect, images

# Say who is asking; a shop that refuses this client is not read at all.
UA = "keyboards/1 (+https://github.com/LukeEvansTech/keyboards)"
collect.UA = UA
images.UA = UA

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
PAUSE = 8


def _read(url: str, currency: str) -> list[collect.Item]:
    time.sleep(PAUSE)
    items = collect.shopify(url)
    for i in items:
        i.price = f"{i.price} {currency}" if i.price else ""
    return items


def jobs() -> list[Job]:
    return [(n, lambda u=u, c=c: _read(u, c)) for n, u, c in SHOPS]  # type: ignore[misc]
