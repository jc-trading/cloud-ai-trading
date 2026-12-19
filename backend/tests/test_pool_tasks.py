"""P8 WU-B pool.refresh and the news history: one build per due label (a
second run of the label leaves one copy), the news fetched from the history
cursor and appended whatever happens, no pool rows on a fetch error, a
truncated fetch or an incomplete panel, the news filters end to end (a
4-symbol item and an item 14 minutes before the label do not count), the
reserved resolve_watch layers behind ``in_rth_cap``, the history's first-seen
dedupe, the backfill CLI's resume by day, and the beat wiring (bulk queue,
expires 840). Fake news fetch, liquid set, S&P set and registry; the heartbeat
lives in the rolled-back PG session; files go to tmp_path."""

import json
import urllib.request
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select

import app.models_registry  # noqa: F401

from app.modules.news import history
from app.modules.simledger.models import HeartbeatRecord
from app.tasks import pool_tasks
from quant.data.registry import ManagedGroup, StreamSymbol, WatchRow
from quant.data.screen import PanelIncomplete
from tests._pg_rollback import pg_session_rollback  # noqa: F401

NOW = datetime(2026, 12, 17, 14, 20, tzinfo=timezone.utc)       # Thu 09:20 ET
LABEL = pd.Timestamp("2026-12-17 14:00", tz="UTC")              # 09:00 ET
SESSION = date(2026, 12, 17)
LATER = datetime(2026, 12, 17, 17, 5, tzinfo=timezone.utc)      # 12:05 ET -> 12:00 label
AS_OF = date(2026, 12, 16)


def _item(i, created, symbols):
    ts = pd.Timestamp(created, tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": i, "created_at": ts, "updated_at": ts, "symbols": symbols,
            "headline": f"h{i}", "source": "fiscal.ai"}


ITEMS = [
    _item(1, "2026-12-17 12:00", ["AAA"]),
    _item(2, "2026-12-17 11:00", ["AAA", "X1"]),
    _item(3, "2026-12-17 10:00", ["BBB"]),
    _item(4, "2026-12-17 09:00", ["BBB", "X1", "X2", "X3"]),     # 4 symbols: never counts
    _item(5, "2026-12-17 13:00", ["CCC"]),
    _item(6, "2026-12-17 13:46", ["CCC"]),                       # label - 14 min: too late
    _item(7, "2026-12-17 08:00", ["DDD"]),
    _item(8, "2026-12-17 08:30", ["DDD"]),
    _item(9, "2026-12-17 08:40", ["DDD"]),
    _item(10, "2026-12-17 07:00", ["NOTL"]),
    _item(11, "2026-12-17 07:30", ["NOTL"]),                     # not in the liquid set
]
ADV = pd.Series({"AAA": 9e8, "BBB": 8e8, "CCC": 7e8, "DDD": 1e8,
                 **{f"S{i:02d}": 5e8 - i * 1e6 for i in range(40)}})
SP500 = {f"S{i:02d}" for i in range(40)} | {"AAA"}


class FakeFetch:
    def __init__(self, *script):
        self.script = list(script) or [(ITEMS, False, None)]
        self.calls: list = []

    def __call__(self, start, end):
        self.calls.append((start, end))
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]


class Source:
    """resolve_watch's registry surface: one 1m group holding H1 with a
    shortlist of S00, S01 and ``others`` more names, SPY/QQQ configured, and
    optionally a 1d group's holdings and an owner watchlist."""

    def __init__(self, others=8, held_1d=(), watchlist=()):
        self.others, self.held_1d, self.watchlist = others, list(held_1d), list(watchlist)

    def managed_groups(self):
        return [ManagedGroup("g1", "orb", "1m", "active", "acct", "u1", None),
                ManagedGroup("g2", "v1", "1d", "active", "acct1d", "u1", None)]

    def open_position_symbols(self, account_id):
        return ["H1"] if account_id == "acct" else list(self.held_1d)

    def intraday_watch_rows(self, session):
        names = ["S00", "S01"] + [f"O{i}" for i in range(self.others)]
        return [WatchRow("g1", "orb", s, i, "r") for i, s in enumerate(names, 1)]

    def stream_symbols(self):
        return [StreamSymbol("SPY", 10, None), StreamSymbol("QQQ", 20, None)]

    def watchlist_symbols(self, user_id):
        return list(self.watchlist)


def _liquid(session):
    return AS_OF, ADV


