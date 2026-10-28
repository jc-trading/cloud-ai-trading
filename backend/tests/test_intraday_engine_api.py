"""P5c ``GET /intraday/engine`` and ``GET /intraday/groups/{id}`` against real
PostgreSQL (rolled back): the heartbeat and per-group state rows, one 1m
group's day of events with their ledger fills joined, the parity row, the 404 /
409 / 422 paths and the login gate (any logged-in user, not only admins). A ZZ-prefixed 1m group is inserted inside
the rolled-back transaction."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import delete, select

import app.models_registry  # noqa: F401
from quant.engine.strategies import M1_ORB_KEY, get_spec

from app.database import get_db
from app.dependencies import get_current_user
from app.modules.auth.models import User, UserRole
from app.modules.intraday.models import IntradayEvent, IntradayGroupState
from app.modules.intraday.router import router
from app.modules.simledger.models import HeartbeatRecord, SimAccount, SimFill, SimOrder
from app.modules.simledger.service import _dec
from app.modules.strategy_groups.models import StrategyGroup, StrategyGroupRun
from tests._pg_rollback import pg_session_rollback  # noqa: F401

S = date(2026, 10, 21)
T = datetime(2026, 10, 21, 14, 0, tzinfo=timezone.utc)
SCREENER = {"rules": [{"field": "market_cap", "op": ">=", "value": 100000000}]}


async def _group(db, user_id, *, timeframe="1m"):
    tag = uuid4().hex[:8]
    acct = SimAccount(user_id=user_id, name=f"ZZ-api-{tag}", is_system=True,
                      starting_capital=_dec(2000), cash=_dec(2000))
    db.add(acct)
    await db.flush()
    key = M1_ORB_KEY if timeframe == "1m" else "cat.v1.composite"
    group = StrategyGroup(name=f"ZZ-api-{tag}", market="us", strategy_key=key,
                          params_json=get_spec(key).default_params(),
                          screener_json=SCREENER if timeframe == "1m" else {},
                          trade_settings_json={}, risk_json={}, timeframe=timeframe,
                          status="active", sim_account_id=acct.id, account_is_system=True)
    db.add(group)
    await db.flush()
    return group, acct


@pytest_asyncio.fixture
async def api(pg_session_rollback):
    db = pg_session_rollback
    await db.execute(delete(HeartbeatRecord).where(HeartbeatRecord.name == "intraday_engine"))
    user_id = (await db.execute(select(User.id).where(
        User.role == UserRole.SUPER_ADMIN).limit(1))).scalar_one()
    state = SimpleNamespace(user=SimpleNamespace(id=user_id, role=UserRole.BASIC,
                                                 is_active=True))

    async def _db():
        yield db

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: state.user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:
        yield SimpleNamespace(client=client, db=db, user_id=user_id, app=app)


@pytest.mark.asyncio
async def test_a1_engine_without_heartbeat_or_state(api):
    group, _ = await _group(api.db, api.user_id)
    r = await api.client.get("/api/v1/intraday/engine")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["heartbeat"] is None
    item = next(g for g in body["groups"] if g["group_id"] == str(group.id))
    assert item["name"] == group.name and item["status"] == "active"
    assert all(item[k] is None for k in (
        "session_date", "cursor_ts", "fail_closed_reason", "minutes_live", "minutes_catchup",
        "session_closed_at", "entries_paused_reason", "lots", "pending"))
    api.db.add(HeartbeatRecord(name="intraday_engine",
                               last_beat_at=datetime.now(timezone.utc) - timedelta(seconds=7),
                               meta={"phase": "live", "lag_s": 31.0}))
    api.db.add(IntradayGroupState(group_id=group.id, session_date=S,
                                  cursor_ts=T, minutes_live=30, minutes_catchup=0,
                                  state_json={"entries_paused_reason": None,
                                              "lots": [{"symbol": "AAA"}], "pending": []}))
    await api.db.flush()
    body = (await api.client.get("/api/v1/intraday/engine")).json()
    assert body["heartbeat"]["meta"] == {"phase": "live", "lag_s": 31.0}
    assert 6 <= body["heartbeat"]["age_s"] < 60
    item = next(g for g in body["groups"] if g["group_id"] == str(group.id))
    assert (item["session_date"], item["minutes_live"], item["lots"], item["pending"]) == \
        ("2026-10-21", 30, [{"symbol": "AAA"}], [])
    assert item["cursor_ts"] == T.isoformat()


@pytest.mark.asyncio
async def test_a2_a_group_day_with_events_fills_and_parity(api):
    group, acct = await _group(api.db, api.user_id)
    order = SimOrder(account_id=acct.id, symbol="AAA", side="buy", qty=_dec(3),
                     order_type="market", status="filled", reason="entry",
                     idempotency_key=f"ient:{acct.id}:ref-b", filled_at=T + timedelta(minutes=1))
    api.db.add(order)
    await api.db.flush()
    api.db.add(SimFill(order_id=order.id, price=_dec(20.01), raw_price=_dec(20.0), qty=_dec(3),
                       filled_at=T + timedelta(minutes=1)))
    rows = [
        dict(minute_ts=T + timedelta(minutes=1), seq=0, kind="fill", ref="ref-b",
             raw_price=_dec(20.0), eff_price=_dec(20.01), qty=_dec(3), sim_order_id=order.id,
             feed="alpaca:iex"),
        dict(minute_ts=T, seq=1, kind="order", ref="ref-b", score=_dec(1.5)),
        dict(minute_ts=T, seq=0, kind="expire", ref="ref-a"),
    ]
    for r in rows:
        api.db.add(IntradayEvent(group_id=group.id, session_date=S, side="buy", symbol="AAA",
                                 reason="entry", order_kind="market", mode="live", **r))
    api.db.add(IntradayEvent(group_id=group.id, session_date=date(2026, 10, 20),
                             minute_ts=T - timedelta(days=1), seq=0, kind="order", side="buy",
                             symbol="ZZZ", reason="entry", ref="old", order_kind="market",
                             mode="live"))
    api.db.add(StrategyGroupRun(group_id=group.id, cycle="intraday_parity", session_date=S,
                                outcome="ok", meta={"journal_match": True}))
    await api.db.flush()
    r = await api.client.get(f"/api/v1/intraday/groups/{group.id}", params={"date": "2026-10-21"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["group"] == {"id": str(group.id), "name": group.name, "status": "active"}
    assert body["date"] == "2026-10-21" and body["state"] is None
    assert [(e["kind"], e["seq"]) for e in body["events"]] == \
        [("expire", 0), ("order", 1), ("fill", 0)]
    assert body["events"][2]["sim_order_id"] == str(order.id)
    assert body["fills"] == [{"event_ref": "ref-b", "symbol": "AAA", "side": "buy",
                              "price": 20.01, "raw_price": 20.0, "qty": 3.0,
                              "filled_at": (T + timedelta(minutes=1)).isoformat()}]
    assert body["parity"] == {"journal_match": True}
    api.db.add(IntradayGroupState(group_id=group.id, session_date=date(2026, 10, 20),
                                  cursor_ts=T - timedelta(days=1), state_json={"cash": 1.0}))
    await api.db.flush()
    again = (await api.client.get(f"/api/v1/intraday/groups/{group.id}",
                                  params={"date": "2026-10-21"})).json()
    assert again["state"] is None
    latest = (await api.client.get(f"/api/v1/intraday/groups/{group.id}")).json()
    assert latest["date"] == "2026-10-21"
    old = (await api.client.get(f"/api/v1/intraday/groups/{group.id}",
                                params={"date": "2026-10-20"})).json()
    assert [e["symbol"] for e in old["events"]] == ["ZZZ"] and old["parity"] is None
    assert old["state"]["session_date"] == "2026-10-20" and old["state"]["state"] == {"cash": 1.0}


@pytest.mark.asyncio
async def test_a3_unknown_group_is_404(api):
    r = await api.client.get(f"/api/v1/intraday/groups/{uuid4()}")
    assert r.status_code == 404
    assert r.json()["detail"] == "strategy group not found"


@pytest.mark.asyncio
async def test_a4_a_1d_group_is_409(api):
    group, _ = await _group(api.db, api.user_id, timeframe="1d")
    r = await api.client.get(f"/api/v1/intraday/groups/{group.id}")
    assert r.status_code == 409
    assert r.json()["detail"] == "intraday view is for 1m groups only"


@pytest.mark.asyncio
async def test_a5_a_malformed_date_is_422(api):
    group, _ = await _group(api.db, api.user_id)
    r = await api.client.get(f"/api/v1/intraday/groups/{group.id}",
                             params={"date": "2026-13-01"})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_a6_both_endpoints_need_a_login(api):
    del api.app.dependency_overrides[get_current_user]
    for url in ("/api/v1/intraday/engine", f"/api/v1/intraday/groups/{uuid4()}"):
        r = await api.client.get(url)
        assert r.status_code in (401, 403, 422), (url, r.status_code)
