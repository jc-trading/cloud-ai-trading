"""The B group's observation pool — strategy lab P8 §4. Pure: no I/O.

A label every 3 hours (ET 00/03/.../21) picks up to ``overnight_cap`` names for
its target session S out of the liquid set L (``B_SCREENER`` on as_of): first
the ``news_slots`` names with at least ``news_min_count`` distinct news items
created in (T - lag - window, T - lag] that mention at most
``news_max_symbols`` symbols (by count, ADV, symbol), then the point-in-time
S&P 500 members of L by ADV. ``apply_cap`` marks which of them fit the
30-symbol stream after the layers ``registry.resolve_watch`` serves first.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from zoneinfo import ZoneInfo

import pandas as pd

from quant.data import calendar

_ET = ZoneInfo("America/New_York")

LABEL_EVERY_HOURS = 3
EVENING_FROM_HOUR = 18
STREAM_CAP = 30
ADV_WINDOW = 20
B_SCREENER = {"rules": [
    {"field": "market_cap", "op": ">=", "value": 2e9},
    {"field": "adv_usd", "window": ADV_WINDOW, "op": ">=", "value": 5e7},
    {"field": "price", "op": ">=", "value": 5},
]}


@dataclass(frozen=True)
class PoolParams:
    cap: int = 16
    overnight_cap: int = 30
    news_slots: int = 9
    news_window_hours: int = 24
    news_lag_minutes: int = 15
    news_max_symbols: int = 3
    news_min_count: int = 2
    activation_delay_minutes: int = 10


@dataclass(frozen=True)
class Candidate:
    symbol: str
    source: str
    news_count: int
    adv_usd: float


def _utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def due_label(now) -> pd.Timestamp:
    et = _utc(now).tz_convert(_ET)
    hour = et.hour - et.hour % LABEL_EVERY_HOURS
    return pd.Timestamp.combine(et.date(), time(hour)).tz_localize(_ET).tz_convert("UTC")


def target_session(label_ts) -> date:
    et = _utc(label_ts).tz_convert(_ET)
    day = et.date()
    if et.hour >= EVENING_FROM_HOUR or not calendar.is_trading_day(day):
        return calendar.next_session(day)
    return day


def effective_from(label_ts, p: PoolParams = PoolParams()) -> pd.Timestamp:
    """When a label's pool may first be traded in RTH: label + activation delay,
    never before its target session opens (09 -> 09:30, 12 -> 12:10, 18 -> next open)."""
    open_ts = calendar.rth_bounds(target_session(label_ts))[0]
    return max(_utc(label_ts) + pd.Timedelta(minutes=p.activation_delay_minutes), _utc(open_ts))


def news_counts(news: pd.DataFrame, asof, universe, p: PoolParams = PoolParams()) -> pd.Series:
    """Distinct news ids per symbol of ``universe`` created in
    (asof - lag - window, asof - lag], counting only items that mention at most
    ``news_max_symbols`` symbols; symbols under ``news_min_count`` are dropped.
    ``news`` has one row per (id, symbol) with ``created_at`` and ``n_symbols``."""
    hi = _utc(asof) - pd.Timedelta(minutes=p.news_lag_minutes)
    lo = hi - pd.Timedelta(hours=p.news_window_hours)
    if news.empty:
        return pd.Series(dtype="int64", name="news_count")
    ts = pd.to_datetime(news["created_at"], utc=True)
    keep = ((ts > lo) & (ts <= hi) & (news["n_symbols"] <= p.news_max_symbols)
            & news["symbol"].isin(set(universe)))
    counts = news.loc[keep].groupby("symbol")["id"].nunique()
    return counts[counts >= p.news_min_count].astype("int64").rename("news_count")


def rank_candidates(counts: pd.Series, adv: pd.Series, sp500,
                    p: PoolParams = PoolParams()) -> list[Candidate]:
    """``news_slots`` news names (count desc, ADV desc, symbol), then S&P 500
    members of the liquid set ``adv`` (code -> adv_usd) by ADV desc, deduped,
    at most ``overnight_cap``."""
    adv = adv.dropna()
    news = sorted((s for s in counts.index if s in adv.index),
                  key=lambda s: (-int(counts[s]), -float(adv[s]), s))[:p.news_slots]
    out = [Candidate(s, "news", int(counts[s]), float(adv[s])) for s in news]
    picked = set(news)
    members = sorted((s for s in adv.index if s in set(sp500) and s not in picked),
                     key=lambda s: (-float(adv[s]), s))
    out += [Candidate(s, "sp500", int(counts.get(s, 0)), float(adv[s])) for s in members]
    return out[:p.overnight_cap]


def apply_cap(candidates: list[Candidate], held_b, reserved, p: PoolParams = PoolParams(),
              cap_total: int = STREAM_CAP) -> list[tuple[Candidate, bool]]:
    """The pool in stream order — B's open positions first, then the candidates —
    each with whether it fits in RTH. A name already in ``reserved`` (the
    resolve_watch layers served before B) fits without taking a slot; every
    other name takes one of min(cap, cap_total - |reserved ∪ held_b|)."""
    reserved = {s.upper() for s in reserved}
    held = [s.upper() for s in held_b]
    slots = max(0, min(p.cap, cap_total - len(reserved | set(held))))
    by_symbol = {c.symbol: c for c in candidates}
    order = list(dict.fromkeys(held + [c.symbol for c in candidates]))
    out: list[tuple[Candidate, bool]] = []
    for s in order:
        c = by_symbol.get(s) or Candidate(s, "held", 0, float("nan"))
        fits = s in reserved or slots > 0
        if fits and s not in reserved:
            slots -= 1
        out.append((c, fits))
    return out
