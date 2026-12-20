"""Binary (0/100%) heat pump physics for air-to-air (DX) and air-to-water coils."""

from dataclasses import dataclass
from math import exp

from .model import clamp, valid
from .plant import CP, DENSITY, condition

AIR_KW = DENSITY * CP / 3600
BINARY_OFF = 0
BINARY_ON = 100

# Thermal coil time constant tau (s): hydronic water loop vs DX coil.
LAG_SECONDS = {"air_to_water": 180.0, "air_to_air": 30.0}
# Equivalent full-load electrical seconds lost per cold 0 -> 1 start (hydronic warm-up
# and pipe losses vs compressor pressure equalization / cooling fin re-evaporation).
STARTUP_LOSS_SECONDS = {"air_to_water": 90.0, "air_to_air": 35.0}
# Parasitic hydronic circulation pump draw (kW) while the water coil loop is active.
AUX_POWER_KW = {"air_to_water": 0.06, "air_to_air": 0.0}
# EN 14825 cycling degradation coefficient Cd for sub-hourly averaged far-horizon steps.
CYCLING_DEGRADATION = {"air_to_water": 0.22, "air_to_air": 0.15}
# Regularization penalty per compressor start so MPC consolidates runs even at 0 tariff.
START_WEAR_SCORE = {"air_to_water": 0.05, "air_to_air": 0.02}
# Supply duct temperature safety margin (K) before shutting off binary 100% output.
DUCT_MARGIN = {"air_to_water": 2.0, "air_to_air": 1.5}
# Fallback binary hysteresis (start_fraction, stop_overshoot_fraction) of band.
HYSTERESIS = {"air_to_water": (0.35, 0.20), "air_to_air": (0.25, 0.15)}


def duct_safe(kind, heating, low, high, mixed, *, supply=None, currently_on=False):
    """Binary operation requires headroom at the inlet and the outlet."""
    margin = DUCT_MARGIN[kind] + (0 if currently_on else 2.5)
    mixed_head = high - mixed if heating else mixed - low
    if mixed_head <= margin:
        return False
    if supply is None:
        return True
    supply_head = high - supply if heating else supply - low
    return supply_head > margin


