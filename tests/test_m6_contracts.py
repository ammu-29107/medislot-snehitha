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
    maintenance = read("src/appointments/appointment_maintenance/app.py")
    assert "ORDER BY joined_at,waitlist_entry_id LIMIT 1 FOR UPDATE" in maintenance
    assert "active_hold_count=active_hold_count+1" in maintenance
    assert "def expire_offers" in maintenance
    assert "waitlist/max_active_per_patient" in api
    assert "waitlist/hold_minutes" in maintenance
    assert "status='DECLINED'" in api


def test_notifications_use_outbox_sqs_ses_dashboard_and_deterministic_reminders():
    template = read("cloudformation/appointments.yaml")
    notifications = read("src/appointments/appointment_notifications/app.py")
    publisher = read("src/appointments/outbox_publisher/app.py")
    assert "NotificationQueue" in template and "NotificationDeadLetterQueue" in template
    assert "AWS::SNS::Topic" in template  # retained topics for compatibility
    assert "ses.send_email" in notifications
    assert "user_notifications" in notifications
    assert "SES_FROM_EMAIL" in notifications
    assert "uuid.uuid5" in notifications
    assert "AppointmentReminderDue" in notifications
    assert "events.put_events" in publisher
    assert "ReportBatchItemFailures" in template
    assert "APPOINTMENT_CONFIRMED" in template
    assert "AppointmentBooked" in template
    assert "WaitlistHoldOfferIssued" in template
    assert "AppointmentNoShow" in template


def test_network_has_private_endpoints_for_m6_without_nat():
    network = read("cloudformation/network.yaml")
    assert "StepFunctionsVpcEndpoint" in network
    assert "CloudWatchMetricsVpcEndpoint" in network
    assert "SnsVpcEndpoint" in network
    assert "SesApiVpcEndpoint" in network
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



def test_appointment_lambdas_have_single_clear_responsibilities():
    template = read("cloudformation/appointments.yaml")
    maintenance = read("src/appointments/appointment_maintenance/app.py")
    notifications = read("src/appointments/appointment_notifications/app.py")
    workflow = read(".github/workflows/deploy.yaml")

    assert "m6_processor" not in workflow
    assert "M6Processor" not in template
    assert "def promote_next" in maintenance
    assert "def expire_offers" in maintenance
    assert "def process_no_shows" in maintenance
    assert "def process_notification" not in maintenance
    assert "def process_notification" in notifications
    assert "def dispatch_reminders" in notifications
    assert "def promote_next" not in notifications
    assert "!GetAtt AppointmentMaintenanceFunction.Arn" in template
    assert "!GetAtt AppointmentNotificationsFunction.Arn" in template


def test_appointment_lifecycle_matches_frozen_pdf_and_no_show_rule():
    schema = read("database/schema.sql")
    migration = read("src/database/schema_apply.py")
    api = read("src/appointments/api/app.py")
    maintenance = read("src/appointments/appointment_maintenance/app.py")
    doctor_maintenance = read("src/doctor/slot_maintenance/app.py")
    day_view = read("src/doctor/day_view/app.py")
    assert "'CHECKED_IN'" not in schema
    assert "'PRESENT'" not in schema
    assert "CHECKED_IN" not in api
    assert "def mark_appointment_no_show" in api
    assert "def complete_appointment" in api
    assert "timedelta(minutes=30)" in maintenance
    assert "NO_SHOW" not in doctor_maintenance
    assert "CHECKED_IN" not in day_view
    assert "CHECKED_IN" in migration  # one-time compatibility migration only


def test_database_lifecycle_migration_is_expand_then_contract():
    migration = read("src/database/schema_apply.py")
    workflow = read(".github/workflows/deploy.yaml")
    assert 'phase", "expand"' in migration
    assert 'phase == "contract"' in migration
    assert "contract_appointment_status_enum" in migration
    assert "ensure_schedule_and_attendance_schema(cursor)" in migration
    assert "needs: [deploy-dashboard, deploy-doctor]" in workflow
    assert "'phase':'contract'" in workflow or '\"phase\":\"contract\"' in workflow


