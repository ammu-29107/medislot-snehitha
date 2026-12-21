import copy
import json
from pathlib import Path

from scripts.validate_config import validate_config


ROOT = Path(__file__).resolve().parents[1]


def valid_config():
    return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


def test_current_deployment_config_is_valid():
    assert validate_config(valid_config()) == []


def test_invalid_cidr_and_overlapping_subnets_are_reported():
    config = valid_config()
    config["PublicSubnetCidr"] = "10.0.11.0/24"

    errors = validate_config(config)

    assert any("must not overlap PrivateSubnetACidr" in error for error in errors)


def test_missing_required_values_and_nonpositive_settings_are_reported():
    config = valid_config()
    config["AWSRegion"] = ""
    config["SlotWindowDays"] = 0

    errors = validate_config(config)

    assert any("AWSRegion must be a non-empty string" in error for error in errors)
    assert any("SlotWindowDays must be a positive integer" in error for error in errors)


def test_bcrypt_work_factor_is_bounded():
    config = copy.deepcopy(valid_config())
    config["BcryptWorkFactor"] = 20

    assert "BcryptWorkFactor must be between 4 and 16" in validate_config(config)
