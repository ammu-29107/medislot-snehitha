import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
import pymysql
from boto3.dynamodb.conditions import Attr

logger = logging.getLogger()
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

ssm = boto3.client("ssm")
cloudwatch = boto3.client("cloudwatch")
dynamodb = boto3.resource("dynamodb")

DB_HOST = os.environ["DB_HOST"]
DB_NAME = os.getenv("DB_NAME", "medislot")
DB_USER = os.environ["DB_USER"]
DB_PASSWORD_PARAMETER = os.environ["DB_PASSWORD_PARAMETER"]
SLOT_INVENTORY_TABLE = os.environ["SLOT_INVENTORY_TABLE"]
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() == "true"
BATCH_SIZE = max(1, min(int(os.getenv("BATCH_SIZE", "100")), 500))
NOTIFICATION_READ_DAYS = int(os.getenv("NOTIFICATION_READ_DAYS", "90"))
NOTIFICATION_UNREAD_DAYS = int(os.getenv("NOTIFICATION_UNREAD_DAYS", "180"))
OUTBOX_RETENTION_DAYS = int(os.getenv("OUTBOX_RETENTION_DAYS", "30"))
PUBLISHED_OUTBOX_CLEANUP_ENABLED = (
    os.getenv("PUBLISHED_OUTBOX_CLEANUP_ENABLED", "false").strip().lower() == "true"
)
INVENTORY_OUTBOX_RETENTION_DAYS = int(
    os.getenv("INVENTORY_OUTBOX_RETENTION_DAYS", "30")
)
WAITLIST_RETENTION_DAYS = int(os.getenv("WAITLIST_RETENTION_DAYS", "30"))
RESCHEDULE_RETENTION_DAYS = int(os.getenv("RESCHEDULE_RETENTION_DAYS", "30"))
SLOT_WINDOW_DAYS = int(os.getenv("SLOT_WINDOW_DAYS", "30"))
MAX_CLEANUP_ATTEMPTS = int(os.getenv("MAX_CLEANUP_ATTEMPTS", "8"))
IST = ZoneInfo("Asia/Kolkata")
LOCK_SECONDS = 600

for _retention_days in (
    NOTIFICATION_READ_DAYS,
    NOTIFICATION_UNREAD_DAYS,
    OUTBOX_RETENTION_DAYS,
    INVENTORY_OUTBOX_RETENTION_DAYS,
    WAITLIST_RETENTION_DAYS,
    RESCHEDULE_RETENTION_DAYS,
    SLOT_WINDOW_DAYS,
):
    if _retention_days <= 0:
        raise ValueError("Retention periods and the slot window must be positive")


class CleanupSkipped(Exception):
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
        read_timeout=25,
        write_timeout=25,
        autocommit=False,
        charset="utf8mb4",
    )


def metric(name, value):
    try:
        cloudwatch.put_metric_data(
            Namespace="MediSlot",
            MetricData=[{"MetricName": name, "Value": float(value), "Unit": "Count"}],
        )
    except Exception:
        logger.exception("Could not publish retention metric %s", name)


def _delete_selected(
    connection, table, id_column, select_sql, params=(), allow_delete=True
):
    with connection.cursor() as cursor:
        cursor.execute(select_sql, (*params, BATCH_SIZE))
        rows = cursor.fetchall()
        ids = [row[id_column] for row in rows]
        if not ids:
            connection.commit()
            return 0
        if DRY_RUN or not allow_delete:
            connection.rollback()
            return len(ids)
        placeholders = ",".join(["%s"] * len(ids))
        cursor.execute(
            f"DELETE FROM {table} WHERE {id_column} IN ({placeholders})",
            tuple(ids),
        )
        deleted = cursor.rowcount
    connection.commit()
    return deleted


def cleanup_notifications(connection):
    return _delete_selected(
        connection,
        "user_notifications",
        "notification_id",
        """
        SELECT notification_id
        FROM user_notifications
        WHERE (is_read = 1 AND created_at < UTC_TIMESTAMP() - INTERVAL %s DAY)
           OR (is_read = 0 AND created_at < UTC_TIMESTAMP() - INTERVAL %s DAY)
        ORDER BY created_at, notification_id
        LIMIT %s
        FOR UPDATE SKIP LOCKED
        """,
        (NOTIFICATION_READ_DAYS, NOTIFICATION_UNREAD_DAYS),
    )


