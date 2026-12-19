"""Alpaca news history on disk for the B pool (strategy lab P8 §4) — the one
source the live pool and its backtest both count from.

One row per (article id, symbol) — ``id, created_at, updated_at, symbol,
n_symbols, source`` — in ``{root}/{YYYY-MM}.parquet`` by UTC created_at month.
A row already on disk is never replaced (first-seen version wins), so a later
edit of an article cannot change what a past count saw. Writers serialise on
``{root}/../_locks/news_hist.lock``.

The backfill CLI walks UTC days oldest first, marks each finished day in
``{root}/_done.json``, retries a day whose fetch errored after each of
``RETRY_SLEEPS_S``, and stops at a day still erroring or truncated, so a re-run
resumes there:

    python -m app.modules.news.history --start 2026-04-29 --end 2026-12-17 [--rpm 120] [--root PATH]
"""

from __future__ import annotations

import argparse
import fcntl
import json
import sys
import time
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from app.modules.news import alpaca_news
from quant import config
from quant.data.overnight import _write_atomic, _write_text_atomic

ROOT: Path = config.DATA_ROOT / "news_hist"
COLUMNS = ("id", "created_at", "updated_at", "symbol", "n_symbols", "source")
KEYS = ["id", "symbol"]
DONE_FILE = "_done.json"
DAY_MAX_PAGES = 1000
TIMEOUT_S = 20.0
RETRY_SLEEPS_S = (30, 120, 300)


def lock_path(root: Path = ROOT) -> Path:
    return Path(root).parent / "_locks" / "news_hist.lock"


@contextmanager
def _locked(root: Path):
    path = lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _ts(value):
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return pd.NaT
    if ts is pd.NaT or ts.tzinfo is None:
        return pd.NaT
    return ts.tz_convert("UTC")


def _frame(items) -> pd.DataFrame:
    rows = []
    for it in items:
        if not isinstance(it, dict):
            continue
        raw_id, created = it.get("id"), _ts(it.get("created_at"))
        if (isinstance(raw_id, bool) or not isinstance(raw_id, (int, str))
                or not isinstance(it.get("symbols"), list) or created is pd.NaT):
            continue
        symbols = list(dict.fromkeys(str(s).upper() for s in it["symbols"]))
        rows += [{"id": str(raw_id), "created_at": created,
                  "updated_at": _ts(it.get("updated_at")), "symbol": s,
                  "n_symbols": len(symbols), "source": it.get("source")}
                 for s in symbols]
    df = pd.DataFrame(rows, columns=list(COLUMNS))
    for col in ("created_at", "updated_at"):
        df[col] = pd.to_datetime(df[col], utc=True)
    df["n_symbols"] = df["n_symbols"].astype("int64")
    return df.drop_duplicates(KEYS, keep="first")


def append_items(items, *, root: Path = ROOT) -> int:
    """Append Alpaca news items; returns the number of new (id, symbol) rows."""
    df = _frame(items)
    if df.empty:
        return 0
    root = Path(root)
    added = 0
    with _locked(root):
        root.mkdir(parents=True, exist_ok=True)
        months = df["created_at"].dt.strftime("%Y-%m")
        for month, part in df.groupby(months):
            path = root / f"{month}.parquet"
            old = pd.read_parquet(path) if path.exists() else None
            merged = part if old is None else pd.concat([old, part], ignore_index=True)
            merged = merged.drop_duplicates(KEYS, keep="first")
            new = len(merged) - (0 if old is None else len(old))
            if new:
                _write_atomic(path, merged.sort_values(["created_at", "id", "symbol"],
                                                       ignore_index=True))
            added += new
    return added


def _month_paths(root: Path) -> list[Path]:
    return sorted(Path(root).glob("[0-9][0-9][0-9][0-9]-[0-9][0-9].parquet"))


