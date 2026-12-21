"""Route-level tests for the dashboard appointment integrations."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("FLASK_SECRET_KEY", "dashboard-test-secret")
os.environ.setdefault("MEDISLOT_API_BASE_URL", "https://example.test")
os.environ.setdefault("FLASK_SESSION_DIR", "/tmp/medislot-dashboard-tests")

from dashboard import app as dashboard_module

app = dashboard_module.app


def _client(role, token="test-access"):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["access_token"] = token
        sess["role"] = role
        sess["dashboard_csrf_token"] = "csrf-test-token"
    return client



def test_patient_appointment_list_route(monkeypatch):
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: ({"appointments": []}, 200),
    )
    response = _client("PATIENT").get("/patient/appointments")
    assert response.status_code == 200
    assert b"My Appointments" in response.data



def test_patient_appointment_details_route(monkeypatch):
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: ({"appointment": {
            "appointment_id": 12, "doctor_name": "Test Doctor",
            "booking_reference": "MS-TEST", "start_at": "2026-11-25T10:00:00+05:30",
            "status": "CONFIRMED", "consultation_fee": "500.00",
        }}, 200),
    )
    response = _client("PATIENT").get("/patient/appointments/12")
    assert response.status_code == 200
    assert b"MS-TEST" in response.data
    assert b"Test Doctor" in response.data



def test_patient_booking_sends_slot_and_idempotency_key(monkeypatch):
    captured = {}
    def fake_call(method, path, **kwargs):
        captured.update(method=method, path=path, kwargs=kwargs)
        return ({"booking_reference": "MS-BOOKED"}, 201)
    monkeypatch.setattr(dashboard_module, "call_doctor_api", fake_call)
    response = _client("PATIENT").post("/appointments/book", data={
        "slot_id": "123", "doctor_id": "7", "selected_date": "2026-11-25",
        "consultation_type_id": "4", "idempotency_key": "repeatable-key-123",
        "csrf_token": "csrf-test-token",
    })
    assert response.status_code == 302
    assert captured["method"] == "POST"
    assert captured["path"] == "/appointments"
    assert captured["kwargs"]["json"] == {"slot_id": 123}
    assert captured["kwargs"]["headers"]["Idempotency-Key"]



def test_patient_cancel_appointment_api_route(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: (calls.append((method, path, kwargs)) or ({}, 200)),
    )
    response = _client("PATIENT").post("/patient/appointments/12/cancel", data={"csrf_token": "csrf-test-token"})
    assert response.status_code == 302
    assert calls[0][0:2] == ("POST", "/appointments/12/cancel")



def test_doctor_appointment_list_route(monkeypatch):
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: ({"appointments": []}, 200),
    )
    response = _client("DOCTOR").get("/doctor/appointments")
    assert response.status_code == 200
    assert b"Appointments" in response.data



def test_doctor_cancel_appointment_route(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: (calls.append((method, path, kwargs)) or ({}, 200)),
    )
    response = _client("DOCTOR").post("/doctor/appointments/12/cancel", data={"csrf_token": "csrf-test-token"})
    assert response.status_code == 302
    assert calls[0][0:2] == ("POST", "/appointments/12/cancel")



def test_doctor_cancel_slot_route(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: (calls.append((method, path, kwargs)) or ({"count": 2}, 200)),
    )
    response = _client("DOCTOR").post("/doctor/slots/77/cancel", data={
        "schedule_date": "2026-11-25", "calendar_view": "day",
        "csrf_token": "csrf-test-token",
    })
    assert response.status_code == 302
    assert calls[0][0:2] == ("POST", "/doctors/me/slots/77/cancel")


def test_patient_appointment_list_shows_refund_estimate_without_booking_reference(monkeypatch):
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: ({"appointments": [{
            "appointment_id": 21,
            "doctor_name": "Test Doctor",
            "booking_reference": "MS-INTERNAL-ONLY",
            "start_at": "2026-11-25T10:00:00",
            "status": "CONFIRMED",
            "can_cancel": True,
            "refund_quote_amount": "375.00",
            "refund_quote_percentage": "75",
        }]}, 200),
    )
    response = _client("PATIENT").get("/patient/appointments")
    assert response.status_code == 200
    assert b"Estimated refund" in response.data
    assert b"375.00" in response.data
    assert b"Booking Reference" not in response.data
    assert b"MS-INTERNAL-ONLY" not in response.data


def test_doctor_no_show_route_calls_appointment_api(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: (calls.append((method, path, kwargs)) or ({}, 200)),
    )
    response = _client("DOCTOR").post(
        "/doctor/appointments/42/no-show",
        data={"csrf_token": "csrf-test-token", "schedule_date": "2026-11-25", "calendar_view": "day"},
    )
    assert response.status_code == 302
    assert calls[0][0:2] == ("POST", "/appointments/42/no-show")


def test_dashboard_health_endpoint_is_lightweight():
    response = app.test_client().get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_doctor_slot_reactivation_route_calls_api(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dashboard_module,
        "call_doctor_api",
        lambda method, path, **kwargs: (
            calls.append((method, path, kwargs)) or ({}, 200)
        ),
    )
    response = _client("DOCTOR").post(
        "/doctor/slots/88/reactivate",
        data={
            "csrf_token": "csrf-test-token",
            "schedule_date": "2027-01-02",
            "calendar_view": "day",
        },
    )

    assert response.status_code == 302
    assert calls[0][0:2] == ("POST", "/doctor/slots/88/reactivate")


def test_doctor_complete_route_calls_appointment_api(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: (calls.append((method, path, kwargs)) or ({}, 200)),
    )
    response = _client("DOCTOR").post(
        "/doctor/appointments/42/complete",
        data={"csrf_token": "csrf-test-token", "schedule_date": "2026-11-25", "calendar_view": "day"},
    )
    assert response.status_code == 302
    assert calls[0][0:2] == ("POST", "/appointments/42/complete")


def test_patient_appointment_detail_loads_eligible_reschedule_slots(monkeypatch):
    calls = []

    def fake_call(method, path, **kwargs):
        calls.append((method, path))
        if path.endswith("/reschedule-slots"):
            return ({"slots": [{
                "slot_id": 91,
                "start_at": "2026-12-10T10:00:00",
                "end_at": "2026-12-10T10:30:00",
                "free_seats": 1,
                "consultation_fee": "500.00",
            }]}, 200)
        return ({"appointment": {
            "appointment_id": 12,
            "doctor_name": "Test Doctor",
            "booking_reference": "MS-TEST",
            "start_at": "2026-11-25T10:00:00+05:30",
            "status": "CONFIRMED",
            "consultation_fee": "500.00",
        }}, 200)

    monkeypatch.setattr(dashboard_module, "call_doctor_api", fake_call)
    response = _client("PATIENT").get("/patient/appointments/12")
    assert response.status_code == 200
    assert b"Choose your new appointment slot" in response.data
    assert b'value="91"' in response.data
    assert any(path.endswith("/reschedule-slots") for _, path in calls)


def test_patient_reschedule_operation_status_page(monkeypatch):
    operation_id = "00000000-0000-0000-0000-000000000001"
    monkeypatch.setattr(
        dashboard_module,
        "call_doctor_api",
        lambda method, path, **kwargs: ({"operation": {
            "operation_id": operation_id,
            "appointment_id": 12,
            "original_slot_id": 40,
            "target_slot_id": 91,
            "status": "COMPLETED",
            "target_reserved_at": "2026-11-30T10:00:00",
            "appointment_updated_at": "2026-11-30T10:01:00",
            "original_slot_released_at": "2026-11-30T10:02:00",
            "completed_at": "2026-11-30T10:03:00",
        }}, 200),
    )
    response = _client("PATIENT").get(f"/patient/reschedule-operations/{operation_id}")
    assert response.status_code == 200
    assert b"rescheduled successfully" in response.data



def test_doctor_block_unbooked_slot_route(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dashboard_module, "call_doctor_api",
        lambda method, path, **kwargs: (calls.append((method, path, kwargs)) or ({"status": "BLOCKED"}, 200)),
    )
    response = _client("DOCTOR").post("/doctor/slots/78/block", data={
        "schedule_date": "2026-11-25", "calendar_view": "day",
        "csrf_token": "csrf-test-token",
    })
    assert response.status_code == 302
    assert calls[0][0:2] == ("POST", "/doctors/me/slots/78/block")
    assert calls[0][2]["json"]["reason"] == "Blocked by doctor"
