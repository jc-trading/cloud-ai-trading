"""P8 WU-A market.overnight_collect: idle outside the night (no DB, no files),
the B pool log's latest label (top 30) as the symbol list, then the stream's
subscriptions, then the night's last list as the fallback, the heartbeat fields, one delivered alert per night for an auth /
feed refusal and for a night with no symbols, last_ok_at across tick outcomes
and nights, the soft time limit and its timeout beat, an orphaned tick keeping
the night busy, and the beat wiring (default queue, expires 55).
Fake Alpaca client and notify; the heartbeat lives in the rolled-back PG
session; files go to tmp_path."""

import asyncio
import fcntl
import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select

import app.models_registry  # noqa: F401
from alpaca.data.enums import DataFeed

from app.modules.simledger.models import HeartbeatRecord
from app.tasks import overnight_tasks
from app.tasks.quant_tasks import _beat
from tests._pg_rollback import pg_session_rollback  # noqa: F401

NOON = datetime(2026, 12, 15, 17, 0, tzinfo=timezone.utc)      # 12:00 ET
NIGHT_1 = datetime(2026, 12, 15, 1, 31, tzinfo=timezone.utc)   # 20:31 ET Mon -> Tue 12-15
NIGHT_1B = datetime(2026, 12, 15, 1, 32, tzinfo=timezone.utc)
NIGHT_2 = datetime(2026, 12, 16, 1, 31, tzinfo=timezone.utc)   # -> Wed 12-16


class Forbidden(Exception):
    status_code = 403


class FakeClient:
    def __init__(self, error=None):
        self.error = error
        self.quote_reqs: list = []
        self.bar_reqs: list = []

    def get_stock_latest_quote(self, req):
        self.quote_reqs.append(req)
        if self.error:
            raise self.error
        return {s: SimpleNamespace(timestamp=pd.Timestamp("2026-12-15 01:30", tz="UTC"),
                                   bid_price=10.0, ask_price=10.01, bid_size=1.0, ask_size=1.0)
                for s in req.symbol_or_symbols}

    def get_stock_bars(self, req):
        self.bar_reqs.append(req)
        if self.error:
            raise self.error
        return SimpleNamespace(df=pd.DataFrame())


class BlockingClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def get_stock_latest_quote(self, req):
        self.entered.set()
        assert self.release.wait(10)
        return super().get_stock_latest_quote(req)


class FakeNotify:
    def __init__(self, delivered=()):
        self.calls: list = []
        self.delivered = list(delivered)

    async def __call__(self, message, *, event, severity):
        self.calls.append((message, event, severity))
        return self.delivered.pop(0) if self.delivered else True


async def _meta(db, name=overnight_tasks.BEAT_NAME):
    row = (await db.execute(select(HeartbeatRecord).where(
        HeartbeatRecord.name == name))).scalar_one_or_none()
    return None if row is None else row.meta


async def _stream(db, subscribed):
    await _beat(db, overnight_tasks.STREAM_BEAT, subscribed=subscribed)
    await db.flush()


async def _run(db, now, client, tmp_path, notify=None, pool_root=None):
    return await overnight_tasks.run_collect(db, now=now, client_fn=lambda: client,
                                             root=tmp_path,
                                             pool_root=pool_root or tmp_path / "no-pool",
                                             notify=notify or FakeNotify())


@pytest.mark.asyncio
async def test_outside_the_night_is_idle_without_db_or_files(tmp_path):
    class NoDB:
        def __getattr__(self, name):
            raise AssertionError(f"db.{name} touched while idle")

    def no_client():
        raise AssertionError("client built while idle")

    got = await overnight_tasks.run_collect(NoDB(), now=NOON, client_fn=no_client,
                                            root=tmp_path, pool_root=tmp_path,
                                            notify=FakeNotify())
    assert got == "idle"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_symbols_come_from_the_stream_subscriptions(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["NVDA", "AAPL", "SPY"])
    client = FakeClient()
    assert await _run(db, NIGHT_1, client, tmp_path) == "ok"
    (req,) = client.quote_reqs
    assert req.symbol_or_symbols == ["AAPL", "NVDA", "SPY"]
    assert req.feed == DataFeed.OVERNIGHT
    assert client.bar_reqs[0].feed == DataFeed.BOATS
    meta = await _meta(db)
    assert meta == {"night": "2026-12-15", "polls_ok": 2, "polls_err": 0, "quote_rows": 3,
                    "bar_rows": 0, "symbols_n": 3, "last_error": None, "alerted": None,
                    "alerted_nosym": None, "last_ok_at": NIGHT_1.isoformat()}
    assert (tmp_path / "2026-12-15" / "quotes.parquet").exists()


