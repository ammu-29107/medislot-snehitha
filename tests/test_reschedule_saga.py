from pathlib import Path
import importlib.util
import sys
import types
from unittest.mock import Mock


WORKER_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "appointments"
    / "reschedule_worker"
    / "app.py"
)


def load_worker(monkeypatch):
    monkeypatch.setenv("DB_HOST", "localhost")
    monkeypatch.setenv("DB_NAME", "medislot_test")
    monkeypatch.setenv("DB_USER", "test_user")
    monkeypatch.setenv(
        "DB_PASSWORD_PARAMETER",
        "/medislot/test/database/password",
    )

    mock_ssm = Mock()
    monkeypatch.setattr(
        "boto3.client",
        lambda service_name, **kwargs: mock_ssm,
    )
    # The production Lambda package includes PyMySQL. Keep these unit tests
    # importable in lightweight CI environments that do not install it.
    if "pymysql" not in sys.modules:
        fake_pymysql = types.ModuleType("pymysql")
        fake_pymysql.cursors = types.SimpleNamespace(DictCursor=object)
        monkeypatch.setitem(sys.modules, "pymysql", fake_pymysql)

    spec = importlib.util.spec_from_file_location(
        "reschedule_worker_test",
        WORKER_PATH,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reschedule_worker_has_all_saga_actions(monkeypatch):
    worker = load_worker(monkeypatch)

    assert callable(worker.reserve_target)
    assert callable(worker.update_appointment)
    assert callable(worker.release_original)
    assert callable(worker.complete_operation)
    assert callable(worker.compensate_target)
    assert callable(worker.mark_recovery_required)


def test_reschedule_worker_rejects_unknown_action(monkeypatch):
    worker = load_worker(monkeypatch)

    try:
        worker.handler(
            {
                "operation_id": "00000000-0000-0000-0000-000000000001",
                "action": "unknown",
            },
            None,
        )
    except ValueError as exc:
        assert "Unsupported action" in str(exc)
    else:
        raise AssertionError("Unknown action should be rejected")


def test_reschedule_worker_requires_operation_id(monkeypatch):
    worker = load_worker(monkeypatch)

    try:
        worker.handler({"action": "reserve_target"}, None)
    except ValueError as exc:
        assert "operation_id" in str(exc)
    else:
        raise AssertionError("Missing operation ID should be rejected")



class FakeCursor:
    def __init__(self):
        self.rowcount = 1
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))


class FakeConnection:
    def __init__(self):
        self.fake_cursor = FakeCursor()
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def test_recovery_failure_keeps_compensation_direction_and_counts_attempt(monkeypatch):
    worker = load_worker(monkeypatch)
    connection = FakeConnection()
    monkeypatch.setattr(worker, "get_connection", lambda: connection)
    monkeypatch.setattr(
        worker,
        "get_operation",
        lambda cursor, operation_id: {
            "status": "TARGET_RESERVED",
            "recovery_attempts": 1,
            "recovery_claim_token": "claim-1",
        },
    )
    worker.MAX_RECOVERY_ATTEMPTS = 5

    result = worker.record_recovery_failure(
        "operation-1",
        "database unavailable",
        claim_token="claim-1",
    )

    assert result["status"] == "TARGET_RESERVED"
    assert result["recovery_attempts"] == 2
    update_sql, params = connection.fake_cursor.executed[-1]
    assert "compensation_attempts=compensation_attempts+%s" in update_sql
    assert params[0] == "TARGET_RESERVED"
    assert params[2] == 1
    assert connection.committed
    assert connection.closed


def test_recovery_failure_moves_to_manual_review_at_limit(monkeypatch):
    worker = load_worker(monkeypatch)
    connection = FakeConnection()
    monkeypatch.setattr(worker, "get_connection", lambda: connection)
    monkeypatch.setattr(
        worker,
        "get_operation",
        lambda cursor, operation_id: {
            "status": "INITIATED",
            "recovery_attempts": 9,
            "recovery_claim_token": "claim-2",
        },
    )
    worker.MAX_RECOVERY_ATTEMPTS = 10

    result = worker.record_recovery_failure(
        "operation-2",
        "Step Functions unavailable",
        claim_token="claim-2",
    )

    assert result["status"] == "MANUAL_REVIEW"
    assert result["recovery_attempts"] == 10
    assert connection.fake_cursor.executed[-1][1][0] == "MANUAL_REVIEW"


