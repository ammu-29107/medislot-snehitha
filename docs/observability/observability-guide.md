# MediSlot M7 observability guide

## Environment-scoped names

The CloudWatch dashboard is named `${ProjectName}-${Environment}-operations` (for example, `medislot-dev-operations`). The alarm SNS topic is `${ProjectName}-${Environment}-operations-alerts`. The CloudFormation stack is `${StackPrefix}-observability`. Set `Environment` to `dev`, `test`, or `prod` at deployment time; do not share alarm topics or dashboards across environments.

## Alert subscription

The observability stack always creates the SNS topic and routes CloudWatch alarm state changes and RDS health events to it. To receive email, set the GitHub Actions repository secret `EMAIL` to the operator/on-call email address before running the deployment workflow. The workflow passes it as `AlarmEmail`. AWS SNS sends a subscription confirmation to that address; the recipient must confirm it. Until confirmation, the topic exists but email delivery is not active. Do not commit an email address or credentials to source control.

The SNS topic ARN is exported as `OperationsAlarmTopicArn` from the observability stack. CloudWatch alarms publish both ALARM and OK transitions, so operators receive recovery notifications as well as incident notifications.

## Coverage in this template

- All 18 Lambda functions declared in the auth, doctor, patient and appointments stacks: Invocations, Errors, Throttles, Duration p50/p90 and concurrency/event-age series where AWS publishes them. Each Lambda has an error, throttle and p90-duration alarm. Duration alarm thresholds are 80% of the configured Lambda timeout; the alarm requires two consecutive five-minute periods.
- The single shared API Gateway HTTP API: request count, 4xx/5xx counts, Latency and IntegrationLatency with average/p50/p90 views; alarms cover 5xx, unusually high 4xx volume, p90 latency (>2,000 ms) and p90 integration latency (>1,500 ms).
- EventBridge rules: failed invocations and events sent to DLQs. EventBridge Scheduler: attempts, target errors/throttles, dropped invocations and DLQ delivery failures.
- All four SQS queues declared by the appointments stack (the notification queue plus three DLQs): notification queue backlog/age and visible-message alarms for the notification, waitlist-promotion and scheduler DLQs.
- SES configuration-set event metrics: sends, deliveries, rejects, delivery delays, rendering failures, bounces and complaints. Bounce and complaint alarms notify operators.
- Both SNS application-notification topics: published, delivered and failed notification metrics; delivery-failure alarms.
- All five DynamoDB tables: consumed read/write capacity, read/write throttles, operation-level system errors and successful-request latency percentiles. Read/write throttle and system-error alarms are configured per table/operation.
- RDS: CPU, free storage, freeable memory and connections/latency dashboard metrics; alarms cover CPU, storage and memory. RDS availability/failure/failover/recovery events are forwarded to the operations SNS topic by EventBridge. Account-specific AWS Health events for the region are also forwarded to the same topic.
- Step Functions reschedule saga: started/succeeded/failed/timed-out/aborted executions and failure/timeout alarms.
- EC2 dashboard host: CPU, network and instance/system status checks, with status-check and CPU alarms.
- MediSlot custom business counters: NotificationsDispatched, OffersExpired, WaitlistPromotions, PastSlotWaitlistEntriesExpired, PastSlotWaitlistHoldsReleased, RescheduleRecoveryManualReview, ReschedulesSucceeded and ReschedulesCompensated.

## Important interpretation and limitations

CloudWatch service metrics appear only after the corresponding service emits datapoints. A quiet development environment can therefore show no datapoints; this is not evidence of failure. Percentiles require enough samples to be statistically useful. The alarm thresholds are conservative initial operating thresholds and should be tuned using observed baseline traffic before production.

This is service-level monitoring, not a synthetic end-to-end transaction probe. RDS events and RDS CloudWatch metrics provide database health signals; DynamoDB throttle/system-error/latency metrics provide table health signals. To prove application-level reachability, run a separate authenticated health/synthetic check that performs a safe read through the application's real data path.


No AWS deployment, stack drift operation, test email, or live service modification is performed by preparing this source ZIP. The workflow deploys the observability stack only when run under the configured GitHub OIDC role.

## Manual CloudFormation drift check

The repository keeps the AWS-dependent drift check at `scripts/check-drift.sh`. Run it from a Bash shell with AWS CLI credentials configured for the target account:

```bash
AWS_REGION=us-east-1 bash scripts/check-drift.sh
```

This command calls CloudFormation drift detection for the listed environment stacks. It is intentionally not part of the normal pytest suite because it contacts live AWS resources and requires AWS permissions. Review each stack's reported drift status and investigate any `DRIFTED` result before a release.
