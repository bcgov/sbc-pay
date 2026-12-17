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
"""Service to read a routing slip's events."""

from datetime import UTC, datetime
from decimal import Decimal

from attrs import define
from flask import current_app

from pay_api.exceptions import BusinessException
from pay_api.models import RoutingSlip as RoutingSlipModel
from pay_api.models import RoutingSlipEvent as RoutingSlipEventModel
from pay_api.utils.enums import RoutingSlipEventType
from pay_api.utils.errors import Error
from pay_api.utils.serializable import Serializable


@define
class RoutingSlipEventEntry(Serializable):
    """One routing slip event."""

    id: int
    event_type: str
    created_on: datetime
    event_date: datetime
    from_status: str | None = None
    to_status: str | None = None
    amount: Decimal | None = None
    balance: Decimal = Decimal("0")
    comment: str | None = None
    invoice_id: int | None = None
    # Empty when the change was made by a job or the queue
    created_by: str | None = None
    created_name: str | None = None
    # Days the routing slip stayed in to_status (until the next status change, or until now). Status changes only.
    days_in_status: int | None = None


class RoutingSlipEvent:
    """Service to read a routing slip's events."""

    @classmethod
    def find_by_routing_slip_number(cls, routing_slip_number: str) -> dict:
        """Return the events of a routing slip, newest first."""
        current_app.logger.debug("<RoutingSlipEvent.find_by_routing_slip_number")
        if (routing_slip := RoutingSlipModel.find_by_number(routing_slip_number)) is None:
            raise BusinessException(Error.FAS_INVALID_ROUTING_SLIP_NUMBER)

        rows = RoutingSlipEventModel.find_by_routing_slip_id(routing_slip.id)
        entries = cls._to_entries(rows, now=datetime.now(tz=UTC))
        current_app.logger.debug(">RoutingSlipEvent.find_by_routing_slip_number")
        return {"items": [entry.to_dict() for entry in entries]}

    @staticmethod
    def _to_entries(rows: list[RoutingSlipEventModel], now: datetime) -> list[RoutingSlipEventEntry]:
        """Build the entries, working out days in status. Rows are newest first."""
        status_events = (RoutingSlipEventType.CREATED.value, RoutingSlipEventType.STATUS_CHANGE.value)
        entries = []
        # The next (newer) status change ends the current status; the newest one runs until now
        status_ended_on = now
        for row in rows:
            days_in_status = None
            if row.event_type in status_events and row.to_status:
                days_in_status = max((_as_utc(status_ended_on) - _as_utc(row.event_date)).days, 0)
                status_ended_on = row.event_date
            entries.append(
                RoutingSlipEventEntry(
                    id=row.id,
                    event_type=row.event_type,
                    created_on=row.created_on,
                    event_date=row.event_date,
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
