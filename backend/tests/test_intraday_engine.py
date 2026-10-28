"""P5c 1m intraday engine against real PostgreSQL inside one rolled-back
transaction: every engine DB session is a savepoint on that connection, the
clock is fake, and the 1min bar store and the journal live under tmp_path.

Covers the D-8R stream gates, live vs catch-up, the settle window, the
engine-wide fail-closed, D-10R gating (stream-missing, platform /pause and
HALT, paused, refused), the frozen shortlist, journal-first recovery,
restart equivalence, per-group fail-closed, the session barrier, carry-over
lots, the close-out and its crash recovery, the half day, SIP catch-up and its
deadline, the advisory lock, the replay guards, the notify queue, the
migration wait and parity with the 1m backtest. Sessions: 2026-10-21 (EDT)
and the 2025-11-28 half day."""

import asyncio
import os
import time as time_module
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pandas as pd
import psycopg
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

import app.models_registry  # noqa: F401
from quant import config as qconfig
from quant.backtest.intraday import OpenLot
from quant.data import calendar, intraday_data, store
from quant.engine.screener import parse_spec
from quant.engine.strategies import M1_ORB_KEY, get_spec
from quant.engine.trade_rules import IntradayTradeSettings
from quant.research import intraday_backtest
from quant.research.intraday_backtest import IntradayGroupConfig

from app.config import settings
from app.modules.auth.models import User
from app.modules.intraday import engine as engine_module
from app.modules.intraday.engine import (
    ENGINE_LOCK_KEY, HEARTBEAT_NAME, LOCK_APP_NAME, IntradayEngine, acquire_lock,
    stream_wait_reason,
)
from app.modules.intraday.journal import Journal
from app.modules.intraday.ledger import state_from_json, state_to_json
from app.modules.intraday.models import IntradayEvent, IntradayGroupState, IntradayWatch
from app.modules.simledger import cycles
from app.modules.simledger.models import (
    AccountSnapshot, HeartbeatRecord, SafetyState, SimAccount, SimPosition,
)
from app.modules.simledger.service import SimLedgerService, _dec
from app.modules.strategy_groups.models import StrategyGroup, StrategyGroupRun

S = date(2026, 10, 21)
S0 = date(2026, 10, 20)
HALF = date(2025, 11, 28)
M = pd.Timedelta(minutes=1)
SEC = pd.Timedelta(seconds=1)
RTH = calendar.rth_bounds(S)
T0 = RTH[0]
SIP, IEX = qconfig.PROVIDER_HISTORICAL, qconfig.PROVIDER_REALTIME
SCREENER = {"rules": [{"field": "market_cap", "op": ">=", "value": 100000000}]}


class _NoRegistry:
    def get_row(self, *_a):
        return None

    def upsert(self, *_a, **_kw):
        return None


def _frame(day, base, seed, *, breakout_at=20, crash_at=None, noise=0.01):
    """A synthetic RTH day: a flat opening range, a volume breakout at
    ``breakout_at``, then a drift; ``crash_at`` drives that bar's low 2.0 down."""
    o, c = calendar.rth_bounds(day)
    n = int((c - o) / M)
    rng = np.random.default_rng(seed)
    close = np.empty(n)
    vol = np.full(n, 1000, dtype="int64")
    p = base
    for i in range(n):
        if breakout_at is not None and i < 15:
            p = base + 0.05 * ((i % 3) - 1)
        elif breakout_at is not None and i < breakout_at:
            p = base
        elif breakout_at is not None and i == breakout_at:
            p = base + 0.6
            vol[i] = 5000
        else:
            p = p + 0.002 + rng.normal(0, noise)
        close[i] = round(p, 4)
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) + 0.03
    low = np.minimum(open_, close) - 0.03
    if crash_at is not None:
        low[crash_at] = close[crash_at] - 2.0
    return pd.DataFrame({"ts": pd.DatetimeIndex([o + i * M for i in range(n)]),
                         "open": open_, "high": high, "low": low, "close": close,
                         "volume": vol})


def write_day(day, sym, base, seed, provider=SIP, **kw):
    store.write_bars(sym, intraday_data.TIMEFRAME, day.isoformat(),
                     _frame(day, base, seed, **kw), provider=provider, replace=True,
                     registry=_NoRegistry())


def write_symbol(day, sym, base, seed, provider=SIP, **kw):
    for d in intraday_data.completed_sessions_before(day, 3):
        write_day(d, sym, base, seed + d.toordinal(), breakout_at=None)
    write_day(day, sym, base, seed, provider=provider, **kw)


