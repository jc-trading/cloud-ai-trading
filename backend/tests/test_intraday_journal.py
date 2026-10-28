"""P5c journal (D-9R): files only, under tmp_path — minute append order and
atomicity (bars before minutes, so a failed write of either leaves the minute
unrecorded), monotonic minutes, the write-once context, prior bars that rebuild
the same DayContext, retention and the session listing."""

import os
from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant.backtest.intraday import DayContext

from app.modules.intraday import journal as journal_module
from app.modules.intraday.journal import Journal

S = date(2026, 10, 21)
T0 = pd.Timestamp("2026-10-21 13:30", tz="UTC")
M = pd.Timedelta(minutes=1)


def _bar(o, h=None, lo=None, c=None, v=1000):
    return {"open": o, "high": h if h is not None else o + 0.1,
            "low": lo if lo is not None else o - 0.1, "close": c if c is not None else o,
            "volume": v}


def _append(j, t, bars, gating=None, mode="live"):
    j.append_minute(t, bars, {s: "alpaca:iex" for s in bars}, gating or {"g": "ok"}, mode,
                    t + pd.Timedelta(seconds=85), t + pd.Timedelta(seconds=90))


def _prior(n=60, start="2026-10-20 13:30", seed=1):
    rng = np.random.default_rng(seed)
    close = 50 + np.cumsum(rng.normal(0, 0.05, n))
    ts = pd.date_range(start, periods=n, freq="min", tz="UTC")
    return pd.DataFrame({"ts": ts, "open": close, "high": close + 0.07, "low": close - 0.09,
                         "close": close, "volume": rng.integers(100, 900, n)})


def test_j1_three_minutes_round_trip_bit_for_bit(tmp_path):
    j = Journal(tmp_path, S)
    bars = [{"AAA": _bar(10.123456789, v=123), "BBB": _bar(0.1 + 0.2)},
            {"AAA": _bar(10.2)}, {}]
    for i, b in enumerate(bars):
        _append(j, T0 + i * M, b, gating={"g": "ok" if i else "no_watch"},
                mode="catchup" if i == 2 else "live")
    assert j.minutes() == [T0, T0 + M, T0 + 2 * M]
    got, feeds, gating, mode = j.read_minute(T0)
    assert got["AAA"] == {k: float(v) for k, v in bars[0]["AAA"].items()}
    assert got["BBB"]["open"] == 0.1 + 0.2
    assert all(type(v) is float for b in got.values() for v in b.values())
    assert feeds == {"AAA": "alpaca:iex", "BBB": "alpaca:iex"}
    assert (gating, mode) == ({"g": "no_watch"}, "live")
    assert j.read_minute(T0 + 2 * M) == ({}, {}, {"g": "ok"}, "catchup")
    with pytest.raises(KeyError):
        j.read_minute(T0 + 3 * M)


@pytest.mark.parametrize("fail_on", ["minutes.parquet", "bars.parquet"])
def test_j2_a_failed_write_leaves_the_minute_unrecorded(tmp_path, monkeypatch, fail_on):
    j = Journal(tmp_path, S)
    _append(j, T0, {"AAA": _bar(10.0)})
    real = os.replace

    def failing(src, dst):
        if str(dst).endswith(fail_on):
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(journal_module.os, "replace", failing)
    with pytest.raises(OSError):
        _append(j, T0 + M, {"AAA": _bar(11.0)})
    monkeypatch.setattr(journal_module.os, "replace", real)
    assert not j.has_minute(T0 + M)
    assert j.minutes() == [T0]
    assert [p.name for p in j.dir.iterdir() if ".tmp-" in p.name] == []
    _append(j, T0 + M, {"AAA": _bar(12.0)})
    assert j.has_minute(T0 + M)
    bars = pd.read_parquet(j.dir / "bars.parquet")
    assert len(bars[pd.to_datetime(bars["minute_ts"], utc=True) == T0 + M]) == 1
    assert j.read_minute(T0 + M)[0]["AAA"]["open"] == 12.0


def test_j3_minutes_only_move_forward(tmp_path):
    j = Journal(tmp_path, S)
    _append(j, T0 + M, {})
    for t in (T0, T0 + M):
        with pytest.raises(ValueError):
            _append(j, t, {})


def test_j4_context_is_written_once_and_round_trips(tmp_path):
    j = Journal(tmp_path, S)
    assert not j.has_context()
    context = {"session": S.isoformat(), "union": ["AAA"], "risk_pct": 0.03,
               "adv": {"AAA": 1234567.891, "BBB": None}, "score_floor": float("inf"),
               "groups": {"g": {"shortlist": ["AAA"], "day_start_cash": 2000.0}}}
    j.write_context(context, {"AAA": _prior()})
    assert j.has_context() and j.read_context() == context
    with pytest.raises(FileExistsError):
        j.write_context(context, {"AAA": _prior()})


