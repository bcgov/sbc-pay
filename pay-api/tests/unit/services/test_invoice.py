# Copyright © 2024 Province of British Columbia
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

"""Tests to assure the FeeSchedule Service.

Test-Suite to ensure that the FeeSchedule Service is working as expected.
"""

from datetime import UTC, date, datetime
from unittest.mock import patch

import pytest
import pytz
from freezegun import freeze_time

from pay_api.exceptions import BusinessException
from pay_api.models import FeeSchedule
from pay_api.services.invoice import Invoice as Invoice_service
from pay_api.utils.constants import ALL_ALLOWED_ROLES
from pay_api.utils.enums import InvoiceStatus, PaymentMethod
from tests.utilities.base_test import (
    factory_invoice,
    factory_payment,
    factory_payment_account,
    factory_payment_line_item,
)


def test_invoice_eft_created_return_completed(session):
    """Assert that the invoice is saved to the table."""
    payment_account = factory_payment_account()
    payment = factory_payment()
    payment_account.save()
    payment.save()
    i = factory_invoice(
        status_code=InvoiceStatus.APPROVED.value,
        payment_account=payment_account,
        payment_method_code=PaymentMethod.EFT.value,
    )
    i.save()
    fee_schedule = FeeSchedule.find_by_filing_type_and_corp_type("CP", "OTANN")
    line = factory_payment_line_item(i.id, fee_schedule_id=fee_schedule.fee_schedule_id)
    line.save()
    invoice = Invoice_service.find_by_id(i.id, skip_auth_check=True).asdict()

    assert invoice is not None
    assert invoice["payment_method"] == PaymentMethod.EFT.value
    assert invoice["status_code"] == InvoiceStatus.APPROVED.value


def test_invoice_saved_from_new(session):
    """Assert that the invoice is saved to the table."""
    payment_account = factory_payment_account()
    payment = factory_payment()
    payment_account.save()
    payment.save()
    i = factory_invoice(payment_account=payment_account)
    i.save()
    fee_schedule = FeeSchedule.find_by_filing_type_and_corp_type("CP", "OTANN")
    line = factory_payment_line_item(i.id, fee_schedule_id=fee_schedule.fee_schedule_id)
    line.save()
    invoice = Invoice_service.find_by_id(i.id, skip_auth_check=True)

    assert invoice is not None
    assert invoice.id is not None
    assert invoice.invoice_status_code is not None
    assert invoice.refund is None
    assert invoice.payment_date is None
    assert invoice.total is not None
    assert invoice.paid is not None
    assert invoice.payment_line_items is not None
    assert invoice.folio_number is not None
    assert invoice.business_identifier is not None


def test_invoice_invalid_lookup(session):
    """Test invalid lookup."""
    with pytest.raises(BusinessException) as excinfo:
        Invoice_service.find_by_id(999, skip_auth_check=True)
    assert excinfo.type == BusinessException


def test_invoice_find_by_id(session):
    """Assert that the invoice is saved to the table."""
    payment_account = factory_payment_account()
    payment_account.save()
    i = factory_invoice(payment_account=payment_account)
    i.save()

    invoice = Invoice_service.find_by_id(i.id, skip_auth_check=True)

    assert invoice is not None
    assert invoice.id is not None
    assert invoice.invoice_status_code is not None
    assert invoice.refund is None
    assert invoice.payment_date is None
    assert invoice.total is not None
    assert invoice.paid is not None
    assert not invoice.payment_line_items


def test_invoice_with_temproary_business_identifier(session):
    """Assert that the invoice dictionary is not include temproary business identifier."""
    payment_account = factory_payment_account()
    payment = factory_payment()
    payment_account.save()
    payment.save()
    i = factory_invoice(payment_account=payment_account, business_identifier="Tzxcasd")
    i.save()
    fee_schedule = FeeSchedule.find_by_filing_type_and_corp_type("CP", "OTANN")
    line = factory_payment_line_item(i.id, fee_schedule_id=fee_schedule.fee_schedule_id)
    line.save()
    invoice = Invoice_service.find_by_id(i.id, skip_auth_check=True)
    assert invoice is not None
    assert invoice.id is not None
    assert invoice.invoice_status_code is not None
    assert invoice.refund is None
    assert invoice.payment_date is None
    assert invoice.total is not None
    assert invoice.paid is not None
    assert invoice.payment_line_items is not None
    assert invoice.folio_number is not None
    assert invoice.business_identifier is not None
    invoice_dict = invoice.asdict()
    assert invoice_dict.get("business_identifier") is None


