# MediSlot — Timezone and Slot Materialisation Strategy

## 1. Timezone standard

MediSlot uses India Standard Time only: `Asia/Kolkata` (UTC+05:30).

- Doctor availability is entered and interpreted in IST.
- Patient-facing slot and appointment times are displayed in IST.
- Booking cutoffs, reschedule cutoffs, waitlist offer expiry and no-show calculations use the same IST scheduling context.
- The product does not support user-selectable timezones or DST conversion.
- The application must not infer the business timezone from the EC2/Lambda host timezone.

## 2. Authoritative slot storage

RDS MySQL is authoritative for materialised slots and capacity. DynamoDB `SlotInventoryTable` is a projection used for operational reads; it does not decide whether a booking is accepted.

The `slots` table contains the slot identity, doctor, consultation type, start/end DATETIME values, capacity, `booked_count`, `active_hold_count`, status and inventory version. Slot times are represented as IST wall-clock values under the project's fixed IST-only rule.

## 3. Slot generation

The slot materialiser generates the rolling 30-day window from active weekly availability patterns and blackout dates, and persists slots in MySQL. It must be idempotent:

1. Read active availability patterns and consultation configuration.
2. Expand them into concrete IST dates/times within the rolling window.
3. Apply effective date ranges and blackout periods.
4. Apply consultation duration and configured capacity.
5. Generate stable slot identities and insert/update without resetting booked or held capacity.
6. Increment the inventory version and write the projection outbox when a material inventory field changes.

## 4. DynamoDB projection

After a committed MySQL slot change, `slot_inventory_outbox` records the slot and version. The inventory projector asynchronously writes the current state to `SlotInventoryTable`. Version checks prevent stale projection events from overwriting newer state.

A projection delay must not make a full slot bookable or hide a committed booking from the authoritative MySQL system.

## 5. Consultation types

| Type | Duration | Capacity |
|---|---:|---:|
| Quick Consult | 15 minutes | 1 |
| Standard Consult | 30 minutes | 1 |
| Detailed Consult | 60 minutes | 1 |
| Health Camp Session | 60 minutes | 2–10 |

## 6. Scheduling rules

- Do not expose or permit booking of past slots.
- A patient can have only one appointment for a given slot.
- A patient may have at most three upcoming appointments with the same doctor.
- A waitlist offer creates an exclusive 15-minute hold (duration from SSM).
- A patient may have at most five active waitlist entries.
- A doctor may manually mark a confirmed appointment `NO_SHOW` at least five minutes after its scheduled start. This is separate from cancellation and does not create a cancellation refund.
- Patient and doctor appointment cancellation is rejected at or after the scheduled start instant.
- The automated no-show sweeper marks a confirmed appointment still not attended 30 minutes after slot end.
- Rescheduling is allowed at most twice and is blocked within six hours of appointment start.

Doctor-cancelled future slots may be explicitly reactivated in place when their consultation remains active, no booking/hold/waitlist remains, and no active slot or blackout overlaps the period. Reactivation makes the original slot available for new bookings; it does not restore cancelled appointments or refunds.

## 7. Idempotency and stale data

Slot generation and rolling-window advancement must be idempotent. A retry must not reset counters, reactivate a cancelled slot or overwrite a reservation. Capacity changes are handled by the booking, waitlist and reschedule transactions, not by blindly rerunning generation.
