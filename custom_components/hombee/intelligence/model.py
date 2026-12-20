"""Small, serializable per-unit thermal model. Temperatures in °C, time in hours.

Two capacitances (air and building mass), two resistances (air to outdoors,
air to mass). Learn effective exchange rates and weather response from past
observations separately from the faster envelope, supply and gain estimates.
"""

from __future__ import annotations

from math import cos, exp, isfinite, sin, tanh, tau

AIR_TO_MASS = 0.30
MASS_TO_AIR = 0.045
# Prior, lower and upper bounds in inverse hours (free gains in K/h).
_PHYSICS = ((0.025, 0.002, 0.10), (0.055, 0.003, 0.15), (0.15, -0.5, 1.0))
# Effective exchange rates (1/h), solar gain (K/h per kW/m²) and extra
# envelope loss (1/h per m/s). No claim of absolute thermal capacity.
_RESPONSE = (
    (AIR_TO_MASS, 0.08, 0.6),
    (MASS_TO_AIR, 0.012, 0.12),
    (0.25, 0.0, 1.5),
    (0.0008, 0.0, 0.004),
)
_WEATHER = {"solar_estimate_w_m2": 1400, "wind_m_s": 75}
_RESIDUAL = ((0.0, -0.2, 0.2),) * 4


def clamp(value: float, lower: float, upper: float) -> float:
    return min(upper, max(lower, value))


def valid(value: object, lower: float, upper: float) -> bool:
    return type(value) in (float, int) and lower <= value <= upper and isfinite(value)


def _matrix(values: object, size: int) -> bool:
    return (
        isinstance(values, list)
        and len(values) == size
        and all(
            isinstance(row, list)
            and len(row) == size
            and all(valid(value, -100, 100) for value in row)
            for row in values
        )
    )


def _parameters(model: dict, key: str, bounds: tuple) -> list[float]:
    estimates = model.get(key)
    if (
        isinstance(estimates, list)
        and len(estimates) == len(bounds)
        and all(valid(x, b[1], b[2]) for x, b in zip(estimates, bounds, strict=True))
    ):
        return estimates
    return [b[0] for b in bounds]


def _rls(
    prior: list[float], matrix: list, features: tuple, error: float, bounds: tuple
) -> tuple[list[float], list[list[float]]]:
    """Projected recursive least squares with forgetting and a bounded covariance."""
    size = len(features)
    # Normalize coefficients by their feasible ranges before fitting.
    scale = [high - low for _, low, high in bounds]
    x = [v * s for v, s in zip(features, scale, strict=True)]
    if not _matrix(matrix, size):
        matrix = [[0.1 * (i == j) for j in range(size)] for i in range(size)]
    px = [sum(a * b for a, b in zip(row, x, strict=True)) for row in matrix]
    forgetting = 0.997
    innovation = sum(a * b for a, b in zip(x, px, strict=True))
    if innovation < 0:
        return prior, []
    gain = [v / (forgetting + innovation) for v in px]
    updated = [
        clamp(prior[i] + scale[i] * gain[i] * error, low, high)
        for i, (_, low, high) in enumerate(bounds)
    ]
    uncertainty = [
        [(v - gain[i] * px[j]) / forgetting for j, v in enumerate(row)]
        for i, row in enumerate(matrix)
    ]
    # Prevent windup during long intervals without excitation.
    divisor = max(1.0, max(uncertainty[i][i] for i in range(size)) / 2)
    return updated, [[v / divisor for v in row] for row in uncertainty]


def _basis(now: float, outdoor_delta: float, supply_delta: float) -> tuple:
    phase = tau * (now % 86400) / 86400
    return sin(phase), cos(phase), tanh(outdoor_delta / 15), tanh(supply_delta / 10)


def correction(
    model: dict, now: float, outdoor_delta: float, supply_delta: float
) -> float:
    """Bounded nonlinear residual in K/h, shrunk by its Bayesian model weight."""
    basis = _basis(now, outdoor_delta, supply_delta)
    prediction = sum(a * b for a, b in zip(model["residual"], basis, strict=True))
    return clamp(prediction, -0.2, 0.2) / (1 + exp(-model["log_odds"]))


def weather_rate(response, outdoor_delta, solar, wind):
    """Bound the influence of uncertain irradiance and wind exposure in K/h."""
    return (
        response[2] * min(solar, 1000) / 1000
        + response[3] * min(wind, 15) * outdoor_delta
    )


def _conditions(data):
    return {
        key: data[key] if valid(data.get(key), 0, high) else None
        for key, high in _WEATHER.items()
    }


def _sensitivity(data):
    value = data.get("mass_sensitivity")
    return value if valid(value, -60, 60) else 0.0


