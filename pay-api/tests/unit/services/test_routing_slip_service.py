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

"""Tests to assure the Routing slip Service.

Test-Suite to ensure that the Routing slip Service is working as expected.
"""

from datetime import UTC, datetime

import pytest

from pay_api.models import CfsAccount as CfsAccountModel
from pay_api.services.fas.routing_slip import RoutingSlip as RoutingSlip_service
from pay_api.utils.constants import DT_SHORT_FORMAT
from pay_api.utils.dataclasses import RoutingSlipSearch
from pay_api.utils.enums import CfsAccountStatus, PaymentMethod, RoutingSlipStatus
from tests.utilities.base_test import factory_payment_account, factory_routing_slip


def test_get_links(session):
    """Assert routing slip functionalities comprehensively."""
    payment_account = factory_payment_account()
    payment_account.save()
    child_rs = factory_routing_slip(payment_account_id=payment_account.id, total=10, remaining_amount=5)
    child_rs.save()

    parent_payment_account2 = factory_payment_account()
    parent_payment_account2.save()
    parent_rs = factory_routing_slip(payment_account_id=parent_payment_account2.id, total=100, remaining_amount=50)
    parent_rs.save()

    links = RoutingSlip_service.get_links(child_rs.number)
    assert not links.get("parent", None)
    assert len(links.get("children")) == 0

    # link now

    child = RoutingSlip_service.do_link(child_rs.number, parent_rs.number)
    assert child.get("status") == RoutingSlipStatus.LINKED.value
    assert child.get("total") == child_rs.total
    assert child.get("remaining_amount") == 0

    # do a search for parent
    results = RoutingSlip_service.search(
        RoutingSlipSearch(search_filter={"routingSlipNumber": parent_rs.number}, page=1, limit=1)
    )
    parent_rs_from_search = results.get("items")[0]
    assert parent_rs_from_search.get("remaining_amount") == child_rs.remaining_amount + parent_rs.remaining_amount
    assert parent_rs_from_search.get("total") == parent_rs.total


def test_create_routing_slip(session, staff_user_mock):
    """Create a routing slip."""
    routing_slip_payload: dict[str, any] = {
        "number": "206380834",
        "routingSlipDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
        "paymentAccount": {"accountName": "TEST"},
        "payments": [
            {
                "paymentMethod": PaymentMethod.CHEQUE.value,
                "paymentDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
                "chequeReceiptNumber": "123",
                "paidAmount": 100,
            }
        ],
        "contactName": "John Doe",
        "mailingAddress": {
            "street": "123 Main St",
            "city": "Victoria",
            "region": "BC",
            "postalCode": "V8V 3V3",
            "country": "CA",
        },
    }

    rs = RoutingSlip_service.create(routing_slip_payload)
    assert rs
    cfs_account_model: CfsAccountModel = CfsAccountModel.find_effective_by_payment_method(
        rs.get("payment_account").get("id"), PaymentMethod.INTERNAL.value
    )
    assert cfs_account_model.status == CfsAccountStatus.PENDING.value


def test_create_routing_slip_usd_one_of_payments(session, staff_user_mock):
    """Create a routing slip."""
    routing_slip_payload: dict[str, any] = {
        "number": "206380834",
        "routingSlipDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
        "paymentAccount": {"accountName": "TEST"},
        "payments": [
            {
                "paymentMethod": PaymentMethod.CHEQUE.value,
                "paymentDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
                "chequeReceiptNumber": "123",
                "paidAmount": 100,
            },
            {
                "paymentMethod": PaymentMethod.CHEQUE.value,
                "paymentDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
                "chequeReceiptNumber": "123",
                "paidAmount": 100,
                "paidUsdAmount": 80,
            },
        ],
        "contactName": "John Doe",
        "mailingAddress": {
            "street": "123 Main St",
            "city": "Victoria",
            "region": "BC",
            "postalCode": "V8V 3V3",
            "country": "CA",
        },
    }

    rs = RoutingSlip_service.create(routing_slip_payload)
    assert rs
    assert rs.get("total_usd") == 80
    cfs_account_model: CfsAccountModel = CfsAccountModel.find_effective_by_payment_method(
        rs.get("payment_account").get("id"), PaymentMethod.INTERNAL.value
    )
    assert cfs_account_model.status == CfsAccountStatus.PENDING.value


