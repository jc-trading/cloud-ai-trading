"""R0-4 universe tests: point-in-time membership + survivorship-free union.
Uses a synthetic changelog (no network)."""

import logging
from datetime import date
from pathlib import Path

import pytest

from quant.data import universe

_OVERLAY_HEADER = "effective_date,action,ticker,reason,source_url,confidence\n"


@pytest.fixture
def synthetic_csv(tmp_path, monkeypatch):
    csv = tmp_path / "changes.csv"
    csv.write_text(
        "date,tickers\n"
        '2020-01-01,"AAA,BBB,DDD"\n'
        '2020-06-01,"AAA,CCC,DDD"\n'   # BBB removed, CCC added
        '2021-01-01,"AAA,CCC,EEE"\n'   # DDD removed, EEE added
    )
    overlay = tmp_path / "overlay.csv"
    overlay.write_text(_OVERLAY_HEADER)
    monkeypatch.setattr(universe, "_CSV_PATH", csv)
    monkeypatch.setattr(universe, "_OVERLAY_PATH", overlay)
    universe._changes.cache_clear()
    universe.constituents_set_on.cache_clear()
    yield
    universe._changes.cache_clear()
    universe.constituents_set_on.cache_clear()


def test_constituents_on(synthetic_csv):
    assert universe.constituents_on("2020-03-01") == ["AAA", "BBB", "DDD"]
    assert universe.constituents_on("2020-06-01") == ["AAA", "CCC", "DDD"]  # on the change date
    assert universe.constituents_on("2020-12-31") == ["AAA", "CCC", "DDD"]
    assert universe.constituents_on("2021-05-01") == ["AAA", "CCC", "EEE"]
    # before the first snapshot -> empty
    assert universe.constituents_on("2019-01-01") == []


def test_union_is_survivorship_free(synthetic_csv):
    # union across the whole window includes BBB and DDD even though they were
    # later removed — the strategy would have traded them while they were members.
    assert universe.all_symbols_in_range("2020-01-01", "2021-12-31") == [
        "AAA", "BBB", "CCC", "DDD", "EEE"
    ]
    # a sub-window starting after BBB left still counts BBB via the start-snapshot
    # only if it was active at start; here start 2020-07 -> BBB already gone
    assert universe.all_symbols_in_range("2020-07-01", "2021-12-31") == [
        "AAA", "CCC", "DDD", "EEE"
    ]


# --- overlay past the upstream end -------------------------------------------

def _upstream():
    import pandas as pd
    return pd.DataFrame({"date": [date(2026, 6, 1), date(2026, 8, 18)],
                         "members": [frozenset({"AAA", "BBB"}),
                                     frozenset({"AAA", "BBB", "CCC"})]})


def _overlay(tmp_path, *rows):
    p = tmp_path / "overlay.csv"
    p.write_text(_OVERLAY_HEADER + "".join(f"{r},why,https://x,{c}\n" for r, c in rows))
    return p


def _snapshots(ch):
    return {d: set(m) for d, m in zip(ch["date"], ch["members"])}


def test_overlay_adds_snapshots_after_upstream_end(tmp_path):
    ov = _overlay(tmp_path, ("2026-09-21,add,DDD", "confirmed"),
                  ("2026-09-21,remove,AAA", "confirmed"),
                  ("2026-10-01,add,EEE", "confirmed"))
    snaps = _snapshots(universe._apply_overlay(_upstream(), ov))
    assert snaps[date(2026, 8, 18)] == {"AAA", "BBB", "CCC"}
    assert snaps[date(2026, 9, 21)] == {"BBB", "CCC", "DDD"}
    assert snaps[date(2026, 10, 1)] == {"BBB", "CCC", "DDD", "EEE"}
    assert len(snaps) == 4


def test_overlay_rows_upstream_already_covers_are_ignored_and_logged(tmp_path, caplog):
    ov = _overlay(tmp_path, ("2026-08-18,add,ZZZ", "confirmed"),
                  ("2026-07-01,remove,AAA", "confirmed"),
                  ("2026-09-21,add,DDD", "confirmed"))
    with caplog.at_level(logging.WARNING, logger=universe.__name__):
        ch = universe._apply_overlay(_upstream(), ov)
    snaps = _snapshots(ch)
    assert snaps[date(2026, 8, 18)] == {"AAA", "BBB", "CCC"}
    assert snaps[date(2026, 9, 21)] == {"AAA", "BBB", "CCC", "DDD"}
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert "2026-08-18 add ZZZ" in warnings[0] and "2026-07-01 remove AAA" in warnings[0]


def test_announced_rows_apply_at_their_effective_date(tmp_path):
    ov = _overlay(tmp_path, ("2026-12-04,add,DDD", "confirmed"),
                  ("2026-12-21,add,EEE", "announced"),
                  ("2026-12-21,remove,AAA", "announced"))
    snaps = _snapshots(universe._apply_overlay(_upstream(), ov))
    assert snaps[date(2026, 12, 4)] == {"AAA", "BBB", "CCC", "DDD"}
    assert snaps[date(2026, 12, 21)] == {"BBB", "CCC", "DDD", "EEE"}


def test_rename_is_a_same_day_remove_and_add(tmp_path):
    ov = _overlay(tmp_path, ("2026-10-06,remove,CCC", "single-source"),
                  ("2026-10-06,add,CCX", "single-source"))
    snaps = _snapshots(universe._apply_overlay(_upstream(), ov))
    assert snaps[date(2026, 10, 6)] == {"AAA", "BBB", "CCX"}


