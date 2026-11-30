"""M6 asynchronous processor: waitlist promotion, expiry, reminders and notifications.

MySQL remains the business system of record. DynamoDB is used only for the
notification dispatch deduplication log. All time comparisons use IST-naive
values because MediSlot stores its appointment wall-clock values in IST.
"""
import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pymysql
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))
ssm = boto3.client("ssm")
sns = boto3.client("sns")
dynamodb = boto3.resource("dynamodb")
events = boto3.client("events")
cloudwatch = boto3.client("cloudwatch")

DB_HOST = os.environ["DB_HOST"]
DB_NAME = os.getenv("DB_NAME", "medislot")
DB_USER = os.environ["DB_USER"]
DB_PASSWORD_PARAMETER = os.environ["DB_PASSWORD_PARAMETER"]
DISPATCH_TABLE = os.environ["NOTIFICATION_DISPATCH_TABLE"]
PATIENT_TOPIC_ARN = os.environ["PATIENT_NOTIFICATION_TOPIC_ARN"]
DOCTOR_TOPIC_ARN = os.environ["DOCTOR_NOTIFICATION_TOPIC_ARN"]
EVENT_BUS_NAME = os.getenv("EVENT_BUS_NAME", "default")
DISPATCH_TABLE_OBJ = dynamodb.Table(DISPATCH_TABLE)
IST = ZoneInfo("Asia/Kolkata")


def metric(name, value=1):
    cloudwatch.put_metric_data(
        Namespace="MediSlot",
        MetricData=[{"MetricName": name, "Value": float(value), "Unit": "Count"}],
    )

def now_ist():
    return datetime.now(IST).replace(tzinfo=None)


def setting(name, fallback):
    path = f"/{os.getenv('PROJECT_NAME', 'medislot')}/{os.getenv('ENVIRONMENT', 'dev')}/{name}"
    try:
        return int(ssm.get_parameter(Name=path)["Parameter"]["Value"])
    except Exception:
        logger.exception("Could not read SSM setting %s; using fallback for local execution", path)
        return int(fallback)


def db():
    password = ssm.get_parameter(Name=DB_PASSWORD_PARAMETER, WithDecryption=True)["Parameter"]["Value"]
    return pymysql.connect(
        host=DB_HOST, user=DB_USER, password=password, database=DB_NAME,
        port=3306, cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=5, read_timeout=25, write_timeout=25,
        autocommit=False, charset="utf8mb4",
    )


def enqueue_inventory(cur, slot_id):
    cur.execute("UPDATE slots SET inventory_version=inventory_version+1 WHERE slot_id=%s", (slot_id,))
    if cur.rowcount != 1:
        raise RuntimeError("Could not increment slot inventory version")
    cur.execute("SELECT inventory_version FROM slots WHERE slot_id=%s", (slot_id,))
    version = int(cur.fetchone()["inventory_version"])
    cur.execute("INSERT INTO slot_inventory_outbox(slot_id,slot_version) VALUES(%s,%s)", (slot_id, version))


def insert_outbox(cur, aggregate_id, event_type, payload):
    cur.execute(
        "INSERT INTO outbox_events(event_uuid,aggregate_type,aggregate_id,event_type,payload,status) "
        "VALUES(%s,'SLOT',%s,%s,%s,'PENDING')",
        (str(uuid.uuid4()), str(aggregate_id), event_type, json.dumps(payload, default=str)),
    )