def test_create_routing_slip_usd_both_payments(session, staff_user_mock):
    """Create a routing slip."""
    routing_slip_payload: dict[str, any] = {
        "number": "206380834",
        "routingSlipDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
        "paymentAccount": {"accountName": "TEST"},
        "payments": [
            {
                "paymentMethod": PaymentMethod.CHEQUE.value,
                "paymentDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
                "chequeReceiptNumber": "123",
                "paidAmount": 120,
                "paidUsdAmount": 100,
            },
            {
                "paymentMethod": PaymentMethod.CHEQUE.value,
                "paymentDate": datetime.now(tz=UTC).strftime(DT_SHORT_FORMAT),
                "chequeReceiptNumber": "123",
                "paidAmount": 100,
                "paidUsdAmount": 80,
            },
        ],
        "contactName": "John Doe",
        "mailingAddress": {
            "street": "123 Main St",
            "city": "Victoria",
            "region": "BC",
            "postalCode": "V8V 3V3",
            "country": "CA",
        },
    }

    rs = RoutingSlip_service.create(routing_slip_payload)
    assert rs
    assert rs.get("total_usd") == 180
    cfs_account_model: CfsAccountModel = CfsAccountModel.find_effective_by_payment_method(
        rs.get("payment_account").get("id"), PaymentMethod.INTERNAL.value
    )
    assert cfs_account_model.status == CfsAccountStatus.PENDING.value


@pytest.mark.parametrize(
    "test_name, search_filter, updated_on, included",
    [
        # routing_slip_date=2025-01-05, created_on=2025-01-15, updated_on is set by parameter input (can be None)
        (
            "default_target_matches_routing_slip_date",
            {"dateFilter": {"startDate": "2025-01-04", "endDate": "2025-01-06"}},
            None,
            True,
        ),
        (
            "default_target_ignores_created_on",
            {"dateFilter": {"startDate": "2025-01-14", "endDate": "2025-01-16"}},
            None,
            False,
        ),
        (
            "target_created_on_matches_created_on",
            {"dateFilter": {"startDate": "2025-01-14", "endDate": "2025-01-16", "target": "created_on"}},
            None,
            True,
        ),
        (
            "target_created_on_ignores_routing_slip_date",
            {"dateFilter": {"startDate": "2025-01-04", "endDate": "2025-01-06", "target": "created_on"}},
            None,
            False,
        ),
        (
            "last_updated_matches_updated_on",
            {"lastUpdatedDateFilter": {"startDate": "2025-01-24", "endDate": "2025-01-26"}},
            datetime(2025, 1, 25, 20),
            True,
        ),
        (
            "last_updated_ignores_created_on",
            {"lastUpdatedDateFilter": {"startDate": "2025-01-14", "endDate": "2025-01-16"}},
            datetime(2025, 1, 25, 20),
            False,
        ),
        (
            "last_updated_excludes_never_updated",
            {"lastUpdatedDateFilter": {"startDate": "2025-01-24", "endDate": "2025-01-26"}},
            None,
            False,
        ),
    ],
)
def test_generate_search_query_date_filters(session, test_name, search_filter, updated_on, included):
    """Assert _generate_search_query filters on the right date column for each date filter."""
    payment_account = factory_payment_account()
    payment_account.save()
    rs = factory_routing_slip(payment_account_id=payment_account.id, total=100, routing_slip_date=datetime(2025, 1, 5))
    rs.created_on = datetime(2025, 1, 15, 20)
    rs.updated_on = updated_on
    rs.save()

    routing_slips = RoutingSlip_service._generate_search_query(
        RoutingSlipSearch(search_filter=search_filter, page=1, limit=10)
    ).all()

    assert [routing_slip.number for routing_slip in routing_slips] == ([rs.number] if included else [])