def read(start, end, *, root: Path = ROOT) -> pd.DataFrame:
    """Every row whose month overlaps [start, end] (callers filter the instant)."""
    lo = pd.Timestamp(start).tz_convert("UTC").strftime("%Y-%m")
    hi = pd.Timestamp(end).tz_convert("UTC").strftime("%Y-%m")
    parts = [pd.read_parquet(p) for p in _month_paths(root) if lo <= p.stem <= hi]
    if not parts:
        return _frame([])
    return pd.concat(parts, ignore_index=True)


def cursor(*, root: Path = ROOT) -> pd.Timestamp | None:
    """The newest created_at on disk."""
    for path in reversed(_month_paths(root)):
        df = pd.read_parquet(path, columns=["created_at"])
        if not df.empty:
            return pd.Timestamp(df["created_at"].max()).tz_convert("UTC")
    return None


def _read_done(root: Path) -> set[str]:
    try:
        return set(json.loads((Path(root) / DONE_FILE).read_text()))
    except (OSError, ValueError):
        return set()


def _paced_opener(rpm: int, stats: dict, sleep, clock):
    last: list[float] = []

    def opener(request, timeout=None):
        if last:
            sleep(max(0.0, 60.0 / rpm - (clock() - last[0])))
        last[:] = [clock()]
        stats["requests"] += 1
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except Exception:
            stats["api_errors"] += 1
            raise

    return opener


def backfill(start: date, end: date, *, root: Path = ROOT, rpm: int = 120,
             fetch=alpaca_news.fetch, opener=None, sleep=time.sleep,
             clock=time.monotonic, log=lambda *_: None) -> dict:
    """Fetch every UTC day in [start, end] not yet in ``_done.json``, oldest
    first, at most ``rpm`` requests a minute. A day is marked done only after a
    complete, error-free fetch is on disk. A fetch error refetches the whole day
    after each of ``RETRY_SLEEPS_S``; a day still erroring, or truncated, stops
    the run."""
    root = Path(root)
    stats = {"days": 0, "skipped": 0, "requests": 0, "api_errors": 0, "items": 0,
             "rows": 0, "retries": 0, "stopped": None}
    opener = opener or _paced_opener(rpm, stats, sleep, clock)
    done = _read_done(root)
    day = start
    while day <= end:
        if day.isoformat() in done:
            stats["skipped"] += 1
            day += timedelta(days=1)
            continue
        lo = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        for attempt in range(len(RETRY_SLEEPS_S) + 1):
            items, truncated, error = fetch(lo, lo + timedelta(days=1), max_pages=DAY_MAX_PAGES,
                                            timeout=TIMEOUT_S, opener=opener, sleep=sleep)
            rows = append_items(items, root=root)
            stats["items"] += len(items)
            stats["rows"] += rows
            if not error or attempt == len(RETRY_SLEEPS_S):
                break
            stats["retries"] += 1
            log(f"{day} retry {attempt + 1} after {error}")
            sleep(RETRY_SLEEPS_S[attempt])
        if error or truncated:
            stats["stopped"] = f"{day}: {error or 'truncated'}"
            break
        with _locked(root):
            done = _read_done(root) | {day.isoformat()}
            root.mkdir(parents=True, exist_ok=True)
            _write_text_atomic(root / DONE_FILE, json.dumps(sorted(done)))
        stats["days"] += 1
        log(f"{day} items={len(items)} rows={rows}")
        day += timedelta(days=1)
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Backfill Alpaca news history for the B pool")
    ap.add_argument("--start", required=True, type=date.fromisoformat)
    ap.add_argument("--end", required=True, type=date.fromisoformat)
    ap.add_argument("--rpm", type=int, default=120)
    ap.add_argument("--root", default=str(ROOT))
    args = ap.parse_args(argv)
    today = datetime.now(timezone.utc).date()
    if args.end >= today or args.start > args.end:
        print(f"refusing {args.start}..{args.end}: end must be before today (UTC {today})",
              file=sys.stderr)
        return 2
    stats = backfill(args.start, args.end, root=Path(args.root), rpm=args.rpm,
                     log=lambda msg: print(msg, flush=True))
    print(f"STATS {json.dumps(stats, sort_keys=True)}", flush=True)
    return 0 if stats["stopped"] is None else 1


if __name__ == "__main__":
    sys.exit(main())
