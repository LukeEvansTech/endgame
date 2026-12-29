"""Keyboard calendars. Vendor windows outrank community reports, including closed sales."""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import time
from typing import Callable
from urllib.parse import urlsplit

from fieldkit import collect

from . import sources

PT = "Prototypist calendar"
KB = "KBDfans calendar"
UNI = "UniKeys"
DIV = "Divinikey"
SHOPS = {
    PT: ("https://prototypist.net", "United Kingdom"),
    KB: ("https://kbdfans.com", "China"),
    UNI: ("https://unikeyboards.com", "China"),
    DIV: ("https://divinikey.com", "United States"),
}
UPDATES = "https://kbdfans.com/apps/kbd-notify/product-updates"
ATLAS = "https://keyatlas.io/projects?category=KEYBOARDS"
KEEB = "https://keebtracker.org/group-buys"
GEEK = "https://geekhack.org/index.php?"
MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
DATE = rf"({MONTH})\s+(\d{{1,2}})(?:st|[nr]d|th)?(?:\s*,?\s*(20\d\d))?"
WINDOW = re.compile(rf"{DATE}\s*(?:[-–—]|to)\s*{DATE}", re.I)
PAGE = 250  # products in one page of a shop's feed, the most Shopify gives
PAGES, SECONDS = 10, 120  # the most one shop's read may take; KBDfans fills two pages


class Cut(list):
    """The rows of a read that is not whole. What it lacks may still be listed: it retires nothing."""


def plain(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def day(month: str, number: str, year: str) -> str:
    return dt.datetime.strptime(f"{month[:3]} {number} {year}", "%b %d %Y").date().isoformat()


def window(text: str) -> tuple[str, str]:
    """A sales window, never the delivery estimate that follows it."""
    match = WINDOW.search(text)
    if not match or not match[6]:
        return "", ""
    m, d, y, last, n, year = match.groups()
    end = day(last, n, year)
    start = day(m, d, y or year)
    if not y and start > end:
        start = day(m, d, str(int(year) - 1))
    if start > end:
        raise ValueError("inverted sales window")
    return start, end


def identity(name: str) -> str:
    """Keep round and edition qualifiers. Strip shop labels and known maker prefixes."""
    name = re.sub(
        r"\b(?:keyboard(?: kit)?|diy kit|group buy|coming soon|interest check)\b", "", name.lower()
    )
    name = re.sub(
        r"^(?:mm(?: studio)?|kbdfans|rien|russ\.works|geon x nuxroskb)\s+", "", name.strip()
    )
    return re.sub(r"[^\w]+|_", "", name.replace("x gmk ", "x "))


def web(url: str) -> str:
    return url if url.startswith(("https://", "http://")) else ""


def entry(
    name: str,
    url: str,
    dates: tuple[str, str],
    today: str,
    *,
    image: str = "",
    shop: str = "",
    interest: bool = False,
) -> dict:
    start, end = dates
    if not identity(name) or (start and end and start > end):
        raise ValueError("invalid keyboard listing")
    vendors = []
    if shop:
        vendors.append(
            {"name": shop.removesuffix(" calendar"), "region": SHOPS[shop][1], "url": web(url)}
        )
    return {
        "key": identity(name),
        "name": name[:200],
        "designer": "",
        "launch": start,
        "ends": end,
        "url": web(url),
        "image": web(image),
        "vendors": vendors,
        "notes": "",
        "interest": interest,
        "live": not end or end >= today,
    }


def product_dates(shop: str, product: dict, url: str) -> tuple[str, str]:
    if shop == PT:
        text = plain(sources.fetch(url).decode())
        dates = re.findall(r"Group Buy (?:start|end) date:\s*" + DATE, text, re.I)
        if len(dates) >= 2:
            return day(*dates[0]), day(*dates[1])
        return "", ""
    if shop == UNI:
        text = plain(sources.fetch(url).decode())
        if "Group Buy dates" not in text:
            raise ValueError("missing UniKeys sales section")
        return window(text.partition("Group Buy dates")[2][:110])
    text = plain(product.get("body_html") or "")
    if shop == DIV:
        match = re.search(r"group\s*buy period:\s*(.{1,90})", text, re.I)
        return window(match[1]) if match else ("", "")
    # Some kits put the date in a countdown without a "GB date" label.
    return window(text)


def catalog(base: str, first: list[dict] | None, since: str) -> tuple[list[dict], bool]:
    """A shop's products, newest first as its feed gives them, up to the page that goes past the
    day ``since``, and whether the read may lack some of them. A page that fails raises. Each page
    is asked for one product shorter than the last, so it starts inside the one before: when it
    does not, products were withdrawn in between and others moved up past the read."""
    late = time.monotonic() + SECONDS
    products: list[dict] = []
    for number in range(1, PAGES + 1):
        size = PAGE + 1 - number
        if number > 1 and time.monotonic() > late:
            return products, True
        if number == 1 and first is not None:  # the shop's own read has it already
            page = first
        else:
            url = f"{base}/products.json?limit={size}" + (f"&page={number}" if number > 1 else "")
            page = json.loads(sources.fetch(url, sources.FEED))["products"]
        known = {p["id"] for p in products}
        products += [p for p in page if p["id"] not in known]
        if number > 1 and (not page or page[0]["id"] not in known):
            return products, True
        if len(page) < size or page[-1]["published_at"][:10] < since:
            return products, False
    return products, True


def vendor(shop: str, today: str, catalogs: dict) -> list[dict]:
    base = SHOPS[shop][0]
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=100)).isoformat()
    products, cut = catalog(
        base,
        catalogs[base] if shop in (KB, PT) else None,
        "" if shop == KB else cutoff,  # KBDfans tags what is live, whatever its age
    )
    if not products:
        raise ValueError("missing products")
    out = []
    for p in products:
        title, tags = p["title"], p["tags"]
        if not re.search("keyboard|DIY kit", p["product_type"], re.I) or re.search(
            r"addon|add-on|accessor|weight|wrist|plate|case|keycap|extra|switch|pcb|cable",
            title,
            re.I,
        ):
            continue
        if not re.search(
            "group buy|coming soon|interest check|GB Preorder", " ".join([title, *tags]), re.I
        ):
            continue
        if shop != KB and p["published_at"][:10] < cutoff:
            continue
        if shop == KB and not {"Live", "coming soon", "Interest Check"}.intersection(tags):
            continue
        if shop == PT and not {"Live GB", "Closed GB", "Coming Soon"}.intersection(tags):
            continue
        if not re.fullmatch(r"[\w-]+", p["handle"]):
            continue
        url = base + "/products/" + p["handle"]
        name = " ".join(
            re.sub(
                r"\b(?:keyboard(?: kit)?|diy kit|group buy|coming soon)\b", "", title, flags=re.I
            )
            .strip(" ()-–—")
            .split()
        )
        pic = (p.get("images") or [{}])[0].get("src", "")
        if "Closed GB" in tags:
            out.append(entry(name, url, ("", ""), today, shop=shop) | {"live": False})
            continue
        interest = "Interest Check" in tags
        dates = ("", "") if interest else product_dates(shop, p, url)
        if not interest and not dates[1]:
            if shop == PT and "Live GB" in tags:
                raise ValueError("missing live group buy dates")
            continue
        out.append(entry(name, url, dates, today, image=pic, shop=shop, interest=interest))
    return Cut(out) if cut else out


