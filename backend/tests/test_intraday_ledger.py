"""P5c 1m ledger against real PostgreSQL (rolled back): the day-state JSON
round trip, booking ``step``'s events as intraday_events plus sim orders /
fills / lots / cash at the bar time and the 1m cost model, the drift checks
before and after a minute, and the new table constraints. A ZZ-prefixed
system account and 1m group are inserted inside the rolled-back transaction;
the events come from the real simulator."""

from datetime import date
from uuid import uuid4

import pandas as pd
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

import app.models_registry  # noqa: F401
from quant.backtest.intraday import (
    DayContext, GroupDayState, OpenLot, Pending, _cents, _ref, step,
)
from quant.engine.strategies import M1_ORB_KEY, get_spec
from quant.engine.trade_rules import IntradayTradeSettings

from app.modules.auth.models import User
from app.modules.intraday.ledger import (
    COSTS, LedgerDrift, check_post, check_pre, persist, state_from_json, state_to_json,
)
from app.modules.intraday.models import IntradayEvent
from app.modules.simledger.models import SimAccount, SimFill, SimOrder, SimPosition
from app.modules.simledger.service import SimLedgerService, _dec
from app.modules.strategy_groups.models import StrategyGroup, StrategyGroupRun
from tests._pg_rollback import pg_session_rollback  # noqa: F401

S = date(2026, 10, 21)
RTH = (pd.Timestamp("2026-10-21 13:30", tz="UTC"), pd.Timestamp("2026-10-21 20:00", tz="UTC"))
M = pd.Timedelta(minutes=1)
T1 = RTH[0] + 40 * M
SCREENER = {"rules": [{"field": "market_cap", "op": ">=", "value": 100000000}]}
STOP_DISTANCE = 0.123456789


@pytest_asyncio.fixture
async def world(pg_session_rollback):
    db = pg_session_rollback
    user_id = (await db.execute(select(User.id).limit(1))).scalar_one()
    tag = uuid4().hex[:8]
    acct = SimAccount(user_id=user_id, name=f"ZZ-1m-ledger-{tag}", is_system=True,
                      starting_capital=_dec(2000), cash=_dec(2000))
    db.add(acct)
    await db.flush()
    group = StrategyGroup(name=f"ZZ-1m-ledger-{tag}", market="us", strategy_key=M1_ORB_KEY,
                          params_json=get_spec(M1_ORB_KEY).default_params(),
                          screener_json=SCREENER, trade_settings_json={}, risk_json={},
                          timeframe="1m", status="active", sim_account_id=acct.id,
                          account_is_system=True)
    db.add(group)
    await db.flush()
    return db, acct, group


def _bar(o, h=None, lo=None, c=None, v=5000.0):
    return {"open": float(o), "high": float(h if h is not None else o + 0.2),
            "low": float(lo if lo is not None else o - 0.2),
            "close": float(c if c is not None else o), "volume": float(v)}


def _pending(sym, decided, stop_distance=STOP_DISTANCE, ttl=3):
    return Pending(_ref("buy", sym, decided, "entry"), sym, "buy", "market", "entry", decided,
                   decided + ttl * M, None, 1.25, 2000.0, stop_distance, None, None)


def _run(state, ctx, t, bars, watched):
    ctx.add_minute(t, bars)
    pending_before = {p.ref: p for p in state.pending}
    events = step(state, ctx, t, strategy=None, strategy_cfg=None,
                  trade=IntradayTradeSettings(), costs=COSTS, adv={}, gating="ok",
                  score_floor=None, watched=watched, shortlist=watched, rth=RTH,
                  risk_pct=0.03, mode="live")
    return events, pending_before


async def _persist(db, acct, group, events, state, pending_before, feeds=None):
    await persist(db, group_id=group.id, account=acct, session=S, events=events, state=state,
                  pending_before=pending_before, adv={},
                  providers=feeds if feeds is not None else {"AAA": "alpaca:iex"},
                  mode="live")


def _fresh_state():
    return GroupDayState(S, 2000.0, {}, [], {}, 2000.0)


