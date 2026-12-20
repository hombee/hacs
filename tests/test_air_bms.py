"""Exercise the actual HA writer against a reversible, interlocked PLC model."""

from itertools import product

import pytest
from homeassistant.exceptions import HomeAssistantError
from test_air_intelligence import _air_read, _air_update, _switch, hass_config_dir, unit

from custom_components.hombee.intelligence import bms, defrost
from custom_components.hombee.intelligence.bms import (
    COIL,
    COOL,
    HEAT,
    OUTPUT,
    SEASON,
    SOURCE,
    START,
    WINTER,
)

__all__ = ["hass_config_dir", "unit"]

OPTIONS = {
    "bms_coil_mode": "auto",
    "bms_changeover_s": 30,
}


@pytest.fixture
async def pump(hass, unit, monkeypatch):
    client, control = unit
    hass.config_entries.async_update_entry(control.entry, options=OPTIONS)
    control.heater_types[defrost.COIL] = "air_to_water"
    raw = client.raw
    raw.update(
        {
            bms.AUTO_SEASON: 0,
            bms.TRANSITION: 0,
            SOURCE: 3,
            "msk_heat_img": False,
            SEASON: 1,
            COOL: False,
            "outdoor_temperature": 120,
            "summer_min_duct_temperature": 120,
            "summer_max_duct_temperature": 400,
            "temp_to_regulation": 195,
        }
    )
    write = client.async_write

    def send(point, value):
        key = point.key
        assert key in (COIL, SEASON, SOURCE, bms.AUTO_SEASON, bms.TRANSITION)
        if key != COIL:
            assert bms.neutral(raw)
        elif 0 < value < 101:
            assert bms.aligned(raw, raw[WINTER])
            assert bms.neutral(raw) or bms.running(raw, raw[WINTER])
        result = write(point, value)
        if key == COIL and value != 101:
            raw[START] = bool(value)
            raw[HEAT] = bool(value and raw[WINTER])
            raw[COOL] = bool(value and not raw[WINTER])
            raw[OUTPUT] = 10 * value
        if key in (SEASON, SOURCE):
            raw[WINTER] = bool(raw[SEASON]) if raw[SOURCE] == 1 else True
        assert not (raw[HEAT] and raw[COOL])
        return result

    monkeypatch.setattr(client, "async_write", send)
    clock = [0]
    monkeypatch.setattr(bms, "monotonic", lambda: clock[0])
    await control.runtime.fast.async_refresh()
    await _switch(hass, True)
    assert raw[COIL] == 0 and not raw[HEAT]

    async def scan(seconds=10):
        clock[0] += seconds
        await control.run(force=True)

    return client, control, scan


async def heating(pump):
    client, control, scan = pump
    await scan()
    await scan(30)
    assert client.raw[SOURCE] == 1 and not client.raw[START]
    await scan(209)
    assert control.bms.phase == "minimum_off"
    await scan(1)
    assert bms.running(client.raw, True), (control.reason, control.bms.snapshot())
    await scan()


async def test_changeover_and_restore(hass, pump):
    client, control, scan = pump
    raw = client.raw
    await heating(pump)
    await control.async_set_target("target_temperature", 17)
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    assert control.status == "active", control.reason
    await scan()
    assert control.bms.phase == "minimum_run" and raw[HEAT]
    await scan(300)
    assert bms.neutral(raw) and raw[SEASON] == 1
    await scan()
    await scan(30)
    assert raw[SEASON] == 0 and bms.neutral(raw)
    await scan(210)
    assert bms.running(raw, False)
    await _switch(hass, False)
    assert client.writes[-4:] == [(COIL, 0), (SOURCE, 3), (SEASON, 1), (COIL, 101)]
    assert not control.owned and not control.bms.journal


@pytest.mark.parametrize("point", [START, HEAT, COOL, OUTPUT])
async def test_stuck_signal_blocks_selection(pump, point):
    client, control, scan = pump
    client.raw[point] = 1
    await scan()
    await scan(3600)
    assert client.writes == [(COIL, 0)]
    client.raw[point] = 0
    await scan()
    assert control.bms.phase == "changeover"