def cleanup_published_outbox(connection):
    return _delete_selected(
        connection,
        "outbox_events",
        "event_id",
        """
        SELECT event_id
        FROM outbox_events
        WHERE status = 'PUBLISHED'
          AND published_at < UTC_TIMESTAMP() - INTERVAL %s DAY
        ORDER BY published_at, event_id
        LIMIT %s
        FOR UPDATE SKIP LOCKED
        """,
        (OUTBOX_RETENTION_DAYS,),
        allow_delete=PUBLISHED_OUTBOX_CLEANUP_ENABLED,
    )


def cleanup_waitlist_offers(connection):
    return _delete_selected(
        connection,
        "waitlist_offers",
        "offer_id",
        """
        SELECT o.offer_id
        FROM waitlist_offers o
        INNER JOIN waitlist_entries e
          ON e.waitlist_entry_id = o.waitlist_entry_id
        WHERE o.status IN ('ACCEPTED', 'REJECTED', 'EXPIRED', 'CANCELLED')
          AND o.responded_at < UTC_TIMESTAMP() - INTERVAL %s DAY
          AND e.status IN ('BOOKED', 'CANCELLED', 'EXPIRED', 'DECLINED')
        ORDER BY o.responded_at, o.offer_id
        LIMIT %s
        FOR UPDATE SKIP LOCKED
        """,
        (WAITLIST_RETENTION_DAYS,),
    )


def cleanup_waitlist_entries(connection):
    return _delete_selected(
        connection,
        "waitlist_entries",
        "waitlist_entry_id",
        """
        SELECT e.waitlist_entry_id
        FROM waitlist_entries e
        WHERE e.status IN ('BOOKED', 'CANCELLED', 'EXPIRED', 'DECLINED')
          AND COALESCE(e.cancelled_at, e.joined_at)
              < UTC_TIMESTAMP() - INTERVAL %s DAY
          AND NOT EXISTS (
              SELECT 1
              FROM waitlist_offers o
              WHERE o.waitlist_entry_id = e.waitlist_entry_id
          )
        ORDER BY e.joined_at, e.waitlist_entry_id
        LIMIT %s
        FOR UPDATE SKIP LOCKED
        """,
        (WAITLIST_RETENTION_DAYS,),
    )


def cleanup_reschedule_operations(connection):
    return _delete_selected(
        connection,
        "reschedule_operations",
        "operation_id",
        """
        SELECT operation_id
        FROM reschedule_operations
        WHERE status IN ('COMPLETED', 'FAILED')
          AND updated_at < UTC_TIMESTAMP() - INTERVAL %s DAY
        ORDER BY updated_at, operation_id
        LIMIT %s
        FOR UPDATE SKIP LOCKED
        """,
        (RESCHEDULE_RETENTION_DAYS,),
    )


def cleanup_inventory_outbox(connection, inventory_table):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT o.inventory_event_id, o.slot_id, o.slot_version
            FROM slot_inventory_outbox o
            INNER JOIN slots s ON s.slot_id = o.slot_id
            WHERE o.status = 'APPLIED'
              AND o.applied_at < UTC_TIMESTAMP() - INTERVAL %s DAY
            ORDER BY o.applied_at, o.inventory_event_id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (INVENTORY_OUTBOX_RETENTION_DAYS, BATCH_SIZE),
        )
        events = cursor.fetchall()
        latest_version = {}
        for event in events:
            slot_id = int(event["slot_id"])
            if slot_id not in latest_version:
                item = inventory_table.get_item(
                    Key={"slotId": str(slot_id)},
                    ConsistentRead=True,
                ).get("Item")
                latest_version[slot_id] = (
                    int(item.get("sourceVersion", -1)) if item else -1
                )
        eligible = [
            int(event["inventory_event_id"])
            for event in events
            if latest_version[int(event["slot_id"])]
            >= int(event["slot_version"])
        ]
        if DRY_RUN:
            connection.rollback()
            return len(eligible), len(events) - len(eligible)
        if eligible:
            placeholders = ",".join(["%s"] * len(eligible))
            cursor.execute(
                "DELETE FROM slot_inventory_outbox "
                f"WHERE inventory_event_id IN ({placeholders})",
                tuple(eligible),
            )
            deleted = cursor.rowcount
        else:
            deleted = 0
    connection.commit()
    return deleted, len(events) - len(eligible)


