# Copyright © 2024 Province of British Columbia
#
# Licensed under the Apache License, Version 2.0 (the 'License');
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an 'AS IS' BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Service class to control all the operations related to Payment."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from threading import Thread
from typing import Any

from flask import copy_current_request_context, current_app
from sbc_common_components.utils.enums import QueueMessageTypes

from pay_api.exceptions import BusinessException
from pay_api.factory.payment_system_factory import PaymentSystemFactory
from pay_api.models import CfsAccount as CfsAccountModel
from pay_api.models import PaymentAccount as PaymentAccountModel
from pay_api.models import PaymentTransaction as PaymentTransactionModel
from pay_api.models.invoice import ob_overdue_date
from pay_api.models.receipt import Receipt
from pay_api.services import gcp_queue_publisher
from pay_api.services.cfs_service import CFSService
from pay_api.services.code import Code as CodeService
from pay_api.services.direct_sale_service import STATUS_PAID, DirectSaleService
from pay_api.services.email_service import send_receipt_notification
from pay_api.utils.constants import EDIT_ROLE
from pay_api.utils.enums import (
    CorpType,
    InvoiceReferenceStatus,
    InvoiceStatus,
    LineItemStatus,
    PaymentMethod,
    PaymentStatus,
    QueueSources,
    TransactionStatus,
)
from pay_api.utils.errors import Error
from pay_api.utils.user_context import UserContext, user_context
from pay_api.utils.util import (
    generate_transaction_number,
    get_str_by_path,
    get_topic_for_corp_type,
    is_valid_redirect_url,
)

from .base_payment_system import PaymentSystemService  # noqa: TC001
from .fee_schedule import FeeSchedule
from .invoice import Invoice
from .invoice_reference import InvoiceReference
from .payment import Payment
from .payment_account import PaymentAccount
from .payment_line_item import PaymentLineItem
from .payment_link import PaymentLinkService
from .payment_transaction import PaymentTransaction

_SWITCHABLE_METHODS = frozenset(
    {
        PaymentMethod.CC.value,
        PaymentMethod.DIRECT_PAY.value,
        PaymentMethod.ONLINE_BANKING.value,
        PaymentMethod.PAD.value,
    }
)
# Only allowed as a switch target when the payment account itself uses the method.
_ACCOUNT_BOUND_METHODS = frozenset({PaymentMethod.EFT.value, PaymentMethod.PAD.value})


