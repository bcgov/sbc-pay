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
"""Routing slip events: one row per key event on a routing slip (status changes, transactions, comments)."""

from datetime import UTC, datetime
from typing import Self

from flask import current_app
from sqlalchemy import ForeignKey, event, inspect
from sqlalchemy.orm import Session, relationship

from pay_api.utils.enums import RoutingSlipEventType, RoutingSlipStatus
from pay_api.utils.user_context import user_context

from .base_model import BaseModel
from .db import db

COMMENT_MAX_LENGTH = 4096
CREATED_BY_MAX_LENGTH = 50
CREATED_NAME_MAX_LENGTH = 100


class RoutingSlipEvent(BaseModel):
    """Events of a routing slip, shown in the history on the routing slip details page."""

    __tablename__ = "routing_slip_events"
    # this mapper is used so that new and old versions of the service can be run simultaneously,
    # making rolling upgrades easier
    # This is used by SQLAlchemy to explicitly define which fields we're interested
    # so it doesn't freak out and say it can't map the structure if other fields are present.
    # This could occur from a failed deploy or during an upgrade.
    # The other option is to tell SQLAlchemy to ignore differences, but that is ambiguous
    # and can interfere with Alembic upgrades.
    #
    # NOTE: please keep mapper names in alpha-order, easier to track that way
    #       Exception, id is always first, _fields first
    __mapper_args__ = {
        "include_properties": [
            "id",
            "amount",
            "balance",
            "comment",
            "created_by",
            "created_name",
            "created_on",
            "event_date",
            "event_type",
            "from_status",
            "invoice_id",
            "routing_slip_id",
            "to_status",
        ]
    }

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    # Money moved by this event (negative when it reduces the balance); empty when nothing moved
    amount = db.Column(db.Numeric(19, 2), nullable=True)
    # Routing slip remaining amount right after this event
    balance = db.Column(db.Numeric(19, 2), nullable=False)
    comment = db.Column(db.String(COMMENT_MAX_LENGTH), nullable=True)
    # Empty when the change was made by a job or the queue (no user)
    created_by = db.Column(db.String(CREATED_BY_MAX_LENGTH), nullable=True)
    created_name = db.Column(db.String(CREATED_NAME_MAX_LENGTH), nullable=True)
    # When the row was written
    created_on = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(tz=UTC))
    # When the event happened, and where it sits in the history. Same as created_on unless set otherwise,
    # e.g. when backfilling history or re-recording an event after a job failure.
    event_date = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(tz=UTC))
    event_type = db.Column(db.String(50), nullable=False)
    # For STATUS_CHANGE these are routing slip statuses, for REFUND_STATUS_CHANGE cheque refund statuses
    from_status = db.Column(db.String(50), nullable=True)
    to_status = db.Column(db.String(50), nullable=True)
    invoice_id = db.Column(db.Integer, ForeignKey("invoices.id"), nullable=True)
    routing_slip_id = db.Column(db.Integer, ForeignKey("routing_slips.id"), nullable=False)

    routing_slip = relationship("RoutingSlip", foreign_keys=[routing_slip_id], lazy="select")

    __table_args__ = (db.Index("ix_routing_slip_events_rs_id_event_date", "routing_slip_id", "event_date"),)

    @classmethod
    def find_by_routing_slip_id(cls, routing_slip_id: int) -> list[Self]:
        """Return the events of a routing slip, newest first."""
        return cls.query.filter_by(routing_slip_id=routing_slip_id).order_by(cls.event_date.desc(), cls.id.desc()).all()

    @classmethod
    def record(cls, routing_slip, event_type: RoutingSlipEventType, **kwargs) -> Self:
        """Add an event row that the automatic tracking can't see (transactions, links, comments).

        For a money event, change remaining_amount first and call this in the same flush (no commit or
        autoflush in between). Otherwise the automatic tracking also records the balance change.
        """
        user_name, name = _current_user()
        if kwargs.get("comment"):
            kwargs["comment"] = kwargs["comment"][:COMMENT_MAX_LENGTH]
        routing_slip_event = cls(
            routing_slip=routing_slip,
            event_type=event_type.value,
            balance=_balance(routing_slip),
            created_by=user_name,
            created_name=name,
            **kwargs,
        )
        db.session.add(routing_slip_event)
        return routing_slip_event


@user_context
def _user(**kwargs):
    user = kwargs["user"]
    return user.user_name, user.name


def _current_user() -> tuple[str | None, str | None]:
    """Return the user making the change, or (None, None) for jobs and the queue.

    Cut to the column lengths, so a long name can't fail the flush and the change with it.
    """
    try:
        user_name, name = _user()
    except Exception:  # noqa: BLE001 - event tracking must never stop the change itself
        current_app.logger.debug("No user context for routing slip event, recording as system")
        return None, None
    return (
        user_name[:CREATED_BY_MAX_LENGTH] if user_name else user_name,
        name[:CREATED_NAME_MAX_LENGTH] if name else name,
    )


