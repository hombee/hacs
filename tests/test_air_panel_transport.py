"""Smart Controls transport, acquisition scheduling and capability recovery."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hombee.air_panel import (
    _VARIABLES,
    FREE_INPUTS,
    PANEL_ALARMS,
    PANEL_FLAGS,
    PANEL_OUTPUTS,
    AirPanelCoordinator,
    async_remove_panel,
)
from custom_components.hombee.const import DOMAIN
from custom_components.hombee.intelligence.inputs import panel_interlock


class Panel:
    """A local PLC stub. No network access."""

    def __init__(self):
        self.batches = []
        self.values = dict.fromkeys(_VARIABLES, 0)
        self.values["UnitWorkPermit"] = 1
        self.fail = ""
        self.status = 200
        self.extra = ""
        self.remap = None
        self.wait = None

    @asynccontextmanager
    async def get(self, url, *, params, allow_redirects):
        names = {name for key, name in params if key == "name"}
        assert str(url) == "http://127.0.0.1/getvar.csv"
        assert not allow_redirects
        assert 1 <= len(params) == len(names) <= 12
        self.batches.append(names)
        if self.wait:
            await self.wait.wait()
        if self.remap and "BIn[3].Enable" in names:
            self.values[FREE_INPUTS[0].variable] = self.remap

        async def chunks(size):
            text = "name,val\n" + "".join(
                f"{name},{self.values[name]}\n" for name in names if name in self.values
            )
            content = (text + self.extra).encode()
            for i in range(0, len(content), size):
                yield content[i : i + size]

        status = self.status if not self.fail or self.fail in names else 200
        yield SimpleNamespace(
            status=status, content=SimpleNamespace(iter_chunked=chunks)
        )


@pytest.fixture
def panel(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "127.0.0.1"})
    entry.add_to_hass(hass)
    device = Panel()
    with patch(
        "custom_components.hombee.air_panel.async_get_clientsession",
        return_value=device,
    ):
        yield AirPanelCoordinator(hass, entry), device


async def test_fixed_batch_plan_and_pair_integrity(panel):
    coordinator, device = panel
    device.extra = "Unknown,6\nBIn[2].RealVal,44\n"
    await coordinator.async_refresh()
    batches = device.batches
    assert len(batches) == 8
    assert len(_VARIABLES) == len(coordinator.data) == 77
    assert set.union(*batches) == set(_VARIABLES) == set(coordinator.data)
    assert len(batches[0] | batches[1]) == 24
    assert coordinator.health == "ok"
    for point in PANEL_FLAGS + PANEL_OUTPUTS:
        if point.enabled_by:
            assert any({point.variable, point.enabled_by} <= b for b in batches)


async def test_forced_reads_notice_disabled_temperature_and_pressure_changes(panel):
    coordinator, device = panel
    changes = {
        "AIN_SupplyTemp.Enabled": 0,
        "AIN_ExtTemp.Enabled": 0,
        "AIN_SupplyHum.Enabled": 0,
        "AIN_ReturnAirP.Enabled": 1,
    }
    device.values.update({name: 1 - flag for name, flag in changes.items()})
    await coordinator.async_refresh()
    device.batches.clear()
    device.values.update(changes)
    await coordinator.async_refresh_critical(force=True)
    assert len(device.batches) == 2
    assert changes.items() <= coordinator.data.items()


async def test_group_failures_expiration_and_recovery(panel):
    coordinator, device = panel
    device.fail = "AO_SupplyFanAOUT.Val"
    device.status = 500
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.groups["outputs"].status == "error"
    assert device.fail not in coordinator.data
    assert "AIN_RoomTemp.Enabled" in coordinator.data
    device.fail = "DIN_FireAlarm.Val"
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert "AO_SupplyFanAOUT.Val" in coordinator.data
    device.status = 200
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    with patch.object(
        dt_util, "utcnow", return_value=dt_util.utcnow() + timedelta(seconds=30)
    ):
        assert coordinator.groups["alarms"].status == "stale"
        assert "UnitWorkPermit" not in coordinator.data
        assert "AO_SupplyFanAOUT.Val" in coordinator.data
        assert not coordinator.last_update_success


async def test_alarm_loss_survives_partial_csv_and_restart(hass, panel):
    coordinator, device = panel
    alarm = "Al_LampUV.Active"
    device.values = {alarm: 1, "UnitWorkPermit": 1}
    await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.data[alarm] == 1
    del device.values[alarm]
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert alarm in coordinator.groups["alarms"].missing
    restored = AirPanelCoordinator(hass, coordinator.entry)
    await restored.async_start()
    await hass.async_block_till_done()
    assert alarm in restored.known and alarm not in restored.data
    assert not restored.last_update_success
    device.values[alarm] = 0
    await restored.async_refresh()
    assert restored.last_update_success and restored.data[alarm] == 0
    await async_remove_panel(hass, coordinator.entry)
    assert await restored._store.async_load() is None


@pytest.mark.parametrize(
    "value", ["", "2", "NaN", "inf", "0\nUnitWorkPermit,1", '1\n"bad']
)
async def test_ambiguous_interlock_is_not_unsupported(panel, value):
    coordinator, device = panel
    device.values = {"UnitWorkPermit": value}
    await coordinator.async_refresh()
    assert coordinator.known == {"UnitWorkPermit"}
    assert "UnitWorkPermit" not in coordinator.data
    assert not coordinator.last_update_success


async def test_missing_enabled_input_and_disabled_zero(panel):
    coordinator, device = panel
    device.values = {"DIN_FireAlarm.Enabled": 1}
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    device.values["DIN_FireAlarm.Enabled"] = 0
    await coordinator.async_refresh()
    assert coordinator.last_update_success


async def test_mapping_is_confirmed_and_never_reused(panel):
    coordinator, device = panel
    point = FREE_INPUTS[0]
    device.values.update(
        {
            point.variable: 6,
            "FreeSensorUnit[1]": 1,
            FREE_INPUTS[1].variable: 999,
            FREE_INPUTS[2].variable: 1.5,
            "BIn[6].Enable": 1,
            "BIn[6].RealVal": 0,
        }
    )
    await coordinator.async_refresh()
    assert coordinator.value(point) == 0
    assert {n for b in device.batches for n in b if n.startswith("BIn")} == {
        "BIn[6].Enable",
        "BIn[6].RealVal",
    }
    device.values[point.variable] = 3
    device.values.update({"BIn[3].Enable": 1, "BIn[3].RealVal": -999.9})
    await coordinator.async_refresh()
    assert coordinator.value(point) is None
    assert "BIn[6].RealVal" not in coordinator.data
    device.values["BIn[3].RealVal"] = 24
    device.remap = 4
    await coordinator.async_refresh()
    assert coordinator.value(point) is None
    assert coordinator.groups["channels"].error == "mapping_changed"


async def test_unsupported_backoff_and_critical_only_refresh(panel):
    coordinator, device = panel
    device.status = 401
    with patch(
        "custom_components.hombee.air_panel.monotonic", return_value=10
    ) as clock:
        await coordinator.async_refresh()
        assert coordinator.health == "unsupported"
        assert coordinator.last_update_success
        device.batches.clear()
        clock.return_value = 15
        await coordinator.async_refresh_critical()
        assert not device.batches
        device.status = 200
        clock.return_value = 21
        await coordinator.async_refresh_critical()
        await coordinator.async_refresh_critical()
        assert len(device.batches) == 2
        assert "UnitWorkPermit" in coordinator.data
        assert "AIN_RoomTemp.Enabled" not in coordinator.data


async def test_oversized_csv_drops_previous_values(panel):
    coordinator, device = panel
    await coordinator.async_refresh()
    device.extra = "x" * 32769
    await coordinator.async_refresh()
    assert not coordinator.data
    assert not coordinator.last_update_success
    assert coordinator.groups["alarms"].error == "oversized"


async def test_background_poll_lifetime_without_entities(hass, panel):
    coordinator, device = panel
    device.wait = asyncio.Event()
    # Discovery can hang indefinitely on an HTTP host with no CSV support.
    async with asyncio.timeout(1):
        await coordinator.async_start()
        assert device.batches
        assert coordinator.health == "pending"
        await coordinator.entry._async_process_on_unload(hass)
    assert not coordinator._poller._listeners
    assert not coordinator.entry._background_tasks


async def test_concurrent_safety_refresh_issues_one_pair(panel):
    coordinator, device = panel
    await asyncio.gather(*(coordinator.async_refresh_critical() for _ in range(5)))
    assert len(device.batches) == 2
    assert coordinator.last_update_success


async def test_commit_refresh_observes_revoked_permit_inside_cache_window(panel):
    coordinator, device = panel
    await coordinator.async_refresh_critical()
    assert coordinator.data["UnitWorkPermit"] == 1
    device.values["UnitWorkPermit"] = 0
    await coordinator.async_refresh_critical(force=True)
    assert coordinator.data["UnitWorkPermit"] == 0
    assert len(device.batches) == 4


async def test_upgrade_does_not_forget_permits_during_panel_outage(hass, panel):
    coordinator, device = panel
    device.status = 503
    entry = coordinator.entry
    hass.config_entries.async_update_entry(entry, options={"panel_diagnostics": True})
    await coordinator.async_start()
    await hass.async_block_till_done()
    assert "panel_diagnostics" not in entry.options
    assert not coordinator.last_update_success
    restarted = AirPanelCoordinator(hass, entry)
    await restarted.async_start()
    await hass.async_block_till_done()
    assert not restarted.last_update_success
    device.status = 200
    await restarted.async_refresh()
    assert restarted.last_update_success


async def test_logged_storage_failure_cannot_acknowledge_capabilities(hass, panel):
    coordinator, _ = panel
    hass.config_entries.async_update_entry(
        coordinator.entry, options={"panel_diagnostics": True}
    )
    with patch.object(coordinator._store, "async_save", return_value=None):
        await coordinator.async_start()
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert coordinator.entry.options["panel_diagnostics"]
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    await coordinator._store.async_remove()
    reopened = AirPanelCoordinator(hass, coordinator.entry)
    await reopened.async_start()
    assert not reopened.last_update_success


async def test_old_reading_is_rejected_even_with_frozen_wall_time(panel):
    coordinator, _ = panel
    await coordinator.async_refresh()
    with patch(
        "custom_components.hombee.air_panel_transport.monotonic",
        return_value=float("inf"),
    ):
        assert not coordinator.last_update_success
        assert coordinator.data == {}


@pytest.mark.parametrize(
    ("enabled", "value", "expected"), [(1, 0, 0), (1, 1, 1), (0, 0, None), (1, 2, None)]
)
async def test_hepa_pair_retry_needs_both_valid_fields(panel, enabled, value, expected):
    coordinator, device = panel
    flag = "DIN_HepaFiltr1.Enabled"
    contact = "DIN_HepaFiltr1.Val"
    pair = {flag, contact}
    device.values.update({flag: 1, contact: 2})
    read = coordinator._read

    async def report(group):
        if group.names == pair:
            device.values.update({flag: enabled, contact: value})
        await read(group)

    with patch.object(coordinator, "_read", report):
        await coordinator.async_refresh()
    assert device.batches[-1] == pair
    assert len(device.batches) == 9
    assert coordinator.data.get(contact) == expected
    group = coordinator.groups["hepa"]
    assert (contact in group.invalid) == (expected is None)
    assert coordinator.data["DIN_HepaFiltr2.Val"] == 0
    assert coordinator.last_update_success


async def test_conflicting_hepa_fails_closed_without_stale_contact(panel):
    coordinator, device = panel
    name = "DIN_HepaFiltr1.Val"
    device.values["DIN_HepaFiltr1.Enabled"] = 1
    await coordinator.async_refresh()
    assert coordinator.data[name] == 0
    device.extra = f"{name},1\n"
    await coordinator.async_refresh()
    assert name not in coordinator.data
    assert coordinator.groups["hepa"].status == "partial"
    assert coordinator.groups["filters"].status == "ok"
    device.extra = ""
    await coordinator.async_refresh()
    assert coordinator.data[name] == 0


async def test_active_scan_polls_only_extra_filter_groups(panel):
    coordinator, device = panel
    await coordinator.async_refresh()
    device.batches.clear()
    coordinator.filter_scan_until = coordinator.hass.loop.time() + 25
    await coordinator._poll()
    assert device.batches == [
        coordinator.groups[key].names for key in ("filters", "hepa")
    ]
    coordinator.filter_scan_until = 0
    device.batches.clear()
    await coordinator._poll()
    assert not device.batches


async def test_hepa_retry_never_publishes_an_intermediate_gap(panel):
    coordinator, device = panel
    flag = "DIN_HepaFiltr1.Enabled"
    contact = "DIN_HepaFiltr1.Val"
    device.values[flag] = 1
    await coordinator.async_refresh()
    initial = coordinator.groups["hepa"].updated_at
    device.values[contact] = 2
    read = coordinator._read
    seen = []

    async def report(group):
        if group.names == {flag, contact}:
            seen.append(
                (coordinator.data.get(contact), coordinator.groups["hepa"].updated_at)
            )
            device.values[contact] = 1
        await read(group)

    with patch.object(coordinator, "_read", report):
        await coordinator.async_refresh()
    assert seen == [(0, initial)]
    assert coordinator.data[contact] == 1
    await coordinator._read_hepa(coordinator.hass.loop.time() - 1)
    assert contact not in coordinator.data
    assert coordinator.groups["hepa"].error == "timeout"


@pytest.mark.parametrize(
    "index,alias", [(0, "Al_PC1Alarm.Active"), (-1, "Al_LampUVAlarm.Active")]
)
async def test_pc1_alarm_discovery_and_restart(hass, panel, index, alias):
    coordinator, device = panel
    for point in PANEL_ALARMS:
        del device.values[point.variable]
    device.values.update({"Al_PC1Alarm.Active": 0, "Al_LampUVAlarm.Active": 0})
    device.values[alias] = 1
    await coordinator.async_refresh()
    assert coordinator.health == "ok"
    assert coordinator.value(PANEL_ALARMS[index]) == 1
    assert (
        panel_interlock({"panel_" + k: v for k, v in coordinator.data.items()})
        == "panel_alarm"
    )
    for point in PANEL_ALARMS[1:4]:
        assert coordinator.value(point) is None
    device.batches.clear()
    device.values[alias] = 0
    await coordinator.async_refresh_critical(force=True)
    assert len(device.batches) == 2
    assert coordinator.value(PANEL_ALARMS[index]) == 0
    assert alias in device.batches[0]
    del device.values[alias]
    restored = AirPanelCoordinator(hass, coordinator.entry)
    await restored.async_start()
    await hass.async_block_till_done()
    assert alias in restored.known
    assert restored.value(PANEL_ALARMS[index]) is None
    assert not restored.last_update_success


async def test_no_alias_substitution_for_lost_or_invalid_safety_capability(panel):
    coordinator, device = panel
    await coordinator.async_refresh()
    device.values["Al_PC1Alarm.Active"] = 0
    del device.values["Al_BPC_Alarm.Active"]
    await coordinator.async_refresh_critical(force=True)
    assert not coordinator.last_update_success
    assert coordinator.value(PANEL_ALARMS[0]) is None


async def test_invalid_alias_fails_closed_even_on_first_discovery(panel):
    coordinator, device = panel
    del device.values["Al_LampUV.Active"]
    device.values["Al_LampUVAlarm.Active"] = 0
    device.extra = "Al_LampUVAlarm.Active,1\n"
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.value(PANEL_ALARMS[-1]) is None
    assert "Al_LampUVAlarm.Active" in coordinator.groups["alarms"].invalid


async def test_multiple_pc_contacts_are_aggregated_without_service_counters(panel):
    coordinator, device = panel
    for point in PANEL_ALARMS[:-1]:
        del device.values[point.variable]
    faults = {f"Al_PC{n}Alarm.Active": 0 for n in range(1, 4)}
    device.values.update(faults)
    device.values["Al_PC2Defrost.Active"] = 1
    device.values["Al_LampUVWorkHrs.Active"] = 1
    await coordinator.async_refresh()
    assert coordinator.health == "ok"
    assert coordinator.value(PANEL_ALARMS[0]) == 0
    device.values["Al_PC3Alarm.Active"] = 1
    await coordinator.async_refresh_critical(force=True)
    assert coordinator.value(PANEL_ALARMS[0]) == 1
    assert (
        panel_interlock({"panel_" + k: v for k, v in coordinator.data.items()})
        == "panel_alarm"
    )
    del device.values["Al_PC3Alarm.Active"]
    await coordinator.async_refresh_critical(force=True)
    assert coordinator.value(PANEL_ALARMS[0]) is None
    assert not coordinator.last_update_success
