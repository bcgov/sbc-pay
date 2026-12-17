"""35673 - OB overdue_date backfill

Revision ID: 1efdac235b16
Revises: f4c2a9d1b7e3
Create Date: 2026-12-16 10:00:00.000000

"""
from alembic import op


revision = '1efdac235b16'
down_revision = 'f4c2a9d1b7e3'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("set statement_timeout=20000;")
    # Clock starts at the later of created_on and the latest claimed link (the job's old rule). overdue_date is
    # 23:59:59 Pacific on start date + 14 days, stored as naive UTC like ob_overdue_date().
    op.execute("""
               UPDATE invoices i
               SET overdue_date = (
                       ((date((GREATEST(
                           i.created_on,
                           COALESCE((SELECT MAX(l.linked_at AT TIME ZONE 'UTC')
                                     FROM invoice_payment_links l
                                     WHERE l.invoice_id = i.id), i.created_on)
                       ) AT TIME ZONE 'UTC') AT TIME ZONE 'America/Vancouver') + 14) + TIME '23:59:59')
                       AT TIME ZONE 'America/Vancouver'
                   ) AT TIME ZONE 'UTC'
               WHERE i.payment_method_code = 'ONLINE_BANKING'
                 AND i.invoice_status_code IN ('CREATED', 'SETTLEMENT_SCHED')
               """)


def downgrade():
    # The EFT default is never read for OB invoices, so there is nothing to restore.
    pass