async def test_conflicting_plc_season_flags_are_overridden_and_restored(hass, pump):
    client, _control, scan = pump
    await _switch(hass, False)
    client.raw[bms.AUTO_SEASON] = 1
    client.raw[bms.TRANSITION] = 1
    client.raw[SOURCE] = 3
    client.writes.clear()
    await _switch(hass, True)
    assert client.raw[COIL] == 0
    await scan()
    assert client.raw[bms.AUTO_SEASON] == 0
    await scan()
    assert client.raw[bms.TRANSITION] == 0
    await scan(30)
    assert client.raw[SOURCE] == 1
    await scan(240)
    assert bms.running(client.raw, True)
    await _switch(hass, False)
    assert client.raw[SOURCE] == 3
    assert client.raw[bms.AUTO_SEASON] == 1
    assert client.raw[bms.TRANSITION] == 1
    assert client.raw[COIL] == 101


async def test_wrong_direction_stops_and_never_switches(pump):
    client, control, scan = pump
    await heating(pump)
    client.raw[COOL] = True
    await scan()
    assert control.bms.phase == "feedback_mismatch"
    assert client.writes[-1] == (COIL, 0)
    assert bms.neutral(client.raw)


async def test_cold_weather_prevents_cooling(hass, pump):
    client, control, scan = pump
    client.raw["outdoor_temperature"] = 49
    await control.async_set_target("target_temperature", 17)
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    assert control.status == "active", control.reason
    await scan()
    await scan(3600)
    assert control.bms.request == "off"
    assert client.raw[COIL] == 0 and not client.raw[COOL]
    assert client.raw[SOURCE] == 1


async def test_bms_admin_options(hass, unit, hass_ws_client):
    _client, control = unit
    ws = await hass_ws_client(hass)
    control.heater_types[defrost.COIL] = "air_to_water"
    await control.save()
    before = (await _air_read(ws, 3))["result"]["units"][0]
    for n, change in enumerate(
        [
            {"bms_min_off_s": 179},
            {"bms_min_run_s": True},
            {"bms_coil_mode": "disabled"},
            {"bms_coil_mode": "both"},
            {"direct_outputs": []},
            {"bms_changeover_s": 1.5},
            {"bms_cooling_min_outdoor_c": 40},
        ],
        4,
    ):
        assert not (await _air_update(ws, n, before, options={**OPTIONS, **change}))[
            "success"
        ]
    result = await _air_update(ws, 12, before, options=OPTIONS)
    assert result["success"], result
    after = result["result"]["units"][0]
    assert after["options"] == OPTIONS and after["bms"]["requestedMode"] == "off"


async def test_sensor_jump_hands_back_in_neutral_order(hass, pump):
    client, control, scan = pump
    await heating(pump)
    client.raw["temp_to_regulation"] = 265
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    await scan()
    assert control.reason == "unexpected_temperature_change"
    assert client.writes[-3:] == [(COIL, 0), (SOURCE, 3), (COIL, 101)]


async def test_mcp_off_is_not_factory_release(hass, pump, hass_ws_client):
    client, control, scan = pump
    await heating(pump)
    ws = await hass_ws_client(hass)
    before = (await _air_read(ws))["result"]["units"][0]
    assert before["bms"]["heat"] and not before["bms"]["cool"]
    await scan()
    result = await _air_update(ws, 2, before, options={"bms_coil_mode": "off"})
    assert result["success"], result
    assert result["result"]["units"][0]["bms"]["override"] == 0
    await scan(3600)
    assert bms.neutral(client.raw) and COIL in control.owned
    assert (COIL, 101) not in client.writes
    current = (await _air_read(ws, 3))["result"]["units"][0]
    result = await _air_update(ws, 4, current, resetOptions=["bms_coil_mode"])
    assert result["success"], result
    assert "bms_coil_mode" not in result["result"]["units"][0]["options"]
    assert COIL in control.owned and client.raw[SOURCE] == 1
    await scan(240)
    assert bms.running(client.raw, True)


async def test_restart_requalifies_off_time_and_keeps_original_source(pump):
    client, control, scan = pump
    await heating(pump)
    saved = await control.store.async_load()
    control.bms = bms.Changeover(control)
    control.bms.load(saved["bms"])
    await scan()
    assert bms.neutral(client.raw)
    await scan(3600)
    assert control.bms.phase == "minimum_off"
    await scan(240)
    assert bms.running(client.raw, True)
    await control.async_set_enabled(False)
    assert client.raw[SOURCE] == 3 and client.raw[COIL] == 101


