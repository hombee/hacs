"""Safety simulation of persistent HA execution, leases and retained demand."""

import copy
import unittest

from .ha_autopilot_support import (
    Executor,
    Mapping,
    RejectedError,
    SimulatedPort,
    action,
    climate,
    ev,
    plan,
)


class ExecutorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.port = SimulatedPort()
        self.port.set("ev", "ev_current", 0)
        self.port.set("ev", "power_kw", 0)
        self.port.set("climate", "climate_temperature", 20)
        self.port.set("climate", "climate_mode", "heat")
        self.port.set("climate", "power_kw", 0.3)
        self.engine = Executor(self.port, "site", "executor", [ev(), climate()])

    async def test_combined_budget_includes_other_chargers_and_pending_writes(
        self,
    ):
        self.port.set("other", "ev_current", 6)
        self.port.set("other", "power_kw", 1.38)
        engine = Executor(self.port, "site", "executor", [ev(), ev("other")])
        charge = action(value=6)
        charge.update(max_combined_charging_kw=2.0, charging_device_ids=["ev", "other"])
        result = await engine.execute(plan(charge))
        self.assertEqual(result[0]["status"], "failed")
        self.assertIn("Combined charging", result[0]["message"])
        self.assertEqual(self.port.writes, [])
        self.port.set("other", "power_kw", 0)
        self.port.set("other", "ev_current", 0)
        charge = action(value=6)
        charge.update(max_combined_charging_kw=2.0, charging_device_ids=["ev", "other"])
        other = action(device="other", value=6)
        other.update(max_combined_charging_kw=2.0, charging_device_ids=["ev", "other"])
        result = await engine.execute(plan(charge, other, sequence=2))
        self.assertEqual(result[0]["status"], "verified")
        self.assertEqual(result[1]["status"], "failed")
        self.assertIn("Combined charging", result[1]["message"])

    async def test_reconnect_reconciles_durable_action_without_replay(self):
        payload = plan(action())
        self.assertEqual((await self.engine.execute(payload))[0]["status"], "verified")
        restarted = Executor(
            self.port, "site", "executor", [ev()], copy.deepcopy(self.port.saved)
        )
        self.assertEqual((await restarted.execute(payload))[0]["status"], "verified")
        self.assertEqual(len(self.port.writes), 1)

    async def test_ambiguous_write_is_not_retried_after_restart(self):
        self.port.commit = False
        payload = plan(action())
        self.assertEqual((await self.engine.execute(payload))[0]["status"], "failed")
        restarted = Executor(
            self.port, "site", "executor", [ev()], copy.deepcopy(self.port.saved)
        )
        self.assertEqual((await restarted.execute(payload))[0]["status"], "failed")
        self.assertEqual(len(self.port.writes), 1)
        self.assertIn("ev", restarted.state["reservations"])

    async def test_reductions_precede_increases_and_failure_blocks_them(self):
        self.port.set("ev", "ev_current", 16)
        self.port.fail_device = "ev"
        results = await self.engine.execute(
            plan(action("climate", "climate_temperature", 21), action(value=0))
        )
        self.assertEqual(self.port.writes, [("ev", "ev_current", 0)])
        self.assertEqual([r["status"] for r in results], ["failed", "failed"])

    async def test_reduction_works_with_stale_site_meter(self):
        self.port.site_data["updated_at"] = 1
        self.port.set("ev", "ev_current", 16)
        self.assertEqual(
            (await self.engine.execute(plan(action(value=6))))[0]["status"], "verified"
        )

    async def test_readback_failure_never_releases_capacity(self):
        self.port.set("ev", "ev_current", 16)
        self.port.commit = False
        results = await self.engine.execute(
            plan(action(value=0), action("climate", "climate_temperature", 21))
        )
        self.assertEqual([r["status"] for r in results], ["failed", "failed"])
        self.assertEqual(len(self.port.writes), 1)

    async def test_local_phase_limit_blocks_below_total_limit(self):
        self.port.site_data["phase_headroom_amps"][0] = 5
        result = (await self.engine.execute(plan(action())))[0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("phase", result["message"])
        self.assertFalse(self.port.writes)

    async def test_stale_meter_and_device_power_block_increases(self):
        for stale in ("meter", "device"):
            self.port.site_data["updated_at"] = 900 if stale == "meter" else 1000
            self.port.set("ev", "power_kw", 0, age=100 if stale == "device" else 0)
            result = (
                await self.engine.execute(
                    plan(action(), sequence=1 if stale == "meter" else 2)
                )
            )[0]
            self.assertEqual(result["status"], "failed")
        self.assertFalse(self.port.writes)

    async def test_unknown_retained_draw_consumes_capacity_after_restart(self):
        self.port.site_data["headroom_kw"] = 2
        self.assertEqual(
            (await self.engine.execute(plan(action())))[0]["status"], "verified"
        )
        self.port.set("ev", "power_kw", None, available=False)
        self.port.fail_device = "ev"
        restarted = Executor(
            self.port,
            "site",
            "executor",
            [ev(), climate()],
            copy.deepcopy(self.port.saved),
        )
        result = (
            await restarted.execute(
                plan(action("climate", "climate_temperature", 21), action(), sequence=2)
            )
        )[0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("headroom", result["message"])

    async def test_two_increases_cannot_spend_same_meter_headroom(self):
        other = ev("second")
        self.engine = Executor(self.port, "site", "executor", [ev(), other])
        self.port.set("second", "ev_current", 0)
        self.port.set("second", "power_kw", 0)
        self.port.site_data["headroom_kw"] = 2
        results = await self.engine.execute(plan(action(), action("second")))
        self.assertEqual([r["status"] for r in results], ["verified", "failed"])

    async def test_hvac_increase_requires_meter_and_electrical_bound(self):
        self.port.site_data["safe"] = False
        result = (
            await self.engine.execute(
                plan(action("climate", "climate_temperature", 21))
            )
        )[0]
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.port.writes)

    async def test_shared_plant_zones_deduplicate_retained_demand(self):
        self.port.site_data["headroom_kw"] = 4
        mappings = [
            climate("one", plant_id="plant"),
            climate("two", plant_id="plant"),
            ev(),
        ]
        self.engine = Executor(self.port, "site", "executor", mappings)
        for name in ("one", "two"):
            self.port.set(name, "climate_temperature", 20)
            self.port.set(name, "climate_mode", "heat")
            self.port.set(name, "power_kw", 0)
        results = await self.engine.execute(
            plan(
                action("one", "climate_temperature", 21),
                action("two", "climate_temperature", 21),
                action(),
            )
        )
        self.assertEqual(
            [r["status"] for r in results], ["verified", "verified", "verified"]
        )

    async def test_expired_lease_and_wrong_executor_never_write(self):
        for field, value in (
            ("lease_expires_at", 999),
            ("executor_id", "other"),
            ("schema_version", 2),
        ):
            payload = plan(action())
            payload[field] = value
            with self.assertRaises(RejectedError):
                await self.engine.execute(payload)
        self.assertFalse(self.port.writes)

    async def test_payload_cannot_change_with_same_sequence(self):
        payload = plan(action())
        await self.engine.execute(payload)
        payload["actions"][0]["value"] = 16
        with self.assertRaisesRegex(RejectedError, "payload changed"):
            await self.engine.execute(payload)
        self.assertEqual(len(self.port.writes), 1)

    async def test_expiry_between_storage_and_write_blocks_command(self):
        def expire(state):
            if state["journal"]:
                self.port.time = 1200

        self.port.on_persist = expire
        result = (await self.engine.execute(plan(action())))[0]
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.port.writes)

    async def test_manual_change_survives_plan_renewal_and_fallback(self):
        payload = plan(action())
        await self.engine.execute(payload)
        self.port.set("ev", "ev_current", 12)
        result = (await self.engine.execute(payload))[0]
        self.assertEqual(result["status"], "manual")
        await self.engine.fallback()
        self.assertEqual(len(self.port.writes), 1)
        self.assertGreater(self.engine.state["manual"]["ev"], self.port.time)

    async def test_manual_override_requires_new_resume_and_blocks_old_reset(
        self,
    ):
        await self.engine.manual_override("ev")
        self.port.time = 1002
        self.port.site_data["updated_at"] = 1002
        self.port.set("ev", "ev_current", 0)
        self.port.set("ev", "power_kw", 0)
        payload = plan(action())
        payload.update(issued_at=1001, manual_resets={"ev": 1001})
        self.assertEqual((await self.engine.execute(payload))[0]["status"], "verified")
        self.assertNotIn("ev", self.engine.state["manual"])
        self.port.time = 1003
        await self.engine.manual_override("ev")
        self.assertEqual((await self.engine.execute(payload))[0]["status"], "manual")
        self.assertEqual(self.engine.state["manual_since"]["ev"], 1003)
        self.assertEqual(len(self.port.writes), 1)

    async def test_elapsed_time_alone_cannot_resume_manual_control(self):
        await self.engine.manual_override("ev")
        self.port.time += 86400
        self.assertGreater(self.engine.state["manual"]["ev"], self.port.now())

    async def test_expiry_stops_owned_ev_and_restores_native_temperature(self):
        await self.engine.execute(
            plan(action(), action("climate", "climate_temperature", 21))
        )
        self.port.time = 1061
        for key, sample in list(self.port.samples.items()):
            self.port.set(*key, sample.value)
        results = await self.engine.fallback()
        self.assertEqual([r["status"] for r in results], ["verified", "verified"])
        self.assertIn(("ev", "ev_current", 0), self.port.writes)
        self.assertIn(("climate", "climate_temperature", 20), self.port.writes)
        self.assertFalse(self.engine.state["owned"])

    async def test_native_protection_dwell_and_ventilation_are_preserved(self):
        self.port.set("climate", "protection", True)
        result = (
            await self.engine.execute(
                plan(action("climate", "climate_temperature", 21))
            )
        )[0]
        self.assertEqual(result["status"], "failed")
        self.port.set("climate", "protection", False)
        await self.engine.execute(
            plan(action("climate", "climate_temperature", 21), sequence=2)
        )
        result = (
            await self.engine.execute(
                plan(action("climate", "climate_temperature", 22), sequence=3)
            )
        )[0]
        self.assertIn("dwell", result["message"])
        result = (
            await self.engine.execute(
                plan(action("climate", "climate_mode", "off"), sequence=4)
            )
        )[0]
        self.assertEqual(result["status"], "failed")

    async def test_modbus_runtime_allowlist_and_raw_scaling_bounds(self):
        allowed = Mapping(
            "air",
            "air_register",
            "sensor.air_setpoint",
            True,
            {"address": 45, "hub": "air", "slave": 1},
        )
        self.port.set("air", "modbus_register", 3)
        executor = Executor(self.port, "site", "executor", [allowed])
        result = (await executor.execute(plan(action("air", "modbus_register", 1))))[0]
        self.assertEqual(result["status"], "verified")
        for address in (61, 62, 301, 1027):
            with self.assertRaises(RejectedError):
                Executor(
                    self.port,
                    "site",
                    "executor",
                    [
                        Mapping(
                            "bad",
                            "air_register",
                            "sensor.bad",
                            True,
                            {"address": address, "hub": "air", "slave": 1},
                        )
                    ],
                )
        coil = Mapping(
            "coil",
            "air_coil",
            "binary_sensor.co2",
            True,
            {"address": 1007, "hub": "air", "slave": 1},
        )
        self.port.set("coil", "modbus_coil", True)
        result = (
            await Executor(self.port, "site", "executor", [coil]).execute(
                plan(action("coil", "modbus_coil", False))
            )
        )[0]
        self.assertEqual(result["status"], "failed")

    async def test_solar_only_checks_actual_surplus_and_sheds_when_sun_disappears(self):
        self.port.site_data.update(import_kw=0, export_kw=3)
        request = action()
        request["solar_only"] = True
        self.assertEqual(
            (await self.engine.execute(plan(request)))[0]["status"], "verified"
        )
        self.port.site_data.update(import_kw=1, export_kw=0)
        result = await self.engine.enforce_local_safety()
        self.assertEqual(result[0]["status"], "verified")
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))
        # A renewed old plan cannot automatically undo the local safety stop.
        self.assertEqual(
            (await self.engine.execute(plan(request)))[0]["status"], "failed"
        )
        self.assertEqual(len(self.port.writes), 2)

    async def test_solar_only_cannot_enable_grid_charging(self):
        self.port.site_data.update(import_kw=0.5, export_kw=0)
        request = action()
        request["solar_only"] = True
        result = (await self.engine.execute(plan(request)))[0]
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.port.writes)

    async def test_local_stale_meter_stops_owned_ev_without_cloud(self):
        await self.engine.execute(plan(action()))
        self.port.site_data["safe"] = False
        results = await self.engine.enforce_local_safety()
        self.assertEqual(results[0]["status"], "verified")
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))

    async def test_native_fallback_demand_remains_reserved_until_metered(self):
        self.port.set("climate", "climate_temperature", 22)
        self.port.site_data["headroom_kw"] = 2
        self.assertEqual(
            (
                await self.engine.execute(
                    plan(action("climate", "climate_temperature", 20))
                )
            )[0]["status"],
            "verified",
        )
        self.port.time = 1061
        for key, sample in list(self.port.samples.items()):
            self.port.set(*key, sample.value)
        self.port.site_data["updated_at"] = self.port.time
        results = await self.engine.fallback()
        self.assertEqual(results[0]["status"], "verified")
        self.assertIn("climate", self.engine.state["reservations"])
        payload = plan(action(), sequence=2)
        payload["issued_at"] = 1061
        payload["lease_expires_at"] = 1100
        result = (await self.engine.execute(payload))[0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("headroom", result["message"])

    async def test_removed_plan_control_is_handed_back_immediately(self):
        await self.engine.execute(plan(action()))
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 6))
        await self.engine.execute(plan(sequence=2))
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))
        self.assertFalse(self.engine.state["owned"])

    async def test_vehicle_swap_stops_owned_charge_and_rejects_old_session(self):
        request = plan(action())
        await self.engine.execute(request)
        self.port.connection_id = "new-plug"
        await self.engine.enforce_local_safety()
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))
        result = (await self.engine.execute(request))[0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("physical plug session", result["message"])

    async def test_actual_energy_cap_stops_before_next_quarter_plan(self):
        request = action()
        request["stop_charging_energy_kwh"] = 1
        await self.engine.execute(plan(request))
        self.port.set("ev", "charging_energy_kwh", 1)
        await self.engine.enforce_local_safety()
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))
        self.assertEqual(
            (await self.engine.execute(plan(request)))[0]["status"], "failed"
        )

    async def test_soc_cap_stale_sensor_and_meter_reset_stop_conservatively(self):
        for mode in ("soc", "stale", "reset"):
            self.setUp()
            request = action()
            if mode == "soc":
                request.pop("stop_charging_energy_kwh")
                request["stop_soc_percent"] = 80
                self.port.set("ev", "soc_percent", 79)
            else:
                self.port.set("ev", "charging_energy_kwh", 5)
            self.assertEqual(
                (await self.engine.execute(plan(request)))[0]["status"], "verified"
            )
            if mode == "soc":
                self.port.set("ev", "soc_percent", 80)
            elif mode == "stale":
                self.port.set("ev", "charging_energy_kwh", 5, age=31)
            else:
                self.port.set("ev", "charging_energy_kwh", 0)
            await self.engine.enforce_local_safety()
            self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))

    async def test_minimum_current_and_wall_connector_are_not_controllable(self):
        result = (await self.engine.execute(plan(action(value=5))))[0]
        self.assertEqual(result["status"], "failed")
        with self.assertRaises(RejectedError):
            Executor(
                self.port, "site", "executor", [ev(adapter="tesla_wall_connector")]
            )
        with self.assertRaises(RejectedError):
            Executor(
                self.port,
                "site",
                "executor",
                [Mapping("unconfirmed", "climate", "climate.test")],
            )


if __name__ == "__main__":
    unittest.main()
