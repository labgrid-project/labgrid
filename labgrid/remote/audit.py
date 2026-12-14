"""Reusable structured audit logging for the remote coordinator."""

from __future__ import annotations

import itertools
import logging
import threading
import uuid
import weakref
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Final, Protocol

from .common import Reservation

AUDIT_INSTANCE_ID: Final = "audit.instance_id"
AUDIT_SEQUENCE: Final = "audit.sequence"
EVENT_ID: Final = "event.id"
EVENT_NAME: Final = "event.name"
EVENT_OUTCOME: Final = "event.outcome"
EVENT_CREATED: Final = "event.created"
OPERATION_ID: Final = "operation.id"
RESERVATION: Final = "reservation"
RESERVATION_REF: Final = "reservation.ref"
USER_ID: Final = "user.id"
ERROR_CATEGORY: Final = "error_category"

OUTCOME_SUCCESS: Final = "success"
OUTCOME_FAILURE: Final = "failure"
RPC_FAILURE: Final = "rpc_failure"
LOGGER_NAME: Final = "coordinator.events"
RESERVATION_TYPE_ERROR: Final = "reservation must be a Reservation"


class RPCEvent(Protocol):
    """Event interface consumed by the RPC audit lifecycle."""

    value: str

    def format_success_message(self, subject: Any, user: str) -> str: ...


@dataclass
class _RPCState:
    event: RPCEvent
    subject: Any
    user: str | None
    fields: dict[str, Any]
    operation_id: str


class AuditLogger:
    PROTECTED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            AUDIT_INSTANCE_ID,
            AUDIT_SEQUENCE,
            EVENT_ID,
            EVENT_NAME,
            EVENT_OUTCOME,
            EVENT_CREATED,
            OPERATION_ID,
            RESERVATION_REF,
        }
    )

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.logger: logging.Logger = logger or logging.getLogger(LOGGER_NAME)
        self.instance_id: str = str(uuid.uuid4())
        self._audit_counter: Iterator[int] = itertools.count(1)
        self._audit_lock: threading.Lock = threading.Lock()
        self._reservation_refs: weakref.WeakKeyDictionary[Reservation, str] = weakref.WeakKeyDictionary()
        self._rpc_state: _RPCState | None = None

    @staticmethod
    def operation_id() -> str:
        return str(uuid.uuid4())

    def _reservation_ref_unlocked(self, reservation: Reservation) -> str:
        return self._reservation_refs.setdefault(reservation, str(uuid.uuid4()))

    def _audit_records_unlocked(
        self,
        **fields: Any,
    ) -> dict[str, Any]:
        event_name = fields.pop(EVENT_NAME)
        outcome = fields.pop(EVENT_OUTCOME)
        audit_record: dict[str, Any] = {
            AUDIT_INSTANCE_ID: self.instance_id,
            AUDIT_SEQUENCE: next(self._audit_counter),
            EVENT_ID: str(uuid.uuid4()),
            EVENT_NAME: event_name,
            EVENT_OUTCOME: outcome,
            EVENT_CREATED: datetime.now(UTC).isoformat(),
        }
        if OPERATION_ID in fields:
            audit_record[OPERATION_ID] = fields.pop(OPERATION_ID)
        if RESERVATION in fields:
            reservation = fields.pop(RESERVATION)
            if not isinstance(reservation, Reservation):
                raise TypeError(RESERVATION_TYPE_ERROR)
            audit_record[RESERVATION_REF] = self._reservation_ref_unlocked(reservation)
        audit_record.update((key, value) for key, value in fields.items() if key not in self.PROTECTED_FIELDS)
        return audit_record

    def emit(
        self,
        message: str,
        event_name: str,
        outcome: str = OUTCOME_SUCCESS,
        operation_id: str = None,
        level: int = logging.INFO,
        **fields: Any,
    ) -> dict[str, Any]:
        fields[EVENT_NAME] = event_name
        fields[EVENT_OUTCOME] = outcome
        fields.pop(OPERATION_ID, None)
        if operation_id:
            fields[OPERATION_ID] = operation_id
        with self._audit_lock:
            audit_record = self._audit_records_unlocked(**fields)
            self.logger.log(level, message, extra=audit_record)
            return audit_record

    def begin_rpc(
        self,
        event: RPCEvent,
        subject: Any,
        user: str | None = None,
        fields: Mapping[str, Any] = None,
    ) -> None:
        combined = dict(fields or {})
        if user:
            combined[USER_ID] = user
        if self._rpc_state is not None:
            raise RuntimeError("RPC audit state is already active")
        self._rpc_state = _RPCState(event, subject, user, combined, self.operation_id())

    def update_rpc(self, event: RPCEvent | None = None, subject: Any = None, **fields: Any) -> None:
        if self._rpc_state is None:
            return
        if event is not None:
            self._rpc_state.event = event
        if subject is not None:
            self._rpc_state.subject = subject
        self._rpc_state.fields.update(fields)

    def finish_rpc_success(self) -> None:
        if self._rpc_state is None:
            return
        try:
            user = self._rpc_state.user or ""
            self.emit(
                self._rpc_state.event.format_success_message(self._rpc_state.subject, user),
                self._rpc_state.event.value,
                operation_id=self._rpc_state.operation_id,
                **self._rpc_state.fields,
            )
        finally:
            self.reset_rpc()

    def finish_rpc_failure(self, error_category: str = RPC_FAILURE) -> None:
        if self._rpc_state is None:
            return
        try:
            user = self._rpc_state.user or ""
            fields = dict(self._rpc_state.fields)
            fields.setdefault(ERROR_CATEGORY, error_category)
            self.emit(
                f"{self._rpc_state.subject}: {self._rpc_state.event.value} failed for {user}",
                self._rpc_state.event.value,
                outcome=OUTCOME_FAILURE,
                operation_id=self._rpc_state.operation_id,
                level=logging.ERROR,
                **fields,
            )
        finally:
            self.reset_rpc()

    def reset_rpc(self) -> None:
        if self._rpc_state is None:
            return
        self._rpc_state = None
