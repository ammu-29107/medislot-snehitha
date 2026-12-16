
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from test_m5_corrections import appointments_api


class DoctorSlotCursor:
    def __init__(
        self,
        slot_status="OPEN",
        booked_count=0,
        active_hold_count=0,
        appointments=None,
    ):
        self.slot = {
            "slot_id": 1456,
            "doctor_id": 7,
            "status": slot_status,
            "start_at": datetime(2027, 1, 10, 10, 0),
            "booked_count": booked_count,
            "active_hold_count": active_hold_count,
        }
        self.appointments = appointments or []
        self.waitlist = []
        self.inventory_version = 2
        self.rowcount = 1
        self.fetchone_result = None
        self.fetchall_result = []
        self.statements = []

    def execute(self, sql, params=None):
        compact = " ".join(sql.split())
        self.statements.append((compact, params))
        self.rowcount = 1
        self.fetchone_result = None
        self.fetchall_result = []

        if "FROM slots WHERE slot_id = %s FOR UPDATE" in compact:
            self.fetchone_result = self.slot

        elif "FROM appointments a" in compact:
            self.fetchall_result = self.appointments

        elif "FROM waitlist_entries" in compact:
            self.fetchall_result = self.waitlist

        elif compact.startswith("SELECT inventory_version"):
            self.fetchone_result = {
                "inventory_version": self.inventory_version
            }

    def fetchone(self):
        return self.fetchone_result

    def fetchall(self):
        return self.fetchall_result


def test_blackout_default_closure_reason_is_preserved():
    cursor = DoctorSlotCursor()

    appointments_api.cancel_doctor_slot(
        cursor,
        slot_id=1456,
        doctor_id=7,
        reason="Doctor blackout period",
        final_status="BLOCKED",
    )

    slot_updates = matching_statements(cursor, "UPDATE slots SET status")

    assert len(slot_updates) == 1
    assert slot_updates[0][1][0] == "BLOCKED"
    assert slot_updates[0][1][1] == "BLACKOUT"


def make_appointment():
    return {
        "appointment_id": 9001,
        "patient_id": 42,
        "status": "CONFIRMED",
        "consultation_fee": Decimal("300.00"),
    }


def matching_statements(cursor, text):
    return [
        (sql, params)
        for sql, params in cursor.statements
        if text in sql
    ]


def test_block_unbooked_slot():
    cursor = DoctorSlotCursor()

    result = appointments_api.cancel_doctor_slot(
        cursor,
        slot_id=1456,
        doctor_id=7,
        reason="Doctor unavailable",
        final_status="BLOCKED",
        closure_reason="DOCTOR_BLOCKED",
    )

    assert result == []

    slot_updates = matching_statements(cursor, "UPDATE slots SET status")
    assert len(slot_updates) == 1
    assert slot_updates[0][1][0] == "BLOCKED"
    assert slot_updates[0][1][1] == "DOCTOR_BLOCKED"

    assert not matching_statements(
        cursor, "UPDATE appointments SET status"
    )
    assert not matching_statements(cursor, "INSERT INTO refund_ledger")

    assert matching_statements(
        cursor, "INSERT INTO slot_inventory_outbox"
    )



def test_cancel_booked_slot_records_full_refund():
    cursor = DoctorSlotCursor(
        booked_count=1,
        appointments=[make_appointment()],
    )

    result = appointments_api.cancel_doctor_slot(
        cursor,
        slot_id=1456,
        doctor_id=7,
        reason="Doctor unavailable",
    )

    assert len(result) == 1
    assert result[0] == 9001

    appointment_updates = matching_statements(
        cursor, "UPDATE appointments SET status"
    )
    assert len(appointment_updates) == 1
    assert "CANCELLED_BY_DOCTOR" in appointment_updates[0][0]

    refunds = matching_statements(cursor, "INSERT INTO refund_ledger")
    assert len(refunds) == 1

    refund_params = refunds[0][1]
    assert refund_params[0] == 9001
    assert refund_params[2] == Decimal("300.00")
    assert "Doctor cancelled slot - full refund" in refunds[0][0]

    slot_updates = matching_statements(cursor, "UPDATE slots SET status")
    assert slot_updates[0][1][0] == "CANCELLED"
    assert slot_updates[0][1][1] == "DOCTOR_CANCELLED"


def test_blocking_booked_slot_is_rejected():
    cursor = DoctorSlotCursor(
        booked_count=1,
        appointments=[make_appointment()],
    )

    with pytest.raises(appointments_api.ApiError) as error:
        appointments_api.cancel_doctor_slot(
            cursor,
            slot_id=1456,
            doctor_id=7,
            reason="Doctor unavailable",
            final_status="BLOCKED",
        )

    assert error.value.status == 409
    assert "Only an unbooked slot can be blocked" in error.value.message

    assert not matching_statements(
        cursor, "UPDATE appointments SET status"
    )
    assert not matching_statements(cursor, "INSERT INTO refund_ledger")
    assert not matching_statements(cursor, "UPDATE slots SET status")


def test_active_booking_hold_prevents_blocking():
    cursor = DoctorSlotCursor(active_hold_count=1)

    with pytest.raises(appointments_api.ApiError) as error:
        appointments_api.cancel_doctor_slot(
            cursor,
            slot_id=1456,
            doctor_id=7,
            reason="Doctor unavailable",
            final_status="BLOCKED",
        )

    assert error.value.status == 409
    assert "active booking holds" in error.value.message


def test_past_slot_cannot_be_blocked(monkeypatch):
    cursor = DoctorSlotCursor()
    monkeypatch.setattr(
        appointments_api,
        "now_ist",
        lambda: datetime(2027, 1, 10, 11, 0),
    )

    with pytest.raises(appointments_api.ApiError) as error:
        appointments_api.cancel_doctor_slot(
            cursor,
            slot_id=1456,
            doctor_id=7,
            reason="Doctor unavailable",
            final_status="BLOCKED",
        )

    assert error.value.status == 409
    assert "already started" in error.value.message