class Rig:
    def __init__(self, conn, tmp_path):
        self.conn = conn
        self.tmp = tmp_path
        self.journal_root = tmp_path / "journal"
        self.now = T0 - 10 * M
        self.sent: list[tuple] = []
        self.n_groups = 0

    def factory(self):
        return AsyncSession(bind=self.conn, join_transaction_mode="create_savepoint",
                            expire_on_commit=False)

    async def notify(self, event, severity, payload):
        self.sent.append((event, severity, payload["text"]))
        return True

    def engine(self, *, replay_day=None, journal_root=None):
        return IntradayEngine(session_factory=self.factory, now=lambda: self.now,
                              journal_root=journal_root or self.journal_root,
                              notify=self.notify, replay_day=replay_day)

    async def add_group(self, name, shortlist, *, status="active", params=None,
                        sessions=(S,)):
        self.n_groups += 1
        async with self.factory() as db:
            user_id = (await db.execute(select(User.id).limit(1))).scalar_one()
            tag = uuid4().hex[:6]
            acct = SimAccount(user_id=user_id, name=f"ZZ-1m-{name}-{tag}", is_system=True,
                              starting_capital=_dec(2000), cash=_dec(2000))
            db.add(acct)
            await db.flush()
            group = StrategyGroup(
                name=f"ZZ-1m-{name}-{tag}", market="us", strategy_key=M1_ORB_KEY,
                params_json=params or get_spec(M1_ORB_KEY).default_params(),
                screener_json=SCREENER, trade_settings_json={}, risk_json={}, timeframe="1m",
                status=status, sim_account_id=acct.id, account_is_system=True,
                created_at=datetime(2026, 10, 1, 0, self.n_groups, tzinfo=timezone.utc))
            db.add(group)
            await db.flush()
            for day in sessions:
                for rank, sym in enumerate(shortlist, 1):
                    db.add(IntradayWatch(session_date=day, group_id=group.id, symbol=sym,
                                         rank=rank, reason=f"rank {rank}"))
            await db.commit()
            return SimpleNamespace(id=group.id, gid=str(group.id), account_id=acct.id,
                                   name=group.name)

    async def beat(self, at, *, connected=True, period_key=S.isoformat(), rejected=(),
                   dropped=()):
        async with self.factory() as db:
            row = (await db.execute(select(HeartbeatRecord).where(
                HeartbeatRecord.name == "market_stream"))).scalar_one_or_none()
            if row is None:
                row = HeartbeatRecord(name="market_stream")
                db.add(row)
            row.last_beat_at = at.to_pydatetime()
            row.meta = {"connected": connected, "period_key": period_key,
                        "rejected": list(rejected), "dropped": list(dropped)}
            await db.commit()

    async def scalar(self, stmt):
        async with self.factory() as db:
            return (await db.execute(stmt)).scalar_one_or_none()

    async def rows(self, stmt):
        async with self.factory() as db:
            return (await db.execute(stmt)).all()

    async def state_row(self, g):
        async with self.factory() as db:
            return await db.get(IntradayGroupState, g.id)

    async def events(self, g, session=S):
        return [tuple(r) for r in await self.rows(
            select(IntradayEvent.minute_ts, IntradayEvent.seq, IntradayEvent.kind,
                   IntradayEvent.side, IntradayEvent.symbol, IntradayEvent.reason,
                   IntradayEvent.ref, IntradayEvent.order_kind, IntradayEvent.raw_price,
                   IntradayEvent.eff_price, IntradayEvent.qty, IntradayEvent.r_unit,
                   IntradayEvent.score, IntradayEvent.mode, IntradayEvent.feed)
            .where(IntradayEvent.group_id == g.id, IntradayEvent.session_date == session)
            .order_by(IntradayEvent.minute_ts, IntradayEvent.seq))]

    async def open_positions(self, g):
        async with self.factory() as db:
            return await SimLedgerService.get_open_positions(db, g.account_id)

    async def cash(self, g):
        return float(await self.scalar(select(SimAccount.cash).where(
            SimAccount.id == g.account_id)))

    def journal(self, day=S):
        return Journal(self.journal_root, day)

    def critical(self, needle):
        return [m for e, sev, m in self.sent if sev == "critical" and needle in m]


@pytest_asyncio.fixture
async def rig(monkeypatch, tmp_path):
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.fail("DATABASE_URL not set — run `make test-backend`")
    monkeypatch.setattr(qconfig, "BARS_ROOT", tmp_path / "bars")
    monkeypatch.setattr(cycles, "HALT_SENTINEL", str(tmp_path / "HALT"))
    eng = create_async_engine(url, poolclass=NullPool)
    conn = await eng.connect()
    trans = await conn.begin()
    r = Rig(conn, tmp_path)
    try:
        yield r
    finally:
        await trans.rollback()
        await conn.close()
        await eng.dispose()


def drain(rig, eng):
    while eng._queue is not None and not eng._queue.empty():
        event, severity, text = eng._queue.get_nowait()
        rig.sent.append((event, severity, text))
    return rig.sent


async def prime(rig, eng, at=None, **beat):
    """A healthy stream beat seen before the open starts the settle clock."""
    at = at or T0 - 5 * M
    rig.now = at
    await rig.beat(at - 5 * SEC, **beat)
    await eng.tick()


async def live(rig, eng, t, after=100, **beat):
    """Tick at t + ``after`` s with a beat flushed past minute t."""
    rig.now = t + after * SEC
    await rig.beat(rig.now - 5 * SEC, **beat)
    await eng.tick()
    drain(rig, eng)


async def replay(rig, day=S, *, stop_after=None, journal_root=None):
    eng = rig.engine(replay_day=day, journal_root=journal_root)
    eng.stop_after = stop_after
    await eng.run(asyncio.Event())
    return eng


def gating(rig, t, day=S):
    return rig.journal(day).read_minute(t)[2]


# --- E1-E4 the stream gates ------------------------------------------------------

GATES = [
    ("stream heartbeat missing", {"missing": True}),
    ("stream disconnected", {"connected": False}),
    ("stream on another day", {"period_key": "2026-10-20"}),
    ("stream stale", {"beat_at": lambda t, now: now - 46 * SEC}),
    ("stream settling", {"prime": False}),
    ("waiting for flush", {"beat_at": lambda t, now: t + 80 * SEC}),
    ("waiting for minute", {"now": 80, "beat_at": lambda t, now: t + 85 * SEC}),
    (None, {}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,case", GATES, ids=[g[0] or "all-met" for g in GATES])
async def test_e1_each_gate_holds_the_minute(rig, reason, case):
    await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    if case.get("prime", True):
        await prime(rig, eng)
    t = T0
    now = t + case.get("now", 100) * SEC
    beat_at = case.get("beat_at", lambda t, now: now - 5 * SEC)(t, now)
    await rig.beat(beat_at, connected=case.get("connected", True),
                   period_key=case.get("period_key", S.isoformat()))
    if case.get("missing"):
        async with rig.factory() as db:
            await db.execute(delete(HeartbeatRecord).where(
                HeartbeatRecord.name == "market_stream"))
            await db.commit()
    rig.now = now
    await eng.tick()
    assert rig.journal().has_minute(t) is (reason is None)
    assert stream_wait_reason(eng._view, t, now, S, eng.healthy_since) == reason


@pytest.mark.asyncio
async def test_e2_lag_counts_from_the_end_of_the_minute(rig):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0, after=100)
    await live(rig, eng, T0 + M, after=151)
    j = rig.journal()
    assert [j.read_minute(T0 + i * M)[3] for i in range(3)] == ["live", "catchup", "live"]
    row = await rig.state_row(a)
    assert (row.minutes_live, row.minutes_catchup) == (2, 1)


@pytest.mark.asyncio
async def test_e3_a_recovered_stream_settles_for_90s(rig):
    await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    T = T0 + 200 * SEC
    rig.now = T - 10 * SEC
    await rig.beat(rig.now - 5 * SEC, connected=False)
    await eng.tick()
    for at, done in ((T, False), (T + 89 * SEC, False), (T + 90 * SEC, True)):
        rig.now = at
        await rig.beat(at - 5 * SEC)
        await eng.tick()
        assert rig.journal().has_minute(T0) is done, at


@pytest.mark.asyncio
async def test_e4_a_dead_stream_fails_closed_once(rig):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    await prime(rig, eng)
    for k in range(10):
        rig.now = T0 + (241 + 5 * k) * SEC
        await rig.beat(rig.now - 5 * SEC, connected=False)
        await eng.tick()
    drain(rig, eng)
    meta = await rig.scalar(select(HeartbeatRecord.meta).where(
        HeartbeatRecord.name == HEARTBEAT_NAME))
    assert meta["fail_closed"] == "stream disconnected" and meta["phase"] == "waiting_stream"
    assert len(rig.critical("intraday engine fail-closed")) == 1
    assert rig.journal().minutes() == []
    assert (await rig.state_row(a)).cursor_ts is None


# --- E5-E8 gating and the frozen shortlist -------------------------------------------

@pytest.mark.asyncio
async def test_e5_a_rejected_symbol_blocks_only_its_group(rig):
    a = await rig.add_group("A", ["AAA"])
    b = await rig.add_group("B", ["BBB"])
    write_symbol(S, "AAA", 50.0, 1)
    write_symbol(S, "BBB", 40.0, 2)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0, rejected=["AAA"])
    await live(rig, eng, T0 + M, dropped=["BBB"])
    assert gating(rig, T0) == {a.gid: "blocked: stream missing AAA", b.gid: "ok"}
    assert gating(rig, T0 + M) == {a.gid: "ok", b.gid: "blocked: stream missing BBB"}


