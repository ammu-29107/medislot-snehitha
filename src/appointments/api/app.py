import base64
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

import boto3
import pymysql
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ssm = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")
stepfunctions = boto3.client("stepfunctions")

RESCHEDULE_STATE_MACHINE_ARN = os.environ.get(
    "RESCHEDULE_STATE_MACHINE_ARN"
)

DB_HOST = os.environ["DB_HOST"]
DB_NAME = os.getenv("DB_NAME", "medislot")
DB_USER = os.environ["DB_USER"]
DB_PASSWORD_PARAMETER = os.environ["DB_PASSWORD_PARAMETER"]
IDEMPOTENCY_TABLE = os.environ["IDEMPOTENCY_TABLE"]

idempotency_table = dynamodb.Table(IDEMPOTENCY_TABLE)
IST = ZoneInfo("Asia/Kolkata")
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


def response(status, payload):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(payload, default=json_default),
    }


def json_default(value):
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def get_identity(event):
    authorizer = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("lambda", {})
    )
    user_id = authorizer.get("userId")
    role = authorizer.get("role")
    if not user_id or role not in ("PATIENT", "DOCTOR"):
        raise ApiError(403, "Valid authentication is required")
    return str(user_id), role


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


def get_body(event):
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise ApiError(400, "Request body must be valid JSON")
    if not isinstance(value, dict):
        raise ApiError(400, "Request body must be a JSON object")
    return value


def get_header(event, name):
    headers = event.get("headers") or {}
    return next(
        (v for k, v in headers.items() if k.lower() == name.lower()),
        None,
    )


def parse_id(value, field):
    try:
        parsed = int(value)
        if parsed <= 0:
            raise ValueError()
        return parsed
    except (TypeError, ValueError):
        raise ApiError(400, f"{field} must be a positive integer")


def now_ist():
    return datetime.now(IST).replace(tzinfo=None)


def as_utc(value):
    """Interpret stored naive timestamps as IST and compare as UTC instants."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return value.astimezone(timezone.utc)


def outbox(cursor, aggregate_type, aggregate_id, event_type, payload):
    cursor.execute(
        """
        INSERT INTO outbox_events (
            event_uuid, aggregate_type, aggregate_id,
            event_type, payload, status
        )
        VALUES (%s, %s, %s, %s, %s, 'PENDING')
        """,
        (
            str(uuid.uuid4()),
            aggregate_type,
            str(aggregate_id),
            event_type,
            json.dumps(payload, default=json_default),
        ),
    )


def enqueue_slot_inventory(cursor, slot_id):
    """Record the latest slot inventory version in the SQL transaction."""
    cursor.execute(
        """
        UPDATE slots
        SET inventory_version = inventory_version + 1
        WHERE slot_id = %s
        """,
        (slot_id,),
    )

    if cursor.rowcount != 1:
        raise RuntimeError(
            f"Could not increment inventory version for slot {slot_id}"
        )

    cursor.execute(
        """
        SELECT inventory_version
        FROM slots
        WHERE slot_id = %s
        """,
        (slot_id,),
    )
    row = cursor.fetchone()

    if not row:
        raise RuntimeError(
            f"Could not read inventory version for slot {slot_id}"
        )

    cursor.execute(
        """
        INSERT INTO slot_inventory_outbox (slot_id, slot_version)
        VALUES (%s, %s)
        """,
        (slot_id, int(row["inventory_version"])),
    )

    return int(row["inventory_version"])



def claim_idempotency(key, patient_id, request_hash, request_data):
    now = int(datetime.now(IST).timestamp())
    expires_at = now + IDEMPOTENCY_TTL_SECONDS
    item = {
        "idempotencyKey": key,
        "patientId": str(patient_id),
        "requestHash": request_hash,
        "requestData": request_data,
        "status": "IN_PROGRESS",
        "createdAt": now,
        "expiryTimestamp": expires_at,
    }
    try:
        idempotency_table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(idempotencyKey)",
        )
        return None
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise

    existing = idempotency_table.get_item(
        Key={"idempotencyKey": key},
        ConsistentRead=True,
    ).get("Item")
    if not existing:
        raise ApiError(409, "Idempotency request is being processed; retry shortly")
    existing_expiry = int(existing.get("expiryTimestamp", 0))
    if existing_expiry <= now:
        if (
            str(existing.get("patientId")) == str(patient_id)
            and existing.get("requestHash") == request_hash
            and existing.get("status") == "IN_PROGRESS"
        ):
            recovered = recover_committed_booking(existing)
            if recovered:
                complete_idempotency(key, recovered)
                return recovered
        try:
            idempotency_table.put_item(
                Item=item,
                ConditionExpression="expiryTimestamp <= :now",
                ExpressionAttributeValues={":now": now},
            )
            return None
        except ClientError as replace_error:
            if replace_error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            raise ApiError(409, "Idempotency key is being processed; retry shortly")

    if str(existing.get("patientId")) != str(patient_id):
        raise ApiError(409, "Idempotency key is already used")
    if existing.get("requestHash") != request_hash:
        raise ApiError(409, "Idempotency key was reused with different request data")

    if existing.get("status") == "COMPLETED" and existing.get("response"):
        return existing["response"]
    if existing.get("status") == "IN_PROGRESS":
        recovered = recover_committed_booking(existing)
        if recovered:
            complete_idempotency(key, recovered)
            return recovered
    raise ApiError(409, "Idempotency request is still being processed; retry shortly")


def recover_committed_booking(item):
    request_data = item.get("requestData")
    if not isinstance(request_data, dict):
        return None
    try:
        patient_id = int(request_data["patient_id"])
        slot_id = int(request_data["slot_id"])
        claimed_at = datetime.fromtimestamp(int(item["createdAt"]), IST).replace(
            tzinfo=None
        )
    except (KeyError, TypeError, ValueError):
        return None

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.appointment_id, a.booking_reference, a.status,
                       a.consultation_fee_snapshot AS consultation_fee,
                       s.slot_id, s.doctor_id, s.start_at, s.end_at
                FROM appointments a
                INNER JOIN slots s ON s.slot_id = a.slot_id
                WHERE a.patient_id = %s
                  AND a.slot_id = %s
                  AND a.booked_at >= %s
                ORDER BY a.appointment_id DESC
                LIMIT 1
                """,
                (patient_id, slot_id, claimed_at),
            )
            appointment = cursor.fetchone()
        if not appointment:
            return None
        return {
            "appointment_id": int(appointment["appointment_id"]),
            "booking_reference": appointment["booking_reference"],
            "slot_id": int(appointment["slot_id"]),
            "doctor_id": int(appointment["doctor_id"]),
            "start_at": appointment["start_at"].isoformat(),
            "end_at": appointment["end_at"].isoformat(),
            "status": appointment["status"],
            "consultation_fee": str(appointment["consultation_fee"]),
        }
    finally:
        connection.close()


def complete_idempotency(key, payload):
    idempotency_table.update_item(
        Key={"idempotencyKey": key},
        UpdateExpression="SET #status = :completed, #response = :response",
        ExpressionAttributeNames={
            "#status": "status",
            "#response": "response",
        },
        ExpressionAttributeValues={
            ":completed": "COMPLETED",
            ":response": payload,
        },
    )


def fail_idempotency(key):
    try:
        idempotency_table.delete_item(Key={"idempotencyKey": key})
    except Exception:
        logger.exception("Could not clear failed idempotency record")


