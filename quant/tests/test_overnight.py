"""P8 WU-A overnight collector: which night a clock belongs to (weekends, the
04:00 edge, DST, Good Friday, the 60-minute bar tail), the bar cursor with its
16-minute delay and 15-minute overlap, the OVERNIGHT-quotes / BOATS-bars split,
independent failures, retries, the per-night lock and the files on disk —
against a fake Alpaca client (no network, no PostgreSQL)."""

from __future__ import annotations

import fcntl
import json
import os
import threading
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest
from alpaca.data.enums import DataFeed
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest

from quant.data import overnight

ET = "America/New_York"


def _et(s: str) -> pd.Timestamp:
    return pd.Timestamp(s, tz=ET).tz_convert("UTC")


def _utc(t) -> pd.Timestamp:
    # alpaca-py requests store start/end as naive UTC
    return pd.Timestamp(t).tz_localize("UTC")


class FakeAPIError(Exception):
    def __init__(self, msg, status_code=None):
        super().__init__(msg)
        self.status_code = status_code


class FakeClient:
    def __init__(self, *, quote_errors=(), bar_errors=(), minutes=None):
        self.quote_errors = list(quote_errors)
        self.bar_errors = list(bar_errors)
        self.minutes = minutes
        self.quote_reqs: list = []
        self.bar_reqs: list = []

    def get_stock_latest_quote(self, req):
        self.quote_reqs.append(req)
        if self.quote_errors:
            raise self.quote_errors.pop(0)
        return {s: SimpleNamespace(timestamp=pd.Timestamp("2026-12-15 01:30", tz="UTC"),
                                   bid_price=100.0, ask_price=100.1,
                                   bid_size=2.0, ask_size=3.0)
                for s in req.symbol_or_symbols}

    def get_stock_bars(self, req):
        self.bar_reqs.append(req)
        if self.bar_errors:
            raise self.bar_errors.pop(0)
        start, end = _utc(req.start), _utc(req.end)
        stamps = pd.date_range(start, end, freq="1min", tz="UTC")  # inclusive end, like Alpaca
        if self.minutes is not None:
            stamps = stamps[:self.minutes]
        rows = [(s, t, 1.0, 2.0, 0.5, 1.5, 100.0, 3.0, 1.2)
                for s in req.symbol_or_symbols for t in stamps]
        df = pd.DataFrame(rows, columns=["symbol", "timestamp", "open", "high", "low",
                                         "close", "volume", "trade_count", "vwap"])
        return SimpleNamespace(df=df.set_index(["symbol", "timestamp"]))


def _tick(now, client, root, symbols=("NVDA", "aapl")):
    return overnight.collect_tick(now, client=client, symbols=list(symbols), root=root,
                                  sleep=lambda s: None)


