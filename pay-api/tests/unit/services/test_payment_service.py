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

"""Tests to assure the Payment Service.

Test-Suite to ensure that the FeeSchedule Service is working as expected.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from requests import Response
from requests.exceptions import ConnectionError, ConnectTimeout, HTTPError
from sbc_common_components.utils.enums import QueueMessageTypes

from pay_api.exceptions import BusinessException, ServiceUnavailableException
from pay_api.models import CfsAccount, FeeSchedule, Invoice, Payment, PaymentAccount
from pay_api.models import FeeCode as FeeCodeModel
from pay_api.models import PaymentTransaction as PaymentTransactionModel
from pay_api.models import RoutingSlip as RoutingSlipModel
from pay_api.services import CFSService
from pay_api.services.fee_schedule import FeeSchedule as FeeScheduleService
from pay_api.services.internal_pay_service import InternalPayService
from pay_api.services.invoice import Invoice as InvoiceService
from pay_api.services.payment_account import PaymentAccount as PaymentAccountService
from pay_api.services.payment_line_item import PaymentLineItem
from pay_api.services.payment_service import PaymentService
from pay_api.utils.constants import ALL_ALLOWED_ROLES, EDIT_ROLE, PAYMENT_EVENT_EXPIRED
from pay_api.utils.enums import InvoiceStatus, PaymentMethod, PaymentStatus, RoutingSlipStatus, TransactionStatus
from pay_api.utils.errors import Error
from pay_api.utils.util import current_local_time
from tests.utilities.base_test import (
    factory_corp_type_model,
    factory_distribution_code,
    factory_distribution_link,
    factory_fee_model,
    factory_fee_schedule_model,
    factory_filing_type_model,
    factory_invoice,
    factory_invoice_reference,
    factory_payment,
    factory_payment_account,
    factory_payment_line_item,
    factory_payment_transaction,
    factory_routing_slip,
    get_auth_basic_user,
    get_auth_premium_user,
    get_auth_staff,
    get_payment_request,
    get_payment_request_with_payment_method,
    get_payment_request_with_service_fees,
    get_routing_slip_payment_request,
    get_zero_dollar_payment_request,
)

test_user_token = {"preferred_username": "test"}


def test_create_payment_record(session, public_user_mock):
    """Assert that the payment records are created."""
    payment_response = PaymentService.create_invoice(get_payment_request(), get_auth_basic_user())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_basic_user().get("account").get("id"))
    account_id = account_model.id
    assert account_id is not None
    assert payment_response.get("id") is not None
    # Create another payment with same request, the account should be the same
    PaymentService.create_invoice(get_payment_request(), get_auth_basic_user())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_basic_user().get("account").get("id"))

    assert account_id == account_model.id


def test_create_payment_record_with_direct_pay(session, public_user_mock):
    """Assert that the payment records are created."""
    payment_response = PaymentService.create_invoice(
        get_payment_request(), get_auth_basic_user(PaymentMethod.DIRECT_PAY.value)
    )
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_basic_user().get("account").get("id"))
    account_id = account_model.id
    assert account_id is not None
    assert payment_response.get("id") is not None
    # Create another payment with same request, the account should be the same
    PaymentService.create_invoice(get_payment_request(), get_auth_basic_user())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_basic_user().get("account").get("id"))

    assert account_id == account_model.id


def test_create_payment_record_with_internal_pay(session, public_user_mock):
    """Assert that the payment records are created."""
    # Create invoice without routing slip.
    payment_response = PaymentService.create_invoice(get_routing_slip_payment_request(), get_auth_staff())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_staff().get("account").get("id"))
    account_id = account_model.id
    assert account_id is not None
    assert payment_response.get("id") is not None

    rs_number = "123456789"
    rs = factory_routing_slip(number=rs_number, payment_account_id=account_id, remaining_amount=50.00)
    rs.save()

    # Create another invoice with a routing slip.
    PaymentService.create_invoice(get_routing_slip_payment_request(), get_auth_staff())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_staff().get("account").get("id"))

    assert account_id == account_model.id

    rs = RoutingSlipModel.find_by_number(rs_number)
    assert rs.remaining_amount == 0.0
    """12033 - Scenario 1.

    Manual transaction reduces RS to 0.00
    Routing slip status becomes Completed
    """
    assert rs.status == RoutingSlipStatus.COMPLETE.name


def test_create_payment_record_rollback(session, public_user_mock):
    """Assert that the payment records are created."""
    # Mock here that the invoice update fails here to test the rollback scenario
    with patch("pay_api.services.invoice.Invoice.flush", side_effect=Exception("mocked error")):
        with pytest.raises(Exception) as excinfo:
            PaymentService.create_invoice(get_payment_request(), get_auth_basic_user())
        assert excinfo.type is Exception

    with patch(
        "pay_api.services.direct_sale_service.DirectSaleService.create_invoice",
        side_effect=Exception("mocked error"),
    ):
        with pytest.raises(Exception) as excinfo:
            PaymentService.create_invoice(
                get_payment_request_with_payment_method(payment_method=PaymentMethod.DIRECT_PAY.value),
                get_auth_basic_user(),
            )
        assert excinfo.type is Exception


def test_create_payment_record_rollback_on_paybc_connection_error(session, public_user_mock):
    """Assert that the payment records are not created."""
    # Create a payment account
    factory_payment_account()

    # Mock here that the invoice update fails here to test the rollback scenario
    with patch(
        "pay_api.services.oauth_service.requests.post",
        side_effect=ConnectionError("mocked error"),
    ):
        with pytest.raises(ServiceUnavailableException) as excinfo:
            PaymentService.create_invoice(get_payment_request(), get_auth_basic_user())
        assert excinfo.type == ServiceUnavailableException

    with patch(
        "pay_api.services.oauth_service.requests.post",
        side_effect=ConnectTimeout("mocked error"),
    ):
        with pytest.raises(ServiceUnavailableException) as excinfo:
            PaymentService.create_invoice(get_payment_request(), get_auth_basic_user())
        assert excinfo.type == ServiceUnavailableException

    with patch(
        "pay_api.services.oauth_service.requests.post",
        side_effect=HTTPError("mocked error"),
    ) as post_mock:
        post_mock.status_Code = 503
        with pytest.raises(HTTPError) as excinfo:
            PaymentService.create_invoice(get_payment_request(), get_auth_basic_user())
        assert excinfo.type == HTTPError


def test_create_zero_dollar_payment_record(session, public_user_mock):
    """Assert that the payment records are created and completed."""
    payment_response = PaymentService.create_invoice(get_zero_dollar_payment_request(), get_auth_basic_user())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_basic_user().get("account").get("id"))
    account_id = account_model.id
    assert account_id is not None
    assert payment_response.get("id") is not None
    assert payment_response.get("status_code") == "COMPLETED"
    # Create another payment with same request, the account should be the same
    PaymentService.create_invoice(get_zero_dollar_payment_request(), get_auth_basic_user())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_basic_user().get("account").get("id"))
    assert account_id == account_model.id
    assert payment_response.get("status_code") == "COMPLETED"


def test_create_payment_record_with_rs(session, public_user_mock):
    """Assert that the payment records are created and completed."""
    payment_account = factory_payment_account()
    payment_account.save()
    rs = factory_routing_slip(payment_account_id=payment_account.id, total=1000, remaining_amount=1000)
    rs.save()
    cfs_response = {
        "invoice_number": "abcde",
    }

    request = get_payment_request()
    request["accountInfo"] = {"routingSlip": rs.number}
    with patch.object(CFSService, "create_account_invoice", return_value=cfs_response) as mock_post:
        PaymentService.create_invoice(request, get_auth_basic_user())
        mock_post.assert_called()

    request = get_zero_dollar_payment_request()
    request["accountInfo"] = {"routingSlip": rs.number}
    with patch.object(CFSService, "create_account_invoice", return_value=cfs_response) as mock_post:
        PaymentService.create_invoice(request, get_auth_basic_user())
        mock_post.assert_not_called()


def test_delete_payment(session, auth_mock, public_user_mock):
    """Assert that the payment records are soft deleted."""
    payment_account = factory_payment_account()
    # payment = factory_payment()
    payment_account.save()
    # payment.save()
    cfs_account = CfsAccount.find_by_account_id(payment_account.id)[0]
    invoice = factory_invoice(payment_account, total=10, payment_method_code=PaymentMethod.DRAWDOWN.value)
    invoice.cfs_account_id = cfs_account.id
    invoice.save()
    invoice_reference = factory_invoice_reference(invoice.id, invoice_number="INV-001").save()

    # Create a payment for this reference
    payment = factory_payment(invoice_number=invoice_reference.invoice_number, invoice_amount=10).save()

    fee_schedule = FeeSchedule.find_by_filing_type_and_corp_type("CP", "OTANN")
    line = factory_payment_line_item(invoice.id, fee_schedule_id=fee_schedule.fee_schedule_id)
    line.save()
    transaction = factory_payment_transaction(payment.id)
    transaction.save()

    PaymentService.delete_invoice(invoice.id)
    invoice = Invoice.find_by_id(invoice.id)

    payment = Payment.find_by_id(payment.id)

    assert invoice.invoice_status_code == InvoiceStatus.DELETED.value
    assert payment.payment_status_code == PaymentStatus.DELETED.value


def test_delete_completed_payment(session, auth_mock):
    """Assert that the payment records are soft deleted."""
    payment_account = factory_payment_account()
    payment_account.save()
    invoice = factory_invoice(payment_account)
    invoice.save()
    invoice_reference = factory_invoice_reference(invoice.id).save()

    payment = factory_payment(
        invoice_number=invoice_reference.invoice_number,
        payment_status_code=PaymentStatus.COMPLETED.value,
    ).save()

    fee_schedule = FeeSchedule.find_by_filing_type_and_corp_type("CP", "OTANN")
    line = factory_payment_line_item(invoice.id, fee_schedule_id=fee_schedule.fee_schedule_id)
    line.save()
    transaction = factory_payment_transaction(payment.id)
    transaction.save()

    with pytest.raises(Exception) as excinfo:
        PaymentService.delete_invoice(invoice.id)
    assert excinfo.type == BusinessException


def test_delete_direct_pay_invoice_pay_connector_down(session, auth_mock, public_user_mock):
    """Assert delete_invoice raises SERVICE_UNAVAILABLE when pay-connector is unreachable for a DIRECT_PAY invoice."""
    payment_account = factory_payment_account()
    payment_account.save()
    invoice = factory_invoice(payment_account, payment_method_code=PaymentMethod.DIRECT_PAY.value)
    invoice.save()
    invoice_reference = factory_invoice_reference(invoice.id).save()
    payment = factory_payment(invoice_number=invoice_reference.invoice_number).save()
    factory_payment_transaction(payment.id, status_code=TransactionStatus.FAILED.value).save()

    with patch(
        "pay_api.services.payment_service.DirectSaleService.query_order_status",
        side_effect=HTTPError("502 Server Error"),
    ):
        with pytest.raises(BusinessException) as excinfo:
            PaymentService.delete_invoice(invoice.id)
        assert excinfo.value.code == Error.SERVICE_UNAVAILABLE.code


def test_create_bcol_payment(session, public_user_mock):
    """Assert that the payment records are created."""
    payment_response = PaymentService.create_invoice(
        get_payment_request_with_payment_method(payment_method="DRAWDOWN", business_identifier="CP0002000"),
        get_auth_premium_user(),
    )
    assert payment_response is not None
    assert payment_response.get("payment_method") == "DRAWDOWN"
    assert payment_response.get("status_code") == "COMPLETED"


def test_create_payment_record_with_service_charge(session, public_user_mock):
    """Assert that the payment records are created."""
    # Create a payment request for corp type BC
    payment_response = PaymentService.create_invoice(get_payment_request_with_service_fees(), get_auth_basic_user())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_basic_user().get("account").get("id"))
    account_id = account_model.id
    assert account_id is not None
    assert payment_response.get("id") is not None
    assert payment_response.get("service_fees") == 1.50


def test_create_pad_payment(session, public_user_mock):
    """Assert that the payment records are created."""
    factory_payment_account(payment_method_code=PaymentMethod.PAD.value).save()

    payment_response = PaymentService.create_invoice(
        get_payment_request_with_service_fees(business_identifier="CP0002000"),
        get_auth_premium_user(),
    )
    assert payment_response is not None
    assert payment_response.get("payment_method") == PaymentMethod.PAD.value
    assert payment_response.get("status_code") == InvoiceStatus.APPROVED.value


def test_create_online_banking_payment(session, public_user_mock):
    """Assert that the payment records are created."""
    factory_payment_account(payment_method_code=PaymentMethod.ONLINE_BANKING.value).save()

    payment_response = PaymentService.create_invoice(
        get_payment_request_with_service_fees(business_identifier="CP0002000"),
        get_auth_premium_user(),
    )
    assert payment_response is not None
    assert payment_response.get("payment_method") == PaymentMethod.ONLINE_BANKING.value
    assert payment_response.get("status_code") == PaymentStatus.CREATED.value


def test_patch_online_banking_payment_to_cc(session, public_user_mock):
    """Assert that the payment records are created."""
    payment_account = factory_payment_account(payment_method_code=PaymentMethod.ONLINE_BANKING.value).save()
    payment_account.save()
    ob_cfs_id = CfsAccount.find_by_account_id(payment_account.id)[0].id
    # payment.save()
    payment_response = PaymentService.create_invoice(
        get_payment_request_with_service_fees(business_identifier="CP0002000"),
        get_auth_premium_user(),
    )
    invoice_id = payment_response.get("id")

    factory_invoice_reference(invoice_id).save()

    request = {"paymentInfo": {"methodOfPayment": PaymentMethod.CC.value}}

    invoice_response = PaymentService.update_invoice(invoice_id, request)
    assert invoice_response.get("payment_method") == PaymentMethod.CC.value
    # OB→CC with an existing CFS reference keeps the OB CFS account so PayBC can settle it.
    assert Invoice.find_by_id(invoice_id).cfs_account_id == ob_cfs_id


def _fresh_switchable_invoice(
    payment_method: str = PaymentMethod.DIRECT_PAY.value,
    status: str = InvoiceStatus.CREATED.value,
):
    account = factory_payment_account()
    account.save()
    invoice = factory_invoice(payment_account=account, payment_method_code=payment_method, status_code=status)
    invoice.save()
    return invoice


def test_convert_noop_when_target_matches_current(session, public_user_mock):
    """Same-method request returns without raising."""
    invoice = _fresh_switchable_invoice(payment_method=PaymentMethod.DIRECT_PAY.value)
    PaymentService._convert_invoice_payment_method(
        invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.DIRECT_PAY.value}}
    )


def test_convert_rejects_when_status_not_created(session, public_user_mock):
    """APPROVED (released PAD) can no longer be switched."""
    invoice = _fresh_switchable_invoice(
        payment_method=PaymentMethod.PAD.value,
        status=InvoiceStatus.APPROVED.value,
    )
    with pytest.raises(BusinessException):
        PaymentService._convert_invoice_payment_method(
            invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.CC.value}}
        )


def test_convert_rejects_target_outside_allowlist(session, public_user_mock):
    """Target method outside {CC, DIRECT_PAY, ONLINE_BANKING, PAD} is rejected."""
    invoice = _fresh_switchable_invoice(payment_method=PaymentMethod.DIRECT_PAY.value)
    with pytest.raises(BusinessException):
        PaymentService._convert_invoice_payment_method(
            invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.EFT.value}}
        )


def test_convert_to_eft_when_payment_account_is_eft(session, public_user_mock):
    """A CREATED invoice can be switched to EFT when the linked payment account's method is EFT."""
    account = factory_payment_account(payment_method_code=PaymentMethod.EFT.value).save()
    invoice = factory_invoice(
        payment_account=account,
        payment_method_code=PaymentMethod.DIRECT_PAY.value,
        status_code=InvoiceStatus.CREATED.value,
    ).save()
    with patch("pay_api.services.base_payment_system.PaymentSystemService.release_payment_or_reversal") as release:
        PaymentService._convert_invoice_payment_method(
            invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.EFT.value}}
        )
    release.assert_called_once()
    updated = Invoice.find_by_id(invoice.id)
    assert updated.payment_method_code == PaymentMethod.EFT.value
    assert updated.invoice_status_code == InvoiceStatus.APPROVED.value