def promote_next(slot_id):
    """Atomically reserve one seat for the oldest eligible waiter."""
    hold_minutes = setting("waitlist/hold_minutes", 15)
    connection = db()
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT slot_id,status,start_at,capacity,booked_count,active_hold_count FROM slots WHERE slot_id=%s FOR UPDATE", (slot_id,))
            slot = cur.fetchone()
            if not slot or slot["status"] != "OPEN" or slot["start_at"] <= now_ist():
                connection.commit()
                return {"status": "SKIPPED", "reason": "slot unavailable"}
            if int(slot["booked_count"]) + int(slot["active_hold_count"]) >= int(slot["capacity"]):
                connection.commit()
                return {"status": "SKIPPED", "reason": "no free capacity"}
            # A live offer owns the only hold for the newly freed seat.
            cur.execute("""SELECT o.offer_id FROM waitlist_offers o
                           INNER JOIN waitlist_entries w ON w.waitlist_entry_id=o.waitlist_entry_id
                           WHERE w.slot_id=%s AND o.status='PENDING' AND o.expires_at>%s
                           LIMIT 1 FOR UPDATE""", (slot_id, now_ist()))
            if cur.fetchone():
                connection.commit()
                return {"status": "SKIPPED", "reason": "live offer already exists"}
            cur.execute("""SELECT waitlist_entry_id,patient_id FROM waitlist_entries
                           WHERE slot_id=%s AND status='WAITING'
                           ORDER BY joined_at,waitlist_entry_id LIMIT 1 FOR UPDATE""", (slot_id,))
            entry = cur.fetchone()
            if not entry:
                connection.commit()
                return {"status": "EMPTY"}
            cur.execute("UPDATE slots SET active_hold_count=active_hold_count+1 WHERE slot_id=%s AND booked_count+active_hold_count<capacity", (slot_id,))
            if cur.rowcount != 1:
                raise RuntimeError("Slot capacity changed while promoting waitlist")
            expires = now_ist() + timedelta(minutes=hold_minutes)
            cur.execute("UPDATE waitlist_entries SET status='OFFERED' WHERE waitlist_entry_id=%s AND status='WAITING'", (entry["waitlist_entry_id"],))
            if cur.rowcount != 1:
                raise RuntimeError("Waitlist entry changed during promotion")
            cur.execute("INSERT INTO waitlist_offers(waitlist_entry_id,status,offered_at,expires_at) VALUES(%s,'PENDING',%s,%s)", (entry["waitlist_entry_id"], now_ist(), expires))
            offer_id = int(cur.lastrowid)
            enqueue_inventory(cur, int(slot_id))
            insert_outbox(cur, slot_id, "WaitlistHoldOfferIssued", {"slot_id": int(slot_id), "offer_id": offer_id, "waitlist_entry_id": int(entry["waitlist_entry_id"]), "patient_id": int(entry["patient_id"]), "expires_at": expires.isoformat()})
        connection.commit()
        metric("WaitlistPromotions")
        return {"status": "OFFERED", "offer_id": offer_id, "patient_id": int(entry["patient_id"]), "expires_at": expires.isoformat()}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def expire_offers():
    now = now_ist()
    connection = db()
    expired_slots = []
    try:
        with connection.cursor() as cur:
            cur.execute("""SELECT o.offer_id,w.waitlist_entry_id,w.slot_id,w.patient_id
                           FROM waitlist_offers o JOIN waitlist_entries w ON w.waitlist_entry_id=o.waitlist_entry_id
                           WHERE o.status='PENDING' AND o.expires_at<=%s
                           ORDER BY o.expires_at LIMIT 100 FOR UPDATE SKIP LOCKED""", (now,))
            rows = cur.fetchall()
            for row in rows:
                cur.execute("UPDATE waitlist_offers SET status='EXPIRED',responded_at=%s WHERE offer_id=%s AND status='PENDING'", (now, row["offer_id"]))
                if cur.rowcount != 1:
                    continue
                cur.execute("UPDATE waitlist_entries SET status='EXPIRED' WHERE waitlist_entry_id=%s AND status='OFFERED'", (row["waitlist_entry_id"],))
                cur.execute("UPDATE slots SET active_hold_count=active_hold_count-1 WHERE slot_id=%s AND active_hold_count>0", (row["slot_id"],))
                if cur.rowcount != 1:
                    raise RuntimeError("Expired offer hold counter is inconsistent")
                enqueue_inventory(cur, int(row["slot_id"]))
                insert_outbox(cur, row["slot_id"], "WaitlistHoldOfferExpired", {"slot_id": int(row["slot_id"]), "offer_id": int(row["offer_id"]), "waitlist_entry_id": int(row["waitlist_entry_id"]), "patient_id": int(row["patient_id"])})
                expired_slots.append(int(row["slot_id"]))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    # Each call is safe to repeat; promotion itself serializes on the slot row.
    if expired_slots:
        metric("OffersExpired", len(expired_slots))
    promotions = [promote_next(slot_id) for slot_id in sorted(set(expired_slots))]
    return {"expired": len(expired_slots), "promotions": promotions}


