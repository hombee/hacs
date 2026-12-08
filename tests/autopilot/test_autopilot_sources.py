"""Common real HA tariff/solar sources need no hand-written forecast JSON."""

import unittest

from .ha_autopilot_support import RejectedError, load

sources = load("sources")


class SourcesTest(unittest.TestCase):
    def test_nordpool_today_tomorrow_keeps_real_prices_and_mwh_units(self):
        attrs = {
            "currency": "PLN",
            "unit_of_measurement": "PLN/MWh",
            "raw_today": [
                {
                    "start": "2026-11-08T12:00:00+00:00",
                    "end": "2026-11-08T13:00:00+00:00",
                    "value": 450,
                }
            ],
            "raw_tomorrow": [
                {
                    "start": "2026-11-09T12:00:00+00:00",
                    "end": "2026-11-09T13:00:00+00:00",
                    "value": -20,
                }
            ],
        }
        rows = sources.prices(attrs, "PLN", "currency_per_mwh")
        self.assertEqual([row[2] for row in rows], [0.45, -0.02])
        with self.assertRaisesRegex(RejectedError, "MWh"):
            sources.prices(attrs, "PLN", "currency_per_kwh")
        with self.assertRaisesRegex(RejectedError, "currency"):
            sources.prices(attrs, "EUR", "currency_per_mwh")

    def test_common_price_map_and_missing_future_prices_are_not_extrapolated(self):
        rows = sources.prices(
            {"prices": {"1970-01-01T00:15:00Z": 0.7}}, "PLN", "currency_per_kwh"
        )
        forecast = sources.build_forecast(
            rows, [], [], base_kw=0.5, outdoor_c=5, now=1000, has_pv=False, fixed_sell=0
        )
        self.assertEqual(len(forecast), 1)
        self.assertEqual(forecast[0]["buyPrice"], 0.7)
        self.assertEqual(forecast[0]["pvKw"], 0)
        self.assertEqual(forecast[0]["baseLoadKw"], 0.5)

    def test_pv_home_without_solar_forecast_is_incomplete(self):
        self.assertEqual(
            sources.build_forecast(
                [(900, 1800, 1)],
                [],
                [],
                base_kw=0.5,
                outdoor_c=5,
                now=1000,
                has_pv=True,
                fixed_sell=0.4,
            ),
            [],
        )

    def test_fixed_actual_contract_rates_supply_exactly_96_slots_without_sensor(self):
        buy, sell = sources.fixed_tariff(0.83, 0.17, 1000)
        rows = sources.build_forecast(
            buy, sell, [], base_kw=0.7, outdoor_c=5, now=1000, has_pv=False
        )
        self.assertEqual(len(rows), 96)
        self.assertEqual({row["buyPrice"] for row in rows}, {0.83})
        self.assertEqual({row["sellPrice"] for row in rows}, {0.17})
        self.assertEqual({row["pvKw"] for row in rows}, {0})
        self.assertEqual(rows[0]["start"], "1970-01-01T00:15:00Z")
        self.assertEqual(rows[-1]["start"], "1970-01-02T00:00:00Z")

    def test_fixed_contract_never_supplies_missing_or_nonfinite_prices(self):
        for value in (None, float("nan"), float("inf")):
            with self.assertRaises(RejectedError):
                sources.fixed_tariff(value, 0, 1000)
        buy, sell = sources.fixed_tariff(0.83, 0, 1000)
        self.assertEqual(
            sources.build_forecast(
                buy, sell, [], base_kw=0.7, outdoor_c=5, now=1000, has_pv=True
            ),
            [],
        )

    def test_solcast_and_forecast_solar_units(self):
        solcast = sources.solar(
            {
                "detailedForecast": [
                    {"period_start": "1970-01-01T00:15:00Z", "pv_estimate": 2.5}
                ]
            }
        )
        solar = sources.solar({"watts": {"1970-01-01T00:15:00Z": 2500}})
        self.assertEqual(sources.value_at(solcast, 1000), 2.5)
        self.assertEqual(sources.value_at(solar, 1000), 2.5)


if __name__ == "__main__":
    unittest.main()
