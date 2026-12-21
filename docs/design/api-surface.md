# MediSlot — Proposed API Surface

## 1. Conventions

- Base path: `/` (deployment stage prefix is environment-specific).
- Transport: HTTPS through Amazon API Gateway.
- Authentication: bearer access JWT except public discovery and registration/login endpoints.
- Roles: `PUBLIC`, `PATIENT`, `DOCTOR`; `PUBLIC` means no authenticated role is required. There is no admin role.
- Resource ownership is checked in addition to role. A patient/doctor cannot access another user's private records merely by supplying an ID.
- All schedule times are IST (`Asia/Kolkata`).
- The routes below include the M6 paths implemented in the current repository. Confirm exact response fields against the Lambda handlers before treating this document as a generated OpenAPI contract.

## 2. Authentication

| Method | Path | Access | Purpose |
|---|---|---|---|
| POST | `/auth/register/patient` | PUBLIC | Register patient |
| POST | `/auth/register/doctor` | PUBLIC | Register doctor and select a preconfigured hospital |
| POST | `/auth/login` | PUBLIC | Authenticate and issue access/refresh credentials |
| POST | `/auth/refresh` | PUBLIC with refresh token | Issue a new access token for the existing active session |
| POST | `/auth/logout` | Authenticated | Revoke the caller's current session |

Refresh tokens are reusable for a fixed seven-day session lifetime; refresh does not rotate the refresh token.

## 3. Public discovery

| Method | Path | Access | Purpose |
|---|---|---|---|
| GET | `/doctors` | PUBLIC | Search/list doctors |
| GET | `/doctors/{doctorId}` | PUBLIC | View public doctor profile |
| GET | `/doctors/{doctorId}/availability` | PUBLIC | View available slots |
| GET | `/slots` | PUBLIC | Search available materialised slots |
| GET | `/slots/{slotId}` | PUBLIC | View slot details |
| GET | `/consultation-types` | PUBLIC | List consultation types |
| GET | `/hospitals` | PUBLIC | List preconfigured hospitals |
| GET | `/hospitals/{hospitalId}` | PUBLIC | View hospital details |
| GET | `/specialities` | PUBLIC | List specialities |

## 4. Doctor operations

| Method | Path | Access | Purpose |
|---|---|---|---|
| GET | `/doctors/me` | DOCTOR | View own profile |
| PUT | `/doctors/me` | DOCTOR | Update own profile |
| GET | `/doctors/me/availability` | DOCTOR | View own weekly availability |
| PUT | `/doctors/me/availability` | DOCTOR | Create/replace own weekly availability patterns |
| POST | `/doctors/me/blackout-dates` | DOCTOR | Create a blackout period |
| DELETE | `/doctor/blackout-dates/{blackoutId}` | DOCTOR | Remove own blackout period and reopen eligible future slots |
| GET | `/doctors/me/appointments` | DOCTOR | View own appointments |
| POST | `/appointments/{appointmentId}/complete` | DOCTOR | Mark an attended appointment COMPLETED |
| POST | `/appointments/{appointmentId}/no-show` | DOCTOR | Mark a patient who did not attend at least five minutes after the scheduled start as NO_SHOW |
| POST | `/doctors/me/slots/{slotId}/cancel` | DOCTOR | Cancel own slot and process affected appointments |
| POST | `/doctor/slots/{slotId}/reactivate` | DOCTOR | Reactivate an eligible original slot cancelled by its doctor |

Appointment cancellation is rejected at or after the scheduled start time for both patients and doctors. No-show is a separate doctor action, permitted from five minutes after the scheduled start; the automated no-show evaluator remains a separate maintenance flow.

The blackout-date collection uses POST to create and DELETE by identifier to remove. No separate endpoint is proposed unless a distinct read/update operation is required by the final product contract.

## 5. Patient operations

