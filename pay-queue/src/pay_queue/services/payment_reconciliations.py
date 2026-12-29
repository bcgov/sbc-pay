# pylint: disable=too-many-lines
# TODO Fix too many lines later.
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
"""Payment reconciliation file."""

import csv
import os
import traceback
from datetime import UTC, datetime
from decimal import Decimal

from flask import current_app
from sbc_common_components.utils.enums import QueueMessageTypes

from pay_api.models import AppliedCredits, db
from pay_api.models import CasSettlement as CasSettlementModel
from pay_api.models import CfsAccount as CfsAccountModel
from pay_api.models import Credit as CreditModel
from pay_api.models import DistributionCode as DistributionCodeModel
from pay_api.models import FeeSchedule as FeeScheduleModel
from pay_api.models import Invoice as InvoiceModel
from pay_api.models import InvoiceReference as InvoiceReferenceModel
from pay_api.models import NonSufficientFunds as NonSufficientFundsModel
from pay_api.models import Payment as PaymentModel
from pay_api.models import PaymentAccount as PaymentAccountModel
from pay_api.models import PaymentLineItem as PaymentLineItemModel
from pay_api.models import Receipt as ReceiptModel
from pay_api.services import gcp_queue_publisher
from pay_api.services.cfs_service import CFSService
from pay_api.services.email_service import send_receipt_notification
from pay_api.services.gcp_queue_publisher import QueueMessage
from pay_api.services.non_sufficient_funds import NonSufficientFundsService
from pay_api.services.payment_link import PaymentLinkService
from pay_api.services.payment_transaction import PaymentTransaction as PaymentTransactionService
from pay_api.utils.auth_event import AuthEvent, LockAccountDetails
from pay_api.utils.constants import PAD_RESTRICT_REASON_CODES, RECEIPT_METHOD_PAD_STOP
from pay_api.utils.enums import (
    CfsAccountStatus,
    InvoiceReferenceStatus,
    InvoiceStatus,
    LineItemStatus,
    PaymentMethod,
    PaymentStatus,
    QueueSources,
    SuspensionReasonCodes,
)
from pay_api.utils.util import generate_consolidated_transaction_number, get_topic_for_corp_type
from pay_queue import config
from pay_queue.enums import Column, RecordType, SourceTransaction, Status, TargetTransaction
from pay_queue.services.email_service import EmailParams, send_error_email
from pay_queue.util import get_object_from_bucket_folder

APP_CONFIG = config.get_named_config(os.getenv("DEPLOYMENT_ENV", "production"))


class CasDataNotFoundError(Exception):
    """Raised when a credit memo cannot be found in CFS."""

    def __init__(self, message: str = None):
        """Initialize the exception with a message."""
        super().__init__(message)


def _build_source_txns(csv_content: str):
    """Iterate the rows and create a dict with key as the source transaction number."""
    source_txns: dict[str, list[dict[str, str]]] = {}
    for row in csv.DictReader(csv_content.splitlines()):
        # Convert lower case keys to avoid any key mismatch
        row = {k.lower(): v for k, v in row.items()}
        source_txn_number = _get_row_value(row, Column.SOURCE_TXN_NO)
        if not source_txns.get(source_txn_number):
            source_txns[source_txn_number] = [row]
        else:
            source_txns[source_txn_number].append(row)
    return source_txns


def _create_payment_records(csv_content: str):
    """Create payment records by grouping the lines with target transaction number."""
    source_txns: dict[str, list[dict[str, str]]] = _build_source_txns(csv_content)
    # Iterate the grouped source transactions and create payment record.
    # For PAD payments, create one payment record per row
    # For Online Banking payments, add up the ONAC receipts and payments against invoices.
    # For EFT, WIRE, Drawdown balance transfer mark the payment as COMPLETED
    # For Credit Memos, populate the cfs_credit_invoices table.
    for source_txn_number, payment_lines in source_txns.items():
        match _get_settlement_type(payment_lines):
            case RecordType.PAD.value | RecordType.PADR.value | RecordType.PAYR.value:
                for row in payment_lines:
                    inv_number = _get_row_value(row, Column.TARGET_TXN_NO)
                    # REGT (TEST) and REGUT (DEV) are mixed in TEST, because DEV and TEST point to CFS TEST.
                    # There is no DEV environment for CFS feedback.
                    if inv_number.startswith("REGUT"):
                        current_app.logger.info("Ignoring dev invoice %s", inv_number)
                        continue
                    invoice_amount = float(_get_row_value(row, Column.TARGET_TXN_ORIGINAL))
                    payment_date = datetime.strptime(_get_row_value(row, Column.APP_DATE), "%d-%b-%y")
                    status = (
                        PaymentStatus.COMPLETED.value
                        if _get_row_value(row, Column.TARGET_TXN_STATUS).lower() == Status.PAID.value.lower()
                        else PaymentStatus.FAILED.value
                    )
                    paid_amount = 0
                    if status == PaymentStatus.COMPLETED.value:
                        paid_amount = float(_get_row_value(row, Column.APP_AMOUNT))
                    elif _get_row_value(row, Column.TARGET_TXN_STATUS).lower() == Status.PARTIAL.value.lower():
                        paid_amount = invoice_amount - float(_get_row_value(row, Column.TARGET_TXN_OUTSTANDING))

                    _save_payment(
                        payment_date,
                        inv_number,
                        invoice_amount,
                        paid_amount,
                        row,
                        status,
                        PaymentMethod.PAD.value,
                        source_txn_number,
                    )
            case RecordType.BOLP.value:
                # Add up the amount together for Online Banking
                paid_amount = 0
                inv_number = None
                invoice_amount = 0
                payment_date = datetime.strptime(_get_row_value(payment_lines[0], Column.APP_DATE), "%d-%b-%y")
                for row in payment_lines:
                    paid_amount += float(_get_row_value(row, Column.APP_AMOUNT))

                # If the payment exactly covers the amount for invoice, then populate invoice amount and number
                if len(payment_lines) == 1:
                    row = payment_lines[0]
                    invoice_amount = float(_get_row_value(row, Column.TARGET_TXN_ORIGINAL))
                    inv_number = _get_row_value(row, Column.TARGET_TXN_NO)

                _save_payment(
                    payment_date,
                    inv_number,
                    invoice_amount,
                    paid_amount,
                    row,
                    PaymentStatus.COMPLETED.value,
                    PaymentMethod.ONLINE_BANKING.value,
                    source_txn_number,
                )
                _publish_online_banking_mailer_events(payment_lines, paid_amount)

            case RecordType.EFTP.value:
                # Find the payment using receipt_number and mark it as COMPLETED
                payment = (
                    db.session.query(PaymentModel)
                    .filter(PaymentModel.receipt_number == source_txn_number)
                    .one_or_none()
                )
                if payment is None and current_app.config.get("SKIP_EXCEPTION_FOR_TEST_ENVIRONMENT"):
                    current_app.logger.warning(
                        "Payment not found for receipt number %s skipping creation",
                        source_txn_number,
                    )
                    continue
                payment.payment_status_code = PaymentStatus.COMPLETED.value
            case _:
                pass
        db.session.commit()


