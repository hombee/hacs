"""Building adaptation, local HA weather and prospective forecast checks."""

import json
from datetime import UTC, datetime
from math import nan, sin, tau
from unittest.mock import patch

import pytest
from astral import Observer
from homeassistant.core import SupportsResponse
from test_air_optimizer import sample

from custom_components.hombee.autopilot.weather import (
    WeatherCache,
    _quarters,
    _solar,
    _wind,
    current_conditions,
)
from custom_components.hombee.intelligence.forecast_quality import (
    HORIZONS,
    metrics,
    update_quality,
)
from custom_components.hombee.intelligence.inputs import quarter_forecast
from custom_components.hombee.intelligence.model import estimate, weather_rate
from custom_components.hombee.intelligence.optimizer import decide


def _simulate(slow, exchange=0.3, gains=0.25, loss=0.0008):
    """Unobserved thermal mass and repeating heat/cool cycles over ten days."""
    model = {}
    air = mass = 21.0
    for i in range(12 * 24 * 10):
        h = i / 12
        sun = max(0, 800 * sin(tau * (h - 6) / 24))
        wind = 4 + 3 * sin(tau * h / 7)
        outside = 7 + 6 * sin(tau * h / 24)
        supply = air + (17 if h % 12 < 5 else -4)
        model, fault = estimate(
            sample(
                now=i * 300,
                temperature=air,
                outdoor_temperature=outside,
                supply_temperature=supply,
                wind_m_s=wind,
                solar_estimate_w_m2=sun,
            ),
            model,
        )
        assert not fault
        slope = (
            (0.025 + wind * loss) * (outside - air)
            + 0.055 * (supply - air)
            + 0.15
            + exchange * (mass - air)
            + gains * sun / 1000
        )
        mass += slow * (air - mass) / 12
        air += slope / 12
    return model


def test_identifies_inertia_and_weather_response():
    slow = _simulate(0.015)
    fast = _simulate(0.11)
    assert slow["response"][1] < 0.042
    assert fast["response"][1] > 0.048
    exposed = _simulate(0.045, 0.5, 0.5, 0.002)
    exchange, _, solar, wind = exposed["response"]
    assert 0.35 < exchange <= 0.6
    assert 0.35 < solar <= 1.5
    assert 0.001 < wind <= 0.004
    # A gap reanchors the state but keeps the learned coefficients.
    reset, fault = estimate(sample(now=1_000_000), json.loads(json.dumps(exposed)))
    assert not fault
    assert reset["response"] == exposed["response"]
    assert reset["mass_sensitivity"] == 0
    assert reset["updates"] == exposed["updates"]


def test_old_models_missing_weather_and_suspect_measurements():
    old = {"physics": [0.02, 0.04, 0.2], "updates": 50}
    model, _ = estimate(sample(), old)
    assert model["physics"] == old["physics"]
    assert model["response"] == [0.3, 0.045, 0.25, 0.0008]
    for i in range(1, 20):
        model, _ = estimate(
            sample(now=10000 + i * 180, wind_m_s=nan, solar_estimate_w_m2=True), model
        )
    assert model["response"][2:] == [0.25, 0.0008]
    rejected, fault = estimate(sample(now=model["now"] + 180, temperature=25), model)
    assert fault == "unexpected_temperature_change"
    assert rejected["response"] == model["response"]
    assert rejected["updates"] == model["updates"]
    assert rejected["mass_sensitivity"] == 0
    json.dumps(rejected, allow_nan=False)


def test_past_measurements_only_and_signed_weather_effect():
    model, _ = estimate(sample(wind_m_s=4, solar_estimate_w_m2=800), {})
    first, _ = estimate(sample(now=10180), model)
    second, _ = estimate(sample(now=10180, wind_m_s=10, solar_estimate_w_m2=0), model)
    assert first["response"] == second["response"] != model["response"]
    r = model["response"]
    assert weather_rate(r, -10, 0, 4) < 0 < weather_rate(r, 10, 0, 4)
    assert weather_rate(r, 0, 800, 0) == pytest.approx(0.2)
    assert weather_rate(r, 10, 1300, 70) == weather_rate(r, 10, 1000, 15)


@pytest.mark.parametrize("hour", HORIZONS)
def test_forecast_scored_once_across_restart_and_replans(hour):
    data = sample(now=10000.25, forecast=[{"start": 9900, "wind_m_s": 4}])
    decision, model = decide(data, {})
    prediction = decision["diagnostics"][f"forecast_temperature_{hour}h_c"]
    assert metrics(model, hour) == {"samples": 0}
    assert (
        model["forecast_quality"]["pending"][0][HORIZONS.index(hour) + 1] == prediction
    )
    end = data["now"] + 3600 * hour
    _, model = decide(sample(now=end - 1), model)
    assert metrics(model, hour)["samples"] == 0
    decision, model = decide(sample(now=end + 1), json.loads(json.dumps(model)))
    assert metrics(model, hour)["samples"] == 1
    assert decision["diagnostics"][f"forecast_{hour}h_bias_c"] == round(
        prediction - 21, 3
    )
    _, again = decide(sample(now=end + 30), model)
    assert metrics(again, hour) == metrics(model, hour)


