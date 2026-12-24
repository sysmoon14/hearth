"""A tap shows straight away, however slow the devices are to answer."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import KITCHEN, KITCHEN_ZONE, OFFICE, hearth_entry

HW = "switch.boiler_call_for_hot_water"
TANK = "water_heater.hearth_hot_water"
OFFICE_ROOM = "climate.office"
KITCHEN_ROOM = "climate.kitchen_2"
HOUSE = "select.hearth_house_mode"


@pytest.fixture
async def slow(hass: HomeAssistant, house, calls, freezer):
    """The house, with every device refusing to answer until it's let go."""
    freezer.move_to(dt_util.parse_datetime("2026-11-16T14:00:00+00:00"))
    hass.states.async_set(HW, "off")
    entry = hearth_entry(hass, [OFFICE, KITCHEN_ZONE], hot_water_switch=HW, hot_water_ready_by=["06:30"])
    assert await async_setup_component(hass, "climate", {})
    assert await async_setup_component(hass, "select", {})
    calls.patch_climate()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    answer = asyncio.Event()

    async def stuck(call: ServiceCall) -> None:
        await answer.wait()

    for domain, service in (("switch", "turn_on"), ("switch", "turn_off"), ("number", "set_value"),
                            ("heatmiserneo", "hold_on"), ("heatmiserneo", "hold_off"), ("heatmiserneo", "set_away_mode")):
        hass.services.async_register(domain, service, stuck)
    yield answer
    answer.set()
    await hass.async_block_till_done()


async def _tap(hass, domain, service, data) -> asyncio.Task:
    """Press it, and give Hearth a moment without letting any device answer."""
    task = hass.async_create_task(hass.services.async_call(domain, service, data, blocking=True))
    for _ in range(20):
        await asyncio.sleep(0)
    return task


async def _done(hass, slow, task) -> None:
    assert not task.done()  # a device was still being waited for
    slow.set()
    await task
    await hass.async_block_till_done()


async def test_boosting_a_radiator_room(hass: HomeAssistant, slow) -> None:
    task = await _tap(hass, "hearth", "boost", {"entity_id": OFFICE_ROOM})
    room = hass.states.get(OFFICE_ROOM).attributes
    assert room["preset_mode"] == "boost"
    assert room["hvac_action"] == "heating"
    await _done(hass, slow, task)
    assert hass.states.get(OFFICE_ROOM).attributes["preset_mode"] == "boost"


async def test_boosting_a_floor(hass: HomeAssistant, slow) -> None:
    task = await _tap(hass, "hearth", "boost", {"entity_id": KITCHEN_ROOM, "temperature": 23})
    room = hass.states.get(KITCHEN_ROOM).attributes
    assert room["preset_mode"] == "boost"
    assert room["temperature"] == 23  # what was asked, not what the stat still says
    await _done(hass, slow, task)

    # A while later, the stat has settled at the boost's temperature.
    stat = hass.states.get(KITCHEN)
    hass.states.async_set(KITCHEN, stat.state, {**stat.attributes, "temperature": 23})
    hass.config_entries.async_entries("hearth")[0].runtime_data.zones["kitchen"]._settle_until = 0
    slow.clear()
    task = await _tap(hass, "hearth", "cancel_boost", {"entity_id": KITCHEN_ROOM})
    room = hass.states.get(KITCHEN_ROOM).attributes
    assert room["preset_mode"] == "none"
    assert room["temperature"] != 23  # the schedule's, though the stat is still at the boost's
    assert not room["reason"].startswith("Changed on the thermostat")
    await _done(hass, slow, task)


async def test_the_house_on_holiday(hass: HomeAssistant, slow) -> None:
    task = await _tap(hass, "select", "select_option", {"entity_id": HOUSE, "option": "holiday"})
    assert hass.states.get(HOUSE).state == "holiday"
    assert hass.states.get(OFFICE_ROOM).attributes["reason"].startswith("Holiday")
    await _done(hass, slow, task)


async def test_a_holiday_ends_every_boost(hass: HomeAssistant, slow) -> None:
    slow.set()
    for room in (OFFICE_ROOM, KITCHEN_ROOM):
        await hass.services.async_call("hearth", "boost", {"entity_id": room}, blocking=True)
    slow.clear()
    task = await _tap(hass, "select", "select_option", {"entity_id": HOUSE, "option": "holiday"})
    for room in (OFFICE_ROOM, KITCHEN_ROOM):
        assert hass.states.get(room).attributes["preset_mode"] == "none"
    await _done(hass, slow, task)


async def test_the_hot_water_buttons(hass: HomeAssistant, slow) -> None:
    task = await _tap(hass, "hearth", "boost_hot_water", {"minutes": 60})
    tank = hass.states.get(TANK)
    assert tank.state == "heating"
    assert tank.attributes["on_by_hand"] is True
    assert tank.attributes["status"].startswith("On by hand until 15:00")
    await _done(hass, slow, task)

    hass.states.async_set(HW, "on")
    await hass.async_block_till_done()
    slow.clear()
    task = await _tap(hass, "hearth", "stop_hot_water", {})
    tank = hass.states.get(TANK)
    assert tank.state == "off"
    assert tank.attributes["status"].startswith("Off by hand until")
    await _done(hass, slow, task)