@dataclass(frozen=True, slots=True)
class Pump:
    kind: str
    heating: bool
    capacity: float
    flow: float
    low: float
    high: float
    initial: float
    band: float
    running: bool = False
    rated_efficiency: float | None = None
    rated_flow: float | None = None

    @property
    def water(self):
        return self.kind == "air_to_water"

    @property
    def lag(self):
        return LAG_SECONDS[self.kind]

    @property
    def direction(self):
        return 1 if self.heating else -1

    @property
    def aux_kw(self):
        return AUX_POWER_KW[self.kind]

    @property
    def duct_margin(self):
        return DUCT_MARGIN[self.kind]

    @property
    def start_wear(self):
        return START_WEAR_SCORE[self.kind]

    def full_lift(self):
        """Steady-state sensible air temperature lift (K) at binary 100% output."""
        return self.capacity / (self.flow * AIR_KW)

    def cop(self, outside, duty=1.0, *, outdoor_rh=None):
        """Weather, airflow lift, frost/defrost and cycling-aware COP prior.

        Under binary relay control the compressor always runs at full thermal capacity
        when energized, so air-side lift is evaluated at full output (higher supply
        airflow lowers condensing/evaporating lift and raises COP). For far-horizon
        hourly steps with partial duty cycle, EN 14825 cycling degradation applies.
        """
        water = self.water
        # A commissioned heating COP (+7 °C) or cooling EER (+35 °C) is a
        # W/W ratio at nominal flow. Only charge the *additional* lift penalty.
        lift = max(0.0, self.full_lift() - 7.0)
        if self.rated_efficiency and self.rated_flow:
            lift -= max(0.0, self.capacity / (self.rated_flow * AIR_KW) - 7.0)
        if self.heating:
            base = (self.rated_efficiency or (4.0 if water else 4.3)) + 0.085 * (
                outside - 7.0
            )
            lift_penalty = (0.042 if water else 0.032) * lift
            # Outdoor coil frosting peaks around 0..+2 C under humid conditions.
            frost = max(0.0, 1.0 - abs(outside - 1.0) / 6.0)
            if frost > 0:
                rh_factor = (
                    clamp((outdoor_rh - 65.0) / 30.0, 0.25, 1.0)
                    if valid(outdoor_rh, 1, 100)
                    else 0.65
                )
                frost_factor = 1.0 - (0.10 if water else 0.12) * frost * rh_factor
            else:
                frost_factor = 1.0
        else:
            base = (self.rated_efficiency or (3.0 if water else 3.4)) - 0.075 * (
                outside - 35.0
            )
            lift_penalty = (0.040 if water else 0.032) * lift
            frost_factor = 1.0
        duty_clamped = clamp(duty, 0.0, 1.0)
        part = 1.0 - CYCLING_DEGRADATION[self.kind] * (1.0 - duty_clamped)
        limits = (1.0, 10.0) if self.rated_efficiency else (1.15, 6.0)
        return clamp((base - lift_penalty) * frost_factor * part, *limits)

    def electric_kw(self, outside, duty=1.0, *, outdoor_rh=None):
        """Average electrical input (kW) for binary ON (duty=1) or hourly duty cycle."""
        duty_clamped = clamp(duty, 0.0, 1.0)
        if duty_clamped <= 0:
            return 0.0
        cop = self.cop(outside, duty_clamped, outdoor_rh=outdoor_rh)
        return duty_clamped * (self.capacity / cop + self.aux_kw)

    def startup_kwh(self, outside, *, outdoor_rh=None):
        """Extra electrical energy penalty (kWh) per cold 0 -> 1 compressor start."""
        return (
            self.electric_kw(outside, 1.0, outdoor_rh=outdoor_rh)
            * STARTUP_LOSS_SECONDS[self.kind]
            / 3600.0
        )

    def limit(self, mixed):
        """Maximum sustainable average duty fraction inside supply duct limits."""
        head = (
            self.high - mixed if self.heating else mixed - self.low
        ) - self.duct_margin
        return clamp(head * self.flow * AIR_KW / self.capacity, 0.0, 1.0)

    def can_run_at(self, mixed, supply=None, *, currently_on=False):
        """Whether binary 100% operation currently has safe supply-duct headroom."""
        return duct_safe(
            self.kind,
            self.heating,
            self.low,
            self.high,
            mixed,
            supply=supply,
            currently_on=currently_on,
        )

    def coast_overrun(self, coupling, delivered=None):
        """Residual zone temperature swing (K) delivered after 100 -> 0 stop."""
        level = self.initial if delivered is None else delivered
        return (
            max(coupling * self.full_lift(), 0.25)
            * (self.lag / 3600.0)
            * clamp(level, 0.0, 1.0)
        )

    def duty_cycle(self, error, passive, coupling, mixed):
        """Average duty cycle [0, 1] for coarse hourly horizon steps."""
        gain = 0.45 if self.water else 0.62
        lead = 0.25 if self.water else 0.12
        predicted = self.direction * (error - lead * passive)
        need = clamp((predicted / self.band - 0.25) / 0.65, 0.0, 1.0)
        if passive * self.direction < 0:
            passive *= need
        elif passive * self.direction > 0:
            gain *= 0.7
        lift = (gain * error - passive) * self.direction
        fraction = lift * self.flow * AIR_KW / (coupling * self.capacity)
        return clamp(fraction, 0.0, self.limit(mixed))

    def advance(self, previous, command, seconds):
        """Integrate exact first-order coil thermal lag for a step command u in [0, 1].

        Under binary relay control u is 0 or 1 on near-horizon steps (no artificial
        slew ramp). Conserves heat: seconds * (u - mean) == lag * (terminal - previous).
        """
        u = clamp(command, 0.0, 1.0)
        decay = exp(-seconds / self.lag)
        terminal = u + (previous - u) * decay
        mean = u + (previous - u) * (self.lag / seconds) * (1.0 - decay)
        return (
            clamp(mean, 0.0, 1.0),
            clamp(terminal, 0.0, 1.0),
            u,
            u,
        )

    def leaving(self, mixed, load):
        kw = self.direction * load * self.capacity
        return condition(mixed, kw, self.flow)


