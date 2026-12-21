"""Architecture/contract regression tests for the Milestone 6 integration."""
import re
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
    assert "while booked_count + active_hold_count < capacity:" in maintenance
    assert "live offer already exists" not in maintenance
    assert "def expire_offers" in maintenance
    assert "waitlist/max_active_per_patient" in api
    assert "waitlist/hold_minutes" in maintenance
    assert "status='DECLINED'" in api


def test_waitlist_join_serializes_with_cancellation_and_requires_full_capacity():
    api = read("src/appointments/api/app.py")
    maintenance = read("src/appointments/appointment_maintenance/app.py")
    join_start = api.index("def join_waitlist")
    join_end = api.index("\ndef leave_waitlist", join_start)
    join_waitlist = api[join_start:join_end]
    assert "FROM slots WHERE slot_id=%s FOR UPDATE" in join_waitlist
    assert "slot currently has bookable capacity" in join_waitlist
    assert '"SlotSeatFreed"' in api
    assert 'if event_type in ("SlotSeatFreed"' in maintenance


def test_notifications_use_outbox_sqs_ses_dashboard_and_deterministic_reminders():
    template = read("cloudformation/appointments.yaml")
    notifications = read("src/appointments/appointment_notifications/app.py")
    publisher = read("src/appointments/outbox_publisher/app.py")
    assert "NotificationQueue" in template and "NotificationDeadLetterQueue" in template
    assert "AWS::SNS::Topic" in template  # retained topics for compatibility
    assert "ses.send_email" in notifications
    assert "user_notifications" in notifications
    assert "EMAIL" in notifications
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
    assert "needs: [deploy-dashboard, deploy-doctor, deploy-appointments]" in workflow
    assert "'phase':'contract'" in workflow or '\"phase\":\"contract\"' in workflow


def test_aws_deployment_is_manual_opt_in_and_retention_stays_safe():
    workflow = read(".github/workflows/deploy.yaml")
    template = read("cloudformation/appointments.yaml")
    assert "workflow_dispatch:" in workflow
    assert "deploy_to_aws:" in workflow
    assert "default: false" in workflow

    deploy_jobs = re.findall(
        r"^  ((?:deploy-[a-z-]+)|contract-database):\n"
        r"    name: .+\n    if: >-\n((?:      .+\n)+)",
        workflow,
        re.MULTILINE,
    )
    assert deploy_jobs
    expected_dependencies = {
        "deploy-network": ["validate"],
        "deploy-data": ["deploy-network"],
        "deploy-auth": ["deploy-data"],
        "deploy-appointments": ["deploy-data", "deploy-auth"],
        "deploy-doctor": ["deploy-auth", "deploy-appointments"],
        "deploy-patient": ["deploy-doctor"],
        "deploy-dashboard": ["deploy-patient", "deploy-appointments"],
        "contract-database": [
            "deploy-dashboard",
            "deploy-doctor",
            "deploy-appointments",
        ],
        "deploy-observability": [
            "deploy-appointments",
            "deploy-dashboard",
            "deploy-auth",
            "deploy-doctor",
            "deploy-patient",
        ],
    }
    assert {name for name, _ in deploy_jobs} == set(expected_dependencies)
    for name, condition_lines in deploy_jobs:
        condition = " ".join(
            line.strip() for line in condition_lines.splitlines()
        )
        assert condition.startswith("always()")
        assert "github.event_name == 'push'" in condition
        assert "github.event_name == 'workflow_dispatch'" in condition
        assert "inputs.deploy_to_aws" in condition
        assert "github.ref == 'refs/heads/main'" in condition
        assert "startsWith(github.ref, 'refs/heads/feature/')" in condition
        assert "startsWith(github.ref, 'refs/heads/fix/')" in condition
        for dependency in expected_dependencies[name]:
            assert f"needs.{dependency}.result == 'success'" in condition
    jobs = workflow.split("jobs:\n", 1)[1]
    job_count = len(
        re.findall(r"^  (?!validate:)[a-z][a-z0-9-]+:$", jobs, re.MULTILINE)
    )
    gated_job_count = len(
        re.findall(
            r"^    if: >-$",
            jobs,
            re.MULTILINE,
        )
    )
    assert gated_job_count == job_count

    appointments_deploy = workflow[
        workflow.index("  deploy-appointments:"):
        workflow.index("\n  deploy-observability:")
    ]
    assert "RetentionCleanupDryRun=true" in appointments_deploy
    assert "PublishedOutboxCleanupEnabled=false" in appointments_deploy
    assert "RetentionCleanupDryRun:\n    Type: String\n    Default: 'true'" in template
    assert "PublishedOutboxCleanupEnabled:\n    Type: String\n    Default: 'false'" in template


def test_dashboard_bootstrap_uses_amazon_linux_minimal_curl_without_package_conflict():
    template = read("cloudformation/dashboard.yaml")
    install_block = template.split("dnf install -y --allowerasing", 1)[1].split(
        "mkdir -p /opt/medislot/dashboard/flask_session", 1
    )[0]
    assert "python3.12" in install_block
    assert "nginx" in install_block
    assert "unzip" in install_block
    assert "curl" not in install_block


