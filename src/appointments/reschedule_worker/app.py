
import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pymysql

logger = logging.getLogger()
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ssm = boto3.client("ssm")
cloudwatch = boto3.client("cloudwatch")
stepfunctions = boto3.client("stepfunctions")
RESCHEDULE_STATE_MACHINE_ARN = os.getenv("RESCHEDULE_STATE_MACHINE_ARN", "")
MAX_RECOVERY_ATTEMPTS = max(1, int(os.getenv("RESCHEDULE_MAX_RECOVERY_ATTEMPTS", "10")))
RECOVERY_LEASE_SECONDS = max(60, int(os.getenv("RESCHEDULE_RECOVERY_LEASE_SECONDS", "180")))
RECOVERY_STALE_MINUTES = max(1, int(os.getenv("RESCHEDULE_RECOVERY_STALE_MINUTES", "10")))
RECOVERY_BATCH_SIZE = 10

DB_HOST = os.environ["DB_HOST"]
DB_NAME = os.getenv("DB_NAME", "medislot")
DB_USER = os.environ["DB_USER"]
DB_PASSWORD_PARAMETER = os.environ["DB_PASSWORD_PARAMETER"]

IST = ZoneInfo("Asia/Kolkata")


def publish_metric(name):
    cloudwatch.put_metric_data(
        Namespace="MediSlot",
        MetricData=[{"MetricName": name, "Value": 1, "Unit": "Count"}],
    )


def publish_metric_safely(name):
    try:
        publish_metric(name)
    except Exception:
        logger.exception("Could not publish CloudWatch metric %s", name)

def now_ist():
    return datetime.now(IST).replace(tzinfo=None)


def get_connection():
    password = ssm.get_parameter(
        Name=DB_PASSWORD_PARAMETER,
        WithDecryption=True,
    )["Parameter"]["Value"]

    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=password,
        database=DB_NAME,
        port=int(os.getenv("DB_PORT", "3306")),
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=5,
        read_timeout=25,
        write_timeout=25,
        autocommit=False,
        charset="utf8mb4",
    )


def enqueue_slot_inventory(cursor, slot_id):
    cursor.execute(
        """
        UPDATE slots
        SET inventory_version = inventory_version + 1
        WHERE slot_id = %s
        """,
        (slot_id,),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"Slot {slot_id} inventory version update failed")

    cursor.execute(
        "SELECT inventory_version FROM slots WHERE slot_id = %s",
        (slot_id,),
    )
    version = int(cursor.fetchone()["inventory_version"])

    cursor.execute(
        """
        INSERT INTO slot_inventory_outbox (slot_id, slot_version)
        VALUES (%s, %s)
        """,
        (slot_id, version),
    )


def get_operation(cursor, operation_id):
    cursor.execute(
        """
        SELECT *
        FROM reschedule_operations
        WHERE operation_id = %s
        FOR UPDATE
        """,
        (operation_id,),
    )
    operation = cursor.fetchone()

    if not operation:
        raise ValueError("Reschedule operation not found")

    return operation