@pytest.mark.parametrize(
    "allow_linking_key,has_linking_key,business_identifier,expected_account_id",
    [
        (True, True, "CP0001234", None),  # linking-key branch: no account_id
        (False, True, "CP0001234", "VENDOR_777"),  # linking-key not allowed, use account id only
        (True, True, None, "VENDOR_777"),  # no business_identifier - account id only
        (True, False, "CP0001234", "VENDOR_777"),  # no linking key present - use account
    ],
)
def test_check_for_auth_linking_key(
    session, monkeypatch, allow_linking_key, has_linking_key, business_identifier, expected_account_id
):
    """Assert _check_for_auth only takes the linking-key/business-identifier branch when explicitly allowed."""
    payment_account = factory_payment_account(auth_account_id="VENDOR_777")
    payment_account.save()
    invoice_dao = factory_invoice(payment_account=payment_account, business_identifier=business_identifier)
    invoice_dao.save()

    monkeypatch.setattr(
        "pay_api.utils.user_context.get_account_linking_key",
        lambda: "test-linking-key" if has_linking_key else None,
    )

    with patch("pay_api.services.invoice.check_auth", return_value={"roles": []}) as mock_check_auth:
        Invoice_service._check_for_auth(invoice_dao, allow_linking_key=allow_linking_key)  # pylint: disable=protected-access

    mock_check_auth.assert_called_once()
    called_args, called_kwargs = mock_check_auth.call_args
    assert called_args[0] == business_identifier
    assert called_kwargs.get("account_id") == expected_account_id
    assert called_kwargs.get("one_of_roles") == ALL_ALLOWED_ROLES


def _pacific_as_utc(local: datetime) -> datetime:
    """Return a Pacific wall time as naive UTC, the way overdue_date is stored."""
    return pytz.timezone("America/Vancouver").localize(local).astimezone(UTC).replace(tzinfo=None)


def _ob_invoice(created_on, status_code=InvoiceStatus.CREATED.value, payment_method=PaymentMethod.ONLINE_BANKING.value):
    payment_account = factory_payment_account(payment_method_code=payment_method)
    payment_account.save()
    invoice = factory_invoice(
        payment_account=payment_account,
        status_code=status_code,
        payment_method_code=payment_method,
        created_on=created_on,
    )
    invoice.save()
    return invoice


@pytest.mark.parametrize(
    "created_on, expected",
    [
        (datetime(2026, 12, 1, 18, 0, tzinfo=UTC), date(2026, 12, 15)),
        # 05:00 UTC is the previous evening in Pacific time.
        (datetime(2026, 12, 1, 5, 0, tzinfo=UTC), date(2026, 12, 14)),
    ],
)
def test_payment_due_date_ob(session, created_on, expected):
    """Assert the OB due date is created_on + UNPAID_INVOICE_CLEANUP_DAYS as a Pacific date."""
    invoice = _ob_invoice(created_on)
    assert Invoice_service.payment_due_date(invoice) == expected


def test_payment_due_date_reads_overdue_date(session):
    """Assert the due date follows overdue_date, e.g. after a switch to OB restarted it."""
    invoice = _ob_invoice(datetime(2026, 12, 1, 18, 0, tzinfo=UTC))
    invoice.overdue_date = _pacific_as_utc(datetime(2026, 12, 19, 23, 59, 59))
    invoice.save()
    assert Invoice_service.payment_due_date(invoice) == date(2026, 12, 19)


def test_non_ob_invoice_keeps_eft_overdue_date(session):
    """Assert non-OB invoices still get the EFT statement overdue date (15th of the month after next)."""
    invoice = _ob_invoice(datetime(2026, 12, 1, 18, 0, tzinfo=UTC), payment_method=PaymentMethod.DIRECT_PAY.value)
    assert invoice.overdue_date.date() == date(2027, 2, 15)


@pytest.mark.parametrize(
    "status_code, payment_method",
    [
        (InvoiceStatus.PARTIAL.value, PaymentMethod.ONLINE_BANKING.value),
        (InvoiceStatus.PAID.value, PaymentMethod.ONLINE_BANKING.value),
        (InvoiceStatus.CREATED.value, PaymentMethod.DIRECT_PAY.value),
    ],
)
def test_payment_due_date_not_shown(session, status_code, payment_method):
    """Assert no due date for invoices the cleanup job never deletes."""
    invoice = _ob_invoice(datetime(2026, 12, 1, 18, 0, tzinfo=UTC), status_code, payment_method)
    assert Invoice_service.payment_due_date(invoice) is None


def test_payment_deadline_vars():
    """Assert the due date is formatted for templates."""
    assert Invoice_service.payment_deadline_vars(date(2026, 12, 9)) == {"paymentDueDate": "December 9, 2026"}
    assert Invoice_service.payment_deadline_vars(None) == {}


@pytest.mark.parametrize(
    "now, expected",
    [
        ("2026-12-01T18:00:00Z", {"paymentSubmitByDate": "December 10, 2026"}),
        ("2026-12-10T18:00:00Z", {"paymentSubmitByDate": "December 10, 2026"}),
        ("2026-12-11T18:00:00Z", {}),
    ],
)
def test_payment_submit_by_vars(session, now, expected):
    """Assert the submit-by date is 5 days before the due date and dropped once it has passed."""
    with freeze_time(now):
        assert Invoice_service.payment_submit_by_vars(date(2026, 12, 15)) == expected
    assert Invoice_service.payment_submit_by_vars(None) == {}
