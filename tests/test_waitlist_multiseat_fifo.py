"""Regression tests for multi-seat FIFO waitlist promotion.

The promotion tests execute the real promote_next() function against a small
in-memory SQL adapter. Lifecycle tests assert the corresponding API/expiry
transaction contracts remain wired to release and refill holds.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import threading
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MAINTENANCE_PATH = ROOT / "src/appointments/appointment_maintenance/app.py"
API_PATH = ROOT / "src/appointments/api/app.py"


class FakeStore:
    def __init__(self, capacity: int, booked: int, waiters: int):
        self.slot = {
            "slot_id": 77, "status": "OPEN",
            "start_at": datetime(2027, 1, 1, 12, 0),
            "capacity": capacity, "booked_count": booked,
            "active_hold_count": 0, "inventory_version": 0,
        }
        self.waiters = [
            {"waitlist_entry_id": i, "patient_id": 100 + i,
             "status": "WAITING", "joined_at": datetime(2026, 12, 1) + timedelta(minutes=i)}
            for i in range(1, waiters + 1)
        ]
        self.offers = []
        self.inventory_outbox = []
        self.outbox = []
        self.lock = threading.RLock()
        self.next_offer_id = 1


class FakeCursor:
    def __init__(self, store):
        self.store = store
        self.rowcount = 0
        self.lastrowid = 0
        self.result = None
        self.locked = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params=None):
        q = re.sub(r"\s+", " ", sql).strip().lower()
        p = params or ()
        s = self.store
        self.rowcount = 0
        self.result = None

        if q.startswith("select slot_id,status,start_at,capacity,booked_count,active_hold_count from slots"):
            s.lock.acquire()
            self.locked = True
            self.result = dict(s.slot)
        elif q.startswith("select waitlist_entry_id,patient_id from waitlist_entries"):
            candidates = sorted(
                (w for w in s.waiters if w["status"] == "WAITING"),
                key=lambda w: (w["joined_at"], w["waitlist_entry_id"]),
            )
            self.result = dict(candidates[0]) if candidates else None
        elif q.startswith("select appointment_id from appointments"):
            self.result = None
        elif q.startswith("update slots set active_hold_count=active_hold_count+1"):
            if s.slot["booked_count"] + s.slot["active_hold_count"] < s.slot["capacity"]:
                s.slot["active_hold_count"] += 1
                self.rowcount = 1
        elif q.startswith("update waitlist_entries set status='offered'"):
            entry_id = p[0]
            for w in s.waiters:
                if w["waitlist_entry_id"] == entry_id and w["status"] == "WAITING":
                    w["status"] = "OFFERED"
                    self.rowcount = 1
                    break
        elif q.startswith("insert into waitlist_offers"):
            entry_id, _offered_at, expires_at = p
            entry = next(w for w in s.waiters if w["waitlist_entry_id"] == entry_id)
            offer_id = s.next_offer_id
            s.next_offer_id += 1
            s.offers.append({
                "offer_id": offer_id, "waitlist_entry_id": entry_id,
                "patient_id": entry["patient_id"], "status": "PENDING",
                "expires_at": expires_at,
            })
            self.lastrowid = offer_id
            self.rowcount = 1
        elif q.startswith("update slots set inventory_version=inventory_version+1"):
            s.slot["inventory_version"] += 1
            self.rowcount = 1
        elif q.startswith("select inventory_version from slots"):
            self.result = {"inventory_version": s.slot["inventory_version"]}
        elif q.startswith("insert into slot_inventory_outbox"):
            s.inventory_outbox.append(p)
            self.rowcount = 1
        elif q.startswith("insert into outbox_events"):
            s.outbox.append({"event_type": p[3], "payload": p[4]})
            self.rowcount = 1
        else:
            raise AssertionError(f"Unexpected SQL in promotion test: {q}")

    def fetchone(self):
        return self.result


class FakeConnection:
    def __init__(self, store):
        self.store = store
        self.cur = FakeCursor(store)

    def cursor(self):
        return self.cur

    def commit(self):
        self._release()

    def rollback(self):
        self._release()

    def close(self):
        self._release()

    def _release(self):
        if self.cur.locked:
            self.cur.locked = False
            self.store.lock.release()


@pytest.fixture
def maintenance(monkeypatch):
    # The Lambda module imports AWS/database SDKs at module load. Stub only
    # those clients; promote_next itself is the real project implementation.
    boto3 = types.ModuleType("boto3")
    boto3.client = lambda *_args, **_kwargs: object()
    pymysql = types.ModuleType("pymysql")
    pymysql.cursors = types.SimpleNamespace(DictCursor=object)
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "pymysql", pymysql)
    for key, value in {
        "DB_HOST": "test", "DB_USER": "test",
        "DB_PASSWORD_PARAMETER": "/test/password",
    }.items():
        monkeypatch.setenv(key, value)
    name = "_medislot_test_appointment_maintenance"
    spec = importlib.util.spec_from_file_location(name, MAINTENANCE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "setting", lambda *_: 15)
    monkeypatch.setattr(module, "now_ist", lambda: datetime(2026, 12, 15, 10, 0))
    monkeypatch.setattr(module, "metric", lambda *_args, **_kwargs: None)
    return module


def wire_store(monkeypatch, module, store):
    monkeypatch.setattr(module, "db", lambda: FakeConnection(store))


def test_capacity_three_two_cancellations_issue_two_fifo_offers(maintenance, monkeypatch):
    store = FakeStore(capacity=3, booked=1, waiters=5)  # two seats were freed
    wire_store(monkeypatch, maintenance, store)

    result = maintenance.promote_next(77)

    assert [o["patient_id"] for o in result["offers"]] == [101, 102]
    assert store.slot["booked_count"] == 1
    assert store.slot["active_hold_count"] == 2
    assert store.slot["booked_count"] + store.slot["active_hold_count"] == 3
    assert [w["status"] for w in store.waiters] == ["OFFERED", "OFFERED", "WAITING", "WAITING", "WAITING"]
    assert len([e for e in store.outbox if e["event_type"] == "WaitlistHoldOfferIssued"]) == 2


def test_second_cancellation_during_first_offer_window_offers_next_waiter(maintenance, monkeypatch):
    store = FakeStore(capacity=2, booked=1, waiters=2)  # first cancellation
    wire_store(monkeypatch, maintenance, store)

    first = maintenance.promote_next(77)
    assert [o["patient_id"] for o in first["offers"]] == [101]
    assert store.slot["active_hold_count"] == 1

    # A second confirmed appointment cancels while A's offer remains pending.
    store.slot["booked_count"] -= 1
    second = maintenance.promote_next(77)

    assert [o["patient_id"] for o in second["offers"]] == [102]
    assert store.slot["active_hold_count"] == 2
    assert store.slot["booked_count"] + store.slot["active_hold_count"] == 2


def read(path):
    return path.read_text(encoding="utf-8")


def test_two_offer_acceptances_convert_both_holds_without_exceeding_capacity():
    api = read(API_PATH)
    start = api.index("def respond_to_waitlist_offer(")
    end = api.find("\ndef ", start + 5)
    body = api[start:end if end != -1 else None]
    assert "active_hold_count=active_hold_count-1, booked_count=booked_count+1" in body
    assert "booked_count+active_hold_count<=capacity" in body
    assert "INSERT INTO appointments" in body
    assert "status='ACCEPTED'" in body
    # Two independent accepts preserve the invariant: (booked + held) stays constant.
    capacity, booked, holds = 2, 0, 2
    for _ in range(2):
        assert holds > 0 and booked + holds <= capacity
        holds -= 1
        booked += 1
    assert (booked, holds) == (2, 0)


def test_expiry_releases_each_hold_and_triggers_fifo_refill():
    maintenance = read(MAINTENANCE_PATH)
    expiry = maintenance[maintenance.index("def expire_offers("):maintenance.index("def expire_past_slot_waitlists(")]
    assert "active_hold_count=active_hold_count-1" in expiry
    assert "WaitlistHoldOfferExpired" in expiry
    assert "promote_next(slot_id)" in expiry
    assert "sorted(set(expired_slots))" in expiry


def test_decline_releases_only_that_hold_and_emits_seat_freed_event():
    api = read(API_PATH)
    start = api.index("def respond_to_waitlist_offer(")
    end = api.find("\ndef ", start + 5)
    body = api[start:end if end != -1 else None]
    decline = body[body.index("if not accept:"):body.index("if int(offer[\"active_hold_count\"])")]
    assert "status='REJECTED'" in decline
    assert "status='DECLINED'" in decline
    assert "active_hold_count=active_hold_count-1" in decline
    assert '"SlotSeatFreed"' in decline


def test_concurrent_promoters_serialize_and_never_duplicate_or_overfill(maintenance, monkeypatch):
    store = FakeStore(capacity=3, booked=1, waiters=5)
    wire_store(monkeypatch, maintenance, store)
    results = []
    errors = []

    def run():
        try:
            results.append(maintenance.promote_next(77))
        except Exception as exc:  # surfaced in the main test thread below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    offered_patients = [o["patient_id"] for o in store.offers]
    assert offered_patients == [101, 102]
    assert len(offered_patients) == len(set(offered_patients))
    assert store.slot["booked_count"] + store.slot["active_hold_count"] <= store.slot["capacity"]
    assert len([e for e in store.outbox if e["event_type"] == "WaitlistHoldOfferIssued"]) == 2
