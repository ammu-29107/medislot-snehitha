# MediSlot M6 verification plan

Run these tests against a dedicated development/test environment, not production patient data. M6 must pass the local unit/contract suite and the deployed AWS scenarios below before it is merged.

## 1. Local checks

```powershell
py -m compileall -q src dashboard tests
py -m pytest -q
git diff --check
cfn-lint cloudformation\network.yaml cloudformation\data.yaml cloudformation\auth.yaml cloudformation\doctor.yaml cloudformation\patient.yaml cloudformation\dashboard.yaml cloudformation\appointments.yaml
```

The unit/contract suite checks Python syntax, existing M1–M5 regressions, reschedule target discovery, dashboard routes, and M6 architecture contracts. It does not replace live MySQL/AWS concurrency tests.

## 2. Reschedule saga scenarios

Use a test patient with a confirmed appointment and at least two future slots for the same doctor and consultation type.

| Scenario | Action | Expected result |
|---|---|---|
| Successful reschedule | Submit a target slot with an `Idempotency-Key` | One operation reaches `COMPLETED`; appointment points to target; old slot count decreases; target booked count increases; history row and `AppointmentRescheduled` outbox event exist |
| Duplicate request | Repeat the same request with the same key and same body | Same operation is returned; no second appointment or second capacity claim |
| Key misuse | Reuse key with a different target/reason | API returns 409 |
| Target unavailable | Submit full/blocked/past/mismatched target | Operation fails; original appointment and inventory remain unchanged |
| Appointment update failure | Force update transaction to fail after target reservation | Target hold is compensated; operation reaches `FAILED`; original appointment remains unchanged |
| Original release failure | Force original slot release to fail after appointment update | Appointment remains on target; operation becomes `RECOVERY_REQUIRED`; recovery schedule releases original slot and completes operation |
| Worker timeout/retry | Simulate a timeout after a committed step and replay the task | Worker detects persisted state and does not repeat a capacity mutation |
| Rules | Try a third reschedule or reschedule inside six hours | Request is rejected |

Inspect Step Functions execution history and `reschedule_operations` after each failure injection. Never manually decrement counters to make a test pass; reconcile using operation state and transaction history.

## 3. Waitlist scenarios

Prepare one full future slot and three distinct active test patients.

1. Join patients A, B and C in that order. Confirm `joined_at` and `waitlist_entry_id` preserve FIFO order.
2. Free exactly one seat. Confirm exactly one `PENDING` offer is created for A and `active_hold_count` increases by one.
3. While A's offer is live, attempt normal booking. It must fail because `booked_count + active_hold_count` consumes the capacity.
4. Accept A's offer. Confirm one appointment is created, offer becomes `ACCEPTED`, entry becomes `BOOKED`, and hold count is converted to booked count in one transaction.
5. Repeat with a fresh slot but decline A's offer. Confirm hold release and B receives the next offer.
6. Repeat with a fresh slot and allow A's offer to expire. After the expiry schedule runs, confirm hold release and B receives the next offer.
7. Attempt to join a sixth active waitlist for one patient. It must be rejected. A patient may not have duplicate active entries for the same slot.
8. Leave an offered waitlist entry. Confirm offer cancellation, hold release, and next FIFO promotion.

Verify at all times:

```sql
SELECT slot_id, capacity, booked_count, active_hold_count
FROM slots
WHERE booked_count + active_hold_count > capacity;
```

This query must return zero rows.

## 4. Notification and reminder scenarios

- Trigger booking, cancellation, doctor cancellation, reschedule, waitlist offer, offer expiry, reminder and no-show events.
- Confirm the outbox publisher marks successfully published events as `PUBLISHED`.
- Confirm EventBridge routes `medislot.appointments` events to the notification SQS queue.
- Confirm the processor publishes the expected recipient payload to the appropriate SNS topic.
- Confirm the DynamoDB dispatch key prevents ordinary duplicate dispatches on redelivery; explicitly test/document the crash window between SNS publish and the `SENT` write as at-least-once, not exactly-once.
- Confirm a stale reminder is ignored if its appointment has been cancelled or moved to a different slot before delivery.
- Confirm failed deliveries retry and eventually reach the DLQ after the configured receive count.
- Confirm SNS endpoint subscriptions are present and confirmed for the intended recipients. Creating an SNS topic alone does not subscribe an email or phone number.

## 5. Reminder and no-show scenarios

- A confirmed appointment approaching 24 hours creates one deterministic `AppointmentReminderDue` outbox event.
- A confirmed appointment approaching 2 hours creates one deterministic `AppointmentReminderDue` outbox event.
- Re-running the reminder schedule does not create duplicate outbox rows for the same appointment, slot and reminder type.
- Rescheduling changes the slot identity, so a reminder for the new slot can be created; a queued reminder for the old slot is ignored by the consumer.
- A `CONFIRMED` appointment becomes `NO_SHOW` only after `slot.end_at + 30 minutes` and receives a 0% refund entitlement.
- `CHECKED_IN`, `COMPLETED`, and cancelled appointments must not become `NO_SHOW`.

## 6. CloudWatch and operational checks

Required custom metrics:

- `ReschedulesCompensated`
- `WaitlistPromotions`
- `OffersExpired`
- `NotificationsDispatched`

Also inspect Lambda errors/throttles, Step Functions failed executions, outbox rows in `FAILED`, SQS queue age/depth, DLQ depth, and notification dispatch records in `SENDING`/`SENT`.

## 7. Completion criteria

M6 is ready for merge only when:

- All local tests and CloudFormation lint pass in CI.
- All reschedule failure and recovery scenarios pass.
- FIFO waitlist and exclusive hold scenarios pass under concurrent requests.
- No capacity invariant violations exist.
- Reminders and no-show timing are verified in IST.
- SQS DLQ is empty or every message is understood and resolved.
- No stale reschedule operation remains in `TARGET_RESERVED`, `APPOINTMENT_UPDATED`, or `RECOVERY_REQUIRED`.
- Inventory projector has applied all pending slot inventory versions.
- Deployment and API smoke checks pass.

After this gate, merge M6 to `main` and branch M7 from the M6 merge commit. M7 implementation must wait for the official M7 acceptance criteria.