def test_convert_to_ob_restarts_overdue_date(session, public_user_mock):
    """Switching to OB restarts the unpaid-invoice cleanup clock from now."""
    account = factory_payment_account(payment_method_code=PaymentMethod.ONLINE_BANKING.value).save()
    invoice = factory_invoice(
        payment_account=account,
        payment_method_code=PaymentMethod.DIRECT_PAY.value,
        status_code=InvoiceStatus.CREATED.value,
        created_on=datetime.now(tz=UTC) - timedelta(days=30),
    ).save()
    PaymentService._convert_invoice_payment_method(
        invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.ONLINE_BANKING.value}}
    )
    updated = Invoice.find_by_id(invoice.id)
    assert updated.payment_method_code == PaymentMethod.ONLINE_BANKING.value
    assert InvoiceService.payment_due_date(updated) == current_local_time().date() + timedelta(days=14)


def test_convert_rejects_other_method_when_payment_account_is_eft(session, public_user_mock):
    """An EFT payment account can't switch an invoice to any other payment method."""
    account = factory_payment_account(payment_method_code=PaymentMethod.EFT.value).save()
    invoice = factory_invoice(
        payment_account=account,
        payment_method_code=PaymentMethod.DIRECT_PAY.value,
        status_code=InvoiceStatus.CREATED.value,
    ).save()
    with pytest.raises(BusinessException):
        PaymentService._convert_invoice_payment_method(
            invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.CC.value}}
        )