def reserve_target(operation_id):
    connection = get_connection()

    try:
        with connection.cursor() as cursor:
            op = get_operation(cursor, operation_id)

            if op["status"] in (
                "TARGET_RESERVED",
                "APPOINTMENT_UPDATED",
                "ORIGINAL_SLOT_RELEASED",
                "COMPLETED",
            ):
                connection.commit()
                return {"operation_id": operation_id, "status": op["status"]}

            if op["status"] != "INITIATED":
                raise RuntimeError(
                    f"Cannot reserve target from state {op['status']}"
                )

            cursor.execute(
                """
                SELECT
                    a.appointment_id,
                    a.patient_id,
                    a.slot_id,
                    a.status AS appointment_status,
                    original.start_at AS original_start,
                    original.doctor_id AS original_doctor,
                    original.consultation_type_id AS original_type
                FROM appointments a
                INNER JOIN slots original ON original.slot_id = a.slot_id
                WHERE a.appointment_id = %s
                FOR UPDATE
                """,
                (op["appointment_id"],),
            )
            appointment = cursor.fetchone()

            if not appointment:
                raise RuntimeError("Appointment no longer exists")

            if (
                int(appointment["patient_id"]) != int(op["patient_id"])
                or int(appointment["slot_id"]) != int(op["original_slot_id"])
                or appointment["appointment_status"] != "CONFIRMED"
            ):
                raise RuntimeError("Appointment changed before reschedule")

            cutoff_hours = int(ssm.get_parameter(Name=f"/{os.getenv('PROJECT_NAME', 'medislot')}/{os.getenv('ENVIRONMENT', 'dev')}/reschedule/cutoff_hours")["Parameter"]["Value"])
            if appointment["original_start"] <= now_ist() + timedelta(hours=cutoff_hours):
                raise RuntimeError("Rescheduling is not allowed within the configured cutoff")

            cursor.execute(
                """
                SELECT COUNT(*) AS total
                FROM appointment_reschedule_history
                WHERE appointment_id = %s
                """,
                (op["appointment_id"],),
            )
            max_reschedules = int(ssm.get_parameter(Name=f"/{os.getenv('PROJECT_NAME', 'medislot')}/{os.getenv('ENVIRONMENT', 'dev')}/reschedule/max_attempts")["Parameter"]["Value"])
            if int(cursor.fetchone()["total"]) >= max_reschedules:
                raise RuntimeError("Maximum reschedule count reached")

            cursor.execute(
                """
                SELECT
                    slot_id, doctor_id, consultation_type_id,
                    start_at, capacity, booked_count,
                    active_hold_count, status
                FROM slots
                WHERE slot_id = %s
                FOR UPDATE
                """,
                (op["target_slot_id"],),
            )
            target = cursor.fetchone()

            if not target:
                raise RuntimeError("Target slot not found")

            if int(target["slot_id"]) == int(op["original_slot_id"]):
                raise RuntimeError("Target slot must differ from original slot")

            if target["status"] != "OPEN":
                raise RuntimeError("Target slot is not open")

            if target["start_at"] <= now_ist():
                raise RuntimeError("Target slot must be in the future")

            if (
                int(target["doctor_id"]) != int(appointment["original_doctor"])
                or int(target["consultation_type_id"])
                != int(appointment["original_type"])
            ):
                raise RuntimeError(
                    "Target slot must match the original doctor and consultation type"
                )

            cursor.execute(
                """
                SELECT w.waitlist_entry_id
                FROM waitlist_entries w
                INNER JOIN waitlist_offers o
                  ON o.waitlist_entry_id=w.waitlist_entry_id
                 AND o.status='PENDING'
                WHERE w.patient_id=%s AND w.slot_id=%s
                  AND w.status='OFFERED'
                LIMIT 1
                FOR UPDATE
                """,
                (op["patient_id"], op["target_slot_id"]),
            )
            if cursor.fetchone():
                raise RuntimeError(
                    "Resolve your existing waitlist offer for the target slot before rescheduling"
                )

            if (
                int(target["booked_count"])
                + int(target["active_hold_count"])
                >= int(target["capacity"])
            ):
                raise RuntimeError("Target slot has no available capacity")

            cursor.execute(
                """
                UPDATE slots
                SET active_hold_count = active_hold_count + 1
                WHERE slot_id = %s
                  AND status = 'OPEN'
                  AND booked_count + active_hold_count < capacity
                """,
                (op["target_slot_id"],),
            )

            if cursor.rowcount != 1:
                raise RuntimeError("Target slot reservation lost a concurrency race")

            enqueue_slot_inventory(cursor, int(op["target_slot_id"]))

            cursor.execute(
                """
                UPDATE reschedule_operations
                SET status = 'TARGET_RESERVED',
                    target_reserved_at = NOW(),
                    last_error = NULL
                WHERE operation_id = %s
                  AND status = 'INITIATED'
                """,
                (operation_id,),
            )

        connection.commit()
        return {"operation_id": operation_id, "status": "TARGET_RESERVED"}

    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def update_appointment(operation_id):
    connection = get_connection()

    try:
        with connection.cursor() as cursor:
            op = get_operation(cursor, operation_id)

            if op["status"] in (
                "APPOINTMENT_UPDATED",
                "ORIGINAL_SLOT_RELEASED",
                "COMPLETED",
            ):
                connection.commit()
                return {"operation_id": operation_id, "status": op["status"]}

            if op["status"] != "TARGET_RESERVED":
                raise RuntimeError(
                    f"Cannot update appointment from state {op['status']}"
                )

            cursor.execute(
                """
                SELECT appointment_id, patient_id, slot_id, status
                FROM appointments
                WHERE appointment_id = %s
                FOR UPDATE
                """,
                (op["appointment_id"],),
            )
            appointment = cursor.fetchone()

            if (
                not appointment
                or int(appointment["patient_id"]) != int(op["patient_id"])
                or int(appointment["slot_id"]) != int(op["original_slot_id"])
                or appointment["status"] != "CONFIRMED"
            ):
                raise RuntimeError("Appointment changed before update")

            cursor.execute(
                """
                SELECT active_hold_count
                FROM slots
                WHERE slot_id = %s
                FOR UPDATE
                """,
                (op["target_slot_id"],),
            )
            target = cursor.fetchone()

            if not target or int(target["active_hold_count"]) < 1:
                raise RuntimeError("Target reservation is missing")

            cursor.execute(
                """
                UPDATE slots
                SET active_hold_count = active_hold_count - 1,
                    booked_count = booked_count + 1
                WHERE slot_id = %s
                  AND active_hold_count > 0
                  AND booked_count + 1 <= capacity
                """,
                (op["target_slot_id"],),
            )

            if cursor.rowcount != 1:
                raise RuntimeError("Could not convert target hold to booking")

            enqueue_slot_inventory(cursor, int(op["target_slot_id"]))

            cursor.execute(
                """
                SELECT COUNT(*) AS total
                FROM appointment_reschedule_history
                WHERE appointment_id = %s
                """,
                (op["appointment_id"],),
            )
            reschedule_number = int(cursor.fetchone()["total"]) + 1

            max_reschedules = int(ssm.get_parameter(Name=f"/{os.getenv('PROJECT_NAME', 'medislot')}/{os.getenv('ENVIRONMENT', 'dev')}/reschedule/max_attempts")["Parameter"]["Value"])
            if reschedule_number > max_reschedules:
                raise RuntimeError("Maximum reschedule count reached")

            cursor.execute(
                """
                UPDATE appointments
                SET slot_id = %s
                WHERE appointment_id = %s
                  AND slot_id = %s
                  AND status = 'CONFIRMED'
                """,
                (
                    op["target_slot_id"],
                    op["appointment_id"],
                    op["original_slot_id"],
                ),
            )

            if cursor.rowcount != 1:
                raise RuntimeError("Appointment update failed")

            # If the patient was waiting for this same target slot, the
            # successful reschedule now fulfils that intent. Remove the stale
            # queue entry so it cannot later receive a redundant offer.
            cursor.execute(
                """
                UPDATE waitlist_entries
                SET status='CANCELLED', cancelled_at=NOW()
                WHERE patient_id=%s AND slot_id=%s AND status='WAITING'
                """,
                (op["patient_id"], op["target_slot_id"]),
            )

            cursor.execute(
                """
                INSERT INTO appointment_reschedule_history (
                    appointment_id,
                    previous_slot_id,
                    new_slot_id,
                    rescheduled_by_role,
                    rescheduled_by_id,
                    reschedule_number,
                    reason
                )
                VALUES (%s, %s, %s, 'PATIENT', %s, %s, %s)
                """,
                (
                    op["appointment_id"],
                    op["original_slot_id"],
                    op["target_slot_id"],
                    op["patient_id"],
                    reschedule_number,
                    op["reason"],
                ),
            )

            cursor.execute(
                """
                UPDATE reschedule_operations
                SET status = 'APPOINTMENT_UPDATED',
                    appointment_updated_at = NOW(),
                    last_error = NULL
                WHERE operation_id = %s
                  AND status = 'TARGET_RESERVED'
                """,
                (operation_id,),
            )

        connection.commit()
        return {"operation_id": operation_id, "status": "APPOINTMENT_UPDATED"}

    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def release_original(operation_id):
    connection = get_connection()

    try:
        with connection.cursor() as cursor:
            op = get_operation(cursor, operation_id)

            if op["status"] in (
                "ORIGINAL_SLOT_RELEASED",
                "COMPLETED",
            ):
                connection.commit()
                return {
                    "operation_id": operation_id,
                    "status": op["status"],
                }

            if op["status"] not in ("APPOINTMENT_UPDATED", "RECOVERY_REQUIRED"):
                raise RuntimeError(
                    f"Cannot release original slot from state {op['status']}"
                )

            cursor.execute(
                """
                SELECT slot_id
                FROM appointments
                WHERE appointment_id = %s
                FOR UPDATE
                """,
                (op["appointment_id"],),
            )
            appointment = cursor.fetchone()

            if (
                not appointment
                or int(appointment["slot_id"]) != int(op["target_slot_id"])
            ):
                raise RuntimeError(
                    "Appointment is not on target slot; refusing original release"
                )

            cursor.execute(
                """
                UPDATE slots
                SET booked_count = booked_count - 1
                WHERE slot_id = %s
                  AND booked_count > 0
                """,
                (op["original_slot_id"],),
            )

            if cursor.rowcount != 1:
                raise RuntimeError("Original slot booking count is inconsistent")

            enqueue_slot_inventory(cursor, int(op["original_slot_id"]))
            cursor.execute(
                """
                INSERT INTO outbox_events (event_uuid, aggregate_type, aggregate_id, event_type, payload, status)
                VALUES (%s, 'SLOT', %s, 'SlotSeatFreed', %s, 'PENDING')
                """,
                (
                    str(uuid.uuid4()),
                    str(op["original_slot_id"]),
                    json.dumps({"slot_id": int(op["original_slot_id"]), "reason": "RESCHEDULED"}),
                ),
            )

            cursor.execute(
                """
                UPDATE reschedule_operations
                SET status = 'ORIGINAL_SLOT_RELEASED',
                    original_slot_released_at = NOW(),
                    last_error = NULL
                WHERE operation_id = %s
                  AND status = 'APPOINTMENT_UPDATED'
                """,
                (operation_id,),
            )

        connection.commit()
        return {
            "operation_id": operation_id,
            "status": "ORIGINAL_SLOT_RELEASED",
        }

    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def complete_operation(operation_id):
    connection = get_connection()

    try:
        with connection.cursor() as cursor:
            op = get_operation(cursor, operation_id)

            if op["status"] == "COMPLETED":
                connection.commit()
                return {"operation_id": operation_id, "status": "COMPLETED"}

            if op["status"] != "ORIGINAL_SLOT_RELEASED":
                raise RuntimeError("Operation is not ready to complete")

            cursor.execute(
                """
                UPDATE reschedule_operations
                SET status = 'COMPLETED',
                    completed_at = NOW(),
                    last_error = NULL
                WHERE operation_id = %s
                  AND status = 'ORIGINAL_SLOT_RELEASED'
                """,
                (operation_id,),
            )

            cursor.execute("SELECT doctor_id FROM slots WHERE slot_id=%s", (op["target_slot_id"],))
            doctor_id = int(cursor.fetchone()["doctor_id"])
            cursor.execute(
                """
                INSERT INTO outbox_events (event_uuid, aggregate_type, aggregate_id, event_type, payload, status)
                VALUES (%s, 'APPOINTMENT', %s, 'AppointmentRescheduled', %s, 'PENDING')
                """,
                (operation_id, str(op["appointment_id"]), json.dumps({
                    "operation_id": operation_id, "appointment_id": int(op["appointment_id"]),
                    "patient_id": int(op["patient_id"]), "doctor_id": doctor_id,
                    "old_slot_id": int(op["original_slot_id"]), "new_slot_id": int(op["target_slot_id"]),
                    "occurred_at": now_ist().isoformat(),
                })),
            )

        connection.commit()
        publish_metric_safely("ReschedulesSucceeded")
        return {"operation_id": operation_id, "status": "COMPLETED"}

    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def compensate_target(operation_id):
    connection = get_connection()

    try:
        with connection.cursor() as cursor:
            op = get_operation(cursor, operation_id)

            if op["status"] in ("FAILED", "COMPLETED", "ORIGINAL_SLOT_RELEASED", "MANUAL_REVIEW"):
                connection.commit()
                return {"operation_id": operation_id, "status": op["status"]}

            # If the appointment update committed but Lambda timed out before
            # returning, rolling back the target would leave the patient with
            # an invalid appointment. Preserve the target and resume forward.
            if op["status"] in ("APPOINTMENT_UPDATED", "RECOVERY_REQUIRED"):
                cursor.execute(
                    "UPDATE reschedule_operations "
                    "SET status='RECOVERY_REQUIRED', "
                    "recovery_attempts=recovery_attempts+1, "
                    "last_error='Appointment moved; original slot release requires recovery' "
                    "WHERE operation_id=%s",
                    (operation_id,),
                )
                connection.commit()
                return {"operation_id": operation_id, "status": "RECOVERY_REQUIRED"}

            if op["status"] in ("TARGET_RESERVED", "COMPENSATING"):
                cursor.execute(
                    """
                    UPDATE slots
                    SET active_hold_count = active_hold_count - 1
                    WHERE slot_id = %s
                      AND active_hold_count > 0
                    """,
                    (op["target_slot_id"],),
                )

                if cursor.rowcount != 1:
                    raise RuntimeError("Could not release target reservation")

                enqueue_slot_inventory(cursor, int(op["target_slot_id"]))
                cursor.execute(
                    """INSERT INTO outbox_events
                       (event_uuid,aggregate_type,aggregate_id,event_type,payload,status)
                       VALUES (%s,'SLOT',%s,'SlotSeatFreed',%s,'PENDING')""",
                    (
                        str(uuid.uuid4()),
                        str(op["target_slot_id"]),
                        json.dumps({"slot_id": int(op["target_slot_id"]), "reason": "RESCHEDULE_COMPENSATION", "operation_id": operation_id}),
                    ),
                )

            cursor.execute(
                """
                UPDATE reschedule_operations
                SET status = 'FAILED',
                    compensation_attempts = compensation_attempts + 1,
                    last_error = 'Target reservation compensated'
                WHERE operation_id = %s
                  AND status IN ('INITIATED', 'TARGET_RESERVED', 'COMPENSATING')
                """,
                (operation_id,),
            )

        connection.commit()
        if op["status"] in ("TARGET_RESERVED", "COMPENSATING"):
            publish_metric_safely("ReschedulesCompensated")
        return {"operation_id": operation_id, "status": "FAILED"}

    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()



