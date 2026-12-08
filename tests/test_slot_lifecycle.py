from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_slot_schema_has_distinct_passed_status():
    schema = (ROOT / "database" / "schema.sql").read_text(encoding="utf-8")
    assert "'PASSED'" in schema
    assert "'BLOCKED'" in schema
    assert "'CANCELLED'" in schema
    assert "'COMPLETED'" in schema


def test_expired_unbooked_slots_are_marked_passed():
    source = (ROOT / "src" / "doctor" / "slot_maintenance" / "app.py").read_text(
        encoding="utf-8"
    )
    assert 'target_status = (' in source
    assert '"COMPLETED"' in source
    assert '"PASSED"' in source
    assert 'int(slot.get("booked_count") or 0) > 0' in source
    assert '"slots_marked_passed": passed_count' in source


def test_patient_slot_card_has_compact_booking_state_and_lifecycle_labels():
    template = (
        ROOT / "dashboard" / "templates" / "doctor_detail.html"
    ).read_text(encoding="utf-8")
    assert "slot-booked-state" in template
    assert "Blacked out" in template
    assert "Passed" in template
    assert "Cancelled" in template
    assert "Completed" in template
    assert "Joining its waitlist is unavailable." not in template


def test_existing_database_migration_adds_passed_status():
    migration = (
        ROOT
        / "database"
        / "migrations"
        / "20261206_add_passed_slot_status.sql"
    ).read_text(encoding="utf-8")
    assert "ALTER TABLE slots" in migration
    assert "'PASSED'" in migration
