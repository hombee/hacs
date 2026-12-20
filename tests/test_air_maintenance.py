"""Observations under stale, missing, incomparable or uncommissioned conditions."""

import json
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.hombee.air_panel import AirPanelCoordinator
from custom_components.hombee.intelligence.air_performance import (
    Outputs,
    PumpPerformance,
    _compare,
    recovery,
)
from custom_components.hombee.intelligence.filters import (
    FILTER_KEYS,
    POINTS,
    observe_filter,
)
from custom_components.hombee.intelligence.maintenance import (
    AirMaintenance,
    _restore,
    async_remove_maintenance,
)

_STAGE = "supply_filter_1"
_CONFIG = {
    "pressure_entity": "sensor.filter",
    "type": "bag",
    "class": "F7",
    "clean_pa": 50,
    "final_pa": 150,
    "reference_flow_m3h": 500,
    "interval_days": 90,
    "replaced_on": "2025-01-01",
}


def _observe(
    history, previous, day, *, config=_CONFIG, pressure=80, flow=500, running=True
):
    return observe_filter(
        _STAGE,
        config,
        history,
        previous,
        raw={"fans_running": running},
        panel={},
        pressure=pressure,
        flow=flow,
        today=date(2025, 1, 1) + timedelta(days=day),
        elapsed=10,
    )


def test_trend_requires_comparable_days_and_resets_after_replacement():
    history = {}
    item = {}
    for day in range(7):
        for _ in range(181):
            item = _observe(history, item, day, pressure=70 + 2 * day)
        if day < 6:
            assert item["forecast_days"] is None
            assert item["remaining_days"] == 90 - day
    assert item["loading_pct"] == 32
    assert item["pressure_trend_pa_day"] == 2
    assert item["forecast_days"] == item["remaining_days"] == 34
    assert item["service_on"] == "2025-04-01"
    assert item["runtime_h"] > 3
    for changes in ({"pressure": None}, {"running": False}, {"flow": 0}, {"flow": 600}):
        item = _observe(history, item, 7, **changes)
        assert item["loading_pct"] is item["forecast_days"] is None
        assert item["scheduled_days"] == item["remaining_days"] == 83
    item = _observe(history, item, 7, pressure=155)
    assert item["status"] == "service_due" and item["remaining_days"] == 0
    item = _observe(history, item, 90)
    assert item["status"] == "service_due"
    item = _observe(history, item, 90, config={**_CONFIG, "replaced_on": "2025-04-01"})
    assert item["observed_days"] == 1
    assert item["runtime_h"] == 0
    assert item["remaining_days"] == 90


def test_pressure_history_bounded_flat_or_noisy_series_never_forecast():
    history, item = {}, {}
    for day in range(45):
        for _ in range(181):
            item = _observe(history, item, day, pressure=70 + day % 2 * 30)
    assert len(history["days"]) == 28
    assert item["forecast_days"] is None
    item = _observe(
        history, item, 46, config={**_CONFIG, "pressure_entity": "sensor.new"}
    )
    assert item["observed_days"] == 1


@pytest.mark.parametrize("stage", FILTER_KEYS)
def test_independent_inputs_disabled_missing_and_alarm(stage):
    point = POINTS[stage]
    raw = {"fans_running": 1}
    panel = {point.enabled_by: 0, point.variable: 1}

    def read():
        return observe_filter(
            stage,
            {},
            {},
            {},
            raw=raw,
            panel=panel,
            pressure=None,
            flow=None,
            today=date(2025, 1, 1),
            elapsed=0,
        )

    assert read()["status"] == "disabled"
    assert read()["switch"] is None
    panel[point.enabled_by] = 1
    assert read()["status"] == "alarm"
    panel[point.variable] = 0
    assert read()["status"] == "monitoring"
    panel.clear()
    assert read()["status"] == "unknown"
    side, _, n = stage.split("_")
    raw[f"alarm_{side}_filtr{n}"] = 1
    assert read()["alarm"] and read()["status"] == "alarm"
    assert read()["remaining_days"] is read()["loading_pct"] is None
    if side != "hepa":
        raw = {f"alarm_{side}_filter{n}_press": 1}
        assert read()["alarm"]


def test_ao_requires_steady_aligned_fresh_samples():
    outputs = Outputs()
    history = {}

    def read(now, stamp, command=600, enabled=1):
        return outputs.observe(
            history,
            {"supply_fan_request": command},
            {"AO_SupplyFanAOUT.Enabled": enabled, "AO_SupplyFanAOUT.Val": 47},
            stamp=stamp,
            now=now,
            elapsed=10,
        )["supply_fan"]

    assert read(0, 0)["delta_pct"] is None
    assert read(10, 10)["delta_pct"] is None
    sample = read(25, 21)
    assert sample["delta_pct"] == -13
    assert sample["skew_s"] == 4
    for now in range(35, 85, 10):
        assert read(now, 21)["tracking_fault"] is False
    assert read(85, 81)["tracking_fault"] is False
    for now in range(95, 145, 10):
        read(now, 81)
    assert read(145, 141)["tracking_fault"] is True
    assert read(155, 141, command=700)["delta_pct"] is None
    assert read(165, 141, command=700)["changes"] == 1
    assert read(185, 141, command=700)["delta_pct"] is None
    assert read(195, 194, command=700, enabled=0)["delta_pct"] is None


