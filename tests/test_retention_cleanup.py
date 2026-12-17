import importlib.util
import os
from datetime import datetime
from pathlib import Path

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_USER", "test-user")
os.environ.setdefault("DB_PASSWORD_PARAMETER", "/test/database/password")
os.environ.setdefault("SLOT_INVENTORY_TABLE", "test-slot-inventory")

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "medislot_retention_cleanup",
    ROOT / "src" / "appointments" / "retention_cleanup" / "app.py",
)
retention = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retention)


class Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []
        self.rowcount = 0

    def execute(self, query, params=None):
        self.statements.append((" ".join(query.split()), params))
        if query.lstrip().startswith("DELETE"):
            self.rowcount = len(params)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class Connection:
    def __init__(self, rows):
        self.fake_cursor = Cursor(rows)
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_dry_run_counts_notifications_without_deleting(monkeypatch):
    connection = Connection([{"notification_id": 11}, {"notification_id": 12}])
    monkeypatch.setattr(retention, "DRY_RUN", True)

    eligible = retention.cleanup_notifications(connection)

    assert eligible == 2
    assert connection.rollbacks == 1
    assert connection.commits == 0
    assert not any(
        statement.startswith("DELETE")
        for statement, _ in connection.fake_cursor.statements
    )
    select, params = connection.fake_cursor.statements[0]
    assert "is_read = 1" in select and "is_read = 0" in select
    assert params == (
        retention.NOTIFICATION_READ_DAYS,
        retention.NOTIFICATION_UNREAD_DAYS,
        retention.BATCH_SIZE,
    )


def test_inventory_outbox_deletion_waits_for_projection_version(monkeypatch):
    connection = Connection(
        [
            {"inventory_event_id": 3, "slot_id": 9, "slot_version": 4},
            {"inventory_event_id": 4, "slot_id": 9, "slot_version": 6},
        ]
    )

    class InventoryTable:
        def get_item(self, **kwargs):
            assert kwargs["Key"] == {"slotId": "9"}
            assert kwargs["ConsistentRead"] is True
            return {"Item": {"sourceVersion": 5}}

    monkeypatch.setattr(retention, "DRY_RUN", False)
    deleted, skipped = retention.cleanup_inventory_outbox(
        connection, InventoryTable()
    )

    assert deleted == 1
    assert skipped == 1
    delete_statement, params = connection.fake_cursor.statements[-1]
    assert delete_statement == "DELETE FROM slot_inventory_outbox WHERE inventory_event_id IN (%s)"
    assert params == (3,)
    select_statement, _ = connection.fake_cursor.statements[0]
    assert "o.slot_version" in select_statement
    assert connection.commits == 1


def test_inventory_outbox_dry_run_never_deletes(monkeypatch):
    connection = Connection(
        [{"inventory_event_id": 3, "slot_id": 9, "slot_version": 4}]
    )

    class InventoryTable:
        def get_item(self, **kwargs):
            return {"Item": {"sourceVersion": 4}}

    monkeypatch.setattr(retention, "DRY_RUN", True)
    deleted, skipped = retention.cleanup_inventory_outbox(
        connection, InventoryTable()
    )

    assert (deleted, skipped) == (1, 0)
    assert connection.rollbacks == 1
    assert not any(
        statement.startswith("DELETE")
        for statement, _ in connection.fake_cursor.statements
    )


def test_published_outbox_cleanup_is_disabled_by_default(monkeypatch):
    connection = Connection([{"event_id": 88}])
    monkeypatch.setattr(retention, "DRY_RUN", False)
    monkeypatch.setattr(retention, "PUBLISHED_OUTBOX_CLEANUP_ENABLED", False)

    eligible = retention.cleanup_published_outbox(connection)

    assert eligible == 1
    assert connection.rollbacks == 1
    assert connection.commits == 0
    assert not any(
        statement.startswith("DELETE")
        for statement, _ in connection.fake_cursor.statements
    )


