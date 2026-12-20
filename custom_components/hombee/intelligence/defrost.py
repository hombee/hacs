"""Local resistance trim for air-to-air defrost only."""

from __future__ import annotations

import math

from ..probes import panel_values, probe_value
from . import components
from .inputs import external_value, panel_interlock
from .model import valid
from .ventilation import supply_flow

COIL = "intelligence_coil_type"
PUMPS = ("air_to_air", "air_to_water")
CHANNELS = {f"intelligence_heater_{n}_type": n for n in range(1, 5)}
TYPE_OPTIONS = {
    COIL: ("unconfigured", *PUMPS),
    **dict.fromkeys(CHANNELS, ("unconfigured", *PUMPS, "resistive")),
}
SIGNALS = {f"alarm_pc{i}_defrost": f"en_pc{i}" for i in range(1, 4)}
# Volumetric heat capacity of air in kWh/(m³ K).
AIR = 0.000335


def channels(types, allowed, kind):
    return {n for key, n in CHANNELS.items() if n in allowed and types.get(key) == kind}


def native_signals(raw, types):
    """Only running, explicitly classified plants may report normal defrost."""
    if not any(t in PUMPS for t in types.values()):
        return set()
    return {
        k for k, enable in SIGNALS.items() if raw.get(k) == 1 and raw.get(enable) == 1
    }


def signal(hass, options, now, raw, types):
    if not any(t in PUMPS for t in types.values()):
        return False
    if options.get("defrost_entity"):
        return external_value(hass, options, now, "defrost", None, max_age=120)
    return bool(native_signals(raw, types))


def supply_running(raw):
    return (
        raw.get("en_supply_fan") == raw.get("do_supply_fan_do1_val") == 1
        and raw.get("fans_running") == 1
    )


def eligible(raw, allowed):
    return (
        supply_running(raw)
        and panel_interlock(raw) is None
        and probe_value(
            "supply_temperature", raw.get("supply_temperature"), panel_values(raw)
        )
        is not None
        and raw.get("unit_cool_heat_mode") == 1
        and components.permitted(raw, allowed)
        and raw.get("msk_heat_img") == 1
        and raw.get("msk_cool_img") == 0
        and raw.get("msk_dehum_img") == 0
        and all(
            raw.get(f"do_{plant}_cool_dout_val") == 0
            for plant in ("heat_cool", "pc1", "pc2", "pc3")
        )
        and all(raw.get(f"cooler{i}_req_final") == 0 for i in range(1, 5))
    )


def _pressure_proof(raw):
    """Use a live transmitter or an explicitly enabled, healthy pressure switch."""
    enabled = raw.get("panel_AIN_SupplyAirP.Enabled")
    if raw.get("panel_AIN_SupplyAirP.Enabled", 0) not in (0, 1):
        return None
    pressure = raw.get("supply_air_pval_mdb")
    switch = raw.get("panel_DIN_SupplyAirFlwSw.Enabled") == 1
    if switch and raw.get("panel_DIN_SupplyAirFlwSw.Val") != 0:
        return None
    if enabled != 0 and valid(pressure, 1, 10000):
        return "pressure"
    if switch and (enabled == 0 or (enabled is None and pressure in (0, None))):
        return "pressure_switch"
    return None


def _estimated_flow(raw, options):
    request = raw.get("supply_fan_request")
    if (
        not valid(request, 10, 1000)
        or raw.get("supply_fan_speed_regulation_active") != 1
        or raw.get("supply_fan_airflow_regulation_active") != 0
        or raw.get("supply_fan_pressure_regulation_active") != 0
    ):
        return None
    speed = request / 10
    if not valid(
        speed,
        raw.get("min_supply_fan_set_value", 1),
        raw.get("max_supply_fan_set_value", 100),
    ):
        return None
    # For dosing, assume the complete configured filter loss. Learned or
    # optimistic clean-filter estimates must never increase resistance power.
    return supply_flow(
        {**options, "supply_filter_loading_pct": 100}, gear=2, speed=speed
    )