def _save_payment(  # pylint: disable=too-many-arguments
    payment_date,
    inv_number,
    invoice_amount,
    paid_amount,
    row,
    status,
    payment_method,
    receipt_number,
):
    # pylint: disable=import-outside-toplevel
    from pay_api.factory.payment_system_factory import PaymentSystemFactory

    current_app.logger.debug("Save payment invoice number: %s", inv_number)
    payment_account = _get_payment_account(row)
    pay_service = PaymentSystemFactory.create_from_payment_method(payment_method)
    # If status is failed, which means NSF. We already have a COMPLETED payment record, find and update iit.
    payment: PaymentModel = None
    if status == PaymentStatus.FAILED.value:
        payment = _get_payment_by_inv_number_and_status(inv_number, PaymentStatus.COMPLETED.value)
        # Just to handle duplicate rows in settlement file,
        # pull out failed payment record if it exists and no COMPLETED payments are present.
        if not payment:
            # Select the latest failure.
            payment = _get_failed_payment_by_inv_number(inv_number)
    elif status == PaymentStatus.COMPLETED.value:
        # if the payment status is COMPLETED, then make sure there are
        # no other COMPLETED payment for same invoice_number.If found, return. This is to avoid duplicate entries.
        payment = _get_payment_by_inv_number_and_status(inv_number, PaymentStatus.COMPLETED.value)
        if payment:
            return

    if not payment:
        payment = PaymentModel()
    payment.payment_method_code = pay_service.get_payment_method_code()
    payment.payment_status_code = status
    payment.payment_system_code = pay_service.get_payment_system_code()
    payment.invoice_number = inv_number
    payment.invoice_amount = invoice_amount
    if payment_account is None:
        if current_app.config.get("SKIP_EXCEPTION_FOR_TEST_ENVIRONMENT"):
            current_app.logger.warning("Payment account not found for invoice number %s skipping creation", inv_number)
            return
        # Without this the failure surfaces as an AttributeError on the line below, which says
        # nothing about which row is at fault.
        raise Exception(  # pylint: disable=broad-exception-raised
            f"No payment account found for CFS account {_get_row_value(row, Column.CUSTOMER_ACC)}. "
            f"Record type: {_get_row_value(row, Column.RECORD_TYPE)}, "
            f"source transaction: {receipt_number}, invoice number: {inv_number}. "
            "The CFS account either does not exist, or was not in ACTIVE/FREEZE/INACTIVE status "
            "(for example PENDING_PAD_ACTIVATION) when the file was processed."
        )
    payment.payment_account_id = payment_account.id
    payment.payment_date = payment_date
    payment.paid_amount = paid_amount
    payment.receipt_number = receipt_number
    db.session.add(payment)


def _get_failed_payment_by_inv_number(inv_number: str) -> PaymentModel:
    """Get the failed payment record for the invoice number."""
    payment: PaymentModel = (
        db.session.query(PaymentModel)
        .filter(
            PaymentModel.invoice_number == inv_number,
            PaymentModel.payment_status_code == PaymentStatus.FAILED.value,
        )
        .order_by(PaymentModel.payment_date.desc())
        .first()
    )
    return payment


def _get_payment_by_inv_number_and_status(inv_number: str, status: str) -> PaymentModel:
    """Get payment by invoice number and status."""
    # It's possible to look up null inv_number and return more than one.
    if inv_number is None:
        return None
    payment: PaymentModel = (
        db.session.query(PaymentModel)
        .filter(
            PaymentModel.invoice_number == inv_number,
            PaymentModel.payment_status_code == status,
        )
        .one_or_none()
    )
    return payment


def reconcile_payments(ce):
    """Read the file and update payment details.

    1: Check to see if file has been processed already.
    2: Parse the file and create a dict per row for easy access.
    3: If the transaction is for invoice,
    3.1 : If transaction status is PAID, update invoice and payment statuses, publish to account mailer.
        For Online Banking invoices, publish message to the payment queue.
    3.2 : If transaction status is NOT PAID, update payment status, publish to account mailer and events to handle NSF.
    3.3 : If transaction status is PARTIAL, update payment and invoice status, publish to account mailer.
    4: If the transaction is On Account for Credit, apply the credit to the account.
    """
    msg = ce.data
    file_name: str = msg.get("fileName")
    bucket_folder_name: str = msg.get("location")

    cas_settlement: CasSettlementModel = (
        db.session.query(CasSettlementModel).filter(CasSettlementModel.file_name == file_name).one_or_none()
    )
    if cas_settlement:
        current_app.logger.info(
            "File: %s has been processed or processing in progress. Skipping file. "
            "Removing this row will allow processing to be restarted.",
            file_name,
        )
        return
    current_app.logger.info("Creating cas_settlement record for file: %s", file_name)
    cas_settlement = _create_cas_settlement(file_name)

    file = get_object_from_bucket_folder(bucket_folder_name, file_name)
    content = file.decode("utf-8-sig")

    error_messages = []
    has_errors, error_messages = _process_file_content(content, cas_settlement, msg, error_messages)

    if has_errors and not current_app.config.get("DISABLE_CSV_ERROR_EMAIL"):
        email_service_params = EmailParams(
            subject="Payment Reconciliation Failure",
            file_name=file_name,
            google_bucket_name=f"{current_app.config.get('GOOGLE_BUCKET_NAME')}/{bucket_folder_name}",
            error_messages=error_messages,
            ce=ce,
            table_name=cas_settlement.__tablename__,
        )
        send_error_email(email_service_params)


