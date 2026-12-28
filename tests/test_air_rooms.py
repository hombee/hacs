"""HA registry participation and controller reference selection."""

from time import time

import pytest
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from test_air_intelligence import RAW, _switch, unit

from custom_components.hombee.intelligence.inputs import zone_value
from custom_components.hombee.intelligence.rooms import room_adjustment

__all__ = ["unit"]


def _rooms(hass):
    label = lr.async_get(hass).async_create("HAI room temperature test_unit")
    entities = er.async_get(hass)
    sensors = []
    for i, name in enumerate(("Living", "Living", "Bedroom", "Study")):
        areas = ar.async_get(hass)
        area = areas.async_get_area_by_name(name) or areas.async_create(name)
        entry = entities.async_get_or_create(
            "sensor", "mqtt", str(i), suggested_object_id=f"room_{i}"
        )
        entities.async_update_entity(
            entry.entity_id, area_id=area.id, labels={label.label_id}
        )
        sensors.append(entry.entity_id)
    return sensors


def _set(hass, entity, value, **attributes):
    hass.states.async_set(
        entity,
        str(value),
        {"device_class": "temperature", "unit_of_measurement": "°C", **attributes},
    )


async def test_room_feedback_in_climate_and_real_plan(hass, unit):
    _, control = unit
    sensors = _rooms(hass)
    for entity, value in zip(sensors, [21, 21, 23, 23.8], strict=True):
        _set(hass, entity, value)
    await _switch(hass, True)
    # Native 23.6, median of three rooms 23.0, blended reference 23.3.
    assert control.status == "active"
    assert control.model["observed"] == pytest.approx(23.3)
    assert (
        hass.states.get("climate.hombee_air").attributes["current_temperature"] == 23.3
    )
    assert control.raw()["temp_to_regulation"] == 236
    assert room_adjustment(hass, "other_unit", time(), 23.6) == 0
    await _switch(hass, False)
    assert (
        hass.states.get("climate.hombee_air").attributes["current_temperature"] == 23.6
    )


async def test_room_feedback_bounds_freshness_and_manual_priority(hass):
    sensors = _rooms(hass)
    for sensor in sensors:
        _set(hass, sensor, 19.0)
    now = time()
    assert room_adjustment(hass, "test_unit", now, 20.5) == -0.5
    assert room_adjustment(hass, "test_unit", now, 17) == 0.5
    assert room_adjustment(hass, "test_unit", now + 4500, 20.5) == pytest.approx(
        -0.375, abs=0.002
    )
    assert room_adjustment(hass, "test_unit", now + 5401, 20.5) == 0
    assert room_adjustment(hass, "test_unit", now - 60, 20.5) == 0
    assert room_adjustment(hass, "test_unit", now, None) == 0
    # An explicitly selected source remains mandatory.
    assert (
        zone_value(
            hass,
            {"temperature_entity": "sensor.broken"},
            now,
            RAW,
            "temperature",
            local=True,
            roles={},
            slug="test_unit",
        )
        is None
    )
    _set(hass, sensors[2], 0)
    for value, attrs in [
        ("unavailable", {}),
        ("nan", {}),
        (22, {"restored": True}),
        (21, {"unit_of_measurement": "°F"}),
        (21, {"device_class": "humidity"}),
    ]:
        _set(hass, sensors[3], value, **attrs)
        # Two probes in Living alone are not two independent rooms.
        assert room_adjustment(hass, "test_unit", time(), 20.5) == 0
