"""Zarządzanie sesją (Anty-Ban): httpx.AsyncClient za proxy + odświeżanie tokenów przez Playwright.

Ewolucja cookies_management.py / session_management.py: zamiast requests i
sync_playwright mamy w pełni asynchroniczny klient i async API Playwrighta.
"""
import asyncio
import contextlib
import html
import json
import logging
import re
import time
from collections import deque
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from .config import BASE_HEADERS, BASE_URL, BROWSER_USER_AGENT
from .proxy_relay import ProxyAuthRejected, ProxyRelay, proxy_auth_help
from .traffic import TrafficMeter

log = logging.getLogger("sniper.session")

TOKEN_HEADERS = ("x-csrf-token", "x-anon-id")
AUTH_ERRORS = (401, 403)


# Bezpiecznik wizyt przeglądarki (odświeżanie sesji) - na sztywno, bez ustawień w .env (decyzja użytkownika 13.12).
MAX_VISITS = 3          # wizyt w puli
VISIT_GAP_S = 300.0     # co najmniej 5 min między wizytami
PAUSE_S = 3600.0        # po 3 wizytach godzina przerwy



# Nawigacja do strony oferty (dokument HTML, nie XHR) - jak kliknięcie oferty w przeglądarce.
PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "same-origin",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
    "priority": "u=0, i",
}
# Nagłówki XHR z domyślnych klienta, których przeglądarka nie wysyła przy wejściu na stronę (jak analyzer/html_details).
PAGE_DROP_HEADERS = ("x-next-app", "platform", "locale", "origin", "x-csrf-token", "x-anon-id")

class SessionExpired(Exception):
    """Vinted odrzucił żądanie (401/403) nawet po odświeżeniu sesji."""


class RefreshThrottled(SessionExpired):
    """Bezpiecznik wizyt przeglądarki wstrzymał odświeżanie - to NIE awaria proxy: odczekaj `wait` s."""

    def __init__(self, message, wait):
        super().__init__(message)
        self.wait = max(1.0, float(wait))


class ProxyAuthFailed(SessionExpired):
    """Proxy odrzuciło dane logowania (407) - ponowienia nic nie dadzą, trzeba poprawić .env / doładować konto."""


class RateLimited(Exception):
    """Vinted zwrócił 429."""


def playwright_proxy(proxy_url):
    """Zamienia http://USER:PASS@host:port na słownik proxy Playwrighta."""
    if not proxy_url:
        return None
    parts = urlsplit(proxy_url)
    proxy = {"server": f"{parts.scheme}://{parts.hostname}:{parts.port}"}
    if parts.username:
        proxy["username"] = unquote(parts.username)
    if parts.password:
        proxy["password"] = unquote(parts.password)
    return proxy


# Lekka przeglądarka: do ciastek i tokenów wystarczy HTML + skrypty Vinted i zabezpieczeń (Datadome,
# Cloudflare). Obrazki, wideo, fonty i skrypty reklamowo-analityczne to większość z ~9 MB na wizytę.
BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
BLOCKED_HOST_PARTS = (
    "googletagmanager.", "google-analytics.", "analytics.google.", "doubleclick.", "googlesyndication.",
    "googleadservices.", "adservice.google.", "facebook.", "fbcdn.", "criteo.", "adnxs.", "taboola.",
    "outbrain.", "hotjar.", "scorecardresearch.", "amazon-adsystem.", "pubmatic.", "rubiconproject.",
    "openx.", "casalemedia.", "smartadserver.", "teads.", "quantserve.", "tiktok.", "snapchat.",
    "pinterest.", "clarity.ms", "bing.com", "yandex.", "adform.", "rtbhouse.", "onetag.", "sharethrough.",
)


def _should_block(request):
    if request.resource_type in BLOCKED_RESOURCE_TYPES:
        return True
    host = urlsplit(request.url).hostname or ""
    return any(part in host for part in BLOCKED_HOST_PARTS)


