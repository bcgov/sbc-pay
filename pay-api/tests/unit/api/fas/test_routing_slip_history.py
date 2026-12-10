# Copyright © 2026 Province of British Columbia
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

"""Tests for the routing slip history (events) endpoint."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from pay_api.models import Comment as CommentModel
from pay_api.models import RoutingSlip as RoutingSlipModel
from pay_api.models import RoutingSlipHistory as RoutingSlipHistoryModel
from pay_api.services.fas.routing_slip_history import RoutingSlipHistory as RoutingSlipHistoryService
from pay_api.utils.enums import (
    ChequeRefundStatus,
    PatchActions,
    Role,
    RoutingSlipHistoryEvent,
    RoutingSlipStatus,
)
from tests.utilities.base_test import get_claims, get_routing_slip_request, token_header


def _headers(jwt):
    token = jwt.create_jwt(
        get_claims(
            roles=[
                Role.FAS_CREATE.value,
                Role.FAS_EDIT.value,
                Role.FAS_VIEW.value,
                Role.FAS_LINK.value,
                Role.FAS_REFUND.value,
            ]
        ),
        token_header,
    )
    return {"Authorization": f"Bearer {token}", "content-type": "application/json"}


def _create_routing_slip(client, headers, number=None):
    rv = client.post(
        "/api/v1/fas/routing-slips",
        data=json.dumps(get_routing_slip_request(number=number) if number else get_routing_slip_request()),
        headers=headers,
    )
    assert rv.status_code == 201
    return rv.json


def _history(client, headers, rs_number):
    rv = client.get(f"/api/v1/fas/routing-slips/{rs_number}/history", headers=headers)
    assert rv.status_code == 200
    return rv.json["items"]


def test_history_records_creation(session, client, jwt):
    """A new routing slip gets a CREATED row with its total and balance."""
    headers = _headers(jwt)
    routing_slip = _create_routing_slip(client, headers)

    items = _history(client, headers, routing_slip["number"])

    assert len(items) == 1
    assert items[0]["eventType"] == RoutingSlipHistoryEvent.CREATED.value
    assert items[0]["toStatus"] == routing_slip["status"]
    assert float(items[0]["amount"]) == float(routing_slip["total"])
    assert float(items[0]["balance"]) == float(routing_slip["remainingAmount"])
    assert items[0]["createdBy"]
    assert items[0]["daysInStatus"] == 0


def test_history_records_status_change(session, client, jwt):
    """Changing the status to NSF is recorded with who did it, the old and new status, and the balance moved."""
    headers = _headers(jwt)
    routing_slip = _create_routing_slip(client, headers)
    rs_number = routing_slip["number"]

    rv = client.patch(
        f"/api/v1/fas/routing-slips/{rs_number}?action={PatchActions.UPDATE_STATUS.value}",
        data=json.dumps({"status": RoutingSlipStatus.NSF.value}),
        headers=headers,
    )
    assert rv.status_code == 200

    items = _history(client, headers, rs_number)

    assert [item["eventType"] for item in items] == [
        RoutingSlipHistoryEvent.STATUS_CHANGE.value,
        RoutingSlipHistoryEvent.CREATED.value,
    ]
    nsf = items[0]
    assert nsf["fromStatus"] == routing_slip["status"]
    assert nsf["toStatus"] == RoutingSlipStatus.NSF.value
    assert float(nsf["amount"]) == -float(routing_slip["total"])
    assert float(nsf["balance"]) == float(rv.json["remainingAmount"])
    assert nsf["createdBy"]


def test_history_records_refund_status_change(session, client, jwt):
    """A cheque status change (e.g. undeliverable) is recorded as a refund status change."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    rv = client.patch(
        f"/api/v1/fas/routing-slips/{rs_number}?action={PatchActions.UPDATE_REFUND_STATUS.value}",
        data=json.dumps({"refund_status": ChequeRefundStatus.CHEQUE_UNDELIVERABLE.value}),
        headers=headers,
    )
    assert rv.status_code == 200

    latest = _history(client, headers, rs_number)[0]
    assert latest["eventType"] == RoutingSlipHistoryEvent.REFUND_STATUS_CHANGE.value
    assert latest["fromStatus"] is None
    assert latest["toStatus"] == ChequeRefundStatus.CHEQUE_UNDELIVERABLE.value
    assert latest["daysInStatus"] is None


def test_history_records_refund_request(session, client, jwt):
    """Requesting a refund is a status change showing the amount to be refunded."""
    headers = _headers(jwt)
    routing_slip = _create_routing_slip(client, headers)
    rs_number = routing_slip["number"]

    rv = client.post(
        f"/api/v1/fas/routing-slips/{rs_number}/refunds",
        data=json.dumps({"status": RoutingSlipStatus.REFUND_REQUESTED.value, "reason": "test"}),
        headers=headers,
    )
    assert rv.status_code == 202

    latest = _history(client, headers, rs_number)[0]
    assert latest["eventType"] == RoutingSlipHistoryEvent.STATUS_CHANGE.value
    assert latest["toStatus"] == RoutingSlipStatus.REFUND_REQUESTED.value
    assert float(latest["amount"]) == -float(routing_slip["remainingAmount"])