def _slot_references(cursor, slot_id):
    checks = (
        (
            "appointments",
            "SELECT appointment_id FROM appointments WHERE slot_id=%s LIMIT 1",
        ),
        (
            "waitlist_entries",
            "SELECT waitlist_entry_id FROM waitlist_entries WHERE slot_id=%s LIMIT 1",
        ),
        (
            "reschedule_operations",
            "SELECT operation_id FROM reschedule_operations "
            "WHERE original_slot_id=%s OR target_slot_id=%s LIMIT 1",
        ),
        (
            "appointment_reschedule_history",
            "SELECT reschedule_id FROM appointment_reschedule_history "
            "WHERE previous_slot_id=%s OR new_slot_id=%s LIMIT 1",
        ),
        (
            "outbox_events",
            """
            SELECT event_id
            FROM outbox_events
            WHERE (aggregate_type='SLOT' AND aggregate_id=%s)
               OR JSON_UNQUOTE(JSON_EXTRACT(payload, '$.slot_id'))=%s
            LIMIT 1
            """,
        ),
    )
    for table_name, query in checks:
        params = (slot_id, slot_id) if table_name in (
            "reschedule_operations",
            "appointment_reschedule_history",
        ) else (str(slot_id), str(slot_id)) if table_name == "outbox_events" else (slot_id,)
        cursor.execute(query, params)
        if cursor.fetchone():
            return table_name
    return None


def stage_expired_slots(connection, now_ist):
    cutoff = now_ist - timedelta(days=SLOT_WINDOW_DAYS)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT s.slot_id
            FROM slots s
            WHERE s.end_at < %s
              AND s.status IN ('PASSED', 'COMPLETED', 'CANCELLED', 'BLOCKED')
              AND s.booked_count = 0
              AND s.active_hold_count = 0
              AND NOT EXISTS (
                  SELECT 1 FROM appointments a WHERE a.slot_id = s.slot_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM waitlist_entries w WHERE w.slot_id = s.slot_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM reschedule_operations r
                  WHERE r.original_slot_id = s.slot_id OR r.target_slot_id = s.slot_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM appointment_reschedule_history h
                  WHERE h.previous_slot_id = s.slot_id OR h.new_slot_id = s.slot_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM slot_inventory_outbox i WHERE i.slot_id = s.slot_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM outbox_events e
                  WHERE (e.aggregate_type = 'SLOT'
                         AND e.aggregate_id = CAST(s.slot_id AS CHAR))
                     OR JSON_UNQUOTE(JSON_EXTRACT(e.payload, '$.slot_id'))
                        = CAST(s.slot_id AS CHAR)
              )
            ORDER BY s.end_at, s.slot_id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (cutoff, BATCH_SIZE),
        )
        rows = cursor.fetchall()
        slot_ids = [int(row["slot_id"]) for row in rows]
        if DRY_RUN or not slot_ids:
            connection.rollback()
            return len(slot_ids)
        cursor.executemany(
            """
            INSERT IGNORE INTO slot_inventory_cleanup (slot_id, reason)
            VALUES (%s, 'EXPIRED_SLOT')
            """,
            [(slot_id,) for slot_id in slot_ids],
        )
    connection.commit()
    return len(slot_ids)