class PaymentService:  # pylint: disable=too-few-public-methods
    """Service to manage Payment related operations."""

    @classmethod
    @user_context
    def create_invoice(
        cls, payment_request: tuple[dict[str, Any]], authorization: tuple[dict[str, Any]], **kwargs
    ) -> dict:
        # pylint: disable=too-many-locals, too-many-statements
        """Create payment related records.

        Does the following;
        1. Calculate the fees based on the filing types received.
        2. Check if the payment account exists,
            2.1 If yes, use the one from database.
            2.2 Else create one in payment system and update database.
        3. Create payment record in database and flush.
        4. Create invoice record in database and flush.
        5. Create payment line items in database and flush.
        6. Create invoice in payment system;
            6.1 If successful update the invoice table with references from payment system.
                6.1.1 If failed adjust the invoice to zero and roll back the transaction.
            6.2 If fails rollback the transaction
        """
        business_info = payment_request.get("businessInfo")
        filing_info = payment_request.get("filingInfo")
        account_info = payment_request.get("accountInfo", None)
        skip_payment = payment_request.get("skipPayment", False)
        corp_type = business_info.get("corpType", None)
        business_identifier = business_info.get("businessIdentifier")

        payment_account = cls._find_payment_account(authorization)
        # Note this can change after PaymentSystemFactory.create depending on role.
        initial_payment_method = _get_payment_method(payment_request, payment_account)
        bcol_account = cls._get_bcol_account(account_info, payment_account)

        # Exempt GST on EJV (GOVM Accounts)
        fees = _calculate_fees(corp_type, filing_info, exempt_gst=FeeSchedule.is_gst_exempt(payment_account._dao))

        # Create payment system instance from factory
        pay_service: PaymentSystemService = PaymentSystemFactory.create(
            payment_method=initial_payment_method,
            corp_type=corp_type,
            fees=sum(fee.total for fee in fees),
            account_info=account_info,
            payment_account=payment_account,
        )
        payment_method_code = pay_service.get_payment_method_code()
        if not CodeService.is_payment_method_valid_for_corp_type(corp_type, payment_method_code):
            raise BusinessException(Error.INVALID_PAYMENT_METHOD)
        user: UserContext = kwargs["user"]
        if user.is_api_user() and not user.is_system():
            if payment_method_code in PaymentMethod.ActionRequired:
                raise BusinessException(Error.INVALID_PAYMENT_METHOD_API_USER)

        current_app.logger.info(
            f"Creating Payment Request : "
            f"{initial_payment_method} -> {payment_method_code}, {corp_type}, {business_identifier}, "
            f"{payment_account.auth_account_id}"
        )

        current_app.logger.info(f"Created Pay System Instance : {pay_service}")

        pay_system_invoice: dict[str, any] = None
        invoice: Invoice = None

        try:
            invoice = Invoice()
            invoice.bcol_account = bcol_account
            invoice.payment_account_id = payment_account.id
            invoice.cfs_account_id = payment_account.cfs_account_id
            invoice.invoice_status_code = pay_service.get_default_invoice_status()
            invoice.service_fees = sum(fee.service_fees for fee in fees) if fees else 0
            invoice.total = sum(fee.total for fee in fees) if fees else 0
            invoice.gst = sum(fee.service_fees_gst + fee.statutory_fees_gst for fee in fees)
            invoice.paid = 0
            invoice.refund = 0
            invoice.routing_slip = get_str_by_path(account_info, "routingSlip")
            invoice.filing_id = filing_info.get("filingIdentifier", None)
            invoice.dat_number = get_str_by_path(account_info, "datNumber")
            invoice.folio_number = filing_info.get("folioNumber", None)
            invoice.business_identifier = business_identifier
            invoice.payment_method_code = payment_method_code
            invoice.corp_type_code = corp_type
            details = payment_request.get("details")
            if not details or details == "null":
                details = []
            invoice.details = details
            invoice = invoice.flush()

            line_items = []
            for fee in fees:
                line_items.append(PaymentLineItem.create(invoice.id, fee))

            current_app.logger.info(f"Handing off to payment system to create invoice for {invoice.id}")
            invoice_reference = pay_service.create_invoice(
                payment_account,
                line_items,
                invoice,
                corp_type_code=invoice.corp_type_code,
            )

            cls._handle_invoice(invoice, invoice_reference, pay_service, skip_payment)

            invoice = Invoice.find_by_id(invoice.id, skip_auth_check=True)

        except Exception as e:  # NOQA pylint: disable=broad-except
            if payment_method_code != PaymentMethod.DRAWDOWN.value or (
                payment_method_code == PaymentMethod.DRAWDOWN.value and not isinstance(e, BusinessException)
            ):
                current_app.logger.error(f"Rolling back as error occured! {payment_method_code}", exc_info=True)
            if invoice:
                invoice.rollback()
            if pay_system_invoice:
                pay_service.cancel_invoice(
                    payment_account,
                    pay_system_invoice.get("invoice_number"),
                )
            raise

        current_app.logger.debug(">Finished creating payment request")

        return invoice.asdict(include_dynamic_fields=True)

    @classmethod
    @user_context
    def create_express_checkout_invoice(cls, payment_request: dict[str, Any], **kwargs) -> dict:
        """Create an invoice via the express-checkout (partner service-account) flow.

        Skips business-level authorization, routes to an adhoc PaymentAccount keyed by
        the SA's client id, and requires the corp type to have express checkout enabled.
        Returns the invoice DTO with `paymentUrl` merged in.
        """
        user: UserContext = kwargs["user"]
        client_id = user.client_id
        if not client_id:
            raise BusinessException(Error.INVALID_REQUEST)

        corp_type = get_str_by_path(payment_request, "businessInfo/corpType")
        if not corp_type or not CodeService.is_express_checkout_enabled(corp_type):
            raise BusinessException(Error.EXPRESS_CHECKOUT_NOT_ENABLED)
        if not user.tenant_key or user.tenant_key != CodeService.get_tenant_key(corp_type):
            raise BusinessException(Error.EXPRESS_CHECKOUT_TENANT_MISMATCH)

        authorization = {
            "account": {
                "id": f"sa-{client_id}",
                "paymentInfo": {"methodOfPayment": PaymentMethod.DIRECT_PAY.value},
            }
        }

        email = payment_request.get("email")
        return_url = payment_request.get("returnUrl")
        if return_url and not is_valid_redirect_url(return_url):
            raise BusinessException(Error.INVALID_REDIRECT_URI)

        response = cls.create_invoice(payment_request, authorization)
        return PaymentLinkService.attach_payment_link(response, email=email, return_url=return_url)

    @classmethod
    def _handle_invoice(cls, invoice, invoice_reference, pay_service, skip_payment):
        """Handle invoice related operations."""
        # Note this flow is for DEV/TEST/SANDBOX ONLY.
        if skip_payment and current_app.config.get("ALLOW_SKIP_PAYMENT") is True:
            invoice.invoice_status_code = InvoiceStatus.PAID.value
            invoice.paid = invoice.total
            invoice.commit()
            # Invoice references for PAD etc can be created at job, not API.
            if not invoice_reference:
                invoice_reference = InvoiceReference.create(invoice.id, generate_transaction_number(invoice.id), None)
            invoice_reference.status_code = InvoiceReferenceStatus.COMPLETED.value
            invoice_reference.save()
            Receipt(
                receipt_number=f"SP-{uuid.uuid4()}",
                receipt_amount=invoice.total,
                invoice_id=invoice_reference.invoice_id,
                receipt_date=datetime.now(tz=UTC),
            ).save()
            send_receipt_notification(invoice)
            Payment.create(
                payment_method=pay_service.get_payment_method_code(),
                payment_system=pay_service.get_payment_system_code(),
                payment_status=PaymentStatus.COMPLETED.value,
                invoice_number=invoice_reference.invoice_number,
                invoice_amount=invoice.total,
                payment_account_id=invoice.payment_account_id,
            ).commit()
            pay_service.release_payment_or_reversal(invoice)
        else:
            # Normal flow of code here.
            invoice.commit()
            pay_service.complete_post_invoice(invoice, invoice_reference)

    @classmethod
    def _find_payment_account(cls, authorization):
        # find payment account
        payment_account = PaymentAccount.find_account(authorization)

        # If there is no payment_account it must be a request with no account (NR, Staff payment etc.)
        # and invoked using a service account or a staff token
        if not payment_account:
            payment_method = (
                get_str_by_path(authorization, "account/paymentInfo/methodOfPayment") or _get_default_payment()
            )
            payment_account = PaymentAccount.create(
                {
                    "accountId": get_str_by_path(authorization, "account/paymentAccountId")
                    or get_str_by_path(authorization, "account/id"),
                    "paymentInfo": {"methodOfPayment": payment_method},
                }
            )
        return payment_account

    @classmethod
    def _get_bcol_account(cls, account_info, payment_account: PaymentAccount):
        if account_info and account_info.get("bcolAccountNumber", None):
            bcol_account = account_info.get("bcolAccountNumber")
        else:
            bcol_account = payment_account.bcol_account
        return bcol_account

    @classmethod
    def _apply_credit(cls, invoice: Invoice):
        """Apply credit to invoice and update payment account for online banking only."""
        credit_balance = Decimal("0")
        payment_account = PaymentAccountModel.find_by_id_for_update(invoice.payment_account_id)
        invoice_balance = invoice.total - (invoice.paid or 0)

        cfs_account = CfsAccountModel.find_by_id(invoice.cfs_account_id)
        match cfs_account.payment_method:
            case PaymentMethod.ONLINE_BANKING.value:
                available_credit = payment_account.ob_credit or 0
            case _:
                raise NotImplementedError(f"Payment method {cfs_account.payment_method} invalid Online Banking only.")

        if available_credit >= invoice_balance:
            pay_service: PaymentSystemService = PaymentSystemFactory.create_from_payment_method(
                invoice.payment_method_code
            )
            # Only release records, as the actual status change should happen during reconciliation in pay-queue.
            pay_service.apply_credit(invoice)
            credit_balance = available_credit - invoice_balance
            invoice.paid = invoice.total
            invoice.save()
        elif available_credit <= invoice_balance:
            invoice.paid = (invoice.paid or 0) + available_credit
            invoice.save()

        match cfs_account.payment_method:
            case PaymentMethod.ONLINE_BANKING.value:
                payment_account.ob_credit = credit_balance
            case _:
                raise NotImplementedError(f"Payment method {cfs_account.payment_method} invalid Online Banking only.")
        payment_account.save()

    @staticmethod
    def _validate_switch_allowed(current_method: str, new_method: str, payment_account: PaymentAccount):
        """Raise if the invoice can't be switched from current_method to new_method for this payment account.

        EFT and PAD can only be switched to when the account itself uses that method.
        An EFT account is locked to EFT; PAD accounts can still switch to the other methods.
        """
        account_method = payment_account.payment_method
        if new_method in _ACCOUNT_BOUND_METHODS and account_method != new_method:
            raise BusinessException(Error.INVALID_PAYMENT_METHOD)
        if account_method == PaymentMethod.EFT.value and new_method != PaymentMethod.EFT.value:
            raise BusinessException(Error.INVALID_PAYMENT_METHOD)

        if current_method not in _SWITCHABLE_METHODS or new_method not in _SWITCHABLE_METHODS | _ACCOUNT_BOUND_METHODS:
            raise BusinessException(Error.INVALID_PAYMENT_METHOD)

    @classmethod
    def _convert_invoice_payment_method(
        cls, invoice: Invoice, payment_request: tuple[dict[str, Any]], cancel_cfs_invoice: bool = False
    ):
        """Switch an unpaid invoice's payment method.

        Allowed only while the invoice is still CREATED (no pay system has taken
        ownership yet) and only between the user-selectable methods CC, DIRECT_PAY,
        ONLINE_BANKING, PAD. EFT accounts are the exception: they can only switch to EFT.
        APPROVED PAD invoices are already released to the settlement pipeline and must
        not be switched here — auth-web's outstanding-balance flow uses CFS credit-memo
        consolidation for that case instead.

        For OB → CC/DIRECT_PAY with an existing active CFS reference, flip the method
        flag and keep the CFS invoice — PayBC settles that same CFS invoice via CC.
        For every other switch, cancel any prior pay-system reference and re-register
        the invoice via the target method's pay system; the invoice takes on that pay
        system's default status (CREATED for CC/DIRECT_PAY/OB, APPROVED for PAD).
        """
        new_method = get_str_by_path(payment_request, "paymentInfo/methodOfPayment")
        if not new_method:
            raise BusinessException(Error.INVALID_REQUEST)

        current_method = invoice.payment_method_code
        if new_method == current_method:
            return

        if invoice.invoice_status_code not in (InvoiceStatus.CREATED.value, InvoiceStatus.SETTLEMENT_SCHEDULED.value):
            raise BusinessException(Error.INVALID_REQUEST)

        payment_account = PaymentAccount.find_by_id(invoice.payment_account_id)
        cls._validate_switch_allowed(current_method, new_method, payment_account)

        is_valid = CodeService.is_payment_method_valid_for_corp_type(invoice.corp_type_code, new_method)
        # CC switches are paid by DIRECT_PAY, so DIRECT_PAY is allowed wherever CC is.
        if not is_valid and new_method == PaymentMethod.DIRECT_PAY.value:
            is_valid = CodeService.is_payment_method_valid_for_corp_type(invoice.corp_type_code, PaymentMethod.CC.value)
        if not is_valid:
            raise BusinessException(Error.INVALID_PAYMENT_METHOD)

        invoice_reference = InvoiceReference.find_active_reference_by_invoice_id(invoice.id)

        # OB → CC/DIRECT_PAY with an existing CFS reference: settle the same CFS invoice via CC.
        is_ob_to_cc = current_method == PaymentMethod.ONLINE_BANKING.value and new_method in (
            PaymentMethod.CC.value,
            PaymentMethod.DIRECT_PAY.value,
        )
        if is_ob_to_cc and invoice_reference and not cancel_cfs_invoice:
            invoice.payment_method_code = PaymentMethod.CC.value
            invoice.save()
            return

        # A CC target requires an existing CFS invoice for PayBC to settle against. Without one
        # (no active reference at this point), route through DirectSaleService (DIRECT_PAY) — the
        # pay-connector direct sale API — which doesn't need a CFS invoice. Business rule, not a
        # legacy hardcode: OB/DIRECT_PAY invoices without a CFS reference can only be paid this way.
        target_method = PaymentMethod.DIRECT_PAY.value if new_method == PaymentMethod.CC.value else new_method
        pay_service: PaymentSystemService = PaymentSystemFactory.create_from_payment_method(target_method)

        if invoice_reference and cancel_cfs_invoice:
            # Check blockers first so a refusal can't leave the CAS invoice reversed.
            pay_service.ensure_no_payment_blockers(payment_account)
            cls._cancel_cfs_invoice_for_switch(invoice, invoice_reference, current_method)

        if invoice_reference:
            invoice_reference.status_code = InvoiceReferenceStatus.CANCELLED.value
            invoice_reference.save()

        pay_service.create_invoice(
            payment_account,
            invoice.payment_line_items,
            invoice,
            corp_type_code=invoice.corp_type_code,
        )

        cfs_account = CfsAccountModel.find_effective_by_payment_method(payment_account.id, target_method)
        invoice.cfs_account_id = cfs_account.id if cfs_account else None
        invoice.payment_method_code = target_method
        invoice.invoice_status_code = pay_service.get_default_invoice_status()
        if target_method == PaymentMethod.ONLINE_BANKING.value:
            # Switching to OB restarts the unpaid-invoice cleanup clock.
            invoice.overdue_date = ob_overdue_date(datetime.now(tz=UTC))
        invoice.save()
        # Same as a newly created invoice, e.g. EFT/PAD release the record to the partner.
        pay_service.complete_post_invoice(invoice, None)

    @classmethod
    def _ensure_cfs_invoice_fully_owing(cls, invoice: Invoice, invoice_reference: InvoiceReference):
        """Raise unless CAS shows the full amount still owing on the invoice."""
        cfs_account = CfsAccountModel.find_by_id(invoice.cfs_account_id) if invoice.cfs_account_id else None
        if not cfs_account:
            raise BusinessException(Error.CFS_INVOICE_BALANCE_MISMATCH)
        cfs_invoice = CFSService.get_invoice(cfs_account, invoice_reference.invoice_number)
        amount_due = cfs_invoice.get("amount_due")
        owing = Decimal(str(invoice.total)) - Decimal(str(invoice.paid or 0))
        if amount_due is None or Decimal(str(amount_due)) != owing:
            current_app.logger.warning(
                "Not cancelling CFS invoice %s for invoice %s: CAS amount_due=%s, owing=%s",
                invoice_reference.invoice_number,
                invoice.id,
                amount_due,
                owing,
            )
            raise BusinessException(Error.CFS_INVOICE_BALANCE_MISMATCH)

    @classmethod
    def _cancel_cfs_invoice_for_switch(cls, invoice: Invoice, invoice_reference: InvoiceReference, current_method: str):
        """Reverse the invoice in CAS, refusing if CAS doesn't show the full amount still owing."""
        cls._ensure_cfs_invoice_fully_owing(invoice, invoice_reference)
        PaymentSystemFactory.create_from_payment_method(current_method).cancel_invoice(
            PaymentAccount.find_by_id(invoice.payment_account_id), invoice_reference.invoice_number
        )

    @classmethod
    def switch_to_direct_pay(cls, invoice_id: int) -> None:
        """Move an OB or CC invoice being sent a payment link to DIRECT_PAY, cancelling any CAS invoice."""
        invoice = Invoice.find_by_id(invoice_id, skip_auth_check=True)
        current_method = invoice.payment_method_code
        if current_method == PaymentMethod.DIRECT_PAY.value:
            return
        if current_method not in (PaymentMethod.ONLINE_BANKING.value, PaymentMethod.CC.value):
            raise BusinessException(Error.INVALID_PAYMENT_METHOD)
        cls._convert_invoice_payment_method(
            invoice, {"paymentInfo": {"methodOfPayment": PaymentMethod.DIRECT_PAY.value}}, cancel_cfs_invoice=True
        )

    @classmethod
    def update_invoice(
        cls,
        invoice_id: int,
        payment_request: tuple[dict[str, Any]],
        is_apply_credit: bool = False,
    ):
        """Update invoice related records."""
        current_app.logger.debug("<update_invoice")

        invoice = Invoice.find_by_id(invoice_id, skip_auth_check=False)
        if is_apply_credit:
            cls._apply_credit(invoice)
        else:
            cls._convert_invoice_payment_method(invoice, payment_request)
        current_app.logger.debug(">update_invoice")
        return invoice.asdict()

    @classmethod
    def delete_invoice(  # pylint: disable=too-many-locals,too-many-statements
        cls, invoice_id: int, event_status: str = InvoiceStatus.DELETED.value
    ):
        """Delete invoice related records.

        Does the following;
        1. Check if payment is eligible to be deleted.
        2. Reverse the invoice in the payment system, if one was created there.
        3. Mark the payment and invoice records as deleted.
        4. Publish a PAYMENT event with statusCode event_status: DELETED for cancels, EXPIRED from the cleanup jobs.
        """
        # update transaction function will update the status from PayBC
        _update_active_transactions(invoice_id)

        invoice = Invoice.find_by_id(invoice_id, skip_auth_check=True)
        current_app.logger.debug(f"<Delete Invoice {invoice_id}, {invoice.invoice_status_code}")

        # Create the payment system implementation
        pay_service: PaymentSystemService = PaymentSystemFactory.create_from_payment_method(invoice.payment_method_code)

        # set payment status as deleted
        payment = Payment.find_payment_for_invoice(invoice_id)
        _check_if_invoice_can_be_deleted(invoice, payment)

        invoice_reference = InvoiceReference.find_active_reference_by_invoice_id(invoice.id)
        if invoice_reference and invoice.payment_method_code == PaymentMethod.ONLINE_BANKING.value:
            # A receipt may have landed in CAS before pay-queue reconciled it.
            cls._ensure_cfs_invoice_fully_owing(invoice, invoice_reference)

        if payment:
            payment.payment_status_code = PaymentStatus.DELETED.value
            payment.flush()

        # Cancel invoice
        payment_account = PaymentAccount.find_by_id(invoice.payment_account_id)

        if invoice_reference:
            pay_service.cancel_invoice(
                payment_account=payment_account,
                inv_number=invoice_reference.invoice_number,
            )
        invoice.invoice_status_code = InvoiceStatus.DELETED.value

        for line in invoice.payment_line_items:
            line.line_item_status_code = LineItemStatus.CANCELLED.value

        if invoice_reference:
            invoice_reference.status_code = InvoiceReferenceStatus.CANCELLED.value
            invoice_reference.flush()

        invoice.save()
        _publish_deleted_event(invoice._dao, event_status)  # pylint: disable=protected-access

        current_app.logger.debug(">delete_invoice")

    @classmethod
    def accept_delete(cls, invoice_id: int, allow_tenant_access: bool = False):  # pylint: disable=too-many-locals,too-many-statements
        """Mark payment related records to be deleted."""
        current_app.logger.debug("<accept_delete")
        invoice = Invoice.find_by_id(invoice_id, one_of_roles=[EDIT_ROLE], allow_tenant_access=allow_tenant_access)

        _check_if_invoice_can_be_deleted(invoice)
        invoice.invoice_status_code = InvoiceStatus.DELETE_ACCEPTED.value
        invoice.save()

        @copy_current_request_context
        def run_delete():
            """Call delete payment."""
            PaymentService.delete_invoice(invoice_id)

        current_app.logger.debug("Starting thread to delete invoice.")
        thread = Thread(target=run_delete)
        thread.start()
        current_app.logger.debug(">accept_delete")


