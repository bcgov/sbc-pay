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

"""Tests to assure the Payment Account Service.

Test-Suite to ensure that the Payment Account Service is working as expected.
"""

from datetime import UTC, datetime, timedelta

import pytest

from pay_api.exceptions import BusinessException
from pay_api.models import CfsAccount as CfsAccountModel
from pay_api.models import PaymentAccount as PaymentAccountModel
from pay_api.models import StatementRecipients as StatementRecipientModel
from pay_api.models import StatementSettings as StatementSettingsModel
from pay_api.services.pad_service import PadService
from pay_api.services.payment_account import PaymentAccount as PaymentAccountService
from pay_api.utils.enums import CfsAccountStatus, InvoiceStatus, PaymentMethod, Scope, StatementFrequency
from pay_api.utils.errors import Error
from pay_api.utils.util import get_outstanding_txns_from_date
from tests.utilities.base_test import (
    factory_invoice,
    factory_payment_account,
    factory_premium_payment_account,
    get_auth_basic_user,
    get_auth_premium_user,
    get_basic_account_payload,
    get_eft_enable_account_payload,
    get_linked_pad_account_payload,
    get_premium_account_payload,
    get_unlinked_pad_account_payload,
)


def test_account_saved_from_new(session):
    """Assert that the payment is saved to the table."""
    payment_account = factory_payment_account()
    payment_account.save()

    pa = PaymentAccountService.find_account(get_auth_basic_user())

    assert pa is not None
    assert pa.id is not None


def test_direct_pay_account_saved_from_new(session):
    """Assert that the payment is saved to the table."""
    payment_account = factory_payment_account(payment_method_code=PaymentMethod.DIRECT_PAY.value)
    payment_account.save()

    pa = PaymentAccountService.find_account(get_auth_basic_user())

    assert pa is not None
    assert pa.id is not None


def test_premium_account_saved_from_new(session):
    """Assert that the payment is saved to the table."""
    payment_account = factory_premium_payment_account()
    payment_account.save()

    pa = PaymentAccountService.find_account(get_auth_premium_user())

    assert pa is not None
    assert pa.id is not None


def test_create_pad_account(session):
    """Assert that pad account details are created."""
    pad_account = PaymentAccountService.create(get_unlinked_pad_account_payload())
    assert pad_account.bank_number == get_unlinked_pad_account_payload().get("paymentInfo").get("bankInstitutionNumber")
    assert pad_account.bank_account_number == get_unlinked_pad_account_payload().get("paymentInfo").get(
        "bankAccountNumber"
    )
    assert pad_account.bank_branch_number == get_unlinked_pad_account_payload().get("paymentInfo").get(
        "bankTransitNumber"
    )
    assert pad_account.payment_method == PaymentMethod.PAD.value
    assert pad_account.cfs_account_id
    assert pad_account.cfs_account is None
    assert pad_account.cfs_party is None
    assert pad_account.cfs_site is None


def test_create_pad_account_but_eft_is_active(session, admin_users_mock):
    """Assert updating PAD to EFT works."""
    # Create a EFT Account first
    eft_account = PaymentAccountService.create(get_eft_enable_account_payload(payment_method=PaymentMethod.EFT.value))
    # Account should default to EFT because it was the original method and there is a waiting period for pad.
    eft_account = PaymentAccountService.update(eft_account.auth_account_id, get_unlinked_pad_account_payload())
    assert eft_account.payment_method == PaymentMethod.EFT.value
    assert eft_account.cfs_account_id


def test_create_pad_account_to_drawdown(session):
    """Assert updating PAD to DRAWDOWN works."""
    # Create a PAD Account first
    pad_account = PaymentAccountService.create(get_unlinked_pad_account_payload())
    # Update this payment account with drawdown and assert payment method
    bcol_account = PaymentAccountService.update(pad_account.auth_account_id, get_premium_account_payload())
    assert bcol_account.auth_account_id == bcol_account.auth_account_id
    assert bcol_account.payment_method == PaymentMethod.DRAWDOWN.value


