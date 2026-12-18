"""pool.refresh — every 15 minutes on the bulk worker: build the B observation
pool (strategy lab P8 §4) for the due 3-hour label, once.

Every beat re-decides from the pool log: a label already in
``{root}/{session}.parquet`` returns "done" at once, so a slot dropped by
``expires`` is built by a later beat of the same 3 hours. The news since the
history cursor (minus an overlap, never before the label's 24-hour window — a
gap left behind is the backfill CLI's) is fetched first and appended to the news
history whatever happens next. A fetch error or a truncated fetch, an
incomplete panel or a failed build writes no pool rows for the label — the
previous label stays the latest — and records why in the ``pool_refresh``
heartbeat; so does a soft time limit (``status="timeout"``). The reserved
names are resolve_watch's 1m holdings, 1m shortlists and configured stream
symbols (SPY/QQQ). ``in_rth_cap`` is only a mark here: B has no group yet, so
there are no B holdings and nothing is written to ``intraday_watch`` (P8 WU-D).
Never raises.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded

from app.celery_database import CeleryAsyncSessionLocal
from app.config import settings
from app.modules.news import alpaca_news, history
from app.tasks.quant_tasks import _beat, _run_async
from quant import config
from quant.data.overnight import _write_atomic
from quant.engine import pool

logger = logging.getLogger(__name__)

BEAT_NAME = "pool_refresh"
ROOT: Path = config.DATA_ROOT / "pool"
COLUMNS = ("built_at", "label", "as_of", "effective_from", "rank", "symbol", "source",
           "news_count", "adv_usd", "in_rth_cap")
RESERVED_TIERS = ("held_1m", "shortlist_1m", "configured")


def _fetch(start, end):
    return alpaca_news.fetch(start, end, max_pages=settings.NEWS_MAX_PAGES_PER_TICK,
                             timeout=settings.NEWS_HTTP_TIMEOUT_SECONDS)


def liquid_universe(session: date) -> tuple[date, pd.Series]:
    """The liquid set L for ``session`` as (as_of, code -> adv_usd): the B
    screener on the previous session, capped at the latest complete panel."""
    from quant.data import calendar, panel, screen
    from quant.engine import screener

    latest = panel.latest_complete()
    if latest is None:
        raise screen.PanelIncomplete("no complete panel session")
    as_of = min(calendar.previous_session(session), latest)
    codes = screen.run_screen(screener.parse_spec(pool.B_SCREENER), as_of).pool
    if not codes:
        return as_of, pd.Series(dtype="float64")
    return as_of, screen.rank_values("adv_usd", pool.ADV_WINDOW, as_of, codes)


def _labels(path: Path) -> pd.Series:
    if not path.exists():
        return pd.Series(dtype="datetime64[ns, UTC]")
    return pd.to_datetime(pd.read_parquet(path, columns=["label"])["label"], utc=True)


def latest_symbols(session: date, root: Path = ROOT, n: int = pool.STREAM_CAP) -> list[str]:
    """The top ``n`` names of the session's latest label, by rank."""
    path = Path(root) / f"{session.isoformat()}.parquet"
    if not path.exists():
        return []
    df = pd.read_parquet(path, columns=["label", "rank", "symbol"])
    if df.empty:
        return []
    df = df[df["label"] == df["label"].max()].sort_values("rank")
    return df["symbol"].head(n).tolist()


def build(label: pd.Timestamp, session: date, *, source, liquid, sp500, news_root: Path,
          p: pool.PoolParams) -> tuple[pd.DataFrame, int]:
    """The label's pool rows and how many reserved names they were capped against."""
    from quant.data import registry

    as_of, adv = liquid(session)
    hi = label - pd.Timedelta(minutes=p.news_lag_minutes)
    news = history.read(hi - pd.Timedelta(hours=p.news_window_hours), hi, root=news_root)
    counts = pool.news_counts(news, label, adv.index, p)
    candidates = pool.rank_candidates(counts, adv, sp500(as_of), p)
    kept, _ = registry.resolve_watch(source, session=session)
    reserved = {e.symbol for e in kept if e.tier in RESERVED_TIERS}
    rows = pool.apply_cap(candidates, (), reserved, p)
    built_at = pd.Timestamp.now(tz="UTC")
    effective = pool.effective_from(label, p)
    df = pd.DataFrame([{"built_at": built_at, "label": label, "as_of": as_of,
                        "effective_from": effective, "rank": i, "symbol": c.symbol,
                        "source": c.source, "news_count": c.news_count,
                        "adv_usd": c.adv_usd, "in_rth_cap": fits}
                       for i, (c, fits) in enumerate(rows, 1)], columns=list(COLUMNS))
    return df, len(reserved)


