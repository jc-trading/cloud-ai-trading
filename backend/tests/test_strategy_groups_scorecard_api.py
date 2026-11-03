"""GET /strategy-groups/{id}/scorecard against real PostgreSQL (rolled back):
the payload shape, per-group isolation, the 1m refusal (409), unknown groups
(404), an empty group, the backfill heartbeat block, a missing SPY baseline and
the auth gate. SPY bars are a fixture frame; nothing reads the bars store."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pandas as pd
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

import app.models_registry  # noqa: F401
from quant.engine.strategies import V1_COMPOSITE_KEY, get_spec

from app.database import get_db
from app.dependencies import get_current_user
from app.modules.auth.models import User, UserRole
from app.modules.simledger import scorecard
from app.modules.simledger.models import (
    HeartbeatRecord, Recommendation, RecommendationOutcome, SimAccount,
)
from app.modules.simledger.outcomes import HORIZONS
from app.modules.simledger.service import _dec
from app.modules.strategy_groups.models import StrategyGroup
from app.modules.strategy_groups.router import router
from tests._pg_rollback import pg_session_rollback  # noqa: F401

URL = "/api/v1/strategy-groups"
SESSIONS = [d.date() for d in pd.bdate_range("2026-06-01", periods=30)]
SPY = pd.DataFrame({
    "ts": [pd.Timestamp(f"{d.isoformat()}T04:00:00Z") for d in SESSIONS],
    "open": [400.0 + i for i in range(30)],
    "high": [410.0 + i for i in range(30)],
    "low": [390.0 + i for i in range(30)],
    "close": [(400.0 + i) * (1 + 0.003 * ((i % 4) - 1.5)) for i in range(30)],
    "volume": [1_000] * 30,
})
TOP_KEYS = {"population", "baseline", "baseline_available", "min_dates", "t_threshold",
            "evaluated", "shortlisted_evaluated", "pending", "first_date", "last_date",
            "headline", "horizons", "group_id", "group_name", "backfill"}
HORIZON_KEYS = {"horizon", "n", "n_dates", "hit_rate", "mean_ret", "n_base", "n_base_dates",
                "base_hit_rate", "base_mean_ret", "mean_excess", "se_nw", "t_nw", "nw_lag",
                "verdict", "ic"}


@pytest_asyncio.fixture
async def api(pg_session_rollback, monkeypatch, tmp_path):
    db = pg_session_rollback
    admin_id = (await db.execute(select(User.id).where(
        User.role == UserRole.SUPER_ADMIN).limit(1))).scalar_one()
    user = SimpleNamespace(id=admin_id, role=UserRole.SUPER_ADMIN, is_active=True)

    async def _db():
        try:
            yield db
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: user
    monkeypatch.setattr(scorecard, "load_baseline", lambda: SPY)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:
        yield SimpleNamespace(client=client, db=db, user=user, monkeypatch=monkeypatch,
                              tmp_path=tmp_path, app=app)


async def _group(api, timeframe="1d") -> StrategyGroup:
    gid = uuid4()
    acct = SimAccount(user_id=api.user.id, name=f"grp:{gid}", is_system=True,
                      starting_capital=_dec(2000), cash=_dec(2000))
    api.db.add(acct)
    await api.db.flush()
    group = StrategyGroup(id=gid, name=f"zz-sc-{gid.hex[:8]}", strategy_key=V1_COMPOSITE_KEY,
                          params_json=get_spec(V1_COMPOSITE_KEY).default_params(),
                          status="paused", sim_account_id=acct.id, account_is_system=True,
                          timeframe=timeframe)
    api.db.add(group)
    await api.db.flush()
    return group


async def _seed(api, group, n_dates):
    dates = SESSIONS[:n_dates]
    base = scorecard.baseline_returns(SPY, dates)
    for i, d in enumerate(dates):
        for r in range(2):
            excess = 0.02 + 0.002 * ((i % 3) - 1) + 0.001 * r
            rec = Recommendation(id=uuid4(), group_id=group.id, symbol=f"ZQS{r}", trade_date=d,
                                 direction="up", confidence=_dec(60 + r), phase="up",
                                 shortlist_rank=r + 1)
            api.db.add(rec)
            await api.db.flush()
            rets = {f"ret_{h}d": None if base[d][h] is None
                    else _dec(round(base[d][h] + excess, 6)) for h in HORIZONS}
            api.db.add(RecommendationOutcome(recommendation_id=rec.id, symbol=rec.symbol,
                                             trade_date=d, base_open=_dec(100),
                                             close_d0=_dec(100), evaluated_through=d, **rets))
    await api.db.flush()


async def _get(api, gid):
    return await api.client.get(f"{URL}/{gid}/scorecard")


@pytest.mark.asyncio
async def test_a1_payload_shape_and_verdict(api):
    group = await _group(api)
    await _seed(api, group, 25)
    r = await _get(api, group.id)
    assert r.status_code == 200, r.text
    out = r.json()
    assert set(out) == TOP_KEYS
    assert out["group_id"] == str(group.id) and out["group_name"] == group.name
    for h in out["horizons"]:
        assert set(h) == HORIZON_KEYS
        assert h["n"] == 50 and h["n_dates"] == 25
        assert h["verdict"] == "above_base"
    assert out["headline"] == "above_base"
    assert out["pending"] == 0 and out["evaluated"] == 50
    assert out["first_date"] == SESSIONS[0].isoformat()
    assert out["last_date"] == SESSIONS[24].isoformat()


@pytest.mark.asyncio
async def test_a2_groups_do_not_see_each_others_rows(api):
    big = await _group(api)
    await _seed(api, big, 25)
    small = await _group(api)
    await _seed(api, small, 3)
    out = (await _get(api, small.id)).json()
    assert out["horizons"][0]["horizon"] == 1 and out["horizons"][0]["n"] == 6
    assert out["headline"] == "insufficient"
    assert (await _get(api, big.id)).json()["horizons"][0]["n"] == 50


@pytest.mark.asyncio
async def test_a3_1m_group_is_refused(api):
    group = await _group(api, timeframe="1m")
    r = await _get(api, group.id)
    assert r.status_code == 409
    assert "1m groups" in r.json()["detail"]


@pytest.mark.asyncio
async def test_a4_unknown_group_is_404(api):
    assert (await _get(api, uuid4())).status_code == 404


@pytest.mark.asyncio
async def test_a5_group_without_outcomes(api):
    group = await _group(api)
    r = await _get(api, group.id)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["headline"] == "insufficient"
    assert out["evaluated"] == 0 and out["first_date"] is None
    assert "NaN" not in r.text


@pytest.mark.asyncio
async def test_a5b_non_finite_numbers_become_null(api):
    group = await _group(api)
    real = scorecard.build_scorecard

    def poisoned(df, total_recs, baseline):
        out = real(df, total_recs, baseline)
        out["horizons"][0]["mean_excess"] = float("nan")
        out["horizons"][1]["t_nw"] = float("inf")
        return out

    api.monkeypatch.setattr(scorecard, "build_scorecard", poisoned)
    r = await _get(api, group.id)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["horizons"][0]["mean_excess"] is None
    assert out["horizons"][1]["t_nw"] is None


@pytest.mark.asyncio
async def test_a6_backfill_heartbeat_is_reported(api):
    group = await _group(api)
    at = datetime(2026, 11, 3, 4, 20, tzinfo=timezone.utc)
    row = (await api.db.execute(select(HeartbeatRecord).where(
        HeartbeatRecord.name == "outcomes_backfill"))).scalar_one_or_none()
    if row is None:
        api.db.add(HeartbeatRecord(name="outcomes_backfill", last_beat_at=at,
                                   meta={"created": 3}))
    else:
        row.last_beat_at = at
        row.meta = {"created": 3}
    await api.db.flush()
    out = (await _get(api, group.id)).json()
    assert out["backfill"] == {"last_run_at": "2026-11-03T04:20:00+00:00",
                               "meta": {"created": 3}}


@pytest.mark.asyncio
async def test_a7_no_spy_bars_means_no_verdict(api):
    group = await _group(api)
    await _seed(api, group, 25)
    api.monkeypatch.setattr(scorecard, "load_baseline", lambda: pd.DataFrame())
    out = (await _get(api, group.id)).json()
    assert out["baseline_available"] is False
    assert [h["verdict"] for h in out["horizons"]] == ["insufficient"] * 3
    assert all(h["base_hit_rate"] is None for h in out["horizons"])


@pytest.mark.asyncio
async def test_a8_requires_a_user(api):
    group = await _group(api)
    api.app.dependency_overrides.pop(get_current_user)
    assert (await _get(api, group.id)).status_code in {401, 403, 422}