def test_create_bcol_account_to_pad(session):
    """Assert that update from BCOL to PAD works."""
    # Create a DRAWDOWN Account first
    bcol_account = PaymentAccountService.create(get_premium_account_payload())
    # Update to PAD - Keep the pad activation_date in the past.
    PaymentAccountModel.find_by_id(bcol_account.id).pad_activation_date = datetime.now(tz=UTC) - timedelta(days=1)
    pad_account = PaymentAccountService.update(bcol_account.auth_account_id, get_unlinked_pad_account_payload())

    assert bcol_account.auth_account_id == bcol_account.auth_account_id
    assert pad_account.payment_method == PaymentMethod.PAD.value
    assert pad_account.cfs_account_id
    assert pad_account.cfs_account is None
    assert pad_account.cfs_party is None
    assert pad_account.cfs_site is None

    # Reset activation date.
    PaymentAccountModel.find_by_id(bcol_account.id).pad_activation_date = datetime.now(tz=UTC) + timedelta(days=1)
    # back to BCOL
    pad_account = PaymentAccountService.update(bcol_account.auth_account_id, get_premium_account_payload())
    assert pad_account.payment_method == PaymentMethod.DRAWDOWN.value
    # back to PAD, should not return PAD, should return DRAWDOWN, due to activation date.
    pad_account = PaymentAccountService.update(bcol_account.auth_account_id, get_unlinked_pad_account_payload())
    assert pad_account.payment_method == PaymentMethod.DRAWDOWN.value
    # This information wont show in the service, but will show on the get with asdict.
    assert not pad_account.cfs_account_id


def test_create_pad_to_bcol_to_pad(session):
    """Assert that update from BCOL to PAD works."""
    # Create a PAD Account first
    auth_account_id = "123"
    pad_account_1 = PaymentAccountService.create(
        get_unlinked_pad_account_payload(account_id=auth_account_id, bank_number="009")
    )
    assert pad_account_1.bank_number == "009"

    # Update this payment account with drawdown and assert payment method
    bcol_account = PaymentAccountService.update(
        pad_account_1.auth_account_id,
        get_premium_account_payload(account_id=auth_account_id),
    )
    assert bcol_account.auth_account_id == bcol_account.auth_account_id
    assert bcol_account.payment_method == PaymentMethod.DRAWDOWN.value

    # Make sure our activation date is past and update to PAD again.
    PaymentAccountModel.find_by_id(bcol_account.id).pad_activation_date = datetime.now(tz=UTC) - timedelta(days=1)
    pad_account_2 = PaymentAccountService.update(
        pad_account_1.auth_account_id,
        get_unlinked_pad_account_payload(account_id=auth_account_id, bank_number="010"),
    )
    assert pad_account_2.bank_number == "010"
    assert pad_account_2.payment_method == PaymentMethod.PAD.value
    assert pad_account_2.cfs_account_id != pad_account_1.cfs_account_id


def test_create_online_banking_account(session):
    """Assert that create online banking account works."""
    online_banking_account = PaymentAccountService.create(
        get_basic_account_payload(payment_method=PaymentMethod.ONLINE_BANKING.value)
    )
    assert online_banking_account.payment_method == PaymentMethod.ONLINE_BANKING.value
    assert online_banking_account.cfs_account_id
    assert online_banking_account.cfs_account is None
    assert online_banking_account.cfs_party is None
    assert online_banking_account.cfs_site is None
    assert online_banking_account.bank_number is None
    assert online_banking_account.pad_tos_accepted_date is None


def test_create_online_credit_account(session):
    """Assert that create credit card account works."""
    credit_account = PaymentAccountService.create(get_basic_account_payload())
    assert credit_account.payment_method == PaymentMethod.DIRECT_PAY.value
    assert credit_account.cfs_account_id is None


def test_update_credit_to_online_banking(session):
    """Assert that update from credit card to online banking works."""
    credit_account = PaymentAccountService.create(get_basic_account_payload())
    online_banking_account = PaymentAccountService.update(
        credit_account.auth_account_id,
        get_basic_account_payload(payment_method=PaymentMethod.ONLINE_BANKING.value),
    )
    assert online_banking_account.payment_method == PaymentMethod.ONLINE_BANKING.value
    assert online_banking_account.cfs_account_id
    assert online_banking_account.cfs_account is None
    assert online_banking_account.cfs_party is None
    assert online_banking_account.cfs_site is None
    assert online_banking_account.bank_number is None


def test_update_online_banking_to_credit(session):
    """Assert that update from online banking to credit card works."""
    online_banking_account = PaymentAccountService.create(
        get_basic_account_payload(payment_method=PaymentMethod.ONLINE_BANKING.value)
    )
    credit_account = PaymentAccountService.update(online_banking_account.auth_account_id, get_basic_account_payload())
    assert credit_account.payment_method == PaymentMethod.DIRECT_PAY.value