def mark_recovery_required(operation_id, error):
    """Move a forward-recovery operation into RECOVERY_REQUIRED."""
    connection = get_connection()
    result_status = "RECOVERY_REQUIRED"
    try:
        with connection.cursor() as cursor:
            op = get_operation(cursor, operation_id)
            if op["status"] == "MANUAL_REVIEW":
                connection.commit()
                return {"operation_id": operation_id, "status": "MANUAL_REVIEW"}
            if op["status"] not in (
                "APPOINTMENT_UPDATED", "RECOVERY_REQUIRED", "ORIGINAL_SLOT_RELEASED"
            ):
                connection.commit()
                return {"operation_id": operation_id, "status": op["status"]}

            next_attempt = int(op.get("recovery_attempts") or 0) + 1
            # ORIGINAL_SLOT_RELEASED must remain distinguishable: retry only
            # completion/outbox finalization, never decrement the old seat again.
            if op["status"] == "ORIGINAL_SLOT_RELEASED":
                result_status = "ORIGINAL_SLOT_RELEASED"
            if next_attempt >= MAX_RECOVERY_ATTEMPTS:
                result_status = "MANUAL_REVIEW"
            cursor.execute(
                """
                UPDATE reschedule_operations
                SET status=%s, recovery_attempts=%s, last_error=%s,
                    recovery_claim_token=NULL, recovery_claimed_until=NULL
                WHERE operation_id=%s
                """,
                (result_status, next_attempt, str(error)[:4000], operation_id),
            )
        connection.commit()
        if result_status == "MANUAL_REVIEW":
            publish_metric_safely("RescheduleRecoveryManualReview")
        return {"operation_id": operation_id, "status": result_status}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def record_recovery_failure(operation_id, error, claim_token=None):
    """Record a failed recovery attempt without changing compensation/forward direction."""
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            op = get_operation(cursor, operation_id)
            if op["status"] in ("FAILED", "COMPLETED", "MANUAL_REVIEW"):
                connection.commit()
                return {"operation_id": operation_id, "status": op["status"]}
            if claim_token and op.get("recovery_claim_token") != claim_token:
                connection.commit()
                return {"operation_id": operation_id, "status": op["status"], "claim_lost": True}

            next_attempt = int(op.get("recovery_attempts") or 0) + 1
            next_status = "MANUAL_REVIEW" if next_attempt >= MAX_RECOVERY_ATTEMPTS else op["status"]
            compensation_increment = 1 if op["status"] in ("TARGET_RESERVED", "COMPENSATING") else 0
            cursor.execute(
                """
                UPDATE reschedule_operations
                SET status=%s, recovery_attempts=%s,
                    compensation_attempts=compensation_attempts+%s,
                    last_error=%s,
                    recovery_claim_token=NULL, recovery_claimed_until=NULL
                WHERE operation_id=%s
                """,
                (next_status, next_attempt, compensation_increment, str(error)[:4000], operation_id),
            )
        connection.commit()
        if next_status == "MANUAL_REVIEW":
            logger.error("Reschedule operation %s reached MANUAL_REVIEW", operation_id)
            publish_metric_safely("RescheduleRecoveryManualReview")
        return {"operation_id": operation_id, "status": next_status, "recovery_attempts": next_attempt}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _execution_arn(operation_id):
    if not RESCHEDULE_STATE_MACHINE_ARN:
        return None
    return RESCHEDULE_STATE_MACHINE_ARN.replace(":stateMachine:", ":execution:") + ":" + operation_id


