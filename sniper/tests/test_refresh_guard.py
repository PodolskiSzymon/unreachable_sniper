"""Bezpiecznik wizyt przeglądarki (2026-12-13, na sztywno): najwyżej 3 wizyty, co 5 min, potem godzina przerwy;
świeża sesja z 403 nie odpala kolejnej wizyty."""
import asyncio

import httpx
import pytest

import sniper.session as sess


def make(monkeypatch, status=403):
    visits = []

    async def fake_tokens(proxy_url=None, wait_ms=0, **_):
        visits.append(1)
        return [], {"x-csrf-token": f"t{len(visits)}"}

    monkeypatch.setattr(sess, "fetch_fresh_tokens", fake_tokens)
    session = sess.VintedSession(refresh_attempts=6, refresh_retry_delay=0, refresh_timeout=5)
    session.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    now = {"t": 1000.0}
    session.clock = lambda: now["t"]
    return session, visits, now


def test_constants_hardcoded():
    assert (sess.MAX_VISITS, sess.VISIT_GAP_S, sess.PAUSE_S) == (3, 300.0, 3600.0)


def test_403_storm_costs_at_most_three_visits_then_hour(monkeypatch):
    session, visits, now = make(monkeypatch)
    url = "https://www.vinted.pl/api/v2/items/1/services"

    async def scenario():
        for _ in range(3):
            with pytest.raises(sess.SessionExpired):
                await session.get_json(url)                    # 1 wizyta (seria 6 prób ucięta przez 5 min odstępu)
            for _ in range(20):                                # kolejne oferty w ciągu 5 min - bez wizyt
                with pytest.raises(sess.SessionExpired):
                    await session.get_json(url)
            now["t"] += 301
        assert len(visits) == 3
        now["t"] += 1800                                       # w trakcie godzinnej przerwy - nic
        with pytest.raises(sess.SessionExpired, match="przerwa"):
            await session.refresh()
        assert len(visits) == 3
        now["t"] += 1800                                       # godzina od 3. wizyty - nowa pula
        await session.refresh()
        assert len(visits) == 4

    asyncio.run(scenario())


def test_refresh_success_then_working_requests(monkeypatch):
    session, visits, now = make(monkeypatch, status=200)
    session.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": 1}) if r.headers.get("x-csrf-token") else httpx.Response(401)))

    async def scenario():
        assert await session.get_json("https://www.vinted.pl/api/v2/items/1/services") == {"ok": 1}
        assert await session.get_json("https://www.vinted.pl/api/v2/items/2/services") == {"ok": 1}
        assert len(visits) == 1

    asyncio.run(scenario())


def test_failed_visit_reports_real_error_then_throttles(monkeypatch):
    """16.12: seria 6 prób kończy się po 1 nieudanej wizycie z PRAWDZIWYM powodem; kolejne odświeżenia w ciągu 5 min
    to RefreshThrottled (czekanie, nie awaria proxy - Sniper nie alarmuje)."""
    async def fails(proxy_url=None, wait_ms=0, **_):
        raise ConnectionResetError(10054, "reset")

    monkeypatch.setattr(sess, "fetch_fresh_tokens", fails)
    session = sess.VintedSession(refresh_attempts=6, refresh_retry_delay=0, refresh_timeout=5)
    now = {"t": 1000.0}
    session.clock = lambda: now["t"]

    async def scenario():
        with pytest.raises(sess.SessionExpired, match="po 1 próbach.*reset") as first:
            await session.refresh()
        assert not isinstance(first.value, sess.RefreshThrottled)
        now["t"] += 60
        with pytest.raises(sess.RefreshThrottled) as second:
            await session.refresh()
        assert 239 <= second.value.wait <= 241

    asyncio.run(scenario())


def test_auth_body_describes_block_page():
    page = httpx.Response(403, headers={"content-type": "text/html"},
                          text="<html><head><title>Just a moment...</title></head><body>cf-chl captcha</body></html>")
    assert sess._auth_body(page).startswith("HTML „Just a moment...”") and "cloudflare" in sess._auth_body(page)
    assert sess._auth_body(httpx.Response(403, json={"code": 106})).endswith('{"code":106}')


def test_auth_body_dumped_to_file(tmp_path, monkeypatch):
    """20.12: treść 403 („HTML Vinted” bez znaczników) zapisana do logs/ostatni_403.html - raz na DUMP_EVERY_S."""
    import httpx
    import sniper.session as sess
    monkeypatch.setattr(sess, "DUMP_DIR", tmp_path)
    monkeypatch.setattr(sess, "_last_dump", [0.0])
    request = httpx.Request("GET", "https://api.vinted.pl/svc-catalogue/items")
    page = "<!DOCTYPE html><html><head><title>Vinted</title></head><body>blokada</body></html>"
    response = httpx.Response(403, text=page, request=request, headers={"server": "cloudflare", "cf-ray": "abc"})
    assert sess._auth_body(response).startswith("HTML „Vinted”")
    saved = (tmp_path / sess.DUMP_NAME).read_text(encoding="utf-8")
    assert "blokada" in saved and "cf-ray=abc" in saved and "svc-catalogue/items" in saved
    second = httpx.Response(403, text="<html><title>Inna</title></html>", request=request)
    sess._auth_body(second)                                     # w ciągu 10 min - bez nadpisania
    assert "blokada" in (tmp_path / sess.DUMP_NAME).read_text(encoding="utf-8")
