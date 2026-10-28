"""P5c parity (D9) on days the replay engine really traded, inside the engine
tests' rolled-back PostgreSQL rig (fake clock, tmp bar store and journal):
journal replay vs the engine's events, the SIP section's readiness, the
backtest section, the runs rows and files ``write_parity`` leaves, the cut at
a fail-closed group's cursor, and a CLI run without ``--write`` that writes
nothing."""

import json
from uuid import uuid4

import pandas as pd
import pytest
from sqlalchemy import event, select

import app.models_registry  # noqa: F401
from quant.engine.strategies import M1_ORB_KEY, get_spec

from app.celery_database import celery_engine
from app.modules.intraday import engine as engine_module
from app.modules.intraday import parity
from app.modules.intraday.journal import Journal
from app.modules.intraday.models import IntradayEvent
from app.modules.strategy_groups.models import StrategyGroupRun
from tests.test_intraday_engine import (  # noqa: F401
    IEX, M, S, T0, replay, rig, write_symbol,
)


def _day(rig_, provider=None):
    kw = {} if provider is None else {"provider": provider}
    write_symbol(S, "AAA", 50.0, 1, crash_at=60, **kw)
    write_symbol(S, "BBB", 40.0, 2, **kw)


async def _parity(rig_, *, final=False, journal_root=None):
    async with rig_.factory() as db:
        out = await parity.run_parity(db, S, journal_root=journal_root or rig_.journal_root,
                                      now=pd.Timestamp("2026-10-22 02:20", tz="UTC"),
                                      final=final)
        await db.rollback()
    return out


async def _fill_rows(rig_, g):
    async with rig_.factory() as db:
        return list((await db.execute(select(IntradayEvent).where(
            IntradayEvent.group_id == g.id, IntradayEvent.kind == "fill")
            .order_by(IntradayEvent.minute_ts, IntradayEvent.seq))).scalars().all())