def _process_file_content(
    content: str,
    cas_settlement: CasSettlementModel,
    msg: dict[str, any],
    error_messages: list[dict[str, any]],
):
    """Process the content of the feedback file."""
    has_errors = False
    # Iterate the rows and create key value pair for each row
    for row in csv.DictReader(content.splitlines()):
        # Convert lower case keys to avoid any key mismatch
        row = {k.lower(): v for k, v in row.items()}
        current_app.logger.debug("Processing %s", row)

        # IF not PAD and application amount is zero, continue
        record_type = _get_row_value(row, Column.RECORD_TYPE)
        pad_record_types: tuple[str] = (
            RecordType.PAD.value,
            RecordType.PADR.value,
            RecordType.PAYR.value,
        )
        if float(_get_row_value(row, Column.APP_AMOUNT) or 0.0) == 0 and record_type not in pad_record_types:
            continue

        # If PAD, lookup the payment table and mark status based on the payment status
        # If BCOL, lookup the invoices and set the status:
        # Create payment record by looking the receipt_number
        # If EFT/WIRE, lookup the invoices and set the status:
        # Create payment record by looking the receipt_number
        # PS : Duplicating some code to make the code more readable.
        if record_type in pad_record_types:
            # Handle invoices
            has_errors = _process_consolidated_invoices(row, error_messages) or has_errors
        elif record_type in (RecordType.BOLP.value, RecordType.EFTP.value):
            # EFT, WIRE and Online Banking are one-to-one invoice. So handle them in same way.
            has_errors = _process_unconsolidated_invoices(row, error_messages) or has_errors
        elif record_type in (
            RecordType.ONAC.value,
            RecordType.CMAP.value,
            RecordType.DRWP.value,
        ):
            has_errors = _process_credit_on_invoices(row, error_messages) or has_errors
        elif record_type == RecordType.ADJS.value:
            current_app.logger.info("Adjustment received for %s.", msg)
        elif record_type == RecordType.EFTR.value:
            current_app.logger.info("EFT Reversal already handled in EFT PAY-JOBS %s", msg)
        else:
            # For any other transactions like DM log error and continue.
            error_msg = f"Record Type is received as {record_type}, and cannot process {msg}."
            has_errors = True
            _csv_error_handling(row, error_msg, error_messages)
            # Continue processing

        # Commit the transaction and process next row.
        db.session.commit()
        _notify_settled_invoices()

    # Create payment records for lines other than PAD
    try:
        _create_payment_records(content)
    except Exception as e:  # NOQA # pylint: disable=broad-except
        error_msg = f"Error creating payment records: {e!s}"
        has_errors = True
        _csv_error_handling("N/A", error_msg, error_messages, e)
        return has_errors, error_messages

    try:
        _create_credit_records(content)
    except Exception as e:  # NOQA # pylint: disable=broad-except
        error_msg = f"Error creating credit records: {e!s}"
        has_errors = True
        _csv_error_handling("N/A", error_msg, error_messages, e)
        return has_errors, error_messages

    try:
        _sync_credit_records_with_cfs()
    except Exception as e:  # NOQA # pylint: disable=broad-except
        error_msg = f"Error syncing credit records: {e!s}"
        has_errors = True
        _csv_error_handling("N/A", error_msg, error_messages, e)
        return has_errors, error_messages

    cas_settlement.processed_on = datetime.now()
    cas_settlement.save()
    return has_errors, error_messages


def _process_consolidated_invoices(row, error_messages: list[dict[str, any]]) -> bool:
    has_errors = False
    target_txn_status = _get_row_value(row, Column.TARGET_TXN_STATUS)
    if (target_txn := _get_row_value(row, Column.TARGET_TXN)) == TargetTransaction.INV.value:
        inv_number = _get_row_value(row, Column.TARGET_TXN_NO)
        record_type = _get_row_value(row, Column.RECORD_TYPE)
        current_app.logger.debug("Processing invoice :  %s", inv_number)

        inv_references = _find_invoice_reference_by_number_and_status(inv_number, InvoiceReferenceStatus.ACTIVE.value)

        payment_account = _get_payment_account(row)

        if target_txn_status.lower() == Status.PAID.value.lower():
            current_app.logger.debug("Fully PAID payment.")
            # if no inv reference is found, and if there are no COMPLETED inv ref, raise alert
            completed_inv_references = _find_invoice_reference_by_number_and_status(
                inv_number,
                InvoiceReferenceStatus.COMPLETED.value,
            )

            # REGT (TEST) and REGUT (DEV) are mixed in TEST, because DEV and TEST point to CFS TEST.
            if not inv_references and not completed_inv_references:
                # Check if a corresponding consolidated invoice reference exists and is completed
                consolidated_inv_number = generate_consolidated_transaction_number(inv_number)
                consolidated_completed_ref = _find_invoice_reference_by_number_and_status(
                    consolidated_inv_number,
                    InvoiceReferenceStatus.COMPLETED.value,
                )
                if consolidated_completed_ref:
                    current_app.logger.warning(
                        "Invoice %s not found as COMPLETED, but consolidated version %s found as COMPLETED. "
                        "It's paid by credit card. Skipping.",
                        inv_number,
                        consolidated_inv_number,
                    )
                    # Skip raising error for this specific case, assuming the -C row handles the actual completion.
                    return has_errors

                # Original error handling continues if no completed -C version is found
                if inv_number.startswith("REGUT"):
                    current_app.logger.info("Ignoring dev invoice %s", inv_number)
                    return has_errors
                if current_app.config.get("SKIP_EXCEPTION_FOR_TEST_ENVIRONMENT"):
                    current_app.logger.warning("Invoice not found for %s skipping creation", inv_number)
                    return has_errors
                error_msg = f"No invoice found for {inv_number} in the system, and cannot process {row}."
                has_errors = True
                _csv_error_handling(row, error_msg, error_messages)
                return has_errors
            _process_paid_invoices(inv_references, row)
        elif target_txn_status.lower() == Status.NOT_PAID.value.lower() or record_type in (
            RecordType.PADR.value,
            RecordType.PAYR.value,
        ):
            current_app.logger.info("NOT PAID. NSF identified.")
            # NSF Condition. Publish to account events for NSF.
            try:
                should_lock, adjustment_failed = _process_failed_payments(row, error_messages)
            except Exception as e:  # NOQA # pylint: disable=broad-except
                # Nothing is committed yet, so roll back the whole row.
                db.session.rollback()
                _csv_error_handling(
                    row,
                    f"NSF processing failed for invoice {inv_number}. PAD may already be stopped in CAS. "
                    "To retry, delete the FAILED payment for this invoice number and reprocess the row.",
                    error_messages,
                    e,
                )
                return True
            if should_lock:
                # Send mailer and account events to update status and send email notification
                AuthEvent.publish_lock_account_event(
                    LockAccountDetails(
                        account_id=payment_account.auth_account_id,
                        additional_emails=current_app.config.get("PAD_NSF_NOTIFY_EMAILS"),
                        payment_method=_convert_payment_method(_get_row_value(row, Column.SOURCE_TXN)),
                        source=QueueSources.PAY_QUEUE.value,
                        suspension_reason_code=SuspensionReasonCodes.PAD_NSF.value,
                        outstanding_amount=_get_row_value(row, Column.TARGET_TXN_OUTSTANDING),
                        original_amount=_get_row_value(row, Column.TARGET_TXN_ORIGINAL),
                        amount=_get_row_value(row, Column.APP_AMOUNT),
                        # This includes Non sufficient funds, or bank account incorrect etc.
                        reversal_reason=_get_row_value(row, Column.REVERSAL_REASON_DESC),
                    ),
                )
            has_errors = adjustment_failed
        else:
            error_msg = f"Target Transaction Type is received as {target_txn} for PAD, and cannot process {row}."
            has_errors = True
            _csv_error_handling(row, error_msg, error_messages)
    return has_errors


def _find_invoice_reference_by_number_and_status(inv_number: str, status: str):
    inv_references: list[InvoiceReferenceModel] = (
        db.session.query(InvoiceReferenceModel)
        .filter(InvoiceReferenceModel.status_code == status)
        .filter(InvoiceReferenceModel.invoice_number == inv_number)
        .all()
    )
    return inv_references