@pytest.mark.asyncio
async def test_e6_telegram_pause_and_the_halt_sentinel_block_1m_entries(rig, tmp_path):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    async with rig.factory() as db:
        acct_id = (await db.execute(select(StrategyGroup.sim_account_id).where(
            StrategyGroup.timeframe == "1d", StrategyGroup.status == "active"))).scalars().first()
        state = (await db.execute(select(SafetyState).where(
            SafetyState.scope == str(acct_id)))).scalar_one_or_none()
        if state is None:
            state = SafetyState(scope=str(acct_id), halted=False)
            db.add(state)
        state.reason, state.paused_until = "manual /pause", date(2099, 1, 1)
        await db.commit()
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    assert gating(rig, T0)[a.gid] == \
        "blocked: platform paused via Telegram /pause — /resume first"
    async with rig.factory() as db:
        state = await db.get(SafetyState, state.id)
        state.reason, state.paused_until = None, None
        await db.commit()
    (tmp_path / "HALT").write_text("x")
    await live(rig, eng, T0 + M)
    assert gating(rig, T0 + M)[a.gid] == "blocked: HALT sentinel present (/kill) — /resume first"
    (tmp_path / "HALT").unlink()
    await live(rig, eng, T0 + 2 * M)
    assert gating(rig, T0 + 2 * M)[a.gid] == "ok"


@pytest.mark.asyncio
async def test_e7_paused_and_refused_groups_still_manage_exits(rig):
    p = await rig.add_group("P", ["AAA"], status="paused")
    r = await rig.add_group("R", ["BBB"], params={"signal": {"range_minutes": 100000}})
    write_symbol(S, "AAA", 50.0, 1)
    write_symbol(S, "BBB", 40.0, 2, crash_at=5)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    assert gating(rig, T0) == {p.gid: "paused", r.gid: "refused"}
    assert "range_minutes" in rig.journal().read_context()["groups"][r.gid]["refused"]
    # a lot held by the refused group (restart with its state row carrying it)
    async with rig.factory() as db:
        row = await db.get(IntradayGroupState, r.id)
        state = state_from_json(row.state_json)
        state.lots["BBB"] = OpenLot("BBB", 10.0, 40.0, 39.0, None, T0, 1.0, 40.0, 1, None,
                                    RTH[1] - 6 * M)
        state.cash = 1600.0
        row.state_json = state_to_json(state)
        acct = await db.get(SimAccount, r.account_id)
        acct.cash = _dec(1600)
        db.add(SimPosition(account_id=r.account_id, symbol="BBB", status="open",
                           shares=_dec(10), avg_cost=_dec(40), stop=_dec(39), r_unit=_dec(1),
                           high_water=_dec(40), entry_date=S, adds_done=0, reversal_count=0,
                           bars_held=1))
        await db.commit()
    eng = rig.engine()
    await prime(rig, eng, T0 + 2 * M)
    for i in range(1, 7):
        await live(rig, eng, T0 + i * M)
    sells = [e for e in await rig.events(r) if e[2] == "fill"]
    assert [(e[3], e[4], e[5], pd.Timestamp(e[0])) for e in sells] == \
        [("sell", "BBB", "hard_stop", T0 + 5 * M)]
    assert gating(rig, T0 + 5 * M)[p.gid] == "paused"
    assert await rig.open_positions(r) == []


@pytest.mark.asyncio
async def test_e8_the_shortlist_is_frozen_at_the_session_start(rig):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    async with rig.factory() as db:
        await db.execute(delete(IntradayWatch).where(IntradayWatch.group_id == a.id))
        await db.commit()
    await live(rig, eng, T0 + M)
    assert gating(rig, T0 + M)[a.gid] == "ok"
    eng = rig.engine()
    await prime(rig, eng, T0 + 2 * M)
    await live(rig, eng, T0 + 2 * M)
    assert gating(rig, T0 + 2 * M)[a.gid] == "ok"
    assert rig.journal().read_context()["groups"][a.gid]["shortlist"] == ["AAA"]


# --- E9-E12 recovery -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_e9_a_failed_minute_is_replayed_from_the_journal(rig, monkeypatch):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    real = engine_module.persist
    fail = {"n": 1}

    async def flaky(db, **kw):
        if fail["n"]:
            fail["n"] -= 1
            raise RuntimeError("db hiccup")
        return await real(db, **kw)

    monkeypatch.setattr(engine_module, "persist", flaky)
    t1 = T0 + M
    await live(rig, eng, t1)
    assert rig.journal().has_minute(t1)
    row = await rig.state_row(a)
    assert pd.Timestamp(row.cursor_ts) == T0
    assert state_to_json(eng.states[a.gid]) == row.state_json
    journaled = rig.journal().read_minute(t1)[0]["AAA"]["close"]
    df = _frame(S, 50.0, 1)
    df.loc[df["ts"] == t1, ["open", "high", "low", "close"]] += 5.0
    store.write_bars("AAA", intraday_data.TIMEFRAME, S.isoformat(), df, provider=SIP,
                     replace=True, registry=_NoRegistry())
    eng = rig.engine()
    rig.now = t1 + 110 * SEC
    await eng.tick()
    row = await rig.state_row(a)
    assert pd.Timestamp(row.cursor_ts) == t1
    assert row.state_json["last_close"]["AAA"] == journaled


