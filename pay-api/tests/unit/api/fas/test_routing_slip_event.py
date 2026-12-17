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

"""Tests for the routing slip events endpoint."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from pay_api.models import Comment as CommentModel
from pay_api.models import RoutingSlip as RoutingSlipModel
from pay_api.models import RoutingSlipEvent as RoutingSlipEventModel
from pay_api.models import routing_slip_event as routing_slip_event_module
from pay_api.services.fas.routing_slip_event import RoutingSlipEvent as RoutingSlipEventService
from pay_api.utils.enums import (
    ChequeRefundStatus,
    PatchActions,
    Role,
    RoutingSlipEventType,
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


def _events(client, headers, rs_number):
    rv = client.get(f"/api/v1/fas/routing-slips/{rs_number}/events", headers=headers)
    assert rv.status_code == 200
    return rv.json["items"]


def test_events_records_creation(session, client, jwt):
    """A new routing slip gets a CREATED row with its total and balance."""
    headers = _headers(jwt)
    routing_slip = _create_routing_slip(client, headers)

    items = _events(client, headers, routing_slip["number"])

    assert len(items) == 1
    assert items[0]["eventType"] == RoutingSlipEventType.CREATED.value
    assert items[0]["toStatus"] == routing_slip["status"]
    assert float(items[0]["amount"]) == float(routing_slip["total"])
    assert float(items[0]["balance"]) == float(routing_slip["remainingAmount"])
    assert items[0]["createdBy"]
    assert items[0]["daysInStatus"] == 0


def test_events_records_status_change(session, client, jwt):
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

    items = _events(client, headers, rs_number)

    assert [item["eventType"] for item in items] == [
        RoutingSlipEventType.STATUS_CHANGE.value,
        RoutingSlipEventType.CREATED.value,
    ]
    nsf = items[0]
    assert nsf["fromStatus"] == routing_slip["status"]
    assert nsf["toStatus"] == RoutingSlipStatus.NSF.value
    assert float(nsf["amount"]) == -float(routing_slip["total"])
    assert float(nsf["balance"]) == float(rv.json["remainingAmount"])
    assert nsf["createdBy"]


def test_events_records_refund_status_change(session, client, jwt):
    """A cheque status change (e.g. undeliverable) is recorded as a refund status change."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    rv = client.patch(
        f"/api/v1/fas/routing-slips/{rs_number}?action={PatchActions.UPDATE_REFUND_STATUS.value}",
        data=json.dumps({"refund_status": ChequeRefundStatus.CHEQUE_UNDELIVERABLE.value}),
        headers=headers,
    )
    assert rv.status_code == 200

    latest = _events(client, headers, rs_number)[0]
    assert latest["eventType"] == RoutingSlipEventType.REFUND_STATUS_CHANGE.value
    assert latest["fromStatus"] is None
    assert latest["toStatus"] == ChequeRefundStatus.CHEQUE_UNDELIVERABLE.value
    assert latest["daysInStatus"] is None


def test_events_records_refund_request(session, client, jwt):
    """Requesting a refund is a status change; no money moves yet, the balance shows the amount."""
    headers = _headers(jwt)
    routing_slip = _create_routing_slip(client, headers)
    rs_number = routing_slip["number"]

    rv = client.post(
        f"/api/v1/fas/routing-slips/{rs_number}/refunds",
        data=json.dumps({"status": RoutingSlipStatus.REFUND_REQUESTED.value, "reason": "test"}),
        headers=headers,
    )
    assert rv.status_code == 202

    latest = _events(client, headers, rs_number)[0]
    assert latest["eventType"] == RoutingSlipEventType.STATUS_CHANGE.value
    assert latest["toStatus"] == RoutingSlipStatus.REFUND_REQUESTED.value
    assert latest["amount"] is None
    assert float(latest["balance"]) == float(routing_slip["remainingAmount"])