def _process_unconsolidated_invoices(row, error_messages: list[dict[str, any]]) -> bool:
    has_errors = False
    target_txn_status = _get_row_value(row, Column.TARGET_TXN_STATUS)
    record_type = _get_row_value(row, Column.RECORD_TYPE)
    if (target_txn := _get_row_value(row, Column.TARGET_TXN)) == TargetTransaction.INV.value:
        inv_number = _get_row_value(row, Column.TARGET_TXN_NO)

        if _get_row_value(row, Column.SOURCE_TXN) == SourceTransaction.EFT_WIRE.value:
            return has_errors

        inv_references: list[InvoiceReferenceModel] = (
            db.session.query(InvoiceReferenceModel)
            .filter(InvoiceReferenceModel.status_code == InvoiceReferenceStatus.ACTIVE.value)
            .filter(InvoiceReferenceModel.invoice_number == inv_number)
            .all()
        )

        if len(inv_references) != 1:
            # There could be case where same invoice can appear as PAID in 2 lines, especially when there are credits.
            # Make sure there is one invoice_reference with completed status, else raise error.
            completed_inv_references: list[InvoiceReferenceModel] = (
                db.session.query(InvoiceReferenceModel)
                .filter(InvoiceReferenceModel.status_code == InvoiceReferenceStatus.COMPLETED.value)
                .filter(InvoiceReferenceModel.invoice_number == inv_number)
                .all()
            )
            current_app.logger.info(
                "Found %s completed invoice references for invoice number %s",
                len(completed_inv_references),
                inv_number,
            )
            if len(completed_inv_references) != 1:
                error_msg = (
                    f"More than one or none invoice reference "
                    f"received for invoice number {inv_number} for {record_type}"
                )
                has_errors = True
                _csv_error_handling(row, error_msg, error_messages)
        else:
            # Handle fully PAID and Partially Paid scenarios.
            if target_txn_status.lower() == Status.PAID.value.lower():
                current_app.logger.debug("Fully PAID payment.")
                _process_paid_invoices(inv_references, row)
            elif target_txn_status.lower() == Status.PARTIAL.value.lower():
                current_app.logger.info("Partially PAID.")
                # As per validation above, get first and only inv ref
                _process_partial_paid_invoices(inv_references[0], row)
            else:
                error_msg = (
                    f"Target Transaction Type is received as {target_txn} for {record_type}, and cannot process."
                )
                has_errors = True
                _csv_error_handling(row, error_msg, error_messages)

    return has_errors


def _csv_error_handling(row, error_msg: str, error_messages: list[dict[str, any]], ex: Exception = None):
    if ex:
        formatted_traceback = "".join(traceback.TracebackException.from_exception(ex).format())
        error_msg = f"{error_msg}\n{formatted_traceback}"
    current_app.logger.error(error_msg)
    error_messages.append({"error": error_msg, "row": row})


def _handle_applied_credit(row):
    """Create AppliedCredits and adjust the invoice paid amount."""
    application_id = int(_get_row_value(row, Column.APP_ID))
    cfs_identifier = _get_row_value(row, Column.SOURCE_TXN_NO)
    if AppliedCredits.find_by_application_id(application_id):
        current_app.logger.warning(f"Applied Credit exists with application_id {application_id}.")
        return
    # Check for invoice number in applied credits
    if not (credit := CreditModel.find_by_cfs_identifier(cfs_identifier=cfs_identifier, credit_memo=True)):
        current_app.logger.warning(f"Credit with cfs_identifier {cfs_identifier} not found.")
        return
    invoice_number = _get_row_value(row, Column.TARGET_TXN_NO)
    applied_credits = Decimal(_get_row_value(row, Column.APP_AMOUNT))
    # Iterate over invoice reference highest number to lowest number, that way credit is shown on the earliest pages
    # For online banking this will only ever be one invoice.
    invoices = (
        db.session.query(InvoiceModel)
        .join(InvoiceReferenceModel)
        .filter(InvoiceReferenceModel.invoice_number == invoice_number)
        .order_by(InvoiceModel.id.desc())
        .all()
    )
    for invoice in invoices:
        if applied_credits <= 0:
            return
        total_applied_credits = sum(applied_credit.amount_applied for applied_credit in invoice.applied_credits)
        applied_credit_max = invoice.total - total_applied_credits
        if applied_credit_max <= 0:
            continue
        applied_amount = min(applied_credits, applied_credit_max)
        AppliedCredits(
            account_id=_get_payment_account(row).id,
            amount_applied=applied_amount,
            application_id=application_id,
            cfs_account=_get_row_value(row, Column.CUSTOMER_ACC),
            cfs_identifier=cfs_identifier,
            created_on=datetime.strptime(_get_row_value(row, Column.APP_DATE), "%d-%b-%y"),
            credit_id=credit.id,
            invoice_amount=invoice.total,
            invoice_number=invoice_number,
            invoice_id=invoice.id,
        ).save()
        applied_credits -= applied_amount
        # Invoice paid is already updated in apply credit endpoint
        # Invoice status gets updated in _process_paid_invoices


def _process_credit_on_invoices(row, error_messages: list[dict[str, any]]) -> bool:
    has_errors = False
    # Credit memo can happen for any type of accounts.
    target_txn_status = _get_row_value(row, Column.TARGET_TXN_STATUS)
    if _get_row_value(row, Column.TARGET_TXN) == TargetTransaction.INV.value:
        inv_number = _get_row_value(row, Column.TARGET_TXN_NO)
        current_app.logger.debug("Processing invoice :  %s", inv_number)

        inv_references: list[InvoiceReferenceModel] = (
            db.session.query(InvoiceReferenceModel)
            .filter(InvoiceReferenceModel.status_code == InvoiceReferenceStatus.ACTIVE.value)
            .filter(InvoiceReferenceModel.invoice_number == inv_number)
            .all()
        )

        if target_txn_status.lower() == Status.PAID.value.lower():
            current_app.logger.debug("Fully PAID payment.")
            _process_paid_invoices(inv_references, row)
        elif target_txn_status.lower() == Status.PARTIAL.value.lower():
            current_app.logger.info(
                "Partially PAID using credit memo. Ignoring as the credit memo payment is already captured.",
            )
        else:
            error_msg = (
                f"Target Transaction status is received as '{target_txn_status}' for CMAP "
                f"(original {_get_row_value(row, Column.TARGET_TXN_ORIGINAL)}, "
                f"outstanding {_get_row_value(row, Column.TARGET_TXN_OUTSTANDING)}), and cannot process."
            )
            has_errors = True
            _csv_error_handling(row, error_msg, error_messages)
    return has_errors


_PENDING_RECEIPTS = "receipt_notifications"


