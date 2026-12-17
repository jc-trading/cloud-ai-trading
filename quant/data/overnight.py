"""Overnight (Blue Ocean, 20:00-04:00 ET) data collector — strategy lab P8 §5.

A night belongs to the XNYS session that follows it: ET >= 20:00 -> tomorrow,
ET < 04:00 -> today, and a night whose session is not a trading day does not
exist (Sunday 20:00 collects, Friday 20:00 does not).

Every tick polls the latest quotes on the real-time ``overnight`` feed; once
at least 15 minutes of 1Min bars are past the 15-minute delay, the historical
bars come from ``boats`` (``overnight`` refuses history) starting 15 minutes
before a cursor, so a missed tick loses no bars and a bar boats publishes late
is re-read (rows dedupe on ``(symbol, ts)``). Bars may trail until 05:00 ET to
close out the night. Files live under ``{root}/{session}/`` and never enter the
bar store: the EOD correction rewrites the 04:00-20:00 day files and would drop
them. A non-blocking flock on ``{root}/{session}/.lock`` lets one tick at a
time write; an overlapping tick skips as busy.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time as _time
from dataclasses import dataclass
from datetime import date, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from quant import config
from quant.data import calendar

_ET = ZoneInfo("America/New_York")

ROOT: Path = config.DATA_ROOT / "overnight"
MAX_SYMBOLS = 30
NIGHT_OPEN_ET = time(20, 0)
NIGHT_CLOSE_ET = time(4, 0)
BAR_DELAY = pd.Timedelta(minutes=16)
BAR_BATCH = pd.Timedelta(minutes=15)
BAR_OVERLAP = pd.Timedelta(minutes=15)
BAR_TAIL = pd.Timedelta(minutes=60)
RETRY_WAITS_S = (1.0, 3.0)

QUOTE_COLUMNS = ("polled_at", "symbol", "quote_ts", "bid", "ask", "bid_size", "ask_size")
BAR_COLUMNS = ("ts", "symbol", "open", "high", "low", "close", "volume", "trade_count", "vwap")


@dataclass
class TickResult:
    night: date
    state: dict
    fatal: str | None = None
    busy: bool = False


def _utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def overnight_trade_date(now) -> date | None:
    et = _utc(now).tz_convert(_ET)
    if et.time() >= NIGHT_OPEN_ET:
        session = et.date() + timedelta(days=1)
    elif et.time() < NIGHT_CLOSE_ET:
        session = et.date()
    else:
        return None
    return session if calendar.is_trading_day(session) else None


def collect_night(now) -> date | None:
    """The night a tick at ``now`` works on: the quote window, or the 60-minute
    bar tail after 04:00 ET."""
    return overnight_trade_date(now) or overnight_trade_date(_utc(now) - BAR_TAIL)


def night_bounds(session: date) -> tuple[pd.Timestamp, pd.Timestamp]:
    start = pd.Timestamp.combine(session - timedelta(days=1), NIGHT_OPEN_ET).tz_localize(_ET)
    end = pd.Timestamp.combine(session, NIGHT_CLOSE_ET).tz_localize(_ET)
    return start.tz_convert("UTC"), end.tz_convert("UTC")


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_atomic(path: Path, df: pd.DataFrame) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        with open(tmp, "wb") as f:
            df.to_parquet(f, index=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def _write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        with open(tmp, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def _append(path: Path, rows: pd.DataFrame, keys: list[str] | None = None) -> int:
    if rows.empty:
        return 0
    old = pd.read_parquet(path) if path.exists() else None
    merged = rows if old is None else pd.concat([old, rows], ignore_index=True)
    if keys:
        merged = merged.drop_duplicates(keys, keep="last").sort_values(keys, ignore_index=True)
    _write_atomic(path, merged)
    return len(merged) - (0 if old is None else len(old))


def _fatal(exc: BaseException) -> bool:
    try:
        status = getattr(exc, "status_code", None)
    except Exception:
        status = None
    return status in (401, 403) or "invalid feed" in str(exc).lower()


def _call(fn, sleep):
    for attempt in range(len(RETRY_WAITS_S) + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt == len(RETRY_WAITS_S) or _fatal(exc):
                raise
            sleep(RETRY_WAITS_S[attempt])


def _quote_frame(polled_at: pd.Timestamp, quotes: dict) -> pd.DataFrame:
    rows = [{"polled_at": polled_at, "symbol": sym, "quote_ts": _utc(q.timestamp),
             "bid": float(q.bid_price), "ask": float(q.ask_price),
             "bid_size": float(q.bid_size), "ask_size": float(q.ask_size)}
            for sym, q in sorted((quotes or {}).items())]
    df = pd.DataFrame(rows, columns=list(QUOTE_COLUMNS))
    for col in ("polled_at", "quote_ts"):
        df[col] = pd.to_datetime(df[col], utc=True)
    return df


def _bar_frame(bars, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    df = getattr(bars, "df", None)
    if df is None or len(df) == 0:
        return pd.DataFrame(columns=list(BAR_COLUMNS))
    df = df.reset_index().rename(columns={"timestamp": "ts"})
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    df = df[(df["ts"] >= start) & (df["ts"] < end)]
    return df.reindex(columns=list(BAR_COLUMNS)).reset_index(drop=True)


def _read_state(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def night_symbols(night: date, root: Path = ROOT) -> list[str]:
    state = _read_state(Path(root) / night.isoformat() / "state.json") or {}
    return list(state.get("symbols") or [])


def collect_tick(now, *, client, symbols, root: Path = ROOT, sleep=_time.sleep) -> TickResult | None:
    """One collector tick: the latest-quote poll (before 04:00 ET) and, when a
    15-minute batch is past the bar delay, the boats bars from cursor - 15m to
    floor(now - 16m). The two requests fail independently; the cursor only
    advances once its bars are on disk. Returns None outside every night, and a
    busy result (nothing written) while another tick of the night holds the lock."""
    now = _utc(now)
    night = collect_night(now)
    if night is None:
        return None
    folder = Path(root) / night.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".lock", "w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            state = _read_state(folder / "state.json") or {}
            return TickResult(night=night, state=state, busy=True)
        return _collect_locked(now, night, folder, client, symbols, sleep)


def _collect_locked(now, night, folder, client, symbols, sleep) -> TickResult:
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest
    from alpaca.data.timeframe import TimeFrame

    start, end = night_bounds(night)
    symbols = sorted({s.upper() for s in symbols})[:MAX_SYMBOLS]
    state = _read_state(folder / "state.json") or {
        "night": night.isoformat(), "cursor": start.isoformat(), "polls_ok": 0,
        "polls_err": 0, "quote_rows": 0, "bar_rows": 0, "last_error": None}
    state["symbols"] = symbols
    fatal = None

    def failed(kind: str, exc: Exception) -> None:
        nonlocal fatal
        state["polls_err"] += 1
        state["last_error"] = f"{now.isoformat()} {kind}: {type(exc).__name__}: {exc}"[:300]
        if _fatal(exc):
            fatal = state["last_error"]

    if symbols and now < end:
        req = StockLatestQuoteRequest(symbol_or_symbols=symbols, feed=DataFeed.OVERNIGHT)
        try:
            quotes = _call(lambda: client.get_stock_latest_quote(req), sleep)
            state["quote_rows"] += _append(folder / "quotes.parquet", _quote_frame(now, quotes))
            state["polls_ok"] += 1
        except Exception as exc:
            failed("quotes", exc)

    cursor = _utc(state["cursor"])
    bar_end = min(now.floor("min") - BAR_DELAY, end)
    if symbols and bar_end > cursor and bar_end >= min(cursor + BAR_BATCH, end):
        bar_start = max(cursor - BAR_OVERLAP, start)
        req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame.Minute,
                               start=bar_start.to_pydatetime(), end=bar_end.to_pydatetime(),
                               feed=DataFeed.BOATS, adjustment=Adjustment.RAW)
        try:
            bars = _call(lambda: client.get_stock_bars(req), sleep)
            state["bar_rows"] += _append(folder / "bars.parquet",
                                         _bar_frame(bars, bar_start, bar_end),
                                         keys=["symbol", "ts"])
            state["cursor"] = bar_end.isoformat()
            state["polls_ok"] += 1
        except Exception as exc:
            failed("bars", exc)

    _write_text_atomic(folder / "state.json", json.dumps(state, sort_keys=True))
    return TickResult(night=night, state=state, fatal=fatal)
