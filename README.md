# MediSlot

MediSlot is an AWS-based doctor appointment scheduling application with patient and doctor Flask dashboards, Python Lambda APIs, RDS MySQL, DynamoDB operational projections, API Gateway HTTP API, CloudFormation and GitHub Actions.

## Architecture rules

- RDS MySQL is authoritative for doctors, patients, slots, appointments, waitlists and business transactions.
- DynamoDB stores sessions, idempotency records, notification dispatch records and the slot inventory projection; it is not the authoritative appointment database.
- Appointment and slot changes use MySQL transactions and the transactional outbox. The inventory projector updates DynamoDB asynchronously.
- Scheduling uses IST (`Asia/Kolkata`).
- Infrastructure is managed through CloudFormation. Private Lambda workloads use VPC endpoints; this project does not use a NAT Gateway.
- Existing M1–M5 behavior must remain intact when adding M6 features.


## Appointment Lambda boundaries

- `appointments`: authenticated HTTP API operations.
- `reschedule-worker`: Step Functions saga steps, compensation and recovery.
- `appointment-maintenance`: waitlist promotion, offer expiry and no-show evaluation.
- `appointment-notifications`: SQS notification delivery, customized SES email, dashboard notifications, dispatch deduplication and reminder generation.
- `outbox-publisher`: MySQL transactional outbox to EventBridge.
- `inventory-projector`: MySQL inventory outbox to the DynamoDB slot projection.

These are business-capability boundaries. Milestone numbers are not used as runtime Lambda names.

## Milestones

- M1–M4: foundation, database, doctor/patient workflows and authentication.
- M5: appointment lifecycle, refunds, slot inventory projection and dashboards (merged baseline `93ac6cf`).
- M6: reschedule saga, FIFO waitlist and exclusive holds, asynchronous notifications, reminders, no-show sweeper and required metrics/tests.


## SES sender identity and transactional notifications

- Set the GitHub repository variable `EMAIL` to the intended sender address (currently `medislot.notifications@gmail.com`).
- The appointments CloudFormation stack creates an `AWS::SES::EmailIdentity` for that address in the stack region (`us-east-1` in this deployment).
- After the stack creates the identity, open the SES verification email delivered to that mailbox and click the verification link. CloudFormation cannot complete that mailbox-owner action.
- The GitHub OIDC deployment role must be allowed to manage SES email identities (at minimum the SES identity create/read/delete operations required by CloudFormation) in the deployment region.
- If the exact email identity already exists outside CloudFormation in the same AWS account and region, import it into the stack or resolve that ownership before deploying; do not attempt to create a duplicate resource.
- Important deliverability note: a `@gmail.com` address is not a domain you control. SES may allow email-address identity verification, but using a Gmail-owned From domain with a third-party sending service can fail DMARC alignment or be filtered. A sender on a domain you own, with SES DKIM configured, is the recommended production setup.
- Waitlist join confirmation is emitted through the transactional outbox only when a new waitlist entry is created; repeated join requests for an existing entry do not send duplicate confirmation emails.

## Local validation

Use Python 3.12 and install each component's `requirements.txt` before running:

```powershell
py -m compileall -q src dashboard tests
py -m pytest -q
git diff --check
```
## M7 Operations Monitoring

See [M7 observability guide](docs/observability/observability-guide.md) for dashboard naming, service coverage, alarm rationale, SNS email subscription setup, thresholds, and monitoring limitations. The environment-scoped CloudWatch dashboard is named `medislot-<environment>-operations` (for example, `medislot-dev-operations`).