def _learn_response(previous, model, outdoor, mass_delta, error):
    """Slow projected regression on the local Jacobian of the two-node model."""
    response = model["response"]
    solar, wind = _conditions(previous).values()
    # The slow rate affects room temperature indirectly via prior mass states.
    features = (
        mass_delta if abs(mass_delta) >= 0.1 else 0,
        response[0] * _sensitivity(previous),
        min(solar or 0, 1000) / 1000,
        min(wind or 0, 15) * outdoor,
    )
    proposed, covariance = _rls(
        response, model["response_cov"], features, error, _RESPONSE
    )
    # Slower than the envelope fit. Never move a dormant coefficient through
    # a cross-covariance when its observation was missing or uninformative.
    model["response"] = [
        old + 0.1 * (new - old) if feature else old
        for feature, old, new in zip(features, response, proposed, strict=True)
    ]
    model["response_cov"] = covariance


def _learn(previous: dict, model: dict, dt: float, temperature: float) -> None:
    air = previous["observed"]
    outdoor = previous["outdoor"] - air
    supply = previous["supply"] - air
    physics = (outdoor, supply, 1.0)
    mass_delta = previous["mass"] - air
    solar, wind = _conditions(previous).values()
    rate = model["response"][0] * mass_delta + weather_rate(
        model["response"], outdoor, solar or 0, wind or 0
    )
    change = temperature - air - dt * rate
    predicted = sum(a * b for a, b in zip(model["physics"], physics, strict=True))
    error = change - predicted * dt
    basis = _basis(previous["now"], outdoor, supply)
    residual = clamp(
        sum(a * b for a, b in zip(model["residual"], basis, strict=True)), -0.2, 0.2
    )
    # Compare one-step likelihoods BEFORE fitting either model. A skeptical
    # prior and forgetting let a previously helpful correction lose influence.
    evidence = (error**2 - (error - residual * dt) ** 2) / (2 * 0.10**2)
    model["log_odds"] = clamp(0.995 * model["log_odds"] + clamp(evidence, -1, 1), -6, 6)
    rate_error = clamp(error / dt, -1.5, 1.5)
    _learn_response(previous, model, outdoor, mass_delta, rate_error)
    model["physics"], model["physics_cov"] = _rls(
        model["physics"], model["physics_cov"], physics, rate_error, _PHYSICS
    )
    model["residual"], model["residual_cov"] = _rls(
        model["residual"],
        model["residual_cov"],
        basis,
        rate_error - residual,
        _RESIDUAL,
    )
    model["updates"] = min(1_000_000, model["updates"] + 1)


def _filter(previous: dict, model: dict, dt: float) -> float:
    """2x2 Kalman predict/update with measured outdoor and supply temperatures."""
    air, mass = previous["air"], previous["mass"]
    loss, coupling, gains = model["physics"]
    outdoor, supply = previous["outdoor"] - air, previous["supply"] - air
    bias = correction(model, previous["now"], outdoor, supply)
    exchange, slow, *_ = model["response"]
    solar, wind = _conditions(previous).values()
    weather = weather_rate(model["response"], outdoor, solar or 0, wind or 0)
    predicted = air + dt * (
        loss * outdoor
        + coupling * supply
        + gains
        + exchange * (mass - air)
        + bias
        + weather
    )
    delta = model["observed"] - predicted
    # P = A P A' + Q. Store only the upper triangle of the symmetric matrix.
    a, b = (
        1
        - dt * (loss + coupling + exchange + model["response"][3] * min(wind or 0, 15)),
        dt * exchange,
    )
    c, d = dt * slow, 1 - dt * slow
    p, q, r = previous["cov"]
    aa = a * a * p + 2 * a * b * q + b * b * r + 0.12 * dt
    am = a * c * p + (a * d + b * c) * q + b * d * r
    mm = c * c * p + 2 * c * d * q + d * d * r + 0.005 * dt
    ka, km = aa / (aa + 0.01), am / (aa + 0.01)
    model.update(
        air=predicted + ka * delta,
        mass=mass + c * (air - mass) + km * delta,
        mass_sensitivity=clamp(
            (d - km * b) * _sensitivity(previous) + dt * (air - mass), -60, 60
        ),
        cov=[(1 - ka) * aa, (1 - ka) * am, mm - km * am],
    )
    return delta


def _continuous(previous: dict, now: float) -> bool:
    cov = previous.get("cov")
    return (
        valid(previous.get("now"), now - 900, now)
        and all(valid(previous.get(k), -20, 60) for k in ("observed", "air", "mass"))
        and valid(previous.get("outdoor"), -60, 65)
        and valid(previous.get("supply"), -20, 70)
        and isinstance(cov, list)
        and len(cov) == 3
        and all(valid(x, -10, 10) for x in cov)
        and cov[0] > 0
        and cov[0] * cov[2] >= cov[1] ** 2
    )


