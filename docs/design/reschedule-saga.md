# MediSlot — Appointment Reschedule Saga

## 1. Purpose and rules

Rescheduling moves an existing confirmed appointment to another available slot while preserving the invariant that the patient has exactly one appointment.

- Maximum two reschedules per appointment.
- Reschedule is not permitted within six hours of the appointment start.
- No reschedule fee or refund.
- If the target slot is unavailable, the original appointment remains unchanged.
- All scheduling decisions use `Asia/Kolkata`.
- RDS MySQL is authoritative for appointments, slots and capacity. DynamoDB inventory is a projection only.

## 2. Participants

- API Gateway and appointment API Lambda: validate request, persist the operation and start the workflow.
- RDS MySQL: authoritative appointment, slot capacity, reschedule history and operation state.
- Step Functions Standard: coordinate saga steps, retries and compensation.
- Reschedule worker Lambda: execute idempotent SQL transactions.
- MySQL outbox publisher/EventBridge: publish completed domain events.
- Recovery schedule: resume stale forward-recovery operations.

## 3. Durable operation tracking

Before side effects begin, create a durable `reschedule_operations` record in RDS with a unique operation ID, appointment ID, original/target slot IDs, patient ID, idempotency key, request hash and reason. Update the status after each committed step.

Forward states:

`INITIATED` → `TARGET_RESERVED` → `APPOINTMENT_UPDATED` → `ORIGINAL_SLOT_RELEASED` → `COMPLETED`

Failure/recovery states:

- `COMPENSATING` — target-seat compensation is being attempted.
- `RECOVERY_REQUIRED` — the appointment has moved; forward recovery must release the original seat.
- `FAILED` — target-seat compensation completed and the appointment remains on the original slot.
- `MANUAL_REVIEW` — bounded automatic recovery attempts were exhausted; operator intervention is required.

Recovery claims use an atomic conditional database update and a time-limited lease (`recovery_claim_token`, `recovery_claimed_until`) so overlapping scheduler invocations do not process the same operation concurrently. `recovery_attempts` is bounded by `RESCHEDULE_MAX_RECOVERY_ATTEMPTS` (default 10).

The operation record is durable business state; Step Functions execution history is additional operational evidence.

## 4. Forward workflow

1. Validate authenticated `PATIENT` role, ownership, `CONFIRMED` status, reschedule count, six-hour cutoff, future target, same doctor and same consultation type.
2. Create the idempotent operation record in MySQL.
3. Reserve target capacity by locking the target `slots` row and incrementing `active_hold_count` only if `booked_count + active_hold_count < capacity` and the slot is open/future.
4. In one MySQL transaction, convert the target hold into `booked_count`, update the appointment `slot_id`, append `appointment_reschedule_history`, increment inventory version and write projection outbox rows. Mark `APPOINTMENT_UPDATED`.
5. Only after the appointment update commits, decrement the original slot's `booked_count`, increment its inventory version, and publish `SlotSeatFreed` through the domain outbox.
6. Mark the operation `COMPLETED` and insert `AppointmentRescheduled` into the outbox using the operation ID as the stable event identity.

## 5. Failure handling and compensation

| Failure point | Handling |
|---|---|
| Validation/operation creation fails | No capacity mutation; original appointment unchanged |
| Target reservation fails | Mark operation failed; original appointment unchanged |
| Appointment update fails after target reserve | Release target hold exactly once; mark operation failed |
| Original slot release fails after appointment update | Keep appointment on target; mark `RECOVERY_REQUIRED`; retry forward release; do not move appointment back |
| Completion/outbox finalization fails after original release | Preserve `ORIGINAL_SLOT_RELEASED`; retry completion only, never decrement the original seat again |
| Compensation fails | Preserve `TARGET_RESERVED`; record the failure and retry compensation from the scheduler |
| Recovery status write fails | Step Functions fails visibly; the stale RDS state remains eligible for scheduled recovery after the claim lease expires |
| Recovery attempts reach the configured maximum | Move to `MANUAL_REVIEW`, emit a CloudWatch metric, and raise the CloudWatch alarm |
| Lambda times out after a committed step | Re-read operation and appointment state; do not repeat the committed mutation |
| EventBridge publication fails | Retry outbox publication with same event identity; do not repeat booking/capacity mutations |
| Notification consumer fails | Retry independently; do not roll back a completed reschedule |

The brief interval after the RDS appointment update and before original-slot release can temporarily reserve capacity in both slots. This is safe temporary over-reservation, not two appointments.

## 6. Idempotency and recovery

Every saga execution has a stable operation ID. Capacity mutations and status transitions occur in the same SQL transaction and are guarded by operation status. Recovery scans stale `INITIATED`, `TARGET_RESERVED`, `COMPENSATING`, `APPOINTMENT_UPDATED`, `RECOVERY_REQUIRED` and `ORIGINAL_SLOT_RELEASED` operations. It first checks whether the deterministic Step Functions execution is still running, then claims eligible work using an atomic conditional `UPDATE ... ORDER BY ... LIMIT 1` and a time-limited database lease.

- `INITIATED` means RDS intent committed but the execution was not linked; retry `StartExecution` with the deterministic operation name.
- `TARGET_RESERVED` or `COMPENSATING` means the appointment has not moved; retry target-hold compensation.
- `APPOINTMENT_UPDATED` or `RECOVERY_REQUIRED` means the appointment moved; resume original-slot release.
- `ORIGINAL_SLOT_RELEASED` means complete the operation and publish the stable completion event if not already committed.
- `MANUAL_REVIEW` is excluded from automatic recovery and requires operator reconciliation.

A failed recovery attempt records `last_error` and increments `recovery_attempts` without changing the saga's recovery direction. If the database is unavailable and the failure cannot be recorded, the lease expires and the next scheduler run can retry. Never apply speculative counter changes.

## 7. Completion event

After appointment and slot inventory are consistent, publish `AppointmentRescheduled` through the MySQL outbox. Include appointment ID, old/new slot IDs, patient/doctor IDs, operation ID and occurrence time. Consumers deduplicate by event identity.
