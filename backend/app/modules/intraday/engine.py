"""The 1m intraday engine (P5c) — ``python -m app.modules.intraday.engine``.

The only writer of the 1m strategy groups' sim ledgers (orders, fills, lots,
cash, snapshots); it never writes SafetyState or the HALT sentinel and opens no
market-data connection. It reads the 1min day files the market stream flushes,
and advances every 1m group frozen at the session start through the shared
minute simulator ``quant.backtest.intraday.step``, one minute at a time.

Each minute is journaled before any group books it (D-9R): the bars, the mode
and every group's gating land in the session's journal first, then each group
commits its events, ledger rows and whole day state in its own transaction. A
recorded minute is always replayed from the journal, never re-read from the
store, so a restart rebuilds the exact same day.

An unrecorded minute waits for a healthy stream (D-8R): heartbeat present,
connected, on this day, fresh, settled 90 s after recovering, and flushed past
the minute. Waiting on the stream itself for more than 180 s past the minute
fails the engine closed (alerted once, nothing processed); a group whose step
fails three times on the same minute fails closed alone. A closed session is
caught up from SIP files, or from whatever is there once the next session is
30 minutes from opening. A PostgreSQL advisory lock refuses a second engine.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import resource
import signal
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from quant import config as qconfig
from quant.backtest.calibration import score_threshold
from quant.backtest.intraday import DayContext, GroupDayState, step
from quant.backtest.intraday_costs import IntradayCostModel
from quant.data import calendar, intraday_data, store
from quant.engine.intraday_strategies import ORBConfig, orb_score
from quant.engine.strategies import StrategyParamsError, get_spec
from quant.engine.trade_rules import (
    IntradayTradeSettings, TradeSettingsError, parse_trade_settings,
)

from app.modules.backtests.models import BacktestRun
from app.modules.intraday.journal import Journal
from app.modules.intraday.ledger import (
    COSTS, check_post, check_pre, persist, state_from_json, state_to_json,
)
from app.modules.intraday.models import IntradayEvent, IntradayGroupState, IntradayWatch
from app.modules.simledger import cycles
from app.modules.simledger.models import HeartbeatRecord, SimAccount
from app.modules.simledger.service import SimLedgerService
from app.modules.simledger.settings import effective_settings
from app.modules.strategy_groups.models import (
    MANAGED_STATUSES, StrategyGroup, StrategyGroupRun,
)
from app.modules.strategy_groups.service import (
    GroupRefused, calibration_problem, platform_block_reason, validate_group,
)

logger = logging.getLogger(__name__)

ENGINE_LOCK_KEY = 4338287153
HEARTBEAT_NAME = "intraday_engine"
LOCK_APP_NAME = "cat-intraday-engine-lock"
TICK_S = 5
HEARTBEAT_S = 15
ENGINE_LAG_S = 25
STREAM_FRESH_S = 85
STREAM_HEALTHY_AGE_S = 45
STREAM_SETTLE_S = 90
ENTRY_MAX_LAG_S = 90
FAIL_CLOSED_AFTER_S = 180
POST_SESSION_GRACE = pd.Timedelta(minutes=15)
SIP_DEADLINE_BEFORE_OPEN = pd.Timedelta(minutes=30)
MAX_CATCHUP_SESSIONS = 3
MAX_MINUTES_PER_TICK = 30
NOTIFY_QUEUE_MAX = 100
# why 5: Docker's default stop grace is 10 s (compose sets no stop_grace_period); a longer
# drain is SIGKILLed mid-send, and the tick in flight needs part of that window.
NOTIFY_DRAIN_S = 5
GROUP_RETRY_LIMIT = 3

_MINUTE = pd.Timedelta(minutes=1)
_ET = ZoneInfo("America/New_York")
_STREAM_HEARTBEAT = "market_stream"
# D-8R conditions 1-5: the stream itself is unhealthy; 6-7 are the normal wait
_STREAM_DOWN = ("stream heartbeat missing", "stream disconnected", "stream on another day",
                "stream stale", "stream settling")
_BAR_FIELDS = ("open", "high", "low", "close", "volume")


def _utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _iso(t) -> str | None:
    return _utc(t).isoformat() if t is not None else None


@dataclass(frozen=True)
class IntradayRuntime:
    group_id: UUID
    name: str
    status: str
    account_id: UUID
    strategy_key: str
    params: dict
    trade_json: dict
    cfg: ORBConfig | None
    trade: IntradayTradeSettings
    score_floor: float | None
    refused: str | None


async def load_1m_groups(db) -> list[IntradayRuntime]:
    """Every managed 1m group in (created_at, id) order. A group P5c cannot run
    is still returned, refused, so its open lots keep being managed."""
    rows = (await db.execute(
        select(StrategyGroup, SimAccount)
        .join(SimAccount, SimAccount.id == StrategyGroup.sim_account_id)
        .where(StrategyGroup.timeframe == "1m", StrategyGroup.status.in_(MANAGED_STATUSES))
        .order_by(StrategyGroup.created_at, StrategyGroup.id))).all()
    out: list[IntradayRuntime] = []
    for group, account in rows:
        base = dict(group_id=group.id, name=group.name, status=group.status,
                    account_id=account.id, strategy_key=group.strategy_key,
                    params=group.params_json, trade_json=group.trade_settings_json)
        try:
            cfg = validate_group(group)
            trade = parse_trade_settings(group.trade_settings_json, timeframe="1m") \
                or IntradayTradeSettings()
            floor = None
            if trade.entry_prob_min is not None:
                run = await db.get(BacktestRun, UUID(trade.calibration_run_id))
                problem = calibration_problem(run)
                if problem is not None:
                    raise GroupRefused(f"{group.name}: calibration run "
                                       f"{trade.calibration_run_id} unusable: {problem}")
                floor = score_threshold(run.calibration_json, trade.entry_prob_min)
                if floor is None:
                    floor = math.inf
            out.append(IntradayRuntime(**base, cfg=cfg, trade=trade, score_floor=floor,
                                       refused=None))
        except GroupRefused as e:
            logger.error("1m strategy group refused: %s", e)
            out.append(IntradayRuntime(**base, cfg=None, trade=IntradayTradeSettings(),
                                       score_floor=None, refused=str(e)))
    return out


@dataclass(frozen=True)
class StreamView:
    beat_at: pd.Timestamp
    connected: object
    period_key: str | None
    rejected: tuple
    dropped: tuple

    @classmethod
    def from_row(cls, row) -> StreamView | None:
        if row is None:
            return None
        meta = row.meta or {}
        return cls(_utc(row.last_beat_at), meta.get("connected"), meta.get("period_key"),
                   tuple(meta.get("rejected") or ()), tuple(meta.get("dropped") or ()))


def _stream_down_reason(view: StreamView | None, now, session: date) -> str | None:
    if view is None:
        return "stream heartbeat missing"
    if view.connected is not True:
        return "stream disconnected"
    if view.period_key != session.isoformat():
        return "stream on another day"
    if (now - view.beat_at).total_seconds() > STREAM_HEALTHY_AGE_S:
        return "stream stale"
    return None


def stream_wait_reason(view, t, now, session, healthy_since) -> str | None:
    """D-8R: why unrecorded minute t of an unfinished session cannot be
    processed yet, or None when it can."""
    reason = _stream_down_reason(view, now, session)
    if reason is not None:
        return reason
    if healthy_since is None or (now - healthy_since).total_seconds() < STREAM_SETTLE_S:
        return "stream settling"
    if view.beat_at < t + pd.Timedelta(seconds=STREAM_FRESH_S):
        return "waiting for flush"
    if now < t + pd.Timedelta(seconds=STREAM_FRESH_S):
        return "waiting for minute"
    return None


def closed_wait_reason(session, now, providers: dict[str, str | None]) -> tuple[str | None, bool]:
    """D-8R for a finished session: process once every existing day file is
    SIP, or regardless at the deadline (True) before the next session opens."""
    if all(p == qconfig.PROVIDER_HISTORICAL for p in providers.values() if p is not None):
        return None, False
    if now >= calendar.rth_bounds(calendar.next_session(session))[0] - SIP_DEADLINE_BEFORE_OPEN:
        return None, True
    return "waiting_sip", False


def gating_for(rt, status, shortlist, platform, stream_missing, fail_closed) -> str:
    """D-10R: the first reason this group may not enter at this minute, or "ok"."""
    if fail_closed:
        return f"fail_closed: {fail_closed}"
    if rt.refused is not None:
        return "refused"
    if status == "paused":
        return "paused"
    if status not in MANAGED_STATUSES:
        return f"blocked: status {status}"
    if not shortlist:
        return "no_watch"
    if platform is not None:
        return platform if platform.startswith("blocked:") else f"blocked: {platform}"
    if stream_missing:
        return "blocked: stream missing " + ",".join(sorted(stream_missing))
    return "ok"


async def acquire_lock(lock_engine) -> AsyncConnection | None:
    conn = await lock_engine.connect()
    conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
    got = (await conn.execute(text("select pg_try_advisory_lock(:k)"),
                              {"k": ENGINE_LOCK_KEY})).scalar()
    if not got:
        await conn.close()
        return None
    logger.info("advisory lock acquired key=%s", ENGINE_LOCK_KEY)
    return conn


def _maxrss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / 2**20 if sys.platform == "darwin" else rss / 1024


class IntradayEngine:
    def __init__(self, *, session_factory, now, journal_root, notify, replay_day=None):
        self._sf = session_factory
        self._clock = now
        self.journal_root = Path(journal_root)
        self._notify = notify
        self.replay_day = replay_day
        self.lock_conn: AsyncConnection | None = None
        self.exit_code = 0
        self.stop_after: int | None = None
        self.minutes_done = 0
        self.replay_done = False
        self._queue: asyncio.Queue | None = (
            None if replay_day is not None else asyncio.Queue(maxsize=NOTIFY_QUEUE_MAX))
        self._notify_task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None
        self._replay_t: pd.Timestamp | None = None
        self._view: StreamView | None = None
        self.healthy_since: pd.Timestamp | None = None
        self._last_beat: pd.Timestamp | None = None
        self.phase = "idle"
        self.mode: str | None = None
        self.engine_fail_closed: str | None = None
        self._alerted: set = set()
        self._clear_session()

    def _clear_session(self) -> None:
        self.session: date | None = None
        self.journal: Journal | None = None
        self.context: dict = {}
        self.rth: tuple[pd.Timestamp, pd.Timestamp] | None = None
        self.ctx: DayContext | None = None
        self._ctx_through: pd.Timestamp | None = None
        self.runtimes: list[IntradayRuntime] = []
        self.states: dict[str, GroupDayState] = {}
        self.cursors: dict[str, pd.Timestamp | None] = {}
        self.fail_closed: dict[str, str] = {}
        self.gating: dict[str, str] = {}
        self._retries: Counter = Counter()
        self._day_cache: dict = {}

    def now(self) -> pd.Timestamp:
        if self.replay_day is not None:
            t = self._replay_t if self._replay_t is not None \
                else calendar.rth_bounds(self.replay_day)[0]
            return t + pd.Timedelta(seconds=STREAM_FRESH_S)
        return _utc(self._clock())

    # --- notifications ----------------------------------------------------

    def _enqueue(self, event: str, severity: str, message: str) -> None:
        if self._queue is None:
            return
        if self._queue.full():
            dropped = self._queue.get_nowait()
            self._queue.task_done()
            logger.warning("notify queue full — dropped %s", dropped[0])
        self._queue.put_nowait((event, severity, message))

    def _alert_once(self, key, event: str, severity: str, message: str) -> None:
        if key in self._alerted:
            return
        self._alerted.add(key)
        self._enqueue(event, severity, message)

    async def _drain(self) -> None:
        while True:
            event, severity, message = await self._queue.get()
            try:
                await self._notify(event, severity, {"text": message})
            except Exception:
                logger.warning("notify %s failed", event, exc_info=True)
            finally:
                self._queue.task_done()

    def _start_notifier(self) -> None:
        if self._queue is not None and self._notify_task is None:
            self._notify_task = asyncio.create_task(self._drain())

    # --- main loop --------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        self._stop = stop
        self._start_notifier()
        try:
            while not stop.is_set():
                if self.lock_conn is not None:
                    try:
                        await self.lock_conn.execute(text("select 1"))
                    except Exception:
                        logger.error("advisory lock connection lost — exiting", exc_info=True)
                        self.exit_code = 1
                        return
                await self.tick()
                if self.replay_day is not None:
                    if self.replay_done or (self.stop_after is not None
                                            and self.minutes_done >= self.stop_after):
                        return
                    continue
                try:
                    await asyncio.wait_for(stop.wait(), TICK_S)
                except asyncio.TimeoutError:
                    pass
        finally:
            if self._queue is not None and self._notify_task is not None:
                if not self._notify_task.done():
                    try:
                        await asyncio.wait_for(self._queue.join(), NOTIFY_DRAIN_S)
                    except asyncio.TimeoutError:
                        logger.warning("notify queue not drained in %ss — %d queued alert(s) "
                                       "dropped", NOTIFY_DRAIN_S, self._queue.qsize())
                elif self._queue.qsize() > 0:
                    logger.error("notifier task is not running — %d queued alert(s) lost",
                                 self._queue.qsize())
            if self._notify_task is not None:
                self._notify_task.cancel()

    async def tick(self) -> None:
        async with self._sf() as db:
            ready = (await db.execute(
                text("select to_regclass('public.intraday_group_state')"))).scalar()
            view = None
            if ready is not None and self.replay_day is None:
                view = StreamView.from_row((await db.execute(select(HeartbeatRecord).where(
                    HeartbeatRecord.name == _STREAM_HEARTBEAT))).scalar_one_or_none())
            await db.rollback()
        now = self.now()
        if ready is None:
            self.phase = "waiting_migration"
            await self._maybe_heartbeat(now)
            return
        if self.replay_day is None:
            self._view = view
            day = self.session or now.tz_convert(_ET).date()
            if _stream_down_reason(self._view, now, day) is None:
                if self.healthy_since is None:
                    self.healthy_since = now
            else:
                self.healthy_since = None

        if self.session is None:
            S = self.replay_day if self.replay_day is not None \
                else await self._choose_session(now)
            if self.replay_day is None and now < calendar.rth_bounds(S)[0]:
                self.phase = "idle"
                await self._maybe_heartbeat(now)
                return
            if not Journal(self.journal_root, S).has_context():
                await self._start_session(S)
            else:
                await self._load_session(S)

        for _ in range(MAX_MINUTES_PER_TICK):
            if self._stop is not None and self._stop.is_set():
                break
            if self.stop_after is not None and self.minutes_done >= self.stop_after:
                break
            t = self._next_minute()
            if t > self.rth[1] - _MINUTE:
                S = self.session
                await self._end_session(S)
                self._clear_session()
                self.phase = "idle"
                if self.replay_day is not None:
                    self.replay_done = True
                break
            if self.replay_day is not None:
                self._replay_t = t
            if self.journal.has_minute(t):
                if not await self._process_minute(t):
                    break
                self.minutes_done += 1
                continue
            if not self._ready_for(t):
                break
            if not await self._process_minute(t):
                break
            self.minutes_done += 1
        await self._maybe_heartbeat(self.now())

    def _ready_for(self, t) -> bool:
        """D-8R gates for an unrecorded minute; records the phase and the
        engine-wide fail-closed when it has to wait."""
        if self.replay_day is not None:
            return True
        now = self.now()
        S = self.session
        if now < calendar.session_bounds(S)[1] + POST_SESSION_GRACE:
            reason = stream_wait_reason(self._view, t, now, S, self.healthy_since)
            if reason is None:
                return True
            if reason in _STREAM_DOWN:
                self.phase = "waiting_stream"
                if now >= t + pd.Timedelta(seconds=60 + FAIL_CLOSED_AFTER_S):
                    self.engine_fail_closed = reason
                    self._alert_once((S, reason), "data_fail_closed", "critical",
                                     f"⛔ intraday engine fail-closed ({reason}): 1m minute "
                                     f"{t} of {S} not processed")
            else:
                self.phase = self.mode or "live"
            return False
        feeds = {s: self._day(s)[0] for s in self.context["union"]}
        reason, deadline = closed_wait_reason(S, now, feeds)
        if reason is not None:
            self.phase = reason
            return False
        if deadline:
            self._alert_once((S, "non-sip"), "data_warning", "critical",
                             f"⚠️ intraday engine: catch-up of {S} used non-SIP files")
        return True

    def _mode_for(self, t) -> str:
        if self.replay_day is not None:
            return "live"
        lag = (self.now() - (t + pd.Timedelta(seconds=60))).total_seconds()
        return "catchup" if lag > ENTRY_MAX_LAG_S else "live"

    def _next_minute(self) -> pd.Timestamp:
        """The earliest minute some non-fail-closed group still has to step;
        with none left, the minute after the journal's last."""
        due = [self.rth[0] if c is None else c + _MINUTE
               for gid, c in self.cursors.items() if gid not in self.fail_closed]
        if due:
            return min(due)
        recorded = self.journal.minutes()
        return recorded[-1] + _MINUTE if recorded else self.rth[0]

    async def _choose_session(self, now) -> date:
        """D-8R session choice: finish the journal's latest session (minutes, then
        the close-out), else the next one; more than MAX_CATCHUP_SESSIONS behind
        jumps to the current session."""
        today = now.tz_convert(_ET).date()
        current = today if calendar.is_trading_day(today) and now < calendar.rth_bounds(today)[1] \
            else calendar.next_session(today)
        latest = Journal.latest_session(self.journal_root)
        if latest is None:
            candidate = current
        else:
            j = Journal(self.journal_root, latest)
            if not j.is_complete(calendar.rth_bounds(latest)[1] - _MINUTE) \
                    or await self._closeout_pending(j, latest):
                return latest
            candidate = calendar.next_session(latest)
        behind = len(calendar.sessions_in_range(candidate, current)) - 1
        if behind > MAX_CATCHUP_SESSIONS:
            self._alert_once(("skip", candidate, current), "data_warning", "critical",
                             f"⚠️ intraday engine skipped {behind} sessions "
                             f"({candidate} .. {calendar.previous_session(current)})")
            candidate = current
        return candidate

    async def _closeout_pending(self, journal: Journal, session: date) -> bool:
        if not journal.has_context():
            return False
        gids = [UUID(g) for g in journal.read_context()["groups"]]
        if not gids:
            return False
        async with self._sf() as db:
            n = (await db.execute(select(func.count()).select_from(IntradayGroupState).where(
                IntradayGroupState.group_id.in_(gids), IntradayGroupState.session_date == session,
                IntradayGroupState.session_closed_at.is_(None)))).scalar_one()
            await db.rollback()
        return n > 0

    # --- session start / rebuild -------------------------------------------

    async def _start_session(self, session) -> None:
        S = session
        rth = calendar.rth_bounds(S)
        async with self._sf() as db:
            groups = await load_1m_groups(db)
            shortlists, cash = {}, {}
            for rt in groups:
                shortlists[str(rt.group_id)] = list((await db.execute(
                    select(IntradayWatch.symbol)
                    .where(IntradayWatch.session_date == S,
                           IntradayWatch.group_id == rt.group_id)
                    .order_by(IntradayWatch.rank))).scalars().all())
                cash[str(rt.group_id)] = float((await db.get(SimAccount, rt.account_id)).cash)
            risk_pct = float((await effective_settings(db)).per_trade_risk_pct)
            await db.rollback()
        union = sorted({s for sl in shortlists.values() for s in sl})
        n = qconfig.INTRADAY_WARMUP_SESSIONS
        prior = {s: intraday_data.prior_rth(s, S, n) for s in union}
        adv = {s: intraday_data.daily_adv(s, calendar.previous_session(S)) for s in union}
        days = intraday_data.completed_sessions_before(S, n)
        context = {
            "session": S.isoformat(), "rth": [rth[0].isoformat(), rth[1].isoformat()],
            "union": union, "risk_pct": risk_pct, "adv": adv,
            "prior_providers": {s: [self._file_feed(s, d) for d in days] for s in union},
            "written_at": self.now().isoformat(),
            "groups": {str(rt.group_id): {
                "name": rt.name, "strategy_key": rt.strategy_key, "params": rt.params,
                "trade_json": rt.trade_json, "score_floor": rt.score_floor,
                "refused": rt.refused, "shortlist": shortlists[str(rt.group_id)],
                "day_start_cash": cash[str(rt.group_id)],
                "first_minute": rth[0].isoformat()} for rt in groups},
        }
        Journal(self.journal_root, S).write_context(context, prior)
        logger.info("session start %s: %d group(s), union %d", S, len(groups), len(union))
        await self._load_session(S)

    @staticmethod
    def _file_feed(symbol: str, day: date) -> str | None:
        path = store.bar_path(symbol, intraday_data.TIMEFRAME, day.isoformat())
        return store.parquet_provider(path) if path.exists() else None

    async def _load_session(self, session) -> None:
        """Rebuild the frozen session from its journal context and prior bars
        plus each group's state row; a group without a row for this session
        starts flat or fails closed on carry-over lots or moved cash."""
        S = session
        journal = Journal(self.journal_root, S)
        context = journal.read_context()
        groups = context["groups"]
        gids = [UUID(g) for g in groups]
        async with self._sf() as db:
            rows = (await db.execute(
                select(StrategyGroup.id, StrategyGroup.sim_account_id, StrategyGroup.status)
                .where(StrategyGroup.id.in_(gids))
                .order_by(StrategyGroup.created_at, StrategyGroup.id))).all() if gids else []
            await db.rollback()
        runtimes = []
        for gid, account_id, status in rows:
            g = groups[str(gid)]
            refused = g["refused"]
            cfg, reason = None, None
            try:
                trade = parse_trade_settings(g["trade_json"], timeframe="1m") \
                    or IntradayTradeSettings()
            except TradeSettingsError as e:
                trade = IntradayTradeSettings()
                reason = f"frozen trade settings no longer parse: {e}"
            if refused is None and reason is None:
                try:
                    cfg = get_spec(g["strategy_key"]).build(g["params"])
                except StrategyParamsError as e:
                    reason = f"frozen params no longer build: {e}"
            if reason is not None:
                refused = refused or f"{g['name']}: {reason}"
                logger.error("1m strategy group refused on load: %s: %s", g["name"], reason)
                self._alert_once((S, str(gid), "refused"), "data_fail_closed", "critical",
                                 f"⛔ [{g['name']}] 1m refused for {S}: {reason}")
            runtimes.append(IntradayRuntime(
                group_id=gid, name=g["name"], status=status, account_id=account_id,
                strategy_key=g["strategy_key"], params=g["params"], trade_json=g["trade_json"],
                cfg=cfg, trade=trade, score_floor=g["score_floor"], refused=refused))
        self._clear_session()
        self.session = S
        self.journal = journal
        self.context = context
        self.rth = (_utc(context["rth"][0]), _utc(context["rth"][1]))
        self.ctx = DayContext.from_prior(journal.read_prior())
        self.runtimes = runtimes
        for rt in runtimes:
            await self._load_state(rt, S, groups[str(rt.group_id)]["day_start_cash"])

    async def _load_state(self, rt: IntradayRuntime, S: date, dsc: float) -> None:
        gid = str(rt.group_id)
        async with self._sf() as db:
            row = await db.get(IntradayGroupState, rt.group_id, with_for_update=True)
            if row is not None and row.session_date == S:
                self.states[gid] = state_from_json(row.state_json)
                self.cursors[gid] = _utc(row.cursor_ts) if row.cursor_ts is not None else None
                if row.fail_closed_reason:
                    self.fail_closed[gid] = row.fail_closed_reason
                await db.rollback()
                return
            account = await db.get(SimAccount, rt.account_id)
            positions = await SimLedgerService.get_open_positions(db, rt.account_id)
            reason = None
            if positions:
                reason = "carry-over lots"
            elif float(account.cash) != dsc:
                reason = "cash moved before session start"
            state = GroupDayState(S, dsc, {}, [], {}, dsc)
            values = dict(session_date=S, cursor_ts=None, state_json=state_to_json(state),
                          session_closed_at=None, fail_closed_reason=reason,
                          minutes_live=0, minutes_catchup=0)
            if row is None:
                db.add(IntradayGroupState(group_id=rt.group_id, **values))
            else:
                for k, v in values.items():
                    setattr(row, k, v)
            await db.commit()
        self.states[gid] = state
        self.cursors[gid] = None
        if reason is not None:
            self.fail_closed[gid] = reason
            self._alert_once((S, gid, "fail"), "data_fail_closed", "critical",
                             f"⛔ [{rt.name}] 1m fail-closed for {S}: {reason}")

    # --- one minute ---------------------------------------------------------

    def _day(self, symbol: str) -> tuple[str | None, dict]:
        path = store.bar_path(symbol, intraday_data.TIMEFRAME, self.session.isoformat())
        key = (str(path), path.stat().st_mtime_ns if path.exists() else None)
        hit = self._day_cache.get(symbol)
        if hit is None or hit[0] != key:
            df = intraday_data.day_bars(symbol, self.session)
            bars = {pd.Timestamp(ts).as_unit("ns").value: {c: float(v) for c, v in zip(
                _BAR_FIELDS, vals)} for ts, *vals in zip(
                df["ts"], df["open"], df["high"], df["low"], df["close"], df["volume"])}
            hit = (key, df.attrs.get("provider"), bars)
            self._day_cache[symbol] = hit
        return hit[1], hit[2]

    async def _gating(self, now) -> dict[str, str]:
        missing = set() if self.replay_day is not None or self._view is None \
            else set(self._view.rejected) | set(self._view.dropped)
        out: dict[str, str] = {}
        async with self._sf() as db:
            statuses = dict((await db.execute(
                select(StrategyGroup.id, StrategyGroup.status).where(
                    StrategyGroup.id.in_([rt.group_id for rt in self.runtimes])))).all()) \
                if self.runtimes else {}
            platform = await platform_block_reason(db)
            for rt in self.runtimes:
                gid = str(rt.group_id)
                reason = platform
                if reason is None:
                    account = await db.get(SimAccount, rt.account_id)
                    reason = cycles.entries_blocked_reason(
                        await cycles.get_safety_state(db, account),
                        today=cycles.now_et().date())
                shortlist = self.context["groups"][gid]["shortlist"]
                out[gid] = gating_for(rt, statuses.get(rt.group_id), shortlist, reason,
                                      set(shortlist) & missing, self.fail_closed.get(gid))
            await db.rollback()
        return out

    async def _process_minute(self, t) -> bool:
        if self.journal.has_minute(t):
            bars, feeds, gating, mode = self.journal.read_minute(t)
        else:
            now = self.now()
            bars, feeds = {}, {}
            for sym in self.context["union"]:
                feed, day = self._day(sym)
                feeds[sym] = feed
                b = day.get(t.value)
                if b is not None:
                    bars[sym] = b
            gating = await self._gating(now)
            mode = self._mode_for(t)
            beat_at = None if self._view is None or self.replay_day is not None \
                else self._view.beat_at
            self.journal.append_minute(t, bars, feeds, gating, mode, beat_at, self.now())
        self.engine_fail_closed = None
        if self._ctx_through is None or t > self._ctx_through:
            if self._ctx_through != t - _MINUTE:
                for m in self.journal.minutes():
                    if (self._ctx_through is None or m > self._ctx_through) and m < t:
                        self.ctx.add_minute(m, self.journal.read_minute(m)[0])
                        self._ctx_through = m
            self.ctx.add_minute(t, bars)
            self._ctx_through = t
        self.gating = dict(gating)
        self.mode = mode
        self.phase = mode
        for rt in self.runtimes:
            gid = str(rt.group_id)
            if gid in self.fail_closed:
                continue
            cursor = self.cursors.get(gid)
            if cursor is not None and cursor >= t:
                continue
            g = gating.get(gid, "ok")
            if g.startswith("fail_closed"):
                continue
            try:
                await self._step_group(rt, t, bars, feeds, g, mode)
            except Exception as e:
                logger.exception("1m group %s failed at %s", rt.name, t)
                self._retries[(gid, t)] += 1
                if self._retries[(gid, t)] >= GROUP_RETRY_LIMIT:
                    await self._fail_group(
                        rt, f"step failed {GROUP_RETRY_LIMIT}x at {t.isoformat()}: "
                            f"{type(e).__name__}: {e}"[:500])
                    continue
                return False
        return True

    async def _fail_group(self, rt: IntradayRuntime, reason: str) -> None:
        gid = str(rt.group_id)
        async with self._sf() as db:
            row = await db.get(IntradayGroupState, rt.group_id, with_for_update=True)
            if row is None:
                logger.error("%s: intraday_group_state row vanished mid-session — re-inserted",
                             rt.name)
                cursor = self.cursors.get(gid)
                db.add(IntradayGroupState(
                    group_id=rt.group_id, session_date=self.session,
                    cursor_ts=cursor.to_pydatetime() if cursor is not None else None,
                    state_json=state_to_json(self.states[gid]), session_closed_at=None,
                    fail_closed_reason=reason, minutes_live=0, minutes_catchup=0))
            else:
                row.fail_closed_reason = reason
            await db.commit()
        self.fail_closed[gid] = reason
        self._alert_once((self.session, gid, "fail"), "data_fail_closed", "critical",
                         f"⛔ [{rt.name}] 1m fail-closed: {reason}")

    async def _step_group(self, rt, t, bars, providers, gating, mode) -> None:
        gid = str(rt.group_id)
        state = self.states[gid]
        before = state_to_json(state)
        pending_before = {p.ref: p for p in state.pending}
        shortlist = self.context["groups"][gid]["shortlist"]
        async with self._sf() as db:
            try:
                account = (await db.execute(select(SimAccount).where(
                    SimAccount.id == rt.account_id).with_for_update())).scalar_one()
                positions = await SimLedgerService.get_open_positions(db, account.id)
                check_pre(account, positions, state)
                events = step(state, self.ctx, t,
                              strategy=orb_score if rt.cfg is not None else None,
                              strategy_cfg=rt.cfg, trade=rt.trade, costs=COSTS,
                              adv=self.context["adv"], gating=gating,
                              score_floor=rt.score_floor, watched=shortlist,
                              shortlist=shortlist, rth=self.rth,
                              risk_pct=self.context["risk_pct"], mode=mode)
                await persist(db, group_id=rt.group_id, account=account, session=self.session,
                              events=events, state=state, pending_before=pending_before,
                              adv=self.context["adv"], providers=providers, mode=mode)
                check_post(account, state)
                row = await db.get(IntradayGroupState, rt.group_id, with_for_update=True)
                row.state_json = state_to_json(state)
                row.cursor_ts = t.to_pydatetime()
                if mode == "live":
                    row.minutes_live = row.minutes_live + 1
                else:
                    row.minutes_catchup = row.minutes_catchup + 1
                await db.commit()
            except BaseException:
                await db.rollback()
                self.states[gid] = state_from_json(before)
                raise
        self.cursors[gid] = t
        self._queue_fills(rt, events)

    def _queue_fills(self, rt: IntradayRuntime, events) -> None:
        buys = [e for e in events if e.kind == "fill" and e.side == "buy"]
        if buys:
            self._enqueue("fill_entry", "info", f"[{rt.name}] 1m entry " + ", ".join(
                f"{e.symbol} {e.qty:g} @ {e.eff_price:.2f}" for e in buys))
        for e in events:
            if e.kind == "fill" and e.side == "sell":
                event, severity = ("stop_hit", "warning") if e.reason == "hard_stop" \
                    else ("fill_exit", "info")
                self._enqueue(event, severity, f"[{rt.name}] 1m exit {e.symbol} {e.qty:g} @ "
                                               f"{e.eff_price:.2f} ({e.reason})")

    # --- session end ----------------------------------------------------------

    async def _end_session(self, session) -> None:
        S = session
        for rt in self.runtimes:
            gid = str(rt.group_id)
            dsc = self.context["groups"][gid]["day_start_cash"]
            async with self._sf() as db:
                row = await db.get(IntradayGroupState, rt.group_id, with_for_update=True)
                if row is None or row.session_date != S or row.session_closed_at is not None:
                    await db.rollback()
                    continue
                fills = (await db.execute(select(IntradayEvent.side, IntradayEvent.reason).where(
                    IntradayEvent.group_id == rt.group_id, IntradayEvent.session_date == S,
                    IntradayEvent.kind == "fill"))).all()
                account = (await db.execute(select(SimAccount).where(
                    SimAccount.id == rt.account_id).with_for_update())).scalar_one()
                positions = await SimLedgerService.get_open_positions(db, account.id)
                end_cash = float(account.cash)
                failed = row.fail_closed_reason
                db.add(StrategyGroupRun(
                    group_id=rt.group_id, cycle="intraday", session_date=S, seq=0,
                    outcome="fail_closed" if failed else "ok",
                    meta={"session": S.isoformat(), "cursor": _iso(row.cursor_ts),
                          "day_start_cash": dsc, "end_cash": end_cash,
                          "pnl": round(end_cash - dsc, 2),
                          "entries": sum(1 for side, _ in fills if side == "buy"),
                          "exits": dict(Counter(r for side, r in fills if side == "sell")),
                          "minutes_live": row.minutes_live,
                          "minutes_catchup": row.minutes_catchup,
                          "fail_closed_reason": failed}))
                if not failed and not positions:
                    await SimLedgerService.snapshot(db, account, S, {}, positions=[],
                                                    equity=float(account.cash))
                row.session_closed_at = self.now().to_pydatetime()
                await db.commit()
        Journal.prune(self.journal_root, 90)
        logger.info("session end %s", S)

    # --- heartbeat ------------------------------------------------------------

    async def _maybe_heartbeat(self, now) -> None:
        if self._last_beat is None or (now - self._last_beat).total_seconds() >= HEARTBEAT_S:
            await self._heartbeat()

    async def _heartbeat(self) -> None:
        from app.tasks.quant_tasks import _beat

        now = self.now()
        self._last_beat = now
        lag = None
        cursor = None
        if self.session is not None and self.rth is not None:
            recorded = self.journal.minutes()
            cursor = recorded[-1].isoformat() if recorded else None
            t = self._next_minute()
            if t <= self.rth[1] - _MINUTE:
                lag = max(0.0, round((now - (t + pd.Timedelta(seconds=60))).total_seconds(), 1))
        groups = {}
        for rt in self.runtimes:
            gid = str(rt.group_id)
            state = self.states.get(gid)
            groups[rt.name] = {"cursor": _iso(self.cursors.get(gid)),
                               "gating": self.gating.get(gid),
                               "fail_closed": self.fail_closed.get(gid),
                               "lots": len(state.lots) if state else 0,
                               "pending": len(state.pending) if state else 0}
        meta = {"phase": self.phase,
                "session": self.session.isoformat() if self.session else None,
                "cursor": cursor, "lag_s": lag, "mode": self.mode,
                "fail_closed": self.engine_fail_closed,
                "stream_beat_age_s": (None if self._view is None else
                                      round((now - self._view.beat_at).total_seconds(), 1)),
                "union_n": len(self.context.get("union") or []), "groups": groups}
        async with self._sf() as db:
            await _beat(db, HEARTBEAT_NAME, **meta)
            await db.commit()