class TestNight:
    def test_sunday_evening_belongs_to_monday(self):
        assert overnight.overnight_trade_date(_et("2026-12-13 20:30")) == date(2026, 12, 14)

    def test_friday_evening_has_no_night(self):
        assert overnight.overnight_trade_date(_et("2026-12-11 20:30")) is None

    def test_0400_is_closed_and_0359_is_open(self):
        assert overnight.overnight_trade_date(_et("2026-12-15 04:00")) is None
        assert overnight.overnight_trade_date(_et("2026-12-15 03:59")) == date(2026, 12, 15)

    def test_daytime_has_no_night(self):
        assert overnight.overnight_trade_date(_et("2026-12-15 12:00")) is None
        assert overnight.overnight_trade_date(_et("2026-12-15 19:59")) is None

    def test_dst_fall_back_sunday_is_judged_in_et(self):
        # 2026-11-01 is EST from 02:00: 01:30 UTC Nov 2 is 20:30 ET, 00:30 UTC is 19:30
        assert overnight.overnight_trade_date(pd.Timestamp("2026-11-02 01:30", tz="UTC")) \
            == date(2026, 11, 2)
        assert overnight.overnight_trade_date(pd.Timestamp("2026-11-02 00:30", tz="UTC")) is None
        start, end = overnight.night_bounds(date(2026, 11, 2))
        assert start == pd.Timestamp("2026-11-02 01:00", tz="UTC")
        assert end == pd.Timestamp("2026-11-02 09:00", tz="UTC")

    def test_dst_spring_forward_sunday(self):
        # 2026-03-08 is EDT from 02:00: 00:30 UTC Mar 9 is already 20:30 ET
        assert overnight.overnight_trade_date(pd.Timestamp("2026-03-09 00:30", tz="UTC")) \
            == date(2026, 3, 9)
        start, end = overnight.night_bounds(date(2026, 3, 9))
        assert start == pd.Timestamp("2026-03-09 00:00", tz="UTC")
        assert end == pd.Timestamp("2026-03-09 08:00", tz="UTC")

    def test_good_friday_eve_has_no_night(self):
        assert overnight.overnight_trade_date(_et("2026-04-02 20:30")) is None
        assert overnight.overnight_trade_date(_et("2026-04-03 03:00")) is None

    def test_bar_tail_runs_to_0500(self):
        assert overnight.collect_night(_et("2026-12-15 04:59")) == date(2026, 12, 15)
        assert overnight.collect_night(_et("2026-12-15 05:00")) is None


