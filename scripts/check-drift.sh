#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="${CONFIG_FILE:-config.json}"
if [[ ! -f "$CONFIG_FILE" ]]; then
  echo "Configuration file not found: $CONFIG_FILE" >&2
  exit 1
fi

REGION="${AWS_REGION:-$(jq -r '.AWSRegion // empty' "$CONFIG_FILE")}"
STACK_PREFIX="${STACK_PREFIX:-$(jq -r '.StackPrefix // empty' "$CONFIG_FILE")}"
if [[ -z "$REGION" || -z "$STACK_PREFIX" ]]; then
  echo "AWS_REGION and STACK_PREFIX must be set or present in $CONFIG_FILE." >&2
  exit 1
fi

STACKS=(
  "${STACK_PREFIX}-network"
  "${STACK_PREFIX}-data"
  "${STACK_PREFIX}-auth"
  "${STACK_PREFIX}-doctor"
  "${STACK_PREFIX}-patient"
  "${STACK_PREFIX}-dashboard"
  "${STACK_PREFIX}-appointments"
  "${STACK_PREFIX}-observability"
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
