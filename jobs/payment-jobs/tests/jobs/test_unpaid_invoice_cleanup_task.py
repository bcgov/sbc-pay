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
import pytz

from pay_api.exceptions import BusinessException
from pay_api.models import db
from pay_api.utils.enums import InvoiceStatus, PaymentMethod
from pay_api.utils.errors import Error
from tasks.unpaid_invoice_cleanup_task import UnpaidInvoiceCleanupTask

from .factory import factory_create_direct_pay_account, factory_create_online_banking_account, factory_invoice

DELETE = "tasks.unpaid_invoice_cleanup_task.PaymentService.delete_invoice"


@pytest.fixture
def cleanup_config(app, monkeypatch):
    """Set the cleanup config for a test."""

    def _set(days=14):
        monkeypatch.setitem(app.config, "UNPAID_INVOICE_CLEANUP_DAYS", days)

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


def test_ob_overdue_date_defaults_from_created_on(session, cleanup_config):
    """A new OB invoice is overdue after 23:59:59 Pacific on created_on + UNPAID_INVOICE_CLEANUP_DAYS."""
    account = factory_create_online_banking_account(auth_account_id="1234")
    invoice = factory_invoice(
        payment_account=account,
        payment_method_code=PaymentMethod.ONLINE_BANKING.value,
        created_on=datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
    )
    # Offset comes from the tz database: BC is on permanent UTC-7 from March 2026.
    expected = pytz.timezone("America/Vancouver").localize(datetime(2026, 12, 15, 23, 59, 59))
    assert invoice.overdue_date == expected.astimezone(UTC).replace(tzinfo=None)


def test_deletes_overdue_unpaid_ob_invoices(session, cleanup_config):
    """OB CREATED and SETTLEMENT_SCHED past their overdue_date are deleted."""
    created = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.CREATED.value, days_old=20)
    scheduled = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=15)

    with patch(DELETE) as mock_delete:
        count = UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert count == 2
    assert _deleted_ids(mock_delete) == [created.id, scheduled.id]
    assert {call.args[1] for call in mock_delete.call_args_list} == {"EXPIRED"}


@pytest.mark.parametrize(
    "payment_method, status, days_old",
    [
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, 13),
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.PARTIAL.value, 30),
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.PAID.value, 30),
        (PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.DELETED.value, 30),
        (PaymentMethod.DIRECT_PAY.value, InvoiceStatus.CREATED.value, 90),
    ],
)
def test_skips_ineligible_invoices(session, cleanup_config, payment_method, status, days_old):
    """Not yet due, already paid or deleted, or not OB: not touched."""
    _invoice(payment_method, status, days_old=days_old)

    with patch(DELETE) as mock_delete:
        count = UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert count == 0
    mock_delete.assert_not_called()


def test_uses_overdue_date_not_age(session, cleanup_config):
    """An old invoice whose overdue_date was pushed out (e.g. switched to OB) is kept."""
    invoice = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.CREATED.value, days_old=30)
    invoice.overdue_date = datetime.now(tz=UTC).replace(tzinfo=None) + timedelta(days=1)
    db.session.commit()

    with patch(DELETE) as mock_delete:
        UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    mock_delete.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [BusinessException(Error.CFS_INVOICE_BALANCE_MISMATCH), Exception("CAS down")],
)
def test_failed_delete_does_not_stop_the_batch(session, cleanup_config, error):
    """A refused or failed delete is skipped; the next invoice is still processed."""
    failing = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=30)
    ok = _invoice(PaymentMethod.ONLINE_BANKING.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value, days_old=20)

    def _delete(invoice_id, _event_status):
        if invoice_id == failing.id:
            raise error

    with patch(DELETE, side_effect=_delete) as mock_delete:
        count = UnpaidInvoiceCleanupTask.cleanup_unpaid_invoices()

    assert count == 1
    assert _deleted_ids(mock_delete) == [failing.id, ok.id]