def _pool_log(root, session, labels):
    rows = []
    for label, symbols in labels:
        rows += [{"label": pd.Timestamp(label, tz="UTC"), "rank": i, "symbol": s}
                 for i, s in enumerate(symbols, 1)]
    root.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).sample(frac=1, random_state=1).to_parquet(root / f"{session}.parquet")


@pytest.mark.asyncio
async def test_symbols_come_from_the_latest_pool_label_first(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["NVDA", "AAPL"])
    pool_root = tmp_path / "pool"
    latest = [f"S{i:02d}" for i in range(35)]
    _pool_log(pool_root, "2026-12-15", [("2026-12-14 20:00", ["OLD1", "OLD2"]),
                                         ("2026-12-14 23:00", latest)])
    _pool_log(pool_root, "2026-12-16", [("2026-12-14 23:00", ["NEXT"])])
    client = FakeClient()
    assert await _run(db, NIGHT_1, client, tmp_path / "on", pool_root=pool_root) == "ok"
    (req,) = client.quote_reqs
    assert req.symbol_or_symbols == latest[:30]
    assert (await _meta(db))["symbols_n"] == 30


@pytest.mark.asyncio
async def test_no_subscriptions_writes_no_files(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, None)
    client = FakeClient()
    assert await _run(db, NIGHT_1, client, tmp_path) == "no symbols"
    assert client.quote_reqs == []
    assert list(tmp_path.iterdir()) == []
    meta = await _meta(db)
    assert meta["last_error"] == "no symbols" and meta["night"] == "2026-12-15"


@pytest.mark.asyncio
async def test_no_subscriptions_fall_back_to_the_nights_last_list(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["NVDA", "AAPL"])
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path) == "ok"
    await _stream(db, None)
    client, notify = FakeClient(), FakeNotify()
    assert await _run(db, NIGHT_1B, client, tmp_path, notify) == "ok"
    (req,) = client.quote_reqs
    assert req.symbol_or_symbols == ["AAPL", "NVDA"]
    assert notify.calls == []
    assert (await _meta(db))["symbols_n"] == 2
    state = json.loads((tmp_path / "2026-12-15" / "state.json").read_text())
    assert state["symbols"] == ["AAPL", "NVDA"]

    assert await _run(db, NIGHT_2, client, tmp_path, notify) == "no symbols"   # not last night's


@pytest.mark.asyncio
async def test_no_symbols_alerts_once_per_night_without_blocking_a_refusal(
        pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, None)
    notify = FakeNotify()
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path, notify) == "no symbols"
    assert await _run(db, NIGHT_1B, FakeClient(), tmp_path, notify) == "no symbols"
    assert len(notify.calls) == 1 and notify.calls[0][1:] == ("data_warning", "warning")
    assert "no symbols" in notify.calls[0][0]
    meta = await _meta(db)
    assert meta["alerted_nosym"] == "2026-12-15" and meta["alerted"] is None

    await _stream(db, ["AAPL"])
    later = NIGHT_1B + timedelta(minutes=1)
    assert await _run(db, later, FakeClient(error=Forbidden("forbidden")), tmp_path,
                      notify) == "fatal"
    assert len(notify.calls) == 2
    meta = await _meta(db)
    assert meta["alerted"] == "2026-12-15" and meta["alerted_nosym"] == "2026-12-15"


@pytest.mark.asyncio
@pytest.mark.parametrize("subscribed, error, flag", [
    (None, None, "alerted_nosym"),
    (["AAPL"], Forbidden("forbidden"), "alerted"),
])
async def test_an_undelivered_alert_is_retried_next_tick(pg_session_rollback, tmp_path,
                                                         subscribed, error, flag):
    db = pg_session_rollback
    await _stream(db, subscribed)
    notify = FakeNotify(delivered=[False, True])
    await _run(db, NIGHT_1, FakeClient(error=error), tmp_path, notify)
    assert len(notify.calls) == 1 and (await _meta(db))[flag] is None
    await _run(db, NIGHT_1B, FakeClient(error=error), tmp_path, notify)
    assert len(notify.calls) == 2 and (await _meta(db))[flag] == "2026-12-15"


@pytest.mark.asyncio
async def test_an_orphaned_tick_keeps_the_night_busy(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path) == "ok"
    ok_meta = await _meta(db)
    slow = BlockingClient()
    first = asyncio.create_task(_run(db, NIGHT_1B, slow, tmp_path))
    assert await asyncio.to_thread(slow.entered.wait, 10)
    first.cancel()                                  # the soft limit abandons the awaiting task
    with pytest.raises(asyncio.CancelledError):
        await first
    try:
        client = FakeClient()
        later = NIGHT_1B + timedelta(minutes=1)
        assert await _run(db, later, client, tmp_path) == "busy"
        assert client.quote_reqs == [] and client.bar_reqs == []
        meta = await _meta(db)
        assert meta["last_error"] == "busy"
        assert {k: meta[k] for k in ("polls_ok", "quote_rows", "symbols_n")} == \
            {k: ok_meta[k] for k in ("polls_ok", "quote_rows", "symbols_n")}
    finally:
        slow.release.set()
    for _ in range(100):
        if (await _run(db, later + timedelta(minutes=1), FakeClient(), tmp_path)) != "busy":
            break
        await asyncio.sleep(0.05)
    meta = await _meta(db)
    assert meta["last_error"] is None and meta["polls_ok"] == ok_meta["polls_ok"] + 2


