from pathlib import Path
import importlib.util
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
