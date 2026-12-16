"""Appointment notification delivery and reminder generation.

RDS outbox/EventBridge/SQS carry domain events. Amazon SES sends personalized
transactional emails; RDS stores dashboard notifications. DynamoDB stores
notification dispatch deduplication and lease state.
"""
import json
import html
import hashlib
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
ses = boto3.client("sesv2")
dynamodb = boto3.resource("dynamodb")
cloudwatch = boto3.client("cloudwatch")

DB_HOST = os.environ["DB_HOST"]
DB_NAME = os.getenv("DB_NAME", "medislot")
DB_USER = os.environ["DB_USER"]
DB_PASSWORD_PARAMETER = os.environ["DB_PASSWORD_PARAMETER"]
DISPATCH_TABLE = os.environ["NOTIFICATION_DISPATCH_TABLE"]
EMAIL = os.environ["EMAIL"]
SES_CONFIGURATION_SET = os.getenv("SES_CONFIGURATION_SET")
DISPATCH_TABLE_OBJ = dynamodb.Table(DISPATCH_TABLE)
IST = ZoneInfo("Asia/Kolkata")


def metric(name, value=1):
    try:
        cloudwatch.put_metric_data(
            Namespace="MediSlot",
            MetricData=[
                {
                    "MetricName": name,
                    "Value": float(value),
                    "Unit": "Count",
                }
            ],
        )
    except Exception:
        logger.exception("Could not publish CloudWatch metric %s", name)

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
        port=int(os.getenv("DB_PORT", "3306")), cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=5, read_timeout=25, write_timeout=25,
        autocommit=False, charset="utf8mb4",
    )




def notification_copy(event_type, payload, role):
    """Create concise, role-aware dashboard and email copy."""
    status = payload.get("status")
    appointment_id = payload.get("appointment_id")
    booking_ref = payload.get("booking_reference")
    if event_type in ("APPOINTMENT_CONFIRMED", "AppointmentBooked"):
        title = "Appointment confirmed"
        message = "Your appointment has been confirmed." if role == "PATIENT" else "A patient has booked an appointment with you."
    elif event_type == "AppointmentRescheduled":
        title = "Appointment rescheduled"
        message = "Your appointment has been rescheduled." if role == "PATIENT" else "An appointment with you has been rescheduled."
    elif event_type in ("APPOINTMENT_CANCELLED", "AppointmentCancelled"):
        title = "Appointment cancelled"
        message = "Your appointment was cancelled." if role == "PATIENT" else "An appointment with you was cancelled."
    elif event_type == "AppointmentReminderDue":
        title = "Appointment reminder"
        message = "You have an upcoming appointment." if role == "PATIENT" else "You have an upcoming patient appointment."
    elif event_type == "WaitlistJoined":
        title = "Waitlist registration confirmed"
        message = "You have successfully joined the waitlist for this appointment slot. We will notify you if a slot becomes available."
    elif event_type == "WaitlistHoldOfferIssued":
        title = "Appointment slot available"
        message = "A slot is available. Accept the offer before it expires."
    elif event_type == "WaitlistHoldOfferExpired":
        title = "Waitlist offer expired"
        message = "Your appointment offer has expired."
    elif event_type == "AppointmentNoShow":
        title = "Patient marked as no-show"
        message = "The appointment was marked as no-show."
    else:
        title = "MediSlot update"
        message = "There is an update to your MediSlot account."
    if booking_ref:
        message += f" Booking reference: {booking_ref}."
    if appointment_id:
        message += f" Appointment ID: {appointment_id}."
    return title, message


def claim_dispatch(dispatch_key):
    """Claim an idempotent notification dispatch with a reclaimable lease."""
    now_epoch = int(datetime.now().timestamp())
    ttl = now_epoch + 30 * 24 * 60 * 60
    lease_until = now_epoch + 300
    try:
        DISPATCH_TABLE_OBJ.put_item(
            Item={"notificationId": dispatch_key, "status": "SENDING",
                  "leaseUntil": lease_until, "expiryTimestamp": ttl, "attempts": 1},
            ConditionExpression="attribute_not_exists(notificationId)",
        )
        return True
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
                ExpressionAttributeValues={":lease": lease_until, ":ttl": ttl,
                    ":sending": "SENDING", ":expired": int(existing.get("leaseUntil", 0)), ":one": 1},
            )
            return True
        except ClientError as claim_error:
            if claim_error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise


