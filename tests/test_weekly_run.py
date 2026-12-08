"""A tank kept below 60° is heated to it once a week."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.hearth.hotwater import TankState

from .conftest import OFFICE, OFFICE_SENSOR, hearth_entry

HW = "switch.boiler_call_for_hot_water"
TANK = "water_heater.hearth_hot_water"
PROBE = "sensor.cylinder_temperature"


async def _look(hass, freezer, tank, later=timedelta(seconds=35), times=2) -> None:
    """Some time later, with the tank at so many degrees."""
    for step in (later, *[timedelta(seconds=35)] * (times - 1)):
        freezer.tick(step)
        hass.states.async_set(PROBE, str(tank), {"device_class": "temperature"}, force_update=True)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def _setup(hass, calls, freezer, tank, **options):
    # A Monday, with the office warm enough to leave the boiler alone.
    freezer.move_to(dt_util.parse_datetime("2026-11-16T08:00:00+00:00"))
    hass.states.async_set(OFFICE_SENSOR, "25.0")
    hass.states.async_set(HW, "off")
    hass.states.async_set(PROBE, str(tank), {"device_class": "temperature"})
    entry = hearth_entry(hass, [OFFICE], **{
        "hot_water_switch": HW, "hot_water_sensor": PROBE, "hot_water_target": 57, "hot_water_reheat_below": 50, **options,
    })
    assert await async_setup_component(hass, "climate", {})
    assert await async_setup_component(hass, "select", {})
    calls.patch_climate()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _on(hass) -> bool:
    return hass.states.get(HW).state == "on"


def _said(hass) -> str:
    return hass.states.get(TANK).attributes["status"]


async def test_a_run_stops_at_full_but_once_a_week_at_60(hass: HomeAssistant, house, calls, freezer) -> None:
    await _setup(hass, calls, freezer, 61)
    tank = hass.states.get(TANK).attributes
    assert tank["weekly_to"] == 60 and tank["full_at"] == 57
    assert dt_util.parse_datetime(tank["weekly_due"]) - dt_util.utcnow() == timedelta(days=7)

    # An ordinary run stops at 57°.
    await _look(hass, freezer, 49, timedelta(days=3))
    assert _on(hass) and _said(hass) == "Heating to 57° · 49° now"
    await _look(hass, freezer, 57)
    assert not _on(hass)

    # A week after it was last at 60° it's due, but waits for a top-up.
    await _look(hass, freezer, 53, timedelta(days=4))
    assert not _on(hass) and _said(hass) == "Hot · 53°"
    await _look(hass, freezer, 49)
    assert _on(hass) and _said(hass) == "Weekly run to 60° · 49° now"
    tank = hass.states.get(TANK).attributes
    assert tank["full_at"] == 60 and tank["temperature"] == 60

    # Past 57°, all the way up. Then it's done for another week.
    await _look(hass, freezer, 59.8)
    assert _on(hass)
    await _look(hass, freezer, 60)
    assert not _on(hass) and _said(hass) == "Hot · 60°"
    assert hass.states.get(TANK).attributes["full_at"] == 57
    await _look(hass, freezer, 49, timedelta(days=1))
    assert _said(hass) == "Heating to 57° · 49° now"


async def test_a_weekly_run_the_radiators_stop_is_carried_on(hass: HomeAssistant, house, calls, freezer) -> None:
    await _setup(hass, calls, freezer, 49)  # never seen hot: due now
    assert _on(hass) and _said(hass) == "Weekly run to 60° · 49° now"
    hass.states.async_set(OFFICE_SENSOR, "12.0")
    await _look(hass, freezer, 58)
    assert not _on(hass) and hass.states.get(TANK).state == "waiting"
    hass.states.async_set(OFFICE_SENSOR, "25.0")
    await _look(hass, freezer, 58, times=20)
    assert _on(hass) and _said(hass) == "Weekly run to 60° · 58° now"


async def test_on_by_hand_goes_all_the_way_when_its_due(hass: HomeAssistant, house, calls, freezer) -> None:
    await _setup(hass, calls, freezer, 55)
    assert not _on(hass)
    await hass.services.async_call("hearth", "boost_hot_water", {"minutes": 60}, blocking=True)
    await _look(hass, freezer, 58)
    assert _on(hass) and "heating to 60°, 58° now" in _said(hass)
    await _look(hass, freezer, 60)
    assert not _on(hass)


async def test_the_week_is_remembered_over_a_restart(hass: HomeAssistant, house, calls, freezer) -> None:
    entry = await _setup(hass, calls, freezer, 60)
    due = hass.states.get(TANK).attributes["weekly_due"]
    await _look(hass, freezer, 52, timedelta(days=2))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(TANK).attributes["weekly_due"] == due
    # And from before there was one.
    assert TankState.from_dict({"mine": True}).hot_due is None


async def test_a_tank_that_never_gets_there_is_a_problem(hass: HomeAssistant, house, calls, freezer) -> None:
    entry = await _setup(hass, calls, freezer, 60)
    tank = entry.runtime_data.hot_water
    await _look(hass, freezer, 56, timedelta(days=13))
    assert tank.problem() is None
    await _look(hass, freezer, 56, timedelta(days=1))
    assert tank.problem().startswith("The tank hasn't reached 60° for 14 days")
    await _look(hass, freezer, 60)
    assert tank.problem() is None


async def test_a_long_holiday_isnt_a_problem_but_is_due_after(hass: HomeAssistant, house, calls, freezer) -> None:
    entry = await _setup(hass, calls, freezer, 60)
    tank = entry.runtime_data.hot_water
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.hearth_house_mode", "option": "holiday"}, blocking=True)
    await _look(hass, freezer, 20, timedelta(days=21))
    assert not _on(hass) and tank.problem() is None
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.hearth_house_mode", "option": "home"}, blocking=True)
    await _look(hass, freezer, 20)
    assert tank.problem() is None
    assert _on(hass) and _said(hass) == "Weekly run to 60° · 20° now"


async def test_not_needed_when_every_run_goes_that_hot(hass: HomeAssistant, house, calls, freezer) -> None:
    await _setup(hass, calls, freezer, 49, hot_water_target=60)
    assert _said(hass) == "Heating to 60° · 49° now"
    assert hass.states.get(TANK).attributes["weekly_to"] is None