def test_dashboard_ssm_deploy_bootstraps_missing_service_before_restarting_it():
    workflow = read(".github/workflows/deploy.yaml")
    start = workflow.index(
        "- name: Deploy the new dashboard package to the running EC2 instance"
    )
    end = workflow.index("\n  deploy-appointments:", start)
    deploy_step = workflow[start:end]

    assert "PROJECT_NAME: ${{ steps.config.outputs.project_name }}" in deploy_step
    assert "ENVIRONMENT: ${{ steps.config.outputs.environment }}" in deploy_step
    assert "API_BASE_URL: ${{ steps.api.outputs.api_base_url }}" in deploy_step
    assert "dnf install -y --allowerasing python3.12 python3.12-pip nginx unzip" in deploy_step
    assert "aws ssm get-parameter" in deploy_step
    assert "cat > /etc/systemd/system/medislot-dashboard.service" in deploy_step
    assert "cat > /etc/nginx/conf.d/medislot.conf" in deploy_step
    assert "test -f /etc/systemd/system/medislot-dashboard.service" not in deploy_step
    assert "systemctl restart medislot-dashboard" in deploy_step
    assert "curl -fsS http://127.0.0.1:8000/healthz" in deploy_step


def test_slot_reactivation_route_is_wired_to_authenticated_scheduling_lambda():
    doctor_template = read("cloudformation/doctor.yaml")
    slot_api = read("src/doctor/slots/app.py")
    assert "RouteKey: 'POST /doctor/slots/{slotId}/reactivate'" in doctor_template
    assert "def reactivate_slot(" in slot_api
    assert 'normalized_path.endswith("/reactivate")' in slot_api


def test_reminder_dispatch_has_catchup_window_and_deterministic_dedupe():
    notifications = read("src/appointments/appointment_notifications/app.py")
    assert "timedelta(minutes=30)" in notifications
    assert "uuid.uuid5" in notifications
    assert "INSERT IGNORE INTO outbox_events" in notifications


def test_reschedule_recovery_restarts_stale_initiated_operations():
    worker = read("src/appointments/reschedule_worker/app.py")
    template = read("cloudformation/appointments.yaml")
    assert "def recover_initiated_operation" in worker
    assert "'INITIATED'" in worker
    assert "'APPOINTMENT_UPDATED'" in worker
    assert "def claim_pending_operations" in worker
    assert "states:StartExecution" in template
    assert "states:DescribeExecution" in template


def test_infrastructure_has_safer_database_and_dashboard_access_defaults():
    data = read("cloudformation/data.yaml")
    network = read("cloudformation/network.yaml")
    workflow = read(".github/workflows/deploy.yaml")
    assert "BackupRetentionPeriod: 1" in data
    assert "PointInTimeRecoveryEnabled: true" in data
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
    assert "EMAIL: ${{ secrets.EMAIL }}" in workflow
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


def test_notification_dashboard_endpoints_are_exposed_through_authenticated_api_gateway_routes():
    template = read("cloudformation/appointments.yaml")
    api = read("src/appointments/api/app.py")
    dashboard = read("dashboard/app.py")

    for route in (
        "GET /notifications",
        "POST /notifications/read-all",
        "POST /notifications/{notificationId}/read",
    ):
        assert route in template
    assert "AuthorizationType: CUSTOM" in template
    assert 'path == "/notifications"' in api
    assert 'path == "/notifications/read-all"' in api
    assert 'path.endswith("/read")' in api
    assert '"/notifications"' in dashboard
    assert '"/notifications/read-all"' in dashboard


def test_past_slot_waitlists_are_expired_and_offered_holds_are_released():
    maintenance = read("src/appointments/appointment_maintenance/app.py")
    assert "def expire_past_slot_waitlists" in maintenance
    assert "s.start_at<=%s OR s.status<>'OPEN'" in maintenance
    assert "SET status='EXPIRED'" in maintenance
    assert "SET active_hold_count=active_hold_count-1" in maintenance
    assert "PastSlotWaitlistEntriesExpired" in maintenance
    assert "past_slot_waitlist_expiry" in maintenance


def test_patient_waitlist_listing_only_returns_upcoming_open_slots():
    api = read("src/appointments/api/app.py")
    start = api.index("def list_patient_waitlists")
    end = api.index("def respond_to_waitlist_offer", start)
    query = api[start:end]
    assert "s.start_at > %s" in query
    assert "s.status='OPEN'" in query
    assert "(patient_id, now_ist())" in query


def test_appointment_history_returns_consultation_catalogue_and_duration():
    api = read("src/appointments/api/app.py")
    start = api.index("def list_appointments")
    end = api.index("def refund_percentage", start)
    query = api[start:end]
    assert "ctc.type_name AS consultation_type" in query
    assert "ctc.duration_minutes AS duration_minutes" in query
    assert "INNER JOIN consultation_type_catalogue ctc" in query
    assert "reschedule_history" in query


def test_reschedule_reconciles_waitlist_for_target_slot():
    worker = read("src/appointments/reschedule_worker/app.py")
    assert "Resolve your existing waitlist offer for the target slot" in worker
    assert "SET status='CANCELLED', cancelled_at=NOW()" in worker
    assert "WHERE patient_id=%s AND slot_id=%s AND status='WAITING'" in worker


def test_patient_appointment_and_reschedule_views_show_full_consultation_details():
    history = read("dashboard/templates/patient_appointments.html")
    detail = read("dashboard/templates/patient_appointment_detail.html")
    css = read("dashboard/static/css/style.css")
    assert "appointment.consultation_type" in history
    assert "appointment.duration_minutes" in history
    assert "appointment.consultation_description" in detail
    assert "appointment.reschedule_history" in detail
    assert "reschedule-slot-grid" in detail
    assert ".reschedule-slot-card" in css
    assert ".appointment-detail-sections" in css