def test_events_records_comment(session, client, jwt):
    """Staff comments are recorded as events."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    rv = client.post(
        f"/api/v1/fas/routing-slips/{rs_number}/comments",
        data=json.dumps({"comment": "Called the client"}),
        headers=headers,
    )
    assert rv.status_code == 201

    latest = _events(client, headers, rs_number)[0]
    assert latest["eventType"] == RoutingSlipEventType.COMMENT.value
    assert latest["comment"] == "Called the client"


def test_events_records_link(session, client, jwt):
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

    child_items = _events(client, headers, child["number"])
    link = next(item for item in child_items if item["eventType"] == RoutingSlipEventType.LINKED.value)
    assert float(link["amount"]) == -float(child["remainingAmount"])
    assert float(link["balance"]) == 0
    # The money moved is shown once, on the link row, not again on the status change to LINKED
    status_change = next(item for item in child_items if item["toStatus"] == RoutingSlipStatus.LINKED.value)
    assert status_change["amount"] is None

    parent_link = _events(client, headers, parent["number"])[0]
    assert parent_link["eventType"] == RoutingSlipEventType.LINKED.value
    assert float(parent_link["amount"]) == float(child["remainingAmount"])


def test_events_unchanged_status_not_recorded(session, client, jwt):
    """Saving a routing slip without changing its status adds no event."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    routing_slip.status = routing_slip.status
    routing_slip.contact_name = "New name"
    routing_slip.save()

    assert len(RoutingSlipEventModel.find_by_routing_slip_id(routing_slip.id)) == 1


def test_events_records_balance_change(session, client, jwt):
    """A balance change without a status change (e.g. the NSF fee job) is recorded."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    old_balance = routing_slip.remaining_amount
    routing_slip.remaining_amount = old_balance - 30
    routing_slip.save()

    latest = RoutingSlipEventModel.find_by_routing_slip_id(routing_slip.id)[0]
    assert latest.event_type == RoutingSlipEventType.BALANCE_CHANGE.value
    assert latest.amount == -30
    assert latest.balance == old_balance - 30


def test_events_comment_model_alone_not_recorded(session, client, jwt):
    """Comments are recorded where they are written; saving a Comment model on its own adds no event."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]

    CommentModel(comment="System comment", routing_slip_number=rs_number).save()

    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    assert len(RoutingSlipEventModel.find_by_routing_slip_id(routing_slip.id)) == 1


@pytest.mark.parametrize(
    "status, event_type",
    [
        (RoutingSlipStatus.REFUND_AUTHORIZED.value, RoutingSlipEventType.REFUND_PROCESSED),
        (RoutingSlipStatus.WRITE_OFF_AUTHORIZED.value, RoutingSlipEventType.WRITE_OFF_PROCESSED),
        (RoutingSlipStatus.VOID.value, RoutingSlipEventType.VOID_PROCESSED),
        (RoutingSlipStatus.ACTIVE.value, RoutingSlipEventType.BALANCE_CHANGE),
    ],
)
def test_events_job_zeroes_balance(session, client, jwt, status, event_type):
    """When a job zeroes the balance after a refund, write-off or void, the event says why, and counts it once."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]
    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    old_balance = routing_slip.remaining_amount
    if routing_slip.status != status:
        routing_slip.status = status
        routing_slip.save()

    routing_slip.remaining_amount = 0
    routing_slip.save()

    events = RoutingSlipEventModel.find_by_routing_slip_id(routing_slip.id)
    assert events[0].event_type == event_type.value
    assert events[0].amount == -old_balance
    assert events[0].balance == 0
    assert (
        sum(e.amount for e in events if e.event_type != RoutingSlipEventType.CREATED.value and e.amount) == -old_balance
    )


def test_events_correction_comment_recorded(session, client, jwt):
    """The comment written by a correction is recorded as an event, carrying the corrected amount."""
    headers = _headers(jwt)
    routing_slip = _create_routing_slip(client, headers, number="438607657")
    total_before = Decimal(str(routing_slip["total"]))
    payment_id = routing_slip["payments"][0]["id"]
    token = jwt.create_jwt(
        get_claims(roles=[Role.FAS_VIEW.value, Role.FAS_EDIT.value, Role.FAS_CORRECTION.value]), token_header
    )
    correction_headers = {"Authorization": f"Bearer {token}", "content-type": "application/json"}

    rv = client.patch(
        f"/api/v1/fas/routing-slips/{routing_slip['number']}?action={PatchActions.UPDATE_STATUS.value}",
        data=json.dumps(
            {
                "status": RoutingSlipStatus.CORRECTION.value,
                "payments": [{"id": payment_id, "paidAmount": 50, "paidUsdAmount": 50, "chequeReceiptNumber": "911"}],
            }
        ),
        headers=correction_headers,
    )
    assert rv.status_code == 200

    items = _events(client, headers, routing_slip["number"])
    comments = [item for item in items if item["eventType"] == RoutingSlipEventType.COMMENT.value]
    assert len(comments) == 1
    assert comments[0]["comment"]
    correction_total = RoutingSlipModel.find_by_number(routing_slip["number"]).total - total_before
    assert correction_total != 0
    assert Decimal(str(comments[0]["amount"])) == correction_total
    assert not [item for item in items if item["eventType"] == RoutingSlipEventType.BALANCE_CHANGE.value]


def test_events_comment_truncated(session, client, jwt):
    """A comment longer than the column is cut, so it can't fail the change it belongs to."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]
    routing_slip = RoutingSlipModel.find_by_number(rs_number)

    routing_slip_event = RoutingSlipEventModel.record(routing_slip, RoutingSlipEventType.COMMENT, comment="x" * 5000)

    assert len(routing_slip_event.comment) == 4096


