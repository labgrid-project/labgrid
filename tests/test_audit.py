import asyncio
import logging
from enum import Enum
from types import SimpleNamespace

import pytest

from labgrid.remote.audit import AuditLogger
from labgrid.remote.common import Reservation
from labgrid.remote.coordinator import Coordinator
from labgrid.remote.generated import labgrid_coordinator_pb2


class InMemoryLogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


class Event(Enum):
    STARTED = "rpc.started"
    UPDATED = "rpc.updated"

    def format_success_message(self, subject, user):
        return f"{subject}: {self.value} for {user}"


def make_audit_with_inmemory_logger():
    logger = logging.Logger("audit-test")
    capture = InMemoryLogCapture()
    logger.addHandler(capture)
    return AuditLogger(logger=logger), capture


def test_coordinator_reservation_events_use_opaque_refs(tmp_path, monkeypatch):
    async def exercise_reservations():
        monkeypatch.chdir(tmp_path)
        audit, log_capture = make_audit_with_inmemory_logger()
        coordinator = Coordinator(audit=audit)
        coordinator.clients["peer"] = SimpleNamespace(name="owner")
        context = SimpleNamespace(peer=lambda: "peer", invocation_metadata=lambda: ())
        reservation_request_msg = labgrid_coordinator_pb2.CreateReservationRequest(
            filters={
                "main": labgrid_coordinator_pb2.Reservation.Filter(
                    filter={"name": "test"}
                )
            }
        )

        try:
            create_reservation_first_response = await coordinator.CreateReservation(reservation_request_msg, context)
            first_reservation_token = create_reservation_first_response.reservation.token
            await coordinator.CancelReservation(
                labgrid_coordinator_pb2.CancelReservationRequest(token=first_reservation_token),
                context,
            )
            assert first_reservation_token not in coordinator.reservations

            create_reservation_second_response = await coordinator.CreateReservation(reservation_request_msg, context)
            second_reservation_token = create_reservation_second_response.reservation.token
            await coordinator.CancelReservation(
                labgrid_coordinator_pb2.CancelReservationRequest(token=second_reservation_token),
                context,
            )
            assert second_reservation_token not in coordinator.reservations
            return log_capture, first_reservation_token
        finally:
            for task in coordinator.poll_tasks:
                task.cancel()
            await asyncio.gather(*coordinator.poll_tasks, return_exceptions=True)

    capture, reservation_token = asyncio.run(exercise_reservations())
    create_reservation_log_records = [
        record.__dict__
        for record in capture.records
        if getattr(record, "event.name", "") == "reservation.create"
    ]
    cancel_reservation_log_records = [
        record.__dict__
        for record in capture.records
        if getattr(record, "event.name", "") == "reservation.cancel"
    ]
    first_reservation_log_record, second_reservation_log_record = create_reservation_log_records

    assert "audit.schema_version" not in first_reservation_log_record
    assert first_reservation_log_record["audit.instance_id"] == cancel_reservation_log_records[0]["audit.instance_id"]
    assert first_reservation_log_record["event.id"] != cancel_reservation_log_records[0]["event.id"]
    assert first_reservation_log_record["reservation.ref"] == cancel_reservation_log_records[0]["reservation.ref"]
    assert reservation_token not in repr(first_reservation_log_record)
    assert reservation_token not in repr(cancel_reservation_log_records[0])
    assert second_reservation_log_record["reservation.ref"] != first_reservation_log_record["reservation.ref"]


def test_emit_protects_envelope_fields_without_reservation():
    audit, log_capture = make_audit_with_inmemory_logger()
    extra = audit.emit(
        "created",
        "reservation.create",
        operation_id="operation",
        **{
            "reservation.ref": "spoofed-ref",
            "event.name": "spoofed",
            "audit.sequence": -1,
            "operation.id": "spoofed",
        },
    )

    assert extra["event.name"] == "reservation.create"
    assert extra["audit.sequence"] == 1
    assert extra["operation.id"] == "operation"
    assert "reservation.ref" not in extra
    assert not hasattr(log_capture.records[0], "reservation.ref")


def test_rpc_state_allows_only_one_active_operation_and_resets():
    audit, log_capture = make_audit_with_inmemory_logger()
    assert audit.begin_rpc(Event.STARTED, "first", user="alice") is None

    with pytest.raises(RuntimeError, match="already active"):
        audit.begin_rpc(Event.STARTED, "second", user="bob")

    audit.update_rpc(event=Event.UPDATED)
    audit.finish_rpc_success()
    audit.update_rpc()

    assert audit.begin_rpc(Event.STARTED, "second", user="bob") is None
    audit.update_rpc()
    audit.finish_rpc_success()

    assert [record.getMessage() for record in log_capture.records] == [
        "first: rpc.updated for alice",
        "second: rpc.started for bob",
    ]


def test_finish_rpc_success_resolves_updated_reservation():
    audit, log_capture = make_audit_with_inmemory_logger()
    reservation = Reservation(owner="owner", id="RPC-RAW-TOKEN")
    audit.begin_rpc(Event.STARTED, "subject", user="alice")

    audit.update_rpc(reservation=reservation)
    assert log_capture.records == []
    assert audit.finish_rpc_success() is None

    record = log_capture.records[0].__dict__
    assert "reservation" not in record
    assert "RPC-RAW-TOKEN" not in repr(record)
    assert reservation not in record.values()
