"""outcomes.backfill — nightly at 04:20 UTC on the main worker (default queue):
refresh recommendation_outcomes for every group. Idempotent; never raises.
"""

from __future__ import annotations

import logging

from celery import shared_task

from app.celery_database import CeleryAsyncSessionLocal
from app.modules.simledger import outcomes
from app.tasks.quant_tasks import _beat, _run_async

logger = logging.getLogger(__name__)


async def _outcomes_backfill() -> str:
    try:
        async with CeleryAsyncSessionLocal() as db:
            try:
                stats = await outcomes.backfill(db)
            except Exception:
                logger.exception("outcomes backfill failed")
                await db.rollback()
                stats = {"error": "backfill failed"}
            await _beat(db, "outcomes_backfill", **stats)
            await db.commit()
        return "error" if "error" in stats else "ok"
    except Exception:
        logger.exception("outcomes.backfill failed")
        return "error"


@shared_task(name="outcomes.backfill", soft_time_limit=600, time_limit=660)
def outcomes_backfill():
    return _run_async(_outcomes_backfill())
