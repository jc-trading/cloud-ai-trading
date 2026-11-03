"""Group suggestion scorecard: shortlisted recommendations against holding SPY
over the same trade-date-open → N-session-close window. Read-only derived
analytics over ``recommendation_outcomes``; the verdict uses excess return only.
"""

from __future__ import annotations

import logging

import pandas as pd

from quant.data import bars as qbars

from app.modules.simledger.outcomes import HORIZONS, forward_outcome
from app.modules.simledger.outcomes_ic import (
    MIN_NIGHT_N, effective_lag, fama_macbeth, newey_west_se, per_night_ic,
)

logger = logging.getLogger(__name__)

BASELINE_SYMBOL = "SPY"
SCORECARD_MIN_DATES = 20
SCORECARD_T = 2.0


def load_baseline(symbol: str = BASELINE_SYMBOL) -> pd.DataFrame:
    try:
        daily = qbars.get_bars(symbol, "1d")
    except Exception:
        logger.warning("baseline bars unavailable for %s", symbol, exc_info=True)
        return pd.DataFrame()
    if daily.attrs.get("unadjusted"):
        logger.warning("baseline bars for %s are unadjusted — no baseline", symbol)
        return pd.DataFrame()
    return daily


def baseline_returns(baseline: pd.DataFrame, dates, horizons=HORIZONS) -> dict:
    out = {}
    for d in dates:
        res = forward_outcome(baseline, d, horizons)
        out[d] = {h: None if res is None else res[f"ret_{h}d"] for h in horizons}
    return out


def horizon_stats(df: pd.DataFrame, base: dict, horizon: int, *,
                  min_dates: int = SCORECARD_MIN_DATES,
                  t_threshold: float = SCORECARD_T) -> dict:
    h = horizon
    out = {"horizon": h, "n": 0, "n_dates": 0, "hit_rate": None, "mean_ret": None,
           "n_base": 0, "n_base_dates": 0, "base_hit_rate": None, "base_mean_ret": None,
           "mean_excess": None, "se_nw": None, "t_nw": None, "nw_lag": None,
           "verdict": "insufficient"}
    col = f"ret_{h}d"
    sl = df[df["shortlist_rank"].notna() & df[col].notna()]
    if sl.empty:
        return out
    out["n"] = int(len(sl))
    out["n_dates"] = int(sl["trade_date"].nunique())
    out["hit_rate"] = float((sl[col] > 0).mean())
    out["mean_ret"] = float(sl[col].mean())

    b = sl["trade_date"].map(lambda d: base.get(d, {}).get(h)).astype(float)
    paired = pd.DataFrame({"trade_date": sl["trade_date"], "ret": sl[col].astype(float),
                           "base": b}).dropna(subset=["base"])
    if paired.empty:
        return out
    out["n_base"] = int(len(paired))
    out["base_hit_rate"] = float((paired["base"] > 0).mean())
    out["base_mean_ret"] = float(paired["base"].mean())

    per_date = ((paired["ret"] - paired["base"])
                .groupby(paired["trade_date"]).mean().sort_index())
    vals = [float(v) for v in per_date]
    out["n_base_dates"] = len(vals)
    fm = fama_macbeth(vals)
    se = newey_west_se(vals, lag=h - 1)
    out["mean_excess"] = fm["mean_ic"]
    out["se_nw"] = se
    out["nw_lag"] = effective_lag(len(vals), h - 1)
    out["t_nw"] = fm["mean_ic"] / se if se else None

    if out["n_base_dates"] >= min_dates and out["t_nw"] is not None:
        if out["t_nw"] >= t_threshold:
            out["verdict"] = "above_base"
        elif out["t_nw"] <= -t_threshold:
            out["verdict"] = "below_base"
        else:
            out["verdict"] = "indistinguishable"
    return out


def confidence_ic(df: pd.DataFrame, horizon: int, *, min_n: int = MIN_NIGHT_N) -> dict:
    up = df[df["direction"] == "up"]
    ics = [r["ic"] for r in per_night_ic(up, horizon, min_n=min_n)]
    fm = fama_macbeth(ics)
    se = newey_west_se(ics, lag=horizon - 1)
    return {"mean_ic": fm["mean_ic"],
            "t_nw": fm["mean_ic"] / se if se else None,
            "n_nights": int(fm["n_nights"])}


def headline(verdicts) -> str:
    verdicts = list(verdicts)
    if all(v == "insufficient" for v in verdicts):
        return "insufficient"
    if any(v == "below_base" for v in verdicts):
        return "below_base"
    if all(v == "above_base" for v in verdicts):
        return "above_base"
    return "indistinguishable"


def build_scorecard(df: pd.DataFrame, total_recs: int, baseline: pd.DataFrame, *,
                    horizons=HORIZONS, min_dates: int = SCORECARD_MIN_DATES,
                    t_threshold: float = SCORECARD_T) -> dict:
    """One group's scorecard from an ``outcomes_ic.load_frame`` frame (may be empty).

    Per horizon: shortlist hit rate and mean return, the SPY return over the
    same windows, and a verdict on the per-date mean excess return (Newey-West
    t, lag h-1); the headline folds the per-horizon verdicts.
    """
    base = baseline_returns(baseline, sorted(set(df["trade_date"])), horizons)
    stats = []
    for h in horizons:
        st = horizon_stats(df, base, h, min_dates=min_dates, t_threshold=t_threshold)
        st["ic"] = confidence_ic(df, h)
        stats.append(st)
    shortlisted = df[df["shortlist_rank"].notna()]
    return {
        "population": "shortlist",
        "baseline": BASELINE_SYMBOL,
        "baseline_available": bool(not baseline.empty),
        "min_dates": int(min_dates),
        "t_threshold": float(t_threshold),
        "evaluated": int(len(df)),
        "shortlisted_evaluated": int(df["shortlist_rank"].notna().sum()),
        "pending": int(max(total_recs - len(df), 0)),
        "first_date": shortlisted["trade_date"].min() if not shortlisted.empty else None,
        "last_date": shortlisted["trade_date"].max() if not shortlisted.empty else None,
        "headline": headline([st["verdict"] for st in stats]),
        "horizons": stats,
    }