def create_appointment(cursor, patient_id, slot_id):
    now = now_ist()

    # Lock the patient row first to serialize concurrent booking attempts
    # for the same patient. This protects the upcoming-appointment limit.
    cursor.execute(
        """
        SELECT patient_id, status
        FROM patients
        WHERE patient_id = %s
        FOR UPDATE
        """,
        (patient_id,),
    )
    patient = cursor.fetchone()

    if not patient:
        raise ApiError(404, "Patient was not found")

    if patient["status"] != "ACTIVE":
        raise ApiError(403, "Patient account is not active")

    cursor.execute(
        """
        SELECT
            s.slot_id, s.doctor_id, s.consultation_type_id,
            s.start_at, s.end_at, s.capacity, s.booked_count,
            s.active_hold_count, s.status,
            ct.consultation_fee, ct.status AS consultation_status,
            d.status AS doctor_status, p.status AS patient_status
        FROM slots s
        INNER JOIN consultation_types ct
            ON ct.consultation_type_id = s.consultation_type_id
           AND ct.doctor_id = s.doctor_id
        INNER JOIN doctors d ON d.doctor_id = s.doctor_id
        INNER JOIN patients p ON p.patient_id = %s
        WHERE s.slot_id = %s
        FOR UPDATE
        """,
        (patient_id, slot_id),
    )
    slot = cursor.fetchone()
    if not slot:
        raise ApiError(404, "Slot or patient was not found")
    if slot["patient_status"] != "ACTIVE":
        raise ApiError(403, "Patient account is not active")
    if slot["doctor_status"] != "ACTIVE" or slot["consultation_status"] != "ACTIVE":
        raise ApiError(409, "Doctor or consultation type is not available")
    if slot["status"] != "OPEN":
        raise ApiError(409, "Slot is not open for booking")
    if slot["start_at"] <= now:
        raise ApiError(409, "Past or already-started slots cannot be booked")
    if (
        int(slot["booked_count"]) + int(slot["active_hold_count"])
        >= int(slot["capacity"])
    ):
        raise ApiError(409, "This slot is fully booked")

    cursor.execute(
        """
        SELECT COUNT(*) AS duplicate_count
        FROM appointments
        WHERE patient_id=%s AND slot_id=%s
          AND status IN ('CONFIRMED')
        """,
        (patient_id, slot_id),
    )
    if int(cursor.fetchone()["duplicate_count"]):
        raise ApiError(409, "You already have an appointment for this slot")

    cursor.execute(
        """
        SELECT COUNT(*) AS upcoming_count
        FROM appointments a
        INNER JOIN slots s ON s.slot_id = a.slot_id
        WHERE a.patient_id = %s
          AND s.doctor_id = %s
          AND a.status IN ('CONFIRMED')
          AND s.start_at > %s
        """,
        (patient_id, slot["doctor_id"], now),
    )
    if int(cursor.fetchone()["upcoming_count"]) >= 3:
        raise ApiError(409, "A patient may have at most 3 upcoming appointments with the same doctor")

    booking_reference = "MS" + uuid.uuid4().hex[:16].upper()
    fee = Decimal(str(slot["consultation_fee"])).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    cursor.execute(
        """
        INSERT INTO appointments (
            booking_reference, patient_id, slot_id, status,
            consultation_fee_snapshot
        )
        VALUES (%s, %s, %s, 'CONFIRMED', %s)
        """,
        (booking_reference, patient_id, slot_id, fee),
    )
    appointment_id = cursor.lastrowid

    cursor.execute(
        """
        UPDATE slots
        SET booked_count = booked_count + 1
        WHERE slot_id = %s
        AND status = 'OPEN'
        AND booked_count + active_hold_count < capacity
        """,
        (slot_id,),
    )
    if cursor.rowcount != 1:
        raise ApiError(409, "This slot is no longer available")
    enqueue_slot_inventory(cursor, slot_id)
    cursor.execute(
        """
        INSERT INTO appointment_status_history (
            appointment_id, previous_status, new_status,
            changed_by_role, changed_by_id, reason
        )
        VALUES (%s, NULL, 'CONFIRMED', 'PATIENT', %s, 'Appointment booked')
        """,
        (appointment_id, patient_id),
    )
    outbox(
        cursor,
        "APPOINTMENT",
        appointment_id,
        "APPOINTMENT_CONFIRMED",
        {
            "appointment_id": appointment_id,
            "patient_id": patient_id,
            "doctor_id": slot["doctor_id"],
            "slot_id": slot_id,
            "booking_reference": booking_reference,
        },
    )

    return {
        "appointment_id": int(appointment_id),
        "booking_reference": booking_reference,
        "slot_id": int(slot_id),
        "doctor_id": int(slot["doctor_id"]),
        "start_at": slot["start_at"].isoformat(),
        "end_at": slot["end_at"].isoformat(),
        "status": "CONFIRMED",
        "consultation_fee": str(fee),
    }