def _calculate_fees(corp_type, filing_info, exempt_gst: bool = False):
    """Calculate and return the fees based on the filing type codes."""
    fees = []
    service_fee_applied: bool = False
    for filing_type_info in filing_info.get("filingTypes"):
        current_app.logger.debug(f"Getting fees for {filing_type_info.get('filingTypeCode')} ")
        fee = FeeSchedule.find_by_corp_type_and_filing_type(
            corp_type=corp_type,
            filing_type_code=filing_type_info.get("filingTypeCode", None),
            valid_date=filing_info.get("date", None),
            jurisdiction=None,
            is_priority=filing_type_info.get("priority"),
            is_future_effective=filing_type_info.get("futureEffective"),
            waive_fees=filing_type_info.get("waiveFees"),
            quantity=filing_type_info.get("quantity"),
            exempt_gst=exempt_gst,
        )
        # If service fee is already applied, do not charge again.
        if service_fee_applied:
            fee.service_fees = 0
        elif fee.service_fees > 0:
            service_fee_applied = True

        if fee.variable:
            fee.fee_amount = Decimal(str(filing_type_info.get("fee", 0)))

        if filing_type_info.get("filingDescription"):
            fee.description = filing_type_info.get("filingDescription")

        fees.append(fee)
    return fees


def _update_active_transactions(invoice_id: int):
    # update active transactions
    current_app.logger.debug("<_update_active_transactions")
    transaction = PaymentTransaction.find_by_invoice_id_and_status(invoice_id, TransactionStatus.CREATED.value)
    if transaction:
        # check existing payment status in PayBC;
        PaymentTransaction.update_transaction(transaction.id, pay_response_url=None)


