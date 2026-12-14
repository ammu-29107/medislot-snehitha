#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-us-east-1}"
STACKS=(
  medislot-dev-network
  medislot-dev-data
  medislot-dev-auth
  medislot-dev-doctor
  medislot-dev-patient
  medislot-dev-dashboard
  medislot-dev-appointments
  medislot-dev-observability
)

for stack in "${STACKS[@]}"; do
  echo "=== $stack ==="
  if ! aws cloudformation describe-stacks --stack-name "$stack" --region "$REGION" >/dev/null 2>&1; then
    echo "MISSING: stack does not exist"
    continue
  fi
  drift_id="$(aws cloudformation detect-stack-drift --stack-name "$stack" --region "$REGION" --query StackDriftDetectionId --output text)"
  aws cloudformation wait stack-drift-detection-complete --stack-drift-detection-id "$drift_id" --region "$REGION"
  aws cloudformation describe-stack-drift-detection-status --stack-drift-detection-id "$drift_id" --region "$REGION" \
    --query '{Stack:StackId,Status:DetectionStatus,Drift:StackDriftStatus,Checked:Timestamp}' --output table
done