def list_appointments(cursor, role, user_id, appointment_id=None):
    owner_column = "a.patient_id" if role == "PATIENT" else "s.doctor_id"
    owner_table = "a.patient_id" if role == "PATIENT" else "s.doctor_id"
    sql = f"""
        SELECT
            a.appointment_id, a.booking_reference, a.status,
            a.booked_at, a.completed_at,
            a.cancelled_at, a.cancellation_reason,
            a.slot_id, s.doctor_id, s.start_at, s.end_at,
            s.status AS slot_status, s.consultation_type_id,
            ctc.type_name AS consultation_type,
            ctc.duration_minutes AS duration_minutes,
            ct.description AS consultation_description,
            a.consultation_fee_snapshot AS consultation_fee,
            d.full_name AS doctor_name,
            p.full_name AS patient_full_name,
            p.phone_number AS patient_phone_number,
            p.email AS patient_email,
            h.hospital_name, h.city
        FROM appointments a
        INNER JOIN patients p ON p.patient_id = a.patient_id
        INNER JOIN slots s ON s.slot_id = a.slot_id
        INNER JOIN consultation_types ct
            ON ct.consultation_type_id = s.consultation_type_id
        INNER JOIN consultation_type_catalogue ctc
            ON ctc.catalogue_id = ct.catalogue_id
        INNER JOIN doctors d ON d.doctor_id = s.doctor_id
        INNER JOIN hospitals h ON h.hospital_id = d.hospital_id
        WHERE {owner_column} = %s
    """
    params = [user_id]
    if appointment_id is not None:
        sql += " AND a.appointment_id = %s"
        params.append(appointment_id)
    sql += " ORDER BY s.start_at DESC"
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    if appointment_id is not None and not rows:
        raise ApiError(404, "Appointment not found")

    if appointment_id is not None and rows:
        cursor.execute(
            """
            SELECT h.reschedule_number, h.reason, h.rescheduled_at,
                   h.previous_slot_id, h.new_slot_id,
                   old_slot.start_at AS previous_start_at,
                   old_slot.end_at AS previous_end_at,
                   new_slot.start_at AS new_start_at,
                   new_slot.end_at AS new_end_at
            FROM appointment_reschedule_history h
            INNER JOIN slots old_slot ON old_slot.slot_id=h.previous_slot_id
            INNER JOIN slots new_slot ON new_slot.slot_id=h.new_slot_id
            WHERE h.appointment_id=%s
            ORDER BY h.reschedule_number
            """,
            (appointment_id,),
        )
        rows[0]["reschedule_history"] = cursor.fetchall()

    current_time = now_ist()
    for row in rows:
        row["can_cancel"] = (
            row["status"] == "CONFIRMED"
            and as_utc(row["start_at"]) > as_utc(current_time)
        )

    if role == "PATIENT":
        quote_time = current_time
        for row in rows:
            if row["status"] == "CONFIRMED":
                percent = refund_percentage(row["start_at"], quote_time)
                fee = Decimal(str(row["consultation_fee"] or 0))
                estimate = (
                    fee * percent / Decimal("100")
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                row["refund_quote_percentage"] = str(percent)
                row["refund_quote_amount"] = str(estimate)
            else:
                row["refund_quote_percentage"] = None
                row["refund_quote_amount"] = None

    if role == "DOCTOR":
        for row in rows:
            row["can_complete"] = (
                row["status"] == "CONFIRMED"
                and row["start_at"] <= current_time
            )
            row["can_mark_no_show"] = (
                row["status"] == "CONFIRMED"
                and as_utc(current_time)
                >= as_utc(row["start_at"]) + timedelta(minutes=5)
            )
            row["patient"] = {
                "full_name": row.pop("patient_full_name", None),
                "phone_number": row.pop("patient_phone_number", None),
                "email": row.pop("patient_email", None),
            }
    else:
        # Patient-facing responses only return their own appointments; omit
        # contact fields that are not needed by the patient dashboard.
        for row in rows:
            row.pop("patient_full_name", None)
            row.pop("patient_phone_number", None)
            row.pop("patient_email", None)
    return rows


def refund_percentage(slot_start, now, by_doctor=False, no_show=False):
    if no_show:
        return Decimal("0")
    if by_doctor:
        return Decimal("100")
    hours = Decimal(str((slot_start - now).total_seconds())) / Decimal("3600")
    if hours > 48:
        return Decimal("100")
    if hours > 24:
        return Decimal("75")
    if hours >= 6:
        return Decimal("50")
    return Decimal("0")


def cancel_appointment(cursor, appointment_id, actor_id, actor_role, reason):
    now = now_ist()
    cursor.execute(
        """
        SELECT
            a.appointment_id, a.patient_id, a.slot_id, a.status,
            s.doctor_id, s.start_at,
            a.consultation_fee_snapshot AS consultation_fee
        FROM appointments a
        INNER JOIN slots s ON s.slot_id = a.slot_id
        INNER JOIN consultation_types ct
            ON ct.consultation_type_id = s.consultation_type_id
        WHERE a.appointment_id = %s
        FOR UPDATE
        """,
        (appointment_id,),
    )
    row = cursor.fetchone()
    if not row:
        raise ApiError(404, "Appointment not found")
    if actor_role == "PATIENT" and int(row["patient_id"]) != int(actor_id):
        raise ApiError(404, "Appointment not found")
    if actor_role == "DOCTOR" and int(row["doctor_id"]) != int(actor_id):
        raise ApiError(404, "Appointment not found")
    if row["status"] != "CONFIRMED":
        raise ApiError(409, "Only confirmed appointments can be cancelled")
    if as_utc(row["start_at"]) <= as_utc(now):
        raise ApiError(
            409,
            "Appointments cannot be cancelled at or after their scheduled start time",
        )

    new_status = (
        "CANCELLED_BY_DOCTOR"
        if actor_role == "DOCTOR"
        else "CANCELLED_BY_PATIENT"
    )
    percent = refund_percentage(
        row["start_at"], now, by_doctor=(actor_role == "DOCTOR")
    )
    fee = Decimal(str(row["consultation_fee"]))
    refund_amount = (fee * percent / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    cursor.execute(
        """
        UPDATE appointments
        SET status = %s, cancelled_at = %s, cancellation_reason = %s
        WHERE appointment_id = %s AND status = 'CONFIRMED'
        """,
        (new_status, now, reason, appointment_id),
    )
    if cursor.rowcount != 1:
        raise ApiError(409, "Appointment was already changed")

    cursor.execute(
        "UPDATE slots SET booked_count = GREATEST(booked_count - 1, 0) WHERE slot_id = %s",
        (row["slot_id"],),
    )
    enqueue_slot_inventory(cursor, int(row["slot_id"]))
    outbox(cursor, "SLOT", row["slot_id"], "SlotSeatFreed", {"slot_id": int(row["slot_id"]), "reason": "APPOINTMENT_CANCELLED"})
    cursor.execute(
        """
        INSERT INTO appointment_status_history (
            appointment_id, previous_status, new_status,
            changed_by_role, changed_by_id, reason
        )
        VALUES (%s, 'CONFIRMED', %s, %s, %s, %s)
        """,
        (appointment_id, new_status, actor_role, actor_id, reason),
    )

    if refund_amount > 0:
        cursor.execute(
            """
            INSERT INTO refund_ledger (
                appointment_id, refund_reference, amount, reason
            )
            VALUES (%s, %s, %s, %s)
            """,
            (
                appointment_id,
                "RF" + uuid.uuid4().hex[:18].upper(),
                refund_amount,
                f"{percent}% refund: {reason}",
            ),
        )

    outbox(
        cursor,
        "APPOINTMENT",
        appointment_id,
        "APPOINTMENT_CANCELLED",
        {
            "appointment_id": appointment_id,
            "patient_id": int(row["patient_id"]),
            "doctor_id": int(row["doctor_id"]),
            "slot_id": int(row["slot_id"]),
            "status": new_status,
            "refund_amount": str(refund_amount),
        },
    )
    return {
        "appointment_id": int(appointment_id),
        "status": new_status,
        "refund_percentage": str(percent),
        "refund_amount": str(refund_amount),
    }, int(row["slot_id"])


def complete_appointment(cursor, appointment_id, doctor_id):
    """Doctor records the attended consultation using the frozen COMPLETED state."""
    now = now_ist()
    cursor.execute(
        """
        SELECT a.appointment_id, a.patient_id, a.status,
               s.slot_id, s.start_at, s.end_at
        FROM appointments a
        INNER JOIN slots s ON s.slot_id = a.slot_id
        WHERE a.appointment_id = %s AND s.doctor_id = %s
        FOR UPDATE
        """,
        (appointment_id, doctor_id),
    )
    row = cursor.fetchone()
    if not row:
        raise ApiError(404, "Appointment not found")
    if row["status"] != "CONFIRMED":
        raise ApiError(409, "Only confirmed appointments can be completed")
    if now < row["start_at"]:
        raise ApiError(409, "The appointment has not started yet")

    cursor.execute(
        """
        UPDATE appointments
        SET status = 'COMPLETED', completed_at = %s
        WHERE appointment_id = %s AND status = 'CONFIRMED'
        """,
        (now, appointment_id),
    )
    if cursor.rowcount != 1:
        raise ApiError(409, "Appointment status changed; refresh and try again")

    cursor.execute(
        """
        INSERT INTO appointment_status_history (
            appointment_id, previous_status, new_status,
            changed_by_role, changed_by_id, reason
        )
        VALUES (%s, 'CONFIRMED', 'COMPLETED', 'DOCTOR', %s, 'Patient attended; consultation completed')
        """,
        (appointment_id, doctor_id),
    )
    outbox(
        cursor, "APPOINTMENT", appointment_id, "APPOINTMENT_COMPLETED",
        {
            "appointment_id": int(appointment_id),
            "patient_id": int(row["patient_id"]),
            "doctor_id": int(doctor_id),
            "slot_id": int(row["slot_id"]),
            "status": "COMPLETED",
            "completed_at": now.isoformat(),
        },
    )
    return {"appointment_id": int(appointment_id), "status": "COMPLETED"}


def mark_appointment_no_show(cursor, appointment_id, doctor_id):
    """Doctor confirms non-attendance five minutes after the scheduled start."""
    now = now_ist()
    cursor.execute(
        """
        SELECT a.appointment_id, a.patient_id, a.status,
               s.slot_id, s.start_at
        FROM appointments a
        INNER JOIN slots s ON s.slot_id = a.slot_id
        WHERE a.appointment_id = %s AND s.doctor_id = %s
        FOR UPDATE
        """,
        (appointment_id, doctor_id),
    )
    row = cursor.fetchone()
    if not row:
        raise ApiError(404, "Appointment not found")
    if row["status"] != "CONFIRMED":
        raise ApiError(409, "Only confirmed appointments can be marked as no-show")
    if as_utc(now) < as_utc(row["start_at"]) + timedelta(minutes=5):
        raise ApiError(
            409,
            "No-show can only be recorded at least five minutes after the appointment starts",
        )

    cursor.execute(
        """
        UPDATE appointments
        SET status = 'NO_SHOW'
        WHERE appointment_id = %s AND status = 'CONFIRMED'
        """,
        (appointment_id,),
    )
    if cursor.rowcount != 1:
        raise ApiError(409, "Appointment status changed; refresh and try again")

    cursor.execute(
        """
        INSERT INTO appointment_status_history (
            appointment_id, previous_status, new_status,
            changed_by_role, changed_by_id, reason
        )
        VALUES (%s, 'CONFIRMED', 'NO_SHOW', 'DOCTOR', %s, 'Doctor confirmed patient did not attend')
        """,
        (appointment_id, doctor_id),
    )
    outbox(
        cursor, "APPOINTMENT", appointment_id, "AppointmentNoShow",
        {
            "appointment_id": int(appointment_id),
            "patient_id": int(row["patient_id"]),
            "doctor_id": int(doctor_id),
            "slot_id": int(row["slot_id"]),
            "status": "NO_SHOW",
            "refund_percentage": "0",
            "marked_by": "DOCTOR",
        },
    )
    return {"appointment_id": int(appointment_id), "status": "NO_SHOW"}


def cancel_doctor_slot(
    cursor,
    slot_id,
    doctor_id,
    reason,
    final_status="CANCELLED",
    closure_reason=None,
):
    now = now_ist()
    if final_status not in ("CANCELLED", "BLOCKED"):
        raise ValueError("Invalid final slot status")

    cursor.execute(
        """
        SELECT slot_id, doctor_id, status, start_at, booked_count,
               active_hold_count
        FROM slots WHERE slot_id = %s FOR UPDATE
        """,
        (slot_id,),
    )
    slot = cursor.fetchone()
    if not slot or int(slot["doctor_id"]) != int(doctor_id):
        raise ApiError(404, "Slot not found")
    if slot["status"] not in ("OPEN", "BLOCKED"):
        raise ApiError(409, "Slot cannot be cancelled in its current state")
    if slot["start_at"] <= now:
        raise ApiError(409, "A slot that has already started cannot be cancelled or blocked")
    if int(slot["active_hold_count"]) > 0:
        raise ApiError(409, "This slot has active booking holds that must expire first")

    cursor.execute(
        """
        SELECT
            a.appointment_id, a.patient_id, a.status,
            a.consultation_fee_snapshot AS consultation_fee
        FROM appointments a
        WHERE a.slot_id = %s AND a.status = 'CONFIRMED'
        FOR UPDATE
        """,
        (slot_id,),
    )
    appointments = cursor.fetchall()
    if len(appointments) != int(slot["booked_count"]):
        raise ApiError(
            409,
            "Slot booking count does not match confirmed appointments. "
            "Refresh the schedule and resolve the inventory mismatch before proceeding.",
        )
    if final_status == "BLOCKED" and appointments:
        raise ApiError(
            409,
            "Only an unbooked slot can be blocked. Use Cancel booked slot for confirmed appointments.",
        )

    cancelled = []
    for appointment in appointments:
        cursor.execute(
            """
            UPDATE appointments
            SET status = 'CANCELLED_BY_DOCTOR',
                cancelled_at = %s,
                cancellation_reason = %s
            WHERE appointment_id = %s AND status = 'CONFIRMED'
            """,
            (now, reason, appointment["appointment_id"]),
        )
        if cursor.rowcount != 1:
            raise ApiError(409, "An appointment changed during slot cancellation")

        fee = Decimal(str(appointment["consultation_fee"])).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if fee > 0:
            cursor.execute(
                """
                INSERT INTO refund_ledger (
                    appointment_id, refund_reference, amount, reason
                )
                VALUES (%s, %s, %s, 'Doctor cancelled slot - full refund')
                """,
                (
                    appointment["appointment_id"],
                    "RF" + uuid.uuid4().hex[:18].upper(),
                    fee,
                ),
            )

        cursor.execute(
            """
            INSERT INTO appointment_status_history (
                appointment_id, previous_status, new_status,
                changed_by_role, changed_by_id, reason
            )
            VALUES (%s, 'CONFIRMED', 'CANCELLED_BY_DOCTOR',
                    'DOCTOR', %s, %s)
            """,
            (appointment["appointment_id"], doctor_id, reason),
        )
        outbox(
            cursor,
            "APPOINTMENT",
            appointment["appointment_id"],
            "APPOINTMENT_CANCELLED",
            {
                "appointment_id": int(appointment["appointment_id"]),
                "patient_id": int(appointment["patient_id"]),
                "doctor_id": int(doctor_id),
                "slot_id": int(slot_id),
                "status": "CANCELLED_BY_DOCTOR",
                "refund_amount": str(fee),
            },
        )
        cancelled.append(int(appointment["appointment_id"]))

    cursor.execute(
        """
        SELECT waitlist_entry_id
        FROM waitlist_entries
        WHERE slot_id = %s AND status IN ('WAITING', 'OFFERED')
        FOR UPDATE
        """,
        (slot_id,),
    )
    waitlist_ids = [int(row["waitlist_entry_id"]) for row in cursor.fetchall()]
    if waitlist_ids:
        placeholders = ",".join(["%s"] * len(waitlist_ids))
        cursor.execute(
            f"""
            UPDATE waitlist_offers
            SET status = 'CANCELLED', responded_at = %s
            WHERE waitlist_entry_id IN ({placeholders})
              AND status = 'PENDING'
            """,
            (now, *waitlist_ids),
        )
        cursor.execute(
            f"""
            UPDATE waitlist_entries
            SET status = 'CANCELLED', cancelled_at = %s
            WHERE waitlist_entry_id IN ({placeholders})
              AND status IN ('WAITING', 'OFFERED')
            """,
            (now, *waitlist_ids),
        )

    if closure_reason is None:
        closure_reason = (
            "BLACKOUT" if final_status == "BLOCKED"
            else "DOCTOR_CANCELLED"
        )
    cursor.execute(
        """
        UPDATE slots
        SET status = %s, booked_count = 0, closure_reason = %s
        WHERE slot_id = %s
        """,
        (final_status, closure_reason, slot_id),
    )
    enqueue_slot_inventory(cursor, int(slot_id))
    return cancelled


def _parse_blackout_window(data):
    def parse(value, field):
        if not isinstance(value, str) or not value.strip():
            raise ApiError(400, f"{field} is required")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ApiError(400, f"{field} must be a valid ISO-8601 date/time")
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(IST).replace(tzinfo=None)
        return parsed

    start_at = parse(data.get("start_at"), "start_at")
    end_at = parse(data.get("end_at"), "end_at")
    reason = data.get("reason")
    if end_at <= start_at:
        raise ApiError(400, "end_at must be later than start_at")
    if start_at <= now_ist():
        raise ApiError(400, "A blackout period must start in the future")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 500):
        raise ApiError(400, "reason must be a string of at most 500 characters")
    return start_at, end_at, reason


def _lock_doctor_for_blackout(cursor, doctor_id):
    cursor.execute(
        """
        SELECT doctor_id FROM doctors
        WHERE doctor_id = %s AND status = 'ACTIVE'
        FOR UPDATE
        """,
        (doctor_id,),
    )
    if not cursor.fetchone():
        raise ApiError(404, "Active doctor profile not found")


def _ensure_no_blackout_overlap(cursor, doctor_id, start_at, end_at):
    cursor.execute(
        """
        SELECT blackout_id FROM blackout_dates
        WHERE doctor_id = %s AND start_at < %s AND end_at > %s
        LIMIT 1 FOR UPDATE
        """,
        (doctor_id, end_at, start_at),
    )
    if cursor.fetchone():
        raise ApiError(409, "Blackout overlaps an existing blackout period")


def preview_blackout(cursor, doctor_id, data):
    start_at, end_at, reason = _parse_blackout_window(data)
    _lock_doctor_for_blackout(cursor, doctor_id)
    _ensure_no_blackout_overlap(cursor, doctor_id, start_at, end_at)

    cursor.execute(
        """
        SELECT
            s.slot_id, s.start_at, s.end_at, s.booked_count,
            s.active_hold_count, s.status,
            a.appointment_id, a.status AS appointment_status,
            a.consultation_fee_snapshot AS consultation_fee,
            p.full_name AS patient_name
        FROM slots s
        LEFT JOIN appointments a
          ON a.slot_id = s.slot_id
         AND a.status IN ('CONFIRMED')
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        WHERE s.doctor_id = %s
          AND s.start_at < %s AND s.end_at > %s
          AND s.status IN ('OPEN', 'BLOCKED')
        ORDER BY s.start_at, a.appointment_id
        FOR UPDATE
        """,
        (doctor_id, end_at, start_at),
    )
    rows = cursor.fetchall()
    slots = {}
    refund_total = Decimal("0.00")
    started_slot_ids = set()
    current_time = now_ist()
    for row in rows:
        slot_id = int(row["slot_id"])
        if row["start_at"] <= current_time:
            started_slot_ids.add(slot_id)
        if slot_id not in slots:
            slots[slot_id] = {
                "slot_id": slot_id,
                "start_at": row["start_at"],
                "end_at": row["end_at"],
                "booked_count": int(row["booked_count"]),
                "active_hold_count": int(row["active_hold_count"]),
                "status": row["status"],
                "appointments": [],
            }
        if row["appointment_id"] is not None:
            appointment = {
                "appointment_id": int(row["appointment_id"]),
                "patient_name": row["patient_name"] or "Patient",
                "status": row["appointment_status"],
                "refund_amount": str(
                    Decimal(str(row["consultation_fee"] or 0)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                ) if row["appointment_status"] == "CONFIRMED" else "0.00",
            }
            slots[slot_id]["appointments"].append(appointment)
            if row["appointment_status"] == "CONFIRMED":
                refund_total += Decimal(str(row["consultation_fee"] or 0))

    return {
        "start_at": start_at,
        "end_at": end_at,
        "reason": reason,
        "slots": list(slots.values()),
        "slots_affected": len(slots),
        "appointments_to_cancel": sum(
            1 for slot in slots.values() for appointment in slot["appointments"]
            if appointment["status"] == "CONFIRMED"
        ),
        "started_slots": len(started_slot_ids),
        "active_holds": sum(slot["active_hold_count"] for slot in slots.values()),
        "refund_total_estimate": str(
            refund_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ),
    }


def activate_blackout(cursor, doctor_id, data):
    start_at, end_at, reason = _parse_blackout_window(data)
    _lock_doctor_for_blackout(cursor, doctor_id)
    _ensure_no_blackout_overlap(cursor, doctor_id, start_at, end_at)

    cursor.execute(
        """
        SELECT slot_id, active_hold_count
        FROM slots
        WHERE doctor_id = %s
          AND start_at < %s AND end_at > %s
          AND status IN ('OPEN', 'BLOCKED')
        ORDER BY start_at, slot_id
        FOR UPDATE
        """,
        (doctor_id, end_at, start_at),
    )
    affected_slots = cursor.fetchall()
    if any(int(slot["active_hold_count"]) > 0 for slot in affected_slots):
        raise ApiError(409, "One or more affected slots still have active booking holds. Wait for them to expire, then preview again.")

    cancelled_appointments = []
    for slot in affected_slots:
        cancelled_appointments.extend(
            cancel_doctor_slot(
                cursor,
                int(slot["slot_id"]),
                doctor_id,
                reason or "Doctor blackout period",
                final_status="BLOCKED",
            )
        )

    cursor.execute(
        """
        INSERT INTO blackout_dates (doctor_id, start_at, end_at, reason)
        VALUES (%s, %s, %s, %s)
        """,
        (doctor_id, start_at, end_at, reason),
    )
    blackout_id = int(cursor.lastrowid)

    refund_total = Decimal("0.00")
    if cancelled_appointments:
        placeholders = ",".join(["%s"] * len(cancelled_appointments))
        cursor.execute(
            f"""
            SELECT COALESCE(SUM(amount), 0) AS refund_total
            FROM refund_ledger
            WHERE appointment_id IN ({placeholders})
            """,
            tuple(cancelled_appointments),
        )
        refund_total = Decimal(str(cursor.fetchone()["refund_total"])).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    return {
        "blackout_id": blackout_id,
        "slots_blocked": len(affected_slots),
        "appointments_cancelled": len(cancelled_appointments),
        "refund_total": str(refund_total),
        "status": "CREATED",
    }

def create_reschedule_operation(
    cursor,
    patient_id,
    appointment_id,
    target_slot_id,
    idempotency_key,
    request_hash,
    reason,
):
    cursor.execute(
        """
        SELECT operation_id, request_hash, status
        FROM reschedule_operations
        WHERE patient_id = %s AND idempotency_key = %s
        """,
        (patient_id, idempotency_key),
    )
    existing = cursor.fetchone()

    if existing:
        if existing["request_hash"] != request_hash:
            raise ApiError(
                409,
                "Idempotency key was reused with different request data",
            )
        return {
            "operation_id": existing["operation_id"],
            "status": existing["status"],
            "existing": True,
        }

    cursor.execute(
        """
        SELECT
            a.appointment_id,
            a.patient_id,
            a.slot_id,
            a.status,
            s.start_at,
            s.doctor_id,
            s.consultation_type_id
        FROM appointments a
        INNER JOIN slots s ON s.slot_id = a.slot_id
        WHERE a.appointment_id = %s
        FOR UPDATE
        """,
        (appointment_id,),
    )
    appointment = cursor.fetchone()

    if not appointment or int(appointment["patient_id"]) != patient_id:
        raise ApiError(404, "Appointment not found")

    if appointment["status"] != "CONFIRMED":
        raise ApiError(409, "Only confirmed appointments can be rescheduled")

    if appointment["start_at"] <= now_ist() + timedelta(hours=get_ssm_int("reschedule/cutoff_hours", 6)):
        raise ApiError(409, "Rescheduling is not allowed within the configured cutoff")

    cursor.execute(
        """
        SELECT COUNT(*) AS total
        FROM appointment_reschedule_history
        WHERE appointment_id = %s
        """,
        (appointment_id,),
    )
    max_reschedules = get_ssm_int("reschedule/max_attempts", 2)
    if int(cursor.fetchone()["total"]) >= max_reschedules:
        raise ApiError(409, "Maximum reschedule count reached")

    if int(appointment["slot_id"]) == target_slot_id:
        raise ApiError(400, "Target slot must differ from current slot")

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
        (target_slot_id,),
    )
    target = cursor.fetchone()

    if not target:
        raise ApiError(404, "Target slot not found")

    if target["status"] != "OPEN" or target["start_at"] <= now_ist():
        raise ApiError(409, "Target slot is not available")

    if (
        int(target["doctor_id"]) != int(appointment["doctor_id"])
        or int(target["consultation_type_id"])
        != int(appointment["consultation_type_id"])
    ):
        raise ApiError(
            409,
            "Target slot must match the current doctor and consultation type",
        )

    if (
        int(target["booked_count"]) + int(target["active_hold_count"])
        >= int(target["capacity"])
    ):
        raise ApiError(409, "Target slot is fully booked")

    operation_id = str(uuid.uuid4())

    cursor.execute(
        """
        INSERT INTO reschedule_operations (
            operation_id,
            appointment_id,
            patient_id,
            original_slot_id,
            target_slot_id,
            idempotency_key,
            request_hash,
            reason,
            status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'INITIATED')
        """,
        (
            operation_id,
            appointment_id,
            patient_id,
            appointment["slot_id"],
            target_slot_id,
            idempotency_key,
            request_hash,
            reason,
        ),
    )

    return {
        "operation_id": operation_id,
        "status": "INITIATED",
        "existing": False,
    }


def start_reschedule_execution(operation_id):
    if not RESCHEDULE_STATE_MACHINE_ARN:
        raise RuntimeError("RESCHEDULE_STATE_MACHINE_ARN is not configured")

    try:
        result = stepfunctions.start_execution(
            stateMachineArn=RESCHEDULE_STATE_MACHINE_ARN,
            name=operation_id,
            input=json.dumps({"operation_id": operation_id}),
        )
        execution_arn = result["executionArn"]

    except stepfunctions.exceptions.ExecutionAlreadyExists:
        # A previous request may have started the execution successfully.
        # The deterministic execution name prevents a second saga.
        return

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE reschedule_operations
                SET step_functions_execution_arn = %s
                WHERE operation_id = %s
                  AND step_functions_execution_arn IS NULL
                """,
                (execution_arn, operation_id),
            )
        connection.commit()
    finally:
        connection.close()


def list_reschedule_slots(cursor, patient_id, appointment_id):
    """Return bookable target slots for this patient's confirmed appointment."""
    cursor.execute(
        """
        SELECT a.appointment_id, a.patient_id, a.slot_id, a.status,
               s.start_at, s.doctor_id, s.consultation_type_id
        FROM appointments a
        INNER JOIN slots s ON s.slot_id = a.slot_id
        WHERE a.appointment_id = %s AND a.patient_id = %s
        FOR UPDATE
        """,
        (appointment_id, patient_id),
    )
    appointment = cursor.fetchone()
    if not appointment:
        raise ApiError(404, "Appointment not found")
    if appointment["status"] != "CONFIRMED":
        return []
    if appointment["start_at"] <= now_ist() + timedelta(
        hours=get_ssm_int("reschedule/cutoff_hours", 6)
    ):
        return []

    cursor.execute(
        "SELECT COUNT(*) AS total FROM appointment_reschedule_history WHERE appointment_id=%s",
        (appointment_id,),
    )
    if int(cursor.fetchone()["total"]) >= get_ssm_int("reschedule/max_attempts", 2):
        return []

    horizon_days = int(os.getenv("SLOT_WINDOW_DAYS", "30"))
    cursor.execute(
        """
        SELECT s.slot_id, s.start_at, s.end_at, s.capacity,
               s.booked_count, s.active_hold_count,
               ct.consultation_fee,
               ctc.type_name AS consultation_type,
               ctc.duration_minutes AS duration_minutes,
               ct.description AS consultation_description,
               GREATEST(s.capacity - s.booked_count - s.active_hold_count, 0) AS free_seats
        FROM slots s
        INNER JOIN consultation_types ct
          ON ct.consultation_type_id=s.consultation_type_id
         AND ct.doctor_id=s.doctor_id
        INNER JOIN consultation_type_catalogue ctc
          ON ctc.catalogue_id=ct.catalogue_id
        INNER JOIN doctors d ON d.doctor_id=s.doctor_id AND d.status='ACTIVE'
        WHERE s.doctor_id=%s
          AND s.consultation_type_id=%s
          AND s.status='OPEN'
          AND s.start_at>%s
          AND s.start_at<=DATE_ADD(%s, INTERVAL %s DAY)
          AND s.booked_count+s.active_hold_count<s.capacity
          AND ct.status='ACTIVE'
        ORDER BY s.start_at
        LIMIT 200
        """,
        (
            appointment["doctor_id"], appointment["consultation_type_id"],
            now_ist(), now_ist(), horizon_days,
        ),
    )
    return cursor.fetchall()


def get_reschedule_operation(cursor, operation_id, patient_id):
    cursor.execute(
        """
        SELECT
            operation_id,
            appointment_id,
            original_slot_id,
            target_slot_id,
            status,
            target_reserved_at,
            appointment_updated_at,
            original_slot_released_at,
            completed_at,
            reason,
            compensation_attempts,
            recovery_attempts,
            last_error
        FROM reschedule_operations
        WHERE operation_id = %s
          AND patient_id = %s
        """,
        (operation_id, patient_id),
    )
    result = cursor.fetchone()

    if not result:
        raise ApiError(404, "Reschedule operation not found")

    return result


def get_ssm_int(parameter_suffix, default_value):
    """Read a frozen business-rule value from SSM; default eases local tests."""
    parameter_name = f"/{os.getenv('PROJECT_NAME', 'medislot')}/{os.getenv('ENVIRONMENT', 'dev')}/{parameter_suffix}"
    try:
        value = ssm.get_parameter(Name=parameter_name)["Parameter"]["Value"]
        parsed = int(value)
        if parsed <= 0:
            raise ValueError("must be positive")
        return parsed
    except Exception:
        logger.warning("SSM parameter %s unavailable; using local fallback", parameter_name)
        return int(default_value)


def join_waitlist(cursor, patient_id, slot_id):
    now = now_ist()
    cursor.execute("SELECT patient_id FROM patients WHERE patient_id=%s AND status='ACTIVE' FOR UPDATE", (patient_id,))
    if not cursor.fetchone():
        raise ApiError(404, "Active patient account not found")
    cursor.execute("SELECT slot_id, status, start_at, capacity, booked_count, active_hold_count FROM slots WHERE slot_id=%s FOR UPDATE", (slot_id,))
    slot = cursor.fetchone()
    if not slot:
        raise ApiError(404, "Slot not found")
    # A patient who already owns this slot must never enter its waitlist.
    # The slot row is locked above, matching the booking path's lock, so a
    # concurrent booking and waitlist join cannot pass this check together.
    cursor.execute(
        """
        SELECT appointment_id
        FROM appointments
        WHERE patient_id=%s AND slot_id=%s AND status='CONFIRMED'
        LIMIT 1
        FOR UPDATE
        """,
        (patient_id, slot_id),
    )
    if cursor.fetchone():
        raise ApiError(409, "You have already booked this slot and cannot join its waitlist")

    if slot["status"] != "OPEN" or slot["start_at"] <= now:
        raise ApiError(409, "This slot is not accepting waitlist entries")
    if int(slot["booked_count"]) + int(slot["active_hold_count"]) < int(slot["capacity"]):
        raise ApiError(409, "This slot currently has bookable capacity")
    cursor.execute(
        """
        SELECT waitlist_entry_id, status
        FROM waitlist_entries
        WHERE slot_id=%s AND patient_id=%s
          AND status IN ('WAITING','OFFERED')
        LIMIT 1 FOR UPDATE
        """,
        (slot_id, patient_id),
    )
    existing = cursor.fetchone()
    if existing:
        raise ApiError(409, "You have already joined the waitlist for this slot")
    cursor.execute("SELECT COUNT(*) AS total FROM waitlist_entries WHERE patient_id=%s AND status IN ('WAITING','OFFERED')", (patient_id,))
    max_waitlists = get_ssm_int("waitlist/max_active_per_patient", 5)
    if int(cursor.fetchone()["total"]) >= max_waitlists:
        raise ApiError(409, f"A patient may have at most {max_waitlists} active waitlist entries")
    cursor.execute("INSERT INTO waitlist_entries (slot_id, patient_id, status) VALUES (%s,%s,'WAITING')", (slot_id, patient_id))
    waitlist_entry_id = int(cursor.lastrowid)
    # Publish confirmation only for a newly created entry. Existing entries do not
    # generate another email, and the outbox insert shares the DB transaction.
    outbox(
        cursor,
        "WAITLIST",
        waitlist_entry_id,
        "WaitlistJoined",
        {"waitlist_entry_id": waitlist_entry_id, "slot_id": int(slot_id), "patient_id": int(patient_id)},
    )
    return {"waitlist_entry_id": waitlist_entry_id, "slot_id": slot_id, "status": "WAITING", "existing": False}


def leave_waitlist(cursor, patient_id, slot_id):
    now = now_ist()
    cursor.execute("SELECT waitlist_entry_id, status FROM waitlist_entries WHERE slot_id=%s AND patient_id=%s AND status IN ('WAITING','OFFERED') FOR UPDATE", (slot_id, patient_id))
    entry = cursor.fetchone()
    if not entry:
        raise ApiError(404, "Active waitlist entry not found")
    if entry["status"] == "OFFERED":
        cursor.execute("SELECT offer_id FROM waitlist_offers WHERE waitlist_entry_id=%s AND status='PENDING' FOR UPDATE", (entry["waitlist_entry_id"],))
        offer = cursor.fetchone()
        if offer:
            cursor.execute("UPDATE waitlist_offers SET status='CANCELLED', responded_at=%s WHERE offer_id=%s AND status='PENDING'", (now, offer["offer_id"]))
            cursor.execute("UPDATE slots SET active_hold_count=active_hold_count-1 WHERE slot_id=%s AND active_hold_count>0", (slot_id,))
            if cursor.rowcount != 1:
                raise RuntimeError("Waitlist hold counter is inconsistent")
            enqueue_slot_inventory(cursor, slot_id)
            outbox(cursor, "SLOT", slot_id, "SlotSeatFreed", {"slot_id": slot_id, "reason": "WAITLIST_OFFER_CANCELLED"})
    cursor.execute("UPDATE waitlist_entries SET status='CANCELLED', cancelled_at=%s WHERE waitlist_entry_id=%s", (now, entry["waitlist_entry_id"]))
    return {"waitlist_entry_id": int(entry["waitlist_entry_id"]), "status": "CANCELLED"}


def list_patient_waitlists(cursor, patient_id):
    cursor.execute("""
        SELECT w.waitlist_entry_id, w.slot_id, w.status, w.joined_at,
               CASE WHEN w.status='WAITING' THEN (
                   SELECT COUNT(*) + 1 FROM waitlist_entries q
                   WHERE q.slot_id=w.slot_id AND q.status='WAITING'
                     AND NOT EXISTS (
                         SELECT 1 FROM appointments qa
                         WHERE qa.patient_id=q.patient_id AND qa.slot_id=q.slot_id
                           AND qa.status='CONFIRMED'
                     )
                     AND (q.joined_at<w.joined_at OR
                          (q.joined_at=w.joined_at AND q.waitlist_entry_id<w.waitlist_entry_id))
               ) ELSE NULL END AS queue_position,
               s.start_at, s.end_at, d.full_name AS doctor_name,
               ctc.type_name AS consultation_type,
               o.offer_id, o.expires_at, o.status AS offer_status
        FROM waitlist_entries w
        INNER JOIN slots s ON s.slot_id=w.slot_id
        INNER JOIN doctors d ON d.doctor_id=s.doctor_id
        INNER JOIN consultation_types ct ON ct.consultation_type_id=s.consultation_type_id
        INNER JOIN consultation_type_catalogue ctc ON ctc.catalogue_id=ct.catalogue_id
        LEFT JOIN waitlist_offers o ON o.waitlist_entry_id=w.waitlist_entry_id AND o.status='PENDING'
        WHERE w.patient_id=%s AND w.status IN ('WAITING','OFFERED')
          AND s.start_at > %s
          AND s.status='OPEN'
          AND NOT EXISTS (
              SELECT 1 FROM appointments a
              WHERE a.patient_id=w.patient_id AND a.slot_id=w.slot_id
                AND a.status='CONFIRMED'
          )
        ORDER BY w.joined_at
    """, (patient_id, now_ist()))
    return cursor.fetchall()


def respond_to_waitlist_offer(cursor, patient_id, offer_id, accept):
    now = now_ist()
    if accept:
        cursor.execute(
            "SELECT patient_id FROM patients WHERE patient_id=%s AND status='ACTIVE' FOR UPDATE",
            (patient_id,),
        )
        if not cursor.fetchone():
            raise ApiError(403, "Patient account is not active")
    cursor.execute("""
        SELECT o.offer_id, o.appointment_id, o.status AS offer_status, o.expires_at,
               w.waitlist_entry_id, w.slot_id, w.status AS entry_status,
               s.doctor_id, s.consultation_type_id, s.start_at,
               s.active_hold_count, s.booked_count, s.capacity, s.status AS slot_status,
               ct.consultation_fee, ct.status AS consultation_status,
               d.status AS doctor_status
        FROM waitlist_offers o
        INNER JOIN waitlist_entries w ON w.waitlist_entry_id=o.waitlist_entry_id
        INNER JOIN slots s ON s.slot_id=w.slot_id
        INNER JOIN consultation_types ct ON ct.consultation_type_id=s.consultation_type_id
        INNER JOIN doctors d ON d.doctor_id=s.doctor_id
        WHERE o.offer_id=%s AND w.patient_id=%s
        FOR UPDATE
    """, (offer_id, patient_id))
    offer = cursor.fetchone()
    if not offer:
        raise ApiError(404, "Waitlist offer not found")
    if offer["offer_status"] == "ACCEPTED":
        return {"status": "ACCEPTED", "appointment_id": offer.get("appointment_id"), "replayed": True}
    if offer["offer_status"] != "PENDING" or offer["entry_status"] != "OFFERED":
        raise ApiError(409, "This waitlist offer is no longer active")
    if offer["expires_at"] <= now:
        raise ApiError(409, "This waitlist offer has expired")
    if not accept:
        cursor.execute("UPDATE waitlist_offers SET status='REJECTED', responded_at=%s WHERE offer_id=%s AND status='PENDING'", (now, offer_id))
        cursor.execute("UPDATE waitlist_entries SET status='DECLINED' WHERE waitlist_entry_id=%s", (offer["waitlist_entry_id"],))
        cursor.execute("UPDATE slots SET active_hold_count=active_hold_count-1 WHERE slot_id=%s AND active_hold_count>0", (offer["slot_id"],))
        if cursor.rowcount != 1:
            raise RuntimeError("Waitlist hold counter is inconsistent")
        enqueue_slot_inventory(cursor, int(offer["slot_id"]))
        outbox(cursor, "SLOT", offer["slot_id"], "SlotSeatFreed", {"slot_id": int(offer["slot_id"]), "reason": "WAITLIST_OFFER_REJECTED"})
        return {"status": "REJECTED", "offer_id": offer_id}
    if int(offer["active_hold_count"]) < 1:
        raise ApiError(409, "The reserved seat is no longer available")
    if offer["start_at"] <= now or offer.get("slot_status", "OPEN") != "OPEN":
        raise ApiError(409, "This appointment slot is no longer available")
    if offer["doctor_status"] != "ACTIVE" or offer["consultation_status"] != "ACTIVE":
        raise ApiError(409, "Doctor or consultation type is no longer available")
    # Patient row is locked above, serializing this check with normal bookings.
    cursor.execute("""SELECT COUNT(*) AS total FROM appointments a
                      INNER JOIN slots s ON s.slot_id=a.slot_id
                      WHERE a.patient_id=%s AND s.doctor_id=%s
                        AND a.status IN ('CONFIRMED')
                        AND s.start_at>%s""", (patient_id, offer["doctor_id"], now))
    if int(cursor.fetchone()["total"]) >= 3:
        raise ApiError(409, "A patient may have at most 3 upcoming appointments with the same doctor")
    cursor.execute("SELECT COUNT(*) AS total FROM appointments WHERE patient_id=%s AND slot_id=%s AND status IN ('CONFIRMED')", (patient_id, offer["slot_id"]))
    if int(cursor.fetchone()["total"]):
        raise ApiError(409, "You already have an appointment for this slot")
    cursor.execute("UPDATE slots SET active_hold_count=active_hold_count-1, booked_count=booked_count+1 WHERE slot_id=%s AND active_hold_count>0 AND booked_count+active_hold_count<=capacity", (offer["slot_id"],))
    if cursor.rowcount != 1:
        raise ApiError(409, "Could not convert the offer hold into an appointment")
    reference = "MS" + uuid.uuid4().hex[:16].upper()
    fee = Decimal(str(offer["consultation_fee"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    cursor.execute("INSERT INTO appointments (booking_reference, patient_id, slot_id, status, consultation_fee_snapshot) VALUES (%s,%s,%s,'CONFIRMED',%s)", (reference, patient_id, offer["slot_id"], fee))
    appointment_id = int(cursor.lastrowid)
    cursor.execute(
        """INSERT INTO appointment_status_history
           (appointment_id,previous_status,new_status,changed_by_role,changed_by_id,reason)
           VALUES(%s,NULL,'CONFIRMED','PATIENT',%s,'Waitlist offer accepted')""",
        (appointment_id, patient_id),
    )
    cursor.execute("UPDATE waitlist_offers SET status='ACCEPTED', appointment_id=%s, responded_at=%s WHERE offer_id=%s AND status='PENDING'", (appointment_id, now, offer_id))
    cursor.execute("UPDATE waitlist_entries SET status='BOOKED' WHERE waitlist_entry_id=%s AND status='OFFERED'", (offer["waitlist_entry_id"],))
    enqueue_slot_inventory(cursor, int(offer["slot_id"]))
    outbox(cursor, "APPOINTMENT", appointment_id, "AppointmentBooked", {"appointment_id": appointment_id, "patient_id": patient_id, "doctor_id": int(offer["doctor_id"]), "slot_id": int(offer["slot_id"]), "source": "WAITLIST"})
    return {"status": "ACCEPTED", "offer_id": offer_id, "appointment_id": appointment_id, "booking_reference": reference}


def handler(event, context):
    connection = None
    idempotency_key = None
    sql_committed = False

    try:
        user_id, role = get_identity(event)
        http = event.get("requestContext", {}).get("http", {})
        method = (http.get("method") or event.get("httpMethod") or "").upper()
        path = event.get("rawPath") or event.get("path") or ""
        path = path.rstrip("/") or "/"

        if method == "POST" and path == "/appointments":
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            data = get_body(event)
            slot_id = parse_id(data.get("slot_id"), "slot_id")
            idempotency_key = get_header(event, "Idempotency-Key")
            if not idempotency_key or len(idempotency_key) > 128:
                raise ApiError(400, "A valid Idempotency-Key header is required")
            request_hash = hashlib.sha256(
                json.dumps(
                    {"patient_id": user_id, "slot_id": slot_id},
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            replay = claim_idempotency(
                idempotency_key,
                user_id,
                request_hash,
                {"patient_id": int(user_id), "slot_id": slot_id},
            )
            if replay:
                return response(200, replay)

            connection = get_connection()
            with connection.cursor() as cursor:
                result = create_appointment(cursor, int(user_id), slot_id)
            connection.commit()
            sql_committed = True

            complete_idempotency(idempotency_key, result)
            return response(201, result)

        if method == "GET" and path in (
            "/patients/me/appointments",
            "/doctors/me/appointments",
        ):
            expected = "PATIENT" if path.startswith("/patients/") else "DOCTOR"
            if role != expected:
                raise ApiError(403, f"{expected.title()} role required")
            connection = get_connection()
            with connection.cursor() as cursor:
                rows = list_appointments(cursor, role, int(user_id))
            connection.commit()
            return response(200, {"appointments": rows})

        if method == "GET" and path.startswith("/patients/me/appointments/") and path.endswith("/reschedule-slots"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            parts = path.strip("/").split("/")
            appointment_id = parse_id(parts[3], "appointmentId")
            connection = get_connection()
            with connection.cursor() as cursor:
                slots = list_reschedule_slots(cursor, int(user_id), appointment_id)
            connection.commit()
            return response(200, {"slots": slots})

        if method == "GET" and path.startswith("/patients/me/appointments/"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            appointment_id = parse_id(path.rsplit("/", 1)[-1], "appointmentId")
            connection = get_connection()
            with connection.cursor() as cursor:
                rows = list_appointments(
                    cursor, role, int(user_id), appointment_id
                )
            connection.commit()
            return response(200, {"appointment": rows[0]})

        if method == "POST" and path.startswith("/appointments/") and path.endswith("/complete"):
            if role != "DOCTOR":
                raise ApiError(403, "Doctor role required")
            appointment_id = parse_id(path.split("/")[-2], "appointmentId")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = complete_appointment(
                    cursor, appointment_id, int(user_id)
                )
            connection.commit()
            return response(200, result)

        if method == "POST" and path.startswith("/appointments/") and path.endswith("/no-show"):
            if role != "DOCTOR":
                raise ApiError(403, "Doctor role required")
            appointment_id = parse_id(path.split("/")[-2], "appointmentId")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = mark_appointment_no_show(
                    cursor, appointment_id, int(user_id)
                )
            connection.commit()
            return response(200, result)

        if method == "POST" and path.startswith("/appointments/") and path.endswith("/cancel"):
            if role not in ("PATIENT", "DOCTOR"):
                raise ApiError(403, "Authenticated role required")
            appointment_id = parse_id(path.split("/")[-2], "appointmentId")
            data = get_body(event)
            reason = data.get("reason") or "Cancelled by user"
            if not isinstance(reason, str) or len(reason) > 500:
                raise ApiError(400, "reason must be a string of at most 500 characters")
            connection = get_connection()
            with connection.cursor() as cursor:
                result, slot_id = cancel_appointment(
                    cursor, appointment_id, int(user_id), role, reason
                )
            connection.commit()
            return response(200, result)

        if method == "POST" and path == "/doctors/me/blackouts/preview":
            if role != "DOCTOR":
                raise ApiError(403, "Doctor role required")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = preview_blackout(cursor, int(user_id), get_body(event))
            connection.commit()
            return response(200, result)

        if method == "POST" and path == "/doctors/me/blackouts/activate":
            if role != "DOCTOR":
                raise ApiError(403, "Doctor role required")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = activate_blackout(cursor, int(user_id), get_body(event))
            connection.commit()
            return response(201, result)

        if method == "POST" and path.startswith("/doctors/me/slots/") and path.endswith("/cancel"):
            if role != "DOCTOR":
                raise ApiError(403, "Doctor role required")
            slot_id = parse_id(path.split("/")[-2], "slotId")
            data = get_body(event)
            reason = data.get("reason") or "Slot cancelled by doctor"
            if not isinstance(reason, str) or len(reason) > 500:
                raise ApiError(400, "reason must be a string of at most 500 characters")
            connection = get_connection()
            with connection.cursor() as cursor:
                cancelled = cancel_doctor_slot(
                    cursor, slot_id, int(user_id), reason
                )
            connection.commit()
            return response(200, {
                "slot_id": slot_id,
                "status": "CANCELLED",
                "appointments_cancelled": cancelled,
                "count": len(cancelled),
            })

        if method == "POST" and path.startswith("/doctors/me/slots/") and path.endswith("/block"):
            if role != "DOCTOR":
                raise ApiError(403, "Doctor role required")
            slot_id = parse_id(path.split("/")[-2], "slotId")
            data = get_body(event)
            reason = data.get("reason") or "Blocked by doctor"
            if not isinstance(reason, str) or len(reason) > 500:
                raise ApiError(400, "reason must be a string of at most 500 characters")
            connection = get_connection()
            with connection.cursor() as cursor:
                blocked_appointments = cancel_doctor_slot(
                    cursor,
                    slot_id,
                    int(user_id),
                    reason,
                    final_status="BLOCKED",
                    closure_reason="DOCTOR_BLOCKED",
                )
            connection.commit()
            return response(200, {
                "slot_id": slot_id,
                "status": "BLOCKED",
                "appointments_cancelled": blocked_appointments,
                "count": len(blocked_appointments),
            })

        if method == "POST" and path.startswith("/appointments/") and path.endswith("/reschedule"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")

            appointment_id = parse_id(
                path.split("/")[-2],
                "appointmentId",
            )
            data = get_body(event)

            target_slot_id = parse_id(
                data.get("target_slot_id"),
                "target_slot_id",
            )

            reason = data.get("reason") or "Patient rescheduled appointment"
            if not isinstance(reason, str) or len(reason) > 500:
                raise ApiError(400, "reason must be at most 500 characters")

            idempotency_key = get_header(event, "Idempotency-Key")
            if not idempotency_key or len(idempotency_key) > 128:
                raise ApiError(400, "A valid Idempotency-Key header is required")

            request_hash = hashlib.sha256(
                json.dumps(
                    {
                        "patient_id": int(user_id),
                        "appointment_id": appointment_id,
                        "target_slot_id": target_slot_id,
                        "reason": reason,
                    },
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()

            connection = get_connection()
            with connection.cursor() as cursor:
                operation = create_reschedule_operation(
                    cursor,
                    int(user_id),
                    appointment_id,
                    target_slot_id,
                    idempotency_key,
                    request_hash,
                    reason,
                )
            connection.commit()

            try:
                start_reschedule_execution(operation["operation_id"])
            except Exception:
                logger.exception(
                    "Reschedule operation %s was committed but execution "
                    "could not be started; recovery will retry it",
                    operation["operation_id"],
                )
                return response(
                    202,
                    {
                        "operation_id": operation["operation_id"],
                        "status": operation["status"],
                        "message": (
                            "Reschedule was accepted and will be resumed by "
                            "background recovery."
                        ),
                    },
                )

            return response(
                202,
                {
                    "operation_id": operation["operation_id"],
                    "status": operation["status"],
                    "message": "Reschedule operation accepted",
                },
            )

        if method == "GET" and path.startswith("/reschedule-operations/"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")

            operation_id = path.rsplit("/", 1)[-1]
            try:
                operation_id = str(uuid.UUID(operation_id))
            except (ValueError, TypeError):
                raise ApiError(400, "Invalid operation ID")

            connection = get_connection()
            with connection.cursor() as cursor:
                operation = get_reschedule_operation(
                    cursor,
                    operation_id,
                    int(user_id),
                )
            connection.commit()
            return response(200, {"operation": operation})


        if method == "POST" and path.startswith("/slots/") and path.endswith("/waitlist"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            slot_id = parse_id(path.split("/")[2], "slotId")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = join_waitlist(cursor, int(user_id), slot_id)
            connection.commit()
            return response(201 if not result.get("existing") else 200, result)

        if method == "DELETE" and path.startswith("/slots/") and path.endswith("/waitlist"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            slot_id = parse_id(path.split("/")[2], "slotId")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = leave_waitlist(cursor, int(user_id), slot_id)
            connection.commit()
            return response(200, result)

        if method == "GET" and path == "/patients/me/waitlists":
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = list_patient_waitlists(cursor, int(user_id))
            connection.commit()
            return response(200, {"waitlists": result})

        if method == "POST" and path.startswith("/waitlist-offers/") and path.endswith("/accept"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            offer_id = parse_id(path.split("/")[2], "offerId")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = respond_to_waitlist_offer(cursor, int(user_id), offer_id, True)
            connection.commit()
            return response(200, result)

        if method == "POST" and path.startswith("/waitlist-offers/") and path.endswith("/decline"):
            if role != "PATIENT":
                raise ApiError(403, "Patient role required")
            offer_id = parse_id(path.split("/")[2], "offerId")
            connection = get_connection()
            with connection.cursor() as cursor:
                result = respond_to_waitlist_offer(cursor, int(user_id), offer_id, False)
            connection.commit()
            return response(200, result)


        if method == "GET" and path == "/notifications":
            connection = get_connection()
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT notification_id,event_type,title,message,is_read,created_at,payload_json
                       FROM user_notifications
                       WHERE user_role=%s AND user_id=%s
                       ORDER BY created_at DESC LIMIT 100""",
                    (role, int(user_id)),
                )
                rows = cursor.fetchall()
            connection.commit()
            for row in rows:
                if row.get("payload_json") and isinstance(row["payload_json"], str):
                    try: row["payload"] = json.loads(row["payload_json"])
                    except json.JSONDecodeError: row["payload"] = {}
                row.pop("payload_json", None)
            return response(200, {"notifications": rows})

        if method == "POST" and path == "/notifications/read-all":
            connection = get_connection()
            with connection.cursor() as cursor:
                cursor.execute(
                    """UPDATE user_notifications SET is_read=1,read_at=NOW()
                       WHERE user_role=%s AND user_id=%s AND is_read=0""",
                    (role, int(user_id)),
                )
                updated = cursor.rowcount
            connection.commit()
            return response(200, {"updated": updated})

        if method == "POST" and path.startswith("/notifications/") and path.endswith("/read"):
            notification_id = parse_id(path.split("/")[-2], "notificationId")
            connection = get_connection()
            with connection.cursor() as cursor:
                cursor.execute(
                    """UPDATE user_notifications SET is_read=1,read_at=NOW()
                       WHERE notification_id=%s AND user_role=%s AND user_id=%s""",
                    (notification_id, role, int(user_id)),
                )
                if cursor.rowcount != 1:
                    raise ApiError(404, "Notification was not found")
            connection.commit()
            return response(200, {"notification_id": notification_id, "is_read": True})

        raise ApiError(404, "Route not found")

    except ApiError as exc:
        if connection:
            connection.rollback()
        if idempotency_key and not sql_committed:
            fail_idempotency(idempotency_key)
        return response(exc.status, {"message": exc.message})

    except Exception:
        if connection:
            connection.rollback()
        if idempotency_key and not sql_committed:
            fail_idempotency(idempotency_key)
        logger.exception("Appointment API request failed")
        return response(500, {"message": "Internal server error"})

    finally:
        if connection:
            connection.close()
