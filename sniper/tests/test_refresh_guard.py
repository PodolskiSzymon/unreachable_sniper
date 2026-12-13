"""Bezpiecznik wizyt przeglądarki (2026-12-13): 403 przy każdym zapytaniu nie może odpalać przeglądarki bez końca."""
import asyncio

import httpx
import pytest

import sniper.session as sess


def make(monkeypatch, status=403, **kw):
    visits = []

    async def fake_tokens(proxy_url=None, wait_ms=0, **_):
        visits.append(1)
        return [], {"x-csrf-token": f"t{len(visits)}"}

    monkeypatch.setattr(sess, "fetch_fresh_tokens", fake_tokens)
    session = sess.VintedSession(refresh_attempts=1, refresh_retry_delay=0, refresh_timeout=5, **kw)
    session.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    now = {"t": 1000.0}
    session.clock = lambda: now["t"]
    return session, visits, now


def test_fresh_session_403_does_not_refresh_again(monkeypatch):
    session, visits, now = make(monkeypatch, refresh_max_per_hour=100, refresh_min_gap_s=300)

    async def scenario():
        with pytest.raises(sess.SessionExpired, match="po odświeżeniu"):
            await session.get_json("https://www.vinted.pl/api/v2/items/1/services")
        assert len(visits) == 1                                # pierwsza 403 → jedna wizyta
        for _ in range(50):                                    # kolejne oferty z 403 - bez wizyt
            with pytest.raises(sess.SessionExpired, match="SNIPER_REFRESH_MIN_GAP"):
                await session.get_json("https://www.vinted.pl/api/v2/items/2/services")
        assert len(visits) == 1
        now["t"] += 301                                        # po przerwie - znów wolno spróbować
        with pytest.raises(sess.SessionExpired):
            await session.get_json("https://www.vinted.pl/api/v2/items/3/services")
        assert len(visits) == 2

    asyncio.run(scenario())


def test_hourly_visit_limit(monkeypatch):
    session, visits, now = make(monkeypatch, refresh_max_per_hour=3, refresh_min_gap_s=0)

    async def scenario():
        for _ in range(10):
            with pytest.raises(sess.SessionExpired):
                await session.get_json("https://www.vinted.pl/api/v2/items/1/services")
        assert len(visits) == 3
        with pytest.raises(sess.SessionExpired, match="SNIPER_REFRESH_MAX_PER_HOUR"):
            await session.refresh()
        now["t"] += 3601
        await session.refresh()
        assert len(visits) == 4

    asyncio.run(scenario())


def test_env_defaults(monkeypatch):
    monkeypatch.setenv("SNIPER_REFRESH_MAX_PER_HOUR", "2")
    monkeypatch.setenv("SNIPER_REFRESH_MIN_GAP", "60")
    s = sess.VintedSession()
    assert (s._max_visits_h, s._min_gap_s) == (2, 60.0)
    monkeypatch.delenv("SNIPER_REFRESH_MAX_PER_HOUR")
    monkeypatch.delenv("SNIPER_REFRESH_MIN_GAP")
    s = sess.VintedSession()
    assert (s._max_visits_h, s._min_gap_s) == (6, 300.0)