def _notify_settled_invoices():
    """Send receipt notifications for the invoices committed by the last commit."""
    for invoice_id in db.session.info.pop(_PENDING_RECEIPTS, []):
        if invoice := InvoiceModel.find_by_id(invoice_id):
            send_receipt_notification(invoice)


def _process_paid_invoices(inv_references, row):
    """Process PAID invoices.

    Update invoices as PAID
    Update payment as COMPLETED
    Update invoice_reference as COMPLETED
    Update payment_transaction as COMPLETED.
    """
    for inv_ref in inv_references:
        invoice = InvoiceModel.find_by_id(inv_ref.invoice_id)
        if invoice.payment_method_code == PaymentMethod.CC.value:
            current_app.logger.info("Cannot mark CC invoices as PAID.")
            return

    receipt_date = datetime.strptime(_get_row_value(row, Column.APP_DATE), "%d-%b-%y")
    receipt_number = _get_row_value(row, Column.SOURCE_TXN_NO)
    for inv_ref in inv_references:
        inv_ref.status_code = InvoiceReferenceStatus.COMPLETED.value
        # Find invoice, update status
        inv = InvoiceModel.find_by_id(inv_ref.invoice_id)
        _validate_account(inv, row)
        current_app.logger.debug(
            "PAID Invoice. Invoice Reference ID : %s, invoice ID : %s",
            inv_ref.id,
            inv_ref.invoice_id,
        )
        # Refunded before CAS settled it, the refund credit memo is the customer's money back.
        if inv.invoice_status_code == InvoiceStatus.CREDITED.value:
            current_app.logger.info("Invoice %s was refunded before it was settled, keeping it CREDITED.", inv.id)
            continue

        inv.invoice_status_code = InvoiceStatus.PAID.value
        inv.payment_date = receipt_date
        inv.paid = inv.total
        # Create Receipt records
        receipt: ReceiptModel = ReceiptModel()
        receipt.receipt_date = receipt_date
        receipt.receipt_amount = inv.total
        receipt.invoice_id = inv.id
        receipt.receipt_number = receipt_number
        db.session.add(receipt)
        # Hold the id until the caller commits, so a row that rolls back never gets a receipt.
        db.session.info.setdefault(_PENDING_RECEIPTS, []).append(inv.id)
        # Publish to the queue if it's an Online Banking payment. (Regular PAD publishes at
        # create-time via PadService.complete_post_invoice; nothing extra here for it.)
        # Express-checkout PAD (identified by presence of an invoice_payment_links row) has its
        # create-time publish suppressed in PadService.complete_post_invoice; the drain job
        # (ExpressCheckoutPadNotifyTask) publishes once the CAS reversal window elapses.
        if inv.payment_method_code == PaymentMethod.ONLINE_BANKING.value:
            current_app.logger.info("Publishing payment event for OB. Invoice : %s", inv.id)
            _publish_payment_event(inv)
        elif inv.payment_method_code == PaymentMethod.PAD.value and PaymentLinkService.is_express_checkout_invoice(
            inv.id
        ):
            current_app.logger.info(
                "Holding partner publish for express-checkout PAD invoice %s until reversal window elapses.",
                inv.id,
            )


def _process_partial_paid_invoices(inv_ref: InvoiceReferenceModel, row):
    """Process partial payments.

    Update Payment as COMPLETED.
    Update Transaction is COMPLETED.
    Update Invoice as PARTIAL.
    """
    receipt_date: datetime = datetime.strptime(_get_row_value(row, Column.APP_DATE), "%d-%b-%y")
    receipt_number: str = _get_row_value(row, Column.APP_ID)

    inv: InvoiceModel = InvoiceModel.find_by_id(inv_ref.invoice_id)
    _validate_account(inv, row)
    current_app.logger.debug(
        "Partial Invoice. Invoice Reference ID : %s, invoice ID : %s",
        inv_ref.id,
        inv_ref.invoice_id,
    )
    inv.invoice_status_code = InvoiceStatus.PARTIAL.value
    inv.paid = inv.total - Decimal(_get_row_value(row, Column.TARGET_TXN_OUTSTANDING))
    # Create Receipt records
    receipt: ReceiptModel = ReceiptModel()
    receipt.receipt_date = receipt_date
    receipt.receipt_amount = float(_get_row_value(row, Column.APP_AMOUNT))
    receipt.invoice_id = inv.id
    receipt.receipt_number = receipt_number
    db.session.add(receipt)