@pytest.mark.asyncio
async def test_e10_a_restart_and_a_transient_failure_change_nothing(rig, monkeypatch):
    a = await rig.add_group("A", ["AAA", "BBB"])
    write_symbol(S, "AAA", 50.0, 1, crash_at=60)
    write_symbol(S, "BBB", 40.0, 2)
    outer = await rig.conn.begin_nested()
    await replay(rig, stop_after=90, journal_root=rig.tmp / "j1")
    reference, ref_cash = await rig.events(a), await rig.cash(a)
    await outer.rollback()
    buys = [pd.Timestamp(e[0]) for e in reference if e[2] == "fill" and e[3] == "buy"]
    assert buys and buys[0] < T0 + 40 * M
    assert any(e[2] == "fill" and e[3] == "sell" for e in reference)

    real = engine_module.persist
    fail = {"n": 1}

    async def flaky(db, **kw):
        if fail["n"] and any(e.kind == "fill" and e.side == "buy" for e in kw["events"]):
            fail["n"] -= 1
            raise RuntimeError("db hiccup")
        return await real(db, **kw)

    monkeypatch.setattr(engine_module, "persist", flaky)
    await replay(rig, stop_after=40, journal_root=rig.tmp / "j2")
    assert fail["n"] == 0
    monkeypatch.setattr(engine_module, "persist", real)
    eng = await replay(rig, stop_after=50, journal_root=rig.tmp / "j2")
    assert eng.fail_closed == {}
    assert await rig.events(a) == reference
    assert await rig.cash(a) == ref_cash
    assert Journal(rig.tmp / "j2", S).minutes() == Journal(rig.tmp / "j1", S).minutes()


@pytest.mark.asyncio
async def test_e11_one_group_failing_three_times_fails_closed_alone(rig, monkeypatch):
    a = await rig.add_group("A", ["AAA"])
    b = await rig.add_group("B", ["BBB"])
    write_symbol(S, "AAA", 50.0, 1)
    write_symbol(S, "BBB", 40.0, 2)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    t1 = T0 + M
    real = engine_module.step

    def broken(state, ctx, t, **kw):
        if kw["shortlist"] == ["AAA"] and t == t1:
            raise RuntimeError("boom")
        return real(state, ctx, t, **kw)

    monkeypatch.setattr(engine_module, "step", broken)
    for after in (100, 105, 110):
        await live(rig, eng, t1, after=after)
    await live(rig, eng, t1, after=120)
    ra, rb = await rig.state_row(a), await rig.state_row(b)
    assert ra.fail_closed_reason.startswith("step failed 3x at ")
    assert pd.Timestamp(ra.cursor_ts) == T0 and pd.Timestamp(rb.cursor_ts) == t1
    meta = await rig.scalar(select(HeartbeatRecord.meta).where(
        HeartbeatRecord.name == HEARTBEAT_NAME))
    assert meta["groups"][a.name]["fail_closed"].startswith("step failed")
    assert meta["groups"][b.name]["fail_closed"] is None
    assert len(rig.critical(f"[{a.name}] 1m fail-closed")) == 1
    await live(rig, eng, T0 + 2 * M)
    assert gating(rig, T0 + 2 * M)[a.gid].startswith("fail_closed: step failed")
    assert pd.Timestamp((await rig.state_row(b)).cursor_ts) == T0 + 2 * M


@pytest.mark.asyncio
async def test_e12_an_unfinished_journal_is_chosen_before_the_next_session(rig):
    rth0 = calendar.rth_bounds(S0)
    j = rig.journal(S0)
    j.write_context({"session": S0.isoformat(), "groups": {}, "union": []}, {})
    eng = rig.engine()
    for i in range(390):
        j.append_minute(rth0[0] + i * M, {}, {}, {}, "live", None, rth0[0])
        if i in (0, 388):
            assert await eng._choose_session(T0 + 5 * M) == S0
    assert await eng._choose_session(T0 + 5 * M) == S


@pytest.mark.asyncio
async def test_e12_the_previous_session_is_finished_first(rig):
    a = await rig.add_group("A", ["AAA"], sessions=(S0, S))
    for d in (S0, S):
        write_symbol(d, "AAA", 50.0, 1)
    rth0 = calendar.rth_bounds(S0)
    eng = rig.engine()
    await prime(rig, eng, rth0[0] - 5 * M, period_key=S0.isoformat())
    for i in range(5):
        rig.now = rth0[0] + i * M + 100 * SEC
        await rig.beat(rig.now - 5 * SEC, period_key=S0.isoformat())
        await eng.tick()
    assert len(rig.journal(S0).minutes()) == 5
    rig.now = T0 + 5 * M
    eng = rig.engine()
    await eng.tick()
    assert not rig.journal(S).has_context()
    assert len(rig.journal(S0).minutes()) == 35
    assert rig.journal(S0).read_minute(rth0[0] + 10 * M)[3] == "catchup"
    for _ in range(20):
        if rig.journal(S).has_context():
            break
        await eng.tick()
    assert rig.journal(S0).is_complete(rth0[1] - M)
    runs = await rig.rows(select(StrategyGroupRun.session_date).where(
        StrategyGroupRun.group_id == a.id, StrategyGroupRun.cycle == "intraday"))
    assert [r[0] for r in runs] == [S0]
    assert rig.journal(S).has_context()


# --- E13-E16 session start and end ---------------------------------------------------

@pytest.mark.asyncio
async def test_e13_carry_over_lots_fail_the_group_closed(rig):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    async with rig.factory() as db:
        db.add(SimPosition(account_id=a.account_id, symbol="OLD", status="open",
                           shares=_dec(1), avg_cost=_dec(5), stop=_dec(4), r_unit=_dec(1),
                           high_water=_dec(5), entry_date=S0, adds_done=0, reversal_count=0,
                           bars_held=0))
        await db.commit()
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    await live(rig, eng, T0 + M)
    row = await rig.state_row(a)
    assert row.fail_closed_reason == "carry-over lots" and row.cursor_ts is None
    assert gating(rig, T0 + M)[a.gid] == "fail_closed: carry-over lots"
    assert len(rig.critical("carry-over lots")) == 1
    assert await rig.events(a) == []


