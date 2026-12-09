# MediSlot — DynamoDB Design

## 1. Purpose and authority boundary

RDS MySQL is the authoritative system of record for patients, doctors, slots, appointments, reschedule operations, waitlist entries/offers, refunds and domain/inventory outboxes.

DynamoDB is used for session state, idempotency records, the versioned slot-inventory projection and notification dispatch deduplication. It is not the authoritative booking or waitlist database. Do not introduce a second authoritative capacity counter.

## 2. `SlotInventoryTable`

**Purpose:** Versioned operational projection of MySQL slot inventory for consumers that need a key-based snapshot.

Key:
- Partition key: `slotId` (String).

Projected attributes include:
- `doctorId`
- `consultationTypeId`
- `startAt`, `endAt`
- `capacity`
- `confirmedCount`
- `activeHoldCount`
- `availableCount`
- `status`
- `sourceVersion`
- `version`
- `createdAt`, `updatedAt`

The projection is populated by `src/appointments/inventory_projector/app.py` from `slot_inventory_outbox`. The projector reads the latest committed MySQL slot row and applies it only when the incoming source version is newer. Booking, cancellation, waitlist and reschedule decisions must lock/update MySQL, not trust this projection as a reservation authority.

## 3. `IdempotencyKeysTable`

**Purpose:** Prevent duplicate booking side effects when a client retries the same request.

Key:
- Partition key: `idempotencyKey` (String).

Attributes include operation/user identity, request hash, status, stored response snapshot and `expiryTimestamp` (Unix epoch seconds, TTL attribute).

Access patterns:
1. Read by client-supplied key.
2. Conditionally claim a new key.
3. Return the prior response for a matching replay.
4. Reject reuse with a different request hash.
5. Expire records after the configured 24-hour retention period.

TTL deletion is asynchronous. Application logic validates expiry; it does not rely on physical deletion at the exact expiry second. Reschedule operations additionally use the unique patient/idempotency key in MySQL because their saga state is relational and durable.

## 4. `SessionsTable`

**Purpose:** Store session lifecycle state and support logout/revocation. Access JWTs remain short-lived; there is no separate `AccessTokensTable`.

Key:
- Partition key: `session_id` (String).

Attributes include user ID, role, refresh-token hash, status, created/expiry/revocation timestamps and `expiryTimestamp` (TTL).

The authorizer checks session status on protected requests. Refresh tokens are reusable within the fixed seven-day session lifetime and are not rotated. Plaintext refresh tokens are not stored.

## 5. `NotificationDispatchTable`

**Purpose:** Deduplicate logical notification dispatches and recover abandoned in-progress claims.

Key:
- Partition key: `notificationId` (String), derived from stable event identity + recipient role + recipient ID.

Attributes:
- `status` (`SENDING` or `SENT`)
- `leaseUntil` (Unix epoch seconds)
- `attempts`
- `sentAt`
- `expiryTimestamp` (Unix epoch seconds; TTL, 30-day retention)

The processor conditionally creates a `SENDING` record. A stale `SENDING` record can be reclaimed after its lease. A successful SNS publish is followed by a `SENT` update.

**Delivery guarantee:** the dispatch log suppresses ordinary duplicate processing, but SNS publish and DynamoDB status update are not one atomic transaction. A crash after SNS accepts the message but before `SENT` is persisted can produce a duplicate on retry. The end-to-end delivery contract is therefore at-least-once across that failure window, not mathematically exactly-once. This limitation is documented in the event catalogue and M6 integration guide.

## 6. Relational waitlist and offer records

Waitlist queues and offers are stored in MySQL (`waitlist_entries`, `waitlist_offers`) so their state changes can be committed atomically with `slots.active_hold_count`, appointment creation and the transactional outbox. FIFO order is `(joined_at, waitlist_entry_id)`. Offer expiry is enforced by the scheduled MySQL sweeper; DynamoDB TTL is not used for waitlist state transitions.

## 7. Table summary

| Table | Primary key | Purpose |
|---|---|---|
| `SlotInventoryTable` | `slotId` | Versioned MySQL inventory projection |
| `IdempotencyKeysTable` | `idempotencyKey` | Booking request deduplication |
| `SessionsTable` | `session_id` | Session validation and revocation |
| `NotificationDispatchTable` | `notificationId` | Notification dispatch deduplication |

No DynamoDB waitlist queue or offer table is provisioned in the current architecture; those business records live in MySQL.