def _process_failed_payments(row, error_messages: list[dict[str, any]]) -> tuple[bool, bool]:
    """Handle failed payments. Return (should_lock, adjustment_failed)."""
    # 1. Check if there is an NSF record for this account, if there isn't, proceed.
    # 2. SET cfs_account status to FREEZE.
    # 3. Call CFS API to stop further PAD on this account.
    # 4. Reverse the invoice_reference status to ACTIVE, invoice status to SETTLEMENT_SCHED, and delete receipt.
    # 5. Create an NSF invoice for this account.
    # 6. Create invoice reference for the newly created NSF invoice.
    # 7. Adjust invoice in CFS to include NSF fees.
    inv_number = _get_row_value(row, Column.TARGET_TXN_NO)
    payment_account = _get_payment_account(row)
    payment_account = PaymentAccountModel.find_by_auth_account_id(payment_account.auth_account_id)

    # The invoices this reversal undoes: the ones the PAD payment marked as paid (COMPLETED references).
    inv_references: list[InvoiceReferenceModel] = (
        db.session.query(InvoiceReferenceModel)
        .filter(InvoiceReferenceModel.status_code == InvoiceReferenceStatus.COMPLETED.value)
        .filter(InvoiceReferenceModel.invoice_number == inv_number)
        .all()
    )

    # A FAILED payment or an NSF row means this number was returned before. That is a duplicate only if
    # nothing on the number is marked paid any more. CAS re-debits returned invoices: when a re-debit is
    # reported paid the references go back to COMPLETED, and a return after that is a new return.
    returned_before = bool(
        PaymentModel.find_payment_by_invoice_number_and_status(inv_number, PaymentStatus.FAILED.value)
    ) or NonSufficientFundsService.exists_for_invoice_number(inv_number)
    if returned_before and not inv_references:
        current_app.logger.info(
            "Ignoring duplicate NSF message for invoice %s, account %s",
            inv_number,
            payment_account.auth_account_id,
        )
        return False, False
    # Skip invoices that were fully refunded and whose refund credit memo is still unused. CAS applies that credit
    # memo to the reversed invoice automatically, so nothing is owed for them; an NSF would charge the customer
    # for a filing they were refunded. Checked before freezing the account, so a skip has no side effects.
    # If every invoice was refunded, ignore the reversal (no freeze, no NSF fee, no lock). Otherwise run the NSF
    # flow for the invoices that weren't refunded.
    unrefunded_inv_references = [ref for ref in inv_references if not _is_refunded_to_unused_credit_memo(ref)]
    if inv_references and not unrefunded_inv_references:
        current_app.logger.warning(
            "Ignoring NSF message for invoice : %s as all its invoices were refunded",
            inv_number,
        )
        return False, False

    # Set CFS Account Status.
    cfs_account = CfsAccountModel.find_effective_by_payment_method(payment_account.id, PaymentMethod.PAD.value)
    is_already_frozen = cfs_account.status == CfsAccountStatus.FREEZE.value
    current_app.logger.info("setting payment account id : %s status as FREEZE", payment_account.id)
    cfs_account.status = CfsAccountStatus.FREEZE.value
    payment_account.has_nsf_invoices = datetime.now(tz=UTC)
    reason_code = (_get_row_value(row, Column.REVERSAL_REASON_CODE) or "").strip().upper()
    if reason_code in PAD_RESTRICT_REASON_CODES:
        current_app.logger.info("Return reason '%s' for account %s, restricting PAD", reason_code, payment_account.id)
        payment_account.restrict_pad = True
    # Call CFS to stop any further PAD transactions on this account.
    CFSService.update_site_receipt_method(cfs_account, receipt_method=RECEIPT_METHOD_PAD_STOP)

    # Mark the invoices that weren't refunded as unpaid again. Refunded invoices are left as they are.
    for inv_reference in unrefunded_inv_references:
        inv_reference.status_code = InvoiceReferenceStatus.ACTIVE.value
        # Find receipt and delete it.
        receipt: ReceiptModel = ReceiptModel.find_by_invoice_id_and_receipt_number(invoice_id=inv_reference.invoice_id)
        if receipt:
            db.session.delete(receipt)
        # Find invoice and update the status to SETTLEMENT_SCHED
        invoice = InvoiceModel.find_by_id(identifier=inv_reference.invoice_id)
        invoice.invoice_status_code = InvoiceStatus.SETTLEMENT_SCHEDULED.value
        invoice.paid = 0

    # No new NSF fee when the account is already frozen (another number was returned in the same freeze), or
    # when this number was returned before and CAS re-debited it (its first return already raised the fee).
    # The invoices above still have to be reverted, otherwise they stay PAID and drop out of every collection path.
    if is_already_frozen or returned_before:
        # NSF balance (NonSufficientFundsService) only includes invoice numbers with a non_sufficient_funds row.
        # Without it these reverted invoices are owed but not shown, so the account unlocks after paying less.
        # No fee invoice here, so point at one of the returned invoices (as eft_statement_due_task does).
        # One row per number is enough: the balance query groups by invoice.
        if unrefunded_inv_references and not NonSufficientFundsService.exists_for_invoice_number(inv_number):
            NonSufficientFundsModel(
                invoice_id=unrefunded_inv_references[0].invoice_id,
                invoice_number=inv_number,
                cfs_account=cfs_account.cfs_account,
                description=_get_row_value(row, Column.REVERSAL_REASON_DESC),
            ).flush()
        current_app.logger.info(
            "Reverted the invoices for %s without raising a new NSF fee (already frozen: %s, returned before: %s)",
            inv_number,
            is_already_frozen,
            returned_before,
        )
        # An account that was unlocked in between is frozen again above, so it has to be locked again.
        return not is_already_frozen, False

    # Create an invoice for NSF for this account
    reason_description = _get_row_value(row, Column.REVERSAL_REASON_DESC)
    invoice = _create_nsf_invoice(cfs_account, inv_number, payment_account, reason_description)
    db.session.commit()
    # Adjust CFS invoice. A failure here must not stop the lock.
    try:
        CFSService.add_nsf_adjustment(cfs_account=cfs_account, inv_number=inv_number, amount=invoice.total)
    except Exception as e:  # NOQA # pylint: disable=broad-except
        _csv_error_handling(
            row,
            f"NSF adjustment of {invoice.total} failed in CFS for invoice {inv_number}. "
            "Add the adjustment in CAS manually.",
            error_messages,
            e,
        )
        return True, True
    return True, False


def _is_refunded_to_unused_credit_memo(inv_reference: InvoiceReferenceModel) -> bool:
    """Return True if the invoice was fully refunded to a credit memo that CAS hasn't applied yet."""
    invoice = InvoiceModel.find_by_id(inv_reference.invoice_id)
    if not invoice.refund or invoice.refund < invoice.total:
        return False
    credit_memos = CreditModel.query.filter_by(created_invoice_id=invoice.id, is_credit_memo=True).all()
    return sum(credit.remaining_amount for credit in credit_memos) >= invoice.total


def _create_credit_records(csv_content: str):
    """Create credit records and sync them up with CFS."""
    # Iterate the rows and store any ONAC RECEIPTs to credit table .
    for row in csv.DictReader(csv_content.splitlines()):
        # Convert lower case keys to avoid any key mismatch
        row = {k.lower(): v for k, v in row.items()}
        if _get_row_value(row, Column.TARGET_TXN) == TargetTransaction.RECEIPT.value:
            receipt_number = _get_row_value(row, Column.SOURCE_TXN_NO)
            pay_account = _get_payment_account(row)
            # Create credit if a record doesn't exists for this receipt number.
            if not CreditModel.find_by_cfs_identifier(cfs_identifier=receipt_number):
                CreditModel(
                    cfs_identifier=receipt_number,
                    is_credit_memo=False,
                    amount=float(_get_row_value(row, Column.TARGET_TXN_ORIGINAL)),
                    remaining_amount=float(_get_row_value(row, Column.TARGET_TXN_ORIGINAL)),
                    account_id=pay_account.id,
                ).save()

    for row in csv.DictReader(csv_content.splitlines()):
        row = {k.lower(): v for k, v in row.items()}
        record_type = _get_row_value(row, Column.RECORD_TYPE)
        target_txn = _get_row_value(row, Column.TARGET_TXN)
        if record_type == RecordType.CMAP.value and target_txn == TargetTransaction.INV.value:
            _handle_applied_credit(row)


