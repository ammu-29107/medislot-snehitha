
"""Contract tests for the environment-scoped M7 operations monitoring stack."""
from __future__ import annotations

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

        blocks = re.findall(
            r"(?ms)^  \w+:\n    Type: AWS::Lambda::Function\n(.*?)(?=^  \w+:\n    Type:|\Z)",
            source,
        )

        for block in blocks:
            match = re.search(
                r"FunctionName: !Sub '\$\{ProjectName\}-\$\{Environment\}-(.*?)'",
                block,
            )
            if match:
                names.append(match.group(1))

    return names


def alarm_blocks() -> list[str]:
    observability = read("cloudformation/observability.yaml")

    blocks = re.split(
        r"(?=^  [A-Za-z0-9]+:\n    Type: AWS::CloudWatch::Alarm)",
        observability,
        flags=re.MULTILINE,
    )

    return [
        block
        for block in blocks
        if "Type: AWS::CloudWatch::Alarm" in block
    ]


def test_critical_lambdas_have_error_alarms():
    observability = read("cloudformation/observability.yaml")

    critical_lambdas = (
        "appointments",
        "outbox-publisher",
        "inventory-projector",
        "reschedule-worker",
        "appointment-maintenance",
        "slot-materialiser",
        "patient-portal",
    )

    for function_name in critical_lambdas:
        logical = "".join(
            part.title() for part in function_name.split("-")
        )

        assert f"Alarm{logical}Errors:" in observability
        assert (
            f"${{ProjectName}}-${{Environment}}-{function_name}"
            in observability
        )


def test_all_declared_lambdas_are_covered_by_monitoring_resources():
    observability = read("cloudformation/observability.yaml")

    names = lambda_names()
    assert len(names) == 19

    for function_name in names:
        assert (
            f"${{ProjectName}}-${{Environment}}-{function_name}"
            in observability
        )

    assert "DashboardWidgetCount:\n    Value: 9" in observability


def test_all_cloudwatch_alarms_publish_alarm_and_recovery_to_sns():
    blocks = alarm_blocks()

    assert len(blocks) == 32

    for block in blocks:
        assert "AlarmActions: [!Ref OperationsAlarmTopic]" in block
        assert "OKActions: [!Ref OperationsAlarmTopic]" in block
        assert "Period:" in block
        assert "EvaluationPeriods:" in block
        assert "Threshold:" in block
        assert "ComparisonOperator:" in block


def test_alarm_count_output_matches_declared_alarms():
    observability = read("cloudformation/observability.yaml")

    assert len(alarm_blocks()) == 32
    assert re.search(
        r"AlarmCount:\s*\n\s+Description:.*?\n\s+Value: 32",
        observability,
        flags=re.DOTALL,
    )


def test_dashboard_name_is_environment_scoped():
    observability = read("cloudformation/observability.yaml")

    assert (
        "DashboardName: !Sub "
        "'${ProjectName}-${Environment}-operations'"
    ) in observability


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
