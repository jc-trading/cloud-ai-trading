"""IntradayEngine notifier shutdown and the missing-state-row fail-close.

No database: the session factory is a stand-in, so these run without PG."""

import asyncio
import logging
import time
from types import SimpleNamespace
from datetime import date
from uuid import uuid4

import pandas as pd
import pytest

from quant.backtest.intraday import GroupDayState

from app.modules.intraday import engine as engine_module
from app.modules.intraday.engine import IntradayEngine
from app.modules.intraday.ledger import state_to_json
from app.modules.intraday.models import IntradayGroupState

S = date(2026, 10, 21)
T0 = pd.Timestamp("2026-10-21T13:30:00Z")


class _NoRowSession:
    def __init__(self):
        self.added, self.commits = [], 0

    async def get(self, *_a, **_kw):
        return None

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _engine(tmp_path, notify, session_factory=_NoRowSession):
    return IntradayEngine(session_factory=session_factory, now=lambda: T0,
                          journal_root=tmp_path, notify=notify)


@pytest.mark.asyncio
async def test_queued_alerts_are_delivered_before_run_returns(tmp_path):
    sent = []

    async def notify(event, severity, payload):
        await asyncio.sleep(0)
        sent.append((event, severity, payload["text"]))

    eng = _engine(tmp_path, notify)
    eng._enqueue("data_fail_closed", "critical", "first")
    eng._enqueue("data_warning", "info", "second")
    stop = asyncio.Event()
    stop.set()
    await eng.run(stop)
    assert sent == [("data_fail_closed", "critical", "first"),
                    ("data_warning", "info", "second")]


@pytest.mark.asyncio
async def test_drain_survives_a_dropped_alert(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "NOTIFY_QUEUE_MAX", 2)
    sent = []

    async def notify(event, severity, payload):
        sent.append(payload["text"])

    eng = _engine(tmp_path, notify)
    for text in ("a", "b", "c"):
        eng._enqueue("data_warning", "info", text)
    stop = asyncio.Event()
    stop.set()
    started = time.monotonic()
    await eng.run(stop)
    assert sent == ["b", "c"]
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_a_stuck_notifier_bounds_the_shutdown(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(engine_module, "NOTIFY_DRAIN_S", 0.2)
    forever = asyncio.Event()

    async def notify(*_a):
        await forever.wait()

    eng = _engine(tmp_path, notify)
    eng._enqueue("data_fail_closed", "critical", "stuck")
    eng._enqueue("data_warning", "info", "behind it")
    stop = asyncio.Event()
    stop.set()
    caplog.set_level(logging.WARNING, logger=engine_module.__name__)
    started = time.monotonic()
    await eng.run(stop)
    assert time.monotonic() - started < engine_module.NOTIFY_DRAIN_S + 2
    assert "notify queue not drained" in caplog.text


@pytest.mark.asyncio
async def test_dead_notifier_does_not_stall_shutdown(tmp_path, caplog):
    async def notify(*_a):
        return None

    eng = _engine(tmp_path, notify)
    eng._start_notifier()
    eng._notify_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await eng._notify_task
    eng._enqueue("data_fail_closed", "critical", "orphaned")
    stop = asyncio.Event()
    stop.set()
    caplog.set_level(logging.ERROR, logger=engine_module.__name__)
    started = time.monotonic()
    await eng.run(stop)
    assert time.monotonic() - started < 1.0
    assert "notifier task is not running — 1 queued alert(s) lost" in caplog.text


@pytest.mark.asyncio
async def test_fail_group_without_a_state_row_still_fails_closed(tmp_path, caplog):
    async def notify(*_a):
        return None

    db = _NoRowSession()
    eng = _engine(tmp_path, notify, session_factory=lambda: db)
    rt = SimpleNamespace(group_id=uuid4(), name="G1")
    gid = str(rt.group_id)
    state = GroupDayState(S, 2000.0, {}, [], {}, 2000.0)
    eng.session, eng.states[gid], eng.cursors[gid] = S, state, T0
    caplog.set_level(logging.ERROR, logger=engine_module.__name__)
    await eng._fail_group(rt, "step failed 3x")
    assert db.commits == 1
    assert len(db.added) == 1
    row = db.added[0]
    assert isinstance(row, IntradayGroupState)
    assert (row.group_id, row.session_date, row.fail_closed_reason) == (
        rt.group_id, S, "step failed 3x")
    assert row.cursor_ts == T0.to_pydatetime() and row.state_json == state_to_json(state)
    assert eng.fail_closed[gid] == "step failed 3x"
    assert eng._queue.qsize() == 1
    event, severity, message = eng._queue.get_nowait()
    assert (event, severity) == ("data_fail_closed", "critical")
    assert "step failed 3x" in message
    assert "intraday_group_state row vanished mid-session" in caplog.text
