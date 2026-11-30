"""Architecture/contract regression tests for the Milestone 6 integration."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def test_reschedule_state_machine_contains_forward_and_recovery_paths():
    template = read("cloudformation/appointments.yaml")
    for state in (
        '"ReserveTarget"', '"UpdateAppointment"', '"ReleaseOriginal"',
        '"CompensateTarget"', '"MarkRecoveryRequired"',
    ):
        assert state in template
    worker = read("src/appointments/reschedule_worker/app.py")
    assert "def recover_pending_operations" in worker
    assert "APPOINTMENT_UPDATED" in worker
    assert "TARGET_RESERVED" in worker
    assert "RESCHEDULE_COMPENSATION" in worker


def test_waitlist_has_fifo_exclusive_hold_and_expiry_contracts():
    api = read("src/appointments/api/app.py")
    processor = read("src/appointments/m6_processor/app.py")
    assert "ORDER BY joined_at,waitlist_entry_id LIMIT 1 FOR UPDATE" in processor
    assert "active_hold_count=active_hold_count+1" in processor
    assert "def expire_offers" in processor
    assert "waitlist/max_active_per_patient" in api
    assert "waitlist/hold_minutes" in processor
    assert "status='DECLINED'" in api


def test_notifications_use_outbox_sqs_sns_and_deterministic_reminders():
    template = read("cloudformation/appointments.yaml")
    processor = read("src/appointments/m6_processor/app.py")
    publisher = read("src/appointments/outbox_publisher/app.py")
    assert "NotificationQueue" in template and "NotificationDeadLetterQueue" in template
    assert "AWS::SNS::Topic" in template
    assert "sns.publish" in processor
    assert "uuid.uuid5" in processor
    assert "AppointmentReminderDue" in processor
    assert "events.put_events" in publisher


def test_network_has_private_endpoints_for_m6_without_nat():
    network = read("cloudformation/network.yaml")
    assert "StepFunctionsVpcEndpoint" in network
    assert "CloudWatchMetricsVpcEndpoint" in network
    assert "SnsVpcEndpoint" in network
    assert "SqsVpcEndpoint" in network
    assert "DynamoDBVpcEndpoint" in network
    assert "AWS::EC2::NatGateway" not in network


def test_patient_dashboard_exposes_waitlist_and_reschedule_status():
    dashboard = read("dashboard/app.py")
    detail = read("dashboard/templates/patient_appointment_detail.html")
    waitlists = read("dashboard/templates/patient_waitlists.html")
    operation = read("dashboard/templates/patient_reschedule_operation.html")
    assert "patient_reschedule_operation" in dashboard
    assert "reschedule-slots" in dashboard
    assert 'name="target_slot_id"' in detail
    assert "Accept offer" in waitlists
    assert "Queue position" in waitlists
    assert "Operation status" in operation


def test_booking_rules_enforce_one_per_slot_and_three_per_doctor():
    api = read("src/appointments/api/app.py")
    assert "duplicate_count" in api
    assert "a.patient_id = %s" in api
    assert "s.doctor_id = %s" in api
    assert "upcoming appointments with the same doctor" in api
