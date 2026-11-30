# MediSlot M6 integration guide

This update is an overlay for the existing `feature/milestone-6` working tree. It preserves the M1–M5 implementation and the MySQL-authoritative inventory/outbox architecture.

## Included M6 functionality

- Durable reschedule operations and Step Functions saga worker.
- Recovery sweep for operations that have moved the appointment but have not released the original slot.
- Waitlist join/leave/list, FIFO offer promotion, exclusive hold, accept/decline and expiry.
- EventBridge → SQS → M6 processor → SNS notification path for the eight Frozen Rule Set notification cases: booking, reschedule, patient cancellation, doctor cancellation, waitlist offer issued, waitlist offer expired, 24-hour reminder and 2-hour reminder.
- Deterministic 24-hour and 2-hour reminder events through the outbox.
- 30-minute no-show sweeper and CloudWatch custom metrics.
- Patient dashboard waitlist and reschedule operation status pages; selectable eligible reschedule slots.

## Safe integration on Windows PowerShell

1. Back up your current repository and ensure your M6 work is committed or stashed.
2. Extract this update ZIP into the repository root and allow files to overwrite when prompted. Do not replace or delete `.git`.
3. Run the commands below from the repository root.

```powershell
git status --short
py -m compileall -q src dashboard tests
git diff --check
py -m pytest -q
```

The test command requires packages from the repository requirements files. Install them in your existing project virtual environment first:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r srcppointmentspi
equirements.txt
py -m pip install -r srcppointments
eschedule_worker
equirements.txt
py -m pip install -r srcppointments\m6_processor
equirements.txt
py -m pip install -r dashboard
equirements.txt
py -m pip install pytest
```

## Provision M6 business rules

```powershell
.\scripts\m6-provision-parameters.ps1 -ProjectName medislot -Environment dev -Region us-east-1
```

Confirm the parameter values in Systems Manager Parameter Store before deploying. Defaults are 15-minute offer hold, 5 active waitlists per patient, 2 reschedules, 6-hour cutoff, 24/2-hour reminders and 30-minute no-show grace.

## Validate CloudFormation and package/deploy

```powershell
cfn-lint cloudformation
etwork.yaml cloudformation\data.yaml cloudformationuth.yaml cloudformation\doctor.yaml cloudformation\patient.yaml cloudformation\dashboard.yaml cloudformationppointments.yaml
```

Push the M6 feature branch only after local validation. The existing workflow deploys on feature branch pushes; verify the AWS account, region and target stack parameters before pushing. Do not run `aws cloudformation delete-stack` or replace the data stack.

## Database migration

The existing deployment workflow runs `src/database/schema_apply.py`. The migration is idempotent. Before deployment, take an RDS snapshot and verify the database endpoint and schema. The migration adds the `reason` column when absent, adds `appointment_id` to waitlist offers when absent, and extends waitlist entry status with `DECLINED`.

## Post-deployment verification checklist

- Confirm all CloudFormation stacks reach `CREATE_COMPLETE`/`UPDATE_COMPLETE`.
- Confirm the API Gateway routes for rescheduling, operation status, waitlist and reschedule-slot discovery exist.
- Confirm the Step Functions state machine and recovery schedule exist.
- Confirm the notification SQS queue, DLQ, SNS topics, dispatch DynamoDB table and schedules exist.
- In a non-production test account/data set, test: two concurrent attempts for one target seat; appointment-update failure compensation; original-slot release failure recovery; FIFO waitlist promotion; only one active offer; normal booking blocked during a hold; accept, decline and expiry; 24-hour/2-hour reminder event creation; no-show after slot end + 30 minutes.
- Inspect EventBridge metrics, SQS queue depth/DLQ, Lambda logs and MediSlot CloudWatch custom metrics.

## Important delivery semantics

The DynamoDB dispatch log prevents ordinary repeated dispatches and reclaims abandoned `SENDING` claims after their lease expires. The SNS publish and DynamoDB `SENT` update are two separate services, so a process crash after SNS accepts a publish but before the dispatch record becomes `SENT` can still result in a duplicate publish on retry. The implementation is therefore at-least-once across that failure window; do not claim mathematically exactly-once external SNS delivery. This is consistent with the event catalogue's at-least-once consumer model and should be stated in the concurrency design note.

SNS topic publishing is asynchronous. A topic only reaches an endpoint after a subscription exists and is confirmed. The stack creates topics but does not invent patient/doctor email addresses or automatically subscribe private addresses. Real email/SMS delivery is explicitly out of scope in the official brief; configure only approved test subscriptions and verify the published SNS messages.

## Completion gate for Milestone 7

Do not mark M6 complete solely because deployment succeeded. Complete all mandatory scenario tests, confirm no stuck `RECOVERY_REQUIRED` operations, no expired holds remaining, no unexpected SQS DLQ messages, and verify that appointment/slot counters match in MySQL and the inventory projection has caught up. Then merge M6 and create the Milestone 7 branch from the M6 merge commit.
