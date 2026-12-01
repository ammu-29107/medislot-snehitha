# MediSlot — Domain Event Catalogue

## 1. Event design principles

Events communicate completed domain changes to asynchronous consumers. Core booking, slot-capacity and waitlist records remain authoritative in RDS MySQL; DynamoDB is used for the inventory projection and notification deduplication, not as an event or business-record authority.

Implemented flow:

`Domain Lambda / workflow → MySQL transactional outbox → outbox-publisher → EventBridge → SQS → appointment-notifications → SES + RDS dashboard notifications`

Consumers must tolerate at-least-once delivery. Use stable event IDs and idempotent dispatch/processing records. Do not assume exactly-once delivery from EventBridge, SQS, or Lambda.

## 2. Common EventBridge detail envelope

The outbox publisher sends this structure as the EventBridge `Detail` value:

```json
{
  "event_id": 123,
  "event_uuid": "stable-event-uuid",
  "aggregate_type": "APPOINTMENT",
  "aggregate_id": "appointment-id",
  "event_type": "AppointmentBooked",
  "payload": {
    "appointment_id": 456,
    "patient_id": 12,
    "doctor_id": 34,
    "slot_id": 78
  }
}
```

The EventBridge source is `medislot.appointments`; the EventBridge detail type is the same as `event_type`. `event_uuid` is the stable identity used for notification deduplication. Payload fields use the snake_case names written by the application.

## 3. Event catalogue

| Event | Publisher | Main consumers | Purpose |
|---|---|---|---|
| `APPOINTMENT_CONFIRMED` | Appointment API after a normal booking transaction commits | appointment-notifications | Notify patient and doctor |
| `AppointmentBooked` | Appointment API after a waitlist offer is accepted | appointment-notifications | Notify patient and doctor of the confirmed waitlist booking |
| `AppointmentRescheduled` | Reschedule worker after saga completion | appointment-notifications | Notify patient and doctor |
| `APPOINTMENT_CANCELLED` | Appointment API after patient or doctor cancellation commits | appointment-notifications | Notify patient; notify doctor only for patient-initiated cancellation |
| `SlotSeatFreed` | Appointment API after a booking/hold seat is released | appointment-maintenance | Trigger the next eligible FIFO waitlist candidate |
| `WaitlistHoldOfferIssued` | Appointment maintenance after offer and inventory hold commit | appointment-notifications | Notify patient of the 15-minute offer |
| `WaitlistHoldOfferExpired` | Appointment maintenance after offer expiry and hold release commit | appointment-notifications | Notify patient; the same maintenance invocation promotes the next eligible waiter |
| `AppointmentReminderDue` | appointment-notifications reminder scheduler | appointment-notifications | Dispatch 24-hour or 2-hour reminder |
| `AppointmentNoShow` | Appointment maintenance 30 minutes after slot end | appointment-notifications | Notify the doctor that the patient did not attend; no refund is created |


## 4. Payload contracts

The following payloads reflect the current application writers; fields not present in a given event are omitted.

### `APPOINTMENT_CONFIRMED` (normal booking)
```json
{
  "appointment_id": 456,
  "patient_id": 12,
  "doctor_id": 34,
  "slot_id": 78,
  "booking_reference": "MS..."
}
```

### `AppointmentBooked` (accepted waitlist offer)
```json
{
  "appointment_id": 456,
  "patient_id": 12,
  "doctor_id": 34,
  "slot_id": 78,
  "source": "WAITLIST"
}
```

### `AppointmentRescheduled`
```json
{
  "operation_id": "reschedule-operation-id",
  "appointment_id": 456,
  "patient_id": 12,
  "doctor_id": 34,
  "old_slot_id": 78,
  "new_slot_id": 79
}
```

### `APPOINTMENT_CANCELLED`
```json
{
  "appointment_id": 456,
  "patient_id": 12,
  "doctor_id": 34,
  "slot_id": 78,
  "status": "CANCELLED_BY_PATIENT",
  "refund_amount": "750.00"
}
```

For doctor cancellation, `status` is `CANCELLED_BY_DOCTOR`. The event type is the same; the notification consumer uses the status to avoid notifying the doctor who initiated the cancellation.

### `SlotSeatFreed`
```json
{
  "slot_id": 78,
  "reason": "APPOINTMENT_CANCELLED"
}
```

### `WaitlistHoldOfferIssued`
```json
{
  "slot_id": 78,
  "offer_id": 123,
  "waitlist_entry_id": 321,
  "patient_id": 12,
  "expires_at": "2026-01-15T10:45:00"
}
```

### `WaitlistHoldOfferExpired`
```json
{
  "slot_id": 78,
  "offer_id": 123,
  "waitlist_entry_id": 321,
  "patient_id": 12
}
```

### `AppointmentReminderDue`
```json
{
  "appointment_id": 456,
  "patient_id": 12,
  "doctor_id": 34,
  "slot_id": 78,
  "reminder_type": "24_HOUR",
  "scheduled_start": "2026-01-15T10:30:00"
}
```

### `AppointmentNoShow`
```json
{
  "appointment_id": 456,
  "patient_id": 12,
  "doctor_id": 34,
  "slot_id": 78,
  "refund_percentage": 0
}
```

## 5. Publisher and consumer responsibilities

- Booking publisher emits `APPOINTMENT_CONFIRMED` / `AppointmentBooked` only after appointment persistence and capacity reservation are complete.
- Reschedule publisher emits `AppointmentRescheduled` only after the saga reaches `COMPLETED` and slot state is consistent.
- Cancellation publisher emits cancellation events only after appointment state, refund ledger entitlement, and slot capacity changes have been recorded.
- `SlotSeatFreed` is emitted only after capacity has actually been released.
- appointment-maintenance must reserve capacity before creating an offer and must release the hold before emitting `WaitlistHoldOfferExpired`/advancing the queue.
- Reminder scheduler checks that the appointment is still eligible before emitting a reminder event.
- No-show evaluator runs on the 15-minute schedule and marks a still-CONFIRMED appointment NO_SHOW once it is at least 30 minutes past slot end. The scheduled no-show event alerts the doctor; a doctor-recorded NO_SHOW does not send a duplicate alert.
- `appointment-notifications` deduplicates dispatches and do not mutate booking capacity.

## 6. Retry and failure rules

- Use stable event IDs and correlation IDs.
- Configure SQS redrive/dead-letter handling for repeatedly failing consumers.
- Consumers record processing/dispatch state so duplicate deliveries do not duplicate side effects.
- A failed notification does not roll back a completed booking or reschedule.
- A failed event publication is retried independently; it must not repeat the underlying capacity mutation.
- Reconciliation should identify completed domain operations whose event publication remains pending.