def updates(today: str) -> list[dict]:
    cards = re.findall(r"<span>KEYBOARDS</span>(.*?)</summary>", collect.http_get(UPDATES), re.S)
    if not cards:
        raise ValueError("missing keyboard updates")
    out = []
    for card in cards:
        title = re.search(r"<h3>(.*?)</h3>", card)
        text = plain(card)
        if not title or "Suspended" in text:
            continue
        dates = window(text.partition("Group Buy Date:")[2])
        if dates[1] or text.startswith("Interest Check"):
            out.append(entry(plain(title[1]), UPDATES, dates, today, interest=not dates[1]))
    return out


def geek(today: str, checks: bool = True) -> list[dict]:
    """Recent IC and group buy topics. A reply to an old sale is not evidence of an open order book."""
    board = "132" if checks else "70"
    page = sources.fetch(GEEK + f"board={board}.0").decode("cp1252", errors="replace")
    topics = re.findall(r'<span id="msg_\d+"><a href="[^"]*?topic=(\d+)\.0">(.+?)</a>', page)
    if not topics:
        raise ValueError("missing Geekhack topics")
    out = []
    for topic, title in topics:
        text = plain(title)
        prefix = "IC" if checks else "GB"
        if not re.match(rf"^[【\[]{prefix}[】\]]", text, re.I) or re.search(
            r"\b(?:GMK|KKB|DCS|SA|MW|MTNU|DSA|keycaps?|keyset|deskmat|wrist|cable|PCB|switches)\b",
            text,
            re.I,
        ):
            continue
        if not re.search(
            r"\d{2}%|\b(?:keyboard|TKL|WKL|ortho|fullsize)\b|\b(?:40|60|65|75|80|98|103)$",
            text,
            re.I,
        ):
            continue
        name = re.split(r"\s*[|–—]|\s+-\s+", text[4:])[0].strip()
        dates = window(text)
        if (
            name
            and (checks or dates[1])
            and not re.search(r"closed|cancel+ed|completed", text, re.I)
        ):
            out.append(
                entry(name, GEEK + "topic=" + topic + ".0", dates, today, interest=not dates[1])
            )
    return out


