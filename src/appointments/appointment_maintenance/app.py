"""Appointment maintenance jobs: waitlist promotion/expiry and no-show evaluation.

RDS MySQL is authoritative for appointment, slot and waitlist state.
All appointment-time comparisons use Asia/Kolkata.
"""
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

DB_HOST = os.environ["DB_HOST"]
DB_NAME = os.getenv("DB_NAME", "medislot")
DB_USER = os.environ["DB_USER"]
DB_PASSWORD_PARAMETER = os.environ["DB_PASSWORD_PARAMETER"]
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


def enqueue_inventory(cur, slot_id):
    cur.execute("UPDATE slots SET inventory_version=inventory_version+1 WHERE slot_id=%s", (slot_id,))
    if cur.rowcount != 1:
        raise RuntimeError("Could not increment slot inventory version")
    cur.execute("SELECT inventory_version FROM slots WHERE slot_id=%s", (slot_id,))
    version = int(cur.fetchone()["inventory_version"])
    cur.execute("INSERT INTO slot_inventory_outbox(slot_id,slot_version) VALUES(%s,%s)", (slot_id, version))


def insert_outbox(cur, aggregate_id, event_type, payload, aggregate_type="SLOT"):
    cur.execute(
        "INSERT INTO outbox_events(event_uuid,aggregate_type,aggregate_id,event_type,payload,status) "
        "VALUES(%s,%s,%s,%s,%s,'PENDING')",
        (str(uuid.uuid4()), aggregate_type, str(aggregate_id), event_type, json.dumps(payload, default=str)),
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
            # Discard legacy/conflicting entries where the patient has since
            # booked this exact slot. Keep selecting in FIFO order until the
            # oldest eligible waiter is found.
            while True:
                cur.execute("""SELECT waitlist_entry_id,patient_id FROM waitlist_entries
                               WHERE slot_id=%s AND status='WAITING'
                               ORDER BY joined_at,waitlist_entry_id LIMIT 1 FOR UPDATE""", (slot_id,))
                entry = cur.fetchone()
                if not entry:
                    connection.commit()
                    return {"status": "EMPTY"}
                cur.execute(
                    """SELECT appointment_id FROM appointments
                       WHERE patient_id=%s AND slot_id=%s AND status='CONFIRMED'
                       LIMIT 1 FOR UPDATE""",
                    (entry["patient_id"], slot_id),
                )
                if not cur.fetchone():
                    break
                cur.execute(
                    """UPDATE waitlist_entries
                       SET status='CANCELLED', cancelled_at=%s
                       WHERE waitlist_entry_id=%s AND status='WAITING'""",
                    (now_ist(), entry["waitlist_entry_id"]),
                )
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



def expire_past_slot_waitlists(limit=200):
    """Expire active waitlist entries once their slot starts or is no longer open.

    Pending offers release their reserved seat in the same transaction. These
    entries are not promoted again because their slot is already unavailable.
    """
    now = now_ist()
    connection = db()
    expired = 0
    released_holds = 0
    try:
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT w.waitlist_entry_id, w.slot_id, w.status,
                       o.offer_id, s.status AS slot_status, s.start_at
                FROM waitlist_entries w
                INNER JOIN slots s ON s.slot_id=w.slot_id
                LEFT JOIN waitlist_offers o
                  ON o.waitlist_entry_id=w.waitlist_entry_id
                 AND o.status='PENDING'
                WHERE w.status IN ('WAITING','OFFERED')
                  AND (s.start_at<=%s OR s.status<>'OPEN')
                ORDER BY s.start_at, w.waitlist_entry_id
                LIMIT %s
                FOR UPDATE SKIP LOCKED
                """,
                (now, int(limit)),
            )
            rows = cur.fetchall()
            for row in rows:
                if row.get("offer_id"):
                    cur.execute(
                        """
                        UPDATE waitlist_offers
                        SET status='EXPIRED', responded_at=%s
                        WHERE offer_id=%s AND status='PENDING'
                        """,
                        (now, row["offer_id"]),
                    )
                    if cur.rowcount == 1:
                        cur.execute(
                            """
                            UPDATE slots
                            SET active_hold_count=active_hold_count-1
                            WHERE slot_id=%s AND active_hold_count>0
                            """,
                            (row["slot_id"],),
                        )
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                "Past-slot waitlist offer hold counter is inconsistent"
                            )
                        released_holds += 1
                        enqueue_inventory(cur, int(row["slot_id"]))
                        insert_outbox(
                            cur,
                            row["slot_id"],
                            "WaitlistHoldOfferExpired",
                            {
                                "slot_id": int(row["slot_id"]),
                                "offer_id": int(row["offer_id"]),
                                "waitlist_entry_id": int(row["waitlist_entry_id"]),
                                "reason": "SLOT_STARTED_OR_CLOSED",
                            },
                        )
                cur.execute(
                    """
                    UPDATE waitlist_entries
                    SET status='EXPIRED'
                    WHERE waitlist_entry_id=%s
                      AND status IN ('WAITING','OFFERED')
                    """,
                    (row["waitlist_entry_id"],),
                )
                expired += cur.rowcount
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    if expired:
        metric("PastSlotWaitlistEntriesExpired", expired)
    if released_holds:
        metric("PastSlotWaitlistHoldsReleased", released_holds)
    return {
        "expired": expired,
        "released_holds": released_holds,
    }


def process_no_shows():
    # Frozen rule: a still-CONFIRMED appointment becomes NO_SHOW 30 minutes after slot end.
    cutoff = now_ist() - timedelta(minutes=30)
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
                cur.execute("INSERT INTO appointment_status_history(appointment_id,previous_status,new_status,changed_by_role,changed_by_id,reason) VALUES(%s,'CONFIRMED','NO_SHOW','SYSTEM',0,'Automatically marked NO_SHOW 30 minutes after the slot ended')", (row["appointment_id"],))
                insert_outbox(cur, row["appointment_id"], "AppointmentNoShow", {"appointment_id": int(row["appointment_id"]), "patient_id": int(row["patient_id"]), "doctor_id": int(row["doctor_id"]), "slot_id": int(row["slot_id"]), "refund_percentage": 0, "marked_by": "SYSTEM"}, aggregate_type="APPOINTMENT")
                changed += 1
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {"marked_no_show": changed}



def handler(event, context):
    """Handle scheduled maintenance actions and SlotSeatFreed domain events."""
    action = event.get("action")
    if action == "expire_offers":
        offer_result = expire_offers()
        past_slot_result = expire_past_slot_waitlists()
        return {
            "offer_expiry": offer_result,
            "past_slot_waitlist_expiry": past_slot_result,
        }
    if action == "process_no_shows":
        return process_no_shows()

    detail = event.get("detail", {})
    event_type = detail.get("event_type") or event.get("detail-type")
    payload = detail.get("payload", detail)
    if isinstance(payload, str):
        payload = json.loads(payload)
    if event_type in ("SlotSeatFreed", "SLOT_SEAT_FREED", "APPOINTMENT_CANCELLED"):
        slot_id = payload.get("slot_id") or payload.get("slotId")
        if not slot_id:
            raise ValueError("SlotSeatFreed event is missing slot_id")
        return promote_next(int(slot_id))

    logger.info("Ignoring unsupported appointment maintenance event: %s", event_type)
    return {"status": "IGNORED", "event_type": event_type}
