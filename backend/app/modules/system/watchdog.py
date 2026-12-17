"""Pipeline watchdog — detects a dead/wedged Celery worker and alerts.

Born from the 2026-07-01 incident: both worker children froze mid-task, the
main process still answered `celery inspect ping`, Beat kept publishing, and
for 3 days every surface looked green (containers Up, /api/health 200) while
10.5k tasks piled up and zero decisions were written. `ping` proves the main
process is alive, not that work is being consumed — so this watchdog runs in
the BACKEND process (which survives a wedged worker) and checks the two
signals that cannot lie:

  1. Broker queue depth — a stalled worker piles up Beat's publishes past
     QUEUE_DEPTH_ALERT within ~1.5h.
  2. Quant heartbeats — worker liveness, RTH stop monitoring, and the nightly
     signal cycle measured against its last EXPECTED session run.
  3. Market data coverage — the realtime 1min writer's heartbeat inside the
     session window, and any file last night's EOD SIP correction could not fix.
  4. Sim-ledger invariants — every open lot must carry a usable stop.
  5. News ingest — the news.cycle heartbeat, and the age of the newest stored
     Alpaca article (a green heartbeat over a wedged cursor, 2026-11-05).

Alerts go to Telegram (already wired for signals/orders) with a per-check
cooldown, and are always logged at ERROR for the container logs.
"""

import asyncio
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.config import settings
from app.modules.notifications import TelegramNotifier

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 300  # every 5 minutes
QUEUE_DEPTH_ALERT = 200  # ~1.5h of Beat publishing with nothing consuming
ALERT_COOLDOWN_SECONDS = 6 * 3600  # per-check re-alert throttle

_last_alert_at: dict[str, float] = {}


async def _alert(check: str, message: str, *, cooldown: float = ALERT_COOLDOWN_SECONDS) -> None:
    """Log the problem and Telegram it, at most once per cooldown per check.

    The cooldown is stamped only after a send that actually succeeded — the old
    stamp-then-send order swallowed the next 6 hours of an outage whenever the
    first attempt failed, which is exactly when the alert matters."""
    logger.error("WATCHDOG %s: %s", check, message)
    now = time.monotonic()
    last = _last_alert_at.get(check)
    if last is not None and now - last < cooldown:
        return
    try:
        # Plain text (no parse_mode): alert bodies carry task names like
        # position_cycle whose underscores 400 Telegram's Markdown parser.
        sent = await TelegramNotifier().send_message(
            f"🚨 Pipeline watchdog — {check}\n{message}", parse_mode=None
        )
    except Exception as e:  # alerting must never take the watchdog down
        logger.error("Watchdog failed to send Telegram alert: %s", e)
        return
    if sent:
        _last_alert_at[check] = time.monotonic()