def test_convert_rejects_pad_when_payment_account_is_not_pad(session, public_user_mock):
    """PAD is only a valid target when the payment account's method is PAD."""
    account = factory_payment_account(payment_method_code=PaymentMethod.DIRECT_PAY.value).save()
    invoice = factory_invoice(
        payment_account=account,
        payment_method_code=PaymentMethod.DIRECT_PAY.value,
        status_code=InvoiceStatus.CREATED.value,
    ).save()
    with pytest.raises(BusinessException):
        PaymentService._convert_invoice_payment_method(
            invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.PAD.value}}
        )


def test_convert_rejects_source_outside_allowlist(session, public_user_mock):
    """Source method outside the allowlist is rejected regardless of target."""
    invoice = _fresh_switchable_invoice(payment_method=PaymentMethod.EFT.value)
    with pytest.raises(BusinessException):
        PaymentService._convert_invoice_payment_method(
            invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.CC.value}}
        )


def test_convert_rejects_missing_payment_method_in_payload(session, public_user_mock):
    """Empty paymentInfo → INVALID_REQUEST before any status/method check."""
    invoice = _fresh_switchable_invoice()
    with pytest.raises(BusinessException):
        PaymentService._convert_invoice_payment_method(invoice, {"paymentInfo": {}})