async def test_handback_waits_for_stuck_contact_and_retries(pump):
    client, control, scan = pump
    await heating(pump)
    await control.async_set_target("target_temperature", 17)
    await scan(301)
    client.raw[HEAT] = True
    with pytest.raises(HomeAssistantError, match="restore pending"):
        await control.async_set_enabled(False)
    assert control.owned and client.raw[COIL] == 0 and client.raw[SOURCE] == 1
    client.raw[HEAT] = False
    await scan()
    assert not control.owned and client.raw[SOURCE] == 3 and client.raw[COIL] == 101


async def test_external_source_change_is_overridden_safely(hass, pump):
    client, _control, scan = pump
    await heating(pump)
    client.raw[SOURCE] = 4
    await scan()
    assert bms.neutral(client.raw)
    await scan()
    await scan(30)
    assert client.raw[SOURCE] == 1
    await scan(240)
    assert bms.running(client.raw, True)
    await _switch(hass, False)
    assert client.raw[SOURCE] == 3 and client.raw[COIL] == 101


@pytest.mark.parametrize("winter", [False, True])
def test_start_invariant_across_every_relay_combination(winter):
    raw = {
        SOURCE: 1,
        SEASON: int(winter),
        WINTER: winter,
        bms.AUTO_SEASON: 0,
        bms.TRANSITION: 0,
        "outdoor_temperature": 120,
    }
    for start, heat, cool, override, output in product(
        (False, True), (False, True), (False, True), (0, 50, 101), (0, 500)
    ):
        raw.update(
            {START: start, HEAT: heat, COOL: cool, COIL: override, OUTPUT: output}
        )
        if bms.neutral(raw):
            assert not any((start, heat, cool, override, output))
        if bms.running(raw, winter):
            assert (
                start and heat != cool and heat == winter and override == 50 and output
            )
        if heat and cool:
            assert not bms.neutral(raw) and not bms.running(raw, winter)


@pytest.mark.parametrize(("heat", "low", "high"), [(True, -250, 350), (False, 50, 480)])
def test_operating_envelope(heat, low, high):
    for value in (low - 1, low, high, high + 1):
        assert bms.allowed({"outdoor_temperature": value}, OPTIONS, heat) == (
            low <= value <= high
        )


async def test_plc_reset_does_not_replace_calendar_with_bms(pump):
    client, control, scan = pump
    await heating(pump)
    client.raw[COIL] = 101
    await scan()
    assert bms.neutral(client.raw)
    await control.async_set_enabled(False)
    assert client.raw[SOURCE] == 3 and client.raw[COIL] == 101


async def test_no_start_before_observed_season_follows_request(pump):
    client, control, scan = pump
    await scan()
    await scan(30)
    client.raw[WINTER] = False
    await scan(400)
    assert control.bms.phase == "waiting_for_season" and bms.neutral(client.raw)
    client.raw[WINTER] = True
    await scan()
    assert bms.running(client.raw, True)
    assert client.raw[COIL] == 100


async def test_binary_commands_only_and_relay_startup_grace(hass, pump, monkeypatch):
    """Carel PLC relays can lag HR425=100 by a few seconds without false mismatch."""
    client, control, scan = pump
    raw = client.raw
    orig_write = client.async_write
    lag_relays = [True]

    def lagged_write(point, value):
        res = orig_write(point, value)
        if point.key == COIL and value == 100 and lag_relays[0]:
            raw[START] = False
            raw[HEAT] = False
            raw[OUTPUT] = 1000
        return res

    monkeypatch.setattr(client, "async_write", lagged_write)
    await scan()
    await scan(30)
    assert raw[SOURCE] == 1
    await scan(240)
    # HR425 jumped directly to 100 (binary ON) and waits cleanly during startup grace.
    assert raw[COIL] == 100
    assert control.bms.phase == "starting"
    # A fast Autopilot tick 3 seconds later must NOT trip feedback_mismatch.
    await scan(3)
    assert raw[COIL] == 100
    assert control.bms.phase == "starting"
    # Relays close at +8s -> transitions smoothly to running.
    raw[START] = True
    raw[HEAT] = True
    await scan(5)
    assert control.bms.phase == "running" and bms.running(raw, True)
    # Minimum run keeps HR425 at 100 (never 1%).
    await control.async_set_target("target_temperature", 17)
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    await scan(10)
    assert control.bms.phase == "minimum_run" and raw[COIL] == 100
    # All coil writes during active BMS control are strictly binary 0 or 100.
    coil_writes = [v for k, v in client.writes if k == COIL]
    assert set(coil_writes) <= {0, 100}