def test_recovery_excludes_mixed_supply_and_marks_proxy():
    raw = {
        "fans_running": 1,
        "do_heat_exchg_do1_val": 1,
        "alarm_heat_exchg_alrm": 0,
        "heat_exchg_req_final": 1000,
    }
    temps = {"return": 25, "outdoor": 0, "exhaust": 5, "wet_inlet": 20, "supply": 36}
    options = {"wet_inlet_temperature_entity": "sensor.wet"}
    proxy = recovery(raw, temps, {})
    assert proxy["return_proxy_pct"] == 80 and proxy["efficiency_pct"] is None
    assert recovery(raw, temps, options)["efficiency_pct"] == 75
    for changes in ({"outdoor": 19}, {"wet_inlet": None}, {"exhaust": -5}):
        sample = recovery(raw, {**temps, **changes}, options)
        assert sample["efficiency_pct"] is sample["return_proxy_pct"] is None
    assert (
        recovery({**raw, "heat_exchg_req_final": 200}, temps, options)["efficiency_pct"]
        is None
    )


@pytest.fixture
def pump_run():
    pump = PumpPerformance()
    history = {}
    raw = {
        "fans_running": 1,
        "msk_dehum_img": 0,
        "humidifier_request": 0,
        "do_heat_cool_com_dout_val": 1,
        "do_heat_cool_heat_dout_val": 1,
        "do_heat_cool_cool_dout_val": 0,
        "ao_heat_cool_aout_val": 1000,
        **{f"do_pc{n}_com_dout_val": 0 for n in range(1, 4)},
        **{f"alarm_pc{n}_defrost": 0 for n in range(1, 4)},
        **{
            f"{kind}{n}_req_final": 0
            for n in range(1, 5)
            for kind in ("heater", "cooler")
        },
    }

    def sample(
        day, *, power=1, outside=10, defrosting=False, supply=30, channel="coil"
    ):
        return pump.observe(
            history,
            raw,
            {"coil_inlet": 20, "supply": supply, "outdoor": outside},
            power=power,
            flow=1000,
            day=day,
            elapsed=10,
            channel=channel,
            kind="air_to_air",
            defrosting=defrosting,
            options={},
        )

    return raw, history, sample


@pytest.mark.parametrize("variable", ["output", "power", "lift", "all", "pc1"])
def test_fluctuating_operation_cannot_qualify_for_pump_comparison(pump_run, variable):
    raw, history, sample = pump_run
    channel = "pc1" if variable == "pc1" else "coil"
    if channel == "pc1":
        raw.update(
            do_heat_cool_com_dout_val=0,
            do_pc1_com_dout_val=1,
            do_pc1_heat_dout_val=1,
            do_pc1_cool_dout_val=0,
        )
    output = "pc1_heat_req_final" if channel == "pc1" else "ao_heat_cool_aout_val"
    for i in range(150):
        raw[output] = 300 if i % 2 and variable in ("output", "all", "pc1") else 1000
        result = sample(
            1,
            channel=channel,
            power=1.5 if i % 2 and variable in ("power", "all") else 1,
            supply=27 if i % 2 and variable == "lift" else 30,
        )
        assert result["sensible_cop"] is None
    assert "bins" not in history
    raw[output] = 1000
    for _ in range(60):
        assert sample(1, channel=channel)["sensible_cop"] is None
    assert sample(1, channel=channel)["sensible_cop"] is not None
    assert next(iter(history["bins"].values()))[0][1] == 0


def test_pump_slow_power_drift_restarts_stabilization(pump_run):
    _, history, sample = pump_run
    for i in range(150):
        assert sample(1, power=1 + 0.005 * i)["sensible_cop"] is None
    assert "bins" not in history


def test_pump_uses_only_isolated_stable_samples_in_matching_weather(pump_run):
    raw, _, sample = pump_run
    assert sample(1)["sensible_cop"] is None
    for day in range(1, 7):
        for _ in range(125):
            result = sample(day, power=1 if day <= 3 else 1.25)
        if day < 6:
            assert result["degradation_pct"] is None
    assert result["matched_days"] == 6
    assert result["sensible_cop"] == pytest.approx(2.68, abs=0.02)
    assert result["degradation_pct"] == 20
    assert sample(7, outside=20)["degradation_pct"] is None
    assert sample(7, power=None)["sensible_cop"] is None
    assert sample(7, defrosting=True)["sensible_cop"] is None
    raw["heater1_req_final"] = 1000
    for _ in range(125):
        assert sample(7)["sensible_cop"] is None