def test_history_records_comment(session, client, jwt):
    """Staff comments are part of the history."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    rv = client.post(
        f"/api/v1/fas/routing-slips/{rs_number}/comments",
        data=json.dumps({"comment": "Called the client"}),
        headers=headers,
    )
    assert rv.status_code == 201

    latest = _history(client, headers, rs_number)[0]
    assert latest["eventType"] == RoutingSlipHistoryEvent.COMMENT.value
    assert latest["comment"] == "Called the client"


def test_history_records_link(session, client, jwt):
    """Linking moves the balance to the parent; both slips show the amount moved."""
    headers = _headers(jwt)
    child = _create_routing_slip(client, headers, number="206380834")
    parent = _create_routing_slip(client, headers, number="206380867")

    rv = client.post(
        "/api/v1/fas/routing-slips/links",
        data=json.dumps({"childRoutingSlipNumber": child["number"], "parentRoutingSlipNumber": parent["number"]}),
        headers=headers,
    )
    assert rv.status_code == 200

    child_items = _history(client, headers, child["number"])
    link = next(item for item in child_items if item["eventType"] == RoutingSlipHistoryEvent.LINKED.value)
    assert float(link["amount"]) == -float(child["remainingAmount"])
    assert float(link["balance"]) == 0
    # The money moved is shown once, on the link row, not again on the status change to LINKED
    status_change = next(item for item in child_items if item["toStatus"] == RoutingSlipStatus.LINKED.value)
    assert status_change["amount"] is None

    parent_link = _history(client, headers, parent["number"])[0]
    assert parent_link["eventType"] == RoutingSlipHistoryEvent.LINKED.value
    assert float(parent_link["amount"]) == float(child["remainingAmount"])


def test_history_unchanged_status_not_recorded(session, client, jwt):
    """Saving a routing slip without changing its status adds no history row."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    routing_slip.status = routing_slip.status
    routing_slip.contact_name = "New name"
    routing_slip.save()

    assert len(RoutingSlipHistoryModel.find_by_routing_slip_id(routing_slip.id)) == 1


def test_history_records_balance_change(session, client, jwt):
    """A balance change without a status change (e.g. the NSF fee job) is recorded."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    old_balance = routing_slip.remaining_amount
    routing_slip.remaining_amount = old_balance - 30
    routing_slip.save()

    latest = RoutingSlipHistoryModel.find_by_routing_slip_id(routing_slip.id)[0]
    assert latest.event_type == RoutingSlipHistoryEvent.BALANCE_CHANGE.value
    assert latest.amount == -30
    assert latest.balance == old_balance - 30


def test_history_skips_system_comments(session, client, jwt):
    """Comments written by the system (not through the comments endpoint) don't add a history row."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    CommentModel(comment="System comment", routing_slip_number=rs_number).save()

    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    assert len(RoutingSlipHistoryModel.find_by_routing_slip_id(routing_slip.id)) == 1


def test_history_comment_truncated(session, client, jwt):
    """A comment longer than the column is cut, so it can't fail the change it belongs to."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]
    routing_slip = RoutingSlipModel.find_by_number(rs_number)

    history = RoutingSlipHistoryModel.record(routing_slip, RoutingSlipHistoryEvent.COMMENT, comment="x" * 5000)

    assert len(history.comment) == 4096


def test_history_invalid_routing_slip(session, client, jwt):
    """An unknown routing slip number returns 400."""
    rv = client.get("/api/v1/fas/routing-slips/000000000/history", headers=_headers(jwt))
    assert rv.status_code == 400


def test_history_requires_fas_view(session, client, jwt):
    """Users without the FAS view role can't read the history."""
    token = jwt.create_jwt(get_claims(roles=[]), token_header)
    rv = client.get(
        "/api/v1/fas/routing-slips/123456789/history",
        headers={"Authorization": f"Bearer {token}", "content-type": "application/json"},
    )
    assert rv.status_code == 401


def test_days_in_status():
    """Each status lasts until the next status change; the latest one until now. Other events have none."""
    now = datetime(2027, 4, 21, tzinfo=UTC)

    def row(row_id, event_type, days_ago, to_status=None):
        return SimpleNamespace(
            id=row_id,
            event_type=event_type.value,
            created_on=now - timedelta(days=days_ago),
            from_status=None,
            to_status=to_status,
            amount=None,
            balance=None,
            comment=None,
            invoice_id=None,
            created_by=None,
            created_name=None,
        )

    rows = [  # newest first
        row(4, RoutingSlipHistoryEvent.STATUS_CHANGE, 3, RoutingSlipStatus.REFUND_AUTHORIZED.value),
        row(3, RoutingSlipHistoryEvent.COMMENT, 5),
        row(2, RoutingSlipHistoryEvent.STATUS_CHANGE, 10, RoutingSlipStatus.REFUND_REQUESTED.value),
        row(1, RoutingSlipHistoryEvent.CREATED, 30, RoutingSlipStatus.ACTIVE.value),
    ]

    entries = RoutingSlipHistoryService._to_entries(rows, now=now)

    assert [entry.days_in_status for entry in entries] == [3, None, 7, 20]