def _sync_credit_records_with_cfs():
    """Sync credit records with CFS."""
    # 1. Get all credit records with balance > 0
    # 2. If it's on account receipt call receipt endpoint and calculate balance.
    # 3. If it's credit memo, call credit memo endpoint and calculate balance.
    # 4. Roll up the credits to credit field in payment_account.
    active_credits: list[CreditModel] = db.session.query(CreditModel).filter(CreditModel.remaining_amount > 0).all()
    current_app.logger.info("Found %s credit records", len(active_credits))
    account_ids: list[int] = []
    for credit in active_credits:
        cfs_account_pad = CfsAccountModel.find_effective_or_latest_by_payment_method(
            credit.account_id,
            PaymentMethod.PAD.value,
        )
        cfs_account_ob = CfsAccountModel.find_effective_or_latest_by_payment_method(
            credit.account_id,
            PaymentMethod.ONLINE_BANKING.value,
        )
        cfs_account_eft = CfsAccountModel.find_effective_or_latest_by_payment_method(
            credit.account_id,
            PaymentMethod.EFT.value,
        )
        account_ids.append(credit.account_id)
        if credit.is_credit_memo:
            try:
                credit_memo, credit_site = _fetch_credit_memo_payment_method(
                    credit,
                    cfs_account_pad,
                    cfs_account_ob,
                    cfs_account_eft,
                )
            except Exception as e:
                # For TEST, we can't reverse these
                if current_app.config.get("SKIP_EXCEPTION_FOR_TEST_ENVIRONMENT"):
                    current_app.logger.warning(f"Error fetching credit memo {credit.cfs_identifier} : {e!s}")
                    continue
                raise e
            credit.remaining_amount = abs(float(credit_memo.get("amount_due")))
            credit.cfs_site = credit_site
        else:
            try:
                receipt, receipt_site = _fetch_receipt_pad_then_ob(credit, cfs_account_pad, cfs_account_ob)
            except Exception as e:
                # For TEST, we can't reverse these
                if current_app.config.get("SKIP_EXCEPTION_FOR_TEST_ENVIRONMENT"):
                    current_app.logger.warning(f"Error fetching receipt {credit.cfs_identifier} : {e!s}")
                    continue
                raise e
            receipt_amount = Decimal(str(receipt.get("receipt_amount")))
            applied_amount = _calculate_receipt_applied_amount(receipt)
            credit.remaining_amount = float(receipt_amount - applied_amount)
            credit.cfs_site = receipt_site
        credit.save()
        _rollup_credits(account_ids)


def _fetch_credit_memo_payment_method(credit, cfs_account_pad, cfs_account_ob, cfs_account_eft):
    """Fetch credit memo from CFS."""
    credit_memo = None
    credit_site = None
    if cfs_account_pad:
        credit_memo = CFSService.get_cms(
            cfs_account=cfs_account_pad,
            cms_number=credit.cfs_identifier,
            return_none_if_404=True,
        )
        credit_site = cfs_account_pad.cfs_site
    if credit_memo is None and cfs_account_ob:
        credit_memo = CFSService.get_cms(
            cfs_account=cfs_account_ob,
            cms_number=credit.cfs_identifier,
            return_none_if_404=True,
        )
        credit_site = cfs_account_ob.cfs_site
    if credit_memo is None and cfs_account_eft:
        credit_memo = CFSService.get_cms(
            cfs_account=cfs_account_eft,
            cms_number=credit.cfs_identifier,
            return_none_if_404=True,
        )
        credit_site = cfs_account_eft.cfs_site

    if credit_memo is None:
        raise CasDataNotFoundError(
            f"Credit memo not found in CFS for PAD or OB - payment account id: {credit.account_id}",
        )
    return credit_memo, credit_site


def _calculate_receipt_applied_amount(receipt: dict) -> Decimal:
    """Calculate the applied amount from a receipt.

    Only the invoices listed on the receipt count as applied. Do not infer "applied" from unapplied_amount: CFS reports
    0 for an on-account receipt that no invoice has used (ONAC), and negative values for others.
    """
    return sum((Decimal(str(invoice.get("amount_applied"))) for invoice in receipt.get("invoices", [])), Decimal("0"))


def _fetch_receipt_pad_then_ob(credit, cfs_account_pad, cfs_account_ob):
    """Fetch receipt from CFS."""
    receipt = None
    receipt_site = None
    if cfs_account_pad:
        receipt = CFSService.get_receipt(
            cfs_account=cfs_account_pad,
            receipt_number=credit.cfs_identifier,
            return_none_if_404=True,
        )
        receipt_site = cfs_account_pad.cfs_site
    if receipt is None and cfs_account_ob:
        receipt = CFSService.get_receipt(
            cfs_account=cfs_account_ob,
            receipt_number=credit.cfs_identifier,
            return_none_if_404=True,
        )
        receipt_site = cfs_account_ob.cfs_site
    if receipt is None:
        raise CasDataNotFoundError(f"Receipt not found in CFS for PAD or OB - payment account id: {credit.account_id}")
    return receipt, receipt_site


def _rollup_credits(account_ids):
    """Roll up the credits and add up to eft_credit, ob_credit and pad_credit in payment_account."""
    for account_id in set(account_ids):
        account_credits: list[CreditModel] = (
            db.session.query(CreditModel)
            .filter(CreditModel.remaining_amount > 0)
            .filter(CreditModel.account_id == account_id)
            .all()
        )

        eft_credit_total: float = 0
        ob_credit_total: float = 0
        pad_credit_total: float = 0

        for account_credit in account_credits:
            cfs_account = (
                db.session.query(CfsAccountModel)
                .filter(CfsAccountModel.account_id == account_id, CfsAccountModel.cfs_site == account_credit.cfs_site)
                .first()
            )

            if not cfs_account:
                continue

            match cfs_account.payment_method:
                case PaymentMethod.PAD.value:
                    pad_credit_total += account_credit.remaining_amount
                case PaymentMethod.ONLINE_BANKING.value:
                    ob_credit_total += account_credit.remaining_amount
                case PaymentMethod.EFT.value:
                    eft_credit_total += account_credit.remaining_amount
                case _:
                    raise Exception(  # pylint: disable=broad-exception-raised
                        f"Unsupported payment method {cfs_account.payment_method}"
                        f" for credit {account_credit.cfs_identifier}",
                    )

        pay_account = PaymentAccountModel.find_by_id_for_update(account_id)
        pay_account.eft_credit = eft_credit_total
        pay_account.ob_credit = ob_credit_total
        pay_account.pad_credit = pad_credit_total
        pay_account.save()


def _get_payment_account(row) -> PaymentAccountModel:
    account_number: str = _get_row_value(row, Column.CUSTOMER_ACC)
    payment_accounts: PaymentAccountModel = (
        db.session.query(PaymentAccountModel)
        .join(CfsAccountModel, CfsAccountModel.account_id == PaymentAccountModel.id)
        .filter(CfsAccountModel.cfs_account == account_number)
        .filter(
            CfsAccountModel.status.in_(
                [
                    CfsAccountStatus.ACTIVE.value,
                    CfsAccountStatus.FREEZE.value,
                    CfsAccountStatus.INACTIVE.value,
                ],
            ),
        )
        .all()
    )
    if not all(payment_account.id == payment_accounts[0].id for payment_account in payment_accounts):
        raise Exception("Multiple unique payment accounts for cfs_account.")  # pylint: disable=broad-exception-raised
    return payment_accounts[0] if payment_accounts else None


def _validate_account(inv: InvoiceModel, row: dict[str, str]):
    """Validate any mismatch in account number."""
    # This should never happen, just in case
    cfs_account = CfsAccountModel.find_by_id(inv.cfs_account_id)
    if (account_number := _get_row_value(row, Column.CUSTOMER_ACC)) != cfs_account.cfs_account:
        current_app.logger.error(
            "Customer Account received as %s, but expected %s.",
            account_number,
            cfs_account.cfs_account,
        )

        raise Exception("Invalid Account Number")  # pylint: disable=broad-exception-raised


