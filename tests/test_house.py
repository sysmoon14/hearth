"""Away, easing off, alerts and batteries."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from .conftest import KITCHEN, KITCHEN_ZONE, OFFICE, OFFICE_SENSOR, OFFICE_TRV, RELAY
from .test_zones import _setup, _tick

ROOM = "climate.office"


def _at(freezer, when: str) -> None:
    freezer.move_to(dt_util.as_utc(dt_util.parse_datetime(when)))


def _house(hass, mode: str):
    return hass.services.async_call("select", "select_option", {"entity_id": "select.hearth_house_mode", "option": mode}, blocking=True)


# --- away --------------------------------------------------------------------
async def test_a_short_trip_out_changes_nothing(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    await _setup(hass, calls, [OFFICE, KITCHEN_ZONE], away_after_minutes=45)
    assert hass.states.get(RELAY).state == "on"
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=20)
    assert hass.states.get(ROOM).attributes["temperature"] == 19.0
    assert hass.states.get(ROOM).attributes["set_back"] is False
    assert hass.states.get(RELAY).state == "on"
    assert hass.states.get("select.hearth_house_mode").attributes["away_from"] == "2026-11-13T08:15:00+00:00"
    await _house(hass, "home")
    await hass.async_block_till_done()
    assert not calls.of("heatmiserneo", "hold_on") and not calls.of("heatmiserneo", "hold_off")
    assert hass.states.get("select.hearth_house_mode").attributes["away_from"] is None


async def test_a_long_one_sets_the_rooms_back(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    entry = await _setup(hass, calls, [OFFICE, KITCHEN_ZONE], away_after_minutes=45)
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=46)
    assert hass.states.get(ROOM).attributes["temperature"] == 16.0
    assert hass.states.get(ROOM).attributes["reason"].startswith("Away")
    assert [h["hold_temperature"] for h in calls.of("heatmiserneo", "hold_on")] == [16.0]

    # Over a restart too: it doesn't start waiting again.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).attributes["temperature"] == 16.0

    await _house(hass, "home")
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).attributes["temperature"] == 19.0


async def test_a_room_that_keeps_to_its_schedule(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    await _setup(hass, calls, [{**OFFICE, "warm_while_away": True}, {**KITCHEN_ZONE, "warm_while_away": True}])
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=2)
    assert hass.states.get(ROOM).attributes["temperature"] == 19.0
    assert hass.states.get(RELAY).state == "on"
    assert not calls.of("heatmiserneo", "hold_on")
    await _house(hass, "holiday")
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).attributes["temperature"] == 10.0


async def test_a_room_that_keeps_to_its_schedule_warms_early(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T12:00:00+00:00")
    hass.states.async_set(OFFICE_SENSOR, "17.0")
    await _setup(hass, calls, [{**OFFICE, "warm_while_away": True}])
    for _ in range(2):
        await hass.services.async_call("hearth", "add_warm_up", {"entity_id": ROOM, "rise": 1, "minutes": 60}, blocking=True)
    await _house(hass, "away")
    hass.states.async_set(OFFICE_SENSOR, "17.1")
    _at(freezer, "2026-11-13T16:30:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).attributes["preheating"] is True


async def test_a_boost_on_the_way_home_lasts(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    await _setup(hass, calls, [KITCHEN_ZONE])
    await _house(hass, "away")
    await hass.services.async_call("hearth", "boost", {"entity_id": "climate.kitchen_2"}, blocking=True)
    await _tick(hass, freezer, minutes=5)
    await _house(hass, "home")
    await hass.async_block_till_done()
    assert not calls.of("heatmiserneo", "hold_off")
    assert calls.of("heatmiserneo", "hold_on")[-1]["hold_temperature"] == 22.0


# --- warm for bedtime ------------------------------------------------------------
ROSA = {**OFFICE, "warm_while_away": True}


def _person(hass, who: str, miles: float | None) -> None:
    """Somebody so many miles due north of home, or nowhere known."""
    where = {} if miles is None else {
        "latitude": hass.config.latitude + miles * 1609.344 / 111_195, "longitude": hass.config.longitude,
    }
    hass.states.async_set(f"person.{who}", "not_home", where)


def _warm(hass) -> bool:
    return hass.states.get(ROOM).attributes["set_back"] is False


async def test_warm_for_bedtime_while_someones_near(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T12:00:00+00:00")
    await _setup(hass, calls, [ROSA])
    _person(hass, "ben", 40)
    _person(hass, "alex", 6)
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=1)
    assert _warm(hass)  # one of them is near

    # Both a long way off: it cools, and says why.
    _person(hass, "alex", 40)
    _at(freezer, "2026-11-13T17:30:00+00:00")
    await _tick(hass, freezer, minutes=1)
    assert not _warm(hass)
    assert hass.states.get(ROOM).attributes["reason"] == "Away: held at 16°, too far to be back for bedtime"
    assert hass.states.get(RELAY).state == "off"

    # On the way back.
    _person(hass, "ben", 12)
    await _tick(hass, freezer, minutes=1)
    assert _warm(hass)


async def test_the_edge_of_near_doesnt_flick(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T12:00:00+00:00")
    await _setup(hass, calls, [ROSA])
    await _house(hass, "away")
    for miles, warm in ((14.9, True), (15.5, True), (17, False), (15.5, False), (14.9, True)):
        _person(hass, "ben", miles)
        await _tick(hass, freezer, minutes=1)
        assert _warm(hass) is warm, miles


async def test_not_knowing_where_anyone_is_changes_nothing(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T12:00:00+00:00")
    entry = await _setup(hass, calls, [ROSA])
    _person(hass, "ben", 40)
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=1)
    assert not _warm(hass)
    _person(hass, "ben", None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _tick(hass, freezer, minutes=1)
    assert not _warm(hass)
    # A new trip starts from home, so near.
    await _house(hass, "home")
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=1)
    assert _warm(hass)


async def test_not_home_in_time_is_out_for_the_night(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T14:00:00+00:00")
    await _setup(hass, calls, [ROSA])
    _person(hass, "ben", 2)  # staying round the corner
    await _house(hass, "away")
    _at(freezer, "2026-11-13T19:28:00+00:00")
    await _tick(hass, freezer, minutes=1)
    assert _warm(hass)
    await _tick(hass, freezer, minutes=2)
    assert not _warm(hass)
    assert hass.states.get(ROOM).attributes["reason"] == "Away: held at 16°, out for the night"
    # Not for the morning either, or the next evening.
    for when in ("2026-11-14T07:30:00+00:00", "2026-11-14T18:30:00+00:00"):
        _at(freezer, when)
        await _tick(hass, freezer, minutes=1)
        assert not _warm(hass), when
    await _house(hass, "home")
    await hass.async_block_till_done()
    assert _warm(hass)
    assert hass.states.get(ROOM).attributes["temperature"] == 19.0


async def test_leaving_late_is_out_for_the_night(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T20:15:00+00:00")
    await _setup(hass, calls, [ROSA])
    _person(hass, "ben", 2)
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=1)
    assert not _warm(hass)


async def test_the_time_to_be_home_by_is_the_clocks(hass: HomeAssistant, house, calls, freezer) -> None:
    """In summer, 19:30 is 18:30 UTC."""
    _at(freezer, "2026-07-10T14:00:00+00:00")
    await _setup(hass, calls, [ROSA])
    await _house(hass, "away")
    _at(freezer, "2026-07-10T18:25:00+00:00")
    await _tick(hass, freezer, minutes=1)
    assert _warm(hass)
    await _tick(hass, freezer, minutes=5)
    assert not _warm(hass)


async def test_a_floor_kept_warm_is_let_off_and_held_again(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T12:00:00+00:00")
    await _setup(hass, calls, [{**KITCHEN_ZONE, "warm_while_away": True}])
    on, off = (lambda: len(calls.of("heatmiserneo", "hold_on"))), (lambda: len(calls.of("heatmiserneo", "hold_off")))
    _person(hass, "ben", 40)
    await _house(hass, "away")
    await _tick(hass, freezer, minutes=1)
    assert (on(), off()) == (1, 0)
    _person(hass, "ben", 5)
    await _tick(hass, freezer, minutes=1)
    assert (on(), off()) == (1, 1)
    await _tick(hass, freezer, minutes=5)
    assert (on(), off()) == (1, 1)
    _person(hass, "ben", 40)
    await _tick(hass, freezer, minutes=1)
    assert (on(), off()) == (2, 1)


# --- the Away hold always comes off --------------------------------------------------
async def test_coming_home_during_a_restart_takes_the_hold_off(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    entry = await _setup(hass, calls, [KITCHEN_ZONE])
    await _house(hass, "away")
    await hass.async_block_till_done()
    assert calls.of("heatmiserneo", "hold_on")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    # Home before Hearth's first look round.
    await _house(hass, "home")
    await hass.async_block_till_done()
    assert calls.of("heatmiserneo", "hold_off") == [{"entity_id": KITCHEN}]


async def test_a_hold_from_before_is_taken_off_too(hass: HomeAssistant, house, calls, freezer, hass_storage) -> None:
    """1.0.0b14 didn't remember it had set one."""
    _at(freezer, "2026-11-13T12:00:00+00:00")
    hass_storage["hearth"] = {"version": 1, "minor_version": 2, "key": "hearth", "data": {
        "house_mode": "away", "away_since": "2026-11-13T09:00:00+00:00", "zones": {"kitchen": {"mode": "schedule"}}}}
    stat = hass.states.get(KITCHEN)
    hass.states.async_set(KITCHEN, stat.state, {**stat.attributes, "hold_on": True, "hold_temp": 16})
    await _setup(hass, calls, [KITCHEN_ZONE])
    await _house(hass, "home")
    await hass.async_block_till_done()
    assert calls.of("heatmiserneo", "hold_off")


