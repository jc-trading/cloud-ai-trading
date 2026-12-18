"""market.overnight_collect — every minute on the main worker (default queue):
one tick of the overnight collector (quant.data.overnight, strategy lab P8 §5).
Outside a night and its 60-minute bar tail it returns "idle" without touching
the DB or disk. Never raises: a soft time limit returns "timeout" after a short
beat on a fresh session (``last_error="timeout"``), and the orphaned collector
thread keeps the night's flock, so the next tick returns "busy"
(``last_error="busy"``) until it finishes.

The symbols are the top 30 of the latest label in the B pool log for the
night's session (P8 WU-B); without one, the stream's confirmed subscriptions
from the ``market_stream`` heartbeat; while the stream reports none either, the
night's last list in ``state.json``. An auth or feed refusal alerts
once per night (``alerted``), and so does a night with no list at all
(``alerted_nosym``); a flag is set only after the notify was delivered.
``last_ok_at`` is the night's last tick that finished, not busy and not refused,
with at least one request succeeding (``polls_ok`` above the previous beat's);
every beat of the night carries it and the pipeline watchdog alerts when it
goes stale.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded

from app.celery_database import CeleryAsyncSessionLocal
from app.tasks.quant_tasks import _beat, _beat_meta, _notify, _run_async

logger = logging.getLogger(__name__)

BEAT_NAME = "overnight_collect"
STREAM_BEAT = "market_stream"


def _client():
    from quant.data.providers import alpaca_rest

    return alpaca_rest._client()


async def run_collect(db, *, now, client_fn, root, pool_root, notify) -> str:
    from quant.data import overnight

    from app.tasks import pool_tasks

    night = overnight.collect_night(now)
    if night is None:
        return "idle"
    prev = await _beat_meta(db, BEAT_NAME)
    alerted, alerted_nosym = prev.get("alerted"), prev.get("alerted_nosym")
    same_night = prev.get("night") == night.isoformat()
    last_ok_at = prev.get("last_ok_at") if same_night else None
    subscribed = list((await _beat_meta(db, STREAM_BEAT)).get("subscribed") or [])
    await db.commit()
    symbols = (pool_tasks.latest_symbols(night, pool_root) or subscribed
               or overnight.night_symbols(night, root))
    if not symbols:
        if alerted_nosym != night.isoformat() and await notify(
                f"⚠️ overnight_collect has no symbols for night {night}",
                event="data_warning", severity="warning"):
            alerted_nosym = night.isoformat()
        await _beat(db, BEAT_NAME, night=night.isoformat(), symbols_n=0, last_error="no symbols",
                    alerted=alerted, alerted_nosym=alerted_nosym, last_ok_at=last_ok_at)
        await db.commit()
        return "no symbols"

    res = await asyncio.to_thread(overnight.collect_tick, now, client=client_fn(),
                                  symbols=symbols, root=root)
    if res.fatal and alerted != res.night.isoformat() and await notify(
            f"⚠️ overnight_collect refused for night {res.night}: {res.fatal}",
            event="data_warning", severity="warning"):
        alerted = res.night.isoformat()
    s = res.state
    baseline = prev.get("polls_ok", 0) if same_night else 0
    if not res.busy and not res.fatal and s.get("polls_ok", 0) > baseline:
        last_ok_at = now.isoformat()
    await _beat(db, BEAT_NAME, night=res.night.isoformat(), polls_ok=s.get("polls_ok", 0),
                polls_err=s.get("polls_err", 0), quote_rows=s.get("quote_rows", 0),
                bar_rows=s.get("bar_rows", 0), symbols_n=len(s.get("symbols") or []),
                last_error="busy" if res.busy else s.get("last_error"), alerted=alerted,
                alerted_nosym=alerted_nosym, last_ok_at=last_ok_at)
    await db.commit()
    return "busy" if res.busy else "fatal" if res.fatal else "ok"


async def record_timeout(db, *, now) -> None:
    from quant.data import overnight

    night = overnight.collect_night(now)
    if night is None:
        return
    prev = await _beat_meta(db, BEAT_NAME)
    if prev.get("night") == night.isoformat():
        meta = {**prev, "last_error": "timeout"}
    else:
        meta = {"night": night.isoformat(), "last_error": "timeout", "last_ok_at": None,
                "alerted": prev.get("alerted"), "alerted_nosym": prev.get("alerted_nosym")}
    await _beat(db, BEAT_NAME, **meta)
    await db.commit()


async def _record_timeout() -> None:
    async with CeleryAsyncSessionLocal() as db:
        await record_timeout(db, now=datetime.now(timezone.utc))


async def _overnight_collect() -> str:
    try:
        from quant.data import overnight

        from app.tasks import pool_tasks

        async with CeleryAsyncSessionLocal() as db:
            return await run_collect(db, now=datetime.now(timezone.utc), client_fn=_client,
                                     root=overnight.ROOT, pool_root=pool_tasks.ROOT,
                                     notify=_notify)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        logger.exception("market.overnight_collect failed")
        return "error"


@shared_task(name="market.overnight_collect", soft_time_limit=45, time_limit=55)
def overnight_collect():
    try:
        return _run_async(_overnight_collect())
    except SoftTimeLimitExceeded:
        logger.warning("market.overnight_collect hit its soft time limit")
        try:
            _run_async(_record_timeout())
        except Exception:
            logger.exception("market.overnight_collect: recording the timeout failed")
        return "timeout"