def claim_and_publish(dispatch_key, topic_arn, subject, message, attributes=None):
    """Publish at-least-once with a reclaimable lease for crashed workers."""
    now_epoch = int(datetime.now().timestamp())
    ttl = now_epoch + 30 * 24 * 60 * 60
    lease_until = now_epoch + 300
    try:
        DISPATCH_TABLE_OBJ.put_item(
            Item={
                "notificationId": dispatch_key,
                "status": "SENDING",
                "leaseUntil": lease_until,
                "expiryTimestamp": ttl,
                "attempts": 1,
            },
            ConditionExpression="attribute_not_exists(notificationId)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        existing = DISPATCH_TABLE_OBJ.get_item(
            Key={"notificationId": dispatch_key}, ConsistentRead=True
        ).get("Item", {})
        if existing.get("status") == "SENT":
            return False
        if existing.get("status") != "SENDING" or int(existing.get("leaseUntil", 0)) >= now_epoch:
            return False
        try:
            DISPATCH_TABLE_OBJ.update_item(
                Key={"notificationId": dispatch_key},
                UpdateExpression="SET leaseUntil=:lease, expiryTimestamp=:ttl ADD attempts :one",
                ConditionExpression="#s=:sending AND (attribute_not_exists(leaseUntil) OR leaseUntil=:expired)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":lease": lease_until, ":ttl": ttl, ":sending": "SENDING",
                    ":expired": int(existing.get("leaseUntil", 0)), ":one": 1,
                },
            )
        except ClientError as claim_error:
            if claim_error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
    try:
        sns.publish(
            TopicArn=topic_arn, Subject=subject[:100],
            Message=json.dumps(message, default=str),
            MessageAttributes=attributes or {},
        )
        DISPATCH_TABLE_OBJ.update_item(
            Key={"notificationId": dispatch_key},
            UpdateExpression="SET #s=:sent, sentAt=:sentAt REMOVE leaseUntil",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":sent": "SENT", ":sentAt": datetime.utcnow().isoformat()},
        )
        return True
    except Exception:
        # Leave a short lease: a crashed/rejected delivery can be retried, while
        # concurrent consumers cannot immediately publish the same message.
        logger.exception("Notification dispatch failed for %s", dispatch_key)
        raise


def process_notification(detail):
    event_type = detail.get("event_type") or detail.get("detail-type") or "MediSlotEvent"
    payload = detail.get("payload", detail)
    if isinstance(payload, str):
        payload = json.loads(payload)
    event_uuid = detail.get("event_uuid") or detail.get("id") or str(uuid.uuid4())
    if event_type == "AppointmentReminderDue":
        appointment_id = payload.get("appointment_id")
        slot_id = payload.get("slot_id")
        if not appointment_id or not slot_id:
            return {"event_type": event_type, "dispatched": 0, "reason": "missing appointment/slot identity"}
        connection = db()
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT slot_id,status FROM appointments WHERE appointment_id=%s", (appointment_id,))
                current = cur.fetchone()
            connection.commit()
        finally:
            connection.close()
        if not current or current["status"] != "CONFIRMED" or int(current["slot_id"]) != int(slot_id):
            return {"event_type": event_type, "dispatched": 0, "reason": "stale reminder ignored"}
    recipients = []
    patient_id = payload.get("patient_id")
    doctor_id = payload.get("doctor_id")
    if event_type in ("AppointmentBooked", "APPOINTMENT_BOOKED", "APPOINTMENT_CONFIRMED", "AppointmentRescheduled", "AppointmentCancelled", "APPOINTMENT_CANCELLED", "AppointmentNoShow", "AppointmentReminderDue"):

        if patient_id:
            recipients.append(("PATIENT", str(patient_id), PATIENT_TOPIC_ARN))
        is_doctor_cancel = payload.get("status") == "CANCELLED_BY_DOCTOR"
        if doctor_id and not is_doctor_cancel and event_type != "AppointmentReminderDue":
            recipients.append(("DOCTOR", str(doctor_id), DOCTOR_TOPIC_ARN))
    elif event_type in ("WaitlistHoldOfferIssued", "WaitlistHoldOfferExpired") and patient_id:
        recipients.append(("PATIENT", str(patient_id), PATIENT_TOPIC_ARN))
    elif event_type in ("Reminder24Hours", "Reminder2Hours") and patient_id:
        recipients.append(("PATIENT", str(patient_id), PATIENT_TOPIC_ARN))
    if not doctor_id or not patient_id:
        # Enrich event payloads from the appointment system of record.
        appointment_id = payload.get("appointment_id")
        if appointment_id:
            connection = db()
            try:
                with connection.cursor() as cur:
                    cur.execute("SELECT a.patient_id,s.doctor_id FROM appointments a JOIN slots s ON s.slot_id=a.slot_id WHERE a.appointment_id=%s", (appointment_id,))
                    row = cur.fetchone()
                connection.commit()
            finally:
                connection.close()
            if row:
                if not patient_id:
                    recipients.append(("PATIENT", str(row["patient_id"]), PATIENT_TOPIC_ARN))
                if not doctor_id and payload.get("status") != "CANCELLED_BY_DOCTOR":
                    recipients.append(("DOCTOR", str(row["doctor_id"]), DOCTOR_TOPIC_ARN))
    sent = 0
    for role, recipient_id, topic in recipients:
        key = f"{event_uuid}#{role}#{recipient_id}"
        if claim_and_publish(key, topic, f"MediSlot: {event_type}", {"event": event_type, "recipient_role": role, "recipient_id": recipient_id, "payload": payload}):
            sent += 1
    if sent:
        metric("NotificationsDispatched", sent)
    return {"event_type": event_type, "dispatched": sent}