async def _rows(db, group):
    return list((await db.execute(select(IntradayEvent).where(
        IntradayEvent.group_id == group.id).order_by(IntradayEvent.minute_ts,
                                                     IntradayEvent.seq))).scalars().all())


async def _buy_at_t1(db, acct, group):
    state, ctx = _fresh_state(), DayContext.from_prior({})
    state.pending.append(_pending("AAA", T1 - M))
    events, before = _run(state, ctx, T1, {"AAA": _bar(20.0, h=20.5, lo=19.95)}, ["AAA"])
    await _persist(db, acct, group, events, state, before)
    check_post(acct, state)
    await _next_minute(db, acct)
    return state, ctx, events


async def _next_minute(db, acct):
    """The engine re-reads the account each minute: cash comes back at 2 dp."""
    await db.flush()
    await db.refresh(acct)


def test_l1_state_json_round_trip():
    t = RTH[0] + 3 * M
    lot = OpenLot("BBB", 12.5, 20.012, 19.8, None, t, 0.212, 20.3, 4, 30, RTH[1] - 6 * M)
    lot2 = OpenLot("AAA", 3.0, 10.0, 9.5, 11.0, t, 0.5, 10.0, 0, None, RTH[1] - 6 * M)
    pend = [_pending("CCC", t), Pending("sell:BBB:x:max_hold", "BBB", "sell", "market",
                                        "max_hold", t, None, None, None, None, None, None,
                                        None), _pending("DDD", t - M)]
    s = GroupDayState(S, 1234.56, {"BBB": lot, "AAA": lot2}, pend, {"BBB": 1}, 2000.0,
                      "intraday_loss_pause", {"BBB": 20.25, "AAA": 10.1})
    d = state_to_json(s)
    assert [x["symbol"] for x in d["lots"]] == ["AAA", "BBB"]
    assert [x["ref"] for x in d["pending"]] == [p.ref for p in pend]
    assert set(d) == {"session_date", "cash", "day_start_equity", "entries_paused_reason",
                      "entries_today", "last_close", "lots", "pending"}
    assert state_from_json(d) == s
    empty = _fresh_state()
    assert state_from_json(state_to_json(empty)) == empty


@pytest.mark.asyncio
async def test_l2_a_buy_books_order_fill_and_lot_at_the_bar(world):
    db, acct, group = world
    state, ctx = _fresh_state(), DayContext.from_prior({})
    state.pending += [_pending("AAA", T1 - 5 * M, ttl=1), _pending("AAA", T1 - M)]
    events, before = _run(state, ctx, T1, {"AAA": _bar(20.0, h=20.5, lo=19.95)}, ["AAA"])
    assert [(e.kind, e.symbol) for e in events] == [("expire", "AAA"), ("fill", "AAA")]
    await _persist(db, acct, group, events, state, before)
    rows = await _rows(db, group)
    assert [(r.seq, r.kind, r.mode) for r in rows] == [(0, "expire", "live"), (1, "fill", "live")]
    fill_row = rows[1]
    assert fill_row.feed == "alpaca:iex" and rows[0].feed is None
    order = (await db.execute(select(SimOrder).where(
        SimOrder.id == fill_row.sim_order_id))).scalar_one()
    e = events[1]
    assert order.order_type == "market" and order.idempotency_key == f"ient:{acct.id}:{e.ref}"
    assert order.filled_at == T1.to_pydatetime()
    fill = (await db.execute(select(SimFill).where(SimFill.order_id == order.id))).scalar_one()
    assert float(fill.price) == float(_dec(COSTS.entry_fill(20.0)))
    assert fill.filled_at == T1.to_pydatetime()
    pos = await SimLedgerService.get_open_position(db, acct.id, "AAA")
    lot = state.lots["AAA"]
    assert (float(pos.avg_cost), float(pos.stop), float(pos.r_unit), float(pos.shares)) == \
        (lot.avg_cost, lot.stop, lot.r_unit, lot.shares)


