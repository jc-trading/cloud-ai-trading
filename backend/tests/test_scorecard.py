"""Group suggestion scorecard (pure computation): shortlisted recommendations
against holding SPY over the same open-to-close windows. Excess is averaged per
trade_date first, then across dates with a Newey-West SE; a verdict needs enough
dates and |t| >= 2. No PostgreSQL."""

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.modules.simledger import outcomes_ic, scorecard
from app.modules.simledger.outcomes import HORIZONS
from app.modules.simledger.outcomes_ic import newey_west_se
from app.modules.simledger.scorecard import (
    baseline_returns, build_scorecard, confidence_ic, headline, horizon_stats,
)

COLUMNS = ["trade_date", "symbol", "direction", "confidence", "shortlist_rank",
           "ret_1d", "ret_3d", "ret_5d"]


def _daily(rows):
    """rows: list of (iso_date, open, close) → get_bars-shaped frame.

    ts mirrors the store convention: midnight ET expressed in UTC (04:00Z).
    """
    return pd.DataFrame({
        "ts": [pd.Timestamp(f"{d}T04:00:00Z") for d, _, _ in rows],
        "open": [o for _, o, _ in rows],
        "high": [max(o, c) for _, o, c in rows],
        "low": [min(o, c) for _, o, c in rows],
        "close": [c for _, _, c in rows],
        "volume": [1_000] * len(rows),
    })


SESSIONS = [d.date() for d in pd.bdate_range("2026-06-01", periods=35)]
SPY = _daily([(d.isoformat(), 400.0 + i, (400.0 + i) * (1 + 0.003 * ((i % 4) - 1.5)))
              for i, d in enumerate(SESSIONS)])
DATES = SESSIONS[:25]


def _frame(rows):
    df = pd.DataFrame(rows, columns=COLUMNS)
    for c in ("confidence", "ret_1d", "ret_3d", "ret_5d"):
        df[c] = df[c].astype(float)
    return df


def _rows(dates, excess, *, per_date=2, step=0.001):
    base = baseline_returns(SPY, dates)
    rows = []
    for i, d in enumerate(dates):
        for r in range(per_date):
            e = excess(i) + step * r
            rets = [None if base[d][h] is None else base[d][h] + e for h in HORIZONS]
            rows.append((d, f"ZQS{r}", "up", 60.0 + r, r + 1, *rets))
    return rows


def _s3(i):
    return 0.02 + 0.002 * ((i % 3) - 1)


def _by_h(result):
    return {h["horizon"]: h for h in result["horizons"]}


def _verdicts(result):
    return [h["verdict"] for h in result["horizons"]]


def test_s2_many_rows_on_few_dates_stay_insufficient():
    out = build_scorecard(_frame(_rows(DATES[:5], _s3, per_date=10)), 50, SPY)
    assert _verdicts(out) == ["insufficient"] * 3
    assert out["headline"] == "insufficient"
    assert _by_h(out)[1]["n"] == 50 and _by_h(out)[1]["n_base_dates"] == 5


def test_s3_steady_excess_is_above_base():
    out = build_scorecard(_frame(_rows(DATES, _s3)), 50, SPY)
    assert _verdicts(out) == ["above_base"] * 3
    assert out["headline"] == "above_base"
    for h in HORIZONS:
        st = _by_h(out)[h]
        assert st["n"] == 50 and st["n_dates"] == 25 and st["n_base_dates"] == 25
        assert st["t_nw"] >= 2


def test_s4_alternating_excess_is_indistinguishable():
    out = build_scorecard(_frame(_rows(DATES, lambda i: 0.01 if i % 2 == 0 else -0.01)),
                          50, SPY)
    assert _verdicts(out) == ["indistinguishable"] * 3
    assert out["headline"] == "indistinguishable"


def test_s5_steady_shortfall_is_below_base():
    out = build_scorecard(_frame(_rows(DATES, lambda i: -_s3(i), step=-0.001)), 50, SPY)
    assert _verdicts(out) == ["below_base"] * 3
    assert out["headline"] == "below_base"


