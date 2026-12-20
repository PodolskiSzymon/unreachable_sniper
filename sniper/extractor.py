"""Czyste funkcje wyciągające dane z JSON-ów API Vinted (bez I/O - łatwe do testowania).

Struktury zgodne z api.docx:
  * /api/v2/items/{id}/details/sidebar  -> tytuł, cena, zdjęcia, plugins[item_status|description|user_info_header|...]
  * /api/v2/items/{id}/shipping_details -> {"shipping_details": {"price": {...}, "free_shipping": ..., ...}}
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from .config import (BASE_URL, BUYER_FEE_FIXED, BUYER_FEE_PCT, FX_TO_PLN, SHIPPING_FALLBACK_FOREIGN_PLN,
                     SHIPPING_FALLBACK_PLN, UNKNOWN_SHIPPING_PLN)


@dataclass
class Seller:
    id: int | None
    name: str | None
    country: str | None
    country_code: str | None
    feedback_count: int | None
    feedback_reputation: float | None   # 0.0 - 1.0, tak jak zwraca API
    stars: float | None                 # reputacja przeliczona na skalę 0-5
    business: bool | None


@dataclass
class Shipping:
    price: float | None
    currency: str | None
    free_shipping: bool
    pickup_only: bool
    multiple_options: bool
    discount: object = None
    price_pln: float | None = None      # wysyłka w zł (price jest w walucie sprzedawcy - currency)


@dataclass
class Offer:
    id: int
    url: str
    title: str
    price: float | None
    currency: str
    description: str
    photo_urls: list[str]
    seller: Seller
    shipping: Shipping | None
    total_price: float | None
    brand: str | None = None
    condition: str | None = None
    # Nasza kategoria (laptop, phone, tablet, console, gpu, ram, storage) - wybór wytycznych; None = guidelines.md.
    category: str | None = None
    detected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    # Pola formularza Vinted {kod: wartość} (computer_ram, computer_storage_capacity, computer_cpu_line…) - specyfikacja
    # laptopa (sniper/specs.py) jak w analizatorze.
    attributes: dict = field(default_factory=dict)

    def to_dict(self):
        """Słownik gotowy do serializacji i wysyłki do modelu AI."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        """Odwrotność to_dict() - np. oferta wczytana z logs/offers.jsonl."""
        data = dict(data)
        seller = data.get("seller") or {}
        data["seller"] = Seller(**{name: seller.get(name) for name in Seller.__dataclass_fields__})
        if data.get("shipping") is not None:
            data["shipping"] = Shipping(**data["shipping"])
        return cls(**data)


def _decimal(value):
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _money(value):
    amount = _decimal(value)
    return float(amount) if amount is not None else None


def get_plugin(sidebar, name):
    """Zwraca `data` pluginu o danej nazwie z listy plugins (albo {})."""
    for plugin in sidebar.get("plugins") or []:
        if plugin.get("name") == name:
            return plugin.get("data") or {}
    return {}


def unwrap_sidebar(payload):
    """Niektóre odpowiedzi opakowują dane w klucz 'item'."""
    return payload.get("item", payload) if isinstance(payload, dict) else {}


def closing_action(sidebar):
    """Wartość item_closing_action z pluginu item_status (None = oferta aktywna)."""
    return get_plugin(sidebar, "item_status").get("item_closing_action")


def inactive_reason(sidebar):
    """Zwraca powód odrzucenia ('sold', 'reserved', ...) albo None, gdy oferta jest aktywna."""
    status = get_plugin(sidebar, "item_status")
    action = status.get("item_closing_action")
    if action is not None:
        return str(action)            # "sold" i inne akcje zamknięcia
    if status.get("is_closed") or sidebar.get("is_closed"):
        return "closed"
    if status.get("is_reserved") or sidebar.get("is_reserved"):
        return "reserved"
    if status.get("is_hidden") or sidebar.get("is_hidden"):
        return "hidden"
    if status.get("is_draft"):
        return "draft"
    return None


def extract_photo_urls(sidebar, catalog_item=None):
    """Czysta lista full_size_url (kolejność jak w ogłoszeniu, bez duplikatów)."""
    photos = sidebar.get("photos") or (catalog_item or {}).get("photos") or []
    if not photos and catalog_item and catalog_item.get("photo"):
        photos = [catalog_item["photo"]]
    photos = sorted(photos, key=lambda p: p.get("image_no") or 0)
    urls = []
    for photo in photos:
        url = photo.get("full_size_url") or photo.get("url")
        if url and url not in urls:
            urls.append(url)
    return urls


def extract_shipping(payload):
    if not payload:
        return None
    details = payload.get("shipping_details") or {}
    if not details:
        return None
    price = details.get("price") or {}
    free = bool(details.get("free_shipping"))
    amount = _money(price.get("amount"))
    amount = 0.0 if free and amount is None else amount
    currency = price.get("currency_code")
    return Shipping(
        price=amount,
        currency=currency,
        free_shipping=free,
        pickup_only=bool(details.get("pickup_only")),
        multiple_options=bool(details.get("multiple_shipping_options_available")),
        discount=details.get("discount"),
        price_pln=shipping_pln(amount, currency),
    )


def shipping_pln(amount, currency):
    """Wysyłka w zł: kwota w walucie sprzedawcy × kurs (FX_TO_PLN); waluta nieznana → UNKNOWN_SHIPPING_PLN."""
    if amount is None:
        return None
    code = (currency or "PLN").upper()
    if code in FX_TO_PLN:
        return round(amount * FX_TO_PLN[code], 2)
    return UNKNOWN_SHIPPING_PLN


def extract_seller(sidebar, catalog_item=None, user_profile=None):
    header = get_plugin(sidebar, "user_info_header")
    cat_user = (catalog_item or {}).get("user") or {}
    profile = (user_profile or {}).get("user", user_profile or {})

    reputation = header.get("feedback_reputation", profile.get("feedback_reputation"))
    reputation = float(reputation) if reputation is not None else None

    return Seller(
        id=header.get("seller_id") or sidebar.get("seller_id") or cat_user.get("id") or profile.get("id"),
        name=header.get("name") or cat_user.get("login") or profile.get("login"),
        country=cat_user.get("country_title") or profile.get("country_title") or profile.get("country_title_local"),
        country_code=cat_user.get("country_iso_code") or cat_user.get("country_code")
        or profile.get("country_iso_code") or profile.get("country_code"),
        feedback_count=header.get("feedback_count", profile.get("feedback_count")),
        feedback_reputation=reputation,
        stars=round(reputation * 5, 2) if reputation is not None else None,
        business=header.get("business", sidebar.get("business")),
    )


# Kraj sprzedawcy z waluty wysyłki (shipping_details): katalog i sidebar nie podają kraju (27.10: 50/50 ocen bez
# country_code, więc premia „Polska +1” nigdy nie działała), a wysyłka jest w walucie sprzedawcy - w 50 ofertach
# z 26.10 waluta PLN = opis po polsku 20/20. EUR to wiele krajów → bez zgadywania.
COUNTRY_OF_SHIPPING_CURRENCY = {"PLN": ("PL", "Polska"), "HUF": ("HU", "Węgry"), "RON": ("RO", "Rumunia"),
                                "CZK": ("CZ", "Czechy"), "SEK": ("SE", "Szwecja"), "DKK": ("DK", "Dania")}


def fill_country_from_shipping(seller, shipping):
    """Uzupełnia kraj sprzedawcy z waluty wysyłki, gdy API go nie podało (podany zostaje)."""
    if seller is None or seller.country_code or shipping is None:
        return seller
    found = COUNTRY_OF_SHIPPING_CURRENCY.get((shipping.currency or "").upper())
    if found:
        seller.country_code = found[0]
        seller.country = seller.country or f"{found[1]} (wg waluty wysyłki)"
    return seller


def _find_key(data, keys, depth=0):
    """Pierwsza wartość pod jednym z kluczy `keys` w zagnieżdżonym JSON-ie (dict / list), najwyżej 4 poziomy."""
    if depth > 4:
        return None
    if isinstance(data, dict):
        for key in keys:
            if data.get(key) not in (None, "", {}):
                return data[key]
        children = data.values()
    elif isinstance(data, list):
        children = data
    else:
        return None
    for child in children:
        if isinstance(child, (dict, list)):
            found = _find_key(child, keys, depth + 1)
            if found is not None:
                return found
    return None


def seller_currency(catalog_item):
    """Waluta sprzedawcy z pozycji katalogu (20.12: `price.pricing.seller_order_price` w RON / SEK u sprzedawców
    z Rumunii / Szwecji; cena `price` jest już przeliczona na zł). None = brak danych (nie zgadujemy)."""
    found = _find_key((catalog_item or {}).get("price"), ("seller_order_price", "seller_original_asking_price"))
    if isinstance(found, dict):
        code = found.get("currency_code") or found.get("currency")
        return str(code).upper() if code else None
    return None


def is_foreign_seller(catalog_item):
    """True, gdy waluta sprzedawcy jest znana i ≠ PLN (sprzedawca z zagranicy w polskim katalogu)."""
    code = seller_currency(catalog_item)
    return code is not None and code != "PLN"


def catalog_model(catalog_item):
    """Model z kafelka katalogu (`item_box.first_line`, np. „DELL Precision 3561”) - przy braku szczegółów jedyne
    pewne źródło modelu poza tytułem. None, gdy brak albo to sama marka."""
    box = (catalog_item or {}).get("item_box") or {}
    line = str(box.get("first_line") or "").strip()
    brand = str((catalog_item or {}).get("brand_title") or "").strip()
    if not line or line.lower() == brand.lower():
        return None
    return line


def catalog_condition(catalog_item):
    """Stan z katalogu: `status`, a gdy go nie ma - `item_box.second_line` (np. „Bardzo dobry”)."""
    item = catalog_item or {}
    return item.get("status") or ((item.get("item_box") or {}).get("second_line") or None)


def item_url(item_id, catalog_item=None):
    url = (catalog_item or {}).get("url")
    if url:
        return url if url.startswith("http") else BASE_URL + url
    return f"{BASE_URL}/items/{item_id}"


def _attribute(sidebar, code):
    for attr in get_plugin(sidebar, "attributes").get("attributes") or []:
        if attr.get("code") == code:
            return (attr.get("data") or {}).get("value")
    return None


def extract_attributes(sidebar):
    """{kod: wartość} ze wszystkich pól formularza (plugin attributes) - jak analizator (details.attributes_json)."""
    out = {}
    for attr in get_plugin(sidebar, "attributes").get("attributes") or []:
        value = (attr.get("data") or {}).get("value")
        if attr.get("code") and value not in (None, ""):
            out[str(attr["code"])] = str(value)
    return out


def build_offer(item_id, sidebar, shipping_payload=None, catalog_item=None, user_profile=None):
    """Skleja Offer z odpowiedzi sidebar + shipping_details (+ opcjonalnie pozycji katalogu i profilu)."""
    catalog_item = catalog_item or {}
    price_obj = sidebar.get("price") or catalog_item.get("price") or {}
    if not isinstance(price_obj, dict):  # starsze odpowiedzi katalogu: "price": "69.99"
        price_obj = {"amount": price_obj, "currency_code": catalog_item.get("currency")}
    price = _decimal(price_obj.get("amount"))
    currency = price_obj.get("currency_code") or sidebar.get("currency") or "PLN"

    shipping = extract_shipping(shipping_payload)
    total = None
    ship = shipping and (shipping.price_pln if shipping.price_pln is not None else shipping.price)
    if price is not None and ship is not None:
        total = float(price + Decimal(str(ship)))
    elif price is not None and shipping is None and SHIPPING_FALLBACK_PLN:
        # Wysyłka nieznana (shipping_details nie przyszło) - szacunek, żeby zysk nie był zawyżony; shipping zostaje
        # None, więc evaluator.cap_without_shipping doda ostrzeżenie do alertu. Sprzedawca z zagranicy - wyższy.
        total = float(price) + assumed_shipping(catalog_item)

    brand = (sidebar.get("brand_dto") or {}).get("title") or catalog_item.get("brand_title")
    seller = extract_seller(sidebar, catalog_item, user_profile)
    if shipping is None and seller is not None and not seller.country_code:
        # Bez wysyłki kraj z waluty sprzedawcy w katalogu (ta sama tabela co waluta wysyłki).
        found = COUNTRY_OF_SHIPPING_CURRENCY.get(seller_currency(catalog_item) or "")
        if found:
            seller.country_code = found[0]
            seller.country = seller.country or f"{found[1]} (wg waluty sprzedawcy)"

    return Offer(
        id=int(item_id),
        url=item_url(item_id, catalog_item),
        title=sidebar.get("title") or catalog_item.get("title") or "",
        price=float(price) if price is not None else None,
        currency=currency,
        description=get_plugin(sidebar, "description").get("description") or "",
        photo_urls=extract_photo_urls(sidebar, catalog_item),
        seller=fill_country_from_shipping(seller, shipping),
        shipping=shipping,
        total_price=total,
        brand=brand,
        condition=_attribute(sidebar, "status") or catalog_condition(catalog_item),
        attributes=extract_attributes(sidebar),
    )


def assumed_shipping(catalog_item=None):
    """Szacunek wysyłki, gdy Vinted jej nie podaje: krajowa SNIPER_SHIPPING_FALLBACK_PLN, z zagranicy
    SNIPER_SHIPPING_FALLBACK_FOREIGN_PLN (nigdy mniej niż krajowa)."""
    if is_foreign_seller(catalog_item):
        return max(SHIPPING_FALLBACK_FOREIGN_PLN, SHIPPING_FALLBACK_PLN)
    return SHIPPING_FALLBACK_PLN


def buyer_fee(price):
    """Opłata Vinted dla kupującego (SNIPER_BUYER_FEE_PCT % + SNIPER_BUYER_FEE_FIXED) albo None."""
    if price is None:
        return None
    return round(price * BUYER_FEE_PCT / 100 + BUYER_FEE_FIXED, 2)


def purchase_cost(offer):
    """Ile naprawdę zapłacę: cena + wysyłka + opłata Vinted (Offer albo słownik z Offer.to_dict())."""
    get = offer.get if isinstance(offer, dict) else lambda k: getattr(offer, k, None)
    price, total = get("price"), get("total_price")
    base = total if total is not None else price
    if base is None:
        return None
    return round(base + (buyer_fee(price) or 0), 2)