def test_create_eft_payment(session, public_user_mock):
    """Assert that the payment records are created."""
    factory_payment_account(payment_method_code=PaymentMethod.EFT.value).save()

    payment_response = PaymentService.create_invoice(
        get_payment_request_with_service_fees(business_identifier="CP0002000"),
        get_auth_premium_user(),
    )
    assert payment_response is not None
    assert payment_response.get("payment_method") == PaymentMethod.EFT.value
    assert payment_response.get("status_code") == InvoiceStatus.APPROVED.value


def test_internal_rs_back_active(session, public_user_mock):
    """12033 - Scenario 2.

    Routing slip is complete and a transaction is cancelled
    the balance is restored - Should move back to Active
    """
    payment_response = PaymentService.create_invoice(get_routing_slip_payment_request(), get_auth_staff())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_staff().get("account").get("id"))
    account_id = account_model.id
    assert account_id is not None
    assert payment_response.get("id") is not None

    rs_number = "123456789"
    rs = factory_routing_slip(number=rs_number, payment_account_id=account_id, remaining_amount=50.00)
    rs.save()

    # Create another invoice with a routing slip.
    invoice = PaymentService.create_invoice(get_routing_slip_payment_request(), get_auth_staff())
    account_model = PaymentAccount.find_by_auth_account_id(get_auth_staff().get("account").get("id"))

    assert account_id == account_model.id

    rs = RoutingSlipModel.find_by_number(rs_number)
    assert rs.remaining_amount == 0.0
    assert rs.status == RoutingSlipStatus.COMPLETE.name

    invoice = Invoice.find_by_id(invoice["id"])
    payment_account = PaymentAccountService()
    payment_account._dao = account_model  # pylint: disable=protected-access
    InternalPayService().process_cfs_refund(invoice, payment_account, None)

    assert rs.status == RoutingSlipStatus.ACTIVE.name


