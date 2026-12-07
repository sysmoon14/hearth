"""The hot water and the underfloor take turns."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from .conftest import KITCHEN, KITCHEN_ZONE, OFFICE, OFFICE_SENSOR, RELAY, hearth_entry

HW = "switch.boiler_call_for_hot_water"
TANK = "water_heater.hearth_hot_water"
PROBE = "sensor.cylinder_temperature"
ROOM = "climate.kitchen_2"


def _at(freezer, when: str) -> None:
    freezer.move_to(dt_util.as_utc(dt_util.parse_datetime(when)))


def _tank(hass, temp: float) -> None:
    hass.states.async_set(PROBE, str(temp), {"device_class": "temperature"}, force_update=True)


def _floor(hass, action: str, **attrs) -> None:
    state = hass.states.get(KITCHEN)
    hass.states.async_set(KITCHEN, "heat", {**state.attributes, "hvac_action": action, **attrs})


async def _pass(hass, freezer, seconds=35, times=1, tank=None):
    for _ in range(times):
        freezer.tick(timedelta(seconds=seconds))
        if tank is not None:
            _tank(hass, tank)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def _setup(hass, calls, tank, **options):
    hass.states.async_set(HW, "off")
    _tank(hass, tank)
    entry = hearth_entry(
        hass, [OFFICE, KITCHEN_ZONE], hot_water_switch=HW, hot_water_sensor=PROBE,
        hot_water_target=60, hot_water_reheat_below=50, hot_water_heat_anyway_below=45, **options,
    )
    assert await async_setup_component(hass, "climate", {})
    assert await async_setup_component(hass, "select", {})
    calls.patch_climate()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _holds(calls) -> list[dict]:
    return calls.of("heatmiserneo", "hold_on")


def _house(hass, mode: str):
    return hass.services.async_call("select", "select_option", {"entity_id": "select.hearth_house_mode", "option": mode}, blocking=True)


async def test_the_hot_water_waits_for_a_floor(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T01:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 48)  # wants topping up, but can wait
    assert hass.states.get(HW).state == "off"
    tank = hass.states.get(TANK)
    assert tank.state == "waiting"
    assert tank.attributes["status"] == "Waiting for the underfloor: Kitchen is heating"
    assert not _holds(calls)

    _floor(hass, "idle")
    await _pass(hass, freezer, tank=48)
    assert hass.states.get(HW).state == "on"


async def test_a_floor_starting_stops_the_hot_water(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T01:00:00+00:00")
    await _setup(hass, calls, 48)
    assert hass.states.get(HW).state == "on"
    _floor(hass, "preheating")
    await _pass(hass, freezer, tank=55)
    assert hass.states.get(HW).state == "off"
    assert not _holds(calls)
    # And it isn't taken for somebody turning it off.
    assert hass.states.get(TANK).attributes["off_by_hand_since"] is None


async def test_both_heating_says_so(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T01:00:00+00:00")
    hass.states.async_set(OFFICE_SENSOR, "14.0")
    _floor(hass, "heating")
    await _setup(hass, calls, 48)
    assert hass.states.get(TANK).attributes["status"] == "Waiting for the heating: Office, Kitchen are heating"


async def test_too_cold_to_wait_holds_the_floor_off(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T01:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 35)
    # The floor is stopped first, then the tank heats.
    assert [(h["hold_temperature"], h["hold_duration"]) for h in _holds(calls)] == [(7.0, "00:45:00")]
    assert hass.states.get(HW).state == "off"
    assert hass.states.get(TANK).attributes["status"] == "Too cold to wait: stopping the Kitchen floor first · 35° now"
    _floor(hass, "idle", temperature=7.0)
    await _pass(hass, freezer, tank=36)
    assert hass.states.get(HW).state == "on"
    room = hass.states.get(ROOM)
    assert room.attributes["status"] == "Paused while the hot water heats"
    assert room.attributes["temperature"] != 7.0  # the room's own target, not the hold
    assert "Changed on the thermostat" not in room.attributes["reason"]

    # Held for as long as it takes, not sent every time.
    await _pass(hass, freezer, seconds=60, times=10, tank=44)
    assert len(_holds(calls)) == 1
    await _pass(hass, freezer, seconds=60, times=15, tank=47)
    assert len(_holds(calls)) == 2

    # Back to the top-up line: the floor is let go.
    assert not calls.of("heatmiserneo", "hold_off")
    await _pass(hass, freezer, tank=50.5)
    assert calls.of("heatmiserneo", "hold_off") == [{"entity_id": KITCHEN}]
    assert hass.states.get(ROOM).attributes["status"] != "Paused while the hot water heats"


async def test_a_floor_that_wont_stop_shares(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T01:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 35)
    await _pass(hass, freezer, times=4, tank=35)
    assert hass.states.get(HW).state == "off"
    await _pass(hass, freezer, times=6, tank=35)
    assert hass.states.get(HW).state == "on"
    assert 2 <= len(_holds(calls)) <= 4  # asked again, but not every time


async def test_by_hand_holds_the_floor_off(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T12:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 55)
    await hass.services.async_call("hearth", "boost_hot_water", {"minutes": 60}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(HW).state == "on"
    assert len(_holds(calls)) == 1
    _floor(hass, "idle")
    await _pass(hass, freezer, tank=57)
    await hass.services.async_call("hearth", "stop_hot_water", {}, blocking=True)
    await _pass(hass, freezer, tank=57)
    assert hass.states.get(HW).state == "off"
    assert len(calls.of("heatmiserneo", "hold_off")) == 1


async def test_a_boost_while_held_off_starts_when_its_let_go(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T12:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 35)
    _floor(hass, "idle")
    await _pass(hass, freezer, tank=36)
    await hass.services.async_call("hearth", "boost", {"entity_id": ROOM, "minutes": 120}, blocking=True)
    assert [h["hold_temperature"] for h in _holds(calls)] == [7.0]
    await _pass(hass, freezer, seconds=60, times=10, tank=44)
    await _pass(hass, freezer, tank=51)
    last = _holds(calls)[-1]
    assert last["hold_temperature"] == 22.0 and last["hold_duration"] == "01:49:00"
    assert not calls.of("heatmiserneo", "hold_off")


async def test_a_nudge_while_held_off_is_kept(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T12:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 35)
    _floor(hass, "idle")
    await _pass(hass, freezer, tank=36)
    await hass.services.async_call("climate", "set_temperature", {"entity_id": ROOM, "temperature": 20.5}, blocking=True)
    stat = lambda: [c for c in calls.of("climate", "set_temperature") if c["entity_id"] == KITCHEN]  # noqa: E731
    assert not stat()
    await _pass(hass, freezer, tank=51)
    assert stat()[-1]["temperature"] == 20.5


async def test_away_while_held_off(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T07:00:00+00:00")  # the schedule wants 19°
    _floor(hass, "heating")
    await _setup(hass, calls, 35)
    _floor(hass, "idle")
    await _pass(hass, freezer, tank=36)
    await _house(hass, "away")
    await _pass(hass, freezer, tank=40)
    assert [h["hold_temperature"] for h in _holds(calls)] == [7.0]
    await _pass(hass, freezer, tank=51)
    assert [h["hold_temperature"] for h in _holds(calls)] == [7.0, 16.0]
    # Home again while held off for the next time: the hot water's hold stays.
    _floor(hass, "heating")
    await _pass(hass, freezer, tank=35)
    assert _holds(calls)[-1]["hold_temperature"] == 7.0
    await _house(hass, "home")
    assert not calls.of("heatmiserneo", "hold_off")


async def test_a_restart_lets_the_floor_go(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T12:00:00+00:00")
    _floor(hass, "heating")
    entry = await _setup(hass, calls, 35)
    _floor(hass, "idle")
    await _pass(hass, freezer, tank=36)
    assert not calls.of("heatmiserneo", "hold_off")
    _tank(hass, 55)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _pass(hass, freezer, tank=55)
    assert calls.of("heatmiserneo", "hold_off")


async def test_letting_go_is_tried_again(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T12:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 35)
    _floor(hass, "idle")
    await _pass(hass, freezer, tank=36)
    tries = []

    async def fails(call):
        tries.append(call)
        if len(tries) < 3:
            raise RuntimeError("the neoHub didn't answer")

    hass.services.async_register("heatmiserneo", "hold_off", fails)
    await _pass(hass, freezer, tank=51)
    assert hass.states.get(ROOM).attributes["status"] == "Paused while the hot water heats"
    await _pass(hass, freezer, times=5, tank=51)
    assert len(tries) == 3
    assert hass.states.get(ROOM).attributes["status"] != "Paused while the hot water heats"


async def test_the_switch_going_lets_the_floor_go(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T12:00:00+00:00")
    _floor(hass, "heating")
    await _setup(hass, calls, 35)
    _floor(hass, "idle")
    await _pass(hass, freezer, tank=36)
    hass.states.async_set(HW, "unavailable")
    await _pass(hass, freezer, tank=36)
    assert calls.of("heatmiserneo", "hold_off")


async def test_radiators_still_share_with_a_tank_too_cold_to_wait(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-16T01:00:00+00:00")
    hass.states.async_set(OFFICE_SENSOR, "14.0")
    await _setup(hass, calls, 35)
    assert hass.states.get(RELAY).state == "on"
    assert hass.states.get(HW).state == "on"
    assert not _holds(calls)