def _append_label(path: Path, label: pd.Timestamp, rows: pd.DataFrame) -> bool:
    """Append one label's rows unless the label is already there; False if it was."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / ".lock", "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if (_labels(path) == label).any():
            return False
        old = pd.read_parquet(path) if path.exists() else None
        _write_atomic(path, rows if old is None else pd.concat([old, rows], ignore_index=True))
    return True


async def run_refresh(db, *, now, source, fetch, liquid, sp500, root: Path = ROOT,
                      news_root: Path = history.ROOT,
                      p: pool.PoolParams = pool.PoolParams()) -> str:
    """One beat: skip a label already built, otherwise fetch the news since the
    history cursor, build the label's pool and append it to the pool log."""
    label = pool.due_label(now)
    session = pool.target_session(label)
    path = Path(root) / f"{session.isoformat()}.parquet"
    if (_labels(path) == label).any():
        return "done"
    meta = {"label": label.isoformat(), "session": session.isoformat()}

    window_start = label - pd.Timedelta(minutes=p.news_lag_minutes, hours=p.news_window_hours)
    last = history.cursor(root=news_root)
    overlap = pd.Timedelta(minutes=settings.NEWS_POLL_OVERLAP_MINUTES)
    start = window_start if last is None else max(window_start, last - overlap)
    items, truncated, error = await asyncio.to_thread(fetch, start.to_pydatetime(),
                                                      pd.Timestamp(now).to_pydatetime())
    added = await asyncio.to_thread(history.append_items, items, root=news_root)
    meta.update(news_from=start.isoformat(), news_items=len(items), news_rows=added,
                truncated=truncated, fetch_error=error)
    if error or truncated:
        status = "fetch_error" if error else "truncated"
        await _beat(db, BEAT_NAME, **meta, status=status, error=error or "truncated")
        return status

    from quant.data.screen import PanelIncomplete

    try:
        rows, reserved = await asyncio.to_thread(build, label, session, source=source,
                                                 liquid=liquid, sp500=sp500,
                                                 news_root=news_root, p=p)
    except PanelIncomplete as e:
        await _beat(db, BEAT_NAME, **meta, status="pending", error=str(e)[:200])
        return "pending"
    except SoftTimeLimitExceeded:
        raise
    except Exception as e:
        logger.exception("pool.refresh build failed for %s", label)
        await _beat(db, BEAT_NAME, **meta, status="error",
                    error=f"{type(e).__name__}: {e}"[:200])
        return "error"
    if rows.empty:
        await _beat(db, BEAT_NAME, **meta, status="empty", error="no candidates")
        return "empty"
    if not await asyncio.to_thread(_append_label, path, label, rows):
        return "done"
    await _beat(db, BEAT_NAME, **meta, status="ok", error=None,
                as_of=rows["as_of"].iloc[0].isoformat(), candidates=len(rows),
                news_names=int((rows["source"] == "news").sum()),
                in_rth_cap=int(rows["in_rth_cap"].sum()), reserved=reserved)
    return "ok"


async def record_timeout(db, *, now) -> None:
    label = pool.due_label(now)
    await _beat(db, BEAT_NAME, label=label.isoformat(),
                session=pool.target_session(label).isoformat(), status="timeout",
                error="timeout")
    await db.commit()


async def _record_timeout() -> None:
    async with CeleryAsyncSessionLocal() as db:
        await record_timeout(db, now=datetime.now(timezone.utc))


async def _pool_refresh() -> str:
    try:
        from quant.data import registry, universe

        async with CeleryAsyncSessionLocal() as db:
            result = await run_refresh(db, now=datetime.now(timezone.utc), source=registry,
                                       fetch=_fetch, liquid=liquid_universe,
                                       sp500=universe.constituents_set_on)
            await db.commit()
        return result
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        logger.exception("pool.refresh failed")
        return "error"


@shared_task(name="pool.refresh", soft_time_limit=600, time_limit=660)
def pool_refresh():
    try:
        return _run_async(_pool_refresh())
    except SoftTimeLimitExceeded:
        logger.warning("pool.refresh hit its soft time limit")
        try:
            _run_async(_record_timeout())
        except Exception:
            logger.exception("pool.refresh: recording the timeout failed")
        return "timeout"