@pytest.mark.parametrize("row,confidence,match", [
    ("2026-09-21,remove,ZZZ", "confirmed", "remove ZZZ is not a member"),
    ("2026-09-21,add,AAA", "confirmed", "add AAA is already a member"),
    ("2026-09-21,replace,AAA", "confirmed", "unknown action"),
    ("2026-13-01,add,DDD", "confirmed", "unparseable effective_date"),
    ("21/09/2026,add,DDD", "confirmed", "unparseable effective_date"),
    ("2026-09-21,add,DDD", "rumoured", "unknown confidence"),
    ("2026-09-21,add,ddd", "confirmed", "malformed ticker 'ddd'"),
    ("2026-09-21,add,", "confirmed", "malformed ticker ''"),
    ("2026-09-21,add,BRK.BB", "confirmed", "malformed ticker 'BRK.BB'"),
    ("2026-09-21,add,D D", "confirmed", "malformed ticker 'D D'"),
])
def test_overlay_rejects_rows_it_cannot_apply(tmp_path, row, confidence, match):
    ov = _overlay(tmp_path, (row, confidence))
    with pytest.raises(ValueError, match=match):
        universe._apply_overlay(_upstream(), ov)


def test_overlay_strips_padded_tickers(tmp_path):
    ov = _overlay(tmp_path, ("2026-09-21,add, DDD ", "confirmed"),
                  ("2026-09-21,remove,  AAA", "confirmed"),
                  ("2026-09-21,add,BRK.B", "confirmed"))
    snaps = _snapshots(universe._apply_overlay(_upstream(), ov))
    assert snaps[date(2026, 9, 21)] == {"BBB", "CCC", "DDD", "BRK.B"}


def test_overlay_rejects_a_file_missing_columns(tmp_path):
    ov = tmp_path / "overlay.csv"
    ov.write_text("effective_date,action,ticker\n2026-09-21,add,DDD\n")
    with pytest.raises(ValueError,
                       match=r"missing column\(s\) \['reason', 'source_url', 'confidence'\]"):
        universe._apply_overlay(_upstream(), ov)


def test_overlay_feeds_constituents_on(tmp_path, monkeypatch, synthetic_csv):
    monkeypatch.setattr(universe, "_OVERLAY_PATH",
                        _overlay(tmp_path, ("2021-03-01,add,FFF", "confirmed")))
    universe._changes.cache_clear()
    assert universe.constituents_on("2021-02-28") == ["AAA", "CCC", "EEE"]
    assert universe.constituents_on("2021-03-01") == ["AAA", "CCC", "EEE", "FFF"]
    assert universe.all_symbols_in_range("2021-02-01", "2021-12-31") == [
        "AAA", "CCC", "EEE", "FFF"]


@pytest.fixture
def real_universe():
    import pandas as pd
    csv = universe._CSV_PATH
    if not csv.exists():
        pytest.skip("no cached S&P 500 changelog")
    if pd.read_csv(csv, usecols=["date"])["date"].max() < "2026-08-18":
        pytest.skip("cached changelog predates the 2026-08-18 upstream refresh")
    universe._changes.cache_clear()
    universe.constituents_set_on.cache_clear()
    yield
    universe._changes.cache_clear()
    universe.constituents_set_on.cache_clear()


def test_real_overlay_matches_wikipedia_on_2026_12_10(real_universe):
    fixture = Path(__file__).parent / "fixtures" / "sp500_wikipedia_2026-12-18.txt"
    wiki = set(fixture.read_text().split())
    assert len(wiki) == 503
    assert set(universe.constituents_on("2026-12-10")) == wiki


def test_real_overlay_holds_both_corteva_names_on_2026_10_02(real_universe):
    members = universe.constituents_set_on(date(2026, 10, 2))
    assert {"VYLR", "CTVA"} <= members
    assert len(members) == 504


def test_real_overlay_holds_the_announced_2026_12_21_rebalance_until_that_day(real_universe):
    before = set(universe.constituents_on("2026-12-18"))
    on = set(universe.constituents_on("2026-12-21"))
    assert {"LNG", "ROIV"}.isdisjoint(before) and {"ARE", "MOS"} <= before
    assert on - before == {"LNG", "ROIV"}
    assert before - on == {"ARE", "MOS"}
    assert len(on) == 503


# --- v3.1 liquidity ranking -------------------------------------------------

def _reader(volumes):
    """Fake bars_reader: symbol -> DataFrame with a `volume` column of len>=20."""
    import pandas as pd

    def read(sym):
        v = volumes.get(sym)
        if v is None:
            return pd.DataFrame(columns=["volume"])
        return pd.DataFrame({"volume": [v] * 25})
    return read


def test_top_liquid_ranks_and_slices():
    from quant.data import universe
    vols = {"A": 100e6, "B": 50e6, "C": 40e6, "D": 30e6, "E": 20e6,
            "F": 10e6, "G": 5e6, "H": 4e6, "I": 3e6, "J": 1e6}
    syms = list(vols)
    top20 = universe.top_liquid(syms, 0.20, bars_reader=_reader(vols))
    assert top20 == ["A", "B"]                 # top 2 of 10 by volume
    top50 = universe.top_liquid(syms, 0.50, bars_reader=_reader(vols))
    assert top50 == ["A", "B", "C", "D", "E"]


def test_top_liquid_drops_symbols_without_enough_history():
    import pandas as pd
    from quant.data import universe

    def reader(sym):
        if sym == "SHORT":
            return pd.DataFrame({"volume": [1e9] * 5})   # < window bars
        return pd.DataFrame({"volume": [1e6] * 25})
    out = universe.top_liquid(["SHORT", "A", "B"], 1.0, bars_reader=reader)
    assert "SHORT" not in out and set(out) == {"A", "B"}