@pytest.mark.parametrize("n_dates, insufficient", [(20, False), (19, True)])
def test_min_dates_boundary(n_dates, insufficient):
    out = build_scorecard(_frame(_rows(DATES[:n_dates], _s3)), 2 * n_dates, SPY)
    assert (_verdicts(out) == ["insufficient"] * 3) is insufficient
    assert _by_h(out)[1]["n_base_dates"] == n_dates


@pytest.mark.parametrize("sign, verdict", [(1, "above_base"), (-1, "below_base")])
def test_t_exactly_at_threshold_is_a_verdict(sign, verdict):
    df = _frame(_rows(DATES, lambda i: sign * _s3(i), step=sign * 0.001))
    base = baseline_returns(SPY, DATES)
    t = horizon_stats(df, base, 1)["t_nw"]
    assert horizon_stats(df, base, 1, t_threshold=abs(t))["verdict"] == verdict


def test_s6_hand_computed_anchor():
    spy = _daily([("2026-08-03", 100.0, 100.0), ("2026-08-04", 100.0, 101.0),
                  ("2026-08-05", 100.0, 99.5)])
    d0, d1 = date(2026, 8, 3), date(2026, 8, 4)
    base = baseline_returns(spy, [d0, d1])
    assert base[d0][1] == pytest.approx(0.01, abs=1e-12)
    assert base[d1][1] == pytest.approx(-0.005, abs=1e-12)
    df = _frame([(d0, "A", "up", 60.0, 1, 0.03, None, None),
                 (d0, "B", "up", 61.0, 2, -0.01, None, None),
                 (d1, "A", "up", 60.0, 1, 0.02, None, None),
                 (d1, "B", "up", 61.0, 2, 0.00, None, None)])
    out = _by_h(build_scorecard(df, 4, spy))
    h1 = out[1]
    assert h1["n"] == 4 and h1["n_dates"] == 2
    assert h1["hit_rate"] == pytest.approx(0.5)
    assert h1["mean_ret"] == pytest.approx(0.01, abs=1e-12)
    assert h1["base_hit_rate"] == pytest.approx(0.5)
    assert h1["base_mean_ret"] == pytest.approx(0.0025, abs=1e-12)
    assert h1["mean_excess"] == pytest.approx(0.0075, abs=1e-12)
    assert out[3]["n"] == 0 and out[5]["n"] == 0


def test_s7_excess_is_averaged_per_date_before_across_dates():
    base = baseline_returns(SPY, DATES)
    rows = [(DATES[0], f"ZQ{k}", "up", 60.0 + k, k + 1, *[base[DATES[0]][h] + 0.05
                                                        for h in HORIZONS])
            for k in range(10)]
    rows += [(d, "ZQS0", "up", 60.0, 1, *[base[d][h] - 0.001 for h in HORIZONS])
             for d in DATES[1:]]
    st = _by_h(build_scorecard(_frame(rows), len(rows), SPY))[1]
    assert st["mean_excess"] == pytest.approx(0.00104, abs=1e-12)


def test_s8_only_shortlisted_rows_count_but_ic_uses_all_up_rows():
    shortlist = _rows(DATES, _s3)
    below = [(d, f"ZQB{k}", "up", 10.0 + k, None, -0.5, -0.5, -0.5)
             for d in DATES for k in range(10)]
    below += [(date(2026, 5, 29), "ZQE", "up", 50.0, None, 0.01, 0.01, 0.01),
              (SESSIONS[30], "ZQL", "up", 50.0, None, 0.01, None, None)]
    out = build_scorecard(_frame(shortlist + below), 310, SPY)
    alone = build_scorecard(_frame(shortlist), 50, SPY)
    st = _by_h(out)[1]
    assert st["n"] == 50
    assert st["mean_ret"] == pytest.approx(_by_h(alone)[1]["mean_ret"], rel=1e-12)
    assert st["ic"]["n_nights"] == 25
    assert out["evaluated"] == 302 and out["shortlisted_evaluated"] == 50
    assert out["pending"] == 310 - 302
    assert out["first_date"] == DATES[0] and out["last_date"] == DATES[-1]


