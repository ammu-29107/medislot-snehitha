from datetime import datetime
import json

import pytest

from test_m5_corrections import ROOT, _load_module

scheduling = _load_module(
    "medislot_test_slot_reactivation",
    ROOT / "src/doctor/slots/app.py",
)


class ReactivationCursor:
    def __init__(self, *, slot=None, blocked_query=None):
        self.slot = slot or {
            "slot_id": 88,
            "start_at": datetime(2099, 1, 2, 10, 0),
            "end_at": datetime(2099, 1, 2, 10, 30),
            "status": "CANCELLED",
            "closure_reason": "DOCTOR_CANCELLED",
            "booked_count": 0,
            "active_hold_count": 0,
            "consultation_type_id": 3,
        }
        self.blocked_query = blocked_query
        self.fetchone_result = None
        self.rowcount = 1
        self.queries = []

    def execute(self, query, params=None):
        compact = " ".join(query.split())
        self.queries.append((compact, params))
        self.fetchone_result = None
        self.rowcount = 1

        if compact.startswith("SELECT s.slot_id"):
            self.fetchone_result = self.slot
        elif self.blocked_query and self.blocked_query in compact:
            self.fetchone_result = {"slot_id": 99}
        elif compact.startswith("SELECT inventory_version"):
            self.fetchone_result = {"inventory_version": 4}

    def fetchone(self):
        return self.fetchone_result

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def commit(self):
        pass

    def close(self):
        pass


def test_reactivation_reopens_original_slot_and_emits_inventory_event():
    cursor = ReactivationCursor()

    result = scheduling.reactivate_slot(cursor, doctor_id=7, slot_id=88)

    assert result == {"slot_id": 88, "status": "OPEN"}
    update = next(query for query, _ in cursor.queries if query.startswith("UPDATE slots"))
    assert "SET status = 'OPEN', closure_reason = NULL" in update
    assert any(query.startswith("INSERT INTO slot_inventory_outbox") for query, _ in cursor.queries)


@pytest.mark.parametrize(
    ("blocked_query", "message"),
    [
        ("FROM appointments", "active appointment"),
        ("FROM waitlist_entries", "active waitlist"),
        ("FROM blackout_dates", "blackout"),
        ("AND status IN ('OPEN', 'BLOCKED')", "overlaps"),
    ],
)
def test_reactivation_rejects_reserved_or_conflicting_slots(blocked_query, message):
    cursor = ReactivationCursor(blocked_query=blocked_query)

    with pytest.raises(scheduling.SchedulingConflictError, match=message):
        scheduling.reactivate_slot(cursor, doctor_id=7, slot_id=88)

    assert not any(query.startswith("UPDATE slots") for query, _ in cursor.queries)


def test_reactivation_rejects_slots_not_explicitly_cancelled_by_doctor():
    slot = ReactivationCursor().slot
    slot["closure_reason"] = "BLACKOUT"

    with pytest.raises(scheduling.SchedulingConflictError, match="explicitly cancelled"):
        scheduling.reactivate_slot(
            ReactivationCursor(slot=slot), doctor_id=7, slot_id=88
        )


def test_reactivation_api_route_is_doctor_authenticated_and_commits(monkeypatch):
    connection = ReactivationCursor()
    monkeypatch.setattr(scheduling, "get_connection", lambda: connection)
    monkeypatch.setattr(scheduling, "ensure_active_doctor", lambda *_args, **_kwargs: None)
    event = {
        "rawPath": "/doctor/slots/88/reactivate",
        "requestContext": {
            "http": {"method": "POST"},
            "authorizer": {"lambda": {"role": "DOCTOR", "userId": "7"}},
        },
    }

    response = scheduling.handler(event, None)

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["status"] == "OPEN"
