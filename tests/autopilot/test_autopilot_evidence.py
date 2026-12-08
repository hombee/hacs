"""Automatic measured evidence survives restarts and preserves unknowns."""

import copy
import unittest
from datetime import datetime

from .ha_autopilot_support import load

EvidenceCollector = load("evidence").EvidenceCollector
normalized_forecast = load("forecast").normalized_forecast


def snapshot(at, heat=10, imported=20, room=20):
    return {
        "at": at,
        "time_zone": "Europe/Warsaw",
        "currency": "PLN",
        "has_pv": True,
        "has_storage": True,
        "has_ev": True,
        "has_climate": True,
        "import_kwh": imported,
        "export_kwh": 5,
        "import_meter": "sensor.import",
        "export_meter": "sensor.export",
        "outdoor_c": 5,
        "rooms": {"zone": room},
        "zones": {
            "zone": {
                "mode": "heating",
                "room_c": room,
                "heat_kwh": heat,
                "heat_meter": "sensor.zone_heat",
                "electrical_kwh": heat / 3,
                "electrical_meter": "sensor.zone_electric",
            }
        },
        "tariff": {"end": 1800, "buy": 1.2, "sell": 0.5, "evidence_id": "real_tariff"},
    }


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.collector = EvidenceCollector(self.state, "site")

    def interval(self, final=None):
        for at in range(900, 1801, 30):
            row = snapshot(
                at,
                heat=10 + (at - 900) / 900,
                imported=20 + (at - 900) / 900,
                room=20 + (at - 900) / 1800,
            )
            if at == 1800 and final:
                final(row)
            self.collector.observe(row)

    def test_automatic_zone_meter_evidence_contains_actual_energy_and_temperature(self):
        self.interval()
        pending = self.collector.state["pending"]
        thermal = next(
            item["payload"] for item in pending if item["route"] == "/thermal"
        )
        observation = thermal["observations"][0]
        self.assertEqual(observation["deliveredThermalKwh"], 1)
        self.assertAlmostEqual(observation["electricalKwh"], 1 / 3)
        self.assertEqual(observation["outdoorC"], 5)
        self.assertEqual(
            (observation["roomStartC"], observation["roomEndC"]), (20, 20.5)
        )
        self.assertEqual(
            thermal["deliverySource"],
            {
                "kind": "zone-meter",
                "meterId": "sensor.zone_heat",
                "electricalMeterId": "sensor.zone_electric",
            },
        )

    def test_report_has_metered_actual_cost_and_unavailable_baseline(self):
        self.interval()
        report = next(
            item["payload"]
            for item in self.collector.state["pending"]
            if item["route"] == "/report"
        )
        self.assertEqual(report["baselineVersion"], "unavailable")
        self.assertTrue(
            all(value is None for value in report["baselineService"].values())
        )
        self.assertIsNone(report["actualService"]["evReadyByDeparture"])
        self.assertEqual(report["actualService"]["initialRoomC"], {"zone": 20})
        row = report["slices"][0]
        self.assertEqual(row["actualImportKwh"], 1)
        self.assertEqual(row["actualExportKwh"], 0)
        self.assertEqual(row["importPricePerKwh"], 1.2)
        self.assertIsNone(row["baselineImportKwh"])

    def test_collector_restart_retains_window_and_durable_outbox(self):
        self.collector.observe(snapshot(900))
        self.collector.observe(snapshot(930))
        resumed = EvidenceCollector(copy.deepcopy(self.state), "site")
        for at in range(960, 1801, 30):
            resumed.observe(snapshot(at, heat=11 if at == 1800 else 10))
        self.assertEqual(len(resumed.state["pending"]), 2)
        self.assertEqual(
            resumed.state["pending"][-1]["payload"]["observations"][0]["startMs"],
            900000,
        )

    def test_outage_never_stretches_gap_into_calibration(self):
        self.collector.observe(snapshot(900))
        self.collector.observe(snapshot(1800, heat=100))
        self.assertFalse(self.collector.state["pending"])
        for at in range(1830, 2701, 30):
            self.collector.observe(snapshot(at, heat=100 + (at - 1800) / 900))
        thermal = self.collector.state["pending"][-1]["payload"]["observations"][0]
        self.assertEqual(thermal["startMs"], 1800000)
        self.assertEqual(thermal["deliveredThermalKwh"], 1)

    def test_missing_delivered_meter_does_not_derive_heat_from_cop(self):
        for at in range(900, 1801, 30):
            row = snapshot(at)
            row["zones"]["zone"]["heat_kwh"] = None
            row["zones"]["zone"]["heat_meter"] = None
            self.collector.observe(row)
        self.assertEqual(
            [item["route"] for item in self.collector.state["pending"]], ["/report"]
        )

    def test_mid_interval_sensor_gap_and_mode_change_discard_thermal_evidence(self):
        for at in range(900, 1801, 30):
            row = snapshot(at)
            if at == 1200:
                row["zones"] = {}
            self.collector.observe(row)
        self.assertFalse(
            any(item["route"] == "/thermal" for item in self.collector.state["pending"])
        )

    def test_meter_reset_never_becomes_negative_or_zero_usage(self):
        self.interval(lambda row: row.update(import_kwh=1))
        report = self.collector.state["pending"][0]["payload"]
        self.assertIsNone(report["slices"][-1]["actualImportKwh"])

    def test_price_boundary_uncertainty_is_explicitly_unpriced(self):
        for at in range(905, 1806, 30):
            self.collector.observe(snapshot(at, imported=20 + at / 3600))
        report = self.collector.state["pending"][0]["payload"]
        self.assertIsNone(report["slices"][-1]["importPricePerKwh"])
        self.assertEqual(report["slices"][-1]["tariffEvidenceId"], "")
        self.assertEqual(report["slices"][0]["importPricePerKwh"], 1.2)
        self.assertGreater(
            report["slices"][0]["endMs"] - report["slices"][0]["startMs"], 800000
        )

    def test_partial_executor_scope_never_submits_whole_house_report(self):
        for at in range(900, 1801, 30):
            row = snapshot(at, heat=10 + (at - 900) / 900)
            row["complete_scope"] = False
            self.collector.observe(row)
        self.assertEqual(
            [item["route"] for item in self.collector.state["pending"]], ["/thermal"]
        )

    def test_missing_configured_zone_is_null_service_not_partial_equivalence(self):
        for at in range(900, 1801, 30):
            row = snapshot(at)
            row["zone_ids"] = ["zone", "missing_zone"]
            self.collector.observe(row)
        report = self.collector.state["pending"][0]["payload"]
        self.assertIsNone(report["actualService"]["initialRoomC"])
        self.assertIsNone(report["actualService"]["terminalRoomC"])

    def test_observed_comfort_and_vehicle_departure_metrics_accumulate(self):
        for at in range(900, 1801, 30):
            row = snapshot(at, room=22)
            row["zone_ids"] = ["zone"]
            row["comfort_bounds"] = {"zone": {"min_c": 19, "max_c": 21}}
            row["vehicle_ids"] = ["vehicle"]
            row["vehicles"] = {
                "vehicle": {
                    "connection_id": "plug",
                    "energy_kwh": 5 + (at - 900) / 900,
                    "departure_at": 1790,
                    "target_energy_kwh": 5.9,
                }
            }
            self.collector.observe(row)
        report = next(
            item["payload"]
            for item in self.collector.state["pending"]
            if item["route"] == "/report"
        )
        actual = report["actualService"]
        self.assertAlmostEqual(actual["comfortDegreeHours"], 0.25)
        self.assertAlmostEqual(actual["comfortViolationHours"], 0.25)
        self.assertAlmostEqual(actual["deliveredEvKwh"]["vehicle"], 1)
        self.assertEqual(actual["evReadyByDeparture"], {"vehicle": True})
        self.assertEqual(actual["initialEvKwh"], {"vehicle": 5})
        self.assertEqual(actual["terminalEvKwh"], {"vehicle": 6})

    def test_forecasts_require_real_finite_utc_quarter_hour_values(self):
        row = {
            "start": "2026-11-08T12:00:00Z",
            "buyPrice": -0.1,
            "sellPrice": 0.1,
            "baseLoadKw": 1,
            "pvKw": 2,
            "outdoorTemperatureC": 5,
        }
        now = datetime.fromisoformat("2026-11-08T12:00:00+00:00").timestamp()
        self.assertEqual(normalized_forecast([row], now)[0]["buyPrice"], -0.1)
        for change in (
            {"buyPrice": float("nan")},
            {"start": "2026-11-08T12:01:00Z"},
            {"pvKw": -1},
        ):
            with self.assertRaises(ValueError):
                normalized_forecast([{**row, **change}], now)
        with self.assertRaises(KeyError):
            normalized_forecast(
                [{key: value for key, value in row.items() if key != "buyPrice"}], now
            )


if __name__ == "__main__":
    unittest.main()