class TestTick:
    def test_outside_every_night_is_idle_and_writes_nothing(self, tmp_path):
        client = FakeClient()
        assert _tick(_et("2026-12-15 12:00"), client, tmp_path) is None
        assert list(tmp_path.iterdir()) == []
        assert client.quote_reqs == [] and client.bar_reqs == []

    def test_quotes_use_overnight_and_bars_use_boats(self, tmp_path):
        client = FakeClient()
        _tick(_et("2026-12-14 20:31"), client, tmp_path)
        (q,), (b,) = client.quote_reqs, client.bar_reqs
        assert isinstance(q, StockLatestQuoteRequest) and q.feed == DataFeed.OVERNIGHT
        assert isinstance(b, StockBarsRequest) and b.feed == DataFeed.BOATS
        assert q.symbol_or_symbols == ["AAPL", "NVDA"]
        assert b.symbol_or_symbols == ["AAPL", "NVDA"]

    def test_less_than_15_minutes_past_the_delay_pulls_no_bars(self, tmp_path):
        client = FakeClient()
        res = _tick(_et("2026-12-14 20:30"), client, tmp_path)
        assert client.bar_reqs == [] and len(client.quote_reqs) == 1
        assert res.state["cursor"] == _et("2026-12-14 20:00").isoformat()
        _tick(_et("2026-12-14 20:31"), client, tmp_path)
        (b,) = client.bar_reqs
        assert _utc(b.start) == _et("2026-12-14 20:00")
        assert _utc(b.end) == _et("2026-12-14 20:15")

    def test_bar_end_never_later_than_now_minus_16m(self, tmp_path):
        client = FakeClient()
        for now in ("2026-12-14 20:47:59", "2026-12-14 21:20:30", "2026-12-15 01:07:05"):
            t = _et(now)
            _tick(t, client, tmp_path)
            assert _utc(client.bar_reqs[-1].end) <= t - pd.Timedelta(minutes=16)
        bars = pd.read_parquet(tmp_path / "2026-12-15" / "bars.parquet")
        assert bars["ts"].max() < _et("2026-12-15 01:07:05") - pd.Timedelta(minutes=16)

    def test_cursor_catches_up_a_missed_stretch_without_duplicates(self, tmp_path):
        client = FakeClient()
        _tick(_et("2026-12-14 20:31"), client, tmp_path)
        res = _tick(_et("2026-12-14 22:00"), client, tmp_path)
        assert _utc(client.bar_reqs[-1].start) == _et("2026-12-14 20:00")   # cursor 20:15 - 15m
        bars = pd.read_parquet(tmp_path / "2026-12-15" / "bars.parquet")
        assert not bars.duplicated(["symbol", "ts"]).any()
        # [20:00, 21:44) for two symbols, inclusive request ends trimmed
        assert len(bars) == 2 * 104 == res.state["bar_rows"]
        assert res.state["cursor"] == _et("2026-12-14 21:44").isoformat()

    def test_quote_failure_does_not_block_bars(self, tmp_path):
        client = FakeClient(quote_errors=[RuntimeError("boom")] * 3)
        res = _tick(_et("2026-12-14 20:31"), client, tmp_path)
        assert len(client.quote_reqs) == 3          # first try + 2 retries
        assert len(client.bar_reqs) == 1
        assert res.state["polls_err"] == 1 and res.state["polls_ok"] == 1
        assert res.state["bar_rows"] == 30 and res.state["quote_rows"] == 0
        assert "quotes: RuntimeError: boom" in res.state["last_error"]
        assert res.fatal is None
        assert not (tmp_path / "2026-12-15" / "quotes.parquet").exists()

    def test_late_bars_are_re_read_by_the_overlap(self, tmp_path):
        client = FakeClient(minutes=10)                 # boats has only 20:00-20:09 yet
        res = _tick(_et("2026-12-14 20:31"), client, tmp_path)
        assert res.state["cursor"] == _et("2026-12-14 20:15").isoformat()
        client.minutes = None
        res = _tick(_et("2026-12-14 20:46"), client, tmp_path)
        assert _utc(client.bar_reqs[-1].start) == _et("2026-12-14 20:00")
        assert _utc(client.bar_reqs[-1].end) == _et("2026-12-14 20:30")
        bars = pd.read_parquet(tmp_path / "2026-12-15" / "bars.parquet")
        assert not bars.duplicated(["symbol", "ts"]).any()
        assert len(bars) == 2 * 30 == res.state["bar_rows"]
        assert res.state["cursor"] == _et("2026-12-14 20:30").isoformat()

    def test_bar_failure_keeps_the_cursor(self, tmp_path):
        client = FakeClient(bar_errors=[RuntimeError("503")] * 3)
        res = _tick(_et("2026-12-14 20:31"), client, tmp_path)
        assert res.state["cursor"] == _et("2026-12-14 20:00").isoformat()
        assert res.state["quote_rows"] == 2
        _tick(_et("2026-12-14 20:32"), client, tmp_path)
        assert _utc(client.bar_reqs[-1].start) == _et("2026-12-14 20:00")

    def test_a_transient_error_is_retried(self, tmp_path):
        client = FakeClient(quote_errors=[RuntimeError("timeout")])
        res = _tick(_et("2026-12-14 20:30"), client, tmp_path)
        assert len(client.quote_reqs) == 2
        assert res.state["polls_ok"] == 1 and res.state["polls_err"] == 0

    @pytest.mark.parametrize("exc", [FakeAPIError("forbidden", 403),
                                     FakeAPIError("unauthorized", 401),
                                     FakeAPIError('{"message":"invalid feed"}', 400)])
    def test_auth_and_feed_errors_are_fatal_and_not_retried(self, tmp_path, exc):
        client = FakeClient(quote_errors=[exc])
        res = _tick(_et("2026-12-14 20:30"), client, tmp_path)
        assert len(client.quote_reqs) == 1
        assert res.fatal and res.fatal == res.state["last_error"]

    def test_quotes_stop_at_0400_while_bars_close_out_the_night(self, tmp_path):
        client = FakeClient()
        _tick(_et("2026-12-15 03:59"), client, tmp_path)
        n_quotes = len(client.quote_reqs)
        res = _tick(_et("2026-12-15 04:16"), client, tmp_path)
        assert len(client.quote_reqs) == n_quotes
        assert _utc(client.bar_reqs[-1].end) == _et("2026-12-15 04:00")
        assert res.state["cursor"] == _et("2026-12-15 04:00").isoformat()
        _tick(_et("2026-12-15 04:19"), client, tmp_path)
        assert _utc(client.bar_reqs[-1].end) == _et("2026-12-15 04:00")
        assert len(client.bar_reqs) == 2

    def test_a_short_outage_after_0400_still_closes_out_the_night(self, tmp_path):
        client = FakeClient()
        _tick(_et("2026-12-15 03:59"), client, tmp_path)
        n_quotes = len(client.quote_reqs)
        res = _tick(_et("2026-12-15 04:45"), client, tmp_path)
        assert len(client.quote_reqs) == n_quotes
        assert _utc(client.bar_reqs[-1].start) == _et("2026-12-15 03:28")
        assert _utc(client.bar_reqs[-1].end) == _et("2026-12-15 04:00")
        assert res.state["cursor"] == _et("2026-12-15 04:00").isoformat()

    def test_a_held_lock_skips_as_busy_and_writes_nothing(self, tmp_path):
        client = FakeClient()
        _tick(_et("2026-12-14 20:31"), client, tmp_path)
        folder = tmp_path / "2026-12-15"
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        n_reqs = len(client.quote_reqs) + len(client.bar_reqs)
        with open(folder / ".lock", "w") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = _tick(_et("2026-12-14 20:47"), client, tmp_path)
        assert res.busy and res.fatal is None
        assert res.state == json.loads(before["state.json"])
        assert len(client.quote_reqs) + len(client.bar_reqs) == n_reqs
        assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
        assert not _tick(_et("2026-12-14 20:48"), client, tmp_path).busy

    def test_tmp_names_are_unique_per_thread(self, tmp_path, monkeypatch):
        real_replace, tmps = os.replace, []

        def replace(src, dst):
            tmps.append(str(src))
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", replace)
        target = tmp_path / "state.json"
        overnight._write_text_atomic(target, "a")
        t = threading.Thread(target=overnight._write_text_atomic, args=(target, "b"))
        t.start()
        t.join()
        overnight._write_atomic(tmp_path / "q.parquet", pd.DataFrame({"x": [1]}))
        assert len(tmps) == 3 and tmps[0] != tmps[1]
        assert all(f"tmp-{os.getpid()}-" in name for name in tmps)

    def test_night_symbols_reads_the_last_list(self, tmp_path):
        assert overnight.night_symbols(date(2026, 12, 15), tmp_path) == []
        _tick(_et("2026-12-14 20:30"), FakeClient(), tmp_path)
        assert overnight.night_symbols(date(2026, 12, 15), tmp_path) == ["AAPL", "NVDA"]

    def test_files_and_state_on_disk(self, tmp_path):
        client = FakeClient()
        _tick(_et("2026-12-14 20:31"), client, tmp_path)
        _tick(_et("2026-12-14 20:32"), client, tmp_path)
        folder = tmp_path / "2026-12-15"
        quotes = pd.read_parquet(folder / "quotes.parquet")
        assert list(quotes.columns) == list(overnight.QUOTE_COLUMNS)
        assert len(quotes) == 4 and set(quotes["symbol"]) == {"AAPL", "NVDA"}
        assert str(quotes["polled_at"].dtype).endswith(", UTC]")
        assert (quotes["ask"] - quotes["bid"]).round(6).eq(0.1).all()
        bars = pd.read_parquet(folder / "bars.parquet")
        assert list(bars.columns) == list(overnight.BAR_COLUMNS)
        state = json.loads((folder / "state.json").read_text())
        assert state["night"] == "2026-12-15" and state["symbols"] == ["AAPL", "NVDA"]
        assert state["quote_rows"] == 4 and state["polls_ok"] == 3
        assert sorted(p.name for p in folder.iterdir()) == \
            [".lock", "bars.parquet", "quotes.parquet", "state.json"]

    def test_symbols_capped_at_30(self, tmp_path):
        client = FakeClient()
        _tick(_et("2026-12-14 20:30"), client, tmp_path,
              symbols=[f"S{i:02d}" for i in range(40)])
        assert len(client.quote_reqs[0].symbol_or_symbols) == overnight.MAX_SYMBOLS