async def _browse_vinted(playwright_proxy_cfg, wait_ms, light=True):
    """Jedna wizyta headless Chromium na Vinted. Zwraca (ciastka, przechwycone_nagłówki)."""
    from playwright.async_api import async_playwright

    captured = {}
    api_seen = asyncio.Event()

    def on_request(request):
        if "/api/v2/" not in request.url and "api.vinted.pl" not in request.url:
            return
        headers = request.headers
        for name in TOKEN_HEADERS:
            if headers.get(name):
                captured[name] = headers[name]
        if "x-csrf-token" in captured:
            api_seen.set()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, proxy=playwright_proxy_cfg)
        try:
            context = await browser.new_context(user_agent=BROWSER_USER_AGENT)  # jak cookies_management.py
            if light:
                async def route(r):
                    if _should_block(r.request):
                        await r.abort()
                    else:
                        await r.continue_()
                await context.route("**/*", route)
            page = await context.new_page()
            page.on("request", on_request)

            # Jak cookies_management.py: wejście + czekanie na "load" + 4 s na strzały API w tle.
            # Przez proxy pełne "load" (reklamy, trackery) potrafi trwać >30 s - wtedy idziemy dalej,
            # bo ciastka i tokeny są dostępne już po załadowaniu dokumentu.
            await page.goto(f"{BASE_URL}/catalog", wait_until="domcontentloaded", timeout=wait_ms * 4)
            try:
                await page.wait_for_load_state("load", timeout=wait_ms * 2)
            except Exception:
                log.info("[AUTH] Strona nie doszła do 'load' w %ds - kontynuuję z tym, co już jest.", wait_ms * 2 // 1000)
            await page.wait_for_timeout(4000)

            if not api_seen.is_set():
                try:
                    await asyncio.wait_for(api_seen.wait(), timeout=wait_ms / 1000)
                except asyncio.TimeoutError:
                    log.warning("[AUTH] Nie złapano żądania API z tokenem - próbuję odczytać go ze strony.")

            if "x-csrf-token" not in captured:
                token = await page.evaluate(
                    "() => document.querySelector('meta[name=\"csrf-token\"]')?.content || null"
                )
                if token:
                    captured["x-csrf-token"] = token

            cookies = await context.cookies()
        finally:
            await browser.close()
    return cookies, captured


async def _browse_via_proxy(proxy_url, wait_ms, meter=None, light=True):
    cfg = playwright_proxy(proxy_url)
    if "username" not in cfg and "password" not in cfg:
        return await _browse_vinted(cfg, wait_ms, light)
    # Chromium nie wysyła loginu/hasła do proxy przy HTTPS (ERR_PROXY_AUTH_UNSUPPORTED),
    # więc idziemy przez lokalny przekaźnik, który sam dokleja Proxy-Authorization.
    on_bytes = (lambda sent, received: meter.add("browser", sent, received, requests=0)) if meter else None
    async with ProxyRelay(proxy_url, on_bytes=on_bytes) as relay:
        # 407 od proxy przerywa wizytę OD RAZU (2026-11-01): wcześniej przeglądarka wisiała do limitu próby
        # (SNIPER_REFRESH_TIMEOUT), a timeout gubił informację o 407 - 6 prób × 90 s z zajętą przeglądarką.
        browse = asyncio.ensure_future(_browse_vinted({"server": relay.server}, wait_ms, light))
        rejected = asyncio.ensure_future(relay.rejected.wait())
        try:
            await asyncio.wait({browse, rejected}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (browse, rejected):
                if not task.done():
                    task.cancel()
            await asyncio.gather(browse, rejected, return_exceptions=True)
        if relay.auth_rejected and not (browse.done() and not browse.cancelled() and browse.exception() is None):
            raise ProxyAuthRejected(proxy_auth_help(relay.host))
        return browse.result()


async def fetch_fresh_tokens(proxy_url=None, wait_ms=15000, meter=None, light=True):
    """Odpala headless Chromium, wchodzi na Vinted i przechwytuje ciastka + nagłówki.

    Zwraca (lista_ciastek_playwrighta, {"x-csrf-token": ..., "x-anon-id": ...}).
    Przeglądarka idzie wyłącznie przez proxy - nie ma ścieżki "bez proxy".
    """
    log.info("[AUTH] Playwright (headless) wchodzi na Vinted po świeże tokeny (proxy: %s)...",
             "TAK" if proxy_url else "NIE")
    if proxy_url:
        cookies, captured = await _browse_via_proxy(proxy_url, wait_ms, meter, light)
        if meter:
            meter.add("browser", requests=1)
    else:
        cookies, captured = await _browse_vinted(None, wait_ms, light)

    if "x-anon-id" not in captured:
        anon = next((c["value"] for c in cookies if c["name"] == "anon_id"), None)
        if anon:
            captured["x-anon-id"] = anon

    log.info(
        "[AUTH] Zdobyto %d ciastek, nagłówki: %s",
        len(cookies), ", ".join(sorted(captured)) or "brak",
    )
    log.info("[AUTH] Ciastka: %s", ", ".join(sorted(c["name"] for c in cookies)))
    return cookies, captured


class VintedSession:
    """Globalna sesja httpx. Przy 401/403 wstrzymuje wszystkie żądania i odświeża tokeny.

    Każde żądanie czeka na `_ready`. Odświeżanie czyści flagę, więc reszta
    współbieżnych zadań grzecznie stoi, aż Playwright skończy. Licznik
    `_generation` sprawia, że gdy kilka zadań dostanie 401 naraz, przeglądarka
    odpala się tylko raz.
    """

    def __init__(self, proxy_url=None, timeout=10.0, browser_wait_ms=15000,
                 refresh_attempts=6, refresh_retry_delay=5.0, refresh_timeout=90.0,
                 browser_light=True, state_file=None):
        self._proxy_url = proxy_url or None
        self._browser_light = browser_light
        self._state_file = Path(state_file) if state_file else None
        self._browser_wait_ms = browser_wait_ms
        self._refresh_attempts = max(1, int(refresh_attempts))
        self._refresh_retry_delay = max(0.0, float(refresh_retry_delay))
        self._refresh_timeout = float(refresh_timeout)
        self._visits = deque()
        self._last_refresh = None
        self.clock = time.monotonic
        self._ready = asyncio.Event()
        self._ready.set()
        self._lock = asyncio.Lock()
        self._generation = 0
        # Wspólna dla kilku sesji (kilka proxy, scout.Scout): przeglądarki odświeżają się po kolei, nie naraz -
        # serwer ma 4 GB RAM. None = jedna sesja, bez czekania.
        self.browser_lock = None
        self.name = None               # np. "proxy 2" - przedrostek logów [AUTH] przy kilku proxy (scout.Scout)
        self.traffic = TrafficMeter()
        self.client = httpx.AsyncClient(
            proxy=self._proxy_url,
            headers=BASE_HEADERS,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            http2=False,
        )

    async def close(self):
        await self.client.aclose()

    def _tag(self):
        return f"{self.name}: " if self.name else ""

    async def refresh(self, seen_generation=None):
        """Odświeża ciastka i tokeny. Pomija, jeśli ktoś inny już to zrobił w międzyczasie."""
        async with self._lock:
            if seen_generation is not None and seen_generation != self._generation:
                return
            self._ready.clear()
            try:
                cookies, tokens = await self._fetch_with_retries()
                self._apply(cookies, tokens)
                self._last_refresh = self.clock()
                self._save_state(cookies, tokens)
                log.info("[AUTH] %sSesja httpx zaktualizowana (generacja %d).", self._tag(), self._generation)
            finally:
                self._ready.set()

    def _visit_budget(self):
        """Bezpiecznik transferu NA SZTYWNO (2026-12-13, decyzja użytkownika po ~18 GB Evomi w 2 doby: 403 przy każdej
        ofercie → wizyta przeglądarki ~3-9 MB, do 6 prób na serię, bez limitu): najwyżej MAX_VISITS wizyt (każda próba
        się liczy), co najmniej VISIT_GAP_S między nimi, po wyczerpaniu - PAUSE_S przerwy. Inaczej SessionExpired
        (bez transferu)."""
        now = self.clock()
        if self._visits and now - self._visits[-1] < VISIT_GAP_S:
            raise RefreshThrottled(f"poprzednia wizyta przeglądarki {now - self._visits[-1]:.0f} s temu - następna "
                                   f"najwcześniej po {VISIT_GAP_S / 60:.0f} min (ochrona transferu proxy)",
                                   VISIT_GAP_S - (now - self._visits[-1]))
        if len(self._visits) >= MAX_VISITS:
            if now - self._visits[-1] < PAUSE_S:
                raise RefreshThrottled(f"{MAX_VISITS} wizyty przeglądarki wykorzystane - przerwa "
                                       f"{(PAUSE_S - (now - self._visits[-1])) / 60:.0f} min (ochrona transferu proxy)",
                                       PAUSE_S - (now - self._visits[-1]))
            self._visits.clear()                               # po godzinnej przerwie nowa pula
        self._visits.append(now)
        log.info("[AUTH] %sWizyta przeglądarki %d/%d.", self._tag() if hasattr(self, "_tag") else "",
                 len(self._visits), MAX_VISITS)

    def _apply(self, cookies, tokens):
        self.client.cookies.clear()
        for c in cookies:
            self.client.cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
        for name in TOKEN_HEADERS:
            self.client.headers.pop(name, None)
        self.client.headers.update(tokens)
        self._generation += 1

    def _save_state(self, cookies, tokens):
        """Zapisuje ciastka i tokeny na dysk, żeby restart programu nie kosztował wizyty przeglądarki (~MB)."""
        if not self._state_file:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            keep = ("name", "value", "domain", "path")
            data = {"saved_at": time.time(), "tokens": tokens,
                    "cookies": [{k: c.get(k) for k in keep} for c in cookies]}
            self._state_file.write_text(json.dumps(data), encoding="utf-8")
        except OSError as exc:
            log.warning("[AUTH] Nie zapisałem sesji na dysk: %s", exc)

    def load_state(self, max_age_s):
        """Wczytuje zapisaną sesję, jeśli jest świeższa niż max_age_s. Zwraca True, gdy się udało."""
        if not self._state_file or max_age_s <= 0 or not self._state_file.exists():
            return False
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            age = time.time() - float(data["saved_at"])
            if age > max_age_s or not data.get("cookies"):
                log.info("[AUTH] Zapisana sesja ma %.0f min - za stara, odświeżam przeglądarką.", age / 60)
                return False
            self._apply(data["cookies"], data.get("tokens") or {})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("[AUTH] Nie wczytałem zapisanej sesji (%s) - odświeżam przeglądarką.", exc)
            return False
        log.info("[AUTH] Wczytano zapisaną sesję sprzed %.0f min (%d ciastek) - bez uruchamiania przeglądarki.",
                 age / 60, len(data["cookies"]))
        return True

    async def _fetch_with_retries(self):
        """Do SNIPER_REFRESH_ATTEMPTS prób, każda z limitem SNIPER_REFRESH_TIMEOUT sekund.

        Przy rotacyjnym proxy każde nowe połączenie idzie przez inne IP, więc szybka ponowna próba
        zwykle pomaga, gdy węzeł wyjściowy zerwie połączenie (WinError 10054) albo strona wisi.
        """
        attempts = self._refresh_attempts
        last_error, tried = None, 0
        for attempt in range(1, attempts + 1):
            try:
                self._visit_budget()
            except RefreshThrottled:
                if last_error is None:
                    raise
                break                       # kolejna próba dopiero po przerwie - zgłoś błąd ostatniej wizyty
            tried = attempt
            try:
                # Wspólna przeglądarka (browser_lock) tylko na czas JEDNEJ próby (2026-11-01): między próbami
                # mogą odświeżyć się inne proxy - wcześniej seria 6 nieudanych prób jednego proxy (do ~10 min)
                # wstrzymywała skanowanie wszystkich kategorii.
                async with self.browser_lock or contextlib.nullcontext():
                    return await asyncio.wait_for(fetch_fresh_tokens(self._proxy_url, self._browser_wait_ms,
                                                                     meter=self.traffic,
                                                                     light=self._browser_light),
                                                  self._refresh_timeout)
            except ProxyAuthRejected as exc:
                # Kolejne próby nic nie dadzą - złe dane albo brak transferu na koncie proxy.
                raise ProxyAuthFailed(str(exc)) from exc
            except Exception as exc:
                last_error = exc
                reason = (str(exc).splitlines() or [""])[0] or type(exc).__name__
                if attempt < attempts:
                    log.warning("[AUTH] %sPróba %d/%d odświeżenia nieudana (%s) - ponawiam za %.0fs (nowe IP).",
                                self._tag(), attempt, attempts, reason, self._refresh_retry_delay)
                    await asyncio.sleep(self._refresh_retry_delay)
        reason = (str(last_error).splitlines() or [""])[0] or type(last_error).__name__
        raise SessionExpired(f"Odświeżenie sesji nie powiodło się po {tried} próbach: {reason}") from last_error

    async def get_json(self, url, params=None, referer=None, extra_headers=None):
        """GET z automatycznym odświeżeniem sesji przy 401/403 (jedna ponowna próba)."""
        return (await self._get(url, params, referer, extra_headers)).json()

    async def get_page(self, url, referer=None, stop_at=None, max_bytes=3_000_000):
        """20.12: strona HTML oferty (zamiast details/sidebar, który daje 403) - zapytanie jak wejście
        w przeglądarce (dokument, bez nagłówków XHR), te same zasady odświeżania sesji co get_json.
        `stop_at` (np. b"</head>"): czyta strumieniowo i zrywa połączenie zaraz za znacznikiem - opis jest w nagłówku
        strony (~21 KB z 1,7 MB, ~6 KB transferu zamiast ~360 KB). Zwraca tekst HTML (do znacznika)."""
        for attempt in range(2):
            await self._ready.wait()
            generation = self._generation
            request = self.client.build_request("GET", url, headers=PAGE_HEADERS)
            for name in PAGE_DROP_HEADERS:
                request.headers.pop(name, None)
            if referer:
                request.headers["referer"] = referer
            response = await self.client.send(request, stream=True, follow_redirects=True)
            buf = bytearray()
            try:
                if response.status_code not in AUTH_ERRORS and response.status_code != 429:
                    async for chunk in response.aiter_bytes():
                        buf += chunk
                        if stop_at:
                            end = buf.find(stop_at)
                            if end >= 0:
                                del buf[end + len(stop_at):]
                                break
                        if len(buf) > max_bytes:
                            break
            finally:
                await response.aclose()
                self.traffic.add_http("details", response)
            if response.status_code in AUTH_ERRORS:
                if attempt == 0 and generation != self._generation:
                    continue
                fresh = self._last_refresh is not None and self.clock() - self._last_refresh < VISIT_GAP_S
                if attempt == 0 and not fresh:
                    log.warning("[AUTH] %s%s dla %s - wstrzymuję HTTP i odświeżam sesję.", self._tag(),
                                response.status_code, url)
                    await self.refresh(seen_generation=generation)
                    continue
                raise SessionExpired(f"{response.status_code} dla strony oferty: {url}")
            if response.status_code == 429:
                raise RateLimited(url)
            if response.is_error:
                log.warning("[HTTP] %s %s%s%s", response.status_code, response.url.host, response.url.path,
                            _redirect_note(response))
                raise httpx.HTTPStatusError(f"{response.status_code} dla {url}", request=response.request,
                                            response=response)
            return buf.decode("utf-8", errors="replace")

    async def _get(self, url, params=None, referer=None, extra_headers=None):
        headers = dict(extra_headers or {})
        if referer:
            headers["referer"] = referer
        for attempt in range(2):
            await self._ready.wait()
            generation = self._generation
            response = await self.client.get(url, params=params, headers=headers or None)
            self.traffic.add_http("catalog" if response.url.host == "api.vinted.pl" else "details", response)

            if response.status_code in AUTH_ERRORS:
                if attempt == 0 and generation != self._generation:
                    continue                                  # ktoś odświeżył w międzyczasie - ponów bez wizyty
                fresh = self._last_refresh is not None and self.clock() - self._last_refresh < VISIT_GAP_S
                if attempt == 0 and fresh:
                    raise SessionExpired(f"{response.status_code} mimo sesji odświeżonej "
                                         f"{self.clock() - self._last_refresh:.0f} s temu - bez kolejnej wizyty "
                                         f"przeglądarki (ochrona transferu proxy): {url} | {_auth_body(response)}")
                if attempt == 0:
                    log.warning("[AUTH] %s%s dla %s - wstrzymuję HTTP i odświeżam sesję. | server=%s | %s",
                                self._tag() if hasattr(self, "_tag") else "", response.status_code, url,
                                response.headers.get("server", "?"), _auth_body(response))
                    await self.refresh(seen_generation=generation)
                    continue
                raise SessionExpired(f"{response.status_code} po odświeżeniu sesji: {url} | {_auth_body(response)}")
            if response.status_code == 429:
                raise RateLimited(url)
            if response.is_error:
                log.warning("[HTTP] %s %s%s%s | server=%s | body: %s", response.status_code, response.url.host,
                            response.url.path, _redirect_note(response), response.headers.get("server", "?"),
                            _error_body(response))
            response.raise_for_status()
            return response


def _redirect_note(response):
    """„ (przekierowanie z www.vinted.pl)” - gdy odpowiedź przyszła z innej domeny niż pytanie (2026-11-16: 404 ze
    strony vinted.fr przy shipping_details zagranicznej oferty)."""
    if not response.history:
        return ""
    first = response.history[0].url.host
    return f" (przekierowanie z {first})" if first != response.url.host else " (przekierowanie)"


def _error_body(response):
    """Treść błędu do logu: strona HTML → tylko jej tytuł (zamiast 300 znaków znaczników), JSON / tekst → początek."""
    text = response.text or ""
    if "html" in (response.headers.get("content-type") or "") or text.lstrip()[:15].lower().startswith(("<!doctype",
                                                                                                         "<html")):
        match = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        return f"strona HTML „{html.unescape(match.group(1)).strip()[:80]}”" if match else "strona HTML"
    return text[:300].replace("\n", " ")


# 20.12: katalog daje 403 „HTML Vinted ~20 KB” bez znaczników Cloudflare / DataDome - pełna treść do pliku
# (logs/ostatni_403.html, nadpisywany najwyżej co DUMP_EVERY_S; mirror kopiuje go na Dysk), żeby było wiadomo, co to.
DUMP_DIR = None
DUMP_NAME = "ostatni_403.html"
DUMP_EVERY_S = 600
_last_dump = [0.0]


def _dump_auth_body(response, text):
    if DUMP_DIR is None or time.monotonic() - _last_dump[0] < DUMP_EVERY_S and _last_dump[0]:
        return
    _last_dump[0] = time.monotonic()
    try:
        head = (f"<!-- {time.strftime('%Y-%m-%d %H:%M:%S')} | {response.status_code} | {response.request.method} "
                f"{response.url.host}{response.url.path} | server={response.headers.get('server', '?')} | "
                f"cf-ray={response.headers.get('cf-ray', '-')} | content-type={response.headers.get('content-type', '?')} "
                f"-->\n")
        Path(DUMP_DIR).mkdir(parents=True, exist_ok=True)
        (Path(DUMP_DIR) / DUMP_NAME).write_text(head + text, encoding="utf-8", errors="replace")
    except Exception as exc:                                   # diagnostyka nie może zatrzymać Snipera
        log.debug("[AUTH] Nie zapisałem treści 403: %r", exc)


def _auth_body(response):
    """Czym jest odpowiedź 401/403 (16.12: sidebar 403 u wszystkich proxy): strona HTML → tytuł + znaczniki
    Cloudflare / DataDome; JSON → początek. Krótko, do jednej linii logu."""
    text = response.text or ""
    _dump_auth_body(response, text)
    head = text.lstrip()[:15].lower()
    if "html" in (response.headers.get("content-type") or "") or head.startswith(("<!doctype", "<html")):
        title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        marks = [name for name, needle in (("cloudflare", "cf-"), ("datadome", "datadome"), ("captcha", "captcha"))
                 if needle in text.lower()]
        return (f"HTML „{(title.group(1).strip() if title else '')[:80]}” {len(text)} B"
                + (f" [{', '.join(marks)}]" if marks else ""))
    return f"{len(text)} B: " + text[:200].replace("\n", " ")