async def test_relay_never_closing_past_grace_stops_safely(pump, monkeypatch):
    client, control, scan = pump
    raw = client.raw
    orig_write = client.async_write

    def dead_relays(point, value):
        res = orig_write(point, value)
        if point.key == COIL and value == 100:
            raw[START] = False
            raw[HEAT] = False
            raw[OUTPUT] = 1000
        return res

    monkeypatch.setattr(client, "async_write", dead_relays)
    await scan()
    await scan(30)
    await scan(240)
    assert raw[COIL] == 100 and control.bms.phase == "starting"
    await scan(bms.START_GRACE_S + 1)
    assert control.bms.phase == "feedback_mismatch"
    assert raw[COIL] == 0


async def test_bms_hvac_modes_enforce_direction_and_fan_only(hass, pump):
    client, control, scan = pump
    raw = client.raw
    await heating(pump)
    assert bms.running(raw, True)

    # Switching to fan_only stops the compressor immediately (no heating/cooling).
    await control.async_set_target("hvac_mode", "fan_only")
    await scan(10)
    assert bms.neutral(raw) and raw[COIL] == 0
    await scan(240)
    assert bms.neutral(raw) and raw[COIL] == 0

    # Switching to cool while in winter changes over safely to summer when warm.
    # Unit has already been neutral for >240s (> changeover & min_off), so season flips
    # while neutral first, and cooling starts on the next scan.
    await control.async_set_target("target_temperature", 17.0)
    await control.async_set_target("hvac_mode", "cool")
    assert raw[SEASON] == 0 and bms.neutral(raw)
    await scan(30)
    assert bms.running(raw, False)

    # In cool mode, raising target above room (cold room) stops cooling and NEVER heats.
    await control.async_set_target("target_temperature", 23.0)
    await scan(310)
    assert bms.neutral(raw)
    await scan(240)
    assert bms.neutral(raw) and raw[SEASON] == 0

    # In heat mode, cold room changes over safely back to winter and heats.
    await control.async_set_target("hvac_mode", "heat")
    await scan(30)
    assert raw[SEASON] == 1 and bms.neutral(raw)
    await scan(210)
    assert bms.running(raw, True)

    # In heat_cool, room (19.5 C) inside [18.0, 22.0] stops and coasts cleanly.
    await control.async_set_temperature_range(18.0, 22.0)
    await control.async_set_target("hvac_mode", "heat_cool")
    await scan(310)
    assert bms.neutral(raw)
    await scan(240)
    assert bms.neutral(raw)


@pytest.fixture
async def pc_unit(hass, unit, monkeypatch, channel):
    client, control = unit
    hass.config_entries.async_update_entry(control.entry, options=OPTIONS)
    control.heater_types[defrost.COIL] = "air_to_air"
    await control.async_set_pump_channel(channel)
    pump = control.bms
    heat, cool = pump.commands
    raw = client.raw
    raw.update(
        {
            bms.AUTO_SEASON: 0,
            bms.TRANSITION: 0,
            SOURCE: 1,
            SEASON: 1,
            HEAT: False,
            COOL: False,
            START: False,
            OUTPUT: 0,
            pump.enable: True,
            "msk_heat_img": False,
            "temp_to_regulation": 195,
            "outdoor_temperature": 120,
            "summer_min_duct_temperature": 120,
            "summer_max_duct_temperature": 400,
        }
    )
    raw.update(dict.fromkeys((*pump.relays, *pump.levels), 0))
    write = client.async_write

    def send(point, value):
        key = point.key
        assert key in (heat, cool, SEASON, SOURCE)
        result = write(point, value)
        if key in pump.commands:
            other = cool if key == heat else heat
            if value == 100:
                assert raw[other] == 0
                assert raw[WINTER] == (key == heat)
            raw[pump.relays[0]] = value == 100
            raw[pump.relays[1 if key == heat else 2]] = value == 100
            raw[pump.levels[int(key == cool)]] = 1000 if value == 100 else 0
        else:
            raw[WINTER] = bool(raw[SEASON])
        return result

    monkeypatch.setattr(client, "async_write", send)
    clock = [0]
    monkeypatch.setattr(bms, "monotonic", lambda: clock[0])
    await control.runtime.fast.async_refresh()
    return client, control, clock