def _queue_failure(connection, slot_id, error):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT attempts
            FROM slot_inventory_cleanup
            WHERE slot_id=%s
            FOR UPDATE
            """,
            (slot_id,),
        )
        row = cursor.fetchone()
        if not row:
            connection.commit()
            return
        attempts = int(row["attempts"])
        manual_review = attempts >= MAX_CLEANUP_ATTEMPTS
        delay_seconds = min(60 * (2 ** max(attempts - 1, 0)), 3600)
        cursor.execute(
            """
            UPDATE slot_inventory_cleanup
            SET status=%s,
                next_attempt_at=UTC_TIMESTAMP() + INTERVAL %s SECOND,
                locked_until=NULL,
                last_error=%s
            WHERE slot_id=%s
            """,
            (
                "MANUAL_REVIEW" if manual_review else "FAILED",
                delay_seconds,
                str(error)[:2000],
                slot_id,
            ),
        )
    connection.commit()
    if manual_review:
        logger.error(
            "Slot cleanup %s requires manual review after %s attempts",
            slot_id,
            attempts,
        )
        metric("RetentionSlotCleanupManualReview", 1)


def process_slot_cleanup(connection, inventory_table, slot_id, now_ist):
    cutoff = now_ist - timedelta(days=SLOT_WINDOW_DAYS)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT slot_id, end_at, status, booked_count, active_hold_count, "
                "inventory_version FROM slots WHERE slot_id=%s FOR UPDATE",
                (slot_id,),
            )
            slot = cursor.fetchone()
            if slot:
                if (
                    slot["end_at"] >= cutoff
                    or slot["end_at"] >= now_ist
                    or slot["status"] not in (
                        "PASSED", "COMPLETED", "CANCELLED", "BLOCKED"
                    )
                    or int(slot["booked_count"]) != 0
                    or int(slot["active_hold_count"]) != 0
                ):
                    raise CleanupSkipped(
                        "Slot no longer meets expired cleanup criteria"
                    )
                reference = _slot_references(cursor, slot_id)
                if reference:
                    raise CleanupSkipped(f"Slot remains referenced by {reference}")
                cursor.execute(
                    "SELECT inventory_event_id, status, applied_at "
                    "FROM slot_inventory_outbox WHERE slot_id=%s FOR UPDATE",
                    (slot_id,),
                )
                inventory_events = cursor.fetchall()
                if any(
                    event["status"] != "APPLIED"
                    or not event["applied_at"]
                    or event["applied_at"]
                    >= datetime.now(timezone.utc).replace(tzinfo=None)
                    - timedelta(days=INVENTORY_OUTBOX_RETENTION_DAYS)
                    for event in inventory_events
                ):
                    raise CleanupSkipped(
                        "Inventory outbox has unapplied or recently applied events"
                    )
                item = inventory_table.get_item(
                    Key={"slotId": str(slot_id)},
                    ConsistentRead=True,
                ).get("Item")
                if item and int(item.get("sourceVersion", -1)) < int(
                    slot["inventory_version"]
                ):
                    raise CleanupSkipped(
                        "DynamoDB inventory projection is behind MySQL"
                    )
                projection_version = (
                    int(item["sourceVersion"]) if item else None
                )
            if DRY_RUN:
                connection.rollback()
                return "DRY_RUN"
            delete_options = (
                {
                    "ConditionExpression": Attr("sourceVersion").eq(
                        projection_version
                    )
                }
                if slot and projection_version is not None
                else {"ConditionExpression": Attr("sourceVersion").not_exists()}
            )
            inventory_table.delete_item(
                Key={"slotId": str(slot_id)},
                **delete_options,
            )
            if slot:
                cursor.execute(
                    "DELETE FROM slot_inventory_outbox WHERE slot_id=%s AND status='APPLIED'",
                    (slot_id,),
                )
                cursor.execute("DELETE FROM slots WHERE slot_id=%s", (slot_id,))
                if cursor.rowcount != 1:
                    raise RuntimeError("Slot changed during final cleanup")
            cursor.execute(
                "DELETE FROM slot_inventory_cleanup WHERE slot_id=%s",
                (slot_id,),
            )
        connection.commit()
        return "DELETED"
    except CleanupSkipped as exc:
        connection.rollback()
        if not DRY_RUN:
            _queue_failure(connection, slot_id, exc)
        logger.warning("Slot cleanup skipped or failed for slot %s: %s", slot_id, exc)
        return "SKIPPED"
    except Exception as exc:
        connection.rollback()
        if not DRY_RUN:
            _queue_failure(connection, slot_id, exc)
        logger.exception("Slot cleanup failed for slot %s", slot_id)
        return "FAILED"


def process_slot_cleanup_queue(connection, inventory_table, now_ist):
    lock_until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
        seconds=LOCK_SECONDS
    )
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT slot_id
            FROM slot_inventory_cleanup
            WHERE (status IN ('PENDING','FAILED')
                   AND next_attempt_at <= UTC_TIMESTAMP())
               OR (status = 'PROCESSING' AND locked_until <= UTC_TIMESTAMP())
            ORDER BY next_attempt_at, slot_id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (BATCH_SIZE,),
        )
        slot_ids = [int(row["slot_id"]) for row in cursor.fetchall()]
        if not slot_ids:
            connection.commit()
            return {"processed": 0, "deleted": 0, "failed": 0}
        placeholders = ",".join(["%s"] * len(slot_ids))
        if not DRY_RUN:
            cursor.execute(
                f"""
                UPDATE slot_inventory_cleanup
                SET status='PROCESSING', attempts=attempts+1,
                    locked_until=%s, last_error=NULL
                WHERE slot_id IN ({placeholders})
                """,
                (lock_until, *slot_ids),
            )
        else:
            connection.rollback()
    connection.commit()
    deleted = skipped = failed = 0
    for slot_id in slot_ids:
        result = process_slot_cleanup(connection, inventory_table, slot_id, now_ist)
        if result == "DELETED":
            deleted += 1
        elif result == "FAILED":
            failed += 1
        elif result == "SKIPPED":
            skipped += 1
    return {
        "processed": len(slot_ids),
        "deleted": deleted,
        "skipped": skipped,
        "failed": failed,
    }


def slot_cleanup_queue_metrics(connection):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                SUM(status IN ('PENDING','PROCESSING')) AS active_count,
                SUM(status = 'FAILED') AS failed_count,
                SUM(status = 'MANUAL_REVIEW') AS manual_review_count,
                COALESCE(
                    MAX(TIMESTAMPDIFF(MINUTE, created_at, UTC_TIMESTAMP())),
                    0
                ) AS oldest_age_minutes
            FROM slot_inventory_cleanup
            """
        )
        row = cursor.fetchone() or {}
    return {
        "active": int(row.get("active_count") or 0),
        "failed": int(row.get("failed_count") or 0),
        "manual_review": int(row.get("manual_review_count") or 0),
        "oldest_age_minutes": int(row.get("oldest_age_minutes") or 0),
    }


