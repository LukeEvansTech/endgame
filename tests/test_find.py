"""The search boxes, on the pages and the phone. Every name and shop is invented."""

from html import unescape

import pytest
from endgame import collection, groupbuys
from fieldkit import api
from test_app import TODAY, buy
from test_phone import phone  # noqa: F401  pylint: disable=unused-import


@pytest.mark.parametrize(
    "q, ids",
    [
        ("  ", ["K2", "K1", "K3", "K4"]),
        ("BOARD navy", ["K1"]),
        ("sk-1001", ["K1"]),
        ("keycaps example", ["K2"]),
        ("q1 2027", ["K2"]),
        ("refunded", ["K4"]),
        ("navy switches", []),
        ("400", []),  # a price is not searched
    ],
)
def test_every_typed_word_is_somewhere_in_the_piece(phone, q, ids):  # noqa: F811
    client, _ = phone
    found = client.get("/api/v1/collection", params={"q": q}).json()
    assert [i["id"] for i in found["items"]] == ids
    assert client.get("/api/v1/shelf", params={"q": q}).json()["pieces"] == len(ids)
    page = client.get("/collection", params={"q": q}).text
    assert page.count('id="piece-') == len(ids) and 'id="results"' in page


def test_a_match_past_the_first_page_is_found_without_its_accents(phone):  # noqa: F811
    client, db = phone
    many = [{"id": f"B{n}", "item": f"Board {n}", "state": "received"} for n in range(60)]
    many.append({"id": "Z1", "item": "Zoë keycaps", "state": "received"})
    collection.replace(db, many)
    first = client.get("/api/v1/collection").json()
    assert first["total"] > api.PER_PAGE and "Z1" not in [i["id"] for i in first["items"]]
    assert [i["id"] for i in client.get("/api/v1/collection?q=ZOE").json()["items"]] == ["Z1"]
    nothing = unescape(client.get("/collection?q=+nowhere+").text)
    assert "Nothing matches “nowhere”" in nothing and 'id="results"' in nothing


def test_the_lists_that_are_all_on_the_page_carry_their_words(phone):  # noqa: F811
    client, db = phone
    orders = client.get("/orders").text
    assert 'data-find="orders"' in orders and "#77 group buy: in production Q1 2027" in orders
    new = client.get("/new").text
    assert 'data-find="picks rest"' in new
    assert 'data-q="GMK Invented R2 Sample Keys a GMK set"' in new
    assert "data-find" not in client.get("/buys").text  # no group buys to search
    groupbuys.store(db, [buy("a", "GMK Soon", 2)], TODAY.isoformat())
    buys = client.get("/buys").text
    assert 'data-find="buys"' in buys
    assert 'data-q="GMK Soon Keycaps Someone Near Shop Far Shop ' in buys
