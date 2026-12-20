"""Drawing-based plant checks and HAI closed-loop regression tests."""

from dataclasses import replace

import pytest

from custom_components.hombee.intelligence.legacy_ratings import LEGACY_RATINGS
from custom_components.hombee.intelligence.plant import (
    DENSITY,
    Air,
    Commands,
    Flow,
    operate,
    recover,
)
from scripts.air_plant import Zone
from scripts.simulate_air import CASES, simulate

LV = LEGACY_RATINGS["LV2200-water"]
WINTER = Air.from_rh(-20, 100)
ROOM = Air.from_rh(18, 45)


@pytest.mark.parametrize(
    ("name", "fresh", "mixed", "exhaust"),
    [
        ("LV2200-water", 15.1, 17.6, -7.7),
        ("LV2200-DX", 15.1, 17.6, -7.7),
        ("L2700-DX", 15.2, 17.5, -7.7),
        ("LV3600-DX", 14.6, 17.4, -7.3),
        ("LS1250", 16.9, 17.9, -10.1),
        ("LS2200", 16.6, 17.8, -9.9),
        ("LS3300", 16.4, 17.8, -9.8),
        ("LS4850", 16.7, 17.9, -10),
    ],
)
def test_design_points(name, fresh, mixed, exhaust):
    r = LEGACY_RATINGS[name]
    room = Air.from_rh(18, 40 if name.startswith("LS") else 45)
    # Card exchanger and mixing sections can specify different flow rates.
    hx = recover(Flow(r.supply, r.core, r.core, 0), r.effectiveness, WINTER, room, room)
    chamber = recover(
        Flow(r.supply, r.exhaust, r.exhaust, 0), r.effectiveness, WINTER, room, room
    )
    assert hx.fresh.t == pytest.approx(fresh, abs=0.05)
    assert hx.exhaust.t == pytest.approx(exhaust, abs=0.3)
    assert chamber.mixed.t == pytest.approx(mixed, abs=0.05)


def test_water_coil_design_point():
    cmd = Commands(100, 100, 100 * 300 / 2200, 100, coil=100)
    out = operate(LV, cmd, WINTER, ROOM, ROOM, heating=True)
    assert out.supply.t == pytest.approx(28.5, abs=0.1)
    assert out.fan_kw == pytest.approx(1.238)


@pytest.mark.parametrize("position", [0, 50, 100])
@pytest.mark.parametrize("outside", [WINTER, Air.from_rh(35, 90)])
def test_two_extracts_conserve_water_and_energy(position, outside):
    wet = Air.from_rh(25, 95)
    out = operate(
        LV,
        Commands(75, 75, 12, position, steam=15, coil=45),
        outside,
        ROOM,
        wet,
        heating=outside == WINTER,
    )
    f = out.flow
    assert f.wet == 225
    assert f.core == 198 * position / 100
    assert f.bypass == 198 - f.core
    assert f.recirculated == 1452
    assert out.hx.fresh.w <= outside.w
    if not position:
        assert out.hx.kw == 0
        assert out.hx.exhaust.t == pytest.approx(wet.t)
        assert out.hx.exhaust.w == wet.w
    else:
        assert (wet.t - outside.t) * out.hx.kw > 0

    def balance(key):
        return DENSITY * (
            f.wet * (getattr(wet, key) - getattr(out.hx.exhaust, key))
            + f.intake * getattr(outside, key)
            + f.recirculated * getattr(ROOM, key)
            - f.supply * getattr(out.supply, key)
        )

    steam = LV.steam_kg_h * 0.15
    assert balance("w") / 1000 + steam == pytest.approx(out.drain_kg_h, abs=1e-6)
    assert balance("h") + steam * 2676 + out.coil_kw * 3600 == pytest.approx(
        0, abs=0.001
    )


def test_wet_humidity_does_not_recirculate():
    cmd = Commands(75, 75, 9, 100)
    first = operate(LV, cmd, WINTER, ROOM, ROOM, heating=True)
    shower = operate(LV, cmd, WINTER, ROOM, Air.from_rh(18, 95), heating=True)
    assert first.supply == shower.supply
    assert shower.drain_kg_h > first.drain_kg_h
    isolated = operate(LV, replace(cmd, isolation=0), WINTER, ROOM, ROOM, heating=True)
    assert isolated.hx.kw == isolated.flow.intake == 0
    assert isolated.flow.wet == 225
    assert isolated.flow.recirculated == isolated.flow.supply