@contextmanager
def _busy(tmp_path, night):
    folder = tmp_path / night
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".lock", "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


class QuoteFails(FakeClient):
    def get_stock_latest_quote(self, req):
        self.quote_reqs.append(req)
        raise RuntimeError("quote down")


class QuoteRefused(FakeClient):
    def get_stock_latest_quote(self, req):
        self.quote_reqs.append(req)
        raise Forbidden("forbidden")


@pytest.fixture
def no_retry_wait(monkeypatch):
    from quant.data import overnight

    monkeypatch.setattr(overnight, "RETRY_WAITS_S", (0.0, 0.0))


@pytest.mark.asyncio
async def test_last_ok_at_is_the_last_tick_with_a_successful_request(pg_session_rollback,
                                                                     tmp_path, no_retry_wait):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    assert await _run(db, NIGHT_1, QuoteFails(), tmp_path) == "ok"
    meta = await _meta(db)
    assert meta["polls_ok"] == 1 and meta["polls_err"] == 1
    assert meta["last_ok_at"] == NIGHT_1.isoformat()
    assert await _run(db, NIGHT_1B, FakeClient(), tmp_path) == "ok"
    assert (await _meta(db))["last_ok_at"] == NIGHT_1B.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [FakeClient(error=RuntimeError("down")),
                                    FakeClient(error=Forbidden("forbidden"))],
                         ids=["error", "fatal"])
async def test_a_tick_without_a_success_keeps_last_ok_at(pg_session_rollback, tmp_path,
                                                         no_retry_wait, client):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path) == "ok"
    await _run(db, NIGHT_1B, client, tmp_path)
    meta = await _meta(db)
    assert meta["polls_err"] == 1 and meta["last_ok_at"] == NIGHT_1.isoformat()


@pytest.mark.asyncio
async def test_a_refused_tick_does_not_count_its_other_success(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    assert await _run(db, NIGHT_1, QuoteRefused(), tmp_path) == "fatal"
    meta = await _meta(db)
    assert meta["polls_ok"] == 1 and meta["last_ok_at"] is None


@pytest.mark.asyncio
async def test_a_busy_tick_keeps_last_ok_at(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path) == "ok"
    state_path = tmp_path / "2026-12-15" / "state.json"
    state = json.loads(state_path.read_text())
    state_path.write_text(json.dumps({**state, "polls_ok": state["polls_ok"] + 1}))
    with _busy(tmp_path, "2026-12-15"):
        assert await _run(db, NIGHT_1B, FakeClient(), tmp_path) == "busy"
    meta = await _meta(db)
    assert meta["last_error"] == "busy" and meta["last_ok_at"] == NIGHT_1.isoformat()


@pytest.mark.asyncio
async def test_a_no_symbols_tick_writes_its_beat_and_keeps_the_nights_fields(
        pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    notify = FakeNotify()
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path, notify) == "ok"
    assert await _run(db, NIGHT_1B, FakeClient(error=Forbidden("forbidden")), tmp_path,
                      notify) == "fatal"
    await _stream(db, None)
    later = NIGHT_1B + timedelta(minutes=1)
    assert await _run(db, later, FakeClient(), tmp_path / "empty", notify) == "no symbols"
    assert len(notify.calls) == 2 and "night 2026-12-15" in notify.calls[1][0]
    assert await _meta(db) == {"night": "2026-12-15", "symbols_n": 0, "last_error": "no symbols",
                               "alerted": "2026-12-15", "alerted_nosym": "2026-12-15",
                               "last_ok_at": NIGHT_1.isoformat()}


@pytest.mark.asyncio
async def test_a_new_night_resets_last_ok_at(pg_session_rollback, tmp_path, no_retry_wait):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path) == "ok"
    await _run(db, NIGHT_2, FakeClient(error=RuntimeError("down")), tmp_path)
    meta = await _meta(db)
    assert meta["night"] == "2026-12-16" and meta["last_ok_at"] is None
    await _stream(db, None)
    assert await _run(db, NIGHT_2, FakeClient(), tmp_path / "empty") == "no symbols"
    assert await _run(db, NIGHT_2, FakeClient(), tmp_path) == "ok"
    assert (await _meta(db))["last_ok_at"] == NIGHT_2.isoformat()
    await _run(db, NIGHT_2 + timedelta(days=1), FakeClient(), tmp_path / "empty")
    meta = await _meta(db)
    assert meta["night"] == "2026-12-17" and meta["last_ok_at"] is None


