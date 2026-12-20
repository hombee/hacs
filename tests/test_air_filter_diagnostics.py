"""Replayed contact observations, service counters and optional test limits."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import voluptuous as vol

from custom_components.hombee.const import FAN_AUTO
from custom_components.hombee.intelligence.api import _patch
from custom_components.hombee.intelligence.filter_condition import FilterCondition
from custom_components.hombee.intelligence.filter_flow import Flow, filter_stream, paths
from custom_components.hombee.intelligence.filter_scan import FilterScan, eligible
from custom_components.hombee.intelligence.filter_switch import (
    Point,
    SwitchTrack,
    switch_evidence,
)
from custom_components.hombee.intelligence.filters import POINTS, observe_filter
from custom_components.hombee.intelligence.installation import STRUCTURED
from custom_components.hombee.intelligence.maintenance import _restore

KEY = "hepa_filter_1"
RATED = Flow(500, "rating")
CONFIG = {
    "stream": "supply",
    "switch_pa": 100,
    "reference_flow_m3h": 550,
    "clean_pa": 50,
    "final_pa": 150,
    "replaced_on": "2025-01-01",
}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pressure_exponent", 2.01),
        ("switch_pa", 0),
        ("stream", "all"),
        ("service_volume_m3", -10),
    ],
)
def test_filter_settings(field, value):
    schema = STRUCTURED["filters"]
    assert schema({KEY: CONFIG})[KEY] == CONFIG
    with pytest.raises(vol.Invalid):
        schema({KEY: {field: value}})


def test_separate_air_paths_and_explicit_meter_loss():
    raw = {
        "supply_fan_request": 500,
        "return_fan_request": 500,
        "en_mix_damp": 1,
        "mix_damper_request": 10,
    }
    options = {"nominal_air_flow_m3h": 3600, "rated_wet_flow_m3h": 600}
    flows = {"supply": 0, "return": None}
    result = paths(raw, options, flows)
    assert result["supply"] == Flow(1800, "rating")
    assert result["exhaust"] == Flow(300, "rating")
    assert result["fresh"] == Flow(180, "mix")
    assert result["recirculation"] == Flow(1620, "difference")
    assert all(v.measured is None for v in result.values())
    assert filter_stream(KEY, {}, options) == "unassigned"
    assert filter_stream(KEY, CONFIG, options) == "supply"
    assert (
        filter_stream("supply_filter_1", {"reference_flow_m3h": 600}, options)
        == "fresh"
    )
    assert filter_stream("return_filter_2", {}, options) == "recirculation"
    options["supply_fan_curve"] = [[0, 0], [50, 1250], [100, 3600]]
    assert paths(raw, options, flows)["supply"] == Flow(1250, "curve")
    options["supply_flow_entity"] = "sensor.flow"
    assert paths(raw, options, flows)["supply"].measured == 0
    flows["supply"] = None
    assert paths(raw, options, flows)["supply"] == Flow()


def test_stability_hysteresis_and_bounds():
    track = SwitchTrack()
    history = {}
    for t in (0, 10, 20, 30):
        pair = track.observe(t, t, 500, False)
    assert switch_evidence(history, CONFIG, 1, pair) == {"clear_flow_m3h": 500}
    for t in (40, 50, 60, 70):
        pair = track.observe(t, t, 550, True)
    result = switch_evidence(history, CONFIG, 1, pair)
    assert (result["resistance_low_pa"], result["resistance_high_pa"]) == (100, 121)
    assert (result["loading_low_pct"], result["loading_high_pct"]) == (50, 71)
    assert result["trip_shift_pct"] == 0
    assert "loading_pct" not in result
    for t in (80, 90, 100, 110):
        pair = track.observe(t, t, 400, False)
    result = switch_evidence(history, CONFIG, 1, pair)
    assert (result["release_low_m3h"], result["trip_low_m3h"]) == (400, 500)
    assert result["clear_flow_m3h"] == 500
    assert switch_evidence(history, CONFIG, 8, None) == {}


def test_drop_cached_transient_or_disconnected_samples():
    track = SwitchTrack()
    for t in (0, 10, 20, 30, 40):
        assert track.observe(t, min(20, t), 500, False) is None
    assert track.observe(50, 50, 500, True) is None
    assert track.observe(60, 60, 500, False) is None
    assert track.observe(70, 70, 500, False)[0] is None
    for t in (110, 120, 130, 140):
        pair = track.observe(t, t, 550, True)
    assert pair[0] is None
    for value in (None, 0, float("nan")):
        assert track.observe(150, 150, value, False) is None
    assert track.observe(160, 160, 550, None) is None


def test_only_calibrated_repeated_rising_edges_give_trends():
    history = {}
    pair = (Point(1, 300, False), Point(2, 600, True))
    assert "estimated_pressure_pa" not in switch_evidence(history, CONFIG, 1, pair)
    assert "resistance_high_pa" not in switch_evidence({}, {}, 1, pair)
    for day in range(2, 10):
        flow = 550 * (100 / (70 + day * 5)) ** 0.5
        pair = (Point(1, flow - 10, False), Point(2, flow + 10, True))
        result = switch_evidence(history, CONFIG, day, pair)
        if day < 8:
            assert "switch_forecast_days" not in result
    assert result["switch_trend_pa_day"] == 5
    assert 7 <= result["switch_forecast_days"] <= 8
    assert result["trip_shift_pct"] > 0
    assert "switch_forecast_days" not in switch_evidence(history, CONFIG, 11, None)


class Replay:
    def __init__(self):
        self.condition = FilterCondition()
        self.previous = {}
        self.history = {}

    def sample(
        self,
        t,
        flow=RATED,
        on=0,
        *,
        config=CONFIG,
        running=True,
        safe=True,
        pressure=None,
    ):
        point = POINTS[KEY]
        panel = {point.enabled_by: 1, point.variable: on}
        row = observe_filter(
            KEY,
            config,
            self.history,
            self.previous,
            raw={"fans_running": int(running), "alarm_hepa_filtr1": 0},
            panel=panel,
            pressure=pressure,
            flow=flow.measured,
            today=date(2026, 1, 1),
            elapsed=10,
        )
        self.condition.observe(
            row,
            self.previous,
            self.history,
            config,
            stream="supply",
            flow=flow,
            basis=[],
            now=t,
            stamp=t,
            elapsed=10,
            day=10,
            safe=safe,
            stopped=not running,
        )
        self.previous = row
        return row


def test_exposure_missing_switch_real_measurement_and_replacement():
    replay = Replay()
    config = {**CONFIG, "service_volume_m3": 1}
    assert replay.sample(0, on=None, config=config)["level"] == 1
    row = replay.sample(10, on=None, config=config)
    assert row["method"] == "missing_contact"
    assert row["volume_m3"] == 1.4 and row["coverage_pct"] == 100
    assert row["status"] == "service_due"
    row = replay.sample(20, Flow(), on=1, config=config)
    assert row["coverage_pct"] == 50 and row["status"] == "alarm"
    row = replay.sample(30, Flow(550, "curve"), pressure=100)
    assert row["level"] == 2 and row["loading_pct"] is None
    row = replay.sample(40, Flow(550, "meter"), pressure=100)
    assert row["level"] == 3 and row["loading_pct"] == 50
    row = replay.sample(50, config={**CONFIG, "replaced_on": "2026-01-01"})
    assert row["runtime_h"] == 0 and "volume_m3" not in row


def test_fault_suspicion_keeps_alarm_and_recovers():
    replay = Replay()
    for t in range(0, 130, 10):
        row = replay.sample(t, on=1, running=False)
    assert row["method"] == "suspect" and row["status"] == "alarm"
    assert replay.sample(130, running=False)["method"] != "suspect"


def test_changes_in_source_invalidate_learned_edges_and_store_validation():
    replay = Replay()
    for t in range(0, 80, 10):
        row = replay.sample(t, Flow(500 if t < 40 else 550, "rating"), int(t >= 40))
    assert row["method"] == "tripped" and "trip_low_m3h" in row
    replay.history["release"] = [1, 500, 400]
    restored = _restore({KEY: replay.history, "scan": {"started": 123}})
    assert "release" not in restored[KEY] and restored["scan"]["started"] == 123
    replay.history = restored[KEY]
    assert "trip_low_m3h" in replay.sample(80, on=1)
    assert replay.sample(90, Flow(550, "meter"), 1)["method"] == "tripped"
    assert "trip" not in replay.history


def test_no_edges_across_defrost():
    replay = Replay()
    for t in range(0, 100, 10):
        row = replay.sample(
            t, Flow(500 if t < 40 else 550, "rating"), int(t >= 40), safe=t != 40
        )
    assert row["method"] == "tripped"
    assert "trip" not in replay.history


def test_scan_weekly_ramp_and_abort():
    scan = FilterScan()
    history = {}

    def advance(t, speed, hour=11, maximum=80):
        scan.advance(1000000 + t, t, history, speed=speed, maximum=maximum, hour=hour)
        return scan.target

    assert advance(0, 40, 9) is None
    assert advance(0, 70) is None
    for t in range(0, 360, 10):
        assert advance(t, scan.target or 40) == 40 + 5 * (t // 90)
    assert advance(360, 55) is None
    assert advance(370, 40) is None
    history.clear()
    assert advance(400, 40) == 40
    assert advance(431, 40) is None
    history.clear()
    assert advance(500, 40) == 40
    assert advance(510, 40, maximum=39) is None


def test_scan_is_opt_in_and_requires_confirmed_safe_conditions():
    scan = FilterScan()
    assert not scan.plan(None, {}, None, {}, True)
    raw = {"fans_running": 1, "humidifier_request": 0, "do_heat_cool_com_dout_val": 0}
    raw.update({f"do_pc{i}_com_dout_val": 0 for i in range(1, 4)})
    raw.update(
        {
            f"{kind}{i}_req_final": 0
            for kind in ("heater", "cooler")
            for i in range(1, 5)
        }
    )
    sample = {
        "hvac_mode": "fan_only",
        "fan_mode": FAN_AUTO,
        "humidity": 50,
        "temperature": 22,
        "outdoor_temperature": 20,
        "supply_speed": 40,
        "supply_fan_max": 80,
        "now": 1000000,
    }
    filters = {
        KEY: {"enabled": True, "stream": "supply", "switch": False, "alarm": False}
    }
    group = SimpleNamespace(fresh=True, age=1)
    panel = SimpleNamespace(groups={"filters": group, "hepa": group})
    runtime = SimpleNamespace(
        panel=panel,
        maintenance=SimpleNamespace(
            snapshot=lambda: {"filters": filters}, scan_history=dict
        ),
    )
    options = {"filter_test_enabled": True}
    with patch("custom_components.hombee.intelligence.filter_scan.dt_util.now") as now:
        now.return_value.hour = 11
        assert scan.plan(runtime, options, raw, sample, True)
        assert sample["filter_test_floor"] == 40
        group.age = 26
        assert scan.plan(runtime, options, raw, sample, True)
        assert panel.filter_scan_until == 0 and scan.target is None
    for field in ("humidity", "fan_mode", "supply_speed", "hvac_mode"):
        assert not eligible(raw, {**sample, field: None}, filters)
    assert not eligible({**raw, "do_pc1_com_dout_val": 1}, sample, filters)
    for value in (None, True):
        filters[KEY]["switch"] = value
        assert not eligible(raw, sample, filters)


@pytest.mark.parametrize(("supply", "wet"), [(3600, 600), (2700, 450)])
def test_existing_full_flow_hepa_is_estimated_only_with_all_design_points(supply, wet):
    stages = {
        "supply_filter_1": {"reference_flow_m3h": wet},
        "supply_filter_2": {"reference_flow_m3h": supply},
        "return_filter_1": {"reference_flow_m3h": wet},
        "return_filter_2": {"reference_flow_m3h": supply - wet},
    }
    options = {
        "filters": stages,
        "fan_topology": "wet_exhaust",
        "nominal_air_flow_m3h": supply,
        "rated_wet_flow_m3h": wet,
    }
    config = {"reference_flow_m3h": supply}
    key = filter_stream(KEY, config, options)
    assert key == "inferred_supply"
    streams = paths({}, options, {"supply": supply / 2, "return": None})
    assert streams[key].value == supply / 2 and streams[key].measured is None
    assert streams[key].source == "inferred_meter"
    assert filter_stream(KEY, {**config, "stream": "exhaust"}, options) == "exhaust"
    stages["return_filter_2"]["stream"] = "supply"
    assert filter_stream(KEY, config, options) == "unassigned"
    stages.pop("return_filter_2")
    assert filter_stream(KEY, config, options) == "unassigned"


def test_reversal_inside_hysteresis_band_does_not_invent_trip():
    track = SwitchTrack()
    for t in (0, 10, 20, 30):
        track.observe(t, t, 500, False)
    track.observe(40, 40, 720, True)
    for t in (50, 60, 70, 80):
        result = track.observe(t, t, 550, True)
    assert result[0] is None
    assert "trip_low_m3h" not in switch_evidence({}, CONFIG, 1, result)


def test_api_accepts_complete_settings_and_explicit_resets():

    config = {**CONFIG, "pressure_exponent": 1.7, "service_volume_m3": 150000}
    patch = {"filters": {KEY: config}, "filter_test_enabled": True}
    assert _patch({}, patch, []) == patch
    assert _patch(patch, {}, ["filter_test_enabled"]) == {"filters": {KEY: config}}
    with pytest.raises(vol.Invalid):
        _patch({}, {"filter_test_enabled": 1}, [])


def test_disabled_stage_hides_restored_exposure_but_preserves_real_history():
    replay = Replay()
    replay.history = {"seconds": 3600, "volume": 2000, "covered": 3600}
    point = POINTS[KEY]
    for config in ({}, {"interval_days": 90}):
        row = observe_filter(
            KEY,
            config,
            replay.history,
            {},
            raw={"fans_running": 1},
            panel={point.enabled_by: 0},
            pressure=None,
            flow=None,
            today=date(2026, 1, 1),
            elapsed=10,
        )
        replay.condition.observe(
            row,
            {},
            replay.history,
            config,
            stream="unassigned",
            flow=Flow(),
            basis=[],
            now=10,
            stamp=10,
            elapsed=10,
            day=10,
            safe=True,
            stopped=False,
        )
        if not config:
            assert row["method"] == "inactive" and "volume_m3" not in row
            assert row["runtime_h"] is None and not row["running"]
        else:
            assert row["method"] == "exposure" and row["volume_m3"] == 2000
            assert row["runtime_h"] == 1 and row["running"]
