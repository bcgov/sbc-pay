"""35778-routing_slip_events

Revision ID: a7d3e9c2b5f1
Revises: f4c2a9d1b7e3
Create Date: 2026-12-07 10:00:00.000000

"""
import sqlalchemy as sa
from alembic import op


revision = 'a7d3e9c2b5f1'
down_revision = 'f4c2a9d1b7e3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'routing_slip_events',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('amount', sa.Numeric(19, 2), nullable=True),
        sa.Column('balance', sa.Numeric(19, 2), nullable=False),
        sa.Column('comment', sa.String(length=4096), nullable=True),
        sa.Column('created_by', sa.String(length=50), nullable=True),
        sa.Column('created_name', sa.String(length=100), nullable=True),
        sa.Column('created_on', sa.DateTime(timezone=True), nullable=False),
        sa.Column('event_date', sa.DateTime(timezone=True), nullable=False),
        sa.Column('event_type', sa.String(length=50), nullable=False),
        sa.Column('from_status', sa.String(length=50), nullable=True),
        sa.Column('to_status', sa.String(length=50), nullable=True),
        sa.Column('invoice_id', sa.Integer(), nullable=True),
        sa.Column('routing_slip_id', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id']),
        sa.ForeignKeyConstraint(['routing_slip_id'], ['routing_slips.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_routing_slip_events_rs_id_event_date',
        'routing_slip_events',
        ['routing_slip_id', 'event_date'],
    )


def downgrade():
    op.drop_index('ix_routing_slip_events_rs_id_event_date', table_name='routing_slip_events')
    op.drop_table('routing_slip_events')