def test_recirculation_does_not_dilute_co2():
    zone = Zone(ROOM, 1500)
    out = operate(LV, Commands(100, 0, 0, 100), ROOM, ROOM, ROOM, heating=True)
    assert zone.advance(out, ROOM, 0, 10).ppm == 1500
    unbalanced = operate(LV, Commands(100, 100, 0, 100), ROOM, ROOM, ROOM, heating=True)
    assert zone.advance(unbalanced, ROOM, 0, 10).ppm < 1500


def test_reject_auto_and_excess_opening():
    with pytest.raises(ValueError):
        Commands(101, 75, 16, 100)
    with pytest.raises(ValueError):
        Commands(75, 75, 17, 100)


@pytest.mark.parametrize("label", CASES)
def test_closed_loop(label):
    rows = list(simulate("LV2200-water", CASES[label], 6))
    if label == "flow-alarm":
        assert rows.pop() == {"stop": "panel_inhibit", "seconds": 120}
    else:
        assert rows[-1]["seconds"] == 360
    for row in rows:
        assert not row["stop"]
        assert row["hr425"] in (0, 100)
        assert 0 <= row["hr414"] <= 16
        assert row["intake"] <= LV.supply / 6
        assert row["wet"] + row["recirc"] + row["balance"] == pytest.approx(
            row["supply"]
        )
    first, last = rows[0], rows[-1]
    if label in ("free-heat", "free-cooling"):
        assert first["hr415"] == 95
        assert last["hr415"] == last["core"] == 0
        assert last["hr414"] == 16
    if label in ("winter-start-bypass", "hot-humid"):
        assert first["hr415"] == 5
        assert last["hr415"] == 100
        assert last["bypass"] == 0
    if label in ("winter-reversed", "no-wet"):
        assert last["hx_kw"] == 0
    if label == "guests":
        assert first["intake"] >= 200 and first["hr416"] >= 55
    if label == "co2":
        assert first["hr414"] == 16
        assert first["ppm"] > last["ppm"]
    if label == "dry":
        assert last["hr418"] > 0 and last["steam_kw"] > 0


def test_predictive_cooling_keeps_duct_margin_and_retains_hard_limit():
    rows = list(simulate("LS1250", CASES["cool-humid"], 10))
    assert rows[-1]["seconds"] == 600 and all(not row["stop"] for row in rows)
    assert min(row["supply_c"] for row in rows) > 13
    # Outside operating limits before the first command is still a handback.
    blocked = replace(CASES["cool-humid"], room=10)
    assert next(simulate("LS1250", blocked, 1)) == {"seconds": 0, "stop": "no_permit"}


@pytest.mark.parametrize(
    ("label", "required"),
    [("no-co2-away", 30), ("no-co2-comfort", 60), ("no-co2-guests", 200)],
)
def test_unobserved_co2_uses_profile(label, required):
    # The simulated house can have high CO₂ without HAI observing it.
    case = replace(CASES[label], ppm=1600)
    for row in simulate("LV2200-water", case, 6):
        assert row["ppm"] > 1000
        assert not row["co2_available"] and row["measured_ppm"] is None
        assert row["required"] == required
        assert row["intake"] >= required
        # Damper-first auto fan keeps damper <= 16% to save cubic fan energy.
        assert row["hr414"] <= 16
        if label != "no-co2-guests":
            assert row["hr414"] < 16


def test_co2_disappears_during_boost_and_recovers():
    rows = list(simulate("LV2200-water", CASES["co2-dropout"], 11))
    assert rows[0]["gear"] == 3 and rows[0]["hr414"] == 16
    assert rows[12]["measured_ppm"] is None and not rows[12]["co2_available"]
    assert rows[17]["gear"] == 3 and rows[17]["hr414"] == 16
    assert rows[17]["ventilation_mode"] == "co2_boost_hold"
    # The pump can still require high airflow. Check actual speed and damper
    # position at hold expiry, then the discrete gear when the pump cycles off.
    assert rows[18]["ventilation_mode"] == "auto_fan"
    assert rows[18]["hr416"] < rows[17]["hr416"] and rows[18]["hr414"] < 16
    assert rows[30]["gear"] < 3 and rows[30]["hr414"] < 16
    assert abs(rows[18]["balance"]) <= rows[18]["supply"] / 100
    assert rows[60]["co2_available"] and rows[60]["measured_ppm"] > 950
    assert rows[60]["gear"] == 3 and rows[60]["hr414"] == 16