def test_calculate_gst_invoice_versus_pli(session, public_user_mock):
    """Test the _calculate_gst method with multiple payment line items."""
    corp_type = factory_corp_type_model("TEST", "Test Corp Type")
    filing_type = factory_filing_type_model("TEST", "Test Filing Type")

    fee_configs = [
        # TEST 1 -> 6 are real ESRA scenarios.
        ("TEST1", 25.00, True),  # 25.00 * 1 = 25.00
        ("TEST2", 50.00, True),  # 50.00 * 1 = 50.00
        ("TEST3", 10.00, True),  # 10.00 * 1 = 10.00
        ("TEST4", 75.00, True),  # 75.00 * 1 = 75.00
        ("TEST5", 100.00, True),  # 100.00 * 1 = 100.00
        ("TEST6", 150.00, True),  # 150.00 * 1 = 150.00
        ("TEST7", 43.39, True),  # 43.39 * 3 = 130.17
        ("TEST8", 143.39, True),  # 143.39 * 7 = 1003.73
        ("TEST9", 33.25, True),  # 33.25 * 3 = 99.75
        ("TEST10", 66.50, True),  # 66.50 * 7 = 465.50
        ("TEST11", 100.25, True),  # 100.25 * 2 = 200.50
        ("TEST12", 12.75, True),  # 12.75 * 5 = 63.75
    ]

    fee_codes = [factory_fee_model(code, amount) for code, amount, _ in fee_configs]
    service_fee_codes = [
        factory_fee_model("SFEE1", 1.00),
        factory_fee_model("SFEE2", 1.00),
        factory_fee_model("SFEE3", 1.00),
        factory_fee_model("SFEE4", 1.00),
        factory_fee_model("SFEE5", 1.00),
        factory_fee_model("SFEE6", 1.00),
        factory_fee_model("SFEE7", 1.00),
        factory_fee_model("SFEE8", 1.00),
        factory_fee_model("SFEE9", 1.00),
        factory_fee_model("SFEE10", 1.00),
        factory_fee_model("SFEE11", 1.00),
        factory_fee_model("SFEE12", 1.00),
    ]

    distribution_code = factory_distribution_code("TEST_DIST")
    distribution_code.save()

    fee_schedules = [
        factory_fee_schedule_model(
            filing_type=filing_type,
            corp_type=corp_type,
            fee_code=fee_code,
            service_fee=service_fee,
            statutory_fees_gst_added=gst_enabled,
            service_fees_gst_added=gst_enabled,
        )
        for fee_code, service_fee, (_, _, gst_enabled) in zip(fee_codes, service_fee_codes, fee_configs, strict=False)
    ]

    for fee_schedule in fee_schedules:
        distribution_link = factory_distribution_link(
            distribution_code.distribution_code_id, fee_schedule.fee_schedule_id
        )
        distribution_link.save()

    fees = [FeeScheduleService() for _ in fee_schedules]
    quantities = [1, 1, 1, 1, 1, 1, 3, 7, 3, 7, 2, 5]
    for fee, schedule, qty in zip(fees, fee_schedules, quantities, strict=False):
        fee._dao = schedule
        fee.quantity = qty  # Set quantity to ensure total includes quantity * fee_amount
        if schedule.service_fee_code:
            service_fee_amount = FeeCodeModel.find_by_code(schedule.service_fee_code).amount
            fee.service_fees = service_fee_amount

    with patch("pay_api.models.tax_rate.TaxRate.get_gst_effective_rate", return_value=Decimal("0.05")):
        # Calculate GST using fee_schedule properties
        invoice_gst_amount = sum(fee.statutory_fees_gst + fee.service_fees_gst for fee in fees)
        # GST calculated on all fees (all have statutory_fees_gst_added=True and service_fees_gst_added=True):
        # (25.00 + 50.00 + 10.00 + 75.00 + 100.00 + 150.00 + 130.16 + 1003.74 + 99.75 + 465.50 + 200.50 + 63.75)
        # * 0.05 = 118.68

        assert invoice_gst_amount == Decimal("119.28")

        payment_account = factory_payment_account()
        payment_account.save()

        invoice = factory_invoice(payment_account)
        invoice.save()

        line_items = [
            PaymentLineItem.create(invoice_id=invoice.id, fee=fee, filing_info={"quantity": qty})
            for fee, qty in zip(fees, quantities, strict=False)
        ]

        # Refresh the invoice to get the updated payment_line_items
        session.refresh(invoice)
        assert len(invoice.payment_line_items) == 12

        # GST rounding happens at individual level (statutory_fees_gst and service_fees_gst separately)
        # NOT after adding them together
        total_li_gst = sum([line_item.statutory_fees_gst + line_item.service_fees_gst for line_item in line_items])
        assert total_li_gst == invoice_gst_amount

        total_service_fees = sum(line_item.service_fees for line_item in line_items)
        assert total_service_fees == Decimal("12.00")

        expected_totals = [
            Decimal("27.30"),  # 25.00 + 1.00 + (25.00 * 0.05) + 0.05 = 27.30
            Decimal("53.55"),  # 50.00 + 1.00 + (50.00 * 0.05) + 0.05 = 53.55
            Decimal("11.55"),  # 10.00 + 1.00 + (10.00 * 0.05) + 0.05 = 11.55
            Decimal("79.80"),  # 75.00 + 1.00 + (75.00 * 0.05) + 0.05 = 79.80
            Decimal("106.05"),  # 100.00 + 1.00 + (100.00 * 0.05) + 0.05 = 106.05
            Decimal("158.55"),  # 150.00 + 1.00 + (150.00 * 0.05) + 0.05 = 158.55
            Decimal("137.73"),  # 130.17 + 1.00 + (130.17 * 0.05) + 0.05 = 137.73
            Decimal("1054.97"),  # 1003.73 + 1.00 + (1003.73 * 0.05) + 0.05 = 1054.97
            Decimal("105.79"),  # 99.75 + 1.00 + (99.75 * 0.05) + 0.05 = 105.79
            Decimal("489.83"),  # 465.50 + 1.00 + (465.50 * 0.05) + 0.05 = 489.83
            Decimal("211.57"),  # 200.50 + 1.00 + (200.50 * 0.05) + 0.05 = 211.57
            Decimal("67.99"),  # 63.75 + 1.00 + (63.75 * 0.05) + 0.05 = 67.99
        ]

        for line_item, expected_total in zip(line_items, expected_totals, strict=False):
            assert (
                line_item.total + line_item.service_fees + line_item.statutory_fees_gst + line_item.service_fees_gst
                == expected_total
            )