def _publish_deleted_event(invoice, status_code: str):
    """Tell the product the invoice was deleted."""
    if invoice.corp_type_code in (CorpType.CSO.value, CorpType.RPT.value, CorpType.VS.value):
        return
    try:
        gcp_queue_publisher.publish_to_queue(
            gcp_queue_publisher.QueueMessage(
                source=QueueSources.PAY_API.value,
                message_type=QueueMessageTypes.PAYMENT.value,
                payload=PaymentTransaction.create_event_payload(invoice, status_code),
                topic=get_topic_for_corp_type(invoice.corp_type_code),
                corp_type=invoice.corp_type_code,
                attributes={
                    "statusCode": status_code,
                    "corpTypeCode": invoice.corp_type_code,
                    "paymentMethod": invoice.payment_method_code,
                },
            )
        )
    except Exception as e:  # NOQA pylint: disable=broad-except
        current_app.logger.error(f"Failed to publish {status_code} event for invoice {invoice.id}: {e}", exc_info=True)


def _check_if_invoice_can_be_deleted(invoice: Invoice, payment: Payment = None):
    if invoice.invoice_status_code in (
        InvoiceStatus.PAID.value,
        InvoiceStatus.PARTIAL.value,
        InvoiceStatus.DELETED.value,
        InvoiceStatus.APPROVED.value,
    ):
        raise BusinessException(Error.COMPLETED_PAYMENT)
    if payment and payment.payment_status_code in (
        PaymentStatus.COMPLETED.value,
        PaymentStatus.DELETED.value,
    ):
        raise BusinessException(Error.COMPLETED_PAYMENT)

    if invoice.payment_method_code == PaymentMethod.DIRECT_PAY.value:
        _paybc_receipt_is_synced(invoice)