async def test_independent_listener_restores_runtime_ignores_gaps_and_stale_sensors(
    hass,
):
    entry = SimpleNamespace(
        entry_id="unit",
        async_on_unload=Mock(),
        data={"host": "127.0.0.1"},
        options={
            "filters": {
                _STAGE: {**_CONFIG, "replaced_on": dt_util.now().date().isoformat()}
            }
        },
    )
    fast = SimpleNamespace(
        last_update_success=True,
        data={"fans_running": 1, "supply_air_flow_val_mdb": 500},
        async_add_listener=Mock(return_value=Mock()),
    )
    panel = AirPanelCoordinator(hass, entry)
    panel.async_add_listener = Mock(return_value=Mock())
    runtime = SimpleNamespace(fast=fast, panel=panel, intelligence=None)
    monitor = AirMaintenance(hass, entry, runtime)
    hass.states.async_set("sensor.filter", "90", {"unit_of_measurement": "Pa"})
    panel.async_set_updated_data(
        {
            "DIN_SupplyFiltr1.Enabled": 1,
            "DIN_SupplyFiltr1.Val": 0,
            "DIN_HepaFiltr2.Enabled": 0,
            "DIN_HepaFiltr2.Val": 0,
        }
    )
    now = dt_util.now()
    with (
        patch.object(dt_util, "utcnow", side_effect=lambda: now),
        patch.object(dt_util, "now", side_effect=lambda: now),
    ):
        await monitor.async_start()
        listener = fast.async_add_listener.call_args.args[0]

        def stage():
            return monitor.snapshot()["filters"][_STAGE]

        assert len(monitor.snapshot()["filters"]) == 10
        assert stage()["loading_pct"] == 40
        assert "sensor.filter" not in json.dumps(monitor.snapshot())
        for _ in range(5):
            now += timedelta(seconds=10)
            listener()
        inactive = monitor.snapshot()["filters"]["hepa_filter_2"]
        assert inactive["enabled"] is False
        assert not inactive["running"]
        assert inactive["method"] == "inactive"
        assert inactive["runtime_h"] is inactive["level"] is None
        assert monitor.snapshot()["filters"]["supply_filter_2"]["method"] == "inactive"
        hours = stage()["runtime_h"]
        assert hours > 0
        now += timedelta(hours=1)
        listener()
        assert stage()["runtime_h"] == hours
        assert stage()["pressure_pa"] is None and stage()["switch"] is None
        fast.last_update_success = False
        listener()
        assert stage()["status"] == "unknown"
        await monitor.async_close()
        fast.async_add_listener.return_value.assert_called_once()
        panel.async_add_listener.return_value.assert_called_once()
        monitor = AirMaintenance(hass, entry, runtime)
        await monitor.async_start()
        assert stage()["runtime_h"] == hours
        await monitor.async_close()
        await async_remove_maintenance(hass, entry)
        assert await monitor.store.async_load() is None


def test_stable_filter_pressure_loss_is_normalized_across_flow_drift():
    history = {}
    item = {}
    for day in range(7):
        flow = 475 + day * 50 / 6
        pressure = 70 * (flow / 500) ** 2
        for _ in range(181):
            item = _observe(history, item, day, pressure=pressure, flow=flow)
        assert item["loading_pct"] == 20
        assert item["reference_pressure_pa"] == 70
    assert item["forecast_days"] is None


def test_sustained_pump_loss_keeps_reference_days():
    history = {}
    for day in range(1, 366):
        result = _compare(history, "heating", day, 4 if day <= 3 else 3, 600)
        if day >= 6:
            assert result["degradation_pct"] == 25
        if day == 183:
            history = _restore({"pump": json.loads(json.dumps(history))})["pump"]
    assert result["baseline_cop"] == 4
    assert result["degradation_pct"] == 25
    assert len(history["bins"]["heating"]) <= 14


def test_only_recent_comparison_days_expire_after_a_gap():
    history = {}
    for day in range(1, 7):
        _compare(history, "heating", day, 4 if day <= 3 else 3, 600)
    for day in (200, 201):
        result = _compare(history, "heating", day, 3, 600)
        assert "degradation_pct" not in result
    assert _compare(history, "heating", 202, 3, 600)["degradation_pct"] == 25


def test_short_runs_do_not_displace_qualified_pump_history():
    history = {}
    for day in range(1, 18):
        elapsed = 60 if 7 <= day <= 16 else 600
        result = _compare(history, "heating", day, 4 if day <= 3 else 3, elapsed)
        if day >= 6:
            assert result["degradation_pct"] == 25
    assert result["matched_days"] == 7
