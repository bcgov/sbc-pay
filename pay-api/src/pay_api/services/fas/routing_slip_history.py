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
"""Service to read a routing slip's history."""

from datetime import UTC, datetime
from decimal import Decimal

from attrs import define
from flask import current_app

from pay_api.exceptions import BusinessException
from pay_api.models import RoutingSlip as RoutingSlipModel
from pay_api.models import RoutingSlipHistory as RoutingSlipHistoryModel
from pay_api.utils.enums import RoutingSlipHistoryEvent
from pay_api.utils.errors import Error
from pay_api.utils.serializable import Serializable


@define
class RoutingSlipHistoryEntry(Serializable):
    """One row of the routing slip history."""

    id: int
    event_type: str
    created_on: datetime
    from_status: str | None = None
    to_status: str | None = None
    amount: Decimal | None = None
    balance: Decimal | None = None
    comment: str | None = None
    invoice_id: int | None = None
    # Empty when the change was made by a job or the queue
    created_by: str | None = None
    created_name: str | None = None
    # Days the routing slip stayed in to_status (until the next status change, or until now). Status changes only.
    days_in_status: int | None = None


class RoutingSlipHistory:
    """Service to read a routing slip's history."""

    @classmethod
    def find_by_routing_slip_number(cls, routing_slip_number: str) -> dict:
        """Return the history of a routing slip, newest first."""
        current_app.logger.debug("<RoutingSlipHistory.find_by_routing_slip_number")
        if (routing_slip := RoutingSlipModel.find_by_number(routing_slip_number)) is None:
            raise BusinessException(Error.FAS_INVALID_ROUTING_SLIP_NUMBER)

        rows = RoutingSlipHistoryModel.find_by_routing_slip_id(routing_slip.id)
        entries = cls._to_entries(rows, now=datetime.now(tz=UTC))
        current_app.logger.debug(">RoutingSlipHistory.find_by_routing_slip_number")
        return {"items": [entry.to_dict() for entry in entries]}

    @staticmethod
    def _to_entries(rows: list[RoutingSlipHistoryModel], now: datetime) -> list[RoutingSlipHistoryEntry]:
        """Build the entries, working out days in status. Rows are newest first."""
        status_events = (RoutingSlipHistoryEvent.CREATED.value, RoutingSlipHistoryEvent.STATUS_CHANGE.value)
        entries = []
        # The next (newer) status change ends the current status; the newest one runs until now
        status_ended_on = now
        for row in rows:
            days_in_status = None
            if row.event_type in status_events and row.to_status:
                days_in_status = max((_as_utc(status_ended_on) - _as_utc(row.created_on)).days, 0)
                status_ended_on = row.created_on
            entries.append(
                RoutingSlipHistoryEntry(
                    id=row.id,
                    event_type=row.event_type,
                    created_on=row.created_on,
                    from_status=row.from_status,
                    to_status=row.to_status,
                    amount=row.amount,
                    balance=row.balance,
                    comment=row.comment,
                    invoice_id=row.invoice_id,
                    created_by=row.created_by,
                    created_name=row.created_name,
                    days_in_status=days_in_status,
                )
            )
        return entries


def _as_utc(value: datetime) -> datetime:
    """Treat naive timestamps as UTC so they can be compared."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)
