# Milestone 7 — Observability, Web App, Hardening and Final Submission

This scope is taken from the supplied `Project-MediSlot-Apprentice` brief. M7 is not an invented extension: its official goal is that the system is observable, the web app is complete, the platform is production-ready, and the final submission is ready.

## Official M7 work breakdown

| Day | Required work |
|---|---|
| Monday | CloudWatch dashboard, all custom metrics and alarms |
| Tuesday | Complete doctor portal — all views and actions |
| Wednesday | Complete patient portal — booking flow, waitlists and refunds; mentor session |
| Thursday | IAM audit, CloudFormation drift detection, DR drill and cost review |
| Friday | Teardown and full redeploy from scratch; documentation finalised |
| Saturday–Sunday | Final merges, submission note and demo preparation |

## M7 deliverables from the brief

- `medislot-operations` CloudWatch dashboard with all required widgets.
- All custom business metrics publishing and visible.
- Six alarm categories deployed and delivering to SNS:
  1. DLQ depth above zero
  2. Any Step Functions compensation entry
  3. Conditional-check failure rate above threshold
  4. API 5xx rate
  5. RDS CPU above 70%
  6. Any Lambda error rate above threshold
- End-to-end X-Ray traces for a booking and a reschedule including compensation.
- Complete doctor portal: profile, consultation types, availability, blackouts, day/week schedule, patient list per slot, outcome marking and slot cancellation.
- Complete patient portal: profile, doctor search, slot browser, booking, upcoming/past appointments, active waitlists with pending offers and refund history.
- Landing page role selection, with route guards enforced in both directions.
- IAM audit: no wildcard actions; each role scoped to specific resource ARNs.
- All CloudFormation stacks report `IN_SYNC` under drift detection.
- RDS automated backups and DynamoDB point-in-time recovery enabled.
- DR restore drill performed and documented with measured restore time.
- AWS Budgets configured and cost-allocation tags applied to every resource.
- Written cost review.
- Full teardown and redeploy from scratch through the pipeline, with no manual resource creation.
- Final documentation: architecture diagram, data model, design notes, API documentation, runbook, test report, DR drill record and cost review.
- Final submission note in README with deployed web-app URL and API base URL.
- Every feature branch merged through an approved PR; no open PRs; pipeline green on `master` (the current repository uses `main`, so reconcile the default-branch naming with the actual GitHub repository before final submission).
- A prepared and rehearsed 30-minute walkthrough demo.

## Required CloudWatch dashboard widgets

- API Gateway: request count, 4xx rate, 5xx rate, p50 and p99 latency.
- Lambda: invocations, errors, p50 and p99 duration, throttles per function.
- DynamoDB: consumed capacity, throttled requests and conditional-check failures.
- SQS: visible messages per queue, DLQ depth and oldest-message age.
- Step Functions: executions started, failed and compensation-path entries.
- RDS: CPU, connections and free storage.
- Authentication: login successes, login failures and token-validation rejections.

## Custom business metrics named by the brief

`AppointmentsBooked`, `BookingsRejectedFull`, `BookingConflictRetries`, `ReschedulesSucceeded`, `ReschedulesCompensated`, `CancellationsByTier`, `RefundAmountTotal`, `WaitlistPromotions`, `OffersExpired`, `SlotUtilisationPercent`, `NoShowRate`, and `NotificationsDispatched`.

The M6 code currently publishes the four M6 metrics. The remaining metrics and the dashboard/alarm stack are M7 work unless the existing M1–M5 code already publishes them; verify each metric in CloudWatch rather than assuming it exists.

## Important documented design conflict to resolve

The progress record supplied alongside the ZIP says **“No X-Ray implementation.”** The official project brief explicitly requires end-to-end X-Ray traces in M7 (and also lists X-Ray in its service mapping). These statements conflict. Do not silently change the architecture: confirm with the mentor/project owner whether the progress-record decision was an intentional approved deviation or whether the official M7 X-Ray requirement must be followed.

## Suggested M7 execution order

1. Finish and verify M6 first. Do not start M7 dashboards against metrics that are not yet publishing reliably.
2. Audit the two dashboards against the complete doctor/patient portal checklists; close missing pages/actions.
3. Add the CloudWatch dashboard, custom metrics and six alarm categories through CloudFormation.
4. Complete the IAM least-privilege audit and verify resource scopes. `cloudwatch:PutMetricData` may require `Resource: "*"` because the API does not support resource-level scoping; document any such service limitation rather than broadening actions.
5. Enable/verify RDS backups and DynamoDB PITR; perform and record a restore drill.
6. Run CloudFormation drift detection on every stack and resolve drift through templates, not console edits.
7. Apply cost-allocation tags, configure AWS Budgets and write the cost review.
8. Prove full teardown/redeploy using the documented pipeline in a safe test environment. Never test teardown against the only copy of production/user data.
9. Finalise docs, README deployment URLs, test report and 30-minute demo.
10. Merge all branches via approved PRs and confirm the default branch pipeline is green.

## M6 → M7 handoff gate

M7 starts only after the M6 completion gate in `docs/M6-INTEGRATION-GUIDE.md` and `docs/M6-TEST-PLAN.md` passes. The supplied project brief's final submission date was Sunday 29 November 2026; the mentor review period begins Monday 30 November 2026. If continuing after that date, confirm the mentor's expected handling of post-freeze changes before altering the submitted branch.
