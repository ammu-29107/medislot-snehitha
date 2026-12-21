
import os
import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import boto3
import pymysql

logger = logging.getLogger()
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ssm = boto3.client("ssm")

DB_HOST = os.environ["DB_HOST"]
DB_NAME = os.getenv("DB_NAME", "medislot")
DB_USER = os.environ["DB_USER"]
DB_PASSWORD_PARAMETER = os.environ["DB_PASSWORD_PARAMETER"]

IST = ZoneInfo("Asia/Kolkata")


def response(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, default=str),
    }


class SchedulingConflictError(Exception):
    pass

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
        read_timeout=10,
        write_timeout=10,
        autocommit=False,
    )



def enqueue_slot_inventory(cursor, slot_id):
    """Record a slot inventory change in the current SQL transaction."""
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


def get_identity(event):
    authorizer = event.get("requestContext", {}).get("authorizer", {})
    context = authorizer.get("lambda", authorizer)

    if context.get("role") != "DOCTOR":
        return None

    return str(context.get("userId", "")) or None


def get_body(event):
    body = event.get("body") or "{}"

    if event.get("isBase64Encoded"):
        import base64
        body = base64.b64decode(body).decode("utf-8")

    data = json.loads(body)

    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object")

    return data


def parse_datetime(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A valid ISO-8601 date/time is required")

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid date/time format")

    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(IST).replace(tzinfo=None)

    return parsed

def parse_positive_integer(value, field_name):
    if value is None or isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}")

    try:
        number = Decimal(str(value))
    except (TypeError, ValueError, InvalidOperation):
        raise ValueError(f"Invalid {field_name}")

    if (
        not number.is_finite()
        or number != number.to_integral_value()
        or number <= 0
    ):
        raise ValueError(f"Invalid {field_name}")

    return int(number)


def ensure_active_doctor(cursor, doctor_id, lock=False):
    sql = """
        SELECT doctor_id
        FROM doctors
        WHERE doctor_id = %s
          AND status = 'ACTIVE'
    """

    if lock:
        sql += " FOR UPDATE"

    cursor.execute(sql, (doctor_id,))

    if not cursor.fetchone():
        raise LookupError("Active doctor profile not found")


def create_slot(cursor, doctor_id, data):
    consultation_type_id = data.get("consultation_type_id")

    if consultation_type_id is None:
        raise ValueError("consultation_type_id is required")

    consultation_type_id = parse_positive_integer(
        consultation_type_id,
        "consultation_type_id",
    )

    start_at = parse_datetime(data.get("start_at"))

    if start_at <= datetime.now(IST).replace(tzinfo=None):
        raise ValueError("A slot must start in the future")

    cursor.execute(
        """
        SELECT
            catalogue.duration_minutes,
            consultation.capacity
        FROM consultation_types AS consultation
        JOIN consultation_type_catalogue AS catalogue
            ON catalogue.catalogue_id = consultation.catalogue_id
        WHERE consultation.consultation_type_id = %s
        AND consultation.doctor_id = %s
        AND consultation.status = 'ACTIVE'
        FOR UPDATE
        """,
        (consultation_type_id, doctor_id),
    )

    consultation = cursor.fetchone()

    if not consultation:
        raise LookupError("Active consultation type not found")

    end_at = start_at + timedelta(
        minutes=int(consultation["duration_minutes"])
    )

    cursor.execute(
        """
        SELECT blackout_id
        FROM blackout_dates
        WHERE doctor_id = %s
          AND start_at < %s
          AND end_at > %s
        LIMIT 1
        """,
        (doctor_id, end_at, start_at),
    )

    if cursor.fetchone():
        raise SchedulingConflictError(
            "Slot overlaps a doctor blackout period"
        )

    cursor.execute(
        """
        SELECT slot_id
        FROM slots
        WHERE doctor_id = %s
          AND start_at < %s
          AND end_at > %s
        LIMIT 1
        """,
        (doctor_id, end_at, start_at),
    )

    if cursor.fetchone():
        raise SchedulingConflictError(
            "Slot overlaps an existing slot"
        )

    cursor.execute(
        """
        INSERT INTO slots (
            doctor_id,
            consultation_type_id,
            start_at,
            end_at,
            capacity,
            booked_count,
            status
        )
        VALUES (%s, %s, %s, %s, %s, 0, 'OPEN')
        """,
        (
            doctor_id,
            consultation_type_id,
            start_at,
            end_at,
            consultation["capacity"],
        ),
    )

    slot_id = cursor.lastrowid
    enqueue_slot_inventory(cursor, int(slot_id))

    return {
        "slot_id": slot_id,
        "doctor_id": doctor_id,
        "consultation_type_id": consultation_type_id,
        "start_at": start_at,
        "end_at": end_at,
        "capacity": int(consultation["capacity"]),
        "booked_count": 0,
        "status": "OPEN",
    }