def configured_pump(sample, flow):
    kind = sample.get("coil_type")
    heating = sample.get("heating_season")
    low, high = sample.get("duct_min"), sample.get("duct_max")
    nominal = sample.get("nominal_air_flow_m3h")
    if (
        kind not in LAG_SECONDS
        or type(heating) is not bool
        or not valid(flow, 1, 100000)
        or not valid(nominal, 1, 100000)
        or not valid(low, 0.1, 70)
        or not valid(high, low + 1, 80)
    ):
        return None
    capacity = sample.get("coil_heat_kw" if heating else "coil_cool_kw")
    if not valid(capacity, 0.01, 1000):
        capacity = nominal * AIR_KW * (11 if heating else 10)
    percent = sample.get("coil_percent")
    initial = percent / 100 if valid(percent, 0, 100) else 0.0
    coil_on = sample.get("coil_on")
    running = bool(coil_on) if isinstance(coil_on, bool) else initial > 0
    rating = sample.get("rated_cop" if heating else "rated_eer")
    return Pump(
        kind,
        heating,
        capacity,
        flow,
        low,
        high,
        initial,
        sample.get("comfort_band", 0.5),
        running,
        rated_efficiency=rating if valid(rating, 1, 10) else None,
        rated_flow=nominal,
    )


def binary_hysteresis(error, *, currently_on, on_threshold=0.2, off_threshold=-0.1):
    """Generic binary 0/100 hysteresis when no full pump thermal model is configured."""
    if currently_on:
        return BINARY_ON if error > off_threshold else BINARY_OFF
    return BINARY_ON if error >= on_threshold else BINARY_OFF


def _planned_binary(
    planned_on, on, *, zone_error, plan_error, coast, band, passive_dir
):
    if planned_on:
        # Stop ahead of the comfort ceiling or MPC target once coast-down covers it,
        # and require positive error before restarting so coast-down never chatters.
        if on:
            want_off = zone_error - coast <= -band or plan_error - coast <= -0.25 * band
            return BINARY_OFF if want_off else BINARY_ON
        want_off = zone_error <= -0.85 * band or plan_error <= 0.05 * band
        return BINARY_OFF if want_off else BINARY_ON
    # Emergency catch between 5-minute replans if the zone leaves the comfort band.
    return BINARY_ON if zone_error >= band and passive_dir <= 0.1 else BINARY_OFF


def coil_inlet(sample, outdoor):
    """Use one live coil inlet temperature for normal demand and minimum run."""
    measured = sample.get("coil_inlet_temperature")
    if valid(measured, -40, 70):
        return measured
    return sample["temperature"] + (outdoor.delta_t if outdoor else 0.0)


def live_demand(sample, plan, flow, outdoor, *, currently_on=None):
    """Return a strictly binary heat pump command (0 or 100) or None if unconfigured.

    Follows the MPC binary plan when available, while enforcing real-time supply-duct
    margins, hydronic/DX coast-down overrun anticipation, and comfort-band boundaries.
    """
    pump = configured_pump(sample, flow)
    if not pump:
        return None
    hvac_mode = sample.get("hvac_mode", "auto")
    if (
        hvac_mode in ("off", "fan_only")
        or (hvac_mode == "heat" and not pump.heating)
        or (hvac_mode == "cool" and pump.heating)
    ):
        return BINARY_OFF
    on = pump.running if currently_on is None else bool(currently_on)
    air = sample["temperature"]
    supply = sample["supply_temperature"]
    delta = outdoor.delta_t if outdoor else 0.0
    leak = outdoor.leak_t if outdoor else 0.0
    mixed = coil_inlet(sample, outdoor)
    if not pump.can_run_at(mixed, supply, currently_on=on):
        return BINARY_OFF
    diag = plan.get("diagnostics", {})
    coupling = diag.get("supply_coupling", 0.055)
    passive = diag.get("passive_rate", 0.0) + coupling * (delta + leak)
    coast = pump.coast_overrun(coupling) if on else 0.0
    plan_error = (plan["temperature"] - air) * pump.direction
    zone_goal = (
        (
            sample["target_temperature_low"]
            if pump.heating
            else sample["target_temperature_high"]
        )
        if hvac_mode == "heat_cool"
        else sample["target_temperature"]
    )
    zone_error = (zone_goal - air) * pump.direction
    band = sample["comfort_band"]
    planned_on = plan.get("pump_on")
    if isinstance(planned_on, bool):
        return _planned_binary(
            planned_on,
            on,
            zone_error=zone_error,
            plan_error=plan_error,
            coast=coast,
            band=band,
            passive_dir=passive * pump.direction,
        )
    on_frac, off_frac = HYSTERESIS[pump.kind]
    lead_h = 0.25 if pump.water else 0.12
    projected = plan_error - lead_h * (passive * pump.direction)
    if on:
        return BINARY_ON if plan_error - coast > -off_frac * band else BINARY_OFF
    return BINARY_ON if projected >= on_frac * band else BINARY_OFF