@pytest.mark.asyncio
async def test_p1_a_faithful_engine_matches_its_journal(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    _day(rig)
    await replay(rig)
    r = (await _parity(rig))[a.gid]
    assert (r["status"], r["journal_match"], r["mismatches"]) == ("ok", True, 0)
    assert r["live"]["fills"] == len(await _fill_rows(rig, a)) >= 2
    assert r["cursor"] == (T0 + 389 * M).isoformat()
    assert r["cost_model"] == "IntradayCostModel (uncalibrated)"
    assert r["sip"]["status"] == "ok" and r["sip"]["only_live"] == r["sip"]["only_sip"] == 0
    assert r["sip"]["price_diff_bps_median"] == 0.0 and r["ready"] is True


@pytest.mark.asyncio
async def test_p2_an_extra_or_resized_fill_is_a_mismatch(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    _day(rig)
    await replay(rig)
    fill = (await _fill_rows(rig, a))[0]
    async with rig.factory() as db:
        db.add(IntradayEvent(group_id=a.id, session_date=S, minute_ts=fill.minute_ts, seq=99,
                             kind="fill", side="sell", symbol=fill.symbol, reason="manual",
                             ref="sell:ghost", order_kind="market", raw_price=fill.raw_price,
                             qty=fill.qty, mode="live"))
        await db.commit()
    r = (await _parity(rig))[a.gid]
    assert (r["journal_match"], r["mismatches"], r["only_live_events"]) == (False, 1, 1)
    async with rig.factory() as db:
        ghost = (await db.execute(select(IntradayEvent).where(
            IntradayEvent.ref == "sell:ghost"))).scalar_one()
        await db.delete(ghost)
        row = await db.get(IntradayEvent, fill.id)
        row.qty = row.qty * 2
        await db.commit()
    r = (await _parity(rig))[a.gid]
    assert (r["journal_match"], r["mismatches"], r["only_live_events"]) == (False, 1, 0)


@pytest.mark.asyncio
async def test_p3_a_changed_journal_bar_is_a_mismatch(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    _day(rig)
    await replay(rig)
    buy = next(f for f in await _fill_rows(rig, a) if f.side == "buy")
    path = rig.journal().dir / "bars.parquet"
    bars = pd.read_parquet(path)
    hit = (pd.to_datetime(bars["minute_ts"], utc=True) == pd.Timestamp(buy.minute_ts)) & \
        (bars["symbol"] == buy.symbol)
    assert hit.sum() == 1
    bars.loc[hit, ["open", "high"]] = bars.loc[hit, ["open", "high"]] * 1.01
    bars.to_parquet(path, index=False)
    r = (await _parity(rig))[a.gid]
    assert r["journal_match"] is False and r["mismatches"] >= 1


@pytest.mark.asyncio
async def test_p4_iex_files_leave_the_sip_section_pending(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    _day(rig, provider=IEX)
    await replay(rig)
    r = (await _parity(rig))[a.gid]
    assert r["journal_match"] is True
    assert r["sip"]["status"] == "pending" and r["ready"] is False
    assert r["backtest"] == {"fills": None, "pnl": None, "match": None}
    assert r["feeds"] == {IEX: r["live"]["fills"]}
    r = (await _parity(rig, final=True))[a.gid]
    assert r["sip"]["status"] == "pending" and r["ready"] is True


@pytest.mark.asyncio
async def test_p5_write_parity_records_rows_files_and_one_alert(rig, tmp_path):
    a = await rig.add_group("A", ["AAA"])
    b = await rig.add_group("B", ["BBB"])
    _day(rig)
    await replay(rig)
    fill = (await _fill_rows(rig, b))[0]
    async with rig.factory() as db:
        row = await db.get(IntradayEvent, fill.id)
        row.raw_price = row.raw_price + 1
        await db.commit()
    results = await _parity(rig)
    sent = []

    async def notify(event_type, severity, payload):
        sent.append((event_type, severity, payload["text"]))
        return True

    async with rig.factory() as db:
        await parity.write_parity(db, S, results, out_root=tmp_path / "out", notify=notify)
        await db.commit()
    runs = dict(tuple(r) for r in await rig.rows(
        select(StrategyGroupRun.group_id, StrategyGroupRun.outcome).where(
            StrategyGroupRun.cycle == "intraday_parity", StrategyGroupRun.session_date == S)))
    assert runs == {a.id: "ok", b.id: "error"}
    for g in (a, b):
        saved = json.loads((tmp_path / "out" / S.isoformat() / f"{g.gid}.json").read_text())
        assert saved["journal_match"] is (g is a)
    assert [(e, s) for e, s, _ in sent] == [("data_warning", "critical")]
    assert b.gid in sent[0][2] and a.gid not in sent[0][2]


@pytest.mark.asyncio
async def test_p6_a_fail_closed_group_is_replayed_only_to_its_cursor(rig, monkeypatch):
    a = await rig.add_group("A", ["AAA", "BBB"])
    _day(rig)
    real = engine_module.persist

    async def broken(db, **kw):
        if any(e.kind == "fill" and e.side == "buy" for e in kw["events"]):
            raise RuntimeError("boom")
        return await real(db, **kw)

    monkeypatch.setattr(engine_module, "persist", broken)
    await replay(rig)
    async with rig.factory() as db:
        meta = (await db.execute(select(StrategyGroupRun.meta).where(
            StrategyGroupRun.group_id == a.id, StrategyGroupRun.cycle == "intraday"))
        ).scalar_one()
    assert meta["fail_closed_reason"].startswith("step failed 3x")
    outcome = await rig.scalar(select(StrategyGroupRun.outcome).where(
        StrategyGroupRun.group_id == a.id, StrategyGroupRun.cycle == "intraday"))
    assert outcome == "fail_closed"
    assert pd.Timestamp(meta["cursor"]) < T0 + 30 * M
    r = (await _parity(rig))[a.gid]
    assert r["journal_match"] is True and r["mismatches"] == 0
    assert r["cursor"] == meta["cursor"]


@pytest.mark.asyncio
async def test_p7_a_clean_sip_day_matches_the_backtest(rig):
    a = await rig.add_group("A", ["AAA", "BBB"])
    _day(rig)
    await replay(rig)
    r = (await _parity(rig))[a.gid]
    assert r["backtest"]["match"] is True
    assert r["backtest"]["fills"] == r["live"]["fills"] == r["sip"]["fills"]
    assert r["sip"]["matched"] == r["live"]["fills"]
    assert r["backtest"]["pnl"] == r["live"]["pnl"] == r["sip"]["pnl"]
    assert r["live"]["pnl"] == round(await rig.cash(a) - 2000.0, 2)


def test_p8_the_cli_without_write_writes_nothing(tmp_path, capsys):
    gid = str(uuid4())
    Journal(tmp_path / "j", S).write_context({
        "session": S.isoformat(), "rth": [T0.isoformat(), (T0 + 390 * M).isoformat()],
        "union": [], "risk_pct": 0.03, "adv": {}, "prior_providers": {},
        "written_at": T0.isoformat(),
        "groups": {gid: {"name": "ZZ-ghost", "strategy_key": M1_ORB_KEY,
                         "params": get_spec(M1_ORB_KEY).default_params(), "trade_json": {},
                         "score_floor": None, "refused": None, "shortlist": [],
                         "day_start_cash": 2000.0, "first_minute": T0.isoformat()}}}, {})
    writes = []

    def count(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().split(" ", 1)[0].upper() in ("INSERT", "UPDATE", "DELETE"):
            writes.append(statement)

    event.listen(celery_engine.sync_engine, "before_cursor_execute", count)
    try:
        rc = parity.main(["--date", S.isoformat(), "--journal-root", str(tmp_path / "j"),
                          "--out-root", str(tmp_path / "out")])
    finally:
        event.remove(celery_engine.sync_engine, "before_cursor_execute", count)
    assert rc == 0 and writes == []
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("PARITY "))
    assert json.loads(line[len("PARITY "):])[gid]["status"] == "engine_unfinished"
    assert not (tmp_path / "out").exists()


def test_p7_sip_pnl_uses_the_ledger_s_cent_rounding(monkeypatch, tmp_path):
    """Same fills, same P&L: the SIP section's P&L is the replayed day's cash, rounded to
    cents each minute like the ledger, not a sum of 6-dp fill prices (20.04 is a price
    where the two differ by a cent)."""
    from datetime import date as date_

    from quant import config as qconfig
    from quant.backtest.intraday import DayContext, GroupDayState, Pending, _ref, step
    from quant.backtest.intraday_costs import IntradayCostModel
    from quant.engine.trade_rules import IntradayTradeSettings

    monkeypatch.setattr(qconfig, "BARS_ROOT", tmp_path)
    t1 = T0 + 40 * M
    rth = (T0, T0 + 390 * M)
    state = GroupDayState(date_(2026, 10, 21), 2000.0, {}, [], {}, 2000.0)
    state.pending.append(Pending(_ref("buy", "AAA", t1 - M, "entry"), "AAA", "buy", "market",
                                 "entry", t1 - M, t1 + 2 * M, None, 1.0, 2000.0, 0.5, None,
                                 None))
    ctx, events = DayContext.from_prior({}), []
    for t, o, lo, c in ((t1, 20.04, 19.94, 20.04), (t1 + M, 20.04, 19.04, 19.24)):
        ctx.add_minute(t, {"AAA": {"open": o, "high": o + 0.1, "low": lo, "close": c,
                                   "volume": 1000.0}})
        events += step(state, ctx, t, strategy=None, strategy_cfg=None,
                       trade=IntradayTradeSettings(), costs=IntradayCostModel(), adv={},
                       gating="ok", score_floor=None, watched=["AAA"], shortlist=["AAA"],
                       rth=rth, risk_pct=0.03, mode="live")
    fills = [e for e in events if e.kind == "fill"]
    assert [(e.side, e.reason) for e in fills] == [("buy", "entry"), ("sell", "hard_stop")]
    unrounded = round(sum((e.qty * e.eff_price if e.side == "sell" else -e.qty * e.eff_price)
                          for e in fills), 2)
    ledger = round(state.cash - 2000.0, 2)
    assert unrounded != ledger
    monkeypatch.setattr(parity, "_replay", lambda *a, **kw: (events, state))
    sip = parity._sip_section(None, "g", t1 + M, [], ["AAA"], S)
    assert sip["status"] == "ok" and sip["fills"] == 2
    assert sip["pnl"] == ledger