@pytest.mark.asyncio
async def test_l3_entered_and_stopped_in_one_minute(world):
    db, acct, group = world
    state, ctx = _fresh_state(), DayContext.from_prior({})
    state.pending.append(_pending("AAA", T1 - M))
    events, before = _run(state, ctx, T1, {"AAA": _bar(20.0, h=20.1, lo=19.5)}, ["AAA"])
    assert [(e.kind, e.side, e.reason) for e in events] == \
        [("fill", "buy", "entry"), ("fill", "sell", "hard_stop")]
    assert state.lots == {}
    await _persist(db, acct, group, events, state, before)
    pos = (await db.execute(select(SimPosition).where(
        SimPosition.account_id == acct.id, SimPosition.symbol == "AAA"))).scalar_one()
    assert pos.status == "closed" and pos.close_reason == "hard_stop"
    assert pos.closed_at == T1.to_pydatetime()
    assert float(pos.stop) == round(20.0 - STOP_DISTANCE, 6)
    sell = (await db.execute(select(SimOrder).where(
        SimOrder.account_id == acct.id, SimOrder.side == "sell"))).scalar_one()
    assert sell.order_type == "stop"


@pytest.mark.asyncio
async def test_l4_flatten_at_last_close_without_a_bar(world):
    db, acct, group = world
    state, ctx, _ = await _buy_at_t1(db, acct, group)
    last = RTH[1] - M
    events, before = _run(state, ctx, last, {}, ["AAA"])
    assert [(e.kind, e.reason) for e in events] == \
        [("order", "flatten"), ("fill", "flatten_last_close"), ("cancel", "lot closed")]
    await _persist(db, acct, group, events, state, before, feeds={})
    row = next(r for r in await _rows(db, group) if r.reason == "flatten_last_close")
    assert row.feed is None and row.reason == "flatten_last_close"
    order = (await db.execute(select(SimOrder).where(
        SimOrder.id == row.sim_order_id))).scalar_one()
    assert order.order_type == "market" and order.filled_at == last.to_pydatetime()
    assert await SimLedgerService.get_open_positions(db, acct.id) == []


@pytest.mark.asyncio
async def test_l5_cash_after_booking_equals_the_engine_cash(world):
    db, acct, group = world
    state = _fresh_state()
    state.pending.append(_pending("AAA", T1 - M))
    ctx = DayContext.from_prior({})
    events, before = _run(state, ctx, T1, {"AAA": _bar(20.0, h=20.5, lo=19.95)}, ["AAA"])
    await _persist(db, acct, group, events, state, before)
    assert float(acct.cash) != state.cash
    assert _cents(float(acct.cash)) == state.cash
    check_post(acct, state)
    await _next_minute(db, acct)
    assert float(acct.cash) == state.cash
    events, before = _run(state, ctx, T1 + M, {"AAA": _bar(20.3, h=20.4, lo=17.0)}, ["AAA"])
    await _persist(db, acct, group, events, state, before)
    check_post(acct, state)
    await db.flush()
    await db.refresh(acct)
    assert float(acct.cash) == state.cash
    acct.cash = _dec(float(acct.cash) + 0.02)
    with pytest.raises(LedgerDrift):
        check_post(acct, state)


@pytest.mark.asyncio
async def test_l6_a_cent_of_cash_drift_is_caught_before_the_minute(world):
    db, acct, group = world
    state = _fresh_state()
    check_pre(acct, [], state)
    acct.cash = _dec(2000.01)
    with pytest.raises(LedgerDrift, match="cash"):
        check_pre(acct, [], state)


@pytest.mark.asyncio
async def test_l7_an_open_lot_the_engine_does_not_know_is_drift(world):
    db, acct, group = world
    state, ctx, _ = await _buy_at_t1(db, acct, group)
    check_pre(acct, await SimLedgerService.get_open_positions(db, acct.id), state)
    db.add(SimPosition(account_id=acct.id, symbol="ZZQ", status="open", shares=_dec(1),
                       avg_cost=_dec(5), stop=_dec(4), r_unit=_dec(1), high_water=_dec(5),
                       entry_date=S, adds_done=0, reversal_count=0, bars_held=0))
    await db.flush()
    with pytest.raises(LedgerDrift, match="open lots"):
        check_pre(acct, await SimLedgerService.get_open_positions(db, acct.id), state)
    pos = await SimLedgerService.get_open_position(db, acct.id, "AAA")
    pos.stop = _dec(float(pos.stop) - 0.01)
    lot_state = state_from_json(state_to_json(state))
    lot_state.lots.pop("ZZQ", None)
    with pytest.raises(LedgerDrift):
        check_pre(acct, [pos], lot_state)