@pytest.mark.parametrize("channel", ["pc1", "pc2", "pc3"])
async def test_pc_channel_start_stop(hass, pc_unit):
    client, control, clock = pc_unit
    pump = control.bms
    heat, cool = pump.commands
    raw = client.raw
    await _switch(hass, True)
    assert raw[heat] == raw[cool] == 0, (control.reason, client.writes)
    with pytest.raises(HomeAssistantError):
        await control.async_set_pump_channel("coil")
    await control.run(force=True)
    clock[0] += 181
    await control.run(force=True)
    assert raw[heat] == 100 and raw[cool] == 0, (control.reason, pump.snapshot())
    assert pump.snapshot()["heat"] and pump.snapshot()["outputPercent"] == 100
    await control.async_set_target("target_temperature", 17)
    for seconds in (181, 10, 30, 151):
        clock[0] += seconds
        await control.run(force=True)
    assert raw[heat] == 0 and raw[cool] == 100, (control.reason, pump.snapshot())
    assert pump.snapshot()["cool"] and not pump.snapshot()["heat"]
    await _switch(hass, False)
    assert raw[heat] == raw[cool] == 101
    assert not control.owned and not pump.journal
    assert all(k != COIL for k, _ in client.writes)


@pytest.mark.parametrize("channel", ["pc1"])
@pytest.mark.parametrize("fault", ["disabled", "manual", "opposite"])
async def test_pc_inhibited(hass, pc_unit, fault):
    client, control, clock = pc_unit
    pump = control.bms
    heat, cool = pump.commands
    if fault == "disabled":
        client.raw[pump.enable] = False
    elif fault == "manual":
        client.raw[cool] = 45
    await _switch(hass, True)
    await control.run(force=True)
    clock[0] += 181
    await control.run(force=True)
    if fault == "opposite":
        assert client.raw[heat] == 100
        client.raw[pump.relays[2]] = True
        await control.run(force=True)
        assert pump.phase == "feedback_mismatch"
        assert client.raw[heat] == 0
        client.raw[pump.relays[2]] = False
    else:
        assert not client.writes
        assert not control.owned
    await _switch(hass, False)


async def test_pc_admin_revision(hass, unit, hass_ws_client):
    client, control = unit
    ws = await hass_ws_client(hass)
    before = (await _air_read(ws))["result"]["units"][0]
    assert "pump_channel" not in before["control"]
    reply = await _air_update(
        ws, 2, before, control={"pump_channel": "pc2"}, includePumpChannel=True
    )
    after = reply["result"]["units"][0]
    assert after["control"]["pump_channel"] == "pc2"
    assert after["revision"] != before["revision"]
    assert not (await _air_update(ws, 3, before, control={"enabled": True}))["success"]
    assert not (await _air_update(ws, 4, after, control={"pump_channel": "pc4"}))[
        "success"
    ]
    assert control.bms.channel == "pc2" and not client.writes


@pytest.mark.parametrize("channel", ["pc1"])
async def test_pc_release_waits_for_neutral(hass, pc_unit):
    client, control, clock = pc_unit
    pump = control.bms
    await _switch(hass, True)
    await control.run(force=True)
    clock[0] += 181
    await control.run(force=True)
    assert client.raw[pump.commands[0]] == 100
    client.raw[pump.relays[2]] = True
    with pytest.raises(HomeAssistantError, match="restore pending"):
        await control.async_set_enabled(False)
    assert all(client.raw[k] == 0 for k in pump.commands)
    assert pump.journal
    with pytest.raises(HomeAssistantError):
        await control.async_set_pump_channel("pc3")
    client.raw[pump.relays[2]] = False
    await control.run(force=True)
    assert all(client.raw[k] == 101 for k in pump.commands)
    assert not control.owned and not pump.journal


async def test_pc_change_revokes_resistance_permission(unit):
    client, control = unit
    control.heater_types["intelligence_heater_2_type"] = "resistive"
    control.heaters = frozenset({2})
    await control.async_set_pump_channel("pc1")
    assert not control.heaters and not client.writes


@pytest.mark.parametrize(
    ("kind", "run", "off"), [("air_to_air", 180, 180), ("air_to_water", 300, 240)]
)
async def test_pump_type_sets_minima(unit, kind, run, off):
    _, control = unit
    control.heater_types[defrost.COIL] = kind
    control.bms.run_since = 0
    assert control.bms.remaining_min_run(run - 1) == 1
    assert control.bms.remaining_min_run(run) == 0
    control.bms.off_since = 0
    assert control.bms.remaining_min_off(off - 1) == 1
    assert control.bms.remaining_min_off(off) == 0