@pytest.mark.asyncio
async def test_e14_close_out_writes_the_run_row_and_snapshot_once(rig, monkeypatch):
    a = await rig.add_group("A", ["AAA"])
    b = await rig.add_group("B", ["BBB"])
    write_symbol(S, "AAA", 50.0, 1, crash_at=60)
    write_symbol(S, "BBB", 40.0, 2, noise=0.0)
    real = SimLedgerService.snapshot

    async def crashing(db, account, *args, **kw):
        if account.id == b.account_id:
            raise RuntimeError("power cut")
        return await real(db, account, *args, **kw)

    monkeypatch.setattr(SimLedgerService, "snapshot", crashing)
    with pytest.raises(RuntimeError, match="power cut"):
        await replay(rig)
    assert (await rig.state_row(a)).session_closed_at is not None
    assert (await rig.state_row(b)).session_closed_at is None
    monkeypatch.setattr(SimLedgerService, "snapshot", real)
    await replay(rig)
    for g in (a, b):
        runs = await rig.rows(select(StrategyGroupRun.outcome, StrategyGroupRun.meta).where(
            StrategyGroupRun.group_id == g.id, StrategyGroupRun.cycle == "intraday"))
        assert len(runs) == 1 and runs[0][0] == "ok"
        meta = runs[0][1]
        cash = await rig.cash(g)
        assert meta["cursor"] == (RTH[1] - M).isoformat()
        assert meta["day_start_cash"] == 2000.0 and meta["end_cash"] == cash
        assert meta["entries"] == 1 and sum(meta["exits"].values()) == 1
        snap = await rig.scalar(select(AccountSnapshot.equity).where(
            AccountSnapshot.account_id == g.account_id, AccountSnapshot.snapshot_date == S))
        assert float(snap) == cash
        assert await rig.open_positions(g) == []
    assert (await rig.rows(select(StrategyGroupRun.meta).where(
        StrategyGroupRun.group_id == a.id)))[0][0]["exits"] == {"hard_stop": 1}


@pytest.mark.asyncio
async def test_e15_the_half_day_flattens_at_1254_and_ends_at_1259(rig):
    a = await rig.add_group("A", ["AAA"], sessions=(HALF,))
    write_symbol(HALF, "AAA", 50.0, 1, noise=0.0)
    await replay(rig, HALF)
    o, c = calendar.rth_bounds(HALF)
    assert c == pd.Timestamp("2025-11-28 18:00", tz="UTC")
    sells = [(e[2], e[5], pd.Timestamp(e[0])) for e in await rig.events(a, HALF)
             if e[3] == "sell"]
    decide = pd.Timestamp("2025-11-28 12:54", tz="America/New_York").tz_convert("UTC")
    assert sells == [("order", "flatten", decide), ("fill", "flatten", decide + M)]
    assert rig.journal(HALF).minutes()[-1] == c - M
    run = await rig.scalar(select(StrategyGroupRun.meta).where(
        StrategyGroupRun.group_id == a.id, StrategyGroupRun.cycle == "intraday"))
    assert run["cursor"] == (c - M).isoformat()


async def _start_then_close(rig, provider):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1, provider=provider)
    eng = rig.engine()
    await prime(rig, eng)
    for i in range(3):
        await live(rig, eng, T0 + i * M)
    return a, eng


@pytest.mark.asyncio
async def test_e16_a_closed_session_waits_for_sip(rig):
    a, eng = await _start_then_close(rig, IEX)
    rig.now = calendar.session_bounds(S)[1] + 16 * M
    await eng.tick()
    assert eng.phase == "waiting_sip" and len(rig.journal().minutes()) == 3
    write_day(S, "AAA", 50.0, 1, provider=SIP)
    await eng.tick()
    drain(rig, eng)
    j = rig.journal()
    assert len(j.minutes()) == 33 and j.read_minute(T0 + 3 * M)[3] == "catchup"
    assert rig.critical("non-SIP") == []


@pytest.mark.asyncio
async def test_e16_the_sip_deadline_processes_iex_and_alerts_once(rig):
    a, eng = await _start_then_close(rig, IEX)
    rig.now = calendar.rth_bounds(calendar.next_session(S))[0] - 30 * M
    await eng.tick()
    await eng.tick()
    drain(rig, eng)
    assert len(rig.journal().minutes()) == 63
    assert len(rig.critical("non-SIP")) == 1


# --- E17-E23 process guards ----------------------------------------------------------

def test_e17_a_held_lock_refuses_a_second_engine(tmp_path):
    with psycopg.connect(os.environ["DATABASE_URL_SYNC"], autocommit=True) as holder:
        assert holder.execute("select pg_try_advisory_lock(%s)", (ENGINE_LOCK_KEY,)).fetchone()[0]

        async def second():
            eng = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
            try:
                return await acquire_lock(eng)
            finally:
                await eng.dispose()

        assert asyncio.run(second()) is None
        assert engine_module.main(["--replay-day", S.isoformat(),
                                   "--journal-root", str(tmp_path / "j")]) == 1
        assert not (tmp_path / "j").exists()


@pytest.mark.asyncio
async def test_e18_the_lock_connection_sits_idle_not_in_a_transaction():
    url = os.environ["DATABASE_URL"]
    lock_engine = create_async_engine(
        url, poolclass=NullPool,
        connect_args={"server_settings": {"application_name": LOCK_APP_NAME}})
    probe = create_async_engine(url, poolclass=NullPool)
    conn = await acquire_lock(lock_engine)
    try:
        assert conn is not None
        await asyncio.sleep(0.2)
        async with probe.connect() as c:
            states = (await c.execute(text(
                "select state from pg_stat_activity where application_name = :a"),
                {"a": LOCK_APP_NAME})).scalars().all()
        assert states == ["idle"]
    finally:
        if conn is not None:
            await conn.close()
        await lock_engine.dispose()
        await probe.dispose()


@pytest.mark.parametrize("url", [
    "postgresql+asyncpg://u:p@postgres:5432/cloudaitrading",
    "postgresql+asyncpg://u:p@nonexistent.invalid:5433/cloudaitrading",
])
def test_e19_replay_refuses_the_live_database(monkeypatch, tmp_path, url):
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    assert engine_module.main(["--replay-day", S.isoformat(),
                               "--journal-root", str(tmp_path / "j")]) == 3


def test_e19_replay_refuses_the_live_journal(monkeypatch, tmp_path):
    monkeypatch.setattr(qconfig, "INTRADAY_ROOT", tmp_path / "intraday")
    for argv in (["--replay-day", S.isoformat()],
                 ["--replay-day", S.isoformat(), "--journal-root",
                  str(tmp_path / "intraday" / "x" / ".." / "journal")]):
        assert engine_module.main(argv) == 3
    assert engine_module.main(["--journal-root", str(tmp_path / "j")]) == 3