async def _check_queue_depth() -> None:
    import redis.asyncio as aioredis

    client = aioredis.from_url(
        settings.CELERY_BROKER_URL,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    try:
        depth = await client.llen("celery")
    finally:
        await client.aclose()

    if depth > QUEUE_DEPTH_ALERT:
        await _alert(
            "queue backlog",
            f"{depth} tasks queued (alert threshold {QUEUE_DEPTH_ALERT}). "
            f"The Celery worker is likely wedged or down — check "
            f"`docker logs cat_celery_worker` and restart it.",
        )
    else:
        logger.debug("Watchdog queue depth OK: %s", depth)


# _check_decision_freshness was deleted in the R1 review fix round (#21): it
# monitored the retired crypto analysis pipeline — its producers no longer
# exist, so it could only false-alert (legacy rows) or stay silently dead.
# v3 liveness lives in _check_quant_heartbeats below.


# --- R1-5 quant-era checks (2026-07-30) -------------------------------------
# The v3 sim platform's liveness truth lives in the heartbeats table (written by
# quant.* tasks) and the sim ledger. These are the two-layer watchdog's INNER
# layer; the outer layer is an external ping service (optional until VPS).

WORKER_HEARTBEAT_STALE = 5 * 60          # quant.heartbeat runs every 60s
POSITION_CYCLE_STALE_RTH = 20 * 60       # runs every 5 min during RTH
SIGNAL_CYCLE_GRACE = 2 * 3600            # slack after the scheduled 21:30 UTC run


async def _check_quant_heartbeats() -> None:
    from app.database import AsyncSessionLocal
    from app.modules.simledger.models import HeartbeatRecord

    async with AsyncSessionLocal() as db:
        rows = {r.name: r for r in (
            await db.execute(select(HeartbeatRecord))).scalars().all()}

    now = time.time()
    try:
        from quant.data import calendar as qcal
        from app.modules.simledger.cycles import in_rth, now_et as _now_et
        now_et = _now_et()
        in_session = in_rth(now_et, open_grace_min=10)
    except Exception:
        now_et, in_session = None, False

    worker = rows.get("worker")
    if worker is None:
        # a row that was never written is not evidence of health: if the worker
        # died before its first beat, `worker is not None` alerted on nothing
        if in_session:
            await _alert(
                "worker heartbeat stale",
                "quant.heartbeat has NEVER written a row and the market is open — "
                "the worker is wedged or down. This is the 07-01 failure mode; "
                "restart cat_celery_worker.",
            )
    elif now - worker.last_beat_at.timestamp() > WORKER_HEARTBEAT_STALE:
        await _alert(
            "worker heartbeat stale",
            f"quant.heartbeat last wrote {(now - worker.last_beat_at.timestamp()) / 60:.0f}m "
            f"ago (limit {WORKER_HEARTBEAT_STALE // 60}m) — the worker is wedged or "
            f"down. This is the 07-01 failure mode; restart cat_celery_worker.",
        )

    if now_et is None:
        return  # calendar unavailable — heartbeat ages alone still covered above

    # 10-min open grace: the first position_cycle beat lands ~09:35-09:40 ET
    if in_session:
        pc = rows.get("position_cycle")
        if pc is None or now - pc.last_beat_at.timestamp() > POSITION_CYCLE_STALE_RTH:
            age = "never" if pc is None else f"{(now - pc.last_beat_at.timestamp()) / 60:.0f}m ago"
            await _alert(
                "position cycle stale",
                f"Market is OPEN but quant.position_cycle last ran {age} — open sim "
                f"positions have NO stop monitoring right now.",
            )

    # review #28: measure against the last EXPECTED run (previous session's
    # 21:30 UTC + grace), not a fixed wall-clock age — a fixed 26h false-alerts
    # every Monday and post-holiday morning.
    sc = rows.get("signal_cycle")
    if sc is not None:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        probe = now_et.date()
        expected = None
        for _ in range(10):     # walk back to the newest session whose run is due
            if qcal.is_trading_day(probe):
                run_at = _dt(probe.year, probe.month, probe.day, 21, 30,
                             tzinfo=_tz.utc).timestamp() + SIGNAL_CYCLE_GRACE
                if run_at <= now:
                    expected = run_at
                    break
            probe = probe - _td(days=1)
        if expected is not None and sc.last_beat_at.timestamp() < expected - SIGNAL_CYCLE_GRACE:
            await _alert(
                "signal cycle missed",
                f"quant.signal_cycle last completed "
                f"{(now - sc.last_beat_at.timestamp()) / 3600:.0f}h ago and the "
                f"latest scheduled run is overdue — no fresh recommendations/"
                f"exit management. Check beat + worker logs.",
            )


# 方案 Phase 8: the realtime writer beats every 15s; a restart takes ~60s, so 3
# minutes of silence during the session is a real outage, not a redeploy.
MARKET_STREAM_STALE = 3 * 60
EOD_CORRECTION_GRACE = 3600      # slack after the scheduled 01:30 UTC run
# why 24h: the eod task already notifies this symbol list at 01:30Z and partial
# rows are retried next session, so a re-alert only helps if still broken a day later.
EOD_INCOMPLETE_COOLDOWN = 24 * 3600


async def _check_market_stream() -> None:
    """Realtime bar coverage: the WS writer's heartbeat during the session
    window, and whether last night's EOD SIP correction left the previous
    session's files uncorrected."""
    from app.database import AsyncSessionLocal
    from app.modules.market.models import MarketDataFile
    from app.modules.simledger.models import HeartbeatRecord
    from quant import config as qconfig
    from quant.data import calendar as qcal
    from quant.data import eod_correction as qeod

    now = time.time()
    now_utc = datetime.now(timezone.utc)
    day = now_utc.astimezone(ZoneInfo("America/New_York")).date()
    open_ts, close_ts = qeod.session_window(day)
    in_session = (qcal.is_trading_day(day)
                  and open_ts.to_pydatetime() <= now_utc < close_ts.to_pydatetime())

    async with AsyncSessionLocal() as db:
        beat = (await db.execute(
            select(HeartbeatRecord).where(HeartbeatRecord.name == "market_stream")
        )).scalar_one_or_none()

        if in_session:
            age = None if beat is None else now - beat.last_beat_at.timestamp()
            if age is None or age > MARKET_STREAM_STALE:
                await _alert(
                    "market stream stale",
                    f"Session is open but the market_stream heartbeat is "
                    f"{'missing' if age is None else f'{age / 60:.0f}m old'} "
                    f"(limit {MARKET_STREAM_STALE // 60}m) — today's 1min bars are "
                    f"NOT being recorded; restart cat_market_stream.",
                )
            else:
                _last_alert_at.pop("market stream stale", None)
        else:
            _last_alert_at.pop("market stream stale", None)

        corrected_day = qcal.previous_session(day)
        # a file still stamped alpaca:iex is an EOD run that never happened —
        # it looks perfectly healthy on status alone
        bad = list((await db.execute(
            select(MarketDataFile.symbol, MarketDataFile.status,
                   MarketDataFile.provider).where(
                MarketDataFile.timeframe == "1min",
                MarketDataFile.period_key == corrected_day.isoformat(),
                (MarketDataFile.status.in_(("stale", "partial"))
                 | (MarketDataFile.provider != qconfig.PROVIDER_HISTORICAL)))
        )).all())

        eod_beat = (await db.execute(
            select(HeartbeatRecord).where(
                HeartbeatRecord.name == "market_eod_correction")
        )).scalar_one_or_none()

    from datetime import datetime as _dt

    session = qeod.last_completed_session(now_utc)
    expected = None
    if session is not None:
        # the correction for session S runs 01:30 UTC the next calendar day
        expected = _dt(session.year, session.month, session.day, 1, 30,
                       tzinfo=timezone.utc).timestamp() + 86400
    if expected is not None and now >= expected + EOD_CORRECTION_GRACE:
        if eod_beat is None or eod_beat.last_beat_at.timestamp() < expected:
            age = ("never" if eod_beat is None
                   else f"{(now - eod_beat.last_beat_at.timestamp()) / 3600:.0f}h ago")
            await _alert(
                "eod correction missed",
                f"market.eod_correction last ran {age} and the run due for "
                f"session {session} is overdue — that session's 1min bars are "
                f"still on the IEX feed. Check beat + worker logs.",
            )
        else:
            _last_alert_at.pop("eod correction missed", None)

    if bad:
        await _alert(
            "eod correction incomplete",
            f"{corrected_day}: {len(bad)} 1min files left uncorrected — "
            + ", ".join(f"{sym} ({status if status != 'ok' else prov})"
                        for sym, status, prov in bad[:10])
            + ". Re-run: docker compose exec market-stream python -m "
            f"quant.data.eod_correction --date {corrected_day}",
            cooldown=EOD_INCOMPLETE_COOLDOWN,
        )
    else:
        _last_alert_at.pop("eod correction incomplete", None)


async def _check_stream_rejected() -> None:
    """Symbols the IEX stream refused: a live heartbeat reporting rejected names
    or an effective cap below the configured one means 1m shortlists may be
    cut. A stale or missing heartbeat is _check_market_stream's alert."""
    from app.database import AsyncSessionLocal
    from app.modules.simledger.models import HeartbeatRecord
    from quant import config as qconfig

    async with AsyncSessionLocal() as db:
        beat = (await db.execute(
            select(HeartbeatRecord).where(HeartbeatRecord.name == "market_stream")
        )).scalar_one_or_none()
    if beat is None or time.time() - beat.last_beat_at.timestamp() > MARKET_STREAM_STALE:
        return
    meta = beat.meta or {}
    rejected = meta.get("rejected") or []
    cap = meta.get("cap_effective")
    if rejected or (cap is not None and cap < qconfig.STREAM_SYMBOL_CAP):
        await _alert(
            "stream rejected symbols",
            f"IEX stream cap_effective {cap} (configured {qconfig.STREAM_SYMBOL_CAP}); "
            f"rejected {len(rejected)}: {', '.join(rejected[:10]) or '-'} — 1m "
            f"shortlists may be cut. Check docker logs cat_market_stream | grep -iE "
            f"'error|405'; a restart resets the cap.",
        )
    else:
        _last_alert_at.pop("stream rejected symbols", None)


INTRADAY_SHORTLIST_LEAD = 3600   # the watch list must be done an hour before the open


async def _check_intraday_nightly() -> None:
    """From an hour before today's open until the close: with any active 1m
    group, intraday.nightly must have finished today's watch lists — otherwise
    those groups have nothing to trade or stream."""
    from app.database import AsyncSessionLocal
    from app.modules.simledger.models import HeartbeatRecord
    from app.modules.strategy_groups.models import StrategyGroup
    from quant.data import calendar as qcal

    check = "intraday shortlist missing"
    now_utc = datetime.now(timezone.utc)
    day = now_utc.astimezone(ZoneInfo("America/New_York")).date()
    if not qcal.is_trading_day(day):
        _last_alert_at.pop(check, None)
        return
    o, c = qcal.rth_bounds(day)
    if not o.timestamp() - INTRADAY_SHORTLIST_LEAD <= now_utc.timestamp() < c.timestamp():
        _last_alert_at.pop(check, None)
        return

    async with AsyncSessionLocal() as db:
        n = (await db.execute(
            select(func.count()).select_from(StrategyGroup).where(
                StrategyGroup.status == "active", StrategyGroup.timeframe == "1m")
        )).scalar_one()
        beat = (await db.execute(
            select(HeartbeatRecord).where(HeartbeatRecord.name == "intraday_nightly")
        )).scalar_one_or_none()
    if n == 0:
        _last_alert_at.pop(check, None)
        return
    meta = (beat.meta if beat is not None else None) or {}
    if meta.get("session") != day.isoformat() or meta.get("done") is not True:
        await _alert(
            check,
            f"{n} active 1m group(s) but intraday.nightly has not finished the watch "
            f"list for {day} (heartbeat session {meta.get('session')}, done "
            f"{meta.get('done')}) — check cat_celery_bulk / cat_celery_beat logs",
        )
    else:
        _last_alert_at.pop(check, None)


INTRADAY_ENGINE_STALE = 180
INTRADAY_ENGINE_BEHIND = 300


async def _check_intraday_engine() -> None:
    """In RTH with any managed 1m group: the 1m engine's heartbeat must be
    fresh, not behind, and not fail-closed. No heartbeat row means the engine
    was never deployed, which is not an outage."""
    from app.database import AsyncSessionLocal
    from app.modules.simledger.cycles import in_rth
    from app.modules.simledger.models import HeartbeatRecord
    from app.modules.strategy_groups.models import MANAGED_STATUSES, StrategyGroup

    stale, behind, failed = ("intraday engine stale", "intraday engine behind",
                             "intraday engine fail-closed")
    if not in_rth(open_grace_min=5):
        for check in (stale, behind, failed):
            _last_alert_at.pop(check, None)
        return

    async with AsyncSessionLocal() as db:
        n = (await db.execute(
            select(func.count()).select_from(StrategyGroup).where(
                StrategyGroup.status.in_(MANAGED_STATUSES), StrategyGroup.timeframe == "1m")
        )).scalar_one()
        beat = (await db.execute(
            select(HeartbeatRecord).where(HeartbeatRecord.name == "intraday_engine")
        )).scalar_one_or_none()
    if n == 0 or beat is None:
        for check in (stale, behind, failed):
            _last_alert_at.pop(check, None)
        return
    age = time.time() - beat.last_beat_at.timestamp()
    if age > INTRADAY_ENGINE_STALE:
        await _alert(stale, f"no intraday_engine heartbeat for {age:.0f}s with {n} managed 1m "
                            f"group(s) — docker logs cat_intraday_engine")
    else:
        _last_alert_at.pop(stale, None)
    meta = beat.meta or {}
    lag = meta.get("lag_s") or 0
    if lag > INTRADAY_ENGINE_BEHIND:
        await _alert(behind, f"intraday engine is {lag:.0f}s behind the minute "
                             f"(phase {meta.get('phase')}, cursor {meta.get('cursor')})")
    else:
        _last_alert_at.pop(behind, None)
    reasons = ([f"engine: {meta['fail_closed']}"] if meta.get("fail_closed") else []) + [
        f"{name}: {g['fail_closed']}" for name, g in sorted((meta.get("groups") or {}).items())
        if (g or {}).get("fail_closed")]
    if reasons:
        await _alert(failed, "intraday engine fail-closed — " + "; ".join(reasons))
    else:
        _last_alert_at.pop(failed, None)


# why 2h: the bulk worker runs concurrency 1 and is shared with universe_sync (up
# to ~75 min, 2026-11-06 took 48 min), during which news.cycle messages expire
# unconsumed; 2h clears that plus one 15-min beat period
NEWS_CYCLE_STALE = 2 * 3600
# why 12h: the largest natural gap between Alpaca articles over 35 days was ~4h
# (weekend nights) and the news consumers run nightly
NEWS_INGEST_STALE = 12 * 3600


async def _check_news_cycle() -> None:
    """news.cycle on the bulk worker: the heartbeat must be fresh and the newest
    stored Alpaca article must be recent. No heartbeat row, or a disabled feed,
    is not an outage."""
    from app.database import AsyncSessionLocal
    from app.modules.news.models import NewsItemSource
    from app.modules.simledger.models import HeartbeatRecord

    stale, ingest = "news cycle stale", "news ingest stale"
    async with AsyncSessionLocal() as db:
        beat = (await db.execute(
            select(HeartbeatRecord).where(HeartbeatRecord.name == "news_cycle")
        )).scalar_one_or_none()
        newest = (await db.execute(
            select(func.max(NewsItemSource.published_at))
            .where(NewsItemSource.provider == "alpaca")
        )).scalar()
    meta = (beat.meta if beat is not None else None) or {}
    if beat is None or meta.get("disabled"):
        for check in (stale, ingest):
            _last_alert_at.pop(check, None)
        return
    now = time.time()
    age = now - beat.last_beat_at.timestamp()
    if age > NEWS_CYCLE_STALE:
        await _alert(stale, f"no news_cycle heartbeat for {age / 60:.0f}m (limit "
                            f"{NEWS_CYCLE_STALE // 60}m) — the bulk worker is not consuming "
                            f"queue news; docker logs cat_celery_bulk")
    else:
        _last_alert_at.pop(stale, None)
    lag = None if newest is None else now - newest.timestamp()
    if lag is not None and lag > NEWS_INGEST_STALE:
        await _alert(ingest, f"newest Alpaca article is {lag / 3600:.0f}h old (limit "
                             f"{NEWS_INGEST_STALE // 3600}h); last tick fetched "
                             f"{meta.get('fetched')} new {meta.get('new')} truncated "
                             f"{meta.get('truncated')} resumed_at_cursor "
                             f"{meta.get('resumed_at_cursor')} fetch_error "
                             f"{meta.get('fetch_error')} — the 2026-11-05 failure mode: "
                             f"cursor wedged or feed/key broken; docker logs cat_celery_bulk")
    else:
        _last_alert_at.pop(ingest, None)


OVERNIGHT_STALE = 30 * 60


async def _check_overnight_collect() -> None:
    """Inside an overnight quote window (20:00-04:00 ET) that opened 30 minutes
    ago or more, the overnight_collect heartbeat must belong to this night and
    report a successful tick (last_ok_at) within 30 minutes. Known gap: a stall
    in the 04:00-05:00 ET bar tail is not reported."""
    from app.database import AsyncSessionLocal
    from app.modules.simledger.models import HeartbeatRecord
    from quant.data import overnight

    check = "overnight collect stale"
    now = time.time()
    night = overnight.overnight_trade_date(datetime.fromtimestamp(now, timezone.utc))
    if night is None or now - overnight.night_bounds(night)[0].timestamp() < OVERNIGHT_STALE:
        _last_alert_at.pop(check, None)
        return

    async with AsyncSessionLocal() as db:
        beat = (await db.execute(
            select(HeartbeatRecord).where(HeartbeatRecord.name == "overnight_collect")
        )).scalar_one_or_none()
    meta = (beat.meta if beat is not None else None) or {}
    last_ok = meta.get("last_ok_at")
    age = None if last_ok is None else now - datetime.fromisoformat(last_ok).timestamp()
    if beat is None:
        reason = "heartbeat missing"
    elif meta.get("night") != night.isoformat():
        reason = f"heartbeat is for night {meta.get('night')}"
    elif age is None:
        reason = "no successful tick yet"
    elif age > OVERNIGHT_STALE:
        reason = f"last successful tick {age / 60:.0f}m ago"
    else:
        _last_alert_at.pop(check, None)
        return
    await _alert(check, f"night {night}: {reason} (limit {OVERNIGHT_STALE // 60}m, last_error "
                        f"{meta.get('last_error')}) — overnight quotes/bars are not being "
                        f"collected; docker logs cat_celery_worker")


async def _check_sim_stops() -> None:
    """TOP-severity: every open sim lot must carry a usable stop — a lot without
    one has NO exit protection (the internal analog of 'every position has a
    live stop order at the broker')."""
    from app.database import AsyncSessionLocal
    from app.modules.simledger.models import SimPosition

    async with AsyncSessionLocal() as db:
        bad = list((await db.execute(
            select(SimPosition.symbol).where(
                SimPosition.status == "open",
                (SimPosition.stop.is_(None)) | (SimPosition.stop <= 0))
        )).scalars().all())
    if bad:
        await _alert(
            "OPEN POSITION WITHOUT STOP",
            f"Open sim lots with no usable stop: {', '.join(bad)} — exit "
            f"protection is missing; investigate immediately.",
        )


async def run_watchdog() -> None:
    """Background loop; started from the FastAPI lifespan, cancelled on shutdown."""
    logger.info(
        "Pipeline watchdog started (every %ss: queue depth > %s, quant "
        "heartbeats, sim stops)",
        CHECK_INTERVAL_SECONDS,
        QUEUE_DEPTH_ALERT,
    )
    checks = (
        ("queue", _check_queue_depth),
        ("quant heartbeats", _check_quant_heartbeats),
        ("market stream", _check_market_stream),
        ("stream rejected", _check_stream_rejected),
        ("intraday nightly", _check_intraday_nightly),
        ("intraday engine", _check_intraday_engine),
        ("news cycle", _check_news_cycle),
        ("overnight collect", _check_overnight_collect),
        ("sim stops", _check_sim_stops),
    )
    while True:
        for name, check in checks:
            try:
                await check()
            except Exception as e:
                logger.warning("Watchdog %s check failed: %s", name, e)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