def test_patch_invoice_excludes_linking_key(session, public_user_mock, monkeypatch):
    """Assert update_invoice (PATCH) never takes the linking-key/business-identifier auth branch."""
    payment_account = factory_payment_account(
        auth_account_id="VENDOR_777", payment_method_code=PaymentMethod.ONLINE_BANKING.value
    )
    payment_account.save()
    ob_cfs = CfsAccount.find_by_account_id(payment_account.id)[0]
    invoice = factory_invoice(
        payment_account=payment_account,
        business_identifier="CP0001234",
        payment_method_code=PaymentMethod.ONLINE_BANKING.value,
        cfs_account_id=ob_cfs.id,
    )
    invoice.save()
    factory_invoice_reference(invoice.id).save()

    monkeypatch.setattr("pay_api.utils.user_context.get_account_linking_key", lambda: "test-linking-key")

    with patch("pay_api.services.invoice.check_auth", return_value={"roles": [EDIT_ROLE]}) as mock_check_auth:
        response = PaymentService.update_invoice(
            invoice.id, {"paymentInfo": {"methodOfPayment": PaymentMethod.CC.value}}
        )

    assert response.get("payment_method") == PaymentMethod.CC.value
    # OB→CC with an existing CFS reference keeps the OB CFS account so PayBC can settle it.
    assert Invoice.find_by_id(invoice.id).cfs_account_id == ob_cfs.id

    mock_check_auth.assert_called_once()
    called_args, called_kwargs = mock_check_auth.call_args
    assert called_args[0] == "CP0001234"
    assert called_kwargs.get("account_id") == "VENDOR_777"
    assert called_kwargs.get("one_of_roles") == ALL_ALLOWED_ROLES
    assert called_kwargs.get("allow_linking_key") in (None, False)


def test_accept_delete_excludes_linking_key(session, public_user_mock, monkeypatch):
    """Assert accept_delete (DELETE) never takes the linking-key/business-identifier auth branch."""
    payment_account = factory_payment_account(auth_account_id="VENDOR_777")
    payment_account.save()
    invoice = factory_invoice(
        payment_account=payment_account,
        business_identifier="CP0001234",
        payment_method_code=PaymentMethod.PAD.value,
    )
    invoice.save()

    monkeypatch.setattr("pay_api.utils.user_context.get_account_linking_key", lambda: "test-linking-key")

    with (
        patch("pay_api.services.payment_service.Thread") as mock_thread,
        patch("pay_api.services.invoice.check_auth", return_value={"roles": [EDIT_ROLE]}) as mock_check_auth,
    ):
        PaymentService.accept_delete(invoice.id)

    mock_thread.assert_called_once()

    mock_check_auth.assert_called_once()
    called_args, called_kwargs = mock_check_auth.call_args
    assert called_args[0] == "CP0001234"
    assert called_kwargs.get("account_id") == "VENDOR_777"
    assert called_kwargs.get("one_of_roles") == [EDIT_ROLE]
    assert called_kwargs.get("allow_linking_key") in (None, False)


def _ob_invoice_in_cas(cfs_account_id=True):
    account = factory_payment_account(payment_method_code=PaymentMethod.ONLINE_BANKING.value)
    account.save()
    cfs_account = CfsAccount.find_effective_by_payment_method(account.id, PaymentMethod.ONLINE_BANKING.value)
    invoice = factory_invoice(
        payment_account=account,
        payment_method_code=PaymentMethod.ONLINE_BANKING.value,
        status_code=InvoiceStatus.SETTLEMENT_SCHEDULED.value,
        total=50,
        cfs_account_id=cfs_account.id if cfs_account_id else None,
    )
    invoice.save()
    factory_invoice_reference(invoice.id, invoice_number=f"REG{invoice.id}").save()
    return invoice


def test_switch_to_direct_pay_noop_for_direct_pay(session):
    """A DIRECT_PAY invoice is left alone."""
    invoice = _fresh_switchable_invoice(payment_method=PaymentMethod.DIRECT_PAY.value)

    with patch("pay_api.services.payment_service.CFSService.get_invoice") as mock_get:
        PaymentService.switch_to_direct_pay(invoice.id)

    mock_get.assert_not_called()
    assert Invoice.find_by_id(invoice.id).payment_method_code == PaymentMethod.DIRECT_PAY.value


@pytest.mark.parametrize("payment_method", [PaymentMethod.PAD.value, PaymentMethod.EFT.value])
def test_switch_to_direct_pay_rejects_unsupported_method(session, payment_method):
    """Only OB and CC invoices can be converted."""
    invoice = _fresh_switchable_invoice(payment_method=payment_method)

    with pytest.raises(BusinessException) as excinfo:
        PaymentService.switch_to_direct_pay(invoice.id)
    assert excinfo.value.code == Error.INVALID_PAYMENT_METHOD.code


