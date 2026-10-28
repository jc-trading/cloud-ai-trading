"""Intraday watch rows (P5b).

One row per symbol on an active 1m strategy group's shortlist for one session,
written by the nightly ``intraday.nightly`` task (raw SQL from
``quant.data.registry``, which replaces a group's rows for a session as a whole)
and read by the stream resolver and the watch API.

Intraday engine tables (P5c): ``intraday_events`` is the append-only record of
every simulator Event of a 1m group, and ``intraday_group_state`` holds each
group's whole in-memory day state; the engine writes both in one transaction
per group per minute.
"""

from uuid import uuid4

from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, ForeignKeyConstraint, Index, Integer, Numeric,
    String, Text, UniqueConstraint, func, text
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.database import Base


class IntradayWatch(Base):
    __tablename__ = "intraday_watch"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    session_date = Column(Date, nullable=False)
    group_id = Column(UUID(as_uuid=True), nullable=False)
    symbol = Column(String(20), nullable=False)
    rank = Column(Integer, nullable=False)
    score = Column(Numeric(12, 6), nullable=True)
    reason = Column(String(200), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(["group_id"], ["strategy_groups.id"],
                             name="fk_intraday_watch_group", ondelete="RESTRICT"),
        UniqueConstraint("session_date", "group_id", "symbol",
                         name="uq_intraday_watch_session_group_symbol"),
        CheckConstraint("rank >= 1", name="ck_intraday_watch_rank"),
        Index("ix_intraday_watch_session", "session_date"),
    )


class IntradayEvent(Base):
    __tablename__ = "intraday_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    group_id = Column(UUID(as_uuid=True), nullable=False)
    session_date = Column(Date, nullable=False)
    minute_ts = Column(DateTime(timezone=True), nullable=False)
    seq = Column(Integer, nullable=False)
    kind = Column(String(10), nullable=False)
    side = Column(String(4), nullable=False)
    symbol = Column(String(20), nullable=False)
    reason = Column(Text, nullable=False)
    ref = Column(String(80), nullable=False)
    order_kind = Column(String(10), nullable=False)
    raw_price = Column(Numeric(18, 6), nullable=True)
    eff_price = Column(Numeric(18, 6), nullable=True)
    qty = Column(Numeric(18, 6), nullable=True)
    r_unit = Column(Numeric(18, 6), nullable=True)
    score = Column(Numeric(12, 6), nullable=True)
    mode = Column(String(10), nullable=False)
    feed = Column(String(20), nullable=True)
    sim_order_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(["group_id"], ["strategy_groups.id"],
                             name="fk_intraday_event_group", ondelete="RESTRICT"),
        ForeignKeyConstraint(["sim_order_id"], ["sim_orders.id"],
                             name="fk_intraday_event_sim_order", ondelete="SET NULL"),
        UniqueConstraint("group_id", "ref", "kind", name="uq_intraday_event_group_ref_kind"),
        CheckConstraint("kind IN ('order', 'fill', 'expire', 'cancel')",
                        name="ck_intraday_event_kind"),
        CheckConstraint("side IN ('buy', 'sell')", name="ck_intraday_event_side"),
        CheckConstraint("order_kind IN ('market', 'limit', 'stop', 'target')",
                        name="ck_intraday_event_order_kind"),
        CheckConstraint("mode IN ('live', 'catchup')", name="ck_intraday_event_mode"),
        CheckConstraint("(kind = 'fill') = (raw_price IS NOT NULL)",
                        name="ck_intraday_event_fill"),
        Index("ix_intraday_events_group_session", "group_id", "session_date"),
    )


class IntradayGroupState(Base):
    __tablename__ = "intraday_group_state"

    group_id = Column(UUID(as_uuid=True), primary_key=True)
    session_date = Column(Date, nullable=False)
    cursor_ts = Column(DateTime(timezone=True), nullable=True)
    state_json = Column(JSONB(), nullable=False)
    session_closed_at = Column(DateTime(timezone=True), nullable=True)
    fail_closed_reason = Column(Text, nullable=True)
    minutes_live = Column(Integer, nullable=False, server_default=text("0"))
    minutes_catchup = Column(Integer, nullable=False, server_default=text("0"))
    updated_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now(), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(["group_id"], ["strategy_groups.id"],
                             name="fk_intraday_group_state_group", ondelete="RESTRICT"),
    )