def _is_execution_running(operation_id):
    execution_arn = _execution_arn(operation_id)
    if not execution_arn:
        return False
    try:
        return stepfunctions.describe_execution(executionArn=execution_arn).get("status") == "RUNNING"
    except Exception as exc:
        missing = getattr(stepfunctions.exceptions, "ExecutionDoesNotExist", None)
        if missing and isinstance(exc, missing):
            return False
        raise


def recover_initiated_operation(operation_id):
    """Start a committed operation intent using its deterministic execution name."""
    if not RESCHEDULE_STATE_MACHINE_ARN:
        raise RuntimeError("RESCHEDULE_STATE_MACHINE_ARN is not configured")
    execution_arn = _execution_arn(operation_id)
    try:
        result = stepfunctions.start_execution(
            stateMachineArn=RESCHEDULE_STATE_MACHINE_ARN,
            name=operation_id,
            input=json.dumps({"operation_id": operation_id}),
        )
        execution_arn = result["executionArn"]
    except stepfunctions.exceptions.ExecutionAlreadyExists:
        execution = stepfunctions.describe_execution(executionArn=execution_arn)
        if execution.get("status") != "RUNNING":
            connection = get_connection()
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE reschedule_operations
                        SET status='MANUAL_REVIEW',
                            recovery_attempts=recovery_attempts+1,
                            last_error=%s,
                            recovery_claim_token=NULL,
                            recovery_claimed_until=NULL
                        WHERE operation_id=%s AND status='INITIATED'
                        """,
                        ("Prior Step Functions execution is terminal while RDS remains INITIATED; manual reconciliation required.", operation_id),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
            publish_metric_safely("RescheduleRecoveryManualReview")
            return {"operation_id": operation_id, "status": "MANUAL_REVIEW"}

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE reschedule_operations
                SET step_functions_execution_arn=%s,
                    recovery_claim_token=NULL, recovery_claimed_until=NULL
                WHERE operation_id=%s AND status='INITIATED'
                  AND (step_functions_execution_arn IS NULL OR step_functions_execution_arn='')
                """,
                (execution_arn, operation_id),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {"operation_id": operation_id, "status": "EXECUTION_STARTED", "execution_arn": execution_arn}


