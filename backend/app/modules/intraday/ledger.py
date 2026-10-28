"""The 1m group's sim ledger (P5c D-7R/D-11): one minute's simulator Events
booked as ``intraday_events`` rows plus the matching sim orders, fills, lots and
cash, and the drift checks that keep the DB equal to the engine's day state.

Fills are priced by the same IntradayCostModel ``step`` used, at the bar time;
a buy's stop is recomputed from the pending order because a lot entered and
stopped out in the same minute no longer exists after ``step``.
"""

from __future__ import annotations

from dataclasses import asdict, fields
from datetime import date

import pandas as pd

from quant.backtest.intraday import GroupDayState, OpenLot, Pending, _cents
from quant.backtest.intraday_costs import IntradayCostModel

from app.modules.intraday.models import IntradayEvent
from app.modules.simledger.service import SimLedgerService, _dec

COSTS = IntradayCostModel()

_LOT_TS = ("fill_bar_ts", "flatten_decide_ts")
_PENDING_TS = ("decided_bar_ts", "expires_bar_ts")


class LedgerDrift(RuntimeError):
    pass


def _ts_out(v):
    return v.isoformat() if v is not None else None


def _ts_in(v):
    return pd.Timestamp(v).tz_convert("UTC") if v is not None else None


def _dump(obj, ts_fields) -> dict:
    d = asdict(obj)
    for k in ts_fields:
        d[k] = _ts_out(d[k])
    return d


def _load(cls, d: dict, ts_fields):
    kw = {f.name: d[f.name] for f in fields(cls)}
    for k in ts_fields:
        kw[k] = _ts_in(kw[k])
    return cls(**kw)


def state_to_json(state: GroupDayState) -> dict:
    return {
        "session_date": state.session_date.isoformat(),
        "cash": state.cash,
        "day_start_equity": state.day_start_equity,
        "entries_paused_reason": state.entries_paused_reason,
        "entries_today": dict(state.entries_today),
        "last_close": dict(state.last_close),
        "lots": [_dump(state.lots[s], _LOT_TS) for s in sorted(state.lots)],
        "pending": [_dump(p, _PENDING_TS) for p in state.pending],
    }


def state_from_json(d: dict) -> GroupDayState:
    lots = [_load(OpenLot, x, _LOT_TS) for x in d["lots"]]
    return GroupDayState(
        session_date=date.fromisoformat(d["session_date"]),
        cash=d["cash"],
        lots={lot.symbol: lot for lot in lots},
        pending=[_load(Pending, x, _PENDING_TS) for x in d["pending"]],
        entries_today=dict(d["entries_today"]),
        day_start_equity=d["day_start_equity"],
        entries_paused_reason=d["entries_paused_reason"],
        last_close=dict(d["last_close"]),
    )


def check_pre(account, positions, state: GroupDayState) -> None:
    if abs(float(account.cash) - state.cash) > 1e-6:
        raise LedgerDrift(f"cash {account.cash} != engine {state.cash}")
    held = {p.symbol for p in positions}
    if held != set(state.lots):
        raise LedgerDrift(f"open lots {sorted(held)} != engine {sorted(state.lots)}")
    for p in positions:
        lot = state.lots[p.symbol]
        if abs(float(p.shares) - lot.shares) > 1e-6 or abs(float(p.stop) - lot.stop) > 1e-6:
            raise LedgerDrift(f"{p.symbol}: lot {p.shares}@stop {p.stop} != engine "
                              f"{lot.shares}@stop {lot.stop}")


def check_post(account, state: GroupDayState) -> None:
    if abs(_cents(float(account.cash)) - state.cash) > 1e-6:
        raise LedgerDrift(f"cash {account.cash} != engine {state.cash} after booking")


def _num(v):
    return _dec(v) if v is not None else None


async def persist(db, *, group_id, account, session, events, state, pending_before, adv,
                  providers, mode) -> None:
    # event rows stay unflushed until the drift checks ran, so a re-booked minute
    # surfaces as LedgerDrift rather than as a unique violation
    with db.no_autoflush:
        for seq, e in enumerate(events):
            row = IntradayEvent(
                group_id=group_id, session_date=session, minute_ts=e.bar_ts.to_pydatetime(),
                seq=seq, kind=e.kind, side=e.side, symbol=e.symbol, reason=e.reason, ref=e.ref,
                order_kind=e.order_kind, raw_price=_num(e.raw_price),
                eff_price=_num(e.eff_price), qty=_num(e.qty), score=_num(e.score),
                r_unit=_num(e.r_unit), mode=mode,
                feed=providers.get(e.symbol) if e.kind == "fill" else None)
            db.add(row)
            if e.kind != "fill":
                continue
            if e.side == "buy":
                if await SimLedgerService.get_open_position(db, account.id, e.symbol) is not None:
                    raise LedgerDrift("open lot exists before 1m buy")
                p = pending_before[e.ref]
                stop = e.raw_price - p.stop_distance
                order = await SimLedgerService.open_or_add(
                    db, account, symbol=e.symbol, qty=e.qty, raw_price=e.raw_price, stop=stop,
                    reason="entry", idempotency_key=f"ient:{account.id}:{e.ref}",
                    trade_date=session, adv=adv.get(e.symbol), cost_model=COSTS,
                    order_type=e.order_kind, filled_at=e.bar_ts.to_pydatetime())
                if order is None:
                    raise LedgerDrift("entry already booked")
            else:
                pos = await SimLedgerService.get_open_position(db, account.id, e.symbol)
                if pos is None:
                    raise LedgerDrift(f"no open lot to sell for {e.symbol}")
                if abs(float(pos.shares) - e.qty) > 1e-6:
                    raise LedgerDrift(f"{e.symbol}: lot {pos.shares} != sell {e.qty}")
                order = await SimLedgerService.close_position(
                    db, account, pos, raw_price=e.raw_price, reason=e.reason,
                    idempotency_key=f"exit:{pos.id}", adv=adv.get(e.symbol), cost_model=COSTS,
                    order_type=e.order_kind, filled_at=e.bar_ts.to_pydatetime())
                if order is None:
                    raise LedgerDrift(f"exit already booked for {e.symbol}")
            row.sim_order_id = order.id
        for sym in sorted(state.lots):
            lot = state.lots[sym]
            pos = await SimLedgerService.get_open_position(db, account.id, sym)
            if pos is None:
                raise LedgerDrift(f"engine lot {sym} has no open position")
            pos.bars_held = lot.bars_held
            pos.high_water = _dec(lot.high_water)
    await db.flush()
