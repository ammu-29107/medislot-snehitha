#!/usr/bin/env python3
"""Validate deployment configuration before CloudFormation changes are attempted."""

import ipaddress
import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CIDR_FIELDS = (
    "VpcCidr",
    "PublicSubnetCidr",
    "PrivateSubnetACidr",
    "PrivateSubnetBCidr",
)


def validate_config(config):
    errors = []
    required_strings = (
        "ProjectName",
        "Environment",
        "AWSRegion",
        "StackPrefix",
        "EC2KeyPairName",
    )
    for field in required_strings:
        value = config.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} must be a non-empty string")

    for field in ("ProjectName", "Environment", "StackPrefix"):
        value = config.get(field)
        if isinstance(value, str) and value and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]*", value
        ):
            errors.append(f"{field} may contain only letters, digits, and hyphens")

    region = config.get("AWSRegion")
    if isinstance(region, str) and region and not re.fullmatch(
        r"[a-z0-9]+(?:-[a-z0-9]+)+", region
    ):
        errors.append("AWSRegion must be an AWS region identifier")

    networks = {}
    for field in CIDR_FIELDS:
        try:
            networks[field] = ipaddress.ip_network(config[field], strict=True)
        except (KeyError, TypeError, ValueError):
            errors.append(f"{field} must be a valid network CIDR")

    vpc = networks.get("VpcCidr")
    if vpc:
        for field in CIDR_FIELDS[1:]:
            network = networks.get(field)
            if network and not network.subnet_of(vpc):
                errors.append(f"{field} must be contained in VpcCidr")
        for index, first_field in enumerate(CIDR_FIELDS[1:]):
            first = networks.get(first_field)
            if first is None:
                continue
            for second_field in CIDR_FIELDS[index + 2:]:
                second = networks.get(second_field)
                if second and first.overlaps(second):
                    errors.append(f"{first_field} must not overlap {second_field}")

    for field in ("BcryptWorkFactor", "SlotWindowDays"):
        value = config.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"{field} must be a positive integer")
    if isinstance(config.get("BcryptWorkFactor"), int) and not (
        4 <= config["BcryptWorkFactor"] <= 16
    ):
        errors.append("BcryptWorkFactor must be between 4 and 16")

    return errors


def main():
    try:
        config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Unable to read config.json: {exc}", file=sys.stderr)
        return 1
    if not isinstance(config, dict):
        print("config.json must contain a JSON object", file=sys.stderr)
        return 1

    errors = validate_config(config)
    if errors:
        print("Invalid config.json:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1

    print("config.json is valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