def test_reminder_dispatch_has_catchup_window_and_deterministic_dedupe():
    notifications = read("src/appointments/appointment_notifications/app.py")
    assert "timedelta(minutes=30)" in notifications
    assert "uuid.uuid5" in notifications
    assert "INSERT IGNORE INTO outbox_events" in notifications


def test_reschedule_recovery_restarts_stale_initiated_operations():
    worker = read("src/appointments/reschedule_worker/app.py")
    template = read("cloudformation/appointments.yaml")
    assert "def recover_initiated_operation" in worker
    assert "'INITIATED','APPOINTMENT_UPDATED'" in worker
    assert "states:StartExecution" in template
    assert "states:DescribeExecution" in template


def test_infrastructure_has_safer_database_and_dashboard_access_defaults():
    data = read("cloudformation/data.yaml")
    network = read("cloudformation/network.yaml")
    workflow = read(".github/workflows/deploy.yaml")
    assert "BackupRetentionPeriod: 1" in data
    assert "DeletionProtection: true" in data
    assert "DeletionPolicy: Snapshot" in data
    assert "UpdateReplacePolicy: Snapshot" in data
    dashboard_sg = network.split("  DashboardSecurityGroup:", 1)[1].split("  SsmVpcEndpoint:", 1)[0]
    assert "FromPort: 22" not in dashboard_sg
    assert "JWT_SIGNING_SECRET must contain at least 32 characters" in workflow


def test_dashboard_notifications_are_role_scoped_and_readable():
    schema = read("database/schema.sql")
    api = read("src/appointments/api/app.py")
    dashboard = read("dashboard/app.py")
    assert "CREATE TABLE IF NOT EXISTS user_notifications" in schema
    assert 'path == "/notifications"' in api
    assert 'path == "/notifications/read-all"' in api
    assert "user_role=%s AND user_id=%s" in api
    assert '@app.route("/notifications")' in dashboard
    assert "notifications.html" in dashboard


def test_ses_dispatch_handles_missing_email_and_stable_event_identity():
    notifications = read("src/appointments/appointment_notifications/app.py")
    assert '"SKIPPED_NO_EMAIL"' in notifications
    assert "RECIPIENT_EMAIL_MISSING" in notifications
    assert "record_dispatch_error" in notifications
    assert "def stable_event_identity" in notifications
    assert "hashlib.sha256" in notifications
    assert "str(uuid.uuid4())" not in notifications
    assert "SES delivers notifications" not in notifications
    assert "sns.publish" not in notifications


def test_waitlist_join_creates_patient_confirmation_outbox_event():
    api = read("src/appointments/api/app.py")
    notifications = read("src/appointments/appointment_notifications/app.py")
    template = read("cloudformation/appointments.yaml")
    assert '"WaitlistJoined"' in api
    assert '"waitlist_entry_id": waitlist_entry_id' in api
    assert '"WaitlistJoined"' in notifications
    assert "Waitlist registration confirmed" in notifications
    assert "WaitlistJoined" in template


def test_ses_sender_identity_is_managed_by_cloudformation():
    template = read("cloudformation/appointments.yaml")
    workflow = read(".github/workflows/deploy.yaml")
    assert "Type: AWS::SES::EmailIdentity" in template
    assert "EmailIdentity: !Ref SesFromEmail" in template
    assert "SES_FROM_EMAIL: ${{ vars.SES_FROM_EMAIL }}" in workflow
    assert "CloudFormation will create the SES identity" in workflow


def test_waitlist_rejects_booked_patients_and_duplicate_active_entries():
    api = read("src/appointments/api/app.py")
    assert "already booked this slot and cannot join its waitlist" in api
    assert "already joined the waitlist for this slot" in api
    assert "INNER JOIN consultation_type_catalogue ctc" in api
    assert "ctc.type_name AS consultation_type" in api
    assert "NOT EXISTS (" in api
    assert "a.patient_id=w.patient_id AND a.slot_id=w.slot_id" in api


def test_waitlist_promotion_skips_patients_who_already_booked_slot():
    maintenance = read("src/appointments/appointment_maintenance/app.py")
    assert "SELECT appointment_id FROM appointments" in maintenance
    assert "SET status='CANCELLED', cancelled_at=%s" in maintenance
