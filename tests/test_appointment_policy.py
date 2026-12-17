import os
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_USER", "test-user")
os.environ.setdefault("DB_PASSWORD_PARAMETER", "/test/database/password")
os.environ.setdefault("IDEMPOTENCY_TABLE", "test-idempotency")
os.environ.setdefault("SLOT_INVENTORY_TABLE", "test-slot-inventory")

from test_m5_corrections import appointments_api


class AppointmentCursor:
    def __init__(self, row):
        self.row = row
        self.calls = []
        self.rowcount = 1

    def execute(self, query, params=None):
        self.calls.append((" ".join(query.split()), params))

    def fetchone(self):
        return self.row

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def appointment_row(start_at):
    return {
        "appointment_id": 12,
        "patient_id": 42,
        "slot_id": 77,
        "status": "CONFIRMED",
        "doctor_id": 7,
        "start_at": start_at,
        "consultation_fee": "300.00",
    }


def test_cancellation_rejected_at_scheduled_start_in_utc(monkeypatch):
    cursor = AppointmentCursor(appointment_row(
        datetime(2027, 1, 10, 4, 30, tzinfo=timezone.utc)
    ))
    monkeypatch.setattr(
        appointments_api,
        "now_ist",
        lambda: datetime(2027, 1, 10, 10, 0),
    )

    with pytest.raises(appointments_api.ApiError) as error:
        appointments_api.cancel_appointment(
            cursor, 12, 42, "PATIENT", "late cancellation"
        )

    assert error.value.status == 409
    assert "scheduled start time" in error.value.message
    assert not any("UPDATE appointments" in query for query, _ in cursor.calls)


def test_no_show_is_rejected_before_five_minutes_after_start(monkeypatch):
    cursor = AppointmentCursor(appointment_row(datetime(2027, 1, 10, 10, 0)))
    monkeypatch.setattr(
        appointments_api,
        "now_ist",
        lambda: datetime(2027, 1, 10, 10, 4, 59),
    )

    with pytest.raises(appointments_api.ApiError) as error:
        appointments_api.mark_appointment_no_show(cursor, 12, 7)

    assert error.value.status == 409
    assert "five minutes" in error.value.message
    assert not any("UPDATE appointments" in query for query, _ in cursor.calls)


def test_no_show_allowed_exactly_five_minutes_after_start(monkeypatch):
    cursor = AppointmentCursor(appointment_row(datetime(2027, 1, 10, 10, 0)))
    monkeypatch.setattr(
        appointments_api,
        "now_ist",
        lambda: datetime(2027, 1, 10, 10, 5),
    )

    result = appointments_api.mark_appointment_no_show(cursor, 12, 7)

    assert result["status"] == "NO_SHOW"
    assert any("SET status = 'NO_SHOW'" in query for query, _ in cursor.calls)
    assert any("AppointmentNoShow" in str(params) for _, params in cursor.calls)
    assert not any("INSERT INTO refund_ledger" in query for query, _ in cursor.calls)


def test_committed_booking_recovery_uses_ist_wall_clock_bound(monkeypatch):
    row = {
        "appointment_id": 13,
        "booking_reference": "MS-RECOVERED",
        "status": "CONFIRMED",
        "consultation_fee": "300.00",
        "slot_id": 77,
        "doctor_id": 7,
        "start_at": datetime(2027, 1, 10, 10, 0),
        "end_at": datetime(2027, 1, 10, 10, 30),
    }
    cursor = AppointmentCursor(row)

    class Connection:
        def __init__(self):
            self.fake_cursor = cursor

        def cursor(self):
            return self.fake_cursor

        def close(self):
            pass

    monkeypatch.setattr(appointments_api, "get_connection", lambda: Connection())

    result = appointments_api.recover_committed_booking({
        "requestData": {"patient_id": 42, "slot_id": 77},
        "createdAt": 1799560800,
    })

    assert result["booking_reference"] == "MS-RECOVERED"
    query, params = cursor.calls[0]
    assert "a.booked_at >= %s" in query
    assert params[2].tzinfo is None


def test_expired_idempotency_key_can_be_reused_after_ttl_delay(monkeypatch):
    class IdempotencyTable:
        def __init__(self):
            self.writes = []
            self.existing = {
                "patientId": "4",
                "requestHash": "old-hash",
                "status": "COMPLETED",
                "expiryTimestamp": 100,
                "response": {"appointment_id": 1},
            }

        def put_item(self, **kwargs):
            self.writes.append(kwargs)
            if len(self.writes) == 1:
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}},
                    "PutItem",
                )

        def get_item(self, **_kwargs):
            return {"Item": self.existing}

    table = IdempotencyTable()
    monkeypatch.setattr(appointments_api, "idempotency_table", table)

    class FixedDateTime:
        @staticmethod
        def now(_timezone):
            return datetime.fromtimestamp(200, appointments_api.IST)

    monkeypatch.setattr(appointments_api, "datetime", FixedDateTime)

    result = appointments_api.claim_idempotency(
        "expired-key", 42, "new-hash", {"patient_id": 42, "slot_id": 77}
    )

    assert result is None
    replacement = table.writes[1]
    assert replacement["Item"]["patientId"] == "42"
    assert replacement["Item"]["requestHash"] == "new-hash"
    assert replacement["ConditionExpression"] == "expiryTimestamp <= :now"
