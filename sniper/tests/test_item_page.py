"""20.12: details/sidebar = 403 (code 106) - szczegóły ze strony HTML oferty. Atrapa: przycięta, zanonimizowana strona
aktywnej oferty od użytkownika (fixture_item_page.html, struktura Next.js jak w oryginale 1,7 MB).
Uruchom: python -m pytest sniper/tests"""
import asyncio
from pathlib import Path

import httpx

from sniper.config import ScoutConfig, SmtpConfig
from sniper.extractor import build_offer, inactive_reason, parse_item_head, parse_item_page
from sniper.notifier import EmailNotifier
from sniper.scout import Scout
from sniper.session import VintedSession

PAGE = (Path(__file__).parent / "fixture_item_page.html").read_text(encoding="utf-8")
ITEM_ID = 11272263723


def test_parse_item_page_like_sidebar():
    sidebar = parse_item_page(PAGE, ITEM_ID)
    assert sidebar["title"].startswith("LaptopLenovo Yoga 300") and sidebar["is_closed"] is False
    assert inactive_reason(sidebar) is None
    offer = build_offer(ITEM_ID, sidebar, None)
    assert offer.price == 400 and offer.currency == "PLN" and offer.brand == "Lenovo"
    assert offer.condition == "Bardzo dobry" and "Pentium N3700" in offer.description
    assert len(offer.photo_urls) == 2 and offer.photo_urls[0].startswith("https://images1.vinted.net/")
    assert offer.seller.feedback_count == 251 and offer.seller.stars == 4.9
    assert offer.attributes.get("status") == "Bardzo dobry"


def test_parse_item_page_status_and_missing_data():
    reserved = PAGE.replace('\\"is_reserved\\":false', '\\"is_reserved\\":true')
    assert inactive_reason(parse_item_page(reserved, ITEM_ID)) == "reserved"
    closed = PAGE.replace('\\"is_closed\\":false', '\\"is_closed\\":true')
    assert inactive_reason(parse_item_page(closed, ITEM_ID)) == "closed"
    assert parse_item_page("<html><title>Just a moment...</title></html>", ITEM_ID) is None
    assert parse_item_page("", ITEM_ID) is None
    # Bez pluginu description - opis z JSON-LD
    no_desc = PAGE.replace('\\"name\\":\\"description\\"', '\\"name\\":\\"descr_x\\"')
    assert build_offer(ITEM_ID, parse_item_page(no_desc, ITEM_ID), None).description == "opis z ld+json"


def _run(handler, items):
    async def scenario():
        session = VintedSession()
        session.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=session.client.headers)
        session._last_refresh = session.clock()
        scout = Scout(ScoutConfig(category="3580", catalogs="", price_floor=0, details_source="page"), session,
                      EmailNotifier(SmtpConfig()))
        emitted = []
        scout.emit = emitted.append
        for item in items:
            await scout.inspect(item, None, "laptop")
        await session.close()
        return emitted, scout._skipped, scout._stats
    return asyncio.run(scenario())


def test_scout_reads_details_from_item_page():
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers.get("accept", ""), request.headers.get("sec-fetch-mode")))
        if request.url.path == f"/items/{ITEM_ID}-laptop":
            return httpx.Response(200, text=PAGE, headers={"content-type": "text/html; charset=utf-8"})
        if request.url.path == "/items/2-usunieta":
            return httpx.Response(404, text="<html><title>Nie ma</title></html>")
        return httpx.Response(200, text="<html><title>Just a moment...</title></html>")

    item = {"id": ITEM_ID, "title": "Lenovo Yoga", "url": f"https://www.vinted.pl/items/{ITEM_ID}-laptop",
            "price": {"amount": "400", "currency_code": "PLN"},
            "item_box": {"first_line": "Lenovo Yoga 300", "second_line": "Bardzo dobry"}}
    emitted, skipped, stats = _run(handler, [
        item,
        dict(item, id=2, url="https://www.vinted.pl/items/2-usunieta"),        # 404 = usunięta → pomijana
        dict(item, id=3, url="https://www.vinted.pl/items/3-blokada"),         # strona bez danych → z katalogu
    ])
    assert all("sidebar" not in path for path, _, _ in seen)                   # dawne API już nie pytane
    assert seen[0][1].startswith("text/html") and seen[0][2] == "navigate"
    assert [o.id for o in emitted] == [ITEM_ID, 3]
    assert "Pentium N3700" in emitted[0].description and emitted[0].category == "laptop"
    assert "Brak opisu" in emitted[1].description and "Model wg Vinted: Lenovo Yoga 300" in emitted[1].description
    assert skipped.get("błąd detali") == 1 and stats.get("no_details") == 1


def test_parse_item_head_description_only():
    head = parse_item_head(PAGE[:PAGE.find("</head>") + 7])
    assert head["title"].startswith("LaptopLenovo Yoga 300")
    desc = head["plugins"][0]["data"]["description"]
    assert desc.startswith("Specyfikacja:") and "Pentium N3700" in desc and "& dysk 465 GB" in desc
    assert parse_item_head("<html><head><title>Just a moment...</title></head>") is None


def test_head_mode_reads_only_page_head_and_takes_rest_from_catalog():
    """Domyślny tryb "head": strona czytana do </head> (reszta nie trafia do programu), opis z meta description,
    cena / stan / zdjęcia / marka z katalogu."""
    assert ScoutConfig().details_source == "head"
    tail_marker = "SPRZEDAWCA-ZA-HEAD"

    def handler(request):
        return httpx.Response(200, text=PAGE + tail_marker, headers={"content-type": "text/html"})

    async def scenario():
        session = VintedSession()
        session.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=session.client.headers)
        page = await session.get_page(f"https://www.vinted.pl/items/{ITEM_ID}", stop_at=b"</head>")
        sent = []
        session.client.event_hooks["request"] = [lambda r: _record(sent, r)]
        scout = Scout(ScoutConfig(category="3580", catalogs="", price_floor=0), session, EmailNotifier(SmtpConfig()))
        emitted = []
        scout.emit = emitted.append
        item = {"id": ITEM_ID, "title": "Lenovo Yoga", "url": f"https://www.vinted.pl/items/{ITEM_ID}-laptop",
                "brand_title": "Lenovo", "price": {"amount": "400", "currency_code": "PLN"},
                "photos": [{"url": "https://images1.vinted.net/t/a/f800/1.webp"}],
                "item_box": {"first_line": "Lenovo Yoga 300", "second_line": "Bardzo dobry"}}
        await scout.inspect(item, None, "laptop")
        await session.close()
        return page, emitted, sent

    page, emitted, sent = asyncio.run(scenario())
    assert page.endswith("</head>") and tail_marker not in page
    assert sent and all(h.get("platform") is None and h.get("sec-fetch-mode") == "navigate" for h in sent)
    offer = emitted[0]
    assert offer.title.startswith("LaptopLenovo Yoga 300") and "Pentium N3700" in offer.description
    assert offer.price == 400 and offer.condition == "Bardzo dobry" and offer.brand == "Lenovo"
    assert offer.photo_urls == ["https://images1.vinted.net/t/a/f800/1.webp"]


async def _record(sent, request):
    sent.append(request.headers)