@pytest.mark.parametrize(
    "payload",
    [
        get_basic_account_payload(payment_method=PaymentMethod.ONLINE_BANKING.value),
        get_basic_account_payload(),
        get_premium_account_payload(),
        get_linked_pad_account_payload(),
        get_unlinked_pad_account_payload(),
    ],
)
def test_delete_account(session, payload):
    """Assert that delete payment account works."""
    pay_account: PaymentAccountService = PaymentAccountService.create(payload)
    PaymentAccountService.delete_account(payload.get("accountId"))

    # Try to find the account by id.
    pay_account = PaymentAccountService.find_by_id(pay_account.id)
    for cfs_account in CfsAccountModel.find_by_account_id(pay_account.id):
        assert cfs_account.status == CfsAccountStatus.INACTIVE.value if cfs_account else True


def test_delete_account_failures(session):
    """Assert that delete payment account works."""
    # Create a PAD Account.
    # Add credit and assert account cannot be deleted.
    # Remove the credit.
    # Add a PAD transaction for within N days and mark as PAID.
    # Assert account cannot be deleted.
    # Mark the account as NSF and assert account cannot be deleted.
    payload = get_linked_pad_account_payload()
    pay_account: PaymentAccountService = PaymentAccountService.create(payload)
    pay_account.ob_credit = 100
    pay_account.pad_credit = 0

    with pytest.raises(BusinessException) as excinfo:
        PaymentAccountService.delete_account(payload.get("accountId"))

    assert excinfo.value.code == Error.OUTSTANDING_CREDIT.code

    pay_account.ob_credit = 0
    pay_account.pad_credit = 100
    pay_account.save()

    with pytest.raises(BusinessException) as excinfo:
        PaymentAccountService.delete_account(payload.get("accountId"))

    assert excinfo.value.code == Error.OUTSTANDING_CREDIT.code

    # Now mark the credit as zero and mark teh CFS account status as FREEZE.
    pay_account.ob_credit = 0
    pay_account.pad_credit = 0
    pay_account.save()

    cfs_account = CfsAccountModel.find_effective_by_payment_method(pay_account.id, PaymentMethod.PAD.value)
    cfs_account.status = CfsAccountStatus.FREEZE.value
    cfs_account.save()

    with pytest.raises(BusinessException) as excinfo:
        PaymentAccountService.delete_account(payload.get("accountId"))

    assert excinfo.value.code == Error.FROZEN_ACCOUNT.code

    # Now mark the status ACTIVE and create transactions within configured time.
    cfs_account = CfsAccountModel.find_effective_by_payment_method(pay_account.id, PaymentMethod.PAD.value)
    cfs_account.status = CfsAccountStatus.ACTIVE.value
    cfs_account.save()

    created_on: datetime = get_outstanding_txns_from_date() + timedelta(minutes=1)
    factory_invoice(
        pay_account,
        payment_method_code=PaymentMethod.PAD.value,
        created_on=created_on,
        status_code=InvoiceStatus.PAID.value,
    ).save()

    with pytest.raises(BusinessException) as excinfo:
        PaymentAccountService.delete_account(payload.get("accountId"))

    assert excinfo.value.code == Error.TRANSACTIONS_IN_PROGRESS.code


@pytest.mark.parametrize("payload", [get_eft_enable_account_payload()])
def test_patch_account(session, payload):
    """Assert that patch payment account works."""
    pay_account: PaymentAccountService = PaymentAccountService.create(payload)
    PaymentAccountService.enable_eft(payload.get("accountId"))

    # Try to find the account by id.
    pay_account = PaymentAccountService.find_by_id(pay_account.id)
    assert pay_account.eft_enable is True


