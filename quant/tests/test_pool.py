"""P8 WU-B observation pool (quant.engine.pool): the due 3-hour label and its
target session across weekends, holidays and DST, the RTH activation time, the
news count window and its filters, the candidate ranking, and the 30-symbol
cap next to the reserved resolve_watch layers. Pure: no DB, no files."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant.engine import pool, screener
from quant.engine.pool import Candidate, PoolParams

ET = "America/New_York"


def _et(s: str) -> pd.Timestamp:
    return pd.Timestamp(s, tz=ET).tz_convert("UTC")


@pytest.mark.parametrize("now, label", [
    ("2026-12-17 09:00", "2026-12-17 09:00"),
    ("2026-12-17 11:59", "2026-12-17 09:00"),
    ("2026-12-17 00:05", "2026-12-17 00:00"),
    ("2026-12-17 23:59", "2026-12-17 21:00"),
    ("2026-03-08 01:30", "2026-03-08 00:00"),     # EST, before the spring-forward gap
    ("2026-03-08 03:30", "2026-03-08 03:00"),     # EDT, right after it
    ("2026-11-01 02:30", "2026-11-01 00:00"),     # after the fall-back repeat hour
])
def test_due_label_floors_to_the_et_three_hour_slot(now, label):
    assert pool.due_label(_et(now)) == _et(label)


def test_due_label_across_the_fall_back_repeat_hour():
    second_0130 = pd.Timestamp("2026-11-01 06:30", tz="UTC")    # 01:30 EST, the repeat
    assert pool.due_label(second_0130) == pd.Timestamp("2026-11-01 04:00", tz="UTC")
    assert pool.due_label(pd.Timestamp("2026-11-01 08:00", tz="UTC")) == \
        pd.Timestamp("2026-11-01 08:00", tz="UTC")              # 03:00 EST


@pytest.mark.parametrize("label, session", [
    ("2026-12-17 09:00", date(2026, 12, 17)),      # Thu RTH label -> today
    ("2026-12-17 15:00", date(2026, 12, 17)),
    ("2026-12-17 18:00", date(2026, 12, 18)),      # evening -> next session
    ("2026-12-18 21:00", date(2026, 12, 21)),      # Fri evening -> Mon
    ("2026-12-19 09:00", date(2026, 12, 21)),      # Sat -> Mon
    ("2026-12-20 00:00", date(2026, 12, 21)),      # Sun -> Mon
    ("2026-12-21 00:00", date(2026, 12, 21)),      # Mon early -> Mon
    ("2026-12-25 09:00", date(2026, 12, 28)),      # Christmas -> Mon
    ("2026-12-24 18:00", date(2026, 12, 28)),      # half day evening, holiday next
    ("2026-04-02 21:00", date(2026, 4, 6)),        # eve of Good Friday -> Mon
    ("2026-03-08 03:00", date(2026, 3, 9)),        # DST Sunday -> Mon
])
def test_target_session(label, session):
    assert pool.target_session(_et(label)) == session


@pytest.mark.parametrize("label, effective", [
    ("2026-12-17 09:00", "2026-12-17 09:30"),
    ("2026-12-17 12:00", "2026-12-17 12:10"),
    ("2026-12-17 15:00", "2026-12-17 15:10"),
    ("2026-12-17 06:00", "2026-12-17 09:30"),
    ("2026-12-17 18:00", "2026-12-18 09:30"),
    ("2026-12-18 21:00", "2026-12-21 09:30"),
])
def test_effective_from(label, effective):
    assert pool.effective_from(_et(label)) == _et(effective)


ASOF = _et("2026-12-17 09:00")


def _news(rows):
    """rows: (id, created_at ET, symbols)."""
    out = []
    for i, created, symbols in rows:
        for s in symbols:
            out.append({"id": str(i), "created_at": _et(created), "updated_at": _et(created),
                        "symbol": s, "n_symbols": len(symbols), "source": "fiscal.ai"})
    return pd.DataFrame(out, columns=["id", "created_at", "updated_at", "symbol",
                                      "n_symbols", "source"])


UNIVERSE = ["AAA", "BBB", "CCC", "DDD", "EEE"]


def test_news_counts_distinct_ids_with_at_least_two():
    news = _news([(1, "2026-12-17 08:00", ["AAA"]), (2, "2026-12-17 07:00", ["AAA", "BBB"]),
                  (3, "2026-12-17 06:00", ["CCC"])])
    news = pd.concat([news, news.iloc[:1]], ignore_index=True)        # a duplicate row
    got = pool.news_counts(news, ASOF, UNIVERSE)
    assert got.to_dict() == {"AAA": 2}


def test_an_item_with_four_symbols_does_not_count():
    three = _news([(1, "2026-12-17 08:00", ["AAA", "X1", "X2"]),
                   (2, "2026-12-17 07:00", ["AAA", "X1", "X2"])])
    four = _news([(1, "2026-12-17 08:00", ["AAA", "X1", "X2"]),
                  (2, "2026-12-17 07:00", ["AAA", "X1", "X2", "X3"])])
    assert pool.news_counts(three, ASOF, UNIVERSE).to_dict() == {"AAA": 2}
    assert pool.news_counts(four, ASOF, UNIVERSE).empty


def test_an_item_at_asof_minus_14_minutes_does_not_count():
    at_15 = _news([(1, "2026-12-17 08:45", ["AAA"]), (2, "2026-12-17 08:00", ["AAA"])])
    at_14 = _news([(1, "2026-12-17 08:46", ["AAA"]), (2, "2026-12-17 08:00", ["AAA"])])
    assert pool.news_counts(at_15, ASOF, UNIVERSE).to_dict() == {"AAA": 2}
    assert pool.news_counts(at_14, ASOF, UNIVERSE).empty


def test_the_window_opens_after_24_hours_before_the_lag():
    edge = _news([(1, "2026-12-16 08:45", ["AAA"]), (2, "2026-12-17 08:00", ["AAA"])])
    inside = _news([(1, "2026-12-16 08:45:01", ["AAA"]), (2, "2026-12-17 08:00", ["AAA"])])
    assert pool.news_counts(edge, ASOF, UNIVERSE).empty
    assert pool.news_counts(inside, ASOF, UNIVERSE).to_dict() == {"AAA": 2}


def test_symbols_outside_the_liquid_set_do_not_count():
    news = _news([(1, "2026-12-17 08:00", ["ZZZ"]), (2, "2026-12-17 07:00", ["ZZZ"])])
    assert pool.news_counts(news, ASOF, UNIVERSE).empty


def test_appending_later_news_never_changes_the_counts():
    base = _news([(1, "2026-12-17 08:00", ["AAA"]), (2, "2026-12-17 07:00", ["AAA"]),
                  (3, "2026-12-17 06:00", ["BBB"])])
    later = _news([(4, "2026-12-17 08:50", ["BBB"]), (5, "2026-12-17 12:00", ["BBB", "CCC"]),
                   (6, "2026-12-18 01:00", ["CCC"])])
    assert pool.news_counts(pd.concat([base, later]), ASOF, UNIVERSE).equals(
        pool.news_counts(base, ASOF, UNIVERSE))


def test_empty_news():
    assert pool.news_counts(_news([]), ASOF, UNIVERSE).empty


def _adv(**kw):
    return pd.Series({k: float(v) for k, v in kw.items()})


def test_rank_news_by_count_then_adv_then_symbol_then_sp500_by_adv():
    counts = pd.Series({"AAA": 2, "BBB": 3, "CCC": 2, "DDD": 2, "ZZZ": 9})
    adv = _adv(AAA=100, BBB=50, CCC=300, DDD=100, EEE=500, FFF=400, GGG=900)
    got = pool.rank_candidates(counts, adv, {"AAA", "EEE", "FFF", "XXX"})
    assert [(c.symbol, c.source) for c in got] == [
        ("BBB", "news"), ("CCC", "news"), ("AAA", "news"), ("DDD", "news"),
        ("EEE", "sp500"), ("FFF", "sp500")]
    assert got[0] == Candidate("BBB", "news", 3, 50.0)


def test_rank_takes_news_slots_and_caps_at_overnight_cap():
    p = PoolParams(news_slots=2, overnight_cap=3)
    counts = pd.Series({"AAA": 5, "BBB": 4, "CCC": 3})
    adv = _adv(AAA=1, BBB=1, CCC=1, DDD=10, EEE=20)
    got = pool.rank_candidates(counts, adv, {"CCC", "DDD", "EEE"}, p)
    assert [(c.symbol, c.source, c.news_count) for c in got] == [
        ("AAA", "news", 5), ("BBB", "news", 4), ("EEE", "sp500", 0)]


def _cands(*symbols):
    return [Candidate(s, "sp500", 0, 1.0) for s in symbols]


def _fit(rows):
    return [(c.symbol, fits) for c, fits in rows]


def test_apply_cap_truncates_to_the_cap():
    got = pool.apply_cap(_cands(*[f"S{i:02d}" for i in range(20)]), [], set())
    assert sum(f for _, f in got) == 16
    assert [f for _, f in got] == [True] * 16 + [False] * 4


def test_apply_cap_truncates_to_the_stream_room_left():
    reserved = {f"R{i:02d}" for i in range(20)}
    got = pool.apply_cap(_cands(*[f"S{i:02d}" for i in range(20)]), [], reserved)
    assert sum(f for _, f in got) == 10                         # 30 - 20 < 16


def test_a_reserved_candidate_fits_without_taking_a_slot():
    reserved = {f"R{i:02d}" for i in range(20)}
    cands = _cands("R00", *[f"S{i:02d}" for i in range(12)], "R01")
    got = _fit(pool.apply_cap(cands, [], reserved))
    assert got[0] == ("R00", True) and got[-1] == ("R01", True)
    assert [s for s, f in got if f and not s.startswith("R")] == [f"S{i:02d}" for i in range(10)]


def test_b_holdings_come_first_and_count_against_the_room():
    reserved = {f"R{i:02d}" for i in range(10)}
    got = pool.apply_cap(_cands(*[f"S{i:02d}" for i in range(20)], "H1"), ["h1", "H2"],
                         reserved)
    assert [(c.symbol, c.source) for c, _ in got[:2]] == [("H1", "sp500"), ("H2", "held")]
    assert len(got) == 22                                       # H1 listed once
    fitting = [c.symbol for c, f in got if f]
    assert fitting[:2] == ["H1", "H2"]
    assert len(fitting) == min(16, 30 - 12)


def test_held_b_inside_reserved_takes_no_slot():
    reserved = {f"R{i:02d}" for i in range(9)} | {"H1"}
    got = pool.apply_cap(_cands(*[f"S{i:02d}" for i in range(20)]), ["H1"], reserved)
    assert _fit(got)[0] == ("H1", True)
    assert sum(f for _, f in got) == 1 + 16


def test_held_b_outside_reserved_shrinks_the_room():
    reserved = {f"R{i:02d}" for i in range(20)}
    got = pool.apply_cap(_cands(*[f"S{i:02d}" for i in range(20)]), ["H1", "H2"], reserved)
    fitting = [c.symbol for c, f in got if f]
    assert len(fitting) == 8                                    # 30 - |20 ∪ 2| = 8
    assert fitting == ["H1", "H2"] + [f"S{i:02d}" for i in range(6)]


def test_held_b_inside_reserved_leaves_the_room():
    reserved = {f"R{i:02d}" for i in range(18)} | {"H1", "H2"}
    got = pool.apply_cap(_cands(*[f"S{i:02d}" for i in range(20)]), ["H1", "H2"], reserved)
    fitting = [c.symbol for c, f in got if f]
    assert fitting == ["H1", "H2"] + [f"S{i:02d}" for i in range(10)]   # 30 - 20 = 10 slots


def test_no_room_left_fits_only_reserved_names():
    reserved = {f"R{i:02d}" for i in range(30)}
    got = pool.apply_cap(_cands("R05", "S00"), [], reserved)
    assert _fit(got) == [("R05", True), ("S00", False)]


def test_the_b_screener_parses():
    spec = screener.parse_spec(pool.B_SCREENER)
    assert [(r.key, r.op, r.value) for r in spec.rules] == [
        ("market_cap", ">=", 2e9), ("adv_usd:20", ">=", 5e7), ("price", ">=", 5)]
