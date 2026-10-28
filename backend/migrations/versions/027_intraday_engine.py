"""intraday engine tables (P5c)

``intraday_events`` is the append-only record of every simulator Event of a 1m
group, unique per (group, ref, kind); ``intraday_group_state`` holds each 1m
group's whole day state as JSON, one row per group. ``ck_group_run_cycle``
gains the ``intraday`` and ``intraday_parity`` cycles.

Revision ID: 027
Revises: 026
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '027'
down_revision: Union[str, None] = '026'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'intraday_events',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('group_id', sa.UUID(), nullable=False),
        sa.Column('session_date', sa.Date(), nullable=False),
        sa.Column('minute_ts', sa.DateTime(timezone=True), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('side', sa.String(length=4), nullable=False),
        sa.Column('symbol', sa.String(length=20), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('ref', sa.String(length=80), nullable=False),
        sa.Column('order_kind', sa.String(length=10), nullable=False),
        sa.Column('raw_price', sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column('eff_price', sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column('qty', sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column('r_unit', sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column('score', sa.Numeric(precision=12, scale=6), nullable=True),
        sa.Column('mode', sa.String(length=10), nullable=False),
        sa.Column('feed', sa.String(length=20), nullable=True),
        sa.Column('sim_order_id', sa.UUID(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.ForeignKeyConstraint(['group_id'], ['strategy_groups.id'],
                                name='fk_intraday_event_group', ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['sim_order_id'], ['sim_orders.id'],
                                name='fk_intraday_event_sim_order', ondelete='SET NULL'),
        sa.UniqueConstraint('group_id', 'ref', 'kind', name='uq_intraday_event_group_ref_kind'),
        sa.CheckConstraint("kind IN ('order', 'fill', 'expire', 'cancel')",
                           name='ck_intraday_event_kind'),
        sa.CheckConstraint("side IN ('buy', 'sell')", name='ck_intraday_event_side'),
        sa.CheckConstraint("order_kind IN ('market', 'limit', 'stop', 'target')",
                           name='ck_intraday_event_order_kind'),
        sa.CheckConstraint("mode IN ('live', 'catchup')", name='ck_intraday_event_mode'),
        sa.CheckConstraint("(kind = 'fill') = (raw_price IS NOT NULL)",
                           name='ck_intraday_event_fill'),
    )
    op.create_index('ix_intraday_events_group_session', 'intraday_events',
                    ['group_id', 'session_date'])
    op.create_table(
        'intraday_group_state',
        sa.Column('group_id', sa.UUID(), nullable=False),
        sa.Column('session_date', sa.Date(), nullable=False),
        sa.Column('cursor_ts', sa.DateTime(timezone=True), nullable=True),
        sa.Column('state_json', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('session_closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('fail_closed_reason', sa.Text(), nullable=True),
        sa.Column('minutes_live', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('minutes_catchup', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('group_id'),
        sa.ForeignKeyConstraint(['group_id'], ['strategy_groups.id'],
                                name='fk_intraday_group_state_group', ondelete='RESTRICT'),
    )
    op.drop_constraint('ck_group_run_cycle', 'strategy_group_runs', type_='check')
    op.create_check_constraint(
        'ck_group_run_cycle', 'strategy_group_runs',
        "cycle IN ('signal', 'entry', 'position', 'intraday', 'intraday_parity')")


def downgrade() -> None:
    # the 3-value CHECK cannot be rebuilt while intraday rows exist; P5c data goes with its tables
    op.execute("DELETE FROM strategy_group_runs WHERE cycle IN ('intraday', 'intraday_parity')")
    op.drop_constraint('ck_group_run_cycle', 'strategy_group_runs', type_='check')
    op.create_check_constraint('ck_group_run_cycle', 'strategy_group_runs',
                               "cycle IN ('signal', 'entry', 'position')")
    op.drop_index('ix_intraday_events_group_session', table_name='intraday_events')
    op.drop_table('intraday_group_state')
    op.drop_table('intraday_events')
