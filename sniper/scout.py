"""Zwiadowca (Scout) - nieskończona, asynchroniczna pętla skanująca katalog Vinted.

Ewolucja main_vinted.py:
  * requests -> httpx.AsyncClient za rotacyjnym proxy,
  * PostgreSQL -> deque w RAM (RecentIds),
  * zero pobierania zdjęć na dysk - tylko URL-e,
  * weryfikacja item_closing_action (sold -> ignoruj) i koszt wysyłki,
  * alert e-mail w tle (aiosmtplib).
"""
import asyncio
import json
import logging
import random
import time
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .categories import (AI_ENABLED_NAMES, CatalogSource, CatalogSpec, apply_floor, apply_weights, category_for,
                         parse_weights, schedule, wanted_specs)
from .config import (BASE_URL, CATALOG_ONLY_HEADERS, CATALOG_URL, MAIN_PROXY, SHIPPING_URL, SIDEBAR_URL, ScoutConfig,
                     get_catalog_params, proxy_poll_interval)
from .dedup import RecentIds
from .extractor import (build_offer, catalog_condition, catalog_model, inactive_reason, item_url, parse_item_head,
                        parse_item_page, seller_currency, unwrap_sidebar)
from .notifier import EmailNotifier
from .proxy_relay import PROXY_AUTH_HELP
from .session import ProxyAuthFailed, RateLimited, RefreshThrottled, SessionExpired, VintedSession

log = logging.getLogger("sniper.scout")

IDLE_RECHECK_S = 60.0         # pętla proxy bez katalogów sprawdza co tyle sekund, czy jakieś doszły (catalogs.json)


def catalog_params(cfg, spec=None, page=1):
    """Strona 1, najnowsze - parametry 1:1 z działającego zapytania do svc-catalogue (patrz config.get_catalog_params).
    spec (CatalogSpec) - katalog i zakres cen z SNIPER_CATALOGS; None = SNIPER_CATALOG / SNIPER_PRICE_FROM/TO."""
    return get_catalog_params(
        category=str(spec.catalog_id) if spec else cfg.category,
        page=page,
        order='newest_first',
        search_text=cfg.search_text,
        price_from=spec.price_from if spec else cfg.price_from,
        price_to=spec.price_to if spec else cfg.price_to,
        per_page=cfg.per_page,
    )


def min_dedup(per_page):
    """Pamięć ID = co najmniej 5 stron katalogu (i nie mniej niż 100)."""
    return max(100, 5 * per_page)


def _catalog_price(item):
    price = item.get("price")
    if isinstance(price, dict):
        return f"{price.get('amount', '?')} {price.get('currency_code', '')}".strip()
    return str(price) if price is not None else "?"