class Trim:
    """Track only recent supply readings. Never replay a dose after restart."""

    def __init__(self):
        self.started = None
        self.last = None
        self.flow_seen = False

    def observe(self, active, now, raw, decision):
        if not active:
            self.started = None
        elif self.started is None:
            self.started = now
        supply = raw.get("supply_temperature")
        self.last = (
            None
            if supply is None
            else (now, decision.get("inlet_estimate", supply / 10))
        )

    def remember_meter(self, raw):
        """Learn meter presence even when no bank is currently eligible."""
        if valid(raw.get("supply_air_flow_val_mdb"), 1, 100000):
            self.flow_seen = True

    def _supply(self, hass, options, now, raw):
        """A missing or invalid meter must never turn into a fan estimate."""
        if options.get("supply_flow_entity"):
            flow = external_value(hass, options, now, "supply_flow", "m³/h", max_age=60)
            return flow, "external"
        flow = raw.get("supply_air_flow_val_mdb")
        if flow != 0 or self.flow_seen:
            return flow, "plc"
        estimated = _estimated_flow(raw, options)
        if valid(estimated, 1, 10000) and (proof := _pressure_proof(raw)):
            return estimated, proof
        return None, "unconfirmed"

    def flow_status(self, hass, options, now, raw):
        """Physical evidence for heating, independent of modeled fan commands."""
        panel = panel_values(raw)
        flow, source = self._supply(hass, options, now, raw)
        measured = source in ("external", "plc") and valid(flow, 0, 100000)
        supply_p = probe_value(
            "supply_air_pval_mdb", raw.get("supply_air_pval_mdb"), panel
        )
        exhaust_p = probe_value(
            "return_air_pval_mdb", raw.get("return_air_pval_mdb"), panel
        )
        exhaust = probe_value(
            "return_air_flow_val_mdb", raw.get("return_air_flow_val_mdb"), panel
        )
        if not options.get("use_wet_flow"):
            exhaust = None
        minimum = options.get("minimum_supply_flow_m3h")
        minimum_exhaust = options.get("minimum_exhaust_flow_m3h")
        # A fan-speed estimate cannot establish a commissioned minimum flow.
        limits_ok = (
            (minimum is None or (measured and flow >= minimum))
            and (
                minimum_exhaust is None
                or (
                    exhaust is not None
                    and exhaust >= minimum_exhaust
                    and raw.get("en_return_fan")
                    == raw.get("do_return_fan_do1_val")
                    == 1
                )
            )
            and (
                panel.get("AIN_SupplyAirP.Enabled", 0) == 0 or valid(supply_p, 1, 10000)
            )
            and (
                panel.get("AIN_ReturnAirP.Enabled", 0) == 0
                or valid(exhaust_p, 1, 10000)
            )
            and (source not in ("external", "plc") or valid(flow, 1, 100000))
        )
        return {
            "supply_flow_m3h": flow if valid(flow, 0, 100000) else None,
            "supply_flow_measured": measured,
            "supply_flow_source": source,
            "exhaust_flow_m3h": exhaust,
            "exhaust_flow_measured": exhaust is not None,
            "supply_pressure_pa": supply_p,
            "exhaust_pressure_pa": exhaust_p,
            "airflow_limits_met": limits_ok,
            "heater_airflow_permitted": (
                limits_ok and valid(flow, 1, 10000) and supply_running(raw)
            ),
        }

    def plan(self, hass, options, now, raw, *, types, allowed, owned, active, target):
        self.remember_meter(raw)
        outputs = {
            k: 0
            for k, n in components.HEATERS.items()
            if n in channels(types, allowed, "resistive")
            and raw.get(f"en_heater{n}") == 1
        }
        info = {"defrost": bool(active), "backup_kw": 0.0}
        if (
            not active
            or target is None
            or not outputs
            or "air_to_water" in types.values()
            or "air_to_air" not in types.values()
            or not eligible(raw, allowed)
            or (self.started is not None and not 0 <= now - self.started < 900)
        ):
            return outputs, info
        info.update(self.flow_status(hass, options, now, raw))
        flow = info["supply_flow_m3h"]
        if not info["heater_airflow_permitted"]:
            return outputs, info
        # Stay inside the PLC duct limits, reserving room for sensor lag.
        low = raw["winter_min_duct_temperature"] / 10
        high = raw["winter_max_duct_temperature"] / 10 - 0.5
        if high <= low or not 5 <= target <= 35:
            return outputs, info
        target = min(high, max(low, target))
        supply = raw["supply_temperature"] / 10
        banks = []
        previous = 0
        for key in outputs:
            n = components.HEATERS[key]
            rating = options.get(f"heater_{n}_kw", 0)
            if not 0 < rating <= 100:
                continue
            banks.append((rating, key))
            # The downstream sensor includes heat already delivered by our bank.
            if key in owned and owned[key][1] == raw[key] and 0 < raw[key] <= 100:
                actual = raw[f"heater{n}_req_final"]
                if 0 <= actual <= 1000:
                    previous += min(raw[key], actual / 10) * rating / 100
        # Predict the temperature upstream of our bank so a change of PWM
        # does not look like the start or end of a new cold front.
        inlet = supply - previous / (AIR * flow)
        fall = 0
        if self.last and 2 <= now - self.last[0] <= 25:
            fall = min(2, max(0, (self.last[1] - inlet) * 10 / (now - self.last[0])))
        info.update(
            supply_floor=target,
            supply_flow_m3h=flow,
            inlet_estimate=inlet,
            predicted_supply=inlet - fall,
        )
        limit = high if info["supply_flow_measured"] else target
        if not banks or supply >= limit:
            return outputs, info
        deficit = target - inlet + fall
        if deficit <= 0:
            return outputs, info
        # The PLC reports tenths of a degree. Cover half a quantization
        # step only after a deficit is predicted, with no idle heating.
        need = AIR * flow * (deficit + 0.05)
        # Prefer the smallest sufficient bank. Otherwise use the largest.
        rating, key = min(banks, key=lambda pair: (max(0, need - pair[0]), pair))
        # Round the maximum down, independently of demand. Only the verified
        # prior contribution may be replaced. A predicted fall cannot create
        # headroom, and even a single PWM point can overheat a low-flow duct.
        headroom_kw = previous + AIR * flow * (high - supply - 0.05)
        safe_percent = max(0, math.floor(100 * headroom_kw / rating))
        percent = min(100, safe_percent, math.ceil(100 * need / rating))
        outputs[key] = percent
        info["backup_kw"] = round(percent * rating / 100, 4)
        return outputs, info