def test_switch_to_direct_pay_refuses_without_cfs_account(session):
    """An invoice reference with no CFS account to check against is never reversed."""
    invoice = _ob_invoice_in_cas(cfs_account_id=False)

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice") as mock_get,
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice") as mock_reverse,
        pytest.raises(BusinessException) as excinfo,
    ):
        PaymentService.switch_to_direct_pay(invoice.id)

    assert excinfo.value.code == Error.CFS_INVOICE_BALANCE_MISMATCH.code
    mock_get.assert_not_called()
    mock_reverse.assert_not_called()


def test_switch_to_direct_pay_refuses_when_cas_has_no_amount_due(session):
    """A CAS response without amount_due is treated as a mismatch."""
    invoice = _ob_invoice_in_cas()

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice", return_value={}),
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice") as mock_reverse,
        pytest.raises(BusinessException) as excinfo,
    ):
        PaymentService.switch_to_direct_pay(invoice.id)

    assert excinfo.value.code == Error.CFS_INVOICE_BALANCE_MISMATCH.code
    mock_reverse.assert_not_called()
    assert Invoice.find_by_id(invoice.id).payment_method_code == PaymentMethod.ONLINE_BANKING.value


def test_accept_delete_marks_invoice_delete_accepted(session, public_user_mock):
    """Assert accept_delete persists DELETE_ACCEPTED so the stale job can retry a failed delete."""
    payment_account = factory_payment_account()
    payment_account.save()
    invoice = factory_invoice(payment_account=payment_account, payment_method_code=PaymentMethod.PAD.value)
    invoice.save()

    with (
        patch("pay_api.services.payment_service.Thread"),
        patch("pay_api.services.invoice.check_auth", return_value={"roles": [EDIT_ROLE]}),
    ):
        PaymentService.accept_delete(invoice.id)

    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETE_ACCEPTED.value


def test_delete_ob_invoice_reverses_cas_when_fully_owing(session):
    """Assert an OB invoice still fully owing in CAS is reversed and deleted."""
    invoice = _ob_invoice_in_cas()

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice", return_value={"amount_due": 50}),
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice") as mock_reverse,
    ):
        PaymentService.delete_invoice(invoice.id)

    mock_reverse.assert_called_once_with(f"REG{invoice.id}")
    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETED.value


@pytest.mark.parametrize("cas_response", [{"amount_due": 0}, {"amount_due": 20}, {}])
def test_delete_ob_invoice_refused_when_cas_not_fully_owing(session, cas_response):
    """Assert an OB invoice with a receipt in CAS (or no amount_due) is not reversed or deleted."""
    invoice = _ob_invoice_in_cas()

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice", return_value=cas_response),
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice") as mock_reverse,
        pytest.raises(BusinessException) as excinfo,
    ):
        PaymentService.delete_invoice(invoice.id)

    assert excinfo.value.code == Error.CFS_INVOICE_BALANCE_MISMATCH.code
    mock_reverse.assert_not_called()
    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.SETTLEMENT_SCHEDULED.value


def test_delete_ob_invoice_without_cas_invoice_skips_balance_check(session):
    """Assert an OB invoice never sent to CAS is deleted without calling CAS."""
    account = factory_payment_account(payment_method_code=PaymentMethod.ONLINE_BANKING.value)
    account.save()
    invoice = factory_invoice(payment_account=account, payment_method_code=PaymentMethod.ONLINE_BANKING.value)
    invoice.save()

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice") as mock_get,
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice") as mock_reverse,
    ):
        PaymentService.delete_invoice(invoice.id)

    mock_get.assert_not_called()
    mock_reverse.assert_not_called()
    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETED.value


def test_delete_partially_paid_invoice_refused(session):
    """Assert a partially paid invoice can't be deleted."""
    invoice = _ob_invoice_in_cas()
    invoice.invoice_status_code = InvoiceStatus.PARTIAL.value
    invoice.paid = 20
    invoice.save()

    with (
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice") as mock_reverse,
        pytest.raises(BusinessException) as excinfo,
    ):
        PaymentService.delete_invoice(invoice.id)

    assert excinfo.value.code == Error.COMPLETED_PAYMENT.code
    mock_reverse.assert_not_called()


PUBLISH = "pay_api.services.payment_service.gcp_queue_publisher.publish_to_queue"


def test_delete_invoice_publishes_deleted_event(session):
    """Assert a delete publishes a PAYMENT event with statusCode DELETED."""
    invoice = _ob_invoice_in_cas()

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice", return_value={"amount_due": 50}),
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice"),
        patch(PUBLISH) as mock_publish,
    ):
        PaymentService.delete_invoice(invoice.id)

    message = mock_publish.call_args.args[0]
    assert message.message_type == QueueMessageTypes.PAYMENT.value
    assert message.payload["id"] == invoice.id
    assert message.payload["statusCode"] == InvoiceStatus.DELETED.value
    assert message.attributes["statusCode"] == InvoiceStatus.DELETED.value
    assert message.corp_type == invoice.corp_type_code


def test_delete_invoice_publishes_expired_event(session):
    """Assert the cleanup jobs' EXPIRED status goes on the message while the invoice is still DELETED."""
    invoice = _ob_invoice_in_cas()

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice", return_value={"amount_due": 50}),
        patch("pay_api.services.cfs_service.CFSService.reverse_invoice"),
        patch(PUBLISH) as mock_publish,
    ):
        PaymentService.delete_invoice(invoice.id, PAYMENT_EVENT_EXPIRED)

    message = mock_publish.call_args.args[0]
    assert message.payload["statusCode"] == PAYMENT_EVENT_EXPIRED
    assert message.attributes["statusCode"] == PAYMENT_EVENT_EXPIRED
    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETED.value


