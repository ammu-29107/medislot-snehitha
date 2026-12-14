"""Contract tests for the environment-scoped M7 operations monitoring stack."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def lambda_names() -> list[str]:
    names: list[str] = []
    for relative in (
        "cloudformation/appointments.yaml",
        "cloudformation/auth.yaml",
        "cloudformation/doctor.yaml",
        "cloudformation/patient.yaml",
    ):
        source = read(relative)
        for block in re.findall(
            r"(?ms)^  \w+:\n    Type: AWS::Lambda::Function\n(.*?)(?=^  \w+:\n    Type:|\Z)",
            source,
        ):
            match = re.search(
                r"FunctionName: !Sub '\$\{ProjectName\}-\$\{Environment\}-(.*?)'",
                block,
            )
            if match:
                names.append(match.group(1))
    return names


def test_every_declared_lambda_has_error_throttle_and_duration_alarms():
    observability = read("cloudformation/observability.yaml")
    assert len(lambda_names()) == 18
    for function_name in lambda_names():
        logical = "".join(part.title() for part in function_name.split("-"))
        assert f"Alarm{logical}Errors:" in observability
        assert f"Alarm{logical}Throttles:" in observability
        assert f"Alarm{logical}DurationP90:" in observability
        assert f"${{ProjectName}}-${{Environment}}-{function_name}" in observability


def test_all_cloudwatch_alarms_publish_alarm_and_recovery_to_sns():
    observability = read("cloudformation/observability.yaml")
    alarm_blocks = re.split(
        r"(?=^  [A-Za-z0-9]+:\n    Type: AWS::CloudWatch::Alarm)",
        observability,
        flags=re.MULTILINE,
    )
    alarm_blocks = [b for b in alarm_blocks if "Type: AWS::CloudWatch::Alarm" in b]
    assert len(alarm_blocks) == 120
    for block in alarm_blocks:
        assert "AlarmActions: [!Ref OperationsAlarmTopic]" in block
        assert "OKActions: [!Ref OperationsAlarmTopic]" in block
        assert "Period:" in block
        assert "EvaluationPeriods:" in block
        assert "Threshold:" in block
        assert "ComparisonOperator:" in block


def test_dashboard_name_is_environment_scoped_and_covers_all_lambdas():
    observability = read("cloudformation/observability.yaml")
    assert "DashboardName: !Sub '${ProjectName}-${Environment}-operations'" in observability
    for function_name in lambda_names():
        assert f"${{ProjectName}}-${{Environment}}-{function_name}" in observability
    assert "DashboardWidgetCount:\n    Value: 23" in observability


def test_service_monitoring_and_sns_email_subscription_are_present():
    observability = read("cloudformation/observability.yaml")
    for token in (
        "AWS/ApiGateway",
        "AWS/Events",
        "AWS/SQS",
        "AWS/SES",
        "AWS/RDS",
        "AWS/DynamoDB",
        "AWS/States",
        "AWS/SNS",
        "AWS/EC2",
        "MediSlot",
        "AWS::SNS::Subscription",
        "OperationsAlarmEmailSubscription",
        "AwsHealthEventsRule",
        "RdsHealthEventsRule",
    ):
        assert token in observability
    workflow = read(".github/workflows/deploy.yaml")
    assert "EMAIL" in workflow