def dispatch_reminders():
    """Create deterministic reminder outbox events; delivery follows EventBridge/SQS/SNS."""
    now = now_ist()
    created = 0
    connection = db()
    try:
        with connection.cursor() as cur:
            reminder_1 = setting("reminders/first_hours", 24)
            reminder_2 = setting("reminders/second_hours", 2)
            for hours, label in ((reminder_1, "24_HOUR"), (reminder_2, "2_HOUR")):
                low = now + timedelta(hours=hours) - timedelta(minutes=3)
                high = now + timedelta(hours=hours) + timedelta(minutes=3)
                cur.execute("""SELECT a.appointment_id,a.patient_id,s.doctor_id,s.slot_id,s.start_at
                               FROM appointments a JOIN slots s ON s.slot_id=a.slot_id
                               WHERE a.status='CONFIRMED' AND s.start_at BETWEEN %s AND %s
                               ORDER BY s.start_at""", (low, high))
                for row in cur.fetchall():
                    appointment_id = int(row["appointment_id"])
                    slot_id = int(row["slot_id"])
                    event_uuid = str(uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"medislot:reminder:{appointment_id}:{slot_id}:{label}",
                    ))
                    payload = {
                        "appointment_id": appointment_id,
                        "patient_id": int(row["patient_id"]),
                        "doctor_id": int(row["doctor_id"]),
                        "slot_id": slot_id,
                        "reminder_type": label,
                        "scheduled_start": row["start_at"].isoformat(),
                    }
                    cur.execute("""INSERT IGNORE INTO outbox_events
                        (event_uuid,aggregate_type,aggregate_id,event_type,payload,status)
                        VALUES(%s,'APPOINTMENT',%s,'AppointmentReminderDue',%s,'PENDING')""",
                        (event_uuid, str(appointment_id), json.dumps(payload)))
                    created += cur.rowcount
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {"reminder_events_created": created}


def process_no_shows():
    grace = setting("appointments/no_show_grace_minutes", 30)
    cutoff = now_ist() - timedelta(minutes=grace)
    connection = db()
    changed = 0
    try:
        with connection.cursor() as cur:
            cur.execute("""SELECT a.appointment_id,a.patient_id,s.doctor_id,s.slot_id,s.end_at
                           FROM appointments a JOIN slots s ON s.slot_id=a.slot_id
                           WHERE a.status='CONFIRMED' AND s.end_at<=%s
                           ORDER BY s.end_at LIMIT 200 FOR UPDATE SKIP LOCKED""", (cutoff,))
            rows = cur.fetchall()
            for row in rows:
                cur.execute("UPDATE appointments SET status='NO_SHOW' WHERE appointment_id=%s AND status='CONFIRMED'", (row["appointment_id"],))
                if cur.rowcount != 1:
                    continue
                cur.execute("INSERT INTO appointment_status_history(appointment_id,previous_status,new_status,changed_by_role,changed_by_id,reason) VALUES(%s,'CONFIRMED','NO_SHOW','SYSTEM',0,'Automatically marked no-show after configured grace period')", (row["appointment_id"],))
                insert_outbox(cur, row["slot_id"], "AppointmentNoShow", {"appointment_id": int(row["appointment_id"]), "patient_id": int(row["patient_id"]), "doctor_id": int(row["doctor_id"]), "slot_id": int(row["slot_id"]), "refund_percentage": 0})
                changed += 1
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {"marked_no_show": changed}


def handler(event, context):
    # EventBridge invokes scheduled actions; SQS invokes notification delivery.
    action = event.get("action")
    if action == "expire_offers":
        return expire_offers()
    if action == "dispatch_reminders":
        return dispatch_reminders()
    if action == "process_no_shows":
        return process_no_shows()
    if "Records" in event:
        outcomes = []
        for record in event["Records"]:
            body = json.loads(record["body"])
            detail = body.get("detail", body)
            outcomes.append(process_notification(detail))
        return {"processed": len(outcomes), "results": outcomes}
    # EventBridge event rule for SlotSeatFreed / WaitlistHoldOfferIssued.
    detail = event.get("detail", {})
    event_type = detail.get("event_type") or event.get("detail-type")
    payload = detail.get("payload", detail)
    if isinstance(payload, str):
        payload = json.loads(payload)
    if event_type in ("SlotSeatFreed", "SLOT_SEAT_FREED", "APPOINTMENT_CANCELLED"):
        return promote_next(int(payload["slot_id"]))
    if event_type in ("WaitlistHoldOfferIssued", "WaitlistHoldOfferExpired"):
        return process_notification(detail)
    return {"status": "IGNORED", "event_type": event_type}
