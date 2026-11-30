# MediSlot

MediSlot is an AWS-based doctor appointment scheduling application with patient and doctor Flask dashboards, Python Lambda APIs, RDS MySQL, DynamoDB operational projections, API Gateway HTTP API, CloudFormation and GitHub Actions.

## Architecture rules

- RDS MySQL is authoritative for doctors, patients, slots, appointments, waitlists and business transactions.
- DynamoDB stores sessions, idempotency records, notification dispatch records and the slot inventory projection; it is not the authoritative appointment database.
- Appointment and slot changes use MySQL transactions and the transactional outbox. The inventory projector updates DynamoDB asynchronously.
- Scheduling uses IST (`Asia/Kolkata`).
- Infrastructure is managed through CloudFormation. Private Lambda workloads use VPC endpoints; this project does not use a NAT Gateway.
- Existing M1–M5 behavior must remain intact when adding M6 features.

## Milestones

- M1–M4: foundation, database, doctor/patient workflows and authentication.
- M5: appointment lifecycle, refunds, slot inventory projection and dashboards (merged baseline `93ac6cf`).
- M6: reschedule saga, FIFO waitlist and exclusive holds, asynchronous notifications, reminders, no-show sweeper and required metrics/tests.

## Local validation

Use Python 3.12 and install each component's `requirements.txt` before running:

```powershell
py -m compileall -q src dashboard tests
py -m pytest -q
git diff --check
```

## M6 deployment and verification

Read [`docs/M6-INTEGRATION-GUIDE.md`](docs/M6-INTEGRATION-GUIDE.md) before deployment. It covers SSM business-rule parameters, the idempotent database migration, CloudFormation deployment, endpoint requirements, and the M6 end-to-end verification gate.

The official Milestone 7 requirements were not included in the supplied project record. See [`docs/M7-READINESS.md`](docs/M7-READINESS.md); do not invent M7 scope before its acceptance criteria are supplied.
