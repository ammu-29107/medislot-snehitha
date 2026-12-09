
import os
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests


@pytest.mark.skipif(
    os.getenv("MEDISLOT_RUN_LIVE_CONCURRENCY") != "1",
    reason="Live concurrency test is disabled",
)
def test_two_patients_cannot_book_same_single_capacity_slot():
    """
    Two different patients attempt to book the same slot simultaneously.
    Expected: one HTTP 201 and one HTTP 409.
    """

    api_base = os.getenv("MEDISLOT_CONCURRENCY_API_URL", "").rstrip("/")
    token_a = os.getenv("MEDISLOT_CONCURRENCY_PATIENT_A_TOKEN", "")
    token_b = os.getenv("MEDISLOT_CONCURRENCY_PATIENT_B_TOKEN", "")
    slot_id = os.getenv("MEDISLOT_CONCURRENCY_SLOT_ID", "")

    assert api_base, "Missing MEDISLOT_CONCURRENCY_API_URL"
    assert token_a, "Missing Patient A token"
    assert token_b, "Missing Patient B token"
    assert slot_id, "Missing MEDISLOT_CONCURRENCY_SLOT_ID"

    barrier = threading.Barrier(2)

    def send_booking(patient_name, token):
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Idempotency-Key": str(uuid.uuid4()),
        }

        barrier.wait(timeout=15)

        response = requests.post(
            f"{api_base}/appointments",
            json={"slot_id": int(slot_id)},
            headers=headers,
            timeout=30,
        )

        return patient_name, response.status_code, response.text

    with ThreadPoolExecutor(max_workers=2) as executor:
        future_a = executor.submit(send_booking, "Patient A", token_a)
        future_b = executor.submit(send_booking, "Patient B", token_b)

        results = [future_a.result(), future_b.result()]

    for patient, status, body in results:
        print(f"{patient}: HTTP {status} - {body}")

    statuses = sorted(status for _, status, _ in results)

    assert statuses == [201, 409], (
        f"Expected one 201 and one 409, got {statuses}. "
        f"Results: {results}"
    )