@pytest.mark.asyncio
async def test_l8_a_buy_over_an_existing_open_lot_is_refused_not_pyramided(world):
    db, acct, group = world
    db.add(SimPosition(account_id=acct.id, symbol="AAA", status="open", shares=_dec(2),
                       avg_cost=_dec(19), stop=_dec(18), r_unit=_dec(1), high_water=_dec(19),
                       entry_date=S, adds_done=0, reversal_count=0, bars_held=0))
    await db.flush()
    state, ctx = _fresh_state(), DayContext.from_prior({})
    state.pending.append(_pending("AAA", T1 - M))
    events, before = _run(state, ctx, T1, {"AAA": _bar(20.0, h=20.5, lo=19.95)}, ["AAA"])
    with pytest.raises(LedgerDrift, match="open lot exists"):
        await _persist(db, acct, group, events, state, before)
    pos = await SimLedgerService.get_open_position(db, acct.id, "AAA")
    assert float(pos.shares) == 2.0 and pos.adds_done == 0
    assert float(acct.cash) == 2000.0


@pytest.mark.asyncio
async def test_l9_booking_the_same_minute_twice_is_drift_without_duplicates(world):
    db, acct, group = world
    state, ctx = _fresh_state(), DayContext.from_prior({})
    state.pending += [_pending("ZZX", T1 - 5 * M, ttl=1), _pending("AAA", T1 - M)]
    events, before = _run(state, ctx, T1, {"AAA": _bar(20.0, h=20.5, lo=19.95)}, ["AAA"])
    await _persist(db, acct, group, events, state, before)
    with pytest.raises(LedgerDrift):
        async with db.begin_nested():
            await _persist(db, acct, group, events, state, before)
    assert len(await _rows(db, group)) == len(events)
    assert (await db.execute(select(func.count()).select_from(SimOrder).where(
        SimOrder.account_id == acct.id))).scalar_one() == 1


@pytest.mark.asyncio
async def test_l10_a_surviving_lot_writes_back_bars_held_and_high_water(world):
    db, acct, group = world
    state, ctx, _ = await _buy_at_t1(db, acct, group)
    events, before = _run(state, ctx, T1 + M, {"AAA": _bar(20.4, h=21.234567891, lo=20.3)},
                          ["AAA"])
    assert events == []
    await _persist(db, acct, group, events, state, before)
    pos = await SimLedgerService.get_open_position(db, acct.id, "AAA")
    lot = state.lots["AAA"]
    assert lot.bars_held == 2 and pos.bars_held == 2
    assert float(pos.high_water) == lot.high_water == round(21.234567891, 6)


@pytest.mark.asyncio
async def test_l11_constraints(world):
    db, acct, group = world

    def ev(**over):
        base = dict(group_id=group.id, session_date=S, minute_ts=T1.to_pydatetime(), seq=0,
                    kind="order", side="buy", symbol="AAA", reason="entry", ref="r1",
                    order_kind="market", mode="live")
        base.update(over)
        return IntradayEvent(**base)

    db.add(ev())
    await db.flush()
    for bad in (ev(), ev(ref="r2", kind="bogus"), ev(ref="r3", kind="fill"),
                ev(ref="r4", raw_price=_dec(1))):
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                db.add(bad)
                await db.flush()
    async with db.begin_nested():
        db.add(StrategyGroupRun(group_id=group.id, cycle="intraday", session_date=S,
                                outcome="ok", meta={}))
        await db.flush()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await db.execute(text(
                "insert into strategy_group_runs (id, group_id, cycle, session_date, outcome) "
                "values (gen_random_uuid(), :g, 'bad', :d, 'ok')"), {"g": group.id, "d": S})
