"""Point-in-time S&P 500 constituents (design §4.6, D3).

Source: fja05680/sp500 — a public CSV of `date,tickers` snapshots recording the
index membership on each change date (1996-present). Using the as-of membership
(not today's) is what prevents survivorship bias in the backtest.

The CSV is cached under cat-data/universe/ with its source URL + snapshot date
recorded alongside (D3 requirement). If the download ever fails and no cache
exists, callers must treat it as an OPEN ISSUE and NOT silently fall back to
today's list.

Upstream lags the index by weeks, so the tracked quant/data/sp500_overlay.csv
(one add/remove per row, with source URL) extends it past its last snapshot.
Every overlay row is applied at its effective date, `announced` ones included:
an announced change that S&P later cancels must be edited out of the file by hand.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path

import pandas as pd

from quant import config

_SOURCE_URL = (
    "https://raw.githubusercontent.com/fja05680/sp500/master/"
    "S%26P%20500%20Historical%20Components%20%26%20Changes%20(Updated).csv"
)
_CSV_PATH = config.UNIVERSE_DIR / "sp500_changes.csv"
_META_PATH = config.UNIVERSE_DIR / "sp500_changes.source.json"
_OVERLAY_PATH = Path(__file__).with_name("sp500_overlay.csv")
_OVERLAY_COLUMNS = ["effective_date", "action", "ticker", "reason", "source_url", "confidence"]
_OVERLAY_CONFIDENCE = {"confirmed", "single-source", "announced"}
_TICKER_RE = re.compile(r"^[A-Z]+(\.[A-Z])?$")

logger = logging.getLogger(__name__)


def download_constituents(*, force: bool = False) -> None:
    """Fetch + cache the constituents changelog CSV (idempotent)."""
    if _CSV_PATH.exists() and not force:
        return
    config.UNIVERSE_DIR.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(_SOURCE_URL, timeout=30) as resp:
        raw = resp.read()
    if raw[:3] == b"404" or len(raw) < 1000:
        raise RuntimeError(f"S&P500 constituents download looks wrong ({len(raw)} bytes)")
    _CSV_PATH.write_bytes(raw)
    _META_PATH.write_text(json.dumps({
        "source_url": _SOURCE_URL,
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
        "bytes": len(raw),
    }, indent=2))


@lru_cache(maxsize=1)
def _changes() -> pd.DataFrame:
    """Load the changelog as (date -> frozenset of tickers), sorted by date."""
    if not _CSV_PATH.exists():
        download_constituents()
    df = pd.read_csv(_CSV_PATH)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df = df.sort_values("date").reset_index(drop=True)
    df["members"] = df["tickers"].apply(lambda s: frozenset(str(s).split(",")))
    return _apply_overlay(df[["date", "members"]], _OVERLAY_PATH)


def _apply_overlay(ch: pd.DataFrame, overlay_path: Path) -> pd.DataFrame:
    """Append one snapshot per overlay date after the last upstream snapshot.

    Rows on or before the upstream end are ignored (upstream wins once it catches
    up) and logged for pruning. Any row that cannot be applied cleanly raises
    instead of being skipped."""
    ov = pd.read_csv(overlay_path, dtype=str, keep_default_na=False)
    missing = [c for c in _OVERLAY_COLUMNS if c not in ov.columns]
    if missing:
        raise ValueError(f"sp500 overlay: missing column(s) {missing} in {overlay_path}")
    upstream_end = ch["date"].iloc[-1]
    by_date: dict[date, list] = {}
    stale: list[str] = []
    for r in ov.itertuples(index=False):
        label = f"{r.effective_date} {r.action} {r.ticker}"
        try:
            eff = date.fromisoformat(r.effective_date)
        except ValueError:
            raise ValueError(
                f"sp500 overlay: unparseable effective_date in row {label!r}") from None
        if r.action not in ("add", "remove"):
            raise ValueError(f"sp500 overlay: unknown action in row {label!r}")
        if r.confidence not in _OVERLAY_CONFIDENCE:
            raise ValueError(f"sp500 overlay: unknown confidence {r.confidence!r} in row {label!r}")
        ticker = r.ticker.strip()
        if not _TICKER_RE.match(ticker):
            raise ValueError(f"sp500 overlay: malformed ticker {r.ticker!r} in row {label!r}")
        if eff <= upstream_end:
            stale.append(label)
        else:
            by_date.setdefault(eff, []).append((r.action, ticker))
    if stale:
        logger.warning("sp500 overlay: %d row(s) on/before upstream end %s ignored, prune: %s",
                       len(stale), upstream_end, "; ".join(stale))
    members = set(ch["members"].iloc[-1])
    extra = []
    for eff in sorted(by_date):
        for action, ticker in by_date[eff]:
            if action == "add":
                if ticker in members:
                    raise ValueError(f"sp500 overlay: {eff} add {ticker} is already a member")
                members.add(ticker)
            else:
                if ticker not in members:
                    raise ValueError(f"sp500 overlay: {eff} remove {ticker} is not a member")
                members.remove(ticker)
        extra.append({"date": eff, "members": frozenset(members)})
    if not extra:
        return ch
    return pd.concat([ch, pd.DataFrame(extra)], ignore_index=True)


@lru_cache(maxsize=8192)
def constituents_set_on(d: date) -> frozenset[str]:
    """S&P500 members as of date d, cached per date — fast enough to call once
    per simulated day (the B3 point-in-time gate)."""
    ch = _changes()
    prior = ch[ch["date"] <= d]
    if prior.empty:
        return frozenset()
    return prior.iloc[-1]["members"]


def constituents_on(d: date | str) -> list[str]:
    """S&P500 members as of date d (latest snapshot with snapshot_date <= d)."""
    return sorted(constituents_set_on(pd.Timestamp(d).date()))


def all_symbols_in_range(start: date | str, end: date | str) -> list[str]:
    """Union of every ticker that was a member at any point in [start, end].

    This is the survivorship-bias-free backfill scope: include names that were
    later removed/delisted, because the strategy would have traded them then.
    """
    start = pd.Timestamp(start).date()
    end = pd.Timestamp(end).date()
    ch = _changes()
    # snapshots active during the window: those with date <= end, plus the one
    # active at `start` (last snapshot <= start).
    union: set[str] = set()
    active_at_start = ch[ch["date"] <= start]
    if not active_at_start.empty:
        union |= set(active_at_start.iloc[-1]["members"])
    for _, row in ch[(ch["date"] > start) & (ch["date"] <= end)].iterrows():
        union |= set(row["members"])
    return sorted(union)


def rank_by_liquidity(symbols: list[str], *, window: int = config.LIQUIDITY_WINDOW,
                      bars_reader=None) -> list[tuple[str, float]]:
    """Rank symbols by their trailing-`window` average SHARE volume, descending.
    bars_reader(symbol) -> daily DataFrame (defaults to the Parquet store);
    injectable for tests. Symbols with < window bars are dropped."""
    if bars_reader is None:
        from quant.data import store

        def bars_reader(symbol: str) -> pd.DataFrame:
            return store.read_bars(symbol, "daily")
    out: list[tuple[str, float]] = []
    for s in symbols:
        df = bars_reader(s)
        if df is None or len(df) < window:
            continue
        out.append((s, float(df["volume"].tail(window).mean())))
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def top_liquid(symbols: list[str], pct: float = config.LIQUIDITY_TOP_PCT, *,
               window: int = config.LIQUIDITY_WINDOW, bars_reader=None) -> list[str]:
    """The top `pct` of `symbols` by trailing average share volume (v3.1). The
    analyzed universe — the full index is still synced so this ranking stays
    fresh, but only this slice (+ watchlist) is scanned."""
    ranked = rank_by_liquidity(symbols, window=window, bars_reader=bars_reader)
    if not ranked:
        return []
    k = max(1, round(len(ranked) * pct))
    return [s for s, _ in ranked[:k]]


def normalize_for_alpaca(symbol: str) -> str:
    """Map dataset ticker punctuation to Alpaca's convention (class shares use a
    dot in the dataset, e.g. BRK.B; Alpaca also uses a dot). Left as a single
    hook so backfill can adjust if a symbol 404s."""
    return symbol.strip().upper()