def test_refused_delete_does_not_publish(session):
    """Assert nothing is published when the delete is refused."""
    invoice = _ob_invoice_in_cas()

    with (
        patch("pay_api.services.payment_service.CFSService.get_invoice", return_value={"amount_due": 0}),
        patch(PUBLISH) as mock_publish,
        pytest.raises(BusinessException),
    ):
        PaymentService.delete_invoice(invoice.id)

    mock_publish.assert_not_called()


@pytest.mark.parametrize("corp_type_code", ["CSO", "RPT", "VS"])
def test_delete_invoice_no_event_for_excluded_corp_types(session, corp_type_code):
    """Assert CSO / RPT / VS deletes are not published, same as release_payment_or_reversal."""
    payment_account = factory_payment_account()
    payment_account.save()
    invoice = factory_invoice(payment_account, corp_type_code=corp_type_code, payment_method_code="DRAWDOWN")
    invoice.save()

    with patch(PUBLISH) as mock_publish:
        PaymentService.delete_invoice(invoice.id)

    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETED.value
    mock_publish.assert_not_called()


def test_delete_invoice_publish_failure_keeps_delete(session):
    """Assert a publish error doesn't undo the delete."""
    payment_account = factory_payment_account()
    payment_account.save()
    invoice = factory_invoice(payment_account, payment_method_code="DRAWDOWN")
    invoice.save()

    with patch(PUBLISH, side_effect=Exception("pubsub down")):
        PaymentService.delete_invoice(invoice.id)

    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETED.value


QUERY_ORDER_STATUS = "pay_api.services.payment_service.DirectSaleService.query_order_status"


def _direct_pay_invoice(with_transaction=True):
    payment_account = factory_payment_account()
    payment_account.save()
    invoice = factory_invoice(payment_account, payment_method_code=PaymentMethod.DIRECT_PAY.value)
    invoice.save()
    invoice_reference = factory_invoice_reference(invoice.id).save()
    if with_transaction:
        payment = factory_payment(
            invoice_number=invoice_reference.invoice_number, payment_method_code=PaymentMethod.DIRECT_PAY.value
        ).save()
        # FAILED: still counts for the delete check, but delete_invoice won't sync it with PAYBC first.
        factory_payment_transaction(payment.id, status_code=TransactionStatus.FAILED.value).save()
    return invoice


def _http_error(status_code):
    response = Response()
    response.status_code = status_code
    return HTTPError(f"{status_code} Error", response=response)


def test_delete_direct_pay_invoice_without_transaction_skips_paybc(session):
    """Assert a DIRECT_PAY invoice with no payment transaction is deleted without asking PAYBC."""
    invoice = _direct_pay_invoice(with_transaction=False)

    with patch(QUERY_ORDER_STATUS) as mock_query:
        PaymentService.delete_invoice(invoice.id)

    mock_query.assert_not_called()
    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETED.value


@pytest.mark.parametrize("status_code", [400, 404, 500, 502])
def test_delete_direct_pay_invoice_paybc_error_blocks_delete(session, status_code):
    """Assert any PAYBC error, 404 included, blocks the delete once a transaction exists."""
    invoice = _direct_pay_invoice()

    with patch(QUERY_ORDER_STATUS, side_effect=_http_error(status_code)), pytest.raises(BusinessException) as excinfo:
        PaymentService.delete_invoice(invoice.id)

    assert excinfo.value.code == Error.SERVICE_UNAVAILABLE.code
    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.CREATED.value


def test_delete_direct_pay_invoice_paid_without_transaction_blocks_delete(session):
    """Assert an invoice PAYBC shows as paid is not deleted even with no open transaction to sync."""
    invoice = _direct_pay_invoice()
    transaction = PaymentTransactionModel.find_by_invoice_id(invoice.id)[0]
    transaction.status_code = TransactionStatus.CANCELLED.value
    transaction.save()

    with (
        patch(QUERY_ORDER_STATUS, return_value=MagicMock(paymentstatus="PAID")),
        pytest.raises(BusinessException) as excinfo,
    ):
        PaymentService.delete_invoice(invoice.id)

    assert excinfo.value.code == Error.COMPLETED_PAYMENT.code
    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.CREATED.value


def test_delete_direct_pay_invoice_not_paid_at_paybc(session):
    """Assert an invoice PAYBC shows as not paid is deleted."""
    invoice = _direct_pay_invoice()

    with patch(QUERY_ORDER_STATUS, return_value=MagicMock(paymentstatus="CREATED")):
        PaymentService.delete_invoice(invoice.id)

    assert Invoice.find_by_id(invoice.id).invoice_status_code == InvoiceStatus.DELETED.value


def test_release_payment_carries_event_attributes(session):
    """Assert release events carry the same attributes as other payment events (webhook headers)."""
    payment_account = factory_payment_account()
    payment_account.save()
    invoice = factory_invoice(payment_account, payment_method_code="DRAWDOWN")
    invoice.save()

    with patch("pay_api.services.base_payment_system.gcp_queue_publisher.publish_to_queue") as mock_publish:
        InternalPayService.release_payment_or_reversal(invoice)

    message = mock_publish.call_args[0][0]
    assert message.attributes == {
        "statusCode": TransactionStatus.COMPLETED.value,
        "corpTypeCode": invoice.corp_type_code,
        "paymentMethod": "DRAWDOWN",
    }