def test_eft_payment_method_settings(session, client, jwt, app, admin_users_mock):
    """Assert EFT payment method statement settings are applied."""
    # Validate on account create with EFT payment method that statement settings are automatically set to MONTHLY
    payment_account: PaymentAccountService = PaymentAccountService.create(
        get_premium_account_payload(payment_method=PaymentMethod.EFT.value)
    )

    assert payment_account is not None
    assert payment_account.payment_method == PaymentMethod.EFT.value

    statement_settings: StatementSettingsModel = StatementSettingsModel.find_active_settings(
        str(payment_account.auth_account_id), datetime.now(tz=UTC)
    )

    assert statement_settings is not None
    assert statement_settings.frequency == StatementFrequency.MONTHLY.value

    # Validate statement notifications enabled and recipients set up
    statement_recipients: list[StatementRecipientModel] = StatementRecipientModel.find_all_recipients(
        payment_account.auth_account_id
    )

    assert statement_recipients
    assert len(statement_recipients) == 1

    # Validate on account update to EFT payment method that statement settings are automatically set to MONTHLY
    payment_account_2: PaymentAccountService = PaymentAccountService.create(
        get_premium_account_payload(
            account_id=payment_account.id + 1,
            payment_method=PaymentMethod.ONLINE_BANKING.value,
        )
    )

    assert payment_account_2 is not None
    assert payment_account_2.payment_method == PaymentMethod.ONLINE_BANKING.value

    payment_account_2 = PaymentAccountService.update(
        payment_account_2.auth_account_id,
        get_eft_enable_account_payload(
            payment_method=PaymentMethod.EFT.value,
            account_id=payment_account_2.auth_account_id,
        ),
    )

    assert payment_account_2 is not None
    assert payment_account_2.payment_method == PaymentMethod.EFT.value

    statement_settings: StatementSettingsModel = StatementSettingsModel.find_latest_settings(
        str(payment_account_2.auth_account_id)
    )

    assert statement_settings is not None
    assert statement_settings.frequency == StatementFrequency.MONTHLY.value


def test_payment_account_service_with_cfs_account(session):
    """Small test to make sure CFS details are working correctly."""
    payment_account = PaymentAccountModel()
    payment_account.flush()

    cfs_account = "123"
    cfs_party = "456"
    cfs_site = "789"
    bank_number = "001"
    bank_branch_number = "002"
    bank_account_number = "003"
    CfsAccountModel(
        account_id=payment_account.id,
        cfs_account=cfs_account,
        cfs_party=cfs_party,
        cfs_site=cfs_site,
        bank_number=bank_number,
        bank_branch_number=bank_branch_number,
        bank_account_number=bank_account_number,
        status=CfsAccountStatus.PENDING.value,
    ).flush()

    payment_account_service = PaymentAccountService.find_by_id(payment_account.id)
    assert payment_account_service.cfs_account == cfs_account
    assert payment_account_service.cfs_party == cfs_party
    assert payment_account_service.cfs_site == cfs_site
    assert payment_account_service.bank_number == bank_number
    assert payment_account_service.bank_branch_number == bank_branch_number
    assert payment_account_service.bank_account_number == bank_account_number


def test_update_pad_bank_info_raises_when_cfs_setup_pending(session):
    """Assert that updating PAD bank details while CFS account is still being set up raises BusinessException."""
    pad_account = PaymentAccountService.create(get_unlinked_pad_account_payload())
    cfs_account = CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.PAD.value)

    assert cfs_account.status == CfsAccountStatus.PENDING.value
    assert cfs_account.cfs_party is None

    new_payment_info = {
        "bankInstitutionNumber": "002",
        "bankTransitNumber": "11111",
        "bankAccountNumber": "9999999999",
    }

    with pytest.raises(BusinessException) as exc_info:
        PadService().update_account(name="Test", cfs_account=cfs_account, payment_info=new_payment_info)

    assert exc_info.value.code == Error.CFS_ACCOUNT_SETUP_IN_PROGRESS.code


def test_update_pad_bank_info_no_error_when_bank_unchanged(session):
    """Assert that no error is raised when bank details are unchanged even if CFS setup is pending."""
    pad_account = PaymentAccountService.create(get_unlinked_pad_account_payload())
    cfs_account = CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.PAD.value)

    assert cfs_account.status == CfsAccountStatus.PENDING.value
    assert cfs_account.cfs_party is None

    same_payment_info = {
        "bankInstitutionNumber": cfs_account.bank_number,
        "bankTransitNumber": cfs_account.bank_branch_number,
        "bankAccountNumber": cfs_account.bank_account_number,
    }

    PadService().update_account(name="Test", cfs_account=cfs_account, payment_info=same_payment_info)


