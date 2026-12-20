"""Frozen selection sheets for migration and offline fixtures."""

from .plant import Rating

# Independent design points, not necessarily maximum achievable flows.
LEGACY_RATINGS = {
    "LV2200-water": Rating(2200, 300, 367, 0.924, 1145, 93, 8.1, 7.70, 5, 4.24),
    "LV2200-DX": Rating(2200, 300, 367, 0.924, 1132, 93, 8.1, 9.53, 4, 3.1),
    "L2700-DX": Rating(2700, 450, 450, 0.927, 1117, 101, 10.1, 11.30, 4, 3.1),
    "LV3600-DX": Rating(3600, 600, 600, 0.910, 1882, 194, 13.5, 13, 5, 4.24),
    "LS1250": Rating(1250, 150, 150, 0.972, 681, 34, 8, 5.26, 8, 6.63),
    "LS2200": Rating(2200, 300, 300, 0.962, 1537, 80, 14.1, 9.25, 15, 12.18),
    "LS3300": Rating(3300, 400, 400, 0.959, 1893, 99, 20, 13.88, 20, 16.07),
    "LS4850": Rating(4850, 500, 500, 0.967, 3496, 120, 30.1, 20.39, 30, 24.01),
}


def rating_options(rating: Rating) -> dict[str, float]:
    return {
        "nominal_air_flow_m3h": rating.supply,
        "rated_wet_flow_m3h": rating.exhaust,
        "recovery_efficiency_pct": round(rating.effectiveness * 100, 4),
        "supply_fan_w": rating.supply_w,
        "exhaust_fan_w": rating.exhaust_w,
        "coil_heat_kw": rating.heat_kw,
        "coil_cool_kw": rating.cool_kw,
        "steam_kg_h": rating.steam_kg_h,
        "steam_kw": rating.steam_kw,
    }


def migrate_options(options):
    """Expand a stored selection exactly once. Explicit settings take precedence."""
    current = dict(options)
    rating = LEGACY_RATINGS.get(current.pop("air_model", None))
    return {**(rating_options(rating) if rating else {}), **current}