def _paybc_receipt_is_synced(invoice: Invoice):
    """Check if a DIRECT_PAY invoice can be deleted by verifying PAYBC receipt status."""
    if not PaymentTransactionModel.find_by_invoice_id(invoice.id):
        # PAYBC payment URLs are only issued with a transaction, so this invoice was never payable there.
        current_app.logger.info(f"Invoice {invoice.id} has no payment transaction, skipping PAYBC check")
        return
    invoice_model = getattr(invoice, "_dao", invoice)
    try:
        paybc_invoice = DirectSaleService.query_order_status(invoice_model, InvoiceReferenceStatus.ACTIVE.value)
    except Exception as e:  # NOQA pylint: disable=broad-except
        _raise_paybc_unavailable(invoice, e)

    if paybc_invoice.paymentstatus not in STATUS_PAID:
        return

    transaction = PaymentTransaction.should_process_transaction(
        invoice.id, [TransactionStatus.CREATED.value, TransactionStatus.FAILED.value]
    )
    if not transaction:
        current_app.logger.error(f"Invoice {invoice.id} is paid at PAYBC but has no open transaction to sync")
        raise BusinessException(Error.COMPLETED_PAYMENT)
    try:
        # check existing payment status in PayBC and save receipt
        PaymentTransaction.update_transaction(transaction.id, pay_response_url=None)
    except Exception as e:  # NOQA pylint: disable=broad-except
        _raise_paybc_unavailable(invoice, e)
    raise BusinessException(Error.COMPLETED_PAYMENT)


def _raise_paybc_unavailable(invoice: Invoice, error: Exception):
    current_app.logger.error(
        f"PAYBC unavailable while verifying invoice {invoice.id} before delete: {str(error)}",
        exc_info=True,
    )
    raise BusinessException(Error.SERVICE_UNAVAILABLE) from error


def _get_payment_method(payment_request: dict, payment_account: PaymentAccount):
    # If no methodOfPayment is provided, use the one against the payment account table.
    payment_method = get_str_by_path(payment_request, "paymentInfo/methodOfPayment")
    if not payment_method:
        payment_method = payment_account.payment_method
    if not payment_method:
        payment_method = _get_default_payment()
    return payment_method


def _get_default_payment() -> str:
    return PaymentMethod.DIRECT_PAY.value
