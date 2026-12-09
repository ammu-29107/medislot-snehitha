
import os
import json
import logging
import uuid
from datetime import datetime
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
        read_timeout=30,
        write_timeout=30,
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


def enqueue_appointment_event(cursor, appointment_id, event_type, payload):
    cursor.execute(
        """
        INSERT INTO outbox_events (
            event_uuid, aggregate_type, aggregate_id,
            event_type, payload, status
        )
        VALUES (%s, 'APPOINTMENT', %s, %s, %s, 'PENDING')
        """,
        (
            str(uuid.uuid4()),
            str(appointment_id),
            event_type,
            json.dumps(payload, default=str),
        ),
    )


def handler(event, context):
    connection = None

    try:
        # MySQL DATETIME values are stored as IST local time.
        now_ist = datetime.now(IST).replace(tzinfo=None)

        connection = get_connection()

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT slot_id, booked_count
                FROM slots
                WHERE status = 'OPEN'
                  AND end_at <= %s
                FOR UPDATE
                """,
                (now_ist,),
            )

            expired_slots = cursor.fetchall()
            passed_count = 0
            completed_count = 0

            for slot in expired_slots:
                slot_id = int(slot["slot_id"])
                target_status = (
                    "COMPLETED"
                    if int(slot.get("booked_count") or 0) > 0
                    else "PASSED"
                )
                cursor.execute(
                    """
                    UPDATE slots
                    SET status = %s
                    WHERE slot_id = %s
                      AND status = 'OPEN'
                      AND end_at <= %s
                    """,
                    (target_status, slot_id, now_ist),
                )
                if cursor.rowcount:
                    if target_status == "PASSED":
                        passed_count += 1
                    else:
                        completed_count += 1
                    enqueue_slot_inventory(cursor, slot_id)

        connection.commit()

        logger.info(
            "Slot maintenance completed. Updated %s slots.",
            completed_count,
        )

        return {
            "statusCode": 200,
            "body": json.dumps({
                "message": "Slot maintenance completed",
                "slots_marked_passed": passed_count,
                "slots_marked_completed": completed_count,
                "processed_at": now_ist.isoformat(),
                "timezone": "Asia/Kolkata",
            }),
        }

    except Exception:
        if connection:
            connection.rollback()

        logger.exception("Slot maintenance failed")
        raise

    finally:
        if connection:
            connection.close()