def _publish_payment_event(inv: InvoiceModel):
    """Publish payment message to the queue."""
    status_code = PaymentStatus.COMPLETED.value
    payload = PaymentTransactionService.create_event_payload(invoice=inv, status_code=status_code)
    try:
        published = gcp_queue_publisher.publish_to_queue(
            QueueMessage(
                source=QueueSources.PAY_QUEUE.value,
                message_type=QueueMessageTypes.PAYMENT.value,
                payload=payload,
                topic=get_topic_for_corp_type(inv.corp_type_code),
                corp_type=inv.corp_type_code,
                attributes={
                    "statusCode": status_code,
                    "corpTypeCode": inv.corp_type_code,
                    "paymentMethod": inv.payment_method_code,
                },
            ),
        )
        # Stamp partner_notified_at on the express-checkout link row (no-op otherwise).
        if published:
            PaymentLinkService.stamp_partner_notified(inv.id)
    except Exception as e:  # NOQA pylint: disable=broad-except
        current_app.logger.error(e)
        current_app.logger.warning("Notification to Queue failed for the Payment Event - %s", payload)


def _publish_online_banking_mailer_events(rows: list[dict[str, str]], paid_amount: float):
    """Publish payment message to the mailer queue."""
    # Publish message to the Queue, saying account has been created. Using the event spec.
    pay_account = _get_payment_account(rows[0])  # All rows are for same account.
    # Check for credit, or fully paid or under paid payment
    credit_rows = list(
        filter(
            lambda r: (_get_row_value(r, Column.TARGET_TXN) == TargetTransaction.RECEIPT.value),
            rows,
        ),
    )
    under_pay_rows = list(
        filter(
            lambda r: (_get_row_value(r, Column.TARGET_TXN_STATUS).lower() == Status.PARTIAL.value.lower()),
            rows,
        ),
    )

    credit_amount: float = 0
    if credit_rows:
        message_type = QueueMessageTypes.ONLINE_BANKING_OVER_PAYMENT.value
        for row in credit_rows:
            credit_amount += float(_get_row_value(row, Column.APP_AMOUNT))
    elif under_pay_rows:
        message_type = QueueMessageTypes.ONLINE_BANKING_UNDER_PAYMENT.value
    else:
        message_type = QueueMessageTypes.ONLINE_BANKING_PAYMENT.value

    payload = {
        "accountId": pay_account.auth_account_id,
        "paymentMethod": PaymentMethod.ONLINE_BANKING.value,
        "amount": f"{paid_amount:.2f}",  # pylint: disable = consider-using-f-string
        "creditAmount": f"{credit_amount:.2f}",  # pylint: disable = consider-using-f-string
    }

    try:
        gcp_queue_publisher.publish_to_queue(
            QueueMessage(
                source=QueueSources.PAY_QUEUE.value,
                message_type=message_type,
                payload=payload,
                topic=current_app.config.get("ACCOUNT_MAILER_TOPIC"),
            ),
        )
    except Exception as e:  # NOQA pylint: disable=broad-except
        current_app.logger.error(e)
        current_app.logger.warning(
            "Notification to Queue failed for the Account Mailer %s - %s",
            pay_account.auth_account_id,
            payload,
        )


def _convert_payment_method(cfs_method: str) -> str:
    """Convert CFS type."""
    if cfs_method == SourceTransaction.ONLINE_BANKING.value:
        payment_method = PaymentMethod.ONLINE_BANKING.value
    elif cfs_method == SourceTransaction.PAD.value:
        payment_method = PaymentMethod.PAD.value
    else:
        payment_method = SourceTransaction(cfs_method).value

    return payment_method


def _get_row_value(row: dict[str, str], key: Column) -> str:
    """Return row value from the row dictionary."""
    return row.get(key.value.lower())


def _create_nsf_invoice(
    cfs_account: CfsAccountModel,
    inv_number: str,
    payment_account: PaymentAccountModel,
    reason_description: str,
) -> InvoiceModel:
    """Create Invoice, line item and invoice referwnce records."""
    fee_schedule: FeeScheduleModel = FeeScheduleModel.find_by_filing_type_and_corp_type(
        corp_type_code="BCR",
        filing_type_code="NSF",
    )
    invoice = InvoiceModel(
        bcol_account=payment_account.bcol_account,
        payment_account_id=payment_account.id,
        cfs_account_id=cfs_account.id,
        invoice_status_code=InvoiceStatus.CREATED.value,
        total=fee_schedule.fee.amount,
        service_fees=0,
        paid=0,
        payment_method_code=PaymentMethod.CC.value,
        corp_type_code="BCR",
        created_on=datetime.now(),
        created_by="SYSTEM",
    )
    # Committed by the caller.
    invoice = invoice.flush()

    NonSufficientFundsModel(
        invoice_id=invoice.id,
        invoice_number=inv_number,
        cfs_account=cfs_account.cfs_account,
        description=reason_description,
    ).flush()

    distribution: DistributionCodeModel = DistributionCodeModel.find_by_active_for_fee_schedule(
        fee_schedule.fee_schedule_id,
    )

    line_item = PaymentLineItemModel(
        invoice_id=invoice.id,
        total=invoice.total,
        fee_schedule_id=fee_schedule.fee_schedule_id,
        description=fee_schedule.filing_type.description,
        filing_fees=invoice.total,
        priority_fees=0,
        pst=0,
        future_effective_fees=0,
        line_item_status_code=LineItemStatus.ACTIVE.value,
        service_fees=0,
        fee_distribution_id=distribution.distribution_code_id if distribution else 1,
    )
    line_item.flush()

    inv_ref: InvoiceReferenceModel = InvoiceReferenceModel(
        invoice_id=invoice.id,
        invoice_number=inv_number,
        reference_number=InvoiceReferenceModel.find_any_active_reference_by_invoice_number(
            invoice_number=inv_number,
        ).reference_number,
        status_code=InvoiceReferenceStatus.ACTIVE.value,
    )
    inv_ref.flush()

    return invoice


def _get_settlement_type(payment_lines) -> str:
    """Exclude ONAC, ADJS, PAYR, ONAP and return the record type."""
    settlement_type: str = None
    for row in payment_lines:
        if _get_row_value(row, Column.RECORD_TYPE) in (
            RecordType.BOLP.value,
            RecordType.EFTP.value,
            RecordType.PAD.value,
            RecordType.PADR.value,
            RecordType.PAYR.value,
        ):
            settlement_type = _get_row_value(row, Column.RECORD_TYPE)
            break
    return settlement_type


def _create_cas_settlement(file_name: str) -> CasSettlementModel:
    """Create a CAS settlement entry."""
    cas_settlement = CasSettlementModel()
    cas_settlement.file_name = file_name
    cas_settlement.received_on = datetime.now()
    cas_settlement.save()
    return cas_settlement
