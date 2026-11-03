"""outcomes.backfill: the nightly task writes its stats (or the error) to the
``outcomes_backfill`` heartbeat and never raises; it runs on the default queue
after the overnight signal slots; and the backfill skips symbols whose bars came
back unadjusted. The session is the rolled-back PG session."""

from contextlib import asynccontextmanager
from datetime import date
from uuid import uuid4

import pandas as pd
import pytest
import pytest_asyncio
from sqlalchemy import select

import app.models_registry  # noqa: F401

from app.modules.simledger import outcomes
from app.modules.simledger.models import HeartbeatRecord, Recommendation, RecommendationOutcome
from app.modules.simledger.service import _dec
from app.modules.strategy_groups.models import StrategyGroup
from app.tasks import outcome_tasks
from tests._pg_rollback import pg_session_rollback  # noqa: F401
from tests.test_outcomes_backfill import BARS

STATS = {"recs": 3, "created": 1, "updated": 0, "unchanged": 2, "pending": 0,
         "no_bars": 0, "unadjusted": 0}


@pytest_asyncio.fixture
async def task_db(pg_session_rollback, monkeypatch):
    db = pg_session_rollback

    @asynccontextmanager
    async def session_local():
        yield db

    monkeypatch.setattr(outcome_tasks, "CeleryAsyncSessionLocal", session_local)
    return db


async def _meta(db):
    return (await db.execute(select(HeartbeatRecord.meta)
                             .where(HeartbeatRecord.name == "outcomes_backfill"))).scalar_one()


@pytest.mark.asyncio
async def test_stats_land_on_the_heartbeat(task_db, monkeypatch):
    async def fake(db):
        return dict(STATS)

    monkeypatch.setattr(outcome_tasks.outcomes, "backfill", fake)
    assert await outcome_tasks._outcomes_backfill() == "ok"
    assert await _meta(task_db) == STATS


@pytest.mark.asyncio
async def test_a_failed_backfill_is_recorded_not_raised(task_db, monkeypatch):
    async def boom(db):
        raise RuntimeError("bars store unreadable")

    monkeypatch.setattr(outcome_tasks.outcomes, "backfill", boom)
    assert await outcome_tasks._outcomes_backfill() == "error"
    assert await _meta(task_db) == {"error": "backfill failed"}


def test_runs_on_the_default_queue_after_the_overnight_slots():
    from tasks.celery_app import celery_app
    assert "outcomes.backfill" not in celery_app.conf.task_routes
    entry = celery_app.conf.beat_schedule["outcomes-backfill"]
    assert entry["task"] == "outcomes.backfill"
    assert entry["schedule"].minute == {20} and entry["schedule"].hour == {4}
    assert entry["options"] == {"expires": 3300}
    assert "app.tasks.outcome_tasks" in celery_app.conf.include


async def _seed_rec(db):
    group = (await db.execute(select(StrategyGroup).order_by(StrategyGroup.created_at)
                              .limit(1))).scalar_one()
    rec = Recommendation(id=uuid4(), group_id=group.id, symbol="ZQOA",
                         trade_date=date(2026, 8, 4), direction="up",
                         confidence=_dec(70), phase="up")
    db.add(rec)
    await db.flush()
    return rec


async def _outcome(db, rec):
    return (await db.execute(select(RecommendationOutcome).where(
        RecommendationOutcome.recommendation_id == rec.id))).scalar_one_or_none()


@pytest.mark.asyncio
async def test_unadjusted_bars_are_skipped(pg_session_rollback):
    db = pg_session_rollback
    rec = await _seed_rec(db)
    raw = BARS.copy()
    raw.attrs["unadjusted"] = True

    stats = await outcomes.backfill(
        db, bars_fn=lambda symbol, tf: raw if symbol == "ZQOA" else pd.DataFrame())
    assert stats["unadjusted"] == 1
    assert await _outcome(db, rec) is None


@pytest.mark.asyncio
async def test_adjusted_bars_are_evaluated(pg_session_rollback):
    db = pg_session_rollback
    rec = await _seed_rec(db)

    stats = await outcomes.backfill(
        db, bars_fn=lambda symbol, tf: BARS if symbol == "ZQOA" else pd.DataFrame())
    assert stats["unadjusted"] == 0
    row = await _outcome(db, rec)
    assert row is not None
    assert float(row.ret_1d) == pytest.approx(104.0 / 101.0 - 1, abs=1e-6)


def test_schedule_avoids_the_signal_cycle_hours():
    from tasks.celery_app import celery_app
    schedule = celery_app.conf.beat_schedule["outcomes-backfill"]["schedule"]
    assert schedule.hour.isdisjoint({21, 22, 23, 0, 1, 2, 3})