@pytest.mark.asyncio
async def test_e20_a_stuck_notifier_never_blocks_a_tick(rig):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    async with rig.factory() as db:
        db.add(SimPosition(account_id=a.account_id, symbol="OLD", status="open",
                           shares=_dec(1), avg_cost=_dec(5), stop=_dec(4), r_unit=_dec(1),
                           high_water=_dec(5), entry_date=S0, adds_done=0, reversal_count=0,
                           bars_held=0))
        await db.commit()
    stuck = asyncio.Event()

    async def blocking(*_a):
        await stuck.wait()

    eng = IntradayEngine(session_factory=rig.factory, now=lambda: rig.now,
                         journal_root=rig.journal_root, notify=blocking)
    eng._start_notifier()
    try:
        for i in range(150):
            eng._enqueue("data_warning", "info", f"n{i}")
        assert eng._queue.qsize() == 100 and eng._queue._queue[0][2] == "n50"
        rig.now = T0 + 100 * SEC
        await rig.beat(rig.now - 5 * SEC)
        started = time_module.monotonic()
        await asyncio.wait_for(eng.tick(), 1.0)
        assert time_module.monotonic() - started < 1.0
        assert eng._queue.qsize() <= 100
        assert (await rig.state_row(a)).fail_closed_reason == "carry-over lots"
        assert eng._queue._queue[-1][2].endswith("carry-over lots")
    finally:
        eng._notify_task.cancel()


@pytest.mark.asyncio
async def test_e21_a_clean_live_day_fills_exactly_like_the_1m_backtest(rig):
    a = await rig.add_group("A", ["AAA", "BBB", "CCC"])
    write_symbol(S, "AAA", 50.0, 1, crash_at=60)
    write_symbol(S, "BBB", 40.0, 2)
    write_symbol(S, "CCC", 30.0, 3, breakout_at=40)
    eng = await replay(rig)
    assert (await engine_module._replay_summary(eng)).startswith(
        f"REPLAY_DONE session={S.isoformat()} cursor={(T0 + 389 * M).isoformat()} groups=1 ")
    assert set(gating(rig, T0 + 30 * M).values()) == {"ok"}
    assert {rig.journal().read_minute(T0 + i * M)[3] for i in (0, 100, 389)} == {"live"}
    gc = IntradayGroupConfig(M1_ORB_KEY, get_spec(M1_ORB_KEY).defaults, parse_spec(SCREENER),
                             2000.0, {"per_trade_risk_pct": eng_risk(rig)},
                             IntradayTradeSettings(), None)
    res = intraday_backtest.run_sessions(gc, [S], {S: [(s, 0.0) for s in ("AAA", "BBB", "CCC")]})
    bt = sorted((e.side, e.symbol, e.reason, e.bar_ts, round(e.raw_price, 6), round(e.qty, 6))
                for e in res.events if e.kind == "fill")
    live_fills = sorted((e[3], e[4], e[5], pd.Timestamp(e[0]), float(e[8]), float(e[10]))
                        for e in await rig.events(a) if e[2] == "fill")
    assert len(bt) >= 2
    assert live_fills == bt
    assert await rig.cash(a) == float(res.equity.iloc[-1])


def eng_risk(rig) -> float:
    return rig.journal().read_context()["risk_pct"]


class _NoSchemaSession:
    def __init__(self, log):
        self.log = log

    async def execute(self, _stmt, *_a):
        return SimpleNamespace(scalar=lambda: None, scalar_one_or_none=lambda: None)

    def add(self, obj):
        self.log.append(obj)

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_e22_before_migration_027_the_engine_waits(tmp_path):
    log: list = []
    eng = IntradayEngine(session_factory=lambda: _NoSchemaSession(log),
                         now=lambda: T0, journal_root=tmp_path, notify=None)
    await eng.tick()
    await eng.tick()
    assert eng.phase == "waiting_migration"
    assert [b.meta["phase"] for b in log if isinstance(b, HeartbeatRecord)] == \
        ["waiting_migration"]
    assert list(tmp_path.iterdir()) == []


def test_e23_a_commission_bearing_cost_model_refuses_to_start(monkeypatch, tmp_path):
    monkeypatch.setattr(engine_module, "IntradayCostModel",
                        lambda: SimpleNamespace(commission_per_share=0.01))
    assert engine_module.main(["--replay-day", S.isoformat(),
                               "--journal-root", str(tmp_path / "j")]) == 2


# --- strengthened after QA (restart mid-range, stream flap, lock scope, frozen
# shortlist at the step, drift, start-cash check, gating order, recovery) ----------

async def _savepoint_reference(rig, a, stop_after, journal_root):
    outer = await rig.conn.begin_nested()
    await replay(rig, stop_after=stop_after, journal_root=journal_root)
    reference = await rig.events(a)
    await outer.rollback()
    return reference


