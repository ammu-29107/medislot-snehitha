#!/usr/bin/env bash
set -euo pipefail
PROJECT_NAME="${PROJECT_NAME:-medislot}"
ENVIRONMENT="${ENVIRONMENT:-dev}"
REGION="${AWS_REGION:-us-east-1}"
put() { aws ssm put-parameter --name "/${PROJECT_NAME}/${ENVIRONMENT}/$1" --type String --value "$2" --overwrite --region "$REGION" >/dev/null; }
put waitlist/hold_minutes 15
put waitlist/max_active_per_patient 5
put reschedule/cutoff_hours 6
put reschedule/max_attempts 2
put reminders/first_hours 24
put reminders/second_hours 2
put appointments/no_show_grace_minutes 30
echo "M6 business-rule parameters provisioned."