async def test_a_hold_that_wont_come_off_is_tried_again(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    await _setup(hass, calls, [KITCHEN_ZONE])
    await _house(hass, "away")
    await hass.async_block_till_done()
    tries = []

    async def fails(call):
        tries.append(call)
        if len(tries) < 3:
            raise RuntimeError("the neoHub didn't answer")

    hass.services.async_register("heatmiserneo", "hold_off", fails)
    await _house(hass, "home")
    for _ in range(5):
        await _tick(hass, freezer, seconds=35)
    assert len(tries) == 3


async def test_the_hold_is_tried_again_if_it_didnt_take(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    await _setup(hass, calls, [KITCHEN_ZONE])
    tries = []

    async def fails(call):
        tries.append(call)
        if len(tries) < 2:
            raise RuntimeError("the neoHub didn't answer")

    hass.services.async_register("heatmiserneo", "hold_on", fails)
    await _house(hass, "away")
    for _ in range(4):
        await _tick(hass, freezer, seconds=35)
    assert len(tries) == 2


# --- off at the valve ----------------------------------------------------------
async def test_off_at_the_valve_is_remembered_over_a_restart(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    entry = await _setup(hass, calls, [OFFICE])
    await _tick(hass, freezer, minutes=2)
    hass.states.async_set(OFFICE_TRV, "off", hass.states.get(OFFICE_TRV).attributes)
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).attributes["reason"] == "Off: turned off at the valve, kept above 7°"
    await _tick(hass, freezer, minutes=2)
    hass.states.async_set(OFFICE_TRV, "heat", {**hass.states.get(OFFICE_TRV).attributes, "temperature": 20.0})
    await hass.async_block_till_done()
    room = hass.states.get(ROOM)
    assert room.state == "auto" and room.attributes["temperature"] == 20.0


# --- easing off ----------------------------------------------------------------
# The office: 19° from 07:00 to 10:00, then 16°.
@pytest.mark.parametrize(("when", "temp", "asks"), [
    ("08:30", 18.5, True),   # an hour and a half to go
    ("09:15", 18.5, False),  # nearly there, and nearly over
    ("09:15", 18.2, True),   # too cold to leave
])
async def test_easing_off_before_a_cooler_change(hass: HomeAssistant, house, calls, freezer, when, temp, asks) -> None:
    _at(freezer, f"2026-11-13T{when}:00+00:00")
    hass.states.async_set(OFFICE_SENSOR, str(temp))
    await _setup(hass, calls, [OFFICE])
    room = hass.states.get(ROOM)
    assert room.attributes["calling_for_heat"] is asks
    assert (room.attributes["status"] == "Easing off · 16° at 10:00") is not asks


async def test_a_room_already_heating_carries_on(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T08:55:00+00:00")
    hass.states.async_set(OFFICE_SENSOR, "18.2")
    await _setup(hass, calls, [OFFICE])
    assert hass.states.get(ROOM).attributes["calling_for_heat"] is True
    hass.states.async_set(OFFICE_SENSOR, "18.6")
    await _tick(hass, freezer, minutes=10)
    assert hass.states.get(ROOM).attributes["calling_for_heat"] is True


async def test_a_nudge_up_isnt_eased_off(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T09:15:00+00:00")
    hass.states.async_set(OFFICE_SENSOR, "18.5")
    await _setup(hass, calls, [OFFICE])
    await hass.services.async_call("climate", "set_temperature", {"entity_id": ROOM, "temperature": 19}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).attributes["calling_for_heat"] is True


async def test_a_short_warm_spell_is_only_eased_off_in_its_second_half(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T06:05:00+00:00")
    await _setup(hass, calls, [OFFICE])
    day = [{"time": "06:00", "temp": 20}, {"time": "06:30", "temp": 16}]
    await hass.services.async_call("hearth", "set_schedule", {"entity_id": ROOM, "weekdays": day, "weekends": day}, blocking=True)
    hass.states.async_set(OFFICE_SENSOR, "19.5")
    await _tick(hass, freezer, seconds=35)
    assert hass.states.get(ROOM).attributes["calling_for_heat"] is True
    hass.states.async_set(OFFICE_SENSOR, "20.1")
    await _tick(hass, freezer, minutes=12)
    hass.states.async_set(OFFICE_SENSOR, "19.5")
    await _tick(hass, freezer, minutes=1)
    assert hass.states.get(ROOM).attributes["calling_for_heat"] is False


# --- alerts and batteries --------------------------------------------------------
PHONES = ["notify.ben", "notify.alex"]


def _battery(hass, level: str, platform: str = "mqtt", suffix: str = "battery") -> str:
    registry = er.async_get(hass)
    valve = registry.async_get(OFFICE_TRV)
    entry = registry.async_get_or_create(
        "sensor", platform, f"office_trv_{suffix}", suggested_object_id=f"office_trv_{suffix}",
        device_id=valve.device_id, original_device_class="battery",
    )
    hass.states.async_set(entry.entity_id, level, {"device_class": "battery"})
    return entry.entity_id


async def test_phones_are_told_once_about_a_problem_that_lasts(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    calls.register("notify", "send_message")
    sent = lambda: calls.of("notify", "send_message")  # noqa: E731
    entry = await _setup(hass, calls, [OFFICE], alert_phones=PHONES)
    valve = hass.states.get(OFFICE_TRV)
    hass.states.async_set(OFFICE_TRV, "unavailable")
    await _tick(hass, freezer, minutes=5)
    assert not sent()
    await _tick(hass, freezer, minutes=15)
    assert [(s["entity_id"], s["message"]) for s in sent()] == [
        (p, "Office: Can't heat: the valve is offline") for p in PHONES
    ]
    await _tick(hass, freezer, minutes=30)
    assert len(sent()) == 2

    # A restart doesn't tell them again.
    await _tick(hass, freezer, seconds=10)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for _ in range(3):
        await _tick(hass, freezer, minutes=10)
    assert len(sent()) == 2

    # Fixed for a while, then back: that's news.
    hass.states.async_set(OFFICE_TRV, valve.state, valve.attributes)
    for _ in range(3):
        await _tick(hass, freezer, minutes=10)
    hass.states.async_set(OFFICE_TRV, "unavailable")
    for _ in range(3):
        await _tick(hass, freezer, minutes=10)
    assert len(sent()) == 4


async def test_one_phone_failing_doesnt_stop_the_other(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    got = []

    async def send(call):
        phone = call.data["entity_id"]
        got.append(phone)
        if phone in ("notify.ben", ["notify.ben"]):
            raise RuntimeError("phone off")

    hass.services.async_register("notify", "send_message", send)
    await _setup(hass, calls, [OFFICE], alert_phones=PHONES)
    hass.states.async_set(OFFICE_TRV, "unavailable")
    for _ in range(3):
        await _tick(hass, freezer, minutes=10)
    assert len(got) == 2


async def test_no_phones_no_alerts(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    calls.register("notify", "send_message")
    await _setup(hass, calls, [OFFICE])
    hass.states.async_set(OFFICE_TRV, "unavailable")
    for _ in range(3):
        await _tick(hass, freezer, minutes=10)
    assert ir.async_get(hass).async_get_issue("hearth", "room_office")
    assert not calls.of("notify", "send_message")


async def test_a_low_battery_is_a_problem(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    calls.register("notify", "send_message")
    battery = _battery(hass, "12")
    # Battery Notes' copy of it isn't another battery.
    _battery(hass, "12", platform="battery_notes", suffix="battery_plus")
    await _setup(hass, calls, [OFFICE], alert_phones=PHONES[:1])
    await _tick(hass, freezer, minutes=16)
    issues = [i for (d, i) in ir.async_get(hass).issues if d == "hearth"]
    assert issues == [f"battery_{battery}"]
    assert [s["message"] for s in calls.of("notify", "send_message")] == ["The Office valve's battery is low (12%)"]
    # Counting down isn't news.
    hass.states.async_set(battery, "11", {"device_class": "battery"})
    await _tick(hass, freezer, minutes=16)
    assert len(calls.of("notify", "send_message")) == 1
    hass.states.async_set(battery, "100", {"device_class": "battery"})
    await _tick(hass, freezer, minutes=1)
    assert not [i for (d, i) in ir.async_get(hass).issues if d == "hearth"]


async def test_a_battery_that_never_says_is_mentioned_quietly(hass: HomeAssistant, house, calls, freezer) -> None:
    _at(freezer, "2026-11-13T07:30:00+00:00")
    calls.register("notify", "send_message")
    _battery(hass, "unknown")
    await _setup(hass, calls, [OFFICE], alert_phones=PHONES)
    await _tick(hass, freezer, minutes=16)
    assert not [i for (d, i) in ir.async_get(hass).issues if d == "hearth"]
    hass.states.async_set(OFFICE_SENSOR, "18.1")
    freezer.tick(timedelta(hours=73))
    hass.states.async_set(OFFICE_SENSOR, "18.2")
    for _ in range(2):
        await _tick(hass, freezer, minutes=16)
    assert "batteries_silent" in [i for (d, i) in ir.async_get(hass).issues if d == "hearth"]
    assert not calls.of("notify", "send_message")


# --- the panel --------------------------------------------------------------------
async def test_the_new_settings_are_saved(hass: HomeAssistant, house, calls, hass_ws_client) -> None:
    entry = await _setup(hass, calls, [OFFICE])
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "hearth/save_house", "settings": {"away_after_minutes": 30, "alert_phones": PHONES}})
    assert (await ws.receive_json())["success"]
    await hass.async_block_till_done()
    assert entry.options["away_after_minutes"] == 30 and entry.options["alert_phones"] == PHONES
    await ws.send_json({"id": 2, "type": "hearth/save_house", "settings": {"alert_phones": ["light.hall"]}})
    assert not (await ws.receive_json())["success"]
    await ws.send_json({"id": 10, "type": "hearth/save_house", "settings": {"near_miles": 20, "home_by": "20:00"}})
    assert (await ws.receive_json())["success"]
    await hass.async_block_till_done()
    assert entry.options["near_miles"] == 20 and entry.options["home_by"] == "20:00"
    await ws.send_json({"id": 11, "type": "hearth/save_house", "settings": {"home_by": "half seven"}})
    assert not (await ws.receive_json())["success"]
    room = {"id": "office", "name": "Office", "kind": "radiator", "trvs": [OFFICE_TRV], "sensor": OFFICE_SENSOR}
    await ws.send_json({"id": 13, "type": "hearth/save_room", "room": {**room, "warm_while_away": True}})
    assert (await ws.receive_json())["success"]
    await hass.async_block_till_done()
    await ws.send_json({"id": 14, "type": "hearth/info"})
    info = (await ws.receive_json())["result"]
    assert info["rooms"][0]["warm_while_away"] is True
    assert info["settings"]["alert_phones"] == PHONES
    await ws.send_json({"id": 15, "type": "hearth/save_room", "room": room})
    assert (await ws.receive_json())["success"]
    await hass.async_block_till_done()
    assert "warm_while_away" not in entry.options["zones"][0]