def handler(event, context):
    now_ist = datetime.now(IST).replace(tzinfo=None)
    inventory_table = dynamodb.Table(SLOT_INVENTORY_TABLE)
    connection = get_connection()
    try:
        verb = "eligible" if DRY_RUN else "deleted"
        counts = {
            f"notifications_{verb}": cleanup_notifications(connection),
            (
                "outbox_events_eligible"
                if DRY_RUN or not PUBLISHED_OUTBOX_CLEANUP_ENABLED
                else "outbox_events_deleted"
            ): cleanup_published_outbox(connection),
            f"waitlist_offers_{verb}": cleanup_waitlist_offers(connection),
            f"waitlist_entries_{verb}": cleanup_waitlist_entries(connection),
            f"reschedule_operations_{verb}": cleanup_reschedule_operations(connection),
        }
        inventory_deleted, inventory_skipped = cleanup_inventory_outbox(
            connection, inventory_table
        )
        counts[f"inventory_outbox_{verb}"] = inventory_deleted
        counts["inventory_outbox_skipped_projection_behind"] = inventory_skipped
        staged_slots = stage_expired_slots(connection, now_ist)
        counts[f"expired_slots_{'eligible' if DRY_RUN else 'queued'}"] = staged_slots
        slot_counts = process_slot_cleanup_queue(
            connection, inventory_table, now_ist
        )
        queue_metrics = slot_cleanup_queue_metrics(connection)
        for name, value in counts.items():
            if isinstance(value, int) and not isinstance(value, bool):
                metric(f"Retention{name.title().replace('_', '')}", value)
        for name, value in slot_counts.items():
            metric(f"RetentionSlotCleanup{name.title()}", value)
        for name, value in queue_metrics.items():
            suffix = "".join(part.title() for part in name.split("_"))
            metric(f"RetentionSlotCleanupQueue{suffix}", value)
        counts["slot_cleanup"] = slot_counts
        counts["slot_cleanup_queue"] = queue_metrics
        counts["dry_run"] = DRY_RUN
        logger.info("Retention cleanup completed: %s", counts)
        return {"statusCode": 200, "body": counts}
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit("Invoke this module through the Lambda handler")
