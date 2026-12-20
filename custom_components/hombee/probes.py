"""Decode physical probes consistently across the Air platforms."""

from collections.abc import Collection, Mapping

from .air_panel import PROBE_ENABLE
from .registers import REGISTERS_BY_KEY

_RANGES = {
    "ret_air_co2_lev_mdb": (300, 20000),
    "supply_air_pval_mdb": (0, 10000),
    "return_air_pval_mdb": (0, 10000),
    "supply_air_flow_val_mdb": (0, 100000),
    "return_air_flow_val_mdb": (0, 100000),
    "ain_afreeze_ret_wat_sens_val": (-60, 150),
    **dict.fromkeys(
        (
            "room_humidity",
            "return_humidity",
            "supply_humidity",
            "ain_ext_hum_val",
            "hum_to_regulation",
        ),
        (0, 100),
    ),
    **dict.fromkeys(
        (
            "room_temperature",
            "return_temperature",
            "supply_temperature",
            "outdoor_temperature",
            "exhaust_temperature",
            "temp_to_regulation",
            "ain_room_temp_val",
        ),
        (-60, 100),
    ),
}


PROBE_KEYS = frozenset(PROBE_ENABLE) | frozenset(_RANGES)


def enabled(
    key: str, panel: Mapping[str, float | None], known: Collection[str] = ()
) -> bool:
    """An unsupported flag is optional. Losing a known one invalidates the probe."""
    flag = PROBE_ENABLE.get(key)
    return not flag or (flag not in known and flag not in panel) or panel.get(flag) == 1


def probe_value(
    key: str,
    raw: int | None,
    panel: Mapping[str, float | None],
    known: Collection[str] = (),
) -> float | None:
    """Preserve real zero measurements while rejecting PLC fault codes."""
    point = REGISTERS_BY_KEY[key]
    if (
        type(raw) is not int
        or raw in (-32768, point.unavailable_raw_value)
        or not enabled(key, panel, known)
    ):
        return None
    value = point.decode_numeric(raw)
    if point.precision is not None:
        value = round(value, point.precision)
    limits = _RANGES.get(key)
    return value if limits is None or limits[0] <= value <= limits[1] else None


def panel_values(raw):
    """Extract the panel part of a controller snapshot, including missing flags."""
    return {
        k.removeprefix("panel_"): v for k, v in raw.items() if k.startswith("panel_")
    }


def lead_value(raw, panel, quantity, *, local):
    """Return the chosen zone observation, with the PLC's filtered duct feedback."""
    lead = raw.get(f"{quantity}_lead_sensor")
    if quantity == "temperature":
        if lead == 0 and local:
            # HAI models the occupied zone, never the controlled supply duct.
            return probe_value(
                "return_temperature", raw.get("return_temperature"), panel
            )
        source = {0: "supply_temperature", 1: "return_temperature"}.get(
            lead, "room_temperature"
        )
        feedback = "temp_to_regulation"
    else:
        source = "return_humidity" if lead == 0 else "room_humidity"
        feedback = "hum_to_regulation"
    if not enabled(source, panel):
        return None
    if not source.startswith("room_"):
        value = probe_value(feedback, raw.get(feedback), panel)
        if value is not None:
            return value
    return probe_value(source, raw.get(source), panel)
