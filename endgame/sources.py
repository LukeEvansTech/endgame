"""The shops this app reads. Every one publishes an Atom feed of its newest products, so no
page is rendered. Shops behind a bot check are not listed: they are not worked around.
"""

from __future__ import annotations

import re
import time
from typing import Callable
from xml.etree import ElementTree  # nosec B405: no external entities are resolved

from fieldkit import collect, net

# Say who is asking; a shop that refuses this client is not read at all.
UA = "endgame/1 (+https://github.com/LukeEvansTech/endgame)"
net.set_agent(UA)

Job = tuple[str, Callable[[], list[collect.Item]]]

# Name and shop address.
SHOPS = [
    ("Prototypist", "https://prototypist.net"),
    ("Mechboards", "https://mechboards.co.uk"),
    ("KBDfans", "https://kbdfans.com"),
    ("Keycult", "https://keycult.com"),
    ("NovelKeys", "https://novelkeys.com"),
    ("CannonKeys", "https://cannonkeys.com"),
    ("Mode Designs", "https://modedesigns.com"),
    ("Qwertykeys", "https://www.qwertykeys.com"),
    ("Omnitype", "https://omnitype.com"),
    ("KeebMonkey", "https://www.keebmonkey.com"),
    ("RAMA WORKS", "https://ramaworks.store"),
    ("Zeal PC", "https://zealpc.net"),
    ("Graystudio", "https://graystudio.club"),
    ("TypeMachina", "https://typemachina.com"),
    ("CandyKeys", "https://candykeys.com"),
    ("Oblotzky Industries", "https://oblotzky.industries"),
    ("EzKeeb", "https://www.ezkeeb.com"),
]
# Shopify limits one address across all its shops, and answers a quick run of reads with 429.
PAUSE = 8
ATOM = "{http://www.w3.org/2005/Atom}"
SHOP = "{http://jadedpixel.com/-/spec/shopify}"


def parse(text: str) -> list[collect.Item]:
    """The products in one shop's Atom feed. Raises ValueError when it is not a feed."""
    try:
        feed = ElementTree.fromstring(text)  # nosec B314: no external entities are resolved
    except ElementTree.ParseError as err:
        raise ValueError("not a feed") from err
    if feed.tag != ATOM + "feed":
        raise ValueError("not a feed")
    out = []
    for e in feed.iter(ATOM + "entry"):
        link = e.find(ATOM + "link")
        price = e.find(f"{SHOP}variant/{SHOP}price")
        photo = re.search(r'<img[^>]+src="([^"]+)"', e.findtext(ATOM + "summary") or "")
        kind = [k] if (k := e.findtext(SHOP + "type")) else []
        tags = [t.text for t in e.iter(SHOP + "tag") if t.text]
        item = collect.Item(
            key=(e.findtext(ATOM + "id") or "").rsplit("/", 1)[-1],
            name=(e.findtext(ATOM + "title") or "").strip(),
            url=link.get("href", "") if link is not None else "",
            image=photo.group(1) if photo else "",
            tags=(kind + tags)[:8],
        )
        if price is not None and price.text:
            item.price = f"{price.text} {price.get('currency', '')}".strip()
        if item.key and item.name:
            out.append(item)
    return out


def _read(url: str) -> list[collect.Item]:
    # shortcut: the feed is a shop's newest 25 products and has no second page, so a shop that
    # lists more than that between two sweeps loses the rest; sweep more often if that shows.
    time.sleep(PAUSE)
    return parse(collect.http_get(f"{url}/collections/all.atom"))


def jobs() -> list[Job]:
    return [(n, lambda u=u: _read(u)) for n, u in SHOPS]  # type: ignore[misc]