def reactivate_slot(cursor, doctor_id, slot_id):
    cursor.execute(
        """
        SELECT s.slot_id, s.start_at, s.end_at, s.status, s.closure_reason,
               s.booked_count, s.active_hold_count, s.consultation_type_id
        FROM slots s
        JOIN consultation_types ct
          ON ct.consultation_type_id = s.consultation_type_id
         AND ct.doctor_id = s.doctor_id
         AND ct.status = 'ACTIVE'
        WHERE s.slot_id = %s
          AND s.doctor_id = %s
        FOR UPDATE
        """,
        (slot_id, doctor_id),
    )
    slot = cursor.fetchone()
    if not slot:
        raise LookupError("Cancelled slot with an active consultation type not found")
    if slot["status"] != "CANCELLED" or slot["closure_reason"] != "DOCTOR_CANCELLED":
        raise SchedulingConflictError(
            "Only a slot explicitly cancelled by this doctor can be reactivated"
        )
    if slot["start_at"] <= datetime.now(IST).replace(tzinfo=None):
        raise SchedulingConflictError("A slot cannot be reactivated after it has started")
    if int(slot["booked_count"]) != 0 or int(slot["active_hold_count"]) != 0:
        raise SchedulingConflictError(
            "A slot with existing bookings or active holds cannot be reactivated"
        )

    cursor.execute(
        """
        SELECT appointment_id
        FROM appointments
        WHERE slot_id = %s AND status = 'CONFIRMED'
        LIMIT 1
        FOR UPDATE
        """,
        (slot_id,),
    )
    if cursor.fetchone():
        raise SchedulingConflictError(
            "A slot with an active appointment cannot be reactivated"
        )

    cursor.execute(
        """
        SELECT waitlist_entry_id
        FROM waitlist_entries
        WHERE slot_id = %s AND status IN ('WAITING', 'OFFERED')
        LIMIT 1
        FOR UPDATE
        """,
        (slot_id,),
    )
    if cursor.fetchone():
        raise SchedulingConflictError(
            "A slot with active waitlist entries cannot be reactivated"
        )

    cursor.execute(
        """
        SELECT blackout_id
        FROM blackout_dates
        WHERE doctor_id = %s
          AND start_at < %s
          AND end_at > %s
        LIMIT 1
        FOR UPDATE
        """,
        (doctor_id, slot["end_at"], slot["start_at"]),
    )
    if cursor.fetchone():
        raise SchedulingConflictError(
            "A slot overlapping a blackout period cannot be reactivated"
        )

    cursor.execute(
        """
        SELECT slot_id
        FROM slots
        WHERE doctor_id = %s
          AND slot_id <> %s
          AND status IN ('OPEN', 'BLOCKED')
          AND start_at < %s
          AND end_at > %s
        LIMIT 1
        FOR UPDATE
        """,
        (doctor_id, slot_id, slot["end_at"], slot["start_at"]),
    )
    if cursor.fetchone():
        raise SchedulingConflictError(
            "Another active slot overlaps this cancelled period"
        )

    cursor.execute(
        """
        UPDATE slots
        SET status = 'OPEN', closure_reason = NULL
        WHERE slot_id = %s
          AND doctor_id = %s
          AND status = 'CANCELLED'
          AND closure_reason = 'DOCTOR_CANCELLED'
          AND booked_count = 0
          AND active_hold_count = 0
        """,
        (slot_id, doctor_id),
    )
    if cursor.rowcount != 1:
        raise SchedulingConflictError("Slot state changed; refresh and try again")

    enqueue_slot_inventory(cursor, slot_id)
    return {"slot_id": int(slot_id), "status": "OPEN"}


def list_slots(cursor, doctor_id, query):
    start_date = query.get("start_at")
    end_date = query.get("end_at")

    sql = """
        SELECT
            slot_id,
            consultation_type_id,
            start_at,
            end_at,
            capacity,
            booked_count,
            status,
            created_at,
            updated_at
        FROM slots
        WHERE doctor_id = %s
    """

    params = [doctor_id]

    if start_date:
        sql += " AND start_at >= %s"
        params.append(parse_datetime(start_date))

    if end_date:
        sql += " AND start_at < %s"
        params.append(parse_datetime(end_date))

    sql += " ORDER BY start_at"

    cursor.execute(sql, params)
    return cursor.fetchall()


