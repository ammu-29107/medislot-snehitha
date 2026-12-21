"""Contract checks for distinct doctor actions on booked and unbooked slots."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_block_action_is_restricted_to_unbooked_slots():
    api = read("src/appointments/api/app.py")
    assert 'final_status="BLOCKED"' in api
    assert 'if final_status == "BLOCKED" and appointments:' in api
    assert "Only an unbooked slot can be blocked." in api
    assert '"BLACKOUT" if final_status == "BLOCKED"' in api
    assert 'closure_reason="DOCTOR_BLOCKED"' in api
    assert 'closure_reason=None,' in api
    assert 'if closure_reason is None:' in api



def test_day_view_exposes_separate_block_and_cancel_conditions():
    day_view = read("src/doctor/day_view/app.py")
    assert 'slot["can_cancel"]' in day_view
    assert 'slot["can_block"]' in day_view
    assert 'int(slot.get("active_hold_count") or 0) == 0' in day_view


def test_doctor_schedule_shows_separate_actions():
    template = read("dashboard/templates/schedule.html")
    assert "Cancel booked slot" in template
    assert "Block slot" in template
    assert "doctor_block_slot" in template


def test_dashboard_has_nine_widgets_and_keeps_32_alarms():
    import json
    import re
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    def cfn_tag(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return loader.construct_scalar(node)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node)
        return loader.construct_mapping(node)

    Loader.add_multi_constructor("!", cfn_tag)
    template = yaml.load(read("cloudformation/observability.yaml"), Loader=Loader)
    body = template["Resources"]["OperationsDashboard"]["Properties"]["DashboardBody"]
    dashboard = json.loads(body)
    alarms = [
        item for item in template["Resources"].values()
        if isinstance(item, dict) and item.get("Type") == "AWS::CloudWatch::Alarm"
    ]
    assert len(dashboard["widgets"]) == 9
    assert len(alarms) == 32
    assert template["Outputs"]["DashboardWidgetCount"]["Value"] == 9