def test_events_user_name_truncated(session, client, jwt, monkeypatch):
    """A user name longer than its column is cut, so it can't fail the change it belongs to."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]
    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    monkeypatch.setattr(routing_slip_event_module, "_user", lambda: ("u" * 80, "n" * 150))

    routing_slip_event = RoutingSlipEventModel.record(routing_slip, RoutingSlipEventType.COMMENT, comment="hi")

    assert len(routing_slip_event.created_by) == 50
    assert len(routing_slip_event.created_name) == 100


def test_events_ordered_by_event_date(session, client, jwt):
    """A backfilled event sits where it happened in the history, not where it was written."""
    headers = _headers(jwt)
    rs_number = _create_routing_slip(client, headers)["number"]
    routing_slip = RoutingSlipModel.find_by_number(rs_number)
    happened_on = datetime(2020, 1, 1, tzinfo=UTC)
    RoutingSlipEventModel.record(
        routing_slip, RoutingSlipEventType.COMMENT, comment="backfilled", event_date=happened_on
    ).save()

    items = _events(client, headers, rs_number)

    assert items[-1]["comment"] == "backfilled"
    assert items[-1]["eventDate"].startswith("2020-01-01")
    assert all(item["balance"] is not None for item in items)


def test_events_invalid_routing_slip(session, client, jwt):
    """An unknown routing slip number returns 400."""
    rv = client.get("/api/v1/fas/routing-slips/000000000/events", headers=_headers(jwt))
    assert rv.status_code == 400


def test_events_requires_fas_view(session, client, jwt):
    """Users without the FAS view role can't read the events."""
    token = jwt.create_jwt(get_claims(roles=[]), token_header)
    rv = client.get(
        "/api/v1/fas/routing-slips/123456789/events",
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
            # Written today (e.g. backfilled); the history goes by event_date
            created_on=now,
            event_date=now - timedelta(days=days_ago),
            from_status=None,
            to_status=to_status,
            amount=None,
            balance=0,
            comment=None,
            invoice_id=None,
            created_by=None,
            created_name=None,
        )

    rows = [  # newest first
        row(4, RoutingSlipEventType.STATUS_CHANGE, 3, RoutingSlipStatus.REFUND_AUTHORIZED.value),
        row(3, RoutingSlipEventType.COMMENT, 5),
        row(2, RoutingSlipEventType.STATUS_CHANGE, 10, RoutingSlipStatus.REFUND_REQUESTED.value),
        row(1, RoutingSlipEventType.CREATED, 30, RoutingSlipStatus.ACTIVE.value),
    ]

    entries = RoutingSlipEventService._to_entries(rows, now=now)

    assert [entry.days_in_status for entry in entries] == [3, None, 7, 20]
