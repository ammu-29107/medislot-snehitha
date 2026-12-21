# MediSlot — Concurrency and Capacity Strategy

## 1. Objective

Prevent overbooking and duplicate side effects when patients, waitlist workers, reschedule workflows and retrying requests act on the same slot concurrently.

## 2. Authoritative inventory and invariant

RDS MySQL is authoritative for slots, appointments, capacity and waitlist holds. DynamoDB `SlotInventoryTable` is an asynchronously maintained operational projection; it is not a second source of truth.

For every slot:

`booked_count + active_hold_count <= capacity`

- A confirmed appointment consumes one unit in `booked_count`.
- A live waitlist offer or in-flight reschedule target reservation consumes one unit in `active_hold_count`.
- A hold is not a confirmed appointment.
- A hold is released only by a committed state transition in MySQL; DynamoDB TTL is not the state-transition mechanism.

## 3. Booking transaction

1. Validate the patient from authorizer context and require an idempotency key.
2. Lock the patient row to serialize the patient's upcoming-appointment and duplicate-slot checks.
3. Lock the target slot row using `SELECT ... FOR UPDATE`.
4. Validate doctor/consultation status, slot status/time, one appointment per patient per slot, the three-upcoming-appointments-per-doctor limit, and remaining capacity.
5. Insert the appointment and increment `booked_count` in the same MySQL transaction.
6. Increment the slot inventory version and insert `slot_inventory_outbox` plus the domain outbox event in that transaction.
7. Commit. The projector asynchronously updates DynamoDB from the outbox; it cannot overwrite newer versions.

The lock is per patient and per slot, not a global single-threaded booking queue. Independent slots can be booked concurrently. Contending bookings for one slot serialize on that slot's row and the capacity condition is rechecked before commit.

## 4. Inventory projection

- MySQL `slots` is authoritative.
- Every committed inventory change increments `inventory_version` and creates a `slot_inventory_outbox` record in the same transaction.
- The inventory projector applies the latest version to DynamoDB `SlotInventoryTable`.
- Projector retries are idempotent and must not apply an older version over a newer one.
- A projection delay does not make a seat bookable; booking decisions always read/lock MySQL.

This is an intentional project architecture decision. It differs from a design that makes DynamoDB the authoritative capacity store; do not introduce a second authoritative counter.

## 5. Waitlist offer reservation

Waitlist entries and offers are stored in MySQL. The slot row is locked before the worker selects the first eligible waiter by `joined_at, waitlist_entry_id`.

1. Lock the slot row and confirm the slot is future, open and has available capacity.
2. While capacity remains, lock the oldest eligible `WAITING` entry by `joined_at, waitlist_entry_id`.
3. For each eligible entry, increment `active_hold_count`, transition the entry to `OFFERED`, create a `PENDING` offer with the SSM-configured expiry, and write the inventory/domain outbox records in the same transaction. Multiple offers may be pending for one slot, but each offer reserves a distinct seat and is sent to one patient.
4. The regular booking path counts `booked_count + active_hold_count`, so offered seats are not publicly bookable.
5. Acceptance converts one active hold to one booked seat and inserts the appointment in one transaction.
6. Decline/leave/expiry transitions that offer once, decrements its hold once, and emits `SlotSeatFreed`. The promotion worker fills all currently free capacity for eligible FIFO waiters.

The patient slot-search view and doctor day view use the same shared slot retrieval helper, but retain separate eligibility filters and response shaping. Patient search never fetches appointment/patient details; the doctor day view can request those details for its authorized doctor.

TTL is cleanup only. The expiry sweeper compares `expires_at` with the current time and performs the SQL state/capacity transition.

## 6. Reschedule concurrency

The saga reserves target capacity in MySQL first by incrementing `active_hold_count` under a slot row lock. It then converts that hold into `booked_count` while changing the appointment's `slot_id` in one transaction. Only after the appointment points to the target does the workflow release the original slot's `booked_count`.

- Failure before appointment update: release target hold exactly once; original appointment remains unchanged.
- Failure after appointment update: do not compensate the target or move the appointment back. Mark/recover forward by releasing the original slot.
- Recovery inspects durable operation status and appointment slot identity before any counter mutation.

The temporary interval where both source and target capacity are reserved is safe over-reservation. It must never result in two appointment rows or in the patient losing the original appointment before the target update commits.

## 7. Patient and slot rules

- One appointment per patient per slot.
- A patient may have at most three upcoming appointments with the same doctor.
- No booking of past slots.
- A patient may have at most five active waitlist entries.
- Quick, Standard and Detailed slots have capacity 1; Health Camp capacity is 2–10.
- All schedule comparisons use `Asia/Kolkata`.

## 8. Retry and recovery

- Use idempotency keys and durable operation IDs.
- Treat row-lock contention/deadlocks and conditional update failures as expected concurrency outcomes; retry only bounded transient failures.
- Outbox publication is retried independently from business mutations.
- Event consumers deduplicate by stable event/dispatch identity.
- Compensation/recovery must be safe if a Lambda times out after the SQL commit but before returning its response.

## 9. Operational invariants

- `booked_count + active_hold_count <= capacity` for every slot.
- Each pending unexpired waitlist offer owns exactly one active hold.
- Each confirmed appointment consumes exactly one booked unit.
- Each reschedule operation has at most one appointment row and one current `slot_id`.
- DynamoDB inventory projection eventually catches up to the latest committed MySQL version.
- Replaying a task/event does not repeat a capacity increment/decrement.
