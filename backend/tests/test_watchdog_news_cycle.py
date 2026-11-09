"""Watchdog coverage for news.cycle (2026-11-05 wedged cursor).

Standalone — no DB, no Telegram. `_alert`, the clock and the session factory
are replaced, so what is asserted is the gating: with a deployed, enabled
news_cycle heartbeat, a stale beat or a stale newest Alpaca article raises its
alert; otherwise each cooldown is cleared.
"""

import sys
import time as time_module
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models_registry  # noqa: F401,E402

from app.modules.system import watchdog  # noqa: E402

STALE, INGEST = "news cycle stale", "news ingest stale"
NOW = datetime(2026, 11, 8, 15, 0, tzinfo=timezone.utc)
META = {"fetched": 1000, "new": 0, "truncated": True, "resumed_at_cursor": False,
        "fetch_error": None}


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value

    def scalar_one_or_none(self):
        return self._value


class _FakeSession:
    def __init__(self, results):
        self._results = list(results)

    async def execute(self, _stmt):
        return _FakeResult(self._results.pop(0))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def alerts(monkeypatch):
    captured: list[tuple[str, str]] = []

    async def _alert(check, message, **_kw):
        captured.append((check, message))

    monkeypatch.setattr(watchdog, "_alert", _alert)
    watchdog._last_alert_at.clear()
    return captured


def _wire(monkeypatch, *, age=60, newest_age=3600, meta=None, missing=False):
    beat = None if missing else SimpleNamespace(
        name="news_cycle", meta=meta if meta is not None else META,
        last_beat_at=NOW - timedelta(seconds=age))
    newest = None if newest_age is None else NOW - timedelta(seconds=newest_age)
    session = _FakeSession([beat, newest])
    monkeypatch.setattr(watchdog, "time",
                        SimpleNamespace(time=lambda: NOW.timestamp(),
                                        monotonic=time_module.monotonic))
    import app.database as database

    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: session)
    return session


def _cool_all():
    for check in (STALE, INGEST):
        watchdog._last_alert_at[check] = 1.0


@pytest.mark.asyncio
async def test_no_heartbeat_row_is_quiet_and_clears_the_cooldowns(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch, missing=True, newest_age=48 * 3600)
    await watchdog._check_news_cycle()
    assert alerts == []
    assert not {STALE, INGEST} & set(watchdog._last_alert_at)


@pytest.mark.asyncio
async def test_disabled_feed_is_quiet(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch, age=5 * 3600, newest_age=48 * 3600, meta={"disabled": True})
    await watchdog._check_news_cycle()
    assert alerts == []
    assert not {STALE, INGEST} & set(watchdog._last_alert_at)


@pytest.mark.asyncio
async def test_fresh_beat_and_fresh_news_is_quiet_and_clears_each_cooldown(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch)
    await watchdog._check_news_cycle()
    assert alerts == []
    assert not {STALE, INGEST} & set(watchdog._last_alert_at)


@pytest.mark.asyncio
async def test_a_stale_heartbeat_alerts(monkeypatch, alerts):
    _wire(monkeypatch, age=150 * 60)
    await watchdog._check_news_cycle()
    assert [c for c, _ in alerts] == [STALE]
    assert "150m" in alerts[0][1] and "limit 120m" in alerts[0][1]
    assert "cat_celery_bulk" in alerts[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes,alerted", [(119, []), (121, [STALE])])
async def test_the_heartbeat_limit_is_2_hours(monkeypatch, alerts, minutes, alerted):
    _wire(monkeypatch, age=minutes * 60)
    await watchdog._check_news_cycle()
    assert [c for c, _ in alerts] == alerted


@pytest.mark.asyncio
async def test_newest_article_11h_old_is_quiet(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch, newest_age=11 * 3600)
    await watchdog._check_news_cycle()
    assert alerts == []
    assert INGEST not in watchdog._last_alert_at


@pytest.mark.asyncio
async def test_old_newest_article_alerts_with_the_last_tick(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch, newest_age=13 * 3600)
    await watchdog._check_news_cycle()
    assert [c for c, _ in alerts] == [INGEST]
    message = alerts[0][1]
    for needle in ("13h", "fetched 1000", "new 0", "truncated True",
                   "resumed_at_cursor False", "fetch_error None", "2026-11-05",
                   "docker logs cat_celery_bulk"):
        assert needle in message
    assert STALE not in watchdog._last_alert_at


@pytest.mark.asyncio
async def test_no_stored_news_raises_no_ingest_alert(monkeypatch, alerts):
    _wire(monkeypatch, newest_age=None)
    await watchdog._check_news_cycle()
    assert alerts == []


def test_the_check_runs_in_the_watchdog_loop():
    import inspect

    assert '("news cycle", _check_news_cycle)' in inspect.getsource(watchdog.run_watchdog)
