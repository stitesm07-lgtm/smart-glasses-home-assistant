"""Room-first HUD scope and fixed-payload regressions."""
import pytest
from custom_components.smart_glasses.views import (
    _glass_home_power_data,
    _glass_home_preset_data,
    _service_call_allowed,
)

pytestmark = pytest.mark.enable_socket

CARDS = [
    {"id": "c0", "name": "Living Room", "items": []},
    {"id": "c1", "name": "Master Bedroom", "items": []},
    {"id": "c2", "name": "Kitchen", "items": []},
]


def test_room_power_requires_matching_configured_room():
    assert _glass_home_power_data(CARDS, "script.stitchell_hold_living_room", {}) == {}
    assert _glass_home_power_data(CARDS, "script.stitchell_hold_dining_room", {}) is None
    assert _service_call_allowed(CARDS, "script", "turn_on", "script.stitchell_hold_living_room")
    assert not _service_call_allowed(CARDS, "script", "turn_on", "script.stitchell_hold_dining_room")


def test_only_server_selected_fixture_list_passes():
    target = "script.stitchell_hold_room_lights"
    assert _glass_home_power_data(CARDS, target, {"room": "master"}) == {
        "variables": {"lights": ["light.master_1", "light.master_2"]}
    }
    assert _glass_home_power_data(CARDS, target, {"room": "outdoor"}) is None
    assert _glass_home_power_data(CARDS, target, {"room": "master", "lights": ["light.other"]}) is None
    assert _glass_home_power_data(CARDS, target, {}) is None


def test_presets_use_fixed_room_and_preset_values():
    target = "script.stitchell_apply_room_preset"
    assert _glass_home_preset_data(CARDS, target, {"room": "living", "preset": "bright"}) == {
        "variables": {"room_requested": "living_room", "preset_requested": "bright"}
    }
    assert _glass_home_preset_data(CARDS, target, {"room": "living", "preset": "dinner"}) is None
    assert _glass_home_preset_data(CARDS, target, {"room": "outdoor", "preset": "bright"}) is None
    assert _glass_home_preset_data(CARDS, target, {"room": "kitchen", "preset": "bright", "variables": {}}) is None


def test_auto_only_for_supported_configured_rooms():
    target = "script.stitchell_resume_room_automatic"
    assert _glass_home_preset_data(CARDS, target, {"room": "kitchen"}) == {"variables": {"room": "kitchen"}}
    assert _glass_home_preset_data(CARDS, target, {"room": "master"}) is None


def test_tv_commands_limited_by_configured_room():
    assert _service_call_allowed(CARDS, "script", "turn_on", "script.stitchell_master_tv_return_to_streaming")
    assert not _service_call_allowed([], "script", "turn_on", "script.stitchell_master_tv_return_to_streaming")
    assert _service_call_allowed(CARDS, "automation", "trigger", "automation.stitchell_morning_news_paramount")
    assert not _service_call_allowed([], "automation", "trigger", "automation.stitchell_morning_news_paramount")