async def _run(db, tmp_path, now=NOW, fetch=None, liquid=_liquid, source=None):
    return await pool_tasks.run_refresh(
        db, now=now, source=source or Source(), fetch=fetch or FakeFetch(), liquid=liquid,
        sp500=lambda as_of: SP500, root=tmp_path / "pool", news_root=tmp_path / "news_hist")


async def _meta(db):
    row = (await db.execute(select(HeartbeatRecord).where(
        HeartbeatRecord.name == pool_tasks.BEAT_NAME))).scalar_one_or_none()
    return None if row is None else row.meta


def _pool(tmp_path, session=SESSION):
    return pd.read_parquet(tmp_path / "pool" / f"{session}.parquet")


@pytest.mark.asyncio
async def test_builds_the_due_label(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    assert await _run(db, tmp_path) == "ok"
    df = _pool(tmp_path)
    assert list(df.columns) == list(pool_tasks.COLUMNS)
    assert (pd.to_datetime(df["label"], utc=True) == LABEL).all()
    assert (pd.to_datetime(df["effective_from"], utc=True)
            == pd.Timestamp("2026-12-17 14:30", tz="UTC")).all()
    assert set(df["as_of"]) == {AS_OF}
    assert df["rank"].tolist() == list(range(1, 31))
    news = df[df["source"] == "news"]
    assert news[["symbol", "news_count"]].values.tolist() == [["DDD", 3], ["AAA", 2]]
    assert df["symbol"].iloc[2:].tolist() == [f"S{i:02d}" for i in range(28)]
    assert "AAA" not in df["symbol"].iloc[2:].tolist()

    fits = df.set_index("symbol")["in_rth_cap"]
    room = min(16, 30 - 13)                         # H1 + 10-name shortlist + SPY/QQQ
    assert fits["S00"] and fits["S01"]              # reserved: no slot taken
    assert fits[fits].index.tolist() == ["DDD", "AAA"] + [f"S{i:02d}" for i in range(16)]
    assert len(fits[fits]) == room + 2

    meta = await _meta(db)
    assert meta["status"] == "ok" and meta["error"] is None
    assert meta["label"] == LABEL.isoformat() and meta["session"] == "2026-12-17"
    assert meta["as_of"] == "2026-12-16" and meta["candidates"] == 30
    assert meta["news_names"] == 2 and meta["in_rth_cap"] == 18 and meta["reserved"] == 13
    assert meta["news_items"] == len(ITEMS) and meta["truncated"] is False
    assert (tmp_path / "news_hist" / "2026-12.parquet").exists()


@pytest.mark.asyncio
async def test_reserved_is_1m_holdings_shortlists_and_configured_only(pg_session_rollback,
                                                                      tmp_path):
    db = pg_session_rollback
    source = Source(others=13, held_1d=["S02"], watchlist=["S03"])
    assert await _run(db, tmp_path, source=source) == "ok"
    fits = _pool(tmp_path).set_index("symbol")["in_rth_cap"]
    taking_slots = [s for s in fits[fits].index if s not in ("S00", "S01")]
    assert len(taking_slots) == min(16, 30 - 18)     # H1 + 15 shortlist + SPY/QQQ
    assert taking_slots[2:4] == ["S02", "S03"]       # held_1d / watchlist take a slot
    assert (await _meta(db))["reserved"] == 18


@pytest.mark.asyncio
async def test_the_same_label_twice_leaves_one_copy(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    fetch = FakeFetch()
    assert await _run(db, tmp_path, fetch=fetch) == "ok"
    before = _pool(tmp_path)
    assert await _run(db, tmp_path, now=NOW + timedelta(minutes=15), fetch=fetch) == "done"
    assert len(fetch.calls) == 1
    path = tmp_path / "pool" / f"{SESSION}.parquet"
    assert pool_tasks._append_label(path, LABEL, before) is False
    after = _pool(tmp_path)
    assert len(after) == len(before) == 30
    assert after["built_at"].nunique() == 1


@pytest.mark.asyncio
async def test_a_new_label_appends_and_becomes_the_latest(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    assert await _run(db, tmp_path) == "ok"
    assert await _run(db, tmp_path, now=LATER) == "ok"
    df = _pool(tmp_path)
    assert pd.to_datetime(df["label"], utc=True).nunique() == 2 and len(df) == 60
    assert pool_tasks.latest_symbols(SESSION, tmp_path / "pool") == \
        df[pd.to_datetime(df["label"], utc=True) == df["label"].max()]["symbol"].tolist()


@pytest.mark.asyncio
@pytest.mark.parametrize("result, status, error", [
    (([_item(20, "2026-12-17 13:00", ["ZZZ"])], True, "URLError: down"), "fetch_error",
     "URLError: down"),
    (([_item(20, "2026-12-17 13:00", ["ZZZ"])], True, None), "truncated", "truncated"),
])
async def test_a_failed_fetch_writes_no_rows_and_keeps_the_old_pool(
        pg_session_rollback, tmp_path, result, status, error):
    db = pg_session_rollback
    assert await _run(db, tmp_path) == "ok"
    path = tmp_path / "pool" / f"{SESSION}.parquet"
    old = path.read_bytes()
    assert await _run(db, tmp_path, now=LATER, fetch=FakeFetch(result)) == status
    assert path.read_bytes() == old
    assert pool_tasks.latest_symbols(SESSION, tmp_path / "pool")[:2] == ["DDD", "AAA"]
    meta = await _meta(db)
    assert meta["status"] == status and meta["error"] == error
    assert meta["label"] == pd.Timestamp("2026-12-17 17:00", tz="UTC").isoformat()
    hist = history.read(LABEL, LABEL, root=tmp_path / "news_hist")
    assert "20" in set(hist["id"])                  # what did arrive is kept


@pytest.mark.asyncio
async def test_a_fetch_error_on_the_first_label_writes_no_pool_file(pg_session_rollback,
                                                                     tmp_path):
    db = pg_session_rollback
    assert await _run(db, tmp_path, fetch=FakeFetch(([], True, "OSError: x"))) == "fetch_error"
    assert not (tmp_path / "pool").exists()
    assert (await _meta(db))["error"] == "OSError: x"


@pytest.mark.asyncio
async def test_news_is_fetched_from_the_window_then_from_a_fresh_cursor(pg_session_rollback,
                                                                     tmp_path):
    db = pg_session_rollback
    fetch = FakeFetch()
    await _run(db, tmp_path, fetch=fetch)
    await _run(db, tmp_path, now=LATER, fetch=fetch)
    (s1, e1), (s2, e2) = fetch.calls
    assert s1 == LABEL - pd.Timedelta(hours=24, minutes=15) and e1 == NOW
    assert s2 == pd.Timestamp("2026-12-17 13:46", tz="UTC") - pd.Timedelta(minutes=30)
    assert e2 == LATER


@pytest.mark.asyncio
async def test_a_stale_cursor_fetches_only_the_label_window(pg_session_rollback, tmp_path):
    db = pg_session_rollback
    history.append_items([_item(500, "2026-11-17 12:00", ["AAA"])],
                         root=tmp_path / "news_hist")
    fetch = FakeFetch()
    assert await _run(db, tmp_path, fetch=fetch) == "ok"
    ((start, end),) = fetch.calls
    assert start == LABEL - pd.Timedelta(hours=24, minutes=15) and end == NOW
    window_start = LABEL - pd.Timedelta(hours=24, minutes=15)
    assert (await _meta(db))["news_from"] == window_start.isoformat()


@pytest.mark.asyncio
async def test_an_incomplete_panel_is_pending_without_rows(pg_session_rollback, tmp_path):
    db = pg_session_rollback

    def incomplete(session):
        raise PanelIncomplete("panel not complete for 2026-12-16")

    assert await _run(db, tmp_path, liquid=incomplete) == "pending"
    assert not (tmp_path / "pool").exists()
    meta = await _meta(db)
    assert meta["status"] == "pending" and "not complete" in meta["error"]


@pytest.mark.asyncio
async def test_a_timeout_beat_names_the_due_label(pg_session_rollback):
    db = pg_session_rollback
    await pool_tasks.record_timeout(db, now=NOW)
    assert await _meta(db) == {"label": LABEL.isoformat(), "session": "2026-12-17",
                               "status": "timeout", "error": "timeout"}


@pytest.fixture
def recorded(monkeypatch):
    calls: list = []

    async def record(db, *, now):
        calls.append(now)

    monkeypatch.setattr(pool_tasks, "record_timeout", record)
    return calls


def test_a_soft_time_limit_outside_the_coroutine_returns_timeout(monkeypatch, recorded):
    real = pool_tasks._run_async
    ticks: list = []

    def interrupted_once(coro):
        if ticks:
            return real(coro)
        ticks.append(coro)
        coro.close()
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(pool_tasks, "_run_async", interrupted_once)
    assert pool_tasks.pool_refresh() == "timeout"
    (now,) = recorded
    assert now.tzinfo is not None


def test_a_soft_time_limit_inside_the_coroutine_returns_timeout(monkeypatch, recorded):
    async def interrupted(*a, **kw):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(pool_tasks, "run_refresh", interrupted)
    assert pool_tasks.pool_refresh() == "timeout"
    assert len(recorded) == 1


def test_a_soft_time_limit_inside_the_build_is_not_swallowed(monkeypatch, recorded, tmp_path):
    def interrupted(*a, **kw):
        raise SoftTimeLimitExceeded()

    real = pool_tasks.run_refresh

    async def run(*a, **kw):
        class NoBeat:
            def __getattr__(self, name):
                raise AssertionError(f"db.{name} touched")

        return await real(
            NoBeat(), now=NOW, source=Source(), fetch=FakeFetch(([], False, None)),
            liquid=interrupted, sp500=lambda as_of: SP500, root=tmp_path / "pool",
            news_root=tmp_path / "news_hist")

    monkeypatch.setattr(pool_tasks, "run_refresh", run)
    assert pool_tasks.pool_refresh() == "timeout"
    assert len(recorded) == 1


def test_a_failed_timeout_beat_still_returns_timeout(monkeypatch):
    async def interrupted(*a, **kw):
        raise SoftTimeLimitExceeded()

    async def broken(db, *, now):
        raise RuntimeError("db down")

    monkeypatch.setattr(pool_tasks, "run_refresh", interrupted)
    monkeypatch.setattr(pool_tasks, "record_timeout", broken)
    assert pool_tasks.pool_refresh() == "timeout"


@pytest.mark.asyncio
async def test_a_crash_is_logged_not_raised(monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(pool_tasks, "run_refresh", boom)
    assert await pool_tasks._pool_refresh() == "error"


def test_history_keeps_the_first_seen_version(tmp_path):
    root = tmp_path / "news_hist"
    first = _item(1, "2026-11-30 23:59", ["AAA", "BBB"])
    edited = {**_item(1, "2026-11-30 23:59", ["AAA", "BBB", "CCC", "DDD"]),
              "updated_at": "2026-12-01T05:00:00Z"}
    assert history.append_items([first, _item(2, "2026-12-01 00:01", ["AAA"])], root=root) == 3
    assert history.append_items([edited], root=root) == 2
    nov = pd.read_parquet(root / "2026-11.parquet")
    assert nov.set_index("symbol")["n_symbols"].to_dict() == {"AAA": 2, "BBB": 2, "CCC": 4,
                                                             "DDD": 4}
    assert pd.read_parquet(root / "2026-12.parquet")["id"].tolist() == ["2"]
    assert history.cursor(root=root) == pd.Timestamp("2026-12-01 00:01", tz="UTC")
    assert history.lock_path(root) == tmp_path / "_locks" / "news_hist.lock"
    assert history.lock_path(root).exists()
    assert history.append_items([{"id": 3, "symbols": ["A"]}, "junk"], root=root) == 0


class DayFetch:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on
        self.days: list = []

    def __call__(self, start, end, *, max_pages, timeout, opener, sleep):
        day = start.date()
        self.days.append(day)
        if day == self.fail_on:
            return [_item(99, f"{day} 01:00", ["AAA"])], True, "HTTPError: 500"
        return [_item(int(day.strftime("%d")), f"{day} 12:00", ["AAA"])], False, None


def test_backfill_resumes_by_day(tmp_path):
    root = tmp_path / "news_hist"
    fetch = DayFetch(fail_on=date(2026, 5, 2))
    stats = history.backfill(date(2026, 4, 30), date(2026, 5, 3), root=root, fetch=fetch,
                             opener=object(), sleep=lambda _: None)
    assert fetch.days == [date(2026, 4, 30), date(2026, 5, 1)] + [date(2026, 5, 2)] * 4
    assert stats["days"] == 2 and stats["stopped"].startswith("2026-05-02: HTTPError")
    assert json.loads((root / "_done.json").read_text()) == ["2026-04-30", "2026-05-01"]
    assert {p.name for p in root.glob("*.parquet")} == {"2026-04.parquet", "2026-05.parquet"}

    fetch = DayFetch()
    stats = history.backfill(date(2026, 4, 30), date(2026, 5, 3), root=root, fetch=fetch,
                             opener=object())
    assert fetch.days == [date(2026, 5, 2), date(2026, 5, 3)]
    assert stats["skipped"] == 2 and stats["days"] == 2 and stats["stopped"] is None
    assert len(json.loads((root / "_done.json").read_text())) == 4


def test_backfill_fills_a_day_the_live_task_only_partly_wrote(tmp_path):
    root = tmp_path / "news_hist"
    history.append_items([_item(700, "2026-11-20 23:00", ["AAA"])], root=root)
    fetch = DayFetch()
    stats = history.backfill(date(2026, 11, 20), date(2026, 11, 20), root=root, fetch=fetch,
                             opener=object())
    assert fetch.days == [date(2026, 11, 20)] and stats["rows"] == 1
    assert set(pd.read_parquet(root / "2026-11.parquet")["id"]) == {"700", "20"}


class ScriptedFetch:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    def __call__(self, start, end, *, max_pages, timeout, opener, sleep):
        self.calls += 1
        truncated, error = self.results.pop(0)
        return [_item(self.calls, f"{start.date()} 0{self.calls}:00", ["AAA"])], truncated, error


def _run_one_day(root, fetch):
    slept, logged = [], []
    stats = history.backfill(date(2026, 4, 29), date(2026, 4, 29), root=root, fetch=fetch,
                             opener=object(), sleep=slept.append, log=logged.append)
    return stats, slept, logged


def test_backfill_retries_a_day_after_a_fetch_error(tmp_path):
    root = tmp_path / "news_hist"
    fetch = ScriptedFetch([(True, "URLError: <urlopen error timed out>"), (False, None)])
    stats, slept, logged = _run_one_day(root, fetch)
    assert fetch.calls == 2 and slept == [30]
    assert stats["retries"] == 1 and stats["days"] == 1 and stats["stopped"] is None
    assert logged[0] == "2026-04-29 retry 1 after URLError: <urlopen error timed out>"
    assert json.loads((root / "_done.json").read_text()) == ["2026-04-29"]
    assert set(pd.read_parquet(root / "2026-04.parquet")["id"]) == {"1", "2"}


def test_backfill_stops_after_the_last_retry_still_errors(tmp_path):
    root = tmp_path / "news_hist"
    fetch = ScriptedFetch([(True, "URLError: timed out")] * 4)
    stats, slept, logged = _run_one_day(root, fetch)
    assert fetch.calls == 4 and slept == [30, 120, 300] and len(logged) == 3
    assert stats["retries"] == 3 and stats["days"] == 0
    assert stats["stopped"] == "2026-04-29: URLError: timed out"
    assert not (root / "_done.json").exists()


def test_backfill_does_not_retry_a_truncated_day(tmp_path):
    root = tmp_path / "news_hist"
    fetch = ScriptedFetch([(True, None)])
    stats, slept, logged = _run_one_day(root, fetch)
    assert fetch.calls == 1 and slept == [] and logged == []
    assert stats["retries"] == 0 and stats["stopped"] == "2026-04-29: truncated"
    assert not (root / "_done.json").exists()


def test_backfill_paces_requests(monkeypatch):
    slept: list = []
    clock = iter([0.0, 0.1, 0.5, 1.2, 1.2]).__next__
    stats = {"requests": 0, "api_errors": 0}
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: "page")
    opener = history._paced_opener(120, stats, slept.append, clock)
    assert [opener("r", timeout=1) for _ in range(3)] == ["page"] * 3
    assert stats == {"requests": 3, "api_errors": 0}
    assert slept == [pytest.approx(0.4), 0.0]


def test_cli_refuses_today(capsys):
    today = datetime.now(timezone.utc).date()
    assert history.main(["--start", "2026-04-29", "--end", today.isoformat()]) == 2
    assert "end must be before today" in capsys.readouterr().err


def test_beat_entry_bulk_queue_and_include():
    from celery.schedules import crontab

    from tasks.celery_app import celery_app
    assert celery_app.conf.task_routes["pool.refresh"] == {"queue": "bulk"}
    entry = celery_app.conf.beat_schedule["pool-refresh"]
    assert entry["task"] == "pool.refresh"
    assert entry["schedule"] == crontab(minute="*/15")
    assert entry["options"] == {"expires": 840}
    assert "app.tasks.pool_tasks" in celery_app.conf.include
    task = celery_app.tasks["pool.refresh"]
    assert (task.soft_time_limit, task.time_limit) == (600, 660)
