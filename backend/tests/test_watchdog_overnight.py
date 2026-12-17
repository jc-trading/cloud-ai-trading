"""Watchdog coverage for market.overnight_collect (P8 stall detection).

Standalone — no DB, no Telegram. The clock and the session factory are
replaced, so what is asserted is the gating: inside a quote window that opened
30 minutes ago or more, a missing heartbeat, one for another night, or a
last_ok_at missing or older than 30 minutes raises the alert; otherwise its
cooldown is cleared. The cooldown test keeps the real `_alert` with a fake
Telegram notifier.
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

CHECK = "overnight collect stale"
OPEN = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)        # Mon 20:00 ET -> Tue 12-15
NIGHT = "2026-12-15"


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeSession:
    def __init__(self, results):
        self._results = list(results)
        self.queries = 0

    async def execute(self, _stmt):
        self.queries += 1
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


def _wire(monkeypatch, now, *, meta=None, missing=False):
    beat = None if missing else SimpleNamespace(name="overnight_collect", meta=meta)
    session = _FakeSession([beat])
    monkeypatch.setattr(watchdog, "time",
                        SimpleNamespace(time=lambda: now.timestamp(),
                                        monotonic=time_module.monotonic))
    import app.database as database

    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: session)
    return session


def _meta(last_ok, *, night=NIGHT, last_error=None):
    return {"night": night, "last_ok_at": None if last_ok is None else last_ok.isoformat(),
            "last_error": last_error}


@pytest.mark.asyncio
async def test_a_missing_heartbeat_alerts(monkeypatch, alerts):
    _wire(monkeypatch, OPEN + timedelta(minutes=45), missing=True)
    await watchdog._check_overnight_collect()
    assert [c for c, _ in alerts] == [CHECK]
    assert f"night {NIGHT}: heartbeat missing" in alerts[0][1]
    assert "cat_celery_worker" in alerts[0][1]


@pytest.mark.asyncio
async def test_a_heartbeat_for_another_night_alerts(monkeypatch, alerts):
    now = OPEN + timedelta(minutes=45)
    _wire(monkeypatch, now, meta=_meta(now - timedelta(minutes=1), night="2026-12-12"))
    await watchdog._check_overnight_collect()
    assert [c for c, _ in alerts] == [CHECK]
    assert "heartbeat is for night 2026-12-12" in alerts[0][1]


@pytest.mark.asyncio
async def test_no_successful_tick_alerts_with_the_last_error(monkeypatch, alerts):
    _wire(monkeypatch, OPEN + timedelta(minutes=31),
          meta=_meta(None, last_error="no symbols"))
    await watchdog._check_overnight_collect()
    assert [c for c, _ in alerts] == [CHECK]
    assert "no successful tick yet" in alerts[0][1]
    assert "last_error no symbols" in alerts[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("age_min,alerted", [(30, []), (31, [CHECK])])
async def test_last_ok_at_older_than_30_minutes_alerts(monkeypatch, alerts, age_min, alerted):
    now = OPEN + timedelta(hours=3)
    _wire(monkeypatch, now, meta=_meta(now - timedelta(minutes=age_min), last_error="timeout"))
    await watchdog._check_overnight_collect()
    assert [c for c, _ in alerts] == alerted
    if alerted:
        assert "last successful tick 31m ago" in alerts[0][1]
        assert "limit 30m" in alerts[0][1] and "last_error timeout" in alerts[0][1]


@pytest.mark.asyncio
async def test_a_fresh_heartbeat_is_quiet_and_clears_the_cooldown(monkeypatch, alerts):
    watchdog._last_alert_at[CHECK] = 1.0
    now = OPEN + timedelta(hours=3)
    _wire(monkeypatch, now, meta=_meta(now - timedelta(minutes=1)))
    await watchdog._check_overnight_collect()
    assert alerts == []
    assert CHECK not in watchdog._last_alert_at


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [
    OPEN + timedelta(minutes=29),                               # first 30 min of the night
    datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),         # 04:30 ET, the bar tail
    datetime(2026, 12, 15, 17, 0, tzinfo=timezone.utc),         # noon ET
    datetime(2026, 12, 13, 3, 0, tzinfo=timezone.utc),          # Fri 22:00 ET, no night
], ids=["first-30-min", "bar-tail", "day", "friday-night"])
async def test_outside_a_30_minute_old_quote_window_is_quiet(monkeypatch, alerts, now):
    watchdog._last_alert_at[CHECK] = 1.0
    session = _wire(monkeypatch, now, missing=True)
    await watchdog._check_overnight_collect()
    assert alerts == []
    assert session.queries == 0
    assert CHECK not in watchdog._last_alert_at


@pytest.mark.asyncio
async def test_the_alert_respects_the_cooldown(monkeypatch):
    sent: list[str] = []

    class FakeNotifier:
        async def send_message(self, text, parse_mode=None):
            sent.append(text)
            return True

    monkeypatch.setattr(watchdog, "TelegramNotifier", FakeNotifier)
    watchdog._last_alert_at.clear()
    now = OPEN + timedelta(minutes=45)
    for _ in range(2):
        _wire(monkeypatch, now, missing=True)
        await watchdog._check_overnight_collect()
    assert len(sent) == 1 and CHECK in sent[0]
    watchdog._last_alert_at.clear()


def test_the_check_runs_in_the_watchdog_loop():
    import inspect

    assert '("overnight collect", _check_overnight_collect)' in inspect.getsource(
        watchdog.run_watchdog)
