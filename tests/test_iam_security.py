"""Static security checks for IAM policies declared in CloudFormation."""

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
CLOUDFORMATION_DIR = ROOT / "cloudformation"

NETWORK_ACTIONS = {
    "ec2:CreateNetworkInterface",
    "ec2:DescribeNetworkInterfaces",
    "ec2:DescribeSubnets",
    "ec2:DeleteNetworkInterface",
    "ec2:AssignPrivateIpAddresses",
    "ec2:UnassignPrivateIpAddresses",
}


def _statement_containing(lines: list[str], index: int) -> str:
    """Return the YAML IAM statement containing a Resource declaration."""
    start = index
    while start > 0:
        if re.match(r"^\s+- Effect:", lines[start]):
            break
        start -= 1

    end = index + 1
    while end < len(lines):
        if re.match(r"^\s+- (?:Effect|Sid):", lines[end]):
            break
        end += 1

    return "\n".join(lines[start:end])


def _audit_cloudformation_iam() -> tuple[list[str], list[str]]:
    """Return unapproved findings and documented AWS-required exceptions."""
    findings: list[str] = []
    exceptions: list[str] = []

    for path in sorted(CLOUDFORMATION_DIR.glob("*.yaml")):
        lines = path.read_text(encoding="utf-8").splitlines()

        for index, line in enumerate(lines):
            location = f"{path.relative_to(ROOT)}:{index + 1}"

            if re.search(r"^\s*Action:\s*(?:['\"])?\*(?:['\"])?\s*$", line):
                findings.append(f"{location}: wildcard Action")
            if re.search(r"^\s*Action:\s*\[.*\*.*\]", line):
                findings.append(f"{location}: wildcard Action in list")

            is_wildcard_resource = bool(
                re.search(r"^\s*Resource:\s*(?:['\"])?\*(?:['\"])?\s*$", line)
            )
            is_wildcard_resource_list = bool(
                re.search(r"^\s*Resource:\s*\[.*\*.*\]", line)
            )
            if is_wildcard_resource_list:
                findings.append(f"{location}: wildcard Resource in list")
                continue
            if not is_wildcard_resource:
                continue

            statement = _statement_containing(lines, index)

            # PutMetricData does not support resource-level ARN scoping.
            # Require an explicit CloudWatch namespace condition.
            if (
                "cloudwatch:PutMetricData" in statement
                and re.search(r"cloudwatch:namespace:\s*['\"]?MediSlot", statement)
            ):
                exceptions.append(
                    f"{location}: PutMetricData restricted to MediSlot namespace"
                )
                continue

            actions = set(re.findall(r"\bec2:[A-Za-z0-9]+", statement))
            if (
                path.name == "auth.yaml"
                and "Sid: ManageLambdaNetworkInterfaces" in statement
                and actions == NETWORK_ACTIONS
            ):
                exceptions.append(
                    f"{location}: Lambda VPC network-interface permissions"
                )
                continue

            findings.append(f"{location}: unapproved wildcard Resource")

    return findings, exceptions


def test_cloudformation_iam_has_no_unapproved_wildcards():
    findings, exceptions = _audit_cloudformation_iam()
    assert not findings, (
        "Unapproved IAM wildcard findings:\n" + "\n".join(findings)
    )


def test_documented_aws_required_wildcard_exceptions_remain_scoped():
    findings, exceptions = _audit_cloudformation_iam()
    assert not findings, "IAM audit found unapproved wildcards."
    assert any("PutMetricData restricted to MediSlot namespace" in item for item in exceptions), (
        "Expected the namespace-scoped CloudWatch PutMetricData exception."
    )
    assert any("Lambda VPC network-interface permissions" in item for item in exceptions), (
        "Expected the documented Lambda VPC networking exception."
    )