def test_update_pad_bank_info_in_sandbox_without_cfs_ids(session, app):
    """Assert that sandbox PAD accounts with no CFS IDs can update bank details."""
    original_env = app.config.get("ENVIRONMENT_NAME")
    app.config["ENVIRONMENT_NAME"] = "sandbox"
    try:
        pad_account = PaymentAccountService.create(get_unlinked_pad_account_payload())
        cfs_account = CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.PAD.value)

        assert cfs_account.status == CfsAccountStatus.ACTIVE.value
        assert cfs_account.cfs_party is None

        new_payment_info = {
            "bankInstitutionNumber": "002",
            "bankTransitNumber": "11111",
            "bankAccountNumber": "9999999999",
        }
        PadService().update_account(name="Test", cfs_account=cfs_account, payment_info=new_payment_info)

        assert cfs_account.status == CfsAccountStatus.INACTIVE.value
        updated = CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.PAD.value)
        assert updated.id != cfs_account.id
        assert updated.status == CfsAccountStatus.ACTIVE.value
        assert updated.bank_number == "002"
        assert updated.bank_branch_number == "11111"
        assert updated.bank_account_number == "9999999999"
        assert updated.payment_instrument_number == "1"
    finally:
        app.config["ENVIRONMENT_NAME"] = original_env


def test_update_pad_without_bank_info_in_sandbox_is_noop(session, app):
    """Assert a sandbox PAD update without bank details keeps the current record."""
    original_env = app.config.get("ENVIRONMENT_NAME")
    app.config["ENVIRONMENT_NAME"] = "sandbox"
    try:
        pad_account = PaymentAccountService.create(get_unlinked_pad_account_payload())
        cfs_account = CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.PAD.value)

        PadService().update_account(name="Test", cfs_account=cfs_account, payment_info={"methodOfPayment": "PAD"})

        assert cfs_account.status == CfsAccountStatus.ACTIVE.value
        effective = CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.PAD.value)
        assert effective.id == cfs_account.id
    finally:
        app.config["ENVIRONMENT_NAME"] = original_env


def get_ob_scope_update_payload(account_id: int = 90001):
    """Return a payload for switching to OB via `scope=cfs_account`."""
    return {
        "accountId": account_id,
        "accountName": "Test Account",
        "paymentInfo": {"methodOfPayment": PaymentMethod.ONLINE_BANKING.value, "billable": True},
        "contactInfo": {
            "addressLine1": "1000 Douglas Street",
            "city": "Victoria",
            "province": "BC",
            "postalCode": "V8V1V1",
            "country": "CA",
        },
    }


def test_update_with_scope_cfs_account_preserves_default_payment_method(session):
    """Assert scope=cfs_account leaves the account default untouched but surfaces the OB CFS."""
    pad_account = PaymentAccountService.create(get_linked_pad_account_payload(account_id=90001))
    updated = PaymentAccountService.update(
        pad_account.auth_account_id,
        get_ob_scope_update_payload(account_id=90001),
        Scope.CFS_ACCOUNT,
    )
    assert updated.payment_method == PaymentMethod.PAD.value

    # Response reflects the freshly-provisioned OB CFS, not the PAD default.
    ob_cfs = CfsAccountModel.find_effective_by_payment_method(updated.id, PaymentMethod.ONLINE_BANKING.value)
    assert ob_cfs is not None
    assert updated.cfs_account_id == ob_cfs.id
    assert updated.cfs_account_status == ob_cfs.status
    assert updated._cfs_payment_method_override == PaymentMethod.ONLINE_BANKING.value  # pylint:disable=protected-access


def test_update_with_scope_cfs_account_creates_ob_cfs_account(session):
    """Assert that scope=cfs_account creates an OB CfsAccount linked to the payment account."""
    pad_account = PaymentAccountService.create(get_linked_pad_account_payload(account_id=90002))
    assert CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.ONLINE_BANKING.value) is None

    updated = PaymentAccountService.update(
        pad_account.auth_account_id,
        get_ob_scope_update_payload(account_id=90002),
        Scope.CFS_ACCOUNT,
    )

    ob_cfs = CfsAccountModel.find_effective_by_payment_method(pad_account.id, PaymentMethod.ONLINE_BANKING.value)
    assert ob_cfs is not None
    assert ob_cfs.payment_method == PaymentMethod.ONLINE_BANKING.value
    # Returned service points at the same OB CFS row.
    assert updated.cfs_account_id == ob_cfs.id
    assert updated.cfs_account_status == ob_cfs.status


def test_update_without_scope_still_stamps_default_payment_method(session):
    """Assert that update without scope still switches the account's default payment_method (regression)."""
    cc_account = PaymentAccountService.create(get_basic_account_payload())
    updated = PaymentAccountService.update(
        cc_account.auth_account_id,
        get_ob_scope_update_payload(account_id=cc_account.auth_account_id),
    )
    assert updated.payment_method == PaymentMethod.ONLINE_BANKING.value
