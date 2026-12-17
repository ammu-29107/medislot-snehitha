"""Shared MySQL retrieval for doctor slot inventory."""


def fetch_doctor_slots(
    cursor,
    doctor_id,
    start_at,
    end_before,
    *,
    consultation_type_id=None,
    bookable_only=False,
    include_appointments=False,
):
    """Fetch slots for a doctor, with optional bookability and appointment data."""
    appointment_columns = ""
    appointment_joins = ""
    order_by = "s.start_at"
    if include_appointments:
        appointment_columns = """,
            a.appointment_id,
            a.booking_reference,
            a.status AS appointment_status,
            a.booked_at,
            a.completed_at,
            p.patient_id,
            p.full_name AS patient_name,
            p.phone_number AS patient_phone,
            p.email AS patient_email"""
        appointment_joins = """
        LEFT JOIN appointments a
          ON a.slot_id = s.slot_id
         AND a.status IN ('CONFIRMED', 'COMPLETED', 'NO_SHOW')
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        """
        order_by += ", a.booked_at"

    sql = f"""
        SELECT
            s.slot_id,
            s.doctor_id,
            s.consultation_type_id,
            s.start_at,
            s.end_at,
            s.capacity,
            s.booked_count,
            s.active_hold_count,
            s.status AS slot_status,
            s.closure_reason,
            ct.consultation_fee,
            ct.status AS consultation_status,
            catalogue.type_name AS consultation_type,
            catalogue.duration_minutes
            {appointment_columns}
        FROM slots s
        JOIN doctors d ON d.doctor_id = s.doctor_id
        JOIN consultation_types ct
          ON ct.consultation_type_id = s.consultation_type_id
         AND ct.doctor_id = s.doctor_id
        JOIN consultation_type_catalogue catalogue
          ON catalogue.catalogue_id = ct.catalogue_id
        {appointment_joins}
        WHERE s.doctor_id = %s
          AND s.start_at >= %s
          AND s.start_at < %s
    """
    params = [doctor_id, start_at, end_before]
    if bookable_only:
        sql += """
          AND d.status = 'ACTIVE'
          AND s.status = 'OPEN'
          AND ct.status = 'ACTIVE'
          AND s.booked_count + s.active_hold_count < s.capacity
        """
    if consultation_type_id is not None:
        sql += " AND s.consultation_type_id = %s"
        params.append(consultation_type_id)

    sql += f" ORDER BY {order_by} LIMIT 500"
    cursor.execute(sql, tuple(params))
    return cursor.fetchall()