def claim_pending_operations():
    """Atomically claim stale operations so overlapping schedulers cannot claim the same row."""
    connection = get_connection()
    claimed = []
    try:
        with connection.cursor() as cursor:
            # Each conditional UPDATE is atomic. Concurrent scheduler invocations
            # serialize on the selected row; the second invocation sees the lease
            # and moves on to the next eligible operation. This works without
            # relying on MySQL 8's SKIP LOCKED syntax.
            for _ in range(RECOVERY_BATCH_SIZE):
                token = str(uuid.uuid4())
                cursor.execute(
                    """
                    UPDATE reschedule_operations
                    SET recovery_claim_token=%s,
                        recovery_claimed_until=DATE_ADD(NOW(), INTERVAL %s SECOND),
                        updated_at=updated_at
                    WHERE status IN (
                        'INITIATED','TARGET_RESERVED','COMPENSATING',
                        'APPOINTMENT_UPDATED','RECOVERY_REQUIRED','ORIGINAL_SLOT_RELEASED'
                    )
                      AND updated_at < DATE_SUB(NOW(), INTERVAL %s MINUTE)
                      AND (recovery_claimed_until IS NULL OR recovery_claimed_until < NOW())
                    ORDER BY updated_at
                    LIMIT 1
                    """,
                    (token, RECOVERY_LEASE_SECONDS, RECOVERY_STALE_MINUTES),
                )
                if cursor.rowcount != 1:
                    break

                cursor.execute(
                    """
                    SELECT operation_id, status
                    FROM reschedule_operations
                    WHERE recovery_claim_token=%s
                    """,
                    (token,),
                )
                item = cursor.fetchone()
                if item:
                    claimed.append({**item, "claim_token": token})

        connection.commit()
        return claimed
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def release_recovery_claim(operation_id, claim_token):
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE reschedule_operations
                SET recovery_claim_token=NULL, recovery_claimed_until=NULL,
                    updated_at=updated_at
                WHERE operation_id=%s AND recovery_claim_token=%s
                """,
                (operation_id, claim_token),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        logger.exception("Could not release recovery lease for %s; it will expire", operation_id)
        raise
    finally:
        connection.close()


def recover_pending_operations():
    """Recover stale sagas in the correct direction, with single-worker DB leases."""
    pending = claim_pending_operations()
    results = []
    for item in pending:
        operation_id = item["operation_id"]
        claim_token = item["claim_token"]
        try:
            if _is_execution_running(operation_id):
                release_recovery_claim(operation_id, claim_token)
                results.append({"operation_id": operation_id, "status": "EXECUTION_STILL_RUNNING"})
                continue

            status = item["status"]
            if status == "INITIATED":
                outcome = recover_initiated_operation(operation_id)
            elif status in ("TARGET_RESERVED", "COMPENSATING"):
                outcome = compensate_target(operation_id)
            elif status in ("APPOINTMENT_UPDATED", "RECOVERY_REQUIRED"):
                release_original(operation_id)
                outcome = complete_operation(operation_id)
            elif status == "ORIGINAL_SLOT_RELEASED":
                outcome = complete_operation(operation_id)
            else:
                raise RuntimeError(f"Unsupported recovery status {status}")

            release_recovery_claim(operation_id, claim_token)
            results.append({"operation_id": operation_id, "status": outcome.get("status", "RECOVERED")})
        except Exception as exc:
            logger.exception("Reschedule recovery failed for %s", operation_id)
            try:
                failure = record_recovery_failure(operation_id, str(exc), claim_token=claim_token)
                results.append({
                    "operation_id": operation_id,
                    "status": failure["status"],
                    "recovery_attempts": failure.get("recovery_attempts"),
                })
            except Exception:
                # If RDS is down, the lease remains until expiry and can be retried.
                logger.exception("Could not persist recovery failure for %s; lease will expire", operation_id)
                results.append({"operation_id": operation_id, "status": "RECOVERY_FAILURE_NOT_RECORDED"})
    return results

def handler(event, context):
    operation_id = event.get("operation_id")
    action = event.get("action")

    if action == "recover_pending":
        return {"recovered": recover_pending_operations()}

    if not operation_id:
        raise ValueError("operation_id is required")

    actions = {
        "reserve_target": reserve_target,
        "update_appointment": update_appointment,
        "release_original": release_original,
        "complete": complete_operation,
        "compensate_target": compensate_target,
    }

    if action == "mark_recovery_required":
        return mark_recovery_required(
            operation_id,
            event.get("error", "Original slot release failed"),
        )

    if action == "record_recovery_failure":
        return record_recovery_failure(
            operation_id,
            event.get("error", "Reschedule compensation failed"),
        )

    if action not in actions:
        raise ValueError(f"Unsupported action: {action}")

    result = actions[action](operation_id)
    logger.info("Reschedule action result: %s", result)
    return result
