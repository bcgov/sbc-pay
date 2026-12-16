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
"""Delete unpaid invoices older than UNPAID_INVOICE_CLEANUP_DAYS and notify the product.

Payment methods come from UNPAID_INVOICE_CLEANUP_PAYMENT_METHODS. Each invoice goes through
PaymentService.delete_invoice, which refuses invoices PayBC or CAS show as paid, reverses the CAS
invoice when there is one and publishes the DELETED payment event.

Payment links: an invoice whose only links are unclaimed is left to PaymentLinkCleanupTask. A claimed
link restarts the clock, so the age is counted from the later of created_on and the latest linked_at.
"""

from datetime import UTC, datetime, timedelta

from flask import current_app
from sqlalchemy import and_, exists, or_

from pay_api.exceptions import BusinessException
from pay_api.models import Invoice as InvoiceModel
from pay_api.models import InvoicePaymentLink as InvoicePaymentLinkModel
from pay_api.models import db
from pay_api.services.payment_service import PaymentService
from pay_api.utils.enums import InvoiceStatus, PaymentMethod

ELIGIBLE_STATUSES = {
    PaymentMethod.ONLINE_BANKING.value: (InvoiceStatus.CREATED.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value),
    PaymentMethod.DIRECT_PAY.value: (InvoiceStatus.CREATED.value,),
}


class UnpaidInvoiceCleanupTask:  # pylint: disable=too-few-public-methods
    """Delete old unpaid invoices."""

    @classmethod
    def cleanup_unpaid_invoices(cls) -> int:
        """Delete eligible invoices. Returns the count deleted."""
        days = current_app.config["UNPAID_INVOICE_CLEANUP_DAYS"]
        invoices = cls._find_candidates(days)

        deleted = 0
        for invoice in invoices:
            if cls._delete(invoice):
                deleted += 1

        current_app.logger.info(
            "UnpaidInvoiceCleanupTask deleted %s of %s invoices older than %s days",
            deleted,
            len(invoices),
            days,
        )
        return deleted

    @classmethod
    def _find_candidates(cls, days: int) -> list[InvoiceModel]:
        methods = [m for m in current_app.config["UNPAID_INVOICE_CLEANUP_PAYMENT_METHODS"] if m in ELIGIBLE_STATUSES]
        if not methods:
            current_app.logger.info("UnpaidInvoiceCleanupTask has no supported payment methods configured")
            return []

        cutoff = datetime.now(tz=UTC) - timedelta(days=days)
        link_of_invoice = InvoicePaymentLinkModel.invoice_id == InvoiceModel.id
        has_unclaimed_link = exists().where(link_of_invoice, InvoicePaymentLinkModel.linked_at.is_(None))
        has_claimed_link = exists().where(link_of_invoice, InvoicePaymentLinkModel.linked_at.isnot(None))
        claimed_after_cutoff = exists().where(link_of_invoice, InvoicePaymentLinkModel.linked_at >= cutoff)
        return (
            db.session.query(InvoiceModel)
            .filter(
                or_(
                    *[
                        and_(
                            InvoiceModel.payment_method_code == method,
                            InvoiceModel.invoice_status_code.in_(ELIGIBLE_STATUSES[method]),
                        )
                        for method in methods
                    ]
                )
            )
            .filter(InvoiceModel.created_on < cutoff)
            .filter(or_(~has_unclaimed_link, has_claimed_link))
            .filter(~claimed_after_cutoff)
            .order_by(InvoiceModel.created_on.asc())
            .limit(current_app.config["UNPAID_INVOICE_CLEANUP_BATCH_SIZE"])
            .all()
        )

    @staticmethod
    def _delete(invoice: InvoiceModel) -> bool:
        try:
            PaymentService.delete_invoice(invoice.id)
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