@pytest.mark.asyncio
async def test_a_timeout_beat_keeps_the_nights_meta(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    assert await _run(db, NIGHT_1, FakeClient(), tmp_path) == "ok"
    ok_meta = await _meta(db)
    await overnight_tasks.record_timeout(db, now=NIGHT_1B)
    assert await _meta(db) == {**ok_meta, "last_error": "timeout"}


@pytest.mark.asyncio
async def test_a_timeout_beat_on_a_new_night_keeps_only_the_alert_flags(pg_session_rollback,
                                                                       tmp_path):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    await _run(db, NIGHT_1, FakeClient(error=Forbidden("forbidden")), tmp_path)
    await _beat(db, overnight_tasks.BEAT_NAME, **{**await _meta(db), "last_ok_at": "x",
                                                  "alerted_nosym": "2026-12-15"})
    await overnight_tasks.record_timeout(db, now=NIGHT_2)
    assert await _meta(db) == {"night": "2026-12-16", "last_error": "timeout",
                               "last_ok_at": None, "alerted": "2026-12-15",
                               "alerted_nosym": "2026-12-15"}


@pytest.mark.asyncio
async def test_a_timeout_outside_the_night_writes_nothing(pg_session_rollback):
    db = pg_session_rollback
    await overnight_tasks.record_timeout(db, now=NOON)
    assert await _meta(db) is None


@pytest.mark.asyncio
async def test_403_alerts_once_per_night(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    await _stream(db, ["AAPL"])
    notify = FakeNotify()
    client = FakeClient(error=Forbidden("forbidden"))
    assert await _run(db, NIGHT_1, client, tmp_path, notify) == "fatal"
    assert await _run(db, NIGHT_1B, client, tmp_path, notify) == "fatal"
    assert len(notify.calls) == 1
    assert notify.calls[0][1:] == ("data_warning", "warning")
    assert len(client.quote_reqs) == 2              # refused, never retried
    meta = await _meta(db)
    assert meta["alerted"] == "2026-12-15" and meta["polls_err"] == 4
    assert "Forbidden" in meta["last_error"]

    assert await _run(db, NIGHT_2, client, tmp_path, notify) == "fatal"
    assert len(notify.calls) == 2
    assert (await _meta(db))["alerted"] == "2026-12-16"


@pytest.mark.asyncio
async def test_a_crash_is_logged_not_raised(monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(overnight_tasks, "run_collect", boom)
    assert await overnight_tasks._overnight_collect() == "error"


@pytest.fixture
def recorded(monkeypatch):
    calls: list = []

    async def record(db, *, now):
        calls.append(now)

    monkeypatch.setattr(overnight_tasks, "record_timeout", record)
    return calls


def test_a_soft_time_limit_outside_the_coroutine_returns_timeout(monkeypatch, recorded):
    real = overnight_tasks._run_async
    ticks: list = []

    def interrupted_once(coro):
        if ticks:
            return real(coro)
        ticks.append(coro)
        coro.close()
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(overnight_tasks, "_run_async", interrupted_once)
    assert overnight_tasks.overnight_collect() == "timeout"
    (now,) = recorded
    assert now.tzinfo is not None


def test_a_soft_time_limit_inside_the_coroutine_returns_timeout(monkeypatch, recorded):
    async def interrupted(*a, **kw):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(overnight_tasks, "run_collect", interrupted)
    assert overnight_tasks.overnight_collect() == "timeout"
    assert len(recorded) == 1


def test_a_failed_timeout_beat_still_returns_timeout(monkeypatch):
    async def interrupted(*a, **kw):
        raise SoftTimeLimitExceeded()

    async def broken(db, *, now):
        raise RuntimeError("db down")

    monkeypatch.setattr(overnight_tasks, "run_collect", interrupted)
    monkeypatch.setattr(overnight_tasks, "record_timeout", broken)
    assert overnight_tasks.overnight_collect() == "timeout"


def test_beat_entry_default_queue_and_include():
    from tasks.celery_app import celery_app
    assert "market.overnight_collect" not in celery_app.conf.task_routes
    entry = celery_app.conf.beat_schedule["market-overnight-collect"]
    assert entry["task"] == "market.overnight_collect"
    assert entry["schedule"] == 60.0
    assert entry["options"] == {"expires": 55}
    assert "app.tasks.overnight_tasks" in celery_app.conf.include
    task = celery_app.tasks["market.overnight_collect"]
    assert (task.soft_time_limit, task.time_limit) == (45, 55)
