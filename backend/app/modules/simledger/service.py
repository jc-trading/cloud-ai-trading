"""Sim-ledger service (R1-3): bookkeeping for the simulation-only platform.

This layer ONLY books trades — orders, fills, position lots, cash — under an
idempotency key so a re-run cycle can never double-book. WHICH trades to make
(funnel, sizing, exits) is decided elsewhere: the scheduled cycle tasks apply
`quant.engine` pure functions, and manual user trades arrive with an explicit
quantity from the API. Every fill is priced through the same CostModel the
backtest used, so the live scoreboard stays comparable to the backtest.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from quant import config
from quant.backtest.costs import CostModel
from quant.engine import sizing

from app.modules.simledger.models import (
    AccountSnapshot, SimAccount, SimFill, SimOrder, SimPosition,
)

_COSTS = CostModel()

SYSTEM_ACCOUNT_NAME = "system-对照"


def _dec(x: float | Decimal) -> Decimal:
    return Decimal(str(round(float(x), 6)))


def entry_cost_price(raw_price: float, adv: float | None = None) -> float:
    """The cost-model buy price — sizing must use THIS, not the raw quote, or a
    cash-bound size books above available cash (review #26; the backtest sizes
    on the cost-inclusive price, simulator.py)."""
    return _COSTS.entry_fill(float(raw_price), adv=adv)


class SimLedgerError(Exception):
    pass


class InsufficientCash(SimLedgerError):
    pass


class SimLedgerService:

    @staticmethod
    async def get_or_create_account(db: AsyncSession, user_id: UUID,
                                    name: str = "default", *, is_system: bool = False,
                                    starting_capital: float = 2000.0) -> SimAccount:
        row = (await db.execute(
            select(SimAccount).where(SimAccount.user_id == user_id,
                                     SimAccount.name == name)
        )).scalar_one_or_none()
        if row is not None:
            return row
        acct = SimAccount(user_id=user_id, name=name, is_system=is_system,
                          starting_capital=_dec(starting_capital),
                          cash=_dec(starting_capital))
        db.add(acct)
        await db.flush()
        return acct

    @staticmethod
    async def already_booked(db: AsyncSession, idempotency_key: str) -> bool:
        row = (await db.execute(
            select(SimOrder.id).where(SimOrder.idempotency_key == idempotency_key)
        )).scalar_one_or_none()
        return row is not None

    @staticmethod
    async def get_open_position(db: AsyncSession, account_id: UUID,
                                symbol: str) -> SimPosition | None:
        return (await db.execute(
            select(SimPosition).where(SimPosition.account_id == account_id,
                                      SimPosition.symbol == symbol,
                                      SimPosition.status == "open")
        )).scalar_one_or_none()

    @staticmethod
    async def get_open_positions(db: AsyncSession, account_id: UUID) -> list[SimPosition]:
        return list((await db.execute(
            select(SimPosition).where(SimPosition.account_id == account_id,
                                      SimPosition.status == "open")
        )).scalars().all())

    @staticmethod
    async def get_positions_closed_on(db: AsyncSession, account_id: UUID,
                                      session_date: date) -> list[SimPosition]:
        """Lots closed during the ET session `session_date`. The entry cycle needs
        them because a same-session exit must neither free a slot nor allow a
        re-entry — the backtest's exited_today set."""
        return list((await db.execute(
            select(SimPosition).where(
                SimPosition.account_id == account_id,
                SimPosition.status == "closed",
                cast(func.timezone("America/New_York", SimPosition.closed_at),
                     Date) == session_date)
        )).scalars().all())

    @staticmethod
    def _fills_on(session_date: date, side: str):
        return (select(SimOrder.symbol, SimFill.raw_price, SimFill.price, SimFill.qty)
                .join(SimFill, SimFill.order_id == SimOrder.id)
                .where(SimOrder.side == side, SimOrder.status == "filled",
                       cast(func.timezone("America/New_York", SimOrder.filled_at),
                            Date) == session_date))

    @staticmethod
    async def cash_from_exits_on(db: AsyncSession, account: SimAccount,
                                 session_date: date) -> float:
        """Cash raised by lots SOLD during this ET session. open_once entries are
        funded from the session's OPENING cash, so the backtest's cash_at_open is
        current cash minus this (simulator.py). Read-only."""
        rows = (await db.execute(
            SimLedgerService._fills_on(session_date, "sell")
            .where(SimOrder.account_id == account.id))).all()
        return float(sum(float(r.price) * float(r.qty) for r in rows))

    @staticmethod
    async def get_entry_fills_on(db: AsyncSession, account: SimAccount,
                                 session_date: date) -> list[tuple[str, float]]:
        """(symbol, raw fill price) for lots BOUGHT during this ET session — the
        reconciliation sentinel's input. Read-only."""
        rows = (await db.execute(
            SimLedgerService._fills_on(session_date, "buy")
            .where(SimOrder.account_id == account.id))).all()
        return [(r.symbol, float(r.raw_price)) for r in rows]

    @staticmethod
    async def open_or_add(db: AsyncSession, account: SimAccount, *, symbol: str,
                          qty: float, raw_price: float, stop: float, reason: str,
                          idempotency_key: str, trade_date: date,
                          adv: float | None = None,
                          recommendation_id: UUID | None = None,
                          position: SimPosition | None = None,
                          equity_for_risk: float | None = None,
                          risk_pct: float = config.PER_TRADE_RISK_PCT,
                          cost_model: CostModel | None = None, order_type: str = "market",
                          filled_at: datetime | None = None) -> SimOrder | None:
        """BUY: open a new lot, or pyramid into the existing open lot (the lot
        mutates — one open lot per account+symbol by schema). Returns None when
        this idempotency key was already booked (re-run safe). The last three
        kwargs let the 1m engine pass the bar time and the 1m cost model;
        omitted, behaviour is unchanged."""
        if qty <= 0 or raw_price <= 0 or _dec(qty) <= 0:
            raise SimLedgerError(f"bad qty/price for {symbol}: {qty}/{raw_price}")
        if await SimLedgerService.already_booked(db, idempotency_key):
            return None
        price = (cost_model or _COSTS).entry_fill(float(raw_price), adv=adv)
        cost = qty * price
        if cost > float(account.cash) + 1e-9:
            raise InsufficientCash(
                f"{symbol}: cost {cost:.2f} > cash {float(account.cash):.2f}")

        pos = position if position is not None \
            else await SimLedgerService.get_open_position(db, account.id, symbol)
        if pos is None:
            pos = SimPosition(account_id=account.id, symbol=symbol, status="open",
                              shares=_dec(qty), avg_cost=_dec(price), stop=_dec(stop),
                              r_unit=_dec(price - stop), high_water=_dec(price),
                              entry_date=trade_date, adds_done=0,
                              reversal_count=0, bars_held=0)
            db.add(pos)
            await db.flush()
        else:
            new_total = float(pos.shares) + qty
            pos.avg_cost = _dec(sizing.blend_avg_cost(
                float(pos.shares), float(pos.avg_cost), qty, price))
            pos.shares = _dec(new_total)
            new_stop = max(float(pos.stop), stop)         # adds never lower the stop
            if equity_for_risk is not None and equity_for_risk > 0:
                # review #34: after an add, combined risk-at-stop must stay
                # within the per-trade budget — the backtest applies this after
                # every pyramid (simulator.py); live must match
                new_stop = sizing.raise_stop_for_combined_risk(
                    new_total, float(pos.avg_cost), equity_for_risk, new_stop,
                    risk_pct=risk_pct)
            pos.stop = _dec(new_stop)
            pos.adds_done = int(pos.adds_done) + 1

        order = SimOrder(account_id=account.id, position_id=pos.id,
                         recommendation_id=recommendation_id, symbol=symbol,
                         side="buy", qty=_dec(qty), order_type=order_type,
                         status="filled", reason=reason,
                         idempotency_key=idempotency_key,
                         filled_at=(filled_at if filled_at is not None
                                    else datetime.now(timezone.utc)))
        db.add(order)
        await db.flush()
        if filled_at is not None:
            db.add(SimFill(order_id=order.id, price=_dec(price),
                           raw_price=_dec(raw_price), qty=_dec(qty), filled_at=filled_at))
        else:
            db.add(SimFill(order_id=order.id, price=_dec(price),
                           raw_price=_dec(raw_price), qty=_dec(qty)))
        account.cash = _dec(float(account.cash) - cost)
        return order

    @staticmethod
    async def close_position(db: AsyncSession, account: SimAccount,
                             position: SimPosition, *, raw_price: float,
                             reason: str, idempotency_key: str,
                             adv: float | None = None,
                             cost_model: CostModel | None = None, order_type: str = "market",
                             filled_at: datetime | None = None) -> SimOrder | None:
        """SELL the whole lot (rev2 has no partial take-profit). Returns None
        when already booked under this idempotency key. The last three kwargs
        let the 1m engine pass the bar time and the 1m cost model; omitted,
        behaviour is unchanged."""
        if position.status != "open":
            raise SimLedgerError(f"{position.symbol}: position not open")
        if await SimLedgerService.already_booked(db, idempotency_key):
            return None
        qty = float(position.shares)
        price = (cost_model or _COSTS).exit_fill(float(raw_price), adv=adv)

        order = SimOrder(account_id=account.id, position_id=position.id,
                         symbol=position.symbol, side="sell", qty=_dec(qty),
                         order_type=order_type, status="filled", reason=reason,
                         idempotency_key=idempotency_key,
                         filled_at=(filled_at if filled_at is not None
                                    else datetime.now(timezone.utc)))
        db.add(order)
        await db.flush()
        if filled_at is not None:
            db.add(SimFill(order_id=order.id, price=_dec(price),
                           raw_price=_dec(raw_price), qty=_dec(qty), filled_at=filled_at))
        else:
            db.add(SimFill(order_id=order.id, price=_dec(price),
                           raw_price=_dec(raw_price), qty=_dec(qty)))
        account.cash = _dec(float(account.cash) + qty * price)
        position.status = "closed"
        position.close_reason = reason
        position.closed_at = filled_at if filled_at is not None else datetime.now(timezone.utc)
        return order

    @staticmethod
    def equity(account: SimAccount, open_positions: list[SimPosition],
               quotes: dict[str, float]) -> float:
        """Cash + open lots marked at the given quotes (avg_cost fallback when a
        quote is missing — the cycle's stale-quote guard alerts separately)."""
        mtm = float(account.cash)
        for p in open_positions:
            q = quotes.get(p.symbol)
            mtm += float(p.shares) * (float(q) if q else float(p.avg_cost))
        return mtm

    @staticmethod
    async def snapshot(db: AsyncSession, account: SimAccount, snapshot_date: date,
                       quotes: dict[str, float], *,
                       positions: list[SimPosition] | None = None,
                       equity: float | None = None) -> AccountSnapshot:
        """Upsert the daily equity point for the dashboard curve. Callers that
        already hold the open positions / computed equity may pass them
        (review #5: signal_cycle re-queried both right after computing them);
        omitted -> queried/computed here as before."""
        if positions is None:
            positions = await SimLedgerService.get_open_positions(db, account.id)
        eq = SimLedgerService.equity(account, positions, quotes) \
            if equity is None else float(equity)
        row = (await db.execute(
            select(AccountSnapshot).where(
                AccountSnapshot.account_id == account.id,
                AccountSnapshot.snapshot_date == snapshot_date)
        )).scalar_one_or_none()
        if row is None:
            row = AccountSnapshot(account_id=account.id, snapshot_date=snapshot_date,
                                  equity=_dec(eq), cash=account.cash,
                                  open_positions=len(positions))
            db.add(row)
        else:
            row.equity = _dec(eq)
            row.cash = account.cash
            row.open_positions = len(positions)
        return row