def atlas(today: str) -> list[dict]:
    page = collect.http_get(ATLAS)
    for chunk in re.findall(r'self\.__next_f\.push\(\[1,(".*?")\]\)</script>', page, re.S):
        if "initialProjects" in chunk:
            projects = json.JSONDecoder().raw_decode(
                json.loads(chunk).split('"initialProjects":', 1)[1]
            )[0]
            break
    else:
        raise ValueError("missing KeyAtlas projects")
    if not projects or not any(p["category"] == "KEYBOARDS" for p in projects):
        raise ValueError("empty KeyAtlas list")
    out = []
    for p in projects:
        if p["category"] != "KEYBOARDS" or p["status"] not in ("INTEREST_CHECK", "GROUP_BUY"):
            continue
        start, end = [(p[k] or "").removeprefix("$D")[:10] for k in ("gbStartDate", "gbEndDate")]
        for date in (start, end):
            if date:
                dt.date.fromisoformat(date)
        if end and end < today:  # archived entries sometimes have inverted dates
            continue
        if end or start > today or p["status"] == "INTEREST_CHECK":
            out.append(
                entry(
                    p["title"].split("|")[0].strip(),
                    "https://keyatlas.io/projects/" + p["slug"],
                    (start, end),
                    today,
                    image=p.get("heroImage") or "",
                    interest=not (end or start),
                )
            )
    return out


def keeb(today: str) -> list[dict]:
    page = collect.http_get(KEEB)
    rows = json.JSONDecoder().raw_decode(page.split("const GBS =", 1)[1].lstrip())[0]
    if not rows:
        raise ValueError("empty KeebTracker list")
    out = []
    for row in rows:
        check = row["phase"] == "IC"
        date = re.fullmatch(DATE, row["closeDate"] or "", re.I)
        if check or (row["phase"] == "GB Live" and date and date[3]):
            end = day(*date.groups()) if date and date[3] and not check else ""
            out.append(
                entry(row["name"], row["vendorUrl"] or KEEB, ("", end), today, interest=check)
            )
    return out


def readers(catalogs: dict) -> dict[str, Callable[[str], list[dict]]]:
    return {
        PT: lambda today: vendor(PT, today, catalogs),
        KB: lambda today: vendor(KB, today, catalogs),
        "KBDfans updates": updates,
        DIV: lambda today: vendor(DIV, today, catalogs),
        UNI: lambda today: vendor(UNI, today, catalogs),
        "Geekhack": geek,
        "Geekhack sales": lambda today: geek(today, False),
        "KeyAtlas": atlas,
        "KeebTracker": keeb,
    }


def aliases(row: dict) -> list[str]:
    keys = ["name:" + identity(row["name"])]
    for v in row["vendors"]:
        try:
            url = urlsplit(v["url"])
        except ValueError:
            continue
        if url.netloc and "/products/" in url.path:
            keys.append("shop:" + url.netloc + url.path.rstrip("/"))
    return keys


def merge(previous: list[dict], feeds: dict[str, list[dict]], fresh: set[str]) -> list[dict]:
    """Join the same board by product link or normalized name, keeping its original vote ID.
    A tracker can bridge two different names by listing both shops."""
    known = {a: r["key"] for r in previous for a in aliases(r)}
    groups: dict[str, list[tuple[str, dict]]] = {}
    links: dict[str, str] = {}
    for source, rows in feeds.items():
        for row in rows:
            names = aliases(row)
            # Historical aliases keep a vote attached when one shop disappears.
            names += ["known:" + known[a] for a in names if a in known]
            matches = {links[n] for n in names if n in links}
            key = min(matches) if matches else names[0]
            for other in matches - {key}:
                groups.setdefault(key, []).extend(groups.pop(other))
                links.update({a: key for a, k in links.items() if k == other})
            links.update(dict.fromkeys(names, key))
            groups.setdefault(key, []).append((source, row))
    out = []
    for group in groups.values():
        # Prefer a dated sale to an interest check. Direct shop status beats a tracker.
        group.sort(
            key=lambda pair: (
                bool(pair[1].get("interest")),
                pair[0] != PT,
                pair[0] not in (*SHOPS, "KBDfans updates"),
                not pair[1]["ends"],
            )
        )
        owner, best = group[0]
        rows = [r for _, r in group]
        key = next((known[a] for r in rows for a in aliases(r) if a in known), best["key"])
        shops: dict[str, dict] = {}
        for r in rows:
            for v in r["vendors"]:
                if r["live"] and v["url"]:
                    shops.setdefault(v["name"].casefold(), v)
        out.append(
            best
            | {
                "key": key,
                "url": (
                    next((v["url"] for v in shops.values()), best["url"])
                    if best["url"] == UPDATES
                    else best["url"]
                ),
                "vendors": list(shops.values()),
                "image": next((r["image"] for r in rows if r["image"]), ""),
                "fresh": owner in fresh and not best.get("kept"),
                "baseline": best.get("baseline", False),
            }
        )
    return out