def mark_dispatch_sent(dispatch_key):
    DISPATCH_TABLE_OBJ.update_item(
        Key={"notificationId": dispatch_key},
        UpdateExpression="SET #s=:sent, sentAt=:sentAt REMOVE leaseUntil, lastError",
        ConditionExpression="#s=:sending",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":sent": "SENT", ":sentAt": datetime.utcnow().isoformat(), ":sending": "SENDING"},
    )


def mark_dispatch_skipped(dispatch_key, reason):
    """Finish a dispatch that cannot be emailed, without claiming it was sent."""
    DISPATCH_TABLE_OBJ.update_item(
        Key={"notificationId": dispatch_key},
        UpdateExpression="SET #s=:skipped, skipReason=:reason, skippedAt=:at REMOVE leaseUntil",
        ConditionExpression="#s=:sending",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":skipped": "SKIPPED_NO_EMAIL",
            ":reason": reason,
            ":at": datetime.utcnow().isoformat(),
            ":sending": "SENDING",
        },
    )


def record_dispatch_error(dispatch_key, error):
    """Record the latest send error while retaining the lease for safe retry."""
    try:
        DISPATCH_TABLE_OBJ.update_item(
            Key={"notificationId": dispatch_key},
            UpdateExpression="SET lastError=:error, lastErrorAt=:at",
            ExpressionAttributeValues={
                ":error": str(error)[:1000],
                ":at": datetime.utcnow().isoformat(),
            },
        )
    except Exception:
        logger.exception("Could not record SES dispatch error for %s", dispatch_key)


def send_custom_email(recipient_email, recipient_name, role, event_type, payload, title, message):
    """Send an individually personalized transactional email through SES."""
    if not recipient_email:
        logger.warning("No email address found for %s notification recipient", role)
        return False

    details = []
    for label, key in (
        ("Appointment ID", "appointment_id"),
        ("Booking reference", "booking_reference"),
        ("Patient", "patient_name"),
        ("Doctor", "doctor_name"),
        ("Consultation type", "consultation_type"),
        ("Appointment date/time (IST)", "scheduled_start"),
        ("Refund amount", "refund_amount"),
        ("Offer expires at", "expires_at"),
    ):
        value = payload.get(key)
        if value not in (None, ""):
            details.append((label, str(value)))
    rows = "".join(
        f"<tr><th style='text-align:left;padding:8px;border-bottom:1px solid #e5e7eb'>{html.escape(k)}</th>"
        f"<td style='padding:8px;border-bottom:1px solid #e5e7eb'>{html.escape(v)}</td></tr>"
        for k, v in details
    )
    safe_name = html.escape(recipient_name or ("Patient" if role == "PATIENT" else "Doctor"))
    safe_title = html.escape(title)
    safe_message = html.escape(message)
    html_body = f"""<!doctype html><html><body style="margin:0;background:#f4f7fb;font-family:Arial,sans-serif;color:#172033">
      <div style="max-width:620px;margin:32px auto;background:#fff;border-radius:14px;overflow:hidden">
      <div style="padding:24px 30px;background:#123b66;color:#fff"><h1 style="margin:0;font-size:24px">MediSlot</h1><p style="margin:8px 0 0">Appointment updates</p></div>
      <div style="padding:30px"><p>Hello {safe_name},</p><h2 style="color:#123b66">{safe_title}</h2>
      <p>{safe_message}</p>{f"<table style='width:100%;border-collapse:collapse;margin-top:20px'>{rows}</table>" if rows else ""}
      <p style="margin-top:28px">You can view the latest details in your MediSlot dashboard.</p>
      <p style="color:#64748b;font-size:12px">This is an automated message. Please do not reply to this email.</p></div></div></body></html>"""
    text_body = (
        f"Hello {recipient_name or role.title()},\n\n{title}\n{message}\n\n"
        + "\n".join(f"{k}: {v}" for k, v in details)
        + "\n\nView the latest details in your MediSlot dashboard."
    )
    content = {
        "Simple": {
            "Subject": {"Data": f"MediSlot: {title}", "Charset": "UTF-8"},
            "Body": {
                "Text": {"Data": text_body, "Charset": "UTF-8"},
                "Html": {"Data": html_body, "Charset": "UTF-8"},
            },
        }
    }
    args = {"FromEmailAddress": EMAIL, "Destination": {"ToAddresses": [recipient_email]},
            "Content": content}
    if SES_CONFIGURATION_SET:
        args["ConfigurationSetName"] = SES_CONFIGURATION_SET
        args["EmailTags"] = [{"Name": "ConfigurationSet", "Value": SES_CONFIGURATION_SET}]
    ses.send_email(**args)
    return True