| Method | Path | Access | Purpose |
|---|---|---|---|
| GET | `/patients/me` | PATIENT | View own profile |
| PUT | `/patients/me` | PATIENT | Update own profile |
| GET | `/patients/me/appointments` | PATIENT | List own appointments |
| GET | `/patients/me/appointments/{appointmentId}` | PATIENT | View own appointment details |
| POST | `/appointments` | PATIENT | Book an available slot |
| POST | `/appointments/{appointmentId}/cancel` | PATIENT | Cancel own appointment |
| POST | `/appointments/{appointmentId}/reschedule` | PATIENT | Start an idempotent Step Functions reschedule saga |
| GET | `/patients/me/appointments/{appointmentId}/reschedule-slots` | PATIENT | List future available slots for the same doctor and consultation type |
| GET | `/reschedule-operations/{operationId}` | PATIENT | View own reschedule saga status |

## 6. Waitlist operations

| Method | Path | Access | Purpose |
|---|---|---|---|
| POST | `/slots/{slotId}/waitlist` | PATIENT | Join the waitlist for a full future slot |
| DELETE | `/slots/{slotId}/waitlist` | PATIENT | Leave the waitlist for a slot |
| GET | `/patients/me/waitlists` | PATIENT | List own active waitlist entries and offers |
| POST | `/waitlist-offers/{offerId}/accept` | PATIENT | Accept own active offer and convert the hold into an appointment |
| POST | `/waitlist-offers/{offerId}/decline` | PATIENT | Decline own active offer and release its hold |

Each waitlist offer gives one patient an exclusive seat hold for the SSM-configured duration (default 15 minutes); multiple offers may be pending for a slot, up to its remaining capacity. Promotion is FIFO by `joined_at` and entry ID, and the worker offers all currently free seats it can fill. A patient cannot join a waitlist while the slot has publicly bookable capacity. The expiry sweeper performs the actual state/capacity transition; DynamoDB TTL is not used as the expiry trigger.

## 7. Health-camp operations

Health-camp persistence tables and consultation configuration exist in the database, but health-camp discovery and registration API routes are not implemented. No `/health-camps` API operation is currently available.

## 8. Role and ownership enforcement

- Public discovery endpoints do not expose private patient or doctor data.
- Patient endpoints require `PATIENT` and enforce patient ownership.
- Doctor endpoints require `DOCTOR` and enforce doctor ownership.
- Appointment cancellation/rescheduling requires the owning patient.
- Reschedule operation status is scoped by both operation ID and patient ID.
- Waitlist entries and offers are scoped by patient ownership; offer IDs cannot be used by another patient.
- Slot cancellation requires the owning doctor.
- Waitlist and health-camp registration endpoints require `PATIENT`.
- Authentication endpoints validate the relevant credential/session rather than accepting a role supplied by the caller.
- Wrong role or ownership/permission failure returns `403`; missing, invalid, expired, or revoked authentication returns `401`.

## 9. Common response and error expectations

Use consistent JSON response envelopes and structured error codes. Relevant outcomes include:
- `400` invalid request or validation failure.
- `401` missing/invalid/expired/revoked authentication.
- `403` authenticated caller lacks role or ownership permission.
- `404` resource not found or not visible to caller.
- `409` slot conflict, capacity exhausted, duplicate state transition, or idempotency-key payload conflict.
- `429` rate limit exceeded.
- `5xx` unexpected server/dependency failure.

Exact response schemas, pagination conventions, and rate limits should be specified before implementation of each endpoint.

## 10. Frozen appointment lifecycle and attendance outcomes

The only appointment status values are `CONFIRMED`, `COMPLETED`, `CANCELLED_BY_PATIENT`, `CANCELLED_BY_DOCTOR`, and `NO_SHOW`. No intermediate `PRESENT` or `CHECKED_IN` status is used. The doctor marks an attended consultation `COMPLETED`. If a patient has not arrived, the doctor may mark a still-`CONFIRMED` appointment `NO_SHOW` from five minutes after its scheduled start. If it remains `CONFIRMED`, the scheduled sweeper marks it `NO_SHOW` 30 minutes after slot end and alerts the doctor.