def test_j5_prior_bars_rebuild_the_same_atr(tmp_path):
    j = Journal(tmp_path, S)
    prior = {"AAA": _prior(seed=3), "BBB": _prior(n=20, seed=4)}
    j.write_context({"session": S.isoformat()}, prior)
    back = j.read_prior()
    assert sorted(back) == ["AAA", "BBB"]
    assert list(back["AAA"].columns) == ["ts", "open", "high", "low", "close", "volume"]
    assert str(back["AAA"]["ts"].dt.tz) == "UTC"
    a, b = DayContext.from_prior(prior), DayContext.from_prior(back)
    t = T0 + 5 * M
    for ctx in (a, b):
        ctx.add_minute(T0, {"AAA": _bar(50.2)})
    assert a.atr("AAA", T0, 14) is not None
    assert a.atr("AAA", T0, 14) == b.atr("AAA", T0, 14)
    assert a.atr("BBB", t, 14) == b.atr("BBB", t, 14)


def test_j6_prune_keeps_the_newest_day_dirs_only(tmp_path):
    for d in ("2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21"):
        (tmp_path / d).mkdir()
    (tmp_path / "notes").mkdir()
    removed = Journal.prune(tmp_path, keep=2)
    assert removed == ["2026-10-16", "2026-10-19"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-10-20", "2026-10-21", "notes"]


def test_j7_complete_only_at_the_given_last_minute(tmp_path):
    j = Journal(tmp_path, S)
    last = T0 + 2 * M
    assert not j.is_complete(last)
    _append(j, T0, {})
    _append(j, T0 + M, {})
    assert not j.is_complete(last)
    _append(j, last, {})
    assert j.is_complete(last)
    assert not j.is_complete(T0 + M)


def test_j8_latest_session_ignores_non_day_dirs(tmp_path):
    assert Journal.latest_session(tmp_path / "missing") is None
    (tmp_path / "notes").mkdir()
    (tmp_path / "2026-13-99").mkdir()
    assert Journal.latest_session(tmp_path) is None
    (tmp_path / "2026-10-20").mkdir()
    (tmp_path / "2026-10-21").mkdir()
    (tmp_path / "zzzz").mkdir()
    assert Journal.latest_session(tmp_path) == date(2026, 10, 21)


def test_j9_every_write_fsyncs_the_file_then_replaces_then_fsyncs_the_dir(tmp_path,
                                                                          monkeypatch):
    j = Journal(tmp_path, S)
    j.dir.mkdir(parents=True)
    dir_ino = os.stat(j.dir).st_ino
    real_fsync, real_replace = os.fsync, os.replace
    calls = []

    def fsync(fd):
        ino = os.fstat(fd).st_ino
        calls.append(("dir",) if ino == dir_ino else ("file", ino))
        return real_fsync(fd)

    def replace(src, dst):
        calls.append(("replace", os.stat(src).st_ino, os.path.basename(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(journal_module.os, "fsync", fsync)
    monkeypatch.setattr(journal_module.os, "replace", replace)

    def assert_ordered(*names):
        assert len(calls) == 3 * len(names), calls
        for k, name in enumerate(names):
            file_sync, swap, dir_sync = calls[3 * k:3 * k + 3]
            assert file_sync[0] == "file" and swap == ("replace", file_sync[1], name)
            assert dir_sync == ("dir",)
        calls.clear()

    j.write_context({"session": S.isoformat()}, {"AAA": _prior()})
    assert_ordered("prior.parquet", "context.json")
    _append(j, T0, {"AAA": _bar(10.0)})
    assert_ordered("bars.parquet", "minutes.parquet")

    def failing_file_fsync(fd):
        if os.fstat(fd).st_ino != dir_ino:
            raise OSError("I/O error")
        return real_fsync(fd)

    monkeypatch.setattr(journal_module.os, "fsync", failing_file_fsync)
    with pytest.raises(OSError):
        _append(j, T0 + M, {"AAA": _bar(11.0)})
    assert calls == []
    assert j.minutes() == [T0]
    assert [p.name for p in j.dir.iterdir() if ".tmp-" in p.name] == []

    def failing_dir_fsync(fd):
        if os.fstat(fd).st_ino == dir_ino:
            raise OSError("fsync on a directory is not supported")
        return real_fsync(fd)

    monkeypatch.setattr(journal_module.os, "fsync", failing_dir_fsync)
    _append(j, T0 + M, {"AAA": _bar(12.0)})
    assert j.minutes() == [T0, T0 + M]
    assert j.read_minute(T0 + M)[0]["AAA"]["open"] == 12.0