def create_blackout(cursor, doctor_id, data):
    start_at = parse_datetime(data.get("start_at"))
    end_at = parse_datetime(data.get("end_at"))
    reason = data.get("reason")

    if end_at <= start_at:
        raise ValueError("end_at must be later than start_at")

    if reason is not None and (
        not isinstance(reason, str) or len(reason) > 500
    ):
        raise ValueError("reason cannot exceed 500 characters")

    cursor.execute(
        """
        SELECT blackout_id
        FROM blackout_dates
        WHERE doctor_id = %s
          AND start_at < %s
          AND end_at > %s
        LIMIT 1
        """,
        (doctor_id, end_at, start_at),
    )

    if cursor.fetchone():
        raise SchedulingConflictError(
            "Blackout overlaps an existing blackout"
        )

    cursor.execute(
        """
        SELECT slot_id, booked_count, active_hold_count
        FROM slots
        WHERE doctor_id = %s
          AND start_at < %s
          AND end_at > %s
          AND status = 'OPEN'
        FOR UPDATE
        """,
        (doctor_id, end_at, start_at),
    )

    affected_slots = cursor.fetchall()

    if any(
        int(slot["booked_count"]) > 0
        or int(slot["active_hold_count"]) > 0
        for slot in affected_slots
    ):
        raise SchedulingConflictError(
            "Blackout affects booked or held slots. "
            "Resolve those appointments or holds first."
        )

    cursor.execute(
        """
        INSERT INTO blackout_dates (
            doctor_id,
            start_at,
            end_at,
            reason
        )
        VALUES (%s, %s, %s, %s)
        """,
        (doctor_id, start_at, end_at, reason),
    )

    blackout_id = cursor.lastrowid

    cursor.execute(
        """
        UPDATE slots
        SET status = 'BLOCKED', closure_reason = 'BLACKOUT'
        WHERE doctor_id = %s
          AND start_at < %s
          AND end_at > %s
          AND status = 'OPEN'
          AND booked_count = 0
        """,
        (doctor_id, end_at, start_at),
    )

    blocked_count = cursor.rowcount

    for slot in affected_slots:
        enqueue_slot_inventory(cursor, int(slot["slot_id"]))

    return blackout_id, blocked_count


def list_blackouts(cursor, doctor_id):
    cursor.execute(
        """
        SELECT
            blackout_id,
            start_at,
            end_at,
            reason,
            created_at
        FROM blackout_dates
        WHERE doctor_id = %s
        ORDER BY start_at
        """,
        (doctor_id,),
    )

    return cursor.fetchall()


