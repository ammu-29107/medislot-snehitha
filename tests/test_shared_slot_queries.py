from src.common.slot_queries import fetch_doctor_slots


class Cursor:
    def __init__(self):
        self.query = None
        self.params = None

    def execute(self, query, params):
        self.query = query
        self.params = params

    def fetchall(self):
        return []


def test_patient_and_doctor_slot_views_share_authoritative_base_query():
    patient_cursor = Cursor()
    fetch_doctor_slots(
        patient_cursor,
        7,
        "2027-01-01",
        "2027-01-02",
        consultation_type_id=3,
        bookable_only=True,
    )
    doctor_cursor = Cursor()
    fetch_doctor_slots(
        doctor_cursor,
        7,
        "2027-01-01",
        "2027-01-02",
        include_appointments=True,
    )

    for query in (patient_cursor.query, doctor_cursor.query):
        assert "FROM slots s" in query
        assert "JOIN consultation_types ct" in query
        assert "JOIN consultation_type_catalogue catalogue" in query
        assert "s.start_at >= %s" in query
        assert "s.start_at < %s" in query

    assert "s.booked_count + s.active_hold_count < s.capacity" in patient_cursor.query
    assert "LEFT JOIN appointments a" not in patient_cursor.query
    assert "LEFT JOIN appointments a" in doctor_cursor.query
    assert "LEFT JOIN patients p" in doctor_cursor.query
    assert patient_cursor.params == (7, "2027-01-01", "2027-01-02", 3)