def test_mark_recovery_required_preserves_original_slot_released(monkeypatch):
    worker = load_worker(monkeypatch)
    connection = FakeConnection()
    monkeypatch.setattr(worker, "get_connection", lambda: connection)
    monkeypatch.setattr(
        worker,
        "get_operation",
        lambda cursor, operation_id: {
            "status": "ORIGINAL_SLOT_RELEASED",
            "recovery_attempts": 0,
        },
    )
    worker.MAX_RECOVERY_ATTEMPTS = 10

    result = worker.mark_recovery_required("operation-3", "completion write failed")

    assert result["status"] == "ORIGINAL_SLOT_RELEASED"
    update_sql, params = connection.fake_cursor.executed[-1]
    assert params[0] == "ORIGINAL_SLOT_RELEASED"


def test_recovery_worker_has_claiming_and_execution_guard(monkeypatch):
    worker = load_worker(monkeypatch)

    sql_constants = " ".join(
        value for value in worker.claim_pending_operations.__code__.co_consts
        if isinstance(value, str)
    )
    assert "UPDATE reschedule_operations" in sql_constants
    assert "recovery_claimed_until" in sql_constants
    assert "LIMIT 1" in sql_constants
    assert callable(worker.record_recovery_failure)
    assert callable(worker.release_recovery_claim)
    assert callable(worker._is_execution_running)



def test_recovery_routes_each_status_in_the_correct_direction(monkeypatch):
    worker = load_worker(monkeypatch)
    claims = [
        {"operation_id": "i", "status": "INITIATED", "claim_token": "ti"},
        {"operation_id": "t", "status": "TARGET_RESERVED", "claim_token": "tt"},
        {"operation_id": "c", "status": "COMPENSATING", "claim_token": "tc"},
        {"operation_id": "a", "status": "APPOINTMENT_UPDATED", "claim_token": "ta"},
        {"operation_id": "r", "status": "RECOVERY_REQUIRED", "claim_token": "tr"},
        {"operation_id": "o", "status": "ORIGINAL_SLOT_RELEASED", "claim_token": "to"},
    ]
    calls = []
    monkeypatch.setattr(worker, "claim_pending_operations", lambda: claims)
    monkeypatch.setattr(worker, "_is_execution_running", lambda operation_id: False)
    monkeypatch.setattr(
        worker, "recover_initiated_operation",
        lambda operation_id: calls.append(("initiate", operation_id)) or {"status": "EXECUTION_STARTED"},
    )
    monkeypatch.setattr(
        worker, "compensate_target",
        lambda operation_id: calls.append(("compensate", operation_id)) or {"status": "FAILED"},
    )
    monkeypatch.setattr(
        worker, "release_original",
        lambda operation_id: calls.append(("release", operation_id)) or {"status": "ORIGINAL_SLOT_RELEASED"},
    )
    monkeypatch.setattr(
        worker, "complete_operation",
        lambda operation_id: calls.append(("complete", operation_id)) or {"status": "COMPLETED"},
    )
    monkeypatch.setattr(worker, "release_recovery_claim", lambda *args: None)

    result = worker.recover_pending_operations()

    assert ("initiate", "i") in calls
    assert ("compensate", "t") in calls
    assert ("compensate", "c") in calls
    assert ("release", "a") in calls and ("complete", "a") in calls
    assert ("release", "r") in calls and ("complete", "r") in calls
    assert ("complete", "o") in calls
    assert ("release", "o") not in calls
    assert len(result) == len(claims)


def test_step_functions_definition_retries_compensation_and_completion():
    template = (
        Path(__file__).resolve().parents[1]
        / "cloudformation"
        / "appointments.yaml"
    ).read_text(encoding="utf-8")
    assert '"CompensateTarget"' in template
    assert '"RecordCompensationFailure"' in template
    assert '"CompleteOperation"' in template
    assert '"MaxAttempts": 4' in template
    assert '"MaxAttempts": 3' in template
    assert '"RecoveryWriteFailed"' in template
    observability = (
        Path(__file__).resolve().parents[1]
        / "cloudformation"
        / "observability.yaml"
    ).read_text(encoding="utf-8")
    assert "AlarmRescheduleRecoveryManualReview" in observability



def test_recovery_failure_does_not_reopen_terminal_operation(monkeypatch):
    worker = load_worker(monkeypatch)
    connection = FakeConnection()
    monkeypatch.setattr(worker, "get_connection", lambda: connection)
    monkeypatch.setattr(
        worker,
        "get_operation",
        lambda cursor, operation_id: {
            "status": "COMPLETED",
            "recovery_attempts": 9,
            "recovery_claim_token": "claim-terminal",
        },
    )

    result = worker.record_recovery_failure(
        "operation-terminal",
        "claim cleanup failed",
        claim_token="claim-terminal",
    )

    assert result["status"] == "COMPLETED"
    assert connection.fake_cursor.executed == []