def delete_blackout(cursor, doctor_id, blackout_id):
    """
    Remove one of the authenticated doctor's blackout periods.

    Only future slots that were blocked specifically by a blackout are
    reopened, and only when no other blackout still overlaps the slot.
    Every reopened slot is added to the inventory outbox in this transaction.
    """
    cursor.execute(
        """
        SELECT blackout_id, start_at, end_at
        FROM blackout_dates
        WHERE blackout_id = %s
          AND doctor_id = %s
        FOR UPDATE
        """,
        (blackout_id, doctor_id),
    )
    blackout = cursor.fetchone()
    if not blackout:
        raise LookupError("Blackout period not found")

    cursor.execute(
        "DELETE FROM blackout_dates WHERE blackout_id = %s AND doctor_id = %s",
        (blackout_id, doctor_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("Blackout period could not be removed")

    now_ist = datetime.now(IST).replace(tzinfo=None)
    cursor.execute(
        """
        SELECT s.slot_id
        FROM slots AS s
        WHERE s.doctor_id = %s
          AND s.start_at < %s
          AND s.end_at > %s
          AND s.start_at > %s
          AND s.status = 'BLOCKED'
          AND s.closure_reason = 'BLACKOUT'
          AND s.booked_count = 0
          AND s.active_hold_count = 0
          AND NOT EXISTS (
              SELECT 1
              FROM blackout_dates AS remaining
              WHERE remaining.doctor_id = s.doctor_id
                AND remaining.start_at < s.end_at
                AND remaining.end_at > s.start_at
          )
        FOR UPDATE
        """,
        (
            doctor_id,
            blackout["end_at"],
            blackout["start_at"],
            now_ist,
        ),
    )
    restorable_slots = cursor.fetchall()
    restored_ids = [int(row["slot_id"]) for row in restorable_slots]

    if restored_ids:
        placeholders = ", ".join(["%s"] * len(restored_ids))
        cursor.execute(
            f"""
            UPDATE slots
            SET status = 'OPEN', closure_reason = NULL
            WHERE slot_id IN ({placeholders})
              AND doctor_id = %s
              AND status = 'BLOCKED'
              AND closure_reason = 'BLACKOUT'
              AND booked_count = 0
              AND active_hold_count = 0
            """,
            (*restored_ids, doctor_id),
        )
        restored_count = cursor.rowcount
        for slot_id in restored_ids:
            enqueue_slot_inventory(cursor, slot_id)
    else:
        restored_count = 0

    return {
        "blackout_id": blackout_id,
        "slots_restored": restored_count,
    }


def handler(event, context):
    doctor_id = get_identity(event)

    if not doctor_id:
        return response(403, {
            "message": "Doctor authorization required"
        })

    http = event.get("requestContext", {}).get("http", {})
    method = (
        http.get("method") or event.get("httpMethod", "")
    ).upper()

    path = event.get("rawPath") or event.get("path") or ""
    query = event.get("queryStringParameters") or {}

    normalized_path = path.rstrip("/")
    is_blackout_route = (
        normalized_path.endswith("/blackout-dates")
        or "/blackout-dates/" in normalized_path
    )
    is_blackout_item_route = "/blackout-dates/" in normalized_path
    is_slot_route = normalized_path.endswith("/slots")
    is_slot_reactivation_route = (
        normalized_path.startswith("/doctor/slots/")
        and normalized_path.endswith("/reactivate")
    )

    if not is_blackout_route and not is_slot_route and not is_slot_reactivation_route:
        return response(404, {"message": "Route not found"})

    connection = None

    try:
        connection = get_connection()

        with connection.cursor() as cursor:
            ensure_active_doctor(
                cursor,
                doctor_id,
                lock=(method in ("POST", "DELETE")),
            )

            if is_slot_route and method == "GET":
                result = list_slots(cursor, doctor_id, query)
                connection.commit()
                return response(200, {"slots": result})

            if is_slot_route and method == "POST":
                data = get_body(event)
                slot = create_slot(cursor, doctor_id, data)
                connection.commit()

                return response(201, {
                    "message": "Slot created",
                    "slot_id": slot["slot_id"],
                    "end_at": slot["end_at"],
                    "status": "OPEN",
                })

            if is_slot_reactivation_route and method == "POST":
                slot_id = parse_positive_integer(
                    normalized_path.split("/")[-2], "slot_id"
                )
                result = reactivate_slot(cursor, doctor_id, slot_id)
                connection.commit()
                return response(200, {
                    "message": "Cancelled slot reactivated",
                    **result,
                })

            if is_blackout_item_route and method == "DELETE":
                raw_blackout_id = normalized_path.rsplit("/", 1)[-1]
                blackout_id = parse_positive_integer(
                    raw_blackout_id, "blackout_id"
                )
                result = delete_blackout(cursor, doctor_id, blackout_id)
                connection.commit()
                return response(200, {
                    "message": "Blackout removed",
                    **result,
                })

            if is_blackout_route and method == "GET" and not is_blackout_item_route:
                result = list_blackouts(cursor, doctor_id)
                connection.commit()
                return response(200, {"blackout_dates": result})

            if is_blackout_route and method == "POST" and not is_blackout_item_route:
                data = get_body(event)
                blackout_id, blocked_count = create_blackout(
                    cursor, doctor_id, data
                )
                connection.commit()

                return response(201, {
                    "message": "Blackout created",
                    "blackout_id": blackout_id,
                    "slots_blocked": blocked_count,
                })

        return response(405, {"message": "Method not allowed"})

    except SchedulingConflictError as exc:
        if connection:
            connection.rollback()
        return response(409, {"message": str(exc)})

    except ValueError as exc:
        if connection:
            connection.rollback()
        return response(400, {"message": str(exc)})

    except LookupError as exc:
        if connection:
            connection.rollback()
        return response(404, {"message": str(exc)})

    except Exception:
        if connection:
            connection.rollback()
        logger.exception("Scheduling and leave operation failed")
        return response(500, {"message": "Internal server error"})

    finally:
        if connection:
            connection.close()
