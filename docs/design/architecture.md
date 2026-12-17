# MediSlot — Architecture Design

## 1. Purpose

MediSlot is a doctor appointment booking and management platform. Patients discover doctors, view availability, book and manage appointments, and join waitlists. Doctors manage profiles, weekly availability, blackout dates, appointments, and slot cancellations. Health-camp tables exist in the database, but health-camp discovery and registration are not implemented.

This document describes the implemented architecture and the boundaries that new changes must preserve.

## 2. Roles

- `PATIENT`: discover doctors and slots; manage their own profile, appointments, and waitlists.
- `DOCTOR`: manage their own profile and availability; view and manage their appointments; cancel their own slots.

There is no admin application role in this design. Hospitals are preconfigured reference records. A doctor selects a hospital during registration; manual approval is not part of the planned registration flow.

## 3. Logical AWS architecture

### Client and API layer
- Web/mobile client communicates over HTTPS.
- Amazon API Gateway exposes the REST API.
- AWS Lambda functions implement authentication, authorisation, doctor, patient, appointment, availability, waitlist, and notification operations.
- A Lambda authorizer validates access JWTs and checks the associated session state.

### Networking and data layer
- A VPC contains private application/data networking components.
- Amazon RDS for MySQL stores durable relational records and transactional business data.
- Amazon RDS for MySQL stores the generated slot inventory used by the current Milestone 4 doctor scheduling and patient discovery flows. DynamoDB is reserved for operational coordination records requiring conditional writes and low-latency access.
- Amazon S3 stores appropriate static or generated objects where required; it is not the system of record for appointment transactions.
- AWS Systems Manager Parameter Store stores configuration and secrets. Signing secrets and other sensitive values use `SecureString`.

### Workflow and event layer
- AWS Step Functions coordinates multi-step rescheduling and other workflows that require explicit compensation/recovery.
- Amazon EventBridge distributes domain events.
- Amazon SQS provides durable buffering between event routing and asynchronous consumers.
- Focused Lambda consumers process appointment maintenance (waitlist promotion/expiry and no-show evaluation) and notification delivery/reminder generation.
- Amazon SES v2 sends customized transactional email to patients and doctors. RDS stores role-scoped dashboard notifications and read/unread state.

### Operations
- Amazon CloudWatch provides logs, metrics, alarms, and operational visibility.
- AWS CloudFormation defines infrastructure.
- GitHub Actions validates and deploys CloudFormation stacks using GitHub OIDC federation rather than long-lived AWS access keys.
- AWS X-Ray is not included in the planned architecture.

## 4. Runtime Lambda responsibilities

| Lambda | Responsibility |
|---|---|
| `appointments` | Authenticated HTTP appointment, cancellation, reschedule-request and waitlist APIs |
| `reschedule-worker` | Step Functions saga steps, compensation and recovery |
| `appointment-maintenance` | Event-driven FIFO waitlist promotion; scheduled offer expiry and no-show evaluation |
| `appointment-notifications` | SQS notification consumption, SES email delivery, RDS dashboard notifications, dispatch deduplication and scheduled reminder-event generation |
| `outbox-publisher` | Publish committed MySQL domain outbox rows to EventBridge |
| `inventory-projector` | Apply versioned MySQL slot-inventory outbox rows to the DynamoDB projection |

Milestone numbers are delivery phases, not runtime service boundaries. Lambda names should describe business capabilities rather than milestone numbers.

## 4. Data ownership

| Data | Planned system of record |
|---|---|
| Doctor, patient, hospital and speciality records | RDS MySQL |
| Weekly availability patterns and blackout dates | RDS MySQL |
| Appointments and appointment history | RDS MySQL |
| Reschedule operation history | RDS MySQL |
| Materialised appointment slot inventory and capacity counters (current Milestone 4 implementation) | RDS MySQL `slots` table |
| Idempotency records | DynamoDB |
| Waitlist entries, offers, FIFO order and capacity holds | RDS MySQL (`waitlist_entries`, `waitlist_offers`, `slots`) |
| Login session state and refresh-token hash | DynamoDB `SessionsTable` |
| Notification dispatch/idempotency state | DynamoDB |

Current implementation decision: the doctor slot materialiser writes generated slots to the RDS `slots` table. The patient portal reads the same table for availability and remaining-seat counts. Do not deploy a parallel DynamoDB slot inventory.

## 5. Core booking flow

1. The client calls API Gateway with an access JWT.
2. The authorizer validates the JWT and confirms that its `session_id` refers to an active session.
3. The relevant Lambda validates the request and role.
4. The service reads the appointment/slot information from the appropriate data store.
5. A MySQL transaction locks the slot row and reserves capacity, including any active waitlist hold, so concurrent requests cannot exceed capacity.
6. The appointment and transactional outbox event are recorded in RDS in the same transaction.
7. A domain event is published for downstream processing.
8. Asynchronous consumers handle waitlist progression, reminders, and notification dispatch.

The implementation must use idempotency and recovery mechanisms so retries do not create duplicate bookings or capacity changes.

## 6. Slot and capacity model

Weekly doctor availability patterns, blackout dates and generated appointment slots are maintained in RDS. The slot materialiser writes the rolling 30-day window to the MySQL `slots` table. `SlotInventoryTable` in DynamoDB is only an asynchronous, versioned projection.

Consultation types:
- Quick: 15 minutes, capacity 1.
- Standard: 30 minutes, capacity 1.
- Detailed: 60 minutes, capacity 1.
- Health Camp: 60 minutes, capacity 2–10.

The same slot inventory/capacity model accounts for confirmed bookings and active waitlist holds. A waitlist offer must reserve capacity atomically; an offer record by itself is not sufficient to reserve a seat.

## 7. Rescheduling

Rescheduling is coordinated by Step Functions. The workflow reserves the target slot, updates the appointment, releases the original slot, records the operation outcome, and publishes the event. Failures require explicit compensation or recovery. The invariant is that one appointment remains associated with one confirmed slot; a failed reschedule must not silently lose the original booking.

Rules:
- Maximum two reschedules per appointment.
- Rescheduling is not permitted within six hours of the appointment start.
- No reschedule fee or refund is applied.
- If the target slot cannot be reserved, the original appointment remains unchanged.

## 8. Authentication overview

Custom authentication is planned:
- Passwords hashed using bcrypt with a work factor of at least 12.
- Minimum password length 10 characters, including at least one letter and one digit.
- HS256 access JWT lifetime: 15 minutes.
- Refresh token: opaque, reusable, fixed seven-day session lifetime, no rotation.
- Refresh returns a new access JWT only.
- `SessionsTable` stores session state; logout revokes the current session.
- Protected requests check session status using the JWT `session_id`.

See [authentication design](authentication-design.md).

## 9. Time standard

All scheduling rules and user-facing appointment times use `Asia/Kolkata` (IST, UTC+05:30). The application does not support user-selectable timezones or daylight-saving-time handling.

## 10. Reliability principles

- Conditional writes protect shared slot capacity.
- Idempotency keys protect retryable client operations.
- Event consumers are designed for at-least-once delivery and must be idempotent.
- Saga steps record durable progress and have explicit compensation/recovery paths.
- TTL is a cleanup aid, not the only mechanism for enforcing expiry or releasing reserved capacity.