@pytest.mark.asyncio
async def test_e10_a_restart_inside_the_opening_range_still_enters(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    write_symbol(S, "AAA", 50.0, 1, crash_at=60)
    write_symbol(S, "BBB", 40.0, 2)
    reference = await _savepoint_reference(rig, a, 40, rig.tmp / "j1")
    assert any(e[2] == "fill" and e[3] == "buy" for e in reference)
    eng = await replay(rig, stop_after=17, journal_root=rig.tmp / "j2")
    assert (await engine_module._replay_summary(eng)).startswith(
        f"REPLAY_STOPPED session={S.isoformat()} cursor={(T0 + 16 * M).isoformat()} ")
    await replay(rig, stop_after=23, journal_root=rig.tmp / "j2")
    assert await rig.events(a) == reference


@pytest.mark.asyncio
async def test_e3_a_stream_that_drops_and_returns_settles_again(rig):
    await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    t1 = T0 + M
    rig.now = t1 + 90 * SEC
    await rig.beat(rig.now - 5 * SEC, connected=False)
    await eng.tick()
    T = t1 + 100 * SEC
    for at, done in ((T, False), (T + 89 * SEC, False), (T + 90 * SEC, True)):
        rig.now = at
        await rig.beat(at - 5 * SEC)
        await eng.tick()
        assert rig.journal().has_minute(t1) is done, at


@pytest.mark.asyncio
async def test_e18_the_lock_is_held_by_the_session_not_a_transaction():
    url = os.environ["DATABASE_URL"]
    lock_engine = create_async_engine(url, poolclass=NullPool)
    other = create_async_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    conn = await acquire_lock(lock_engine)
    try:
        assert conn is not None
        async with other.connect() as c:
            got = (await c.execute(text("select pg_try_advisory_lock(:k)"),
                                   {"k": ENGINE_LOCK_KEY})).scalar()
            if got:
                await c.execute(text("select pg_advisory_unlock(:k)"), {"k": ENGINE_LOCK_KEY})
        assert got is False
    finally:
        if conn is not None:
            await conn.close()
        await lock_engine.dispose()
        await other.dispose()


@pytest.mark.asyncio
async def test_e8_a_watch_list_rebuilt_mid_session_does_not_reach_the_step(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    write_symbol(S, "AAA", 50.0, 1)
    write_symbol(S, "BBB", 40.0, 2)
    await replay(rig, stop_after=5)
    async with rig.factory() as db:
        await db.execute(delete(IntradayWatch).where(IntradayWatch.group_id == a.id))
        await db.commit()
    await replay(rig, stop_after=25)
    buys = [e[4] for e in await rig.events(a) if e[2] == "fill" and e[3] == "buy"]
    assert buys and set(buys) <= {"AAA", "BBB"}


@pytest.mark.asyncio
async def test_e9_a_ledger_that_drifted_from_the_engine_fails_the_group_closed(rig):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    await replay(rig, stop_after=5)
    async with rig.factory() as db:
        db.add(SimPosition(account_id=a.account_id, symbol="ZZQ", status="open",
                           shares=_dec(1), avg_cost=_dec(5), stop=_dec(4), r_unit=_dec(1),
                           high_water=_dec(5), entry_date=S, adds_done=0, reversal_count=0,
                           bars_held=0))
        await db.commit()
    await replay(rig, stop_after=5)
    row = await rig.state_row(a)
    assert "LedgerDrift: open lots" in row.fail_closed_reason
    assert pd.Timestamp(row.cursor_ts) == T0 + 4 * M


@pytest.mark.asyncio
async def test_e13_cash_moved_after_the_context_fails_the_group_closed(rig):
    a = await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    await replay(rig, stop_after=0)
    assert rig.journal().read_context()["groups"][a.gid]["day_start_cash"] == 2000.0
    async with rig.factory() as db:
        await db.execute(delete(IntradayGroupState).where(IntradayGroupState.group_id == a.id))
        acct = await db.get(SimAccount, a.account_id)
        acct.cash = _dec(1990)
        await db.commit()
    await replay(rig, stop_after=1)
    row = await rig.state_row(a)
    assert row.fail_closed_reason == "cash moved before session start"
    assert gating(rig, T0)[a.gid] == "fail_closed: cash moved before session start"


@pytest.mark.asyncio
async def test_e6_the_account_s_own_pause_blocks_and_paused_comes_first(rig):
    a = await rig.add_group("A", ["AAA"])
    p = await rig.add_group("P", ["AAA"], status="paused")
    write_symbol(S, "AAA", 50.0, 1)
    async with rig.factory() as db:
        db.add(SafetyState(scope=str(a.account_id), halted=False, paused_until=date(2099, 1, 1),
                           reason="daily loss -2.1%"))
        await db.commit()
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    assert gating(rig, T0) == {a.gid: "blocked: daily-loss pause until 2099-01-01",
                               p.gid: "paused"}
    async with rig.factory() as db:
        state = (await db.execute(select(SafetyState).where(
            SafetyState.scope == str(a.account_id)))).scalar_one()
        state.paused_until = None
        await db.commit()
    (rig.tmp / "HALT").write_text("x")
    await live(rig, eng, T0 + M)
    assert gating(rig, T0 + M) == {
        a.gid: "blocked: HALT sentinel present (/kill) — /resume first", p.gid: "paused"}
    (rig.tmp / "HALT").unlink()


@pytest.mark.asyncio
async def test_e4_a_recovered_stream_clears_the_engine_fail_closed(rig):
    await rig.add_group("A", ["AAA"])
    write_symbol(S, "AAA", 50.0, 1)
    eng = rig.engine()
    await prime(rig, eng)
    rig.now = T0 + 250 * SEC
    await rig.beat(rig.now - 5 * SEC, connected=False)
    await eng.tick()
    assert eng.engine_fail_closed == "stream disconnected"
    for after in (260, 350):
        rig.now = T0 + after * SEC
        await rig.beat(rig.now - 5 * SEC)
        await eng.tick()
    assert rig.journal().has_minute(T0)
    meta = await rig.scalar(select(HeartbeatRecord.meta).where(
        HeartbeatRecord.name == HEARTBEAT_NAME))
    assert meta["fail_closed"] is None and meta["phase"] in ("live", "catchup")


# --- P5c-1b hardening (day cache per session, refused on load, replay guard) ---------

@pytest.mark.asyncio
async def test_e24_the_day_cache_holds_only_the_running_session(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    write_symbol(S, "AAA", 50.0, 1, crash_at=60)
    write_symbol(S, "BBB", 40.0, 2)
    reference = await _savepoint_reference(rig, a, None, rig.tmp / "j1")
    eng = await replay(rig, stop_after=30, journal_root=rig.tmp / "j2")
    assert set(eng._day_cache) == {"AAA", "BBB"}
    eng = await replay(rig, journal_root=rig.tmp / "j2")
    assert eng.replay_done and eng.session is None
    assert eng._day_cache == {}
    assert await rig.events(a) == reference


@pytest.mark.asyncio
async def test_e25_params_that_no_longer_build_refuse_the_group_on_load(rig):
    import json

    a = await rig.add_group("A", ["AAA"])
    r = await rig.add_group("R", ["BBB"])
    write_symbol(S, "AAA", 50.0, 1)
    write_symbol(S, "BBB", 40.0, 2, crash_at=5)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    assert gating(rig, T0) == {a.gid: "ok", r.gid: "ok"}
    path = rig.journal().dir / "context.json"
    context = json.loads(path.read_text())
    context["groups"][r.gid]["params"] = {"signal": {"range_minutes": 15, "retired_knob": 1}}
    path.write_text(json.dumps(context, sort_keys=True))
    async with rig.factory() as db:
        row = await db.get(IntradayGroupState, r.id)
        state = state_from_json(row.state_json)
        state.lots["BBB"] = OpenLot("BBB", 10.0, 40.0, 39.0, None, T0, 1.0, 40.0, 1, None,
                                    RTH[1] - 6 * M)
        state.cash = 1600.0
        row.state_json = state_to_json(state)
        acct = await db.get(SimAccount, r.account_id)
        acct.cash = _dec(1600)
        db.add(SimPosition(account_id=r.account_id, symbol="BBB", status="open",
                           shares=_dec(10), avg_cost=_dec(40), stop=_dec(39), r_unit=_dec(1),
                           high_water=_dec(40), entry_date=S, adds_done=0, reversal_count=0,
                           bars_held=1))
        await db.commit()
    eng = rig.engine()
    await prime(rig, eng, T0 + 2 * M)
    for i in range(1, 26):
        await live(rig, eng, T0 + i * M)
    by_gid = {str(rt.group_id): rt for rt in eng.runtimes}
    assert by_gid[r.gid].cfg is None and "retired_knob" in by_gid[r.gid].refused
    assert by_gid[a.gid].cfg is not None and by_gid[a.gid].refused is None
    assert eng.fail_closed == {}
    assert gating(rig, T0 + M) == {a.gid: "ok", r.gid: "refused"}
    assert gating(rig, T0 + 25 * M) == {a.gid: "ok", r.gid: "refused"}
    sells = [e for e in await rig.events(r) if e[2] == "fill"]
    assert [(e[3], e[4], e[5], pd.Timestamp(e[0])) for e in sells] == \
        [("sell", "BBB", "hard_stop", T0 + 5 * M)]
    assert await rig.open_positions(r) == []
    assert any(e[2] == "fill" and e[3] == "buy" for e in await rig.events(a))
    await eng._load_session(S)
    drain(rig, eng)
    alerts = rig.critical("frozen params no longer build")
    assert len(alerts) == 1 and r.name in alerts[0] and "retired_knob" in alerts[0]


@pytest.mark.parametrize("url", [
    "postgresql+asyncpg://u:p@cat_postgres:5432/p5c_rehearsal",
    "postgresql+asyncpg://u:p@localhost:5434/cloudaitrading",
])
def test_e19_replay_refuses_the_live_container_and_database_name(monkeypatch, tmp_path, url):
    def connect(**_kw):
        raise AssertionError("replay guard let a live database through")

    monkeypatch.setattr(engine_module, "_amain", connect)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    assert engine_module.main(["--replay-day", S.isoformat(),
                               "--journal-root", str(tmp_path / "j")]) == 3


async def _hold_crashing_lot(rig, g):
    async with rig.factory() as db:
        row = await db.get(IntradayGroupState, g.id)
        state = state_from_json(row.state_json)
        state.lots["BBB"] = OpenLot("BBB", 10.0, 40.0, 39.0, None, T0, 1.0, 40.0, 1, None,
                                    RTH[1] - 6 * M)
        state.cash = 1600.0
        row.state_json = state_to_json(state)
        acct = await db.get(SimAccount, g.account_id)
        acct.cash = _dec(1600)
        db.add(SimPosition(account_id=g.account_id, symbol="BBB", status="open",
                           shares=_dec(10), avg_cost=_dec(40), stop=_dec(39), r_unit=_dec(1),
                           high_water=_dec(40), entry_date=S, adds_done=0, reversal_count=0,
                           bars_held=1))
        await db.commit()


@pytest.mark.asyncio
async def test_e25_trade_settings_that_no_longer_parse_refuse_the_group_on_load(rig):
    import json

    a = await rig.add_group("A", ["AAA"])
    r = await rig.add_group("R", ["BBB"])
    write_symbol(S, "AAA", 50.0, 1)
    write_symbol(S, "BBB", 40.0, 2, crash_at=5)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    assert gating(rig, T0) == {a.gid: "ok", r.gid: "ok"}
    path = rig.journal().dir / "context.json"
    context = json.loads(path.read_text())
    context["groups"][r.gid]["trade_json"] = {"retired_trade_knob": 1}
    path.write_text(json.dumps(context, sort_keys=True))
    await _hold_crashing_lot(rig, r)
    eng = rig.engine()
    await prime(rig, eng, T0 + 2 * M)
    for i in range(1, 26):
        await live(rig, eng, T0 + i * M)
    by_gid = {str(rt.group_id): rt for rt in eng.runtimes}
    assert by_gid[r.gid].cfg is None and "retired_trade_knob" in by_gid[r.gid].refused
    assert by_gid[r.gid].trade == IntradayTradeSettings()
    assert by_gid[a.gid].cfg is not None and by_gid[a.gid].refused is None
    assert eng.fail_closed == {}
    assert gating(rig, T0 + 25 * M) == {a.gid: "ok", r.gid: "refused"}
    sells = [e for e in await rig.events(r) if e[2] == "fill"]
    assert [(e[3], e[4], e[5], pd.Timestamp(e[0])) for e in sells] == \
        [("sell", "BBB", "hard_stop", T0 + 5 * M)]
    assert await rig.open_positions(r) == []
    assert any(e[2] == "fill" and e[3] == "buy" for e in await rig.events(a))
    await eng._load_session(S)
    drain(rig, eng)
    alerts = rig.critical("1m refused for")
    assert len(alerts) == 1 and "frozen trade settings no longer parse" in alerts[0]


@pytest.mark.asyncio
async def test_e25_a_group_refused_at_start_with_unparseable_trade_settings_still_runs(rig):
    a = await rig.add_group("A", ["AAA"])
    r = await rig.add_group("R", ["BBB"])
    async with rig.factory() as db:
        group = await db.get(StrategyGroup, r.id)
        group.trade_settings_json = {"holding_style": "swing"}
        await db.commit()
    write_symbol(S, "AAA", 50.0, 1)
    write_symbol(S, "BBB", 40.0, 2, crash_at=5)
    eng = rig.engine()
    await prime(rig, eng)
    await live(rig, eng, T0)
    entry = rig.journal().read_context()["groups"][r.gid]
    assert "holding_style" in entry["refused"]
    assert entry["trade_json"] == {"holding_style": "swing"}
    assert gating(rig, T0) == {a.gid: "ok", r.gid: "refused"}
    assert len(rig.critical("frozen trade settings no longer parse")) == 1
    await _hold_crashing_lot(rig, r)
    eng = rig.engine()
    await prime(rig, eng, T0 + 2 * M)
    for i in range(1, 7):
        await live(rig, eng, T0 + i * M)
    rt = {str(x.group_id): x for x in eng.runtimes}[r.gid]
    assert rt.refused == entry["refused"] and rt.cfg is None
    assert eng.fail_closed == {}
    assert gating(rig, T0 + 6 * M) == {a.gid: "ok", r.gid: "refused"}
    sells = [e for e in await rig.events(r) if e[2] == "fill"]
    assert [(e[3], e[4], e[5], pd.Timestamp(e[0])) for e in sells] == \
        [("sell", "BBB", "hard_stop", T0 + 5 * M)]
    await eng._load_session(S)
    drain(rig, eng)
    assert len(rig.critical("frozen trade settings no longer parse")) == 2


@pytest.mark.parametrize("url", [
    "postgresql+asyncpg://u:p@CAT_POSTGRES:5432/x",
    "postgresql+asyncpg://u:p@Postgres:5432/x",
])
def test_e19_replay_refuses_the_live_host_in_any_case(monkeypatch, tmp_path, url):
    def connect(**_kw):
        raise AssertionError("replay guard let a live database through")

    monkeypatch.setattr(engine_module, "_amain", connect)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    assert engine_module.main(["--replay-day", S.isoformat(),
                               "--journal-root", str(tmp_path / "j")]) == 3