def _to_float(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def spec_key(spec):
    return (spec.catalog_id, spec.price_from, spec.price_to)


@dataclass
class Lane:
    """Pętla skanu przez jedno proxy (2026-10-30): własna sesja Vinted (ciastka, tokeny), swoje katalogi
    (SNIPER_PROXY_<N>_KATEGORIE) i tempo. Zwykle jeden skan co `interval` (katalogi po kolei wg wag); katalog, w którym
    od poprzedniego skanu przyszło więcej ofert, niż mieści strona, skanowany jest coraz częściej (krok
    SNIPER_POLL_STEP, najwyżej co `min_interval`) - pozostałe katalogi bez zmian."""
    name: str
    session: object
    interval: float               # zwykły odstęp między skanami (s)
    min_interval: float           # minimalny odstęp między dwoma skanami tego proxy (s)
    cycle: list = field(default_factory=list)      # kolejka zwykłych skanów bieżącego cyklu (categories.schedule)
    next_normal: float = 0.0      # time.monotonic() następnego zwykłego skanu
    last_request: float = float("-inf")
    last_scan: dict = field(default_factory=dict)  # katalog → kiedy ostatnio skanowany
    # katalog → {"spec": CatalogSpec, "period": odstęp jego skanów (s), "normal": zwykły odstęp, "since": ostatnia zmiana}
    fast: dict = field(default_factory=dict)
    failures: int = 0             # nieudane serie odświeżania sesji z rzędu (rosnąca przerwa tego proxy)
    alerted: bool = False         # powiadomienie o padniętym proxy już poszło (jedno na awarię)

    @property
    def label(self):
        return f"proxy {self.name}"

    def next_scan(self, now):
        """→ (kiedy, CatalogSpec przyspieszonego katalogu albo None = zwykły następny z harmonogramu)."""
        when, extra = self.next_normal, None
        for key, boost in self.fast.items():
            due = self.last_scan.get(key, float("-inf")) + boost["period"]
            if due < when:
                when, extra = due, boost["spec"]
        return max(when, self.last_request + self.min_interval, now), extra


# Opis zastępczy, gdy szczegóły oferty są niedostępne - AI wie, że nie zna opisu (stan, usterki, zawartość).
NO_DETAILS_NOTE = ("[Brak opisu: szczegóły oferty niedostępne (403). Ocena tylko z tytułu, ceny, stanu z formularza i zdjęcia - nie zakładaj, że sprzęt jest sprawny i kompletny; ryzyko oznacz we flagach.]")



def _page_note(page):
    """Krótko, czym była strona bez danych oferty (tytuł strony / rozmiar) - do logu."""
    match = re.search(r"<title[^>]*>(.*?)</title>", page or "", re.I | re.S)
    title = match.group(1).strip()[:60] if match else "bez tytułu"
    return f"„{title}”, {len(page or '') // 1024} KB"


def no_details_description(item):
    """Opis zastępczy bez szczegółów: notka + model i stan z kafelka katalogu (item_box) - specyfikacja
    (specs.laptop_spec, comparables) czyta tytuł + opis, więc model z katalogu pomaga trafić w wiersz tabeli."""
    lines = [NO_DETAILS_NOTE]
    model = catalog_model(item)
    if model:
        lines.append(f"Model wg Vinted: {model}")
    condition = catalog_condition(item)
    if condition:
        lines.append(f"Stan wg Vinted: {condition}")
    currency = seller_currency(item)
    if currency and currency != "PLN":
        lines.append(f"Sprzedawca z zagranicy (waluta {currency}) - wysyłka międzynarodowa, droższa i dłuższa.")
    return "\n".join(lines)


class Scout:
    def __init__(self, cfg: ScoutConfig, session: VintedSession, notifier: EmailNotifier, evaluator=None, buyer=None,
                 sessions=None):
        """session - główne proxy (SNIPER_PROXY_HOST / _AUTH); sessions - {nazwa: VintedSession} dodatkowych proxy
        z SNIPER_PROXY_<N>_KATEGORIE (każde = osobna pętla skanu)."""
        self.cfg = cfg
        self.session = session
        self.notifier = notifier
        # OfferEvaluator (sniper/evaluator.py) albo None = mail o każdej ofercie, jak przed modułem AI.
        self.evaluator = evaluator
        # AutoBuyer (sniper/autobuy.py) albo None - tu tylko do heartbeatu (okazje dostaje od evaluatora).
        self.buyer = buyer
        single = CatalogSpec(cfg.catalog_id, cfg.price_from, cfg.price_to)
        guides_dir = getattr(cfg.ai, "guides_dir", None)
        self.catalogs = CatalogSource(cfg.catalogs, guides_dir, single)
        self.routes = {key: str(name).lower() for key, name in dict(getattr(cfg, "proxy_routes", None) or {}).items()}
        self.lanes = {MAIN_PROXY: self._lane(MAIN_PROXY, session)}
        for name, extra in (sessions or {}).items():
            if name != MAIN_PROXY:
                self.lanes[name] = self._lane(name, extra)
        missing = sorted(set(self.routes.values()) - set(self.lanes))
        if missing:
            log.warning("[SCOUT] Brak działającego proxy %s - jego kategorie idą przez główne.",
                        ", ".join(missing))
        self._last_ids = {}       # katalog i zakres cen → najnowsze ID z poprzedniego skanu (przepełnienie strony)
        self._warm = set()        # katalogi po rozgrzewce
        # Wspólna pamięć ID dla wszystkich katalogów - 5 stron na katalog.
        floor = min_dedup(cfg.per_page) * max(1, len(self.catalogs.get()))
        if cfg.dedup_size < floor:
            log.warning("[SCOUT] SNIPER_DEDUP_SIZE=%d to za mało przy stronie %d ofert - używam %d.",
                        cfg.dedup_size, cfg.per_page, floor)
        self.seen = RecentIds(max(cfg.dedup_size, floor))
        # Kolejka "złapanych" ofert dla przyszłego modułu AI (słowniki z Offer.to_dict()).
        self.offers = asyncio.Queue(maxsize=200)
        self._detail_slots = asyncio.Semaphore(cfg.max_concurrent_details)
        self._tasks = set()
        self._first_batch = cfg.skip_initial_batch
        self._stats = {"polls": 0, "errors": 0, "new": 0, "caught": 0, "last_size": 0}
        self._skipped = {}        # powód -> liczba (od ostatniego heartbeatu)
        self._per_catalog = {}    # katalog -> [skany, nowe, wysłane do oceny, pełne strony] (od ostatniego heartbeatu)
        self._top_items = []      # pierwsze oferty z ostatniego skanu, w kolejności Vinted
        self._last_heartbeat = time.monotonic()

    # ------------------------------------------------------------------ katalog
    def active_specs(self):
        """Katalogi do skanowania - bez tych, w których wszystkie kategorie są wyłączone (SNIPER_CATEGORIES)."""
        specs = self.catalogs.get()
        enabled = getattr(self.cfg, "categories", ())
        unknown = [c for c in enabled if c not in AI_ENABLED_NAMES]
        if unknown and not getattr(self, "_warned_categories", False):
            self._warned_categories = True
            log.warning("[SCOUT] Nieznane kategorie w SNIPER_CATEGORIES: %s (dozwolone: %s)", ", ".join(unknown),
                        ", ".join(AI_ENABLED_NAMES))
        chosen = wanted_specs(specs, enabled)
        if not chosen:
            log.warning("[SCOUT] SNIPER_CATEGORIES=%s wyłącza wszystkie katalogi - skanuję wszystkie.",
                        ",".join(enabled))
            chosen = specs
        floored = apply_floor(chosen, getattr(self.cfg, "price_floor", None),
                              exact=self.catalogs.setting.lower() == "auto")
        if floored != chosen and not getattr(self, "_floor_logged", False):
            self._floor_logged = True
            log.info("[SCOUT] Minimalna cena %s zł (SNIPER_PRICE_FLOOR) w katalogach: %s", self.cfg.price_floor,
                     "; ".join(s.label for s in floored))
        return apply_weights(floored, parse_weights(getattr(self.cfg, "catalog_weights", "")))

    # ------------------------------------------------------------------ proxy (pętle skanu)
    def _lane(self, name, session):
        interval = proxy_poll_interval(name, self.cfg.poll_interval)
        return Lane(name, session, interval, min(getattr(self.cfg, "poll_min", 3.0) or interval, interval))

    def lane_for(self, spec):
        """Pętla (proxy) katalogu: przypisanie (SNIPER_PROXY_<N>_KATEGORIE) numeru katalogu albo jednej z jego kategorii
        (katalog mieszany - pierwsza z przypisanym proxy), inaczej główne proxy."""
        if spec is not None and self.routes:
            for key in (str(spec.catalog_id), *spec.categories):
                lane = self.lanes.get(self.routes.get(key))
                if lane is not None:
                    return lane
        return self.lanes[MAIN_PROXY]

    def next_spec(self, lane=None):
        """Następny katalog do skanu w pętli danego proxy (domyślnie głównego); None = ta pętla nie ma katalogów."""
        lane = lane or self.lanes[MAIN_PROXY]
        if not lane.cycle:
            lane.cycle = schedule([s for s in self.active_specs() if self.lane_for(s) is lane])
        return lane.cycle.pop(0) if lane.cycle else None

    def _normal_period(self, lane, spec):
        """Zwykły (najdłuższy) odstęp między skanami katalogu: odstęp proxy × cykl wag / waga katalogu."""
        specs = [s for s in self.active_specs() if self.lane_for(s) is lane] or [spec]
        share = next((s.share for s in specs if spec_key(s) == spec_key(spec)), spec.share)
        return lane.interval * sum(s.share for s in specs) / share

    def _speed_up(self, lane, spec):
        """Przepełnienie strony (prośba użytkownika 2026-10-31): odświeżamy za wolno → odstęp TEGO katalogu krótszy
        o SNIPER_POLL_STEP s (od zwykłego, najwyżej do SNIPER_POLL_MIN); inne katalogi bez zmian. → nowy odstęp albo
        None (nie da się szybciej)."""
        step = getattr(self.cfg, "poll_step", 3.0)
        key, now = spec_key(spec), time.monotonic()
        boost = lane.fast.get(key)
        normal = boost["normal"] if boost else self._normal_period(lane, spec)
        current = boost["period"] if boost else normal
        period = max(lane.min_interval, current - step)
        if not step or period >= current:
            if boost:
                boost["since"] = now                    # dalej za wolno - nie zwalniamy
            return None
        lane.fast[key] = {"spec": spec, "period": period, "normal": normal, "since": now}
        log.info("[SCOUT] %s: przyspieszam %s - skan co %g s (zwykle %g s).", lane.label, spec.label, period, normal)
        return period

    def _relax(self, lane, now):
        """Po SNIPER_FAST_MINUTES bez przepełnienia katalog zwalnia o krok, aż do zwykłego tempa."""
        minutes, step = getattr(self.cfg, "fast_minutes", 10.0), getattr(self.cfg, "poll_step", 3.0)
        if lane.fast:
            # Nowe zakresy cen w catalogs.json (automat) = nowy klucz katalogu; stary przyspieszony wpis skanowałby
            # dalej nieaktualny zakres co SNIPER_POLL_MIN s (log 01.11: tablety 300-3900 obok 300-4100) - usuwamy.
            current = {spec_key(s) for s in self.active_specs() if self.lane_for(s) is lane}
            for key in [k for k in lane.fast if k not in current]:
                log.info("[SCOUT] %s: %s już nieaktualny (nowe zakresy cen) - koniec przyspieszonych skanów.",
                         lane.label, lane.fast.pop(key)["spec"].label)
        for key, boost in list(lane.fast.items()):
            if now - boost["since"] < minutes * 60:
                continue
            boost.update(period=boost["period"] + step, since=now)
            if boost["period"] >= boost["normal"]:
                del lane.fast[key]
                log.info("[SCOUT] %s: spokojniej w %s - znów zwykłe tempo (co %g s).", lane.label,
                         boost["spec"].label, boost["normal"])
            else:
                log.info("[SCOUT] %s: spokojniej w %s - skan co %g s.", lane.label, boost["spec"].label,
                         boost["period"])

    # ------------------------------------------------------------------ katalog
    async def _fetch_page(self, lane, spec, page=1):
        return await lane.session.get_json(
            CATALOG_URL, params=catalog_params(self.cfg, spec, page),
            referer="https://www.vinted.pl/", extra_headers=CATALOG_ONLY_HEADERS,  # jak w cURL z przeglądarki
        )

    async def poll_catalog(self, spec=None, lane=None):
        if spec is None:
            lane = lane or self.lanes[MAIN_PROXY]
            spec = self.next_spec(lane)
            if spec is None:
                return
        lane = lane or self.lane_for(spec)
        data = await self._fetch_page(lane, spec)
        items = (data.get("items") if isinstance(data, dict) else None) or []
        self._stats["polls"] += 1
        self._stats["last_size"] = len(items)
        self._top_items = items[:5]
        self._top_label = spec.label
        counts = self._per_catalog.setdefault(spec.label, [0, 0, 0, 0])
        counts[0] += 1
        if not items:
            log.warning("[SCOUT] Pusty katalog (klucze odpowiedzi: %s) - możliwy soft-ban. Odświeżam sesję.",
                        ", ".join(data) if isinstance(data, dict) else type(data).__name__)
            await lane.session.refresh()
            return

        key = spec_key(spec)
        previous = self._last_ids.get(key)
        self._last_ids[key] = [it["id"] for it in items[:max(1, getattr(self.cfg, "overlap_ids", 5))]]
        # Rosnąco po ID, żeby RecentIds wypychał najstarsze oferty jako pierwsze.
        fresh = [it for it in sorted(items, key=lambda it: it["id"]) if self.seen.add(it["id"])]

        if self._first_batch and spec.catalog_id not in self._warm:
            self._warm.add(spec.catalog_id)
            log.info("[SCOUT] Rozgrzewka %s: zapamiętano %d ofert bez alertów.", spec.label, len(fresh))
            return

        self._handle_fresh(spec, fresh, counts)
        if previous and not set(previous) & {it["id"] for it in items}:
            # Żadnej z najnowszych ofert poprzedniego skanu = od tamtej pory przyszło więcej, niż mieści strona.
            counts[3] += 1
            period = self._speed_up(lane, spec)
            log.warning("[SCOUT] %s: brak żadnej z %d ofert poprzedniego skanu - cała strona (%d) to nowe oferty, część "
                        "mogła umknąć%s.", spec.label, len(previous), len(items),
                        f"; ten katalog co {period:g} s" if period else "")

    def _handle_fresh(self, spec, fresh, counts):
        """Nowe oferty ze strony katalogu → szczegóły i ocena (w tle); w mieszanych bez naszej kategorii - pomijane."""
        self._stats["new"] += len(fresh)
        counts[1] += len(fresh)
        wanted = []
        for item in fresh:
            category = category_for(spec.catalog_id, item.get("title"), getattr(self.cfg, "categories", ()))
            if category == "skip":
                # Katalog mieszany: nie karta / RAM / dysk - bez szczegółów (oszczędza proxy) i bez AI.
                log.debug("[SCOUT] Pomijam %s - inna kategoria: %s", item["id"], item.get("title"))
                self._skip("inna kategoria")
                continue
            wanted.append(item)
            counts[2] += 1
            self._spawn(self.inspect(item, spec, category))
        for it in wanted:
            log.info("[SCOUT] Nowe ogłoszenie %s | %s | %s | %s",
                     it["id"], it.get("title", "?"), _catalog_price(it), item_url(it["id"], it))

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ detale
    async def inspect(self, item, spec=None, category=None):
        item_id = item["id"]
        referer = item_url(item_id, item)  # jak date_verification.get_sidebar_info: Referer = item['url']
        session = self.lane_for(spec).session         # szczegóły przez to samo proxy (i ciastka) co katalog

        fetch_shipping = getattr(self.cfg, "fetch_shipping", False)
        source = getattr(self.cfg, "details_source", "sidebar")
        async with self._detail_slots:
            if source in ("head", "page"):
                # 20.12: details/sidebar = 403 (code 106) - szczegóły ze strony HTML oferty: "head" = tylko nagłówek
                # (tytuł + pełny opis, ~6 KB), "page" = cała strona (te same pluginy co sidebar, ~360 KB).
                fetch_shipping, shipping = False, None
                try:
                    head = source == "head"
                    page = await session.get_page(item_url(item_id, item), referer=BASE_URL + "/",
                                                  stop_at=b"</head>" if head else None)
                    if head:
                        sidebar = parse_item_head(page)
                    else:
                        sidebar = await asyncio.to_thread(parse_item_page, page, item_id)
                    if sidebar is None:
                        sidebar = ValueError("strona oferty bez danych oferty (" + _page_note(page) + ")")
                    else:
                        self._stats["page_details"] = self._stats.get("page_details", 0) + 1
                except Exception as exc:
                    sidebar = exc
            elif fetch_shipping:
                sidebar, shipping = await asyncio.gather(
                    session.get_json(SIDEBAR_URL.format(item_id=item_id), referer=referer),
                    session.get_json(SHIPPING_URL.format(item_id=item_id), referer=referer),
                    return_exceptions=True,
                )
            else:
                # 17.11: shipping_details nie działa (404) - tylko sidebar; alert podaje graniczny koszt wysyłki.
                shipping = None
                try:
                    sidebar = await session.get_json(SIDEBAR_URL.format(item_id=item_id), referer=referer)
                except Exception as exc:
                    sidebar = exc

        if isinstance(sidebar, Exception):
            status = getattr(getattr(sidebar, "response", None), "status_code", None)
            if status == 404 or not getattr(self.cfg, "eval_without_details", True):
                log.error("[SCOUT] Brak detali dla %s: %r", item_id, sidebar)
                self._skip("błąd detali")
                return
            if item.get("is_reserved") or item.get("is_closed"):
                self._skip("status z katalogu")
                return
            # 16.12: bez szczegółów (403 / bezpiecznik wizyt) - ocena z danych katalogu zamiast utraty oferty.
            log.warning("[SCOUT] Brak detali dla %s (%s) - oceniam z danych katalogu, bez opisu.", item_id,
                        str(sidebar)[:120])
            self._stats["no_details"] = self._stats.get("no_details", 0) + 1
            offer = build_offer(item_id, {}, None, catalog_item=item)
            offer.description = no_details_description(item)
            offer.category = category
            self.emit(offer)
            return
        if fetch_shipping and isinstance(shipping, Exception):
            # Bez wysyłki koszt byłby zaniżony (z Finlandii bywa > 100 zł) - jeszcze jedna próba (nowe IP).
            try:
                shipping = await session.get_json(SHIPPING_URL.format(item_id=item_id), referer=referer)
            except Exception as exc:
                log.warning("[SCOUT] Brak shipping_details dla %s: %r - koszt bez wysyłki, ocena najwyżej 7.",
                            item_id, exc)
                shipping = None

        sidebar = unwrap_sidebar(sidebar)
        reason = inactive_reason(sidebar)
        if reason:
            log.info("[SCOUT] Pomijam %s - status: %s", item_id, reason)
            self._skip(f"status {reason}")
            return

        offer = build_offer(item_id, sidebar, shipping, catalog_item=item)
        offer.category = category
        # Druga linia obrony: gdyby API zignorowało filtr ceny, odsiewamy tutaj.
        price_from, price_to = (spec.price_from, spec.price_to) if spec else (self.cfg.price_from, self.cfg.price_to)
        low, high = _to_float(price_from), _to_float(price_to)
        if offer.price is not None and ((low is not None and offer.price < low) or
                                        (high is not None and offer.price > high)):
            log.info("[SCOUT] Pomijam %s - cena %.2f poza zakresem %s-%s", item_id, offer.price,
                     price_from or "0", price_to or "∞")
            self._skip("cena poza zakresem")
            return
        self.emit(offer)

    def _skip(self, reason):
        self._skipped[reason] = self._skipped.get(reason, 0) + 1

    def emit(self, offer):
        payload = offer.to_dict()
        log.info("[ZŁAPANO] %s%s | %s %s | %s", f"[{offer.category}] " if offer.category else "", offer.title,
                 offer.price, offer.currency, offer.url)
        log.debug(json.dumps(payload, ensure_ascii=False))

        self._stats["caught"] += 1
        self._save_offer(payload)
        if self.offers.full():
            self.offers.get_nowait()  # nikt jeszcze nie konsumuje - wyrzucamy najstarszą
        self.offers.put_nowait(payload)
        if self.evaluator:
            self.evaluator.submit(offer)   # ocena AI w tle; mail wysyła evaluator po ocenie
        else:
            self.notifier.notify(offer)

    def _save_traffic(self, row, lane=None):
        """Wiersz do <log_dir>/traffic.csv (dodatkowe proxy: traffic_<nazwa>.csv) - do porównania ustawień per_page /
        tempa skanów."""
        if not self.cfg.log_dir:
            return
        lane = lane or self.lanes[MAIN_PROXY]
        row = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "per_page": self.cfg.per_page,
               "poll_interval": lane.interval, **row}
        try:
            name = "traffic.csv" if lane.name == MAIN_PROXY else f"traffic_{lane.name}.csv"
            path = Path(self.cfg.log_dir) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            with path.open("a", encoding="utf-8") as f:
                if new:
                    f.write(";".join(row) + "\n")
                f.write(";".join(str(v) for v in row.values()) + "\n")
        except OSError as exc:
            log.warning("[SCOUT] Nie zapisałem traffic.csv: %s", exc)

    def _save_offer(self, payload):
        """Dopisuje ofertę jako jedną linię JSON do <log_dir>/offers.jsonl (mikrosekundy, nie blokuje pętli)."""
        if not self.cfg.log_dir:
            return
        try:
            path = Path(self.cfg.log_dir) / "offers.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("[SCOUT] Nie zapisałem oferty do offers.jsonl: %s", exc)

    # ------------------------------------------------------------------ pętla
    async def run(self):
        specs = self.active_specs()
        log.info("=== ZWIADOWCA START | %s | %d ofert/skan, skan co %.0fs (katalogi po kolei) | proxy=%s ===",
                 "; ".join(f"{s.label}{f' ×{s.share}' if s.share > 1 else ''}" for s in specs),
                 self.cfg.per_page, self.cfg.poll_interval, "TAK" if self.cfg.proxy_url else "NIE")
        lanes = list(self.lanes.values())
        if len(lanes) > 1:
            shared = asyncio.Lock()          # przeglądarki (odświeżanie sesji) po kolei - serwer ma 4 GB RAM
            for lane in lanes:
                lane.session.browser_lock = shared
                lane.session.name = lane.label
        if len(lanes) > 1 or self.routes:
            for lane in lanes:
                mine = [s for s in specs if self.lane_for(s) is lane]
                log.info("[SCOUT] %s: skan co %g s (przy przepełnieniu katalog szybciej, najwyżej co %g s): %s",
                         lane.label, lane.interval, lane.min_interval, "; ".join(s.label for s in mine) or "brak katalogów")
        # Pętle dodatkowych proxy startują z losowym przesunięciem - bez równoczesnych zapytań co cykl.
        await asyncio.gather(*(self._run_lane(lane, 0.0 if lane.name == MAIN_PROXY else random.uniform(0, lane.interval))
                               for lane in lanes))

    async def _run_lane(self, lane, first_delay=0.0):
        """Nieskończona pętla skanu jednego proxy: zwykłe skany co lane.interval (katalogi po kolei wg wag) + dodatkowe
        skany przyspieszonych katalogów (krótszy odstęp tylko dla nich); własny backoff - błąd jednego proxy nie zatrzymuje
        pozostałych."""
        backoff = 0.0
        # Sesja z poprzedniego uruchomienia oszczędza wizytę przeglądarki; jeśli wygasła, pierwszy skan
        # dostanie 401/403 i get_json sam ją odświeży.
        needs_refresh = not lane.session.load_state(self.cfg.session_max_age_min * 60)
        if first_delay:
            await asyncio.sleep(first_delay)
        lane.next_normal = time.monotonic()
        idle = False
        while True:
            now = time.monotonic()
            self._relax(lane, now)
            when, spec = lane.next_scan(now)
            if when > now:
                await asyncio.sleep(when - now)
            started = time.monotonic()
            try:
                if spec is None:
                    spec = self.next_spec(lane)
                    interval = lane.interval
                    jitter = min(self.cfg.poll_jitter, interval / 3)
                    # Stałe tempo liczone od startu skanu: czas zapytania nie wydłuża odstępu.
                    lane.next_normal = started + (interval + random.uniform(-jitter, jitter) if spec else IDLE_RECHECK_S)
                if spec is None:
                    if not idle:
                        log.info("[SCOUT] %s: brak katalogów do skanowania (SNIPER_PROXY_<N>_KATEGORIE / "
                                 "SNIPER_CATEGORIES) - sprawdzam co %.0f s.", lane.label, IDLE_RECHECK_S)
                    idle = True
                else:
                    idle = False
                    if needs_refresh:
                        await lane.session.refresh()
                        needs_refresh = False
                    lane.last_request = lane.last_scan[spec_key(spec)] = time.monotonic()
                    await self.poll_catalog(spec, lane)
                backoff = 0.0
                self._lane_ok(lane)
            except RateLimited:
                backoff = min(max(backoff * 2, 10.0), 120.0)
                log.warning("[SCOUT] %s429 Too Many Requests - czekam %.0fs.", self._tag(lane), backoff)
            except ProxyAuthFailed as exc:
                backoff = self._lane_failed(lane, str(exc), auth=True)
            except RefreshThrottled as exc:
                # Bezpiecznik wizyt przeglądarki (session.py) - czekamy, to nie awaria proxy (bez alarmu, 16.12:
                # wcześniej każda zablokowana próba liczyła się jako porażka → „proxy nie działa” po ~1,5 min).
                backoff = exc.wait
                log.info("[SCOUT] %s%s - to proxy czeka %.0f s.", self._tag(lane), exc, backoff)
            except SessionExpired as exc:
                backoff = self._lane_failed(lane, str(exc))
            except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                # Błąd proxy/sieci/JSON - przy rotacyjnym proxy następne żądanie pójdzie z innego IP.
                backoff = min(max(backoff * 2, 2.0), 30.0)
                if isinstance(exc, httpx.ProxyError) and "407" in str(exc):
                    backoff = self._lane_failed(lane, PROXY_AUTH_HELP, auth=True)
                else:
                    log.warning("[SCOUT] %sBłąd skanu: %r - ponawiam za %.0fs.", self._tag(lane), exc, backoff)
                self._stats["errors"] += 1
            except Exception:
                # Nieprzewidziany błąd nie może zatrzymać pętli - logujemy pełny traceback i jedziemy dalej.
                backoff = min(max(backoff * 2, 5.0), 60.0)
                log.exception("[SCOUT] %sNieoczekiwany błąd - ponawiam za %.0fs.", self._tag(lane), backoff)
                self._stats["errors"] += 1

            self._heartbeat()
            if backoff:
                await asyncio.sleep(backoff)
                lane.next_normal = max(lane.next_normal, time.monotonic())

    def _lane_failed(self, lane, reason, auth=False):
        """Nieudana seria odświeżania sesji (albo 407) jednego proxy → przerwa TYLKO tego proxy, rosnąca z każdą
        kolejną porażką (SNIPER_REFRESH_BACKOFF × 2^n, najwyżej SNIPER_REFRESH_BACKOFF_MAX; przy 407 od
        SNIPER_PROXY_AUTH_COOLDOWN) - padnięte proxy nie zajmuje co chwilę wspólnej przeglądarki. Po kilku porażkach
        z rzędu (albo od razu przy 407) jedno powiadomienie na telefon. → przerwa (s)."""
        lane.failures += 1
        if auth:
            base = getattr(self.cfg, "proxy_auth_cooldown", 600.0)
            cap = max(3600.0, base)
        else:
            base = self.cfg.refresh_backoff
            cap = max(getattr(self.cfg, "refresh_backoff_max", 600.0), base)
        backoff = min(base * 2 ** min(lane.failures - 1, 20), cap)
        log.error("[SCOUT] %s%s - to proxy czeka %.0f s (porażka %d z rzędu, inne proxy skanują dalej).",
                  self._tag(lane), reason, backoff, lane.failures)
        if not lane.alerted and (auth or lane.failures >= getattr(self.cfg, "proxy_alert_after", 3)):
            lane.alerted = True
            self._alert(f"Sniper: {lane.label} nie działa",
                        ("Proxy odrzuca dane logowania (407) - sprawdź saldo / login i hasło u dostawcy. "
                         if auth else f"Nie udaje się odświeżyć sesji Vinted przez to proxy ({reason[:160]}). ")
                        + f"Kategorie tego proxy nie są skanowane (ponawiam co {backoff:.0f} s).")
        return backoff

    def _lane_ok(self, lane):
        if lane.failures:
            log.info("[SCOUT] %sproxy znów działa (po %d nieudanych seriach).", self._tag(lane), lane.failures)
            if lane.alerted:
                self._alert(f"Sniper: {lane.label} znów działa", "Skanowanie kategorii tego proxy wznowione.", 3)
        lane.failures, lane.alerted = 0, False

    def _alert(self, title, text, priority=4):
        """Powiadomienie systemowe na telefon (ntfy), jeśli włączone; błąd wysyłki tylko w logu."""
        push = getattr(self.evaluator, "push", None) if self.evaluator else None
        if push is None or not hasattr(push, "send"):
            return
        msg = {"topic": push.cfg.topic, "title": title, "message": text, "priority": priority, "tags": ["warning"]}
        self._spawn(push.send(msg))

    def _tag(self, lane):
        """Przedrostek logu z nazwą proxy - tylko gdy pętli jest kilka."""
        return f"{lane.label}: " if len(self.lanes) > 1 else ""

    def _heartbeat(self):
        """Co heartbeat_interval sekund podsumowanie - żeby cisza w logu nie wyglądała na zawieszenie."""
        interval = self.cfg.heartbeat_interval
        if not interval or time.monotonic() - self._last_heartbeat < interval:
            return
        s = self._stats
        skipped = ", ".join(f"{k}: {v}" for k, v in self._skipped.items()) or "0"
        log.info("[SCOUT] Żyję (%.0fs): %d skanów, %d błędów | nowych %d, złapanych %d (ze strony oferty %d, bez detali %d), pominiętych: %s"
                 " | maile od startu: wysłane %s, błędy %d | katalog: %d ofert",
                 interval, s["polls"], s["errors"], s["new"], s["caught"], s.get("page_details", 0), s.get("no_details", 0), skipped,
                 self.notifier.summary() if hasattr(self.notifier, "summary") else self.notifier.sent,
                 self.notifier.failed, s["last_size"])
        if self._per_catalog:
            log.info("[SCOUT] Katalogi (skany / nowe / do oceny[ / przepełnienia]): %s | strona %d ofert", " | ".join(
                f"{label.split(' ', 2)[0]} {label.split(' ', 2)[1]} {c[0]}/{c[1]}/{c[2]}" + (f"/{c[3]}!" if c[3] else "")
                for label, c in self._per_catalog.items()), self.cfg.per_page)
        now = time.monotonic()
        lanes = list(self.lanes.values())
        if len(lanes) > 1 or any(lane.fast for lane in lanes):
            log.info("[SCOUT] Proxy (tempo skanu): %s", " | ".join(
                f"{lane.name} co {lane.interval:g} s"
                + "".join(f"; {b['spec'].label.split(' ', 2)[1]} co {b['period']:g} s (zwykle {b['normal']:g})"
                          for b in lane.fast.values()) for lane in lanes))
        if self._top_items:
            log.info("[SCOUT] Pierwsze oferty w ostatnio skanowanym katalogu %s (kolejność Vinted):",
                     getattr(self, "_top_label", ""))
            for it in self._top_items:
                log.info("    %s | %s | %s | %s", it.get("id"), it.get("title", "?"), _catalog_price(it),
                         item_url(it.get("id"), it))
        if self.evaluator:
            log.info("[SCOUT] %s", self.evaluator.window_report())
        if self.buyer:
            log.info("[SCOUT] %s", self.buyer.report())
        for lane in lanes:
            text, row = lane.session.traffic.window_report()
            log.info("[SCOUT] %s%s", self._tag(lane), text)
            self._save_traffic(row, lane)
        for key in ("polls", "errors", "new", "caught"):
            s[key] = 0
        self._skipped = {}
        self._per_catalog = {}
        self._last_heartbeat = time.monotonic()

    async def shutdown(self):
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