def _balance(routing_slip):
    """Remaining amount right after the event; routing_slips.remaining_amount can be empty."""
    return routing_slip.remaining_amount or 0


def _changed(state, attr: str):
    """Return (old, new) when the attribute changed in this flush, else None."""
    history = state.attrs[attr].history
    if not history.has_changes():
        return None
    old = history.deleted[0] if history.deleted else None
    new = history.added[0] if history.added else None
    return None if old == new else (old, new)


# Statuses where a job zeroes the balance later without changing the status (payment-jobs routing_slip_task:
# adjust_routing_slips for refund / write-off, process_void for void).
_BALANCE_EVENT_BY_STATUS = {
    RoutingSlipStatus.REFUND_AUTHORIZED.value: RoutingSlipEventType.REFUND_PROCESSED,
    RoutingSlipStatus.WRITE_OFF_AUTHORIZED.value: RoutingSlipEventType.WRITE_OFF_PROCESSED,
    RoutingSlipStatus.VOID.value: RoutingSlipEventType.VOID_PROCESSED,
}


def _pending_money_event(session: Session, routing_slip) -> bool:
    """Whether a transaction or link row for this slip is already in this flush, so its amount isn't counted twice."""
    return any(
        isinstance(obj, RoutingSlipEvent) and obj.routing_slip is routing_slip and obj.amount is not None
        for obj in session.new
    )


def _track_routing_slip_events(session: Session, flush_context, instances):  # noqa: ARG001
    """Write event rows for new routing slips, status and refund status changes, and balance changes.

    Runs in every service that uses the pay-api models (pay-api, payment-jobs, pay-queue), so a change
    is recorded wherever it happens, including jobs that only move the balance (e.g. the NSF fee).
    Comments are recorded where they are written (comment service, routing slip correction).
    """
    # Imported here to avoid circular imports
    from .routing_slip import RoutingSlip  # pylint: disable=import-outside-toplevel

    try:
        rows = []
        for obj in list(session.new):
            if isinstance(obj, RoutingSlip):
                rows.append(
                    {
                        "routing_slip": obj,
                        "event_type": RoutingSlipEventType.CREATED.value,
                        "to_status": obj.status,
                        "amount": obj.total,
                        "balance": _balance(obj),
                    }
                )

        for obj in list(session.dirty):
            if not isinstance(obj, RoutingSlip):
                continue
            state = inspect(obj)
            status = _changed(state, "status")
            refund_status = _changed(state, "refund_status")
            row = {"routing_slip": obj, "balance": _balance(obj)}
            if not status and not refund_status:
                remaining = _changed(state, "remaining_amount")
                if remaining and not _pending_money_event(session, obj):
                    old, new = remaining
                    rows.append(
                        {
                            **row,
                            "event_type": _BALANCE_EVENT_BY_STATUS.get(
                                obj.status, RoutingSlipEventType.BALANCE_CHANGE
                            ).value,
                            "amount": (new or 0) - (old or 0),
                        }
                    )
                continue
            if status:
                row.update(
                    event_type=RoutingSlipEventType.STATUS_CHANGE.value,
                    from_status=status[0],
                    to_status=status[1],
                    amount=_status_change_amount(session, state, obj),
                )
            else:
                row.update(
                    event_type=RoutingSlipEventType.REFUND_STATUS_CHANGE.value,
                    from_status=refund_status[0],
                    to_status=refund_status[1],
                )
            rows.append(row)

        if rows:
            user_name, name = _current_user()
            for row in rows:
                session.add(RoutingSlipEvent(created_by=user_name, created_name=name, **row))
    except Exception as e:  # noqa: BLE001 - event tracking must never stop the change itself
        current_app.logger.error(f"Could not record routing slip event: {e}", exc_info=True)


def _status_change_amount(session: Session, state, routing_slip):
    """Amount shown for a status change: only the money it actually moved.

    A refund or write-off request moves nothing yet (the balance column still shows the amount); the money
    moves when the job adjusts the balance, recorded as REFUND_PROCESSED / WRITE_OFF_PROCESSED.
    """
    remaining = _changed(state, "remaining_amount")
    if not remaining or _pending_money_event(session, routing_slip):
        return None
    old, new = remaining
    return (new or 0) - (old or 0)


def register_routing_slip_events() -> None:
    """Start tracking routing slip events on every session.

    Listens on the Session class, not on db.session, so it also covers sessions created later
    (jobs, the queue, and the per-test sessions in conftest).
    """
    if not event.contains(Session, "before_flush", _track_routing_slip_events):
        event.listen(Session, "before_flush", _track_routing_slip_events)