class SlotCleanupCursor:
    def __init__(self):
        self.statements = []
        self.rowcount = 0
        self.current_fetchone = None
        self.current_fetchall = []
        self.slot = {
            "slot_id": 9,
            "end_at": datetime(2026, 10, 1, 10, 0),
            "status": "PASSED",
            "booked_count": 0,
            "active_hold_count": 0,
            "inventory_version": 7,
        }

    def execute(self, query, params=None):
        compact = " ".join(query.split())
        self.statements.append((compact, params))
        self.current_fetchone = None
        self.current_fetchall = []
        self.rowcount = 0
        if compact.startswith("SELECT slot_id, end_at"):
            self.current_fetchone = self.slot
        elif compact.startswith("SELECT inventory_event_id, status, applied_at"):
            self.current_fetchall = []
        elif compact.startswith("DELETE FROM slots"):
            self.rowcount = 1
        elif compact.startswith("DELETE FROM slot_inventory_cleanup"):
            self.rowcount = 1
        elif compact.startswith("SELECT attempts"):
            self.current_fetchone = {"attempts": 1}
        elif compact.startswith("UPDATE slot_inventory_cleanup"):
            self.rowcount = 1

    def fetchone(self):
        return self.current_fetchone

    def fetchall(self):
        return self.current_fetchall

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class SlotCleanupConnection:
    def __init__(self, fail_first_commit=False):
        self.fake_cursor = SlotCleanupCursor()
        self.commit_calls = 0
        self.fail_first_commit = fail_first_commit
        self.rollbacks = 0

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        self.commit_calls += 1
        if self.fail_first_commit and self.commit_calls == 1:
            raise RuntimeError("simulated SQL commit failure")

    def rollback(self):
        self.rollbacks += 1


class SlotInventoryTable:
    def __init__(self):
        self.item = {"sourceVersion": 7}
        self.delete_calls = []

    def get_item(self, **kwargs):
        assert kwargs["Key"] == {"slotId": "9"}
        assert kwargs["ConsistentRead"] is True
        return {"Item": self.item} if self.item else {}

    def delete_item(self, **kwargs):
        self.delete_calls.append(kwargs)
        self.item = None


def test_slot_projection_delete_can_be_retried_after_sql_commit_failure(monkeypatch):
    monkeypatch.setattr(retention, "DRY_RUN", False)
    inventory = SlotInventoryTable()
    now_ist = datetime(2026, 12, 17, 12, 0)
    first_connection = SlotCleanupConnection(fail_first_commit=True)

    first_result = retention.process_slot_cleanup(
        first_connection, inventory, 9, now_ist
    )

    assert first_result == "FAILED"
    assert inventory.item is None
    assert first_connection.rollbacks == 1
    assert first_connection.fake_cursor.statements[-1][0].startswith(
        "UPDATE slot_inventory_cleanup"
    )

    retry_connection = SlotCleanupConnection()
    retry_result = retention.process_slot_cleanup(
        retry_connection, inventory, 9, now_ist
    )

    assert retry_result == "DELETED"
    assert retry_connection.commit_calls == 1
    assert len(inventory.delete_calls) == 2
    assert inventory.delete_calls[1]["ConditionExpression"] is not None
    assert any(
        statement.startswith("DELETE FROM slots")
        for statement, _ in retry_connection.fake_cursor.statements
    )


def test_repeated_slot_cleanup_failure_enters_manual_review(monkeypatch):
    connection = SlotCleanupConnection()
    monkeypatch.setattr(retention, "MAX_CLEANUP_ATTEMPTS", 1)

    retention._queue_failure(connection, 9, RuntimeError("projection unavailable"))

    update_statement, params = connection.fake_cursor.statements[-1]
    assert update_statement.startswith("UPDATE slot_inventory_cleanup")
    assert params[0] == "MANUAL_REVIEW"
    assert params[1] > 0
    assert params[3] == 9
    assert connection.commit_calls == 1
