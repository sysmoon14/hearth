"""With a tank sensor, the tank is topped up ahead of each "ready by" time."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.hearth import hotwater

from .conftest import OFFICE, OFFICE_SENSOR, hearth_entry

HW = "switch.boiler_call_for_hot_water"
TANK = "water_heater.hearth_hot_water"
PROBE = "sensor.cylinder_temperature"
LONDON = ZoneInfo("Europe/London")


def _at(h: int, m: int = 0) -> datetime:
    return datetime(2026, 11, 16, h, m, tzinfo=LONDON)


def _ahead(temp: float, now: datetime, due: datetime | None) -> bool:
    return hotwater.top_up_ahead(temp, 57, 50, now, _at(18), due)


def test_topped_up_before_the_rooms_start() -> None:
    # The rooms start at 14:30: the tank has from 13:00.
    assert not _ahead(53, _at(12, 59), _at(14, 30))
    assert _ahead(53, _at(13), _at(14, 30))
    # No room is due before 18:00: it has until then.
    assert not _ahead(51, _at(16, 29), None)
    assert _ahead(51, _at(16, 30), None)
    assert _ahead(51, _at(16, 30), _at(20))


def test_left_alone_when_it_will_last_or_is_nearly_full() -> None:
    # 1.25° an hour: 55° at 14:30 is still over 50° at 18:00.
    assert not _ahead(55, _at(14, 30), _at(15))
    # A run just finished at noon would be 49.5° by 18:00, but there's
    # nothing worth heating yet: no short bursts.
    assert not _ahead(56.9, _at(12), _at(13))


async def _setup(hass, calls, freezer, tank, **options):
    # The office goes from 16° to 19° at 17:00, and hasn't learned to start early.
    hass.states.async_set(OFFICE_SENSOR, "17.0")
    hass.states.async_set(HW, "off")
    hass.states.async_set(PROBE, str(tank), {"device_class": "temperature"})
    entry = hearth_entry(hass, [OFFICE], **{
        "hot_water_switch": HW, "hot_water_sensor": PROBE, "hot_water_target": 57, "hot_water_reheat_below": 50,
        "hot_water_weekly_to": 0, **options,
    })
    assert await async_setup_component(hass, "climate", {})
    assert await async_setup_component(hass, "select", {})
    calls.patch_climate()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _look(hass, freezer, tank, when=None) -> None:
    if when is not None:
        freezer.move_to(dt_util.parse_datetime(when))
    for _ in range(2):
        freezer.tick(timedelta(seconds=35))
        hass.states.async_set(PROBE, str(tank), {"device_class": "temperature"}, force_update=True)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def test_the_tank_is_hot_before_the_evening_warm_up(hass: HomeAssistant, house, calls, freezer) -> None:
    freezer.move_to(dt_util.parse_datetime("2026-11-16T14:00:00+00:00"))
    await _setup(hass, calls, freezer, 54)
    assert hass.states.get(TANK).attributes["status"] == "Hot · 54°"

    # Too soon: the office starts at 17:00, so the tank has from 15:30.
    await _look(hass, freezer, 52.5, "2026-11-16T15:20:00+00:00")
    assert hass.states.get(HW).state == "off"

    await _look(hass, freezer, 52, "2026-11-16T15:30:00+00:00")
    assert hass.states.get(HW).state == "on"
    assert hass.states.get(TANK).attributes["status"] == "Heating to 57° for 18:00 · 52° now"

    # It's an ordinary run: on to full, then left alone.
    await _look(hass, freezer, 57)
    assert hass.states.get(HW).state == "off"
    await _look(hass, freezer, 56, "2026-11-16T16:20:00+00:00")
    assert hass.states.get(HW).state == "off"


async def test_nothing_ahead_without_ready_by_times(hass: HomeAssistant, house, calls, freezer) -> None:
    freezer.move_to(dt_util.parse_datetime("2026-11-16T15:30:00+00:00"))
    await _setup(hass, calls, freezer, 52, hot_water_ready_by=[])
    assert hass.states.get(HW).state == "off"
    assert hass.states.get(TANK).attributes["status"] == "Hot · 52°"


async def test_a_top_up_ahead_still_waits_for_the_radiators(hass: HomeAssistant, house, calls, freezer) -> None:
    freezer.move_to(dt_util.parse_datetime("2026-11-16T15:35:00+00:00"))
    hass.states.async_set(OFFICE_SENSOR, "17.0")
    await _setup(hass, calls, freezer, 52, off_temp=5)
    assert hass.states.get(HW).state == "on"
    hass.states.async_set(OFFICE_SENSOR, "15.0")  # the office gets cold and asks
    await _look(hass, freezer, 53)
    assert hass.states.get(HW).state == "off"
    assert hass.states.get(TANK).state == "waiting"