async def _replay_summary(engine: IntradayEngine) -> str:
    gids = [rt.group_id for rt in engine.runtimes] or [
        UUID(g) for g in Journal(engine.journal_root, engine.replay_day).read_context()["groups"]]
    async with engine._sf() as db:
        rows = (await db.execute(select(IntradayEvent.kind).where(
            IntradayEvent.group_id.in_(gids),
            IntradayEvent.session_date == engine.replay_day))).scalars().all() if gids else []
        await db.rollback()
    recorded = Journal(engine.journal_root, engine.replay_day).minutes()
    label = "REPLAY_DONE" if engine.replay_done else "REPLAY_STOPPED"
    return (f"{label} session={engine.replay_day.isoformat()} "
            f"cursor={recorded[-1].isoformat() if recorded else None} groups={len(gids)} "
            f"events={len(rows)} fills={sum(1 for k in rows if k == 'fill')} "
            f"MAXRSS_MB={_maxrss_mb():.0f}")


async def _amain(*, journal_root: Path, replay_day: date | None, stop_after: int | None) -> int:
    from app.celery_database import CeleryAsyncSessionLocal
    from app.config import settings
    from app.modules.notifications.service import notify

    lock_engine = create_async_engine(
        settings.DATABASE_URL, poolclass=NullPool,
        connect_args={"server_settings": {"application_name": LOCK_APP_NAME}})
    try:
        lock_conn = await acquire_lock(lock_engine)
        if lock_conn is None:
            logger.error("advisory lock held by another engine — exiting")
            return 1
        engine = IntradayEngine(session_factory=CeleryAsyncSessionLocal,
                                now=lambda: pd.Timestamp.now(tz="UTC"),
                                journal_root=journal_root, notify=notify,
                                replay_day=replay_day)
        engine.lock_conn = lock_conn
        engine.stop_after = stop_after
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        try:
            await engine.run(stop)
        finally:
            await lock_conn.close()
        if engine.exit_code == 0 and replay_day is not None:
            print(await _replay_summary(engine), flush=True)
        return engine.exit_code
    finally:
        await lock_engine.dispose()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="1m intraday engine (P5c)")
    ap.add_argument("--replay-day", type=date.fromisoformat, default=None)
    ap.add_argument("--journal-root", default=None)
    ap.add_argument("--stop-after", type=int, default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    import app.models_registry  # noqa: F401
    from app.config import settings

    if IntradayCostModel().commission_per_share != 0:
        logger.error("IntradayCostModel charges commission; the sim ledger does not — refusing")
        return 2
    live_root = qconfig.INTRADAY_ROOT / "journal"
    if args.replay_day is None:
        if args.journal_root is not None or args.stop_after is not None:
            logger.error("--journal-root and --stop-after are replay-only")
            return 3
        return asyncio.run(_amain(journal_root=live_root, replay_day=None, stop_after=None))
    url = make_url(settings.DATABASE_URL)
    if (url.host or "").lower() in ("postgres", "cat_postgres") or url.port == 5433 \
            or url.database == "cloudaitrading":
        logger.error("replay refuses the live database (%s:%s/%s)", url.host, url.port,
                     url.database)
        return 3
    if args.journal_root is None or Path(args.journal_root).resolve() == live_root.resolve():
        logger.error("replay needs a --journal-root other than the live journal")
        return 3
    return asyncio.run(_amain(journal_root=Path(args.journal_root), replay_day=args.replay_day,
                              stop_after=args.stop_after))


if __name__ == "__main__":
    sys.exit(main())