def stable_event_identity(detail, event_type, payload):
    """Return an identity that remains unchanged when the same event is retried."""
    event_identity = detail.get("event_uuid") or detail.get("id") or detail.get("event_id")
    if event_identity is not None:
        return str(event_identity)

    # Outbox events normally provide event_uuid. This deterministic fallback
    # keeps legacy/replayed messages idempotent instead of generating a UUID
    # that changes on every SQS receive attempt.
    canonical_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    fingerprint = hashlib.sha256(f"{event_type}:{canonical_payload}".encode("utf-8")).hexdigest()
    logger.warning("Notification event lacked an outbox event UUID; using deterministic payload fingerprint")
    return f"fallback-{fingerprint}"


def dispatch_recipient(connection, dispatch_key, event_type, payload, role, recipient_id, email, name):
    title, message = notification_copy(event_type, payload, role)
    # Store the dashboard notification before attempting email. A transient SES
    # failure can be retried without losing the in-app notification.
    with connection.cursor() as cur:
        cur.execute(
            """INSERT IGNORE INTO user_notifications
               (dispatch_key, user_role, user_id, event_type, title, message, payload_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (dispatch_key, role, int(recipient_id), event_type, title, message,
             json.dumps(payload, default=str)),
        )
    connection.commit()
    if not claim_dispatch(dispatch_key):
        return False
    if not email:
        mark_dispatch_skipped(dispatch_key, "RECIPIENT_EMAIL_MISSING")
        logger.warning("Dashboard notification saved; email skipped because %s %s has no email", role, recipient_id)
        return False
    try:
        sent = send_custom_email(email, name, role, event_type, payload, title, message)
        if not sent:
            # Defensive guard: never mark an email as sent unless SES was called.
            mark_dispatch_skipped(dispatch_key, "EMAIL_NOT_SENT")
            return False
        mark_dispatch_sent(dispatch_key)
        return True
    except Exception as exc:
        record_dispatch_error(dispatch_key, exc)
        logger.exception("SES notification failed for %s", dispatch_key)
        raise


def process_notification(detail):
    event_type = detail.get("event_type") or detail.get("detail-type") or "MediSlotEvent"
    payload = detail.get("payload", detail)
    if isinstance(payload, str):
        payload = json.loads(payload)
    event_uuid = stable_event_identity(detail, event_type, payload)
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
    patient_id = payload.get("patient_id")
    doctor_id = payload.get("doctor_id")
    if event_type == "AppointmentNoShow":
        if payload.get("marked_by", "SYSTEM") != "SYSTEM":
            return {"event_type": event_type, "dispatched": 0, "reason": "manual no-show already handled"}
        patient_id = None
    elif event_type not in ("AppointmentBooked", "APPOINTMENT_BOOKED", "APPOINTMENT_CONFIRMED",
                            "AppointmentRescheduled", "AppointmentCancelled", "APPOINTMENT_CANCELLED",
                            "AppointmentReminderDue", "WaitlistJoined", "WaitlistHoldOfferIssued",
                            "WaitlistHoldOfferExpired", "Reminder24Hours", "Reminder2Hours"):
        return {"event_type": event_type, "dispatched": 0, "reason": "unsupported event"}

    appointment_id = payload.get("appointment_id")
    connection = db()
    try:
        with connection.cursor() as cur:
            patient = None
            doctor = None
            if appointment_id:
                cur.execute(
                    """SELECT p.patient_id,p.full_name AS patient_name,p.email AS patient_email,
                              d.doctor_id,d.full_name AS doctor_name,d.email AS doctor_email,
                              s.start_at,s.end_at,ctc.type_name
                       FROM appointments a
                       JOIN patients p ON p.patient_id=a.patient_id
                       JOIN slots s ON s.slot_id=a.slot_id
                       JOIN doctors d ON d.doctor_id=s.doctor_id
                       LEFT JOIN consultation_types ct ON ct.consultation_type_id=s.consultation_type_id
                       LEFT JOIN consultation_type_catalogue ctc ON ctc.catalogue_id=ct.catalogue_id
                       WHERE a.appointment_id=%s""", (appointment_id,))
                row = cur.fetchone()
                if row:
                    patient = {"id": row["patient_id"], "name": row["patient_name"], "email": row["patient_email"]}
                    doctor = {"id": row["doctor_id"], "name": row["doctor_name"], "email": row["doctor_email"]}
                    payload.setdefault("patient_name", row["patient_name"])
                    payload.setdefault("doctor_name", row["doctor_name"])
                    payload.setdefault("scheduled_start", row["start_at"].strftime("%d %b %Y, %I:%M %p IST"))
                    payload.setdefault("scheduled_end", row["end_at"].strftime("%I:%M %p IST"))
                    if row.get("type_name"):
                        payload.setdefault("consultation_type", row["type_name"])
            if not patient and patient_id:
                cur.execute("SELECT patient_id,full_name,email FROM patients WHERE patient_id=%s", (patient_id,))
                r=cur.fetchone()
                if r: patient={"id":r["patient_id"],"name":r["full_name"],"email":r["email"]}
            if event_type == "WaitlistJoined" and payload.get("slot_id"):
                cur.execute(
                    """SELECT s.start_at,s.end_at,d.doctor_id,d.full_name AS doctor_name
                       FROM slots s JOIN doctors d ON d.doctor_id=s.doctor_id
                       WHERE s.slot_id=%s""",
                    (payload["slot_id"],),
                )
                slot_row = cur.fetchone()
                if slot_row:
                    payload.setdefault("doctor_name", slot_row["doctor_name"])
                    payload.setdefault("scheduled_start", slot_row["start_at"].strftime("%d %b %Y, %I:%M %p IST"))
                    payload.setdefault("scheduled_end", slot_row["end_at"].strftime("%I:%M %p IST"))
            if not doctor and doctor_id:
                cur.execute("SELECT doctor_id,full_name,email FROM doctors WHERE doctor_id=%s", (doctor_id,))
                r=cur.fetchone()
                if r: doctor={"id":r["doctor_id"],"name":r["full_name"],"email":r["email"]}
        sent = 0
        recipients = []
        if event_type == "AppointmentNoShow":
            if doctor: recipients.append(("DOCTOR", doctor))
        elif event_type in ("WaitlistJoined", "WaitlistHoldOfferIssued", "WaitlistHoldOfferExpired"):
            if patient: recipients.append(("PATIENT", patient))
        else:
            if patient: recipients.append(("PATIENT", patient))
            if doctor and not (event_type in ("APPOINTMENT_CANCELLED","AppointmentCancelled") and payload.get("status")=="CANCELLED_BY_DOCTOR") and event_type != "AppointmentReminderDue":
                recipients.append(("DOCTOR", doctor))
        for role, recipient in recipients:
            key=f"{event_uuid}#{role}#{recipient['id']}"
            if dispatch_recipient(connection, key, event_type, payload, role, recipient["id"],
                                  recipient.get("email"), recipient.get("name")):
                sent += 1
        connection.commit()
        if sent: metric("NotificationsDispatched", sent)
        return {"event_type": event_type, "dispatched": sent}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def dispatch_reminders():
    """Create deterministic reminder outbox events for EventBridge/SQS/SES delivery."""
    now = now_ist()
    created = 0
    connection = db()
    try:
        with connection.cursor() as cur:
            reminder_1 = setting("reminders/first_hours", 24)
            reminder_2 = setting("reminders/second_hours", 2)
            for hours, label in ((reminder_1, "24_HOUR"), (reminder_2, "2_HOUR")):
                # The scheduler runs every five minutes. A 30-minute look-back
                # tolerates delayed/missed invocations; the deterministic event
                # UUID and INSERT IGNORE prevent duplicate reminders.
                low = now + timedelta(hours=hours) - timedelta(minutes=30)
                high = now + timedelta(hours=hours)
                cur.execute("""SELECT a.appointment_id,a.patient_id,s.doctor_id,s.slot_id,s.start_at
                               FROM appointments a JOIN slots s ON s.slot_id=a.slot_id
                               WHERE a.status='CONFIRMED' AND s.start_at > %s AND s.start_at <= %s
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

def handler(event, context):
    """Consume SQS notification events or generate due reminder outbox events."""
    if event.get("action") == "dispatch_reminders":
        return dispatch_reminders()

    if "Records" not in event:
        raise ValueError("Appointment notifications expects an SQS event or dispatch_reminders action")

    outcomes = []
    batch_failures = []
    for record in event["Records"]:
        try:
            body = json.loads(record["body"])
            detail = body.get("detail", body)
            outcomes.append(process_notification(detail))
        except Exception:
            logger.exception("Failed to process notification SQS message %s", record.get("messageId"))
            batch_failures.append({"itemIdentifier": record["messageId"]})

    # Partial batch response prevents successful records from being retried with failed records.
    return {"batchItemFailures": batch_failures, "processed": len(outcomes), "results": outcomes}