@pytest.mark.parametrize("verdicts, expected", [
    (["insufficient"] * 3, "insufficient"),
    (["above_base", "below_base", "insufficient"], "below_base"),
    (["above_base"] * 3, "above_base"),
    (["above_base", "indistinguishable", "above_base"], "indistinguishable"),
    (["above_base", "insufficient", "insufficient"], "indistinguishable"),
])
def test_s9_headline(verdicts, expected):
    assert headline(verdicts) == expected


def test_s10_no_baseline_means_no_verdict():
    out = build_scorecard(_frame(_rows(DATES, _s3)), 50, pd.DataFrame())
    assert out["baseline_available"] is False
    assert _verdicts(out) == ["insufficient"] * 3
    for st in out["horizons"]:
        assert st["n"] == 50
        assert st["n_base"] == 0
        assert st["base_hit_rate"] is None and st["base_mean_ret"] is None
        assert st["mean_excess"] is None and st["t_nw"] is None


def test_s11_row_order_does_not_matter():
    df = _frame(_rows(DATES, lambda i: [0.01, 0.03, -0.004, 0.02][i % 4]))
    a = build_scorecard(df, 50, SPY)
    b = build_scorecard(df.sample(frac=1, random_state=3), 50, SPY)
    assert a["headline"] == b["headline"]
    for x, y in zip(a["horizons"], b["horizons"]):
        assert x["verdict"] == y["verdict"]
        assert x["mean_excess"] == pytest.approx(y["mean_excess"], rel=1e-12)
        assert x["se_nw"] == pytest.approx(y["se_nw"], rel=1e-12)


def test_s12_payload_is_strict_json():
    for df in (_frame(_rows(DATES, _s3)), _frame([])):
        json.dumps(outcomes_ic.build_payload(build_scorecard(df, len(df), SPY)),
                   allow_nan=False)


def test_s13_confidence_ic_matches_the_ic_report():
    rng = np.random.RandomState(11)
    rows = []
    for d in DATES:
        for k in range(12):
            rows.append((d, f"ZQU{k}", "up", float(rng.uniform(40, 90)),
                         k + 1 if k < 2 else None, *rng.normal(0, 0.02, 3)))
        for k in range(2):
            rows.append((d, f"ZQD{k}", "down", float(rng.uniform(40, 90)), None,
                         *rng.normal(0, 0.02, 3)))
    df = _frame(rows)
    report = outcomes_ic.analyse(df, len(df))["global"]["horizons"]
    for h in HORIZONS:
        ic = confidence_ic(df, h)
        assert ic["n_nights"] == 25
        assert ic["mean_ic"] == pytest.approx(report[str(h)]["mean_ic"])
        assert ic["t_nw"] == pytest.approx(report[str(h)]["t_nw"])


def test_s14_newey_west_lag_follows_horizon():
    expected = [([0.01] * 3 + [-0.01] * 3)[i % 6] for i in range(25)]
    df = _frame(_rows(DATES, lambda i: expected[i], per_date=1))
    base = baseline_returns(SPY, DATES)
    st = horizon_stats(df, base, 3)
    assert st["nw_lag"] == 2
    assert st["se_nw"] == pytest.approx(newey_west_se(expected, lag=2))
    assert newey_west_se(expected, lag=2) != pytest.approx(newey_west_se(expected, lag=0))


def test_s15_empty_frame():
    out = build_scorecard(_frame([]), 0, SPY)
    assert out["headline"] == "insufficient"
    assert out["first_date"] is None and out["last_date"] is None
    assert out["evaluated"] == 0 and out["pending"] == 0
    assert all(st["n"] == 0 for st in out["horizons"])


def test_load_baseline_refuses_missing_or_unadjusted_bars(monkeypatch):
    def boom(symbol, timeframe):
        raise FileNotFoundError(symbol)

    monkeypatch.setattr(scorecard.qbars, "get_bars", boom)
    assert scorecard.load_baseline().empty

    raw = SPY.copy()
    raw.attrs["unadjusted"] = True
    monkeypatch.setattr(scorecard.qbars, "get_bars", lambda symbol, timeframe: raw)
    assert scorecard.load_baseline().empty

    monkeypatch.setattr(scorecard.qbars, "get_bars", lambda symbol, timeframe: SPY)
    assert scorecard.load_baseline() is SPY