def _forecast(previous: dict, model: dict, dt: float, delta: float) -> None:
    """Bayesian mixture of 2R2C and damped local trend for the near horizon.

    Compare both predictors strictly before incorporating the measurement.
    The trend decays quickly and never changes the learned thermal parameters.
    """
    trend = previous.get("trend")
    trend = trend if valid(trend, -3, 3) else 0.0
    change = model["observed"] - previous["observed"]
    trend_error = change - 0.65 * trend * dt
    odds = model["trend_odds"]
    weight = 1 / (1 + exp(-odds))
    model["thermal_error"] = delta
    model["innovation"] = delta + weight * (trend_error - delta)
    if dt < 1 / 30 or abs(delta) > 0.5:
        return
    evidence = (delta**2 - trend_error**2) / (2 * 0.1**2)
    model["trend_odds"] = clamp(0.98 * odds + clamp(evidence, -2, 2), -6, 6)
    model["trend"] = clamp(change / dt, -3, 3)


def learned_parameters(previous: dict) -> dict:
    """Keep only validated coefficients and sufficient statistics across resets."""
    model = {
        "physics": _parameters(previous, "physics", _PHYSICS),
        "response": _parameters(previous, "response", _RESPONSE),
        "residual": _parameters(previous, "residual", _RESIDUAL),
    }
    for key, default, low, high in (
        ("log_odds", -3, -6, 6),
        ("trend_odds", 0, -6, 6),
        ("updates", 0, 0, 1_000_000),
    ):
        value = previous.get(key)
        model[key] = value if valid(value, low, high) else default
    for key, size in (("physics_cov", 3), ("response_cov", 4), ("residual_cov", 4)):
        value = previous.get(key)
        model[key] = value if _matrix(value, size) else []
    return model


def _training_window(previous, now):
    """Average inputs over a training interval independent of the replan rate."""
    anchor = previous.get("training")
    if not (
        isinstance(anchor, dict)
        and _continuous(anchor, now)
        and anchor["now"] <= previous["now"]
        and now > anchor["now"]
    ):
        anchor = previous
    window = {
        key: anchor[key]
        for key in ("now", "observed", "air", "mass", "cov", "outdoor", "supply")
    }
    window["trend"] = (
        previous.get("trend", 0.0) if valid(previous.get("trend"), -3, 3) else 0.0
    )
    window.update(_conditions(anchor))
    window["mass_sensitivity"] = _sensitivity(anchor)
    elapsed = now - window["now"]
    if elapsed > 0:
        fraction = (now - previous["now"]) / elapsed
        for key, value in _conditions(previous).items():
            if window[key] is None or value is None:
                window[key] = None
            else:
                window[key] += fraction * (value - window[key])
        for key in ("supply", "outdoor"):
            window[key] += fraction * (previous[key] - window[key])
    return window, elapsed


def estimate(sample: dict, previous: dict) -> tuple[dict, str | None]:
    """Re-anchor after gaps. Never train across outages or suspect intervals."""
    now = sample["now"]
    temperature = sample["temperature"]
    supply = sample.get("supply_temperature")
    model = {
        **learned_parameters(previous),
        **_conditions(sample),
        "mass_sensitivity": 0.0,
        "now": now,
        "observed": temperature,
        "air": temperature,
        "mass": temperature,
        "cov": [0.01, 0.0, 1.0],
        "supply": supply if valid(supply, -20, 70) else None,
        "outdoor": sample["outdoor_temperature"],
        "delivery_seconds": 0.0,
        "innovation": None,
        "thermal_error": None,
        "trend": 0.0,
    }
    if not _continuous(previous, now):
        return model, None
    elapsed = now - previous["now"]
    dt = elapsed / 3600
    delta = _filter(previous, model, dt)
    window, seconds = _training_window(previous, now)
    if seconds >= 180 and seconds > elapsed and abs(delta) < 0.5:
        interval = seconds / 3600
        _forecast(window, model, interval, _filter(window, model.copy(), interval))
    else:
        _forecast(previous, model, dt, delta)
    if seconds < 180 and valid(previous.get("trend"), -3, 3):
        model["trend"] = previous["trend"]
    if abs(delta) > 1.5:
        model.update(
            air=temperature,
            mass=temperature,
            cov=[0.01, 0.0, 1.0],
            mass_sensitivity=0.0,
        )
        return model, "unexpected_temperature_change"
    delivery = previous.get("delivery_seconds")
    if model["supply"] is not None and (
        (sample.get("heating") and supply < temperature - 2)
        or (sample.get("cooling") and supply > temperature + 2)
    ):
        model["delivery_seconds"] = min(
            3600, elapsed + (delivery if valid(delivery, 0, 3600) else 0)
        )
        if model["delivery_seconds"] >= 1200:
            return model, "opposing_supply_temperature"
    elif abs(delta) < 0.5 and model["supply"] is not None:
        if seconds < 180:
            model["training"] = window
        elif abs(model["thermal_error"]) < 0.5:
            _learn(window, model, seconds / 3600, temperature)
    return model, None
