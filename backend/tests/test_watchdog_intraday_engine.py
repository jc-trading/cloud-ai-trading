"""Watchdog coverage for the 1m intraday engine (P5c).

Standalone — no DB, no Telegram. `_alert`, the clock, the RTH gate and the
session factory are replaced, so what is asserted is the gating: only in RTH
(five minutes after the open) and only with a managed 1m group and a deployed
engine heartbeat, a stale, behind or fail-closed engine raises its alert;
otherwise each cooldown is cleared.
"""

import sys
import time as time_module
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models_registry  # noqa: F401,E402

from app.modules.simledger import cycles  # noqa: E402
from app.modules.system import watchdog  # noqa: E402

STALE, BEHIND, FAILED = ("intraday engine stale", "intraday engine behind",
                         "intraday engine fail-closed")
NOW = datetime(2026, 10, 26, 15, 0, tzinfo=timezone.utc)


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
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


def _wire(monkeypatch, *, groups=1, age=10, meta=None, missing=False, rth=True):
    beat = None if missing else SimpleNamespace(
        name="intraday_engine", meta=meta if meta is not None else {"lag_s": 30, "groups": {}},
        last_beat_at=datetime.fromtimestamp(NOW.timestamp() - age, tz=timezone.utc))
    session = _FakeSession([groups, beat])
    monkeypatch.setattr(watchdog, "time",
                        SimpleNamespace(time=lambda: NOW.timestamp(),
                                        monotonic=time_module.monotonic))
    monkeypatch.setattr(cycles, "in_rth", lambda now=None, *, open_grace_min=0: rth)
    import app.database as database

    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: session)
    return session


def _cool_all():
    for check in (STALE, BEHIND, FAILED):
        watchdog._last_alert_at[check] = 1.0


@pytest.mark.asyncio
async def test_w1_no_heartbeat_row_means_not_deployed(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch, missing=True)
    await watchdog._check_intraday_engine()
    assert alerts == []
    assert not {STALE, BEHIND, FAILED} & set(watchdog._last_alert_at)


@pytest.mark.asyncio
async def test_w2_a_stale_heartbeat_in_rth_alerts(monkeypatch, alerts):
    _wire(monkeypatch, age=200, groups=2)
    await watchdog._check_intraday_engine()
    assert [c for c, _ in alerts] == [STALE]
    assert alerts[0][1] == ("no intraday_engine heartbeat for 200s with 2 managed 1m group(s) "
                            "— docker logs cat_intraday_engine")


@pytest.mark.asyncio
async def test_w3_an_engine_far_behind_the_minute_alerts(monkeypatch, alerts):
    _wire(monkeypatch, meta={"lag_s": 400, "phase": "catchup", "groups": {}})
    await watchdog._check_intraday_engine()
    assert [c for c, _ in alerts] == [BEHIND]
    assert "400s behind" in alerts[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("meta,needle", [
    ({"lag_s": 0, "fail_closed": "stream stale", "groups": {}}, "engine: stream stale"),
    ({"lag_s": 0, "fail_closed": None,
      "groups": {"orb": {"fail_closed": "carry-over lots"}, "ok": {"fail_closed": None}}},
     "orb: carry-over lots"),
])
async def test_w4_any_fail_closed_alerts(monkeypatch, alerts, meta, needle):
    _wire(monkeypatch, meta=meta)
    await watchdog._check_intraday_engine()
    assert [c for c, _ in alerts] == [FAILED]
    assert needle in alerts[0][1] and "ok:" not in alerts[0][1]


@pytest.mark.asyncio
async def test_w5_no_managed_1m_group_is_quiet_and_clears_the_cooldown(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch, groups=0, age=5000, meta={"lag_s": 999, "fail_closed": "x"})
    await watchdog._check_intraday_engine()
    assert alerts == []
    assert not {STALE, BEHIND, FAILED} & set(watchdog._last_alert_at)


@pytest.mark.asyncio
async def test_w6_outside_rth_is_quiet_and_reads_nothing(monkeypatch, alerts):
    _cool_all()
    session = _wire(monkeypatch, age=5000, rth=False)
    await watchdog._check_intraday_engine()
    assert alerts == []
    assert len(session._results) == 2
    assert not {STALE, BEHIND, FAILED} & set(watchdog._last_alert_at)


@pytest.mark.asyncio
async def test_a_healthy_engine_is_quiet_and_clears_each_cooldown(monkeypatch, alerts):
    _cool_all()
    _wire(monkeypatch, age=10, meta={"lag_s": 40, "fail_closed": None,
                                     "groups": {"orb": {"fail_closed": None}}})
    await watchdog._check_intraday_engine()
    assert alerts == []
    assert not {STALE, BEHIND, FAILED} & set(watchdog._last_alert_at)


def test_the_check_runs_in_the_watchdog_loop():
    import inspect

    assert '("intraday engine", _check_intraday_engine)' in inspect.getsource(
        watchdog.run_watchdog)