def test_quality_missing_deadlines_invalid_state_faults_and_bounded_history():
    model = {
        "forecast_quality": {
            "pending": [None, [True, 0, 1, 2, 3], [0, nan, 0, 0, 0]],
            "1": [4, nan, 0, 0],
        }
    }
    predictions = dict.fromkeys(HORIZONS, 22)
    for i in range(100):
        actual = 20 if i % 2 else 23
        model = {
            "forecast_quality": update_quality(
                model, 100000 + i * 3600, actual, predictions
            )
        }
    for h in HORIZONS:
        assert metrics(model, h)["samples"] == 100 - h
    assert metrics(model, 24) == {
        "samples": 76,
        "bias_c": 0.5,
        "mae_c": 1.5,
        "rmse_c": 1.581,
    }
    assert len(model["forecast_quality"]["pending"]) == 24
    skipped = update_quality(model, 100000 + 100 * 3600 + 301, 21, predictions)
    assert skipped["1"] == model["forecast_quality"]["1"]
    _, hold = decide(sample(window_open=True), model)
    assert metrics(hold, 24) == metrics(model, 24)
    assert not hold["forecast_quality"].get("pending")
    json.dumps(hold, allow_nan=False)


def test_plan_uses_solar_and_wind_independently_of_pv():
    def future(**row):
        result, _ = decide(sample(hvac_mode="fan_only", forecast=[row] * 24), {})
        return result["diagnostics"]["forecast_temperature_3h_c"]

    assert future(wind_m_s=8) < future() < future(solar_estimate_w_m2=800)
    assert (
        future() == future(solar_kw=8) == future(wind_m_s=-1, solar_estimate_w_m2=nan)
    )


def test_solar_and_wind_units():
    observer = Observer(52, 17)
    noon = datetime(2026, 6, 21, 11, tzinfo=UTC).timestamp()
    assert _solar(observer, noon + 43200, 0) == 0
    assert 0 < _solar(observer, noon, 100) < _solar(observer, noon, 0) < 1100
    assert _solar(observer, noon, nan) is None
    assert _wind({"wind_speed": 36}, "km/h") == 10
    assert _wind({"wind_speed": 10}, "mph") == pytest.approx(4.47, abs=0.002)
    assert _wind({"wind_speed": 10}, "unknown") is None
    assert _wind({"wind_speed": True}, "m/s") is None


async def test_local_hourly_cache_and_independent_current_observations(hass):
    cache = WeatherCache(hass)
    attrs = {
        "supported_features": 3,
        "temperature_unit": "°C",
        "wind_speed_unit": "km/h",
        "wind_speed": 18,
        "cloud_coverage": 50,
    }
    hass.states.async_set("weather.home", "cloudy", attrs)
    entity = hass.states.get("weather.home")
    now = entity.last_reported.timestamp()
    start = int(now // 900) * 900
    point = {
        "datetime": datetime.fromtimestamp(start, UTC).isoformat(),
        "wind_speed": 36,
        "temperature": 12,
        "cloud_coverage": 80,
    }
    assert current_conditions(hass, now)["wind_m_s"] == 5
    assert current_conditions(hass, now + 7201) == {}
    assert _quarters(hass, entity, [None, {}, {"datetime": "2026-01-01"}], now) == {}
    calls = []

    async def weather(call):
        calls.append(call.data["type"])
        if len(calls) > 1:
            raise TimeoutError
        return {"weather.home": {"forecast": [point]}}

    hass.services.async_register(
        "weather", "get_forecasts", weather, supports_response=SupportsResponse.ONLY
    )
    assert cache.local(now) == []
    await hass.async_block_till_done(wait_background_tasks=True)
    await cache.refresh()
    assert calls == ["hourly"]
    rows = cache.local(now)
    assert len(rows) == 4
    slots = quarter_forecast(
        [{"start": point["datetime"], "pvKw": 4}, *rows], None, now
    )
    assert slots[0]["solar_kw"] == 4
    assert 0 <= slots[0]["solar_estimate_w_m2"] <= 1100
    assert slots[0]["wind_m_s"] == 10
    assert slots[0]["outdoor_temperature"] == 12
    with patch(
        "custom_components.hombee.autopilot.weather.time", return_value=now + 901
    ):
        await cache.refresh()
        assert cache.rows == {}
    hass.states.async_set("weather.another", "cloudy", attrs)
    assert cache.local(now) == []
    assert current_conditions(hass, now) == {}
