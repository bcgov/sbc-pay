# Copyright © 2026 Province of British Columbia
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Delete unpaid OB invoices whose overdue_date has passed and notify the product.

overdue_date is set to created_on + UNPAID_INVOICE_CLEANUP_DAYS for OB invoices and restarted when an
invoice is switched to OB. Each invoice goes through PaymentService.delete_invoice, which refuses
invoices CAS shows as paid, reverses the CAS invoice and publishes an EXPIRED payment event.
"""

from datetime import UTC, datetime

from flask import current_app

from pay_api.exceptions import BusinessException
from pay_api.models import Invoice as InvoiceModel
from pay_api.models import db
from pay_api.services.invoice import OB_DUE_DATE_STATUSES
from pay_api.services.payment_service import PaymentService
from pay_api.utils.constants import PAYMENT_EVENT_EXPIRED
from pay_api.utils.enums import PaymentMethod


class UnpaidInvoiceCleanupTask:  # pylint: disable=too-few-public-methods
    """Delete overdue unpaid OB invoices."""

    @classmethod
    def cleanup_unpaid_invoices(cls) -> int:
        """Delete eligible invoices. Returns the count deleted."""
        invoices = cls._find_candidates()

        deleted = 0
        for invoice in invoices:
            if cls._delete(invoice):
                deleted += 1

        current_app.logger.info("UnpaidInvoiceCleanupTask deleted %s of %s overdue OB invoices", deleted, len(invoices))
        return deleted

    @classmethod
    def _find_candidates(cls) -> list[InvoiceModel]:
        # overdue_date is naive UTC.
        now = datetime.now(tz=UTC).replace(tzinfo=None)
        return (
            db.session.query(InvoiceModel)
            .filter(InvoiceModel.payment_method_code == PaymentMethod.ONLINE_BANKING.value)
            .filter(InvoiceModel.invoice_status_code.in_(OB_DUE_DATE_STATUSES))
            .filter(InvoiceModel.overdue_date <= now)
            .order_by(InvoiceModel.overdue_date.asc())
            .all()
        )

    @staticmethod
    def _delete(invoice: InvoiceModel) -> bool:
        try:
            PaymentService.delete_invoice(invoice.id, PAYMENT_EVENT_EXPIRED)
            db.session.commit()
            return True
        except BusinessException as exc:
            db.session.rollback()
            current_app.logger.info(
                "UnpaidInvoiceCleanupTask skipped invoice_id=%s method=%s: %s",
                invoice.id,
                invoice.payment_method_code,
                exc.code,
            )
        except Exception as exc:  # pylint: disable=broad-except
            db.session.rollback()
            current_app.logger.exception("UnpaidInvoiceCleanupTask failed for invoice_id=%s: %s", invoice.id, exc)
        return False
