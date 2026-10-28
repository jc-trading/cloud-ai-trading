"""Intraday API (P5b).

  GET /intraday/watch?session=        the realtime subscription set by tier, what
                                      the cap dropped, and the stream's view of it
                                      (admin)
  GET /intraday/engine                the 1m engine's heartbeat and each managed 1m
                                      group's state row
  GET /intraday/groups/{group_id}?date=  one 1m group's day: state, events, ledger
                                      fills and the latest parity row

Read-only: the set is resolved the same way the market stream resolves it, and
the subscribed / rejected flags come from the stream's last heartbeat.
"""

from __future__ import annotations

import asyncio
import time
from datetime import date, datetime, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select

from quant import config as qconfig
from quant.data import registry as qregistry

from app.dependencies import DB, AdminUser, CurrentUser
from app.modules.intraday.models import IntradayEvent, IntradayGroupState
from app.modules.simledger.models import HeartbeatRecord, SimFill
from app.modules.strategy_groups.models import MANAGED_STATUSES, StrategyGroup, StrategyGroupRun

router = APIRouter(prefix="/intraday", tags=["Intraday"])
_ET = ZoneInfo("America/New_York")


def _entry(e) -> dict:
    return {"symbol": e.symbol, "tier": e.tier, "groups": list(e.groups), "reason": e.reason}


@router.get("/watch")
async def get_watch(admin: AdminUser, db: DB = None, session: date | None = Query(None)):
    beat = (await db.execute(
        select(HeartbeatRecord).where(HeartbeatRecord.name == "market_stream")
    )).scalar_one_or_none()
    meta = (beat.meta if beat is not None else None) or {}
    cap_effective = int(meta.get("cap_effective") or qconfig.STREAM_SYMBOL_CAP)
    cap = min(qconfig.STREAM_SYMBOL_CAP, cap_effective)
    s = session or qregistry.watch_session()
    try:
        kept, dropped = await asyncio.to_thread(qregistry.resolve_watch, qregistry,
                                                session=s, cap=cap)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    subscribed = meta.get("subscribed")
    rejected = set(meta.get("rejected") or [])
    return {
        "session": s.isoformat(), "cap": cap, "cap_effective": cap_effective,
        "entries": [{**_entry(e),
                     "subscribed": None if subscribed is None else e.symbol in subscribed,
                     "rejected": e.symbol in rejected} for e in kept],
        "dropped": [_entry(e) for e in dropped],
        "stream": {
            "age_s": (None if beat is None
                      else round(time.time() - beat.last_beat_at.timestamp(), 1)),
            "connected": meta.get("connected"),
            "period_key": meta.get("period_key"),
            "errors": meta.get("stream_errors") or [],
        },
    }


def _num(v):
    return float(v) if v is not None else None


def _when(v):
    return v.isoformat() if v is not None else None


def _state_fields(row) -> dict:
    return {"session_date": _when(row.session_date), "cursor_ts": _when(row.cursor_ts),
            "fail_closed_reason": row.fail_closed_reason, "minutes_live": row.minutes_live,
            "minutes_catchup": row.minutes_catchup,
            "session_closed_at": _when(row.session_closed_at)}


@router.get("/engine")
async def get_engine(user: CurrentUser, db: DB = None):
    beat = (await db.execute(
        select(HeartbeatRecord).where(HeartbeatRecord.name == "intraday_engine")
    )).scalar_one_or_none()
    rows = (await db.execute(
        select(StrategyGroup, IntradayGroupState)
        .outerjoin(IntradayGroupState, IntradayGroupState.group_id == StrategyGroup.id)
        .where(StrategyGroup.timeframe == "1m", StrategyGroup.status.in_(MANAGED_STATUSES))
        .order_by(StrategyGroup.created_at, StrategyGroup.id))).all()
    groups = []
    for group, row in rows:
        item = {"group_id": str(group.id), "name": group.name, "status": group.status}
        if row is None:
            item.update({k: None for k in (
                "session_date", "cursor_ts", "fail_closed_reason", "minutes_live",
                "minutes_catchup", "session_closed_at", "entries_paused_reason", "lots",
                "pending")})
        else:
            state = row.state_json or {}
            item.update(_state_fields(row))
            item.update({"entries_paused_reason": state.get("entries_paused_reason"),
                         "lots": state.get("lots"), "pending": state.get("pending")})
        groups.append(item)
    return {
        "heartbeat": None if beat is None else {
            "age_s": round(time.time() - beat.last_beat_at.timestamp(), 1),
            "meta": beat.meta},
        "groups": groups,
    }


@router.get("/groups/{group_id}")
async def get_group_day(group_id: UUID, user: CurrentUser, db: DB = None,
                        date: date | None = Query(None)):
    group = await db.get(StrategyGroup, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="strategy group not found")
    if group.timeframe != "1m":
        raise HTTPException(status_code=409, detail="intraday view is for 1m groups only")
    day = date or (await db.execute(
        select(func.max(IntradayEvent.session_date)).where(IntradayEvent.group_id == group_id)
    )).scalar_one_or_none() or datetime.now(timezone.utc).astimezone(_ET).date()
    row = await db.get(IntradayGroupState, group_id)
    events = (await db.execute(
        select(IntradayEvent).where(IntradayEvent.group_id == group_id,
                                    IntradayEvent.session_date == day)
        .order_by(IntradayEvent.minute_ts, IntradayEvent.seq))).scalars().all()
    fills = (await db.execute(
        select(IntradayEvent.ref, IntradayEvent.symbol, IntradayEvent.side, SimFill.price,
               SimFill.raw_price, SimFill.qty, SimFill.filled_at)
        .join(SimFill, SimFill.order_id == IntradayEvent.sim_order_id)
        .where(IntradayEvent.group_id == group_id, IntradayEvent.session_date == day,
               IntradayEvent.kind == "fill")
        .order_by(IntradayEvent.minute_ts, IntradayEvent.seq))).all()
    parity = (await db.execute(
        select(StrategyGroupRun.meta).where(StrategyGroupRun.group_id == group_id,
                                            StrategyGroupRun.cycle == "intraday_parity",
                                            StrategyGroupRun.session_date == day)
        .order_by(StrategyGroupRun.created_at.desc()).limit(1))).scalar_one_or_none()
    return {
        "group": {"id": str(group.id), "name": group.name, "status": group.status},
        "date": day.isoformat(),
        "state": ({**_state_fields(row), "state": row.state_json}
                  if row is not None and row.session_date == day else None),
        "events": [{"minute_ts": _when(e.minute_ts), "seq": e.seq, "kind": e.kind,
                    "side": e.side, "symbol": e.symbol, "reason": e.reason, "ref": e.ref,
                    "order_kind": e.order_kind, "raw_price": _num(e.raw_price),
                    "eff_price": _num(e.eff_price), "qty": _num(e.qty),
                    "r_unit": _num(e.r_unit), "score": _num(e.score), "mode": e.mode,
                    "feed": e.feed,
                    "sim_order_id": str(e.sim_order_id) if e.sim_order_id else None}
                   for e in events],
        "fills": [{"event_ref": f.ref, "symbol": f.symbol, "side": f.side,
                   "price": _num(f.price), "raw_price": _num(f.raw_price), "qty": _num(f.qty),
                   "filled_at": _when(f.filled_at)} for f in fills],
        "parity": parity,
    }
