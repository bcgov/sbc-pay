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

"""Tests for UnpaidInvoiceCleanupTask."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from pay_api.exceptions import BusinessException
from pay_api.models import InvoicePaymentLink as InvoicePaymentLinkModel
from pay_api.models import db
from pay_api.utils.enums import InvoiceStatus, PaymentMethod
from pay_api.utils.errors import Error
from tasks.unpaid_invoice_cleanup_task import UnpaidInvoiceCleanupTask

from .factory import factory_create_direct_pay_account, factory_create_online_banking_account, factory_invoice

DELETE = "tasks.unpaid_invoice_cleanup_task.PaymentService.delete_invoice"


@pytest.fixture
def cleanup_config(app, monkeypatch):
    """Set the cleanup config for a test."""

    def _set(methods=("ONLINE_BANKING",), days=14, batch_size=500):
        monkeypatch.setitem(app.config, "UNPAID_INVOICE_CLEANUP_PAYMENT_METHODS", list(methods))
        monkeypatch.setitem(app.config, "UNPAID_INVOICE_CLEANUP_DAYS", days)
        monkeypatch.setitem(app.config, "UNPAID_INVOICE_CLEANUP_BATCH_SIZE", batch_size)

    _set()
    return _set


def _invoice(payment_method, status, days_old, corp_type_code="CP", auth_account_id="1234"):
    if payment_method == PaymentMethod.DIRECT_PAY.value:
        account = factory_create_direct_pay_account(auth_account_id=auth_account_id)
    else:
        account = factory_create_online_banking_account(auth_account_id=auth_account_id)
    return factory_invoice(
        payment_account=account,
        payment_method_code=payment_method,
        status_code=status,
        corp_type_code=corp_type_code,
        total=50,
        created_on=datetime.now(tz=UTC) - timedelta(days=days_old),
    )


def _deleted_ids(mock_delete):
    return [call.args[0] for call in mock_delete.call_args_list]


def test_deletes_old_unpaid_ob_invoices(session, cleanup_config):
    """OB CREATED and SETTLEMENT_SCHED older than the cutoff are deleted."""
    created = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.CREATED.value, days_old=20)
    scheduled = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=15)

    with patch(DELETE) as mock_delete:
        count = UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert count == 2
    assert _deleted_ids(mock_delete) == [created.id, scheduled.id]


@pytest.mark.parametrize(
    "payment_method, status, days_old",
    [
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, 13),
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.PARTIAL.value, 30),
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.PAID.value, 30),
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.DELETED.value, 30),
        (PaymentMethod.DIRECT_PAY.value, InvoiceStatus.CREATED.value, 30),
    ],
)
def test_skips_ineligible_invoices(session, cleanup_config, payment_method, status, days_old):
    """Too recent, already paid or deleted, or a payment method not configured: not touched."""
    _invoice(payment_method, status, days_old=days_old)

    with patch(DELETE) as mock_delete:
        count = UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert count == 0
    mock_delete.assert_not_called()


def test_direct_pay_only_created_when_configured(session, cleanup_config):
    """DIRECT_PAY is picked up once configured, and only in CREATED."""
    cleanup_config(methods=("ONLINE_BANKING", "DIRECT_PAY"))
    created = _invoice(PaymentMethod.DIRECT_PAY.value, InvoiceStatus.CREATED.value, days_old=20)
    _invoice(PaymentMethod.DIRECT_PAY.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=20)

    with patch(DELETE) as mock_delete:
        UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert _deleted_ids(mock_delete) == [created.id]


def test_unsupported_payment_method_is_ignored(session, cleanup_config):
    """A payment method without cleanup rules (e.g. PAD) is never selected even if configured."""
    cleanup_config(methods=("PAD",))
    _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.CREATED.value, days_old=20)

    with patch(DELETE) as mock_delete:
        count = UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert count == 0
    mock_delete.assert_not_called()


def _link(invoice, claimed_days_ago=None, suffix=""):
    linked_at = None if claimed_days_ago is None else datetime.now(tz=UTC) - timedelta(days=claimed_days_ago)
    db.session.add(
        InvoicePaymentLinkModel(token=f"tok-{invoice.id}{suffix}", invoice_id=invoice.id, linked_at=linked_at)  # noqa: S106
    )
    db.session.commit()


def test_skips_invoices_with_only_unclaimed_link(session, cleanup_config):
    """Unclaimed express-checkout invoices are left to PaymentLinkCleanupTask."""
    invoice = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.CREATED.value, days_old=20)
    _link(invoice)

    with patch(DELETE) as mock_delete:
        UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    mock_delete.assert_not_called()


@pytest.mark.parametrize("with_unclaimed_link", [False, True])
def test_deletes_invoice_claimed_before_cutoff(session, cleanup_config, with_unclaimed_link):
    """A link claimed more than the cutoff ago is cleaned up like any other invoice."""
    invoice = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=30)
    _link(invoice, claimed_days_ago=20)
    if with_unclaimed_link:
        _link(invoice, suffix="-old")

    with patch(DELETE) as mock_delete:
        UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert _deleted_ids(mock_delete) == [invoice.id]


def test_skips_old_invoice_claimed_recently(session, cleanup_config):
    """The clock starts at the claim, so an old invoice claimed yesterday is kept."""
    invoice = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=30)
    _link(invoice, claimed_days_ago=1)

    with patch(DELETE) as mock_delete:
        UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    mock_delete.assert_not_called()


def test_batch_size_takes_oldest_first(session, cleanup_config):
    """Only batch-size invoices are processed per run, oldest first."""
    cleanup_config(batch_size=1)
    _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.CREATED.value, days_old=20)
    oldest = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.CREATED.value, days_old=40)

    with patch(DELETE) as mock_delete:
        UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert _deleted_ids(mock_delete) == [oldest.id]


@pytest.mark.parametrize(
    "error",
    [BusinessException(Error.CFS_INVOICE_BALANCE_MISMATCH), Exception("CAS down")],
)
def test_failed_delete_does_not_stop_the_batch(session, cleanup_config, error):
    """A refused or failed delete is skipped; the next invoice is still processed."""
    failing = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=30)
    ok = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=20)

    def _delete(invoice_id):
        if invoice_id == failing.id:
            raise error

    with patch(DELETE, side_effect=_delete) as mock_delete:
        count = UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert count == 1
    assert _deleted_ids(mock_delete) == [failing.id, ok.id]
