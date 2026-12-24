"""The house: zones, Home/Away/Holiday, and the call for heat for the radiators.

Hearth asks the boiler for heat one way only: it turns a switch on while any
radiator room wants heat, and off when none does.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, time, timedelta
from functools import partial
import logging
import time as monotonic
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, location

from .const import (
    CONF_ALERTS,
    CONF_AWAY_AFTER,
    CONF_BOILER_SWITCH,
    CONF_HOME_BY,
    CONF_HW_SWITCH,
    CONF_NEAR_MILES,
    CONF_OFF_DELAY,
    CONF_ON_DELAY,
    CONF_ZONE_ID,
    CONF_ZONES,
    DEFAULTS,
    DEMAND_BELOW,
    DOMAIN,
    HANDOVER_SECONDS,
    HOUSE_AWAY,
    HOUSE_HOLIDAY,
    HOUSE_HOME,
    HOUSE_MODES,
    KIND_RADIATOR,
    PROBLEM_AFTER_SECONDS,
    SEED_DAYS,
    STORAGE_KEY,
    STORAGE_MINOR_VERSION,
    STORAGE_VERSION,
)
from . import batteries, preheat
from .hotwater import HotWater, TankState
from .zone import RadiatorZone, UnderfloorZone, Zone, ZoneState, make_zone

_LOGGER = logging.getLogger(__name__)

SIGNAL_UPDATE = f"{DOMAIN}_update"
# The longest the recorder may take to answer before learning gives up.
SEED_TIMEOUT = 120
TICK = timedelta(seconds=30)
# How often to look again for which devices have batteries.
BATTERY_LOOK = 600
METRES_A_MILE = 1609.344
# Someone who's near has to go this much further before they aren't, so a
# room isn't warmed and cooled in turn by somebody on the edge.
NEAR_SLACK = 1.1


class HearthStore(Store):
    """What Hearth remembers, brought up to date when it's older."""

    async def _async_migrate_func(self, old_major: int, old_minor: int, data: dict[str, Any]) -> dict[str, Any]:
        if old_major == 1 and old_minor < 2:
            for zone in (data.get("zones") or {}).values():
                zone["warmups"] = [w for w in zone.get("warmups") or [] if w.get("source") != "history"]
        return data


class Hearth:
    """Runs every zone and decides when the radiators need the boiler."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.settings: dict[str, Any] = {**DEFAULTS, **entry.data, **entry.options}
        self.zones: dict[str, Zone] = {}
        # The cylinder, when a hot water boost has been chosen.
        self.hot_water: HotWater | None = None
        self.house_mode = HOUSE_HOME
        self.store: Store = HearthStore(hass, STORAGE_VERSION, STORAGE_KEY, minor_version=STORAGE_MINOR_VERSION)
        # Set once Hearth has stopped: anything of its still running (a
        # profile on its way to the neoHub) must leave the house alone.
        self.stopped = False
        # One look at the house at a time: a second one waits its turn.
        self._evaluating = asyncio.Lock()
        self._switch_missing = False
        # When a Holiday ends by itself, if it was given a day to.
        self.holiday_until: datetime | None = None
        # When the house was last set to Away, while it is.
        self.away_since: datetime | None = None
        # Whether one of the household was near home when last heard from.
        self.near = True
        # Problems seen, since when, and the ones raised as repairs.
        self._problem_since: dict[str, float] = {}
        self._issues: set[str] = set()
        # Problems phones have been told about, and since when each has been
        # gone: kept over a restart, so one isn't told twice.
        self._told: set[str] = set()
        self._gone_since: dict[str, float] = {}
        self._batteries: list[batteries.Battery] = []
        self._batteries_at: float | None = None
        self.context = Context()
        self._unsubs: list[Callable[[], None]] = []
        self._eval_pending: Callable[[], None] | None = None
        # The call for heat, debounced.
        self.demand = False
        self._raw_demand = False
        self._raw_since = monotonic.monotonic()
        self._switch_sent: tuple[bool, float] | None = None
        self.last_boiler_command: str | None = None
        self._seeding: asyncio.Task | None = None
        self.seed_status = "not needed"

    @property
    def boiler_switch(self) -> str | None:
        return self.settings.get(CONF_BOILER_SWITCH) or None

    @property
    def radiator_zones(self) -> list[RadiatorZone]:
        return [z for z in self.zones.values() if isinstance(z, RadiatorZone)]

    @property
    def underfloor_zones(self) -> list[UnderfloorZone]:
        return [z for z in self.zones.values() if isinstance(z, UnderfloorZone)]

    # --- lifecycle --------------------------------------------------------
    async def async_start(self) -> None:
        # Hearth reloading: carry on from the call for heat it left, rather
        # than dropping it and waiting out the on delay.
        if cancel := self.hass.data.setdefault(DOMAIN, {}).pop("handover", None):
            cancel()
        switch = self.hass.states.get(self.boiler_switch) if self.boiler_switch else None
        if switch is not None and switch.state == "on":
            self.demand = self._raw_demand = True
        stored = await self.store.async_load() or {}
        self.house_mode = stored.get("house_mode", HOUSE_HOME)
        if self.house_mode not in HOUSE_MODES:
            self.house_mode = HOUSE_HOME
        until = stored.get("holiday_until")
        self.holiday_until = dt_util.parse_datetime(until) if until and self.house_mode == HOUSE_HOLIDAY else None
        if self.house_mode == HOUSE_AWAY:
            since = stored.get("away_since")
            # Away from before 1.0.0b14: long enough ago to be set back.
            self.away_since = (dt_util.parse_datetime(since) if since else None) or dt_util.utc_from_timestamp(0)
            self.near = bool(stored.get("near", True))
        self._told = set(stored.get("told") or [])
        saved = stored.get("zones", {})
        for config in self.settings.get(CONF_ZONES, []):
            zone = make_zone(self, config, ZoneState.from_dict(saved.get(config[CONF_ZONE_ID])))
            self.zones[zone.id] = zone
        for zone in self.zones.values():
            try:
                await zone.async_start()
            except Exception:  # noqa: BLE001 - one room mustn't stop the rest
                _LOGGER.exception("%s couldn't start cleanly", zone.name)

        if self.settings.get(CONF_HW_SWITCH):
            self.hot_water = HotWater(self, TankState.from_dict(stored.get("hot_water")))
        watched = {e for z in self.zones.values() for e in z.watched_entities()}
        if self.hot_water:
            watched.update(self.hot_water.watched_entities())
        if self.boiler_switch:
            watched.add(self.boiler_switch)
        if watched:
            self._unsubs.append(
                async_track_state_change_event(self.hass, list(watched), self._state_changed)
            )
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, TICK))
        self.async_save()
        await self.async_evaluate()
        if any(z.sensor and not z.state.seeded for z in self.radiator_zones):
            self.seed_status = "starting"
            self._seeding = self.hass.async_create_background_task(self._async_seed(), "hearth: learn warm-ups")

    async def async_stop(self, final: bool = True) -> None:
        """Leave the boiler safe: nothing will turn the switch off once Hearth
        has gone. When Home Assistant stops, that's straight away; when Hearth
        only unloads (to reload, say), a little later, unless it's back by then."""
        self.stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._eval_pending:
            self._eval_pending()
        if self._seeding and not self._seeding.done():
            self._seeding.cancel()
        for issue in self._issues:
            ir.async_delete_issue(self.hass, DOMAIN, issue)
        self._issues.clear()
        if final and self.hot_water:
            await self.hot_water.async_shutdown()
        await self._leave_safe(final)
        # What's waiting to be saved is saved now: a Hearth that's reloading
        # is about to read it, and a late save would overwrite the new one's.
        await self.store.async_save(self._data())

    async def _leave_safe(self, final: bool) -> None:
        if not self.radiator_zones or not self.boiler_switch:
            return
        if final:
            await self._send_switch(False, force=True)
            return
        switch = self.boiler_switch

        async def _off(_now: datetime) -> None:
            self.hass.data.get(DOMAIN, {}).pop("handover", None)
            state = self.hass.states.get(switch)
            if state is not None and state.state == "on":
                _LOGGER.info("Hearth didn't come back: turning %s off", switch)
                await self.hass.services.async_call(
                    switch.split(".")[0], "turn_off", {"entity_id": switch}, blocking=True, context=self.context
                )

        data = self.hass.data.setdefault(DOMAIN, {})
        if cancel := data.pop("handover", None):
            cancel()
        data["handover"] = async_call_later(self.hass, HANDOVER_SECONDS, _off)

    # --- storage ------------------------------------------------------------
    @callback
    def async_save(self) -> None:
        if self.stopped:
            return
        self.store.async_delay_save(self._data, 2)

    def _data(self) -> dict[str, Any]:
        return {
            "house_mode": self.house_mode,
            "holiday_until": self.holiday_until.isoformat() if self.holiday_until else None,
            "away_since": self.away_since.isoformat() if self.away_since else None,
            "near": self.near,
            "told": sorted(self._told),
            "zones": {zid: z.state.as_dict() for zid, z in self.zones.items()},
            "hot_water": self.hot_water.state.as_dict() if self.hot_water else None,
        }

    async def async_fail_safe(self) -> None:
        """Hearth couldn't start: nothing is watching the call for heat, so
        it's turned off rather than left as it was."""
        self.stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self.boiler_switch:
            await self._send_switch(False, force=True)

    # --- events ---------------------------------------------------------------
    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        for zone in self.zones.values():
            if entity_id in zone.watched_entities():
                zone.handle_state_change(entity_id, event.data["old_state"], event.data["new_state"])
        if self.hot_water and entity_id == self.hot_water.switch:
            self.hot_water.handle_state_change(event.data["old_state"], event.data["new_state"])
        self._schedule_evaluate()

    @callback
    def _schedule_evaluate(self) -> None:
        if self._eval_pending is not None:
            return

        @callback
        def _run(_now: datetime) -> None:
            self._eval_pending = None
            self.hass.async_create_task(self.async_evaluate())

        self._eval_pending = async_call_later(self.hass, 2, _run)

    async def _tick(self, now: datetime) -> None:
        if self.house_mode == HOUSE_HOLIDAY and self.holiday_until and dt_util.utcnow() >= self.holiday_until:
            _LOGGER.info("The holiday is over: the house is back to Home")
            await self.async_set_house_mode(HOUSE_HOME)
        self.update_near()
        for zone in self.zones.values():
            try:
                await zone.async_tick(dt_util.utcnow())
            except Exception:  # noqa: BLE001 - one room mustn't stop the rest
                _LOGGER.exception("%s: its regular check failed", zone.name)
        await self.async_evaluate()

    # --- learning from history ----------------------------------------------------
    async def _async_seed(self) -> None:
        """Read each new room's warm-ups from the recorder: every time the
        boiler fired, how far and how fast the room's sensor rose."""
        try:
            await self._seed()
        except asyncio.CancelledError:
            self.seed_status = "stopped before it finished"
            raise
        except Exception as err:  # noqa: BLE001 - learning live still works
            self.seed_status = f"failed: {err!r}"
            _LOGGER.warning("Couldn't learn how fast rooms warm from the history: %r", err)
        _LOGGER.info("Learning from history: %s", self.seed_status)

    async def _seed(self) -> None:
        rooms = [z for z in self.radiator_zones if z.sensor and not z.state.seeded]
        firing = [self.boiler_switch] if self.boiler_switch else []
        if not rooms:
            self.seed_status = "no rooms to learn"
            return
        if not firing:
            self.seed_status = "no call for heat switch to read"
            return
        if "recorder" not in self.hass.config.components:
            self.seed_status = "the recorder isn't running"
            return
        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415

        end = dt_util.utcnow()
        start = end - timedelta(days=SEED_DAYS)
        ids = list(dict.fromkeys([*firing, *(z.sensor for z in rooms)]))
        self.seed_status = f"reading the history of {', '.join(ids)}"
        _LOGGER.debug("Learning from history: %s", self.seed_status)
        async with asyncio.timeout(SEED_TIMEOUT):
            found: dict[str, list[State]] = await get_instance(self.hass).async_add_executor_job(
                partial(
                    history.get_significant_states, self.hass, start, end, ids,
                    significant_changes_only=False, minimal_response=False, no_attributes=False,
                )
            )
        counts = {e: len(found.get(e, [])) for e in ids}
        _LOGGER.debug("Learning from history: rows %s", counts)
        spans = []
        for entity_id in firing:
            changes = [(s.last_updated, _firing(entity_id, s)) for s in found.get(entity_id, [])]
            spans += preheat.spans_where(changes, end)
        periods = preheat.firing_periods(spans)
        learned = {}
        for zone in rooms:
            if not zone.sensor or zone.state.seeded or zone.id not in self.zones:
                continue
            readings = [(s.last_updated, v) for s in found.get(zone.sensor, []) if (v := _number(s.state)) is not None]
            warmups = preheat.warmups_from_history(periods, readings)
            zone.seed(warmups)
            learned[zone.name] = len(warmups)
        self.seed_status = (
            f"done: {len(periods)} times the boiler fired; warm-ups "
            + ", ".join(f"{name} {n}" for name, n in learned.items())
            + f"; rows read {counts}"
        )
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    # --- the house -------------------------------------------------------------
    @property
    def away_from(self) -> datetime | None:
        """When the house being Away sets its rooms back: a while after it
        went Away, so a short trip out changes nothing."""
        if self.house_mode != HOUSE_AWAY or self.away_since is None:
            return None
        return self.away_since + timedelta(minutes=float(self.settings[CONF_AWAY_AFTER]))

    def update_near(self) -> None:
        """Whether one of the household is near enough to be back for
        bedtime. Nobody saying where they are (a restart) changes nothing."""
        if self.house_mode != HOUSE_AWAY:
            return
        found = []
        for person in self.hass.states.async_all("person"):
            lat, lon = person.attributes.get("latitude"), person.attributes.get("longitude")
            if lat is None or lon is None:
                continue
            metres = location.distance(self.hass.config.latitude, self.hass.config.longitude, lat, lon)
            if metres is not None:
                found.append(metres)
        if not found:
            return
        limit = float(self.settings[CONF_NEAR_MILES]) * METRES_A_MILE * (NEAR_SLACK if self.near else 1)
        near = min(found) <= limit
        if near != self.near:
            self.near = near
            self.async_save()

    def not_back(self, now: datetime) -> str | None:
        """Why nobody looks like being back for bedtime, or None when they do.
        Out past the time they'd be home by is out for the night, and stays
        so until someone's back."""
        if self.away_since is None:
            return None
        since = dt_util.as_local(self.away_since)
        by = time.fromisoformat(self.settings[CONF_HOME_BY])
        give_up = since.replace(hour=by.hour, minute=by.minute, second=0, microsecond=0)
        if since >= give_up or dt_util.as_local(now) >= give_up:
            return "out for the night"
        return None if self.near else "too far to be back for bedtime"

    async def async_set_house_mode(self, mode: str, until: datetime | None = None) -> None:
        """Home, Away or Holiday. A Holiday can be given the moment it ends,
        when the house goes back to Home by itself."""
        if mode not in HOUSE_MODES:
            return
        until = until if mode == HOUSE_HOLIDAY else None
        if mode == self.house_mode:
            if until != self.holiday_until:
                self.holiday_until = until
                self.async_save()
                self.show_now()
                await self.async_evaluate()
            return
        old, self.house_mode = self.house_mode, mode
        self.holiday_until = until
        self.away_since = dt_util.utcnow() if mode == HOUSE_AWAY else None
        self.near = True
        # A boost wouldn't show under Holiday, and would still be running on a
        # stat: it ends here.
        boosted = [z for z in self.zones.values() if mode == HOUSE_HOLIDAY and z.state.boost_until is not None]
        for zone in boosted:
            zone.state.boost_until = zone.state.boost_temp = None
        self.async_save()
        self.show_now()
        for zone in boosted:
            await zone._end_boost()  # noqa: SLF001
        if self.underfloor_zones:
            if mode == HOUSE_HOLIDAY or old == HOUSE_HOLIDAY:
                await self._hub_away(mode == HOUSE_HOLIDAY)
            for zone in self.underfloor_zones:
                await zone.async_house_changed(old, mode)
        await self.async_evaluate()

    async def _hub_away(self, away: bool) -> None:
        sensor = self.underfloor_zones[0].hub_away
        if not sensor:
            return
        try:
            await self.hass.services.async_call(
                "heatmiserneo", "set_away_mode", {"entity_id": sensor, "away": away},
                blocking=True, context=self.context,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Couldn't set the neoHub's away mode: %s", err)

    async def async_evaluate(self) -> None:
        """Push every radiator zone's target and decide on the boiler."""
        async with self._evaluating:
            if self.stopped:
                return
            now = dt_util.utcnow()
            self.update_near()
            self._update_demands(now)
            for zone in self.radiator_zones:
                try:
                    await zone.async_apply(now)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("%s: couldn't set its valves", zone.name)
            await self._update_boiler()
            if self.hot_water:
                try:
                    await self.hot_water.async_update(now)
                except Exception:  # noqa: BLE001 - the hot water mustn't stop the rooms
                    _LOGGER.exception("Couldn't look after the hot water")
                    self.let_floors_go()
            else:
                self.let_floors_go()
            self._update_issues()
            async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def _update_demands(self, now: datetime) -> None:
        # One room going wrong mustn't stop the others, or the boiler being
        # turned off when nothing wants it.
        for zone in self.zones.values():
            try:
                zone.update_demand(now)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("%s: couldn't work out whether it wants heat", zone.name)
                zone.calling = False

    @callback
    def show_now(self) -> None:
        """Show a change somebody just made. The valves, the boiler and the
        neoHub can take seconds to answer, and a tap mustn't look lost
        meanwhile; async_evaluate shows it all again once they have."""
        if self.stopped:
            return
        self._update_demands(dt_util.utcnow())
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def _update_issues(self) -> None:
        """Raise a repair for each problem that has lasted, and clear it when
        the problem goes: a dead valve shouldn't need someone to open Hearth."""
        problems: dict[str, tuple[str, dict[str, str]]] = {}
        for zone in self.zones.values():
            try:
                problem = zone.problem()
            except Exception:  # noqa: BLE001
                problem = None
            if problem:
                problems[f"room_{zone.id}"] = ("room_problem", {"room": zone.name, "problem": problem})
        if self.hot_water and (problem := self.hot_water.problem()):
            problems["hot_water"] = ("hot_water_problem", {"problem": problem})
        if self.boiler_switch and self.radiator_zones and self._switch_missing:
            problems["switch_unavailable"] = ("switch_unavailable", {"switch": self.boiler_switch})
        clock = monotonic.monotonic()
        self._battery_problems(problems, clock)
        for key in list(self._problem_since):
            if key not in problems:
                del self._problem_since[key]
        for key in list(self._issues):
            if key not in problems:
                ir.async_delete_issue(self.hass, DOMAIN, key)
                self._issues.discard(key)
        for key, (translation, words) in problems.items():
            since = self._problem_since.setdefault(key, clock)
            if clock - since < PROBLEM_AFTER_SECONDS:
                continue
            # Created again each time, so its words follow the problem.
            ir.async_create_issue(
                self.hass, DOMAIN, key, is_fixable=False, is_persistent=False,
                severity=ir.IssueSeverity.WARNING, translation_key=translation, translation_placeholders=words,
            )
            self._issues.add(key)
            self._tell(key, translation, words)
        self._forget_told(problems, clock)

    def _battery_problems(self, problems: dict[str, tuple[str, dict[str, str]]], clock: float) -> None:
        if self._batteries_at is None or clock - self._batteries_at >= BATTERY_LOOK:
            self._batteries_at = clock
            devices = [(e, f"{z.name} valve") for z in self.radiator_zones for e in z.trvs]
            devices += [(z.sensor, f"{z.name} sensor") for z in self.zones.values() if z.sensor]
            if self.hot_water and self.hot_water.sensor:
                devices.append((self.hot_water.sensor, "hot water tank sensor"))
            self._batteries = batteries.find(self.hass, devices)
        for battery in self._batteries:
            if batteries.low(self.hass, battery):
                problems[f"battery_{battery.entity_id}"] = (
                    "battery_low", {"device": battery.name, "level": f"{batteries.level(self.hass, battery):.0f}"}
                )
        quiet = [b.name for b in self._batteries if batteries.silent(self.hass, b)]
        if quiet:
            problems["batteries_silent"] = ("batteries_silent", {"devices": ", ".join(quiet)})

    @staticmethod
    def _told_key(key: str, translation: str, words: dict[str, str]) -> str:
        # A room with a new problem is worth saying; the hot water's words
        # have times in them that change by themselves.
        return f"{key}: {words['problem']}" if translation == "room_problem" else key

    def _tell(self, key: str, translation: str, words: dict[str, str]) -> None:
        """Tell the phones chosen on the House tab, once for each problem."""
        told = self._told_key(key, translation, words)
        phones = list(self.settings.get(CONF_ALERTS) or [])
        if not phones or told in self._told or translation == "batteries_silent":
            return
        self._told.add(told)
        self.async_save()
        message = {
            "room_problem": "{room}: {problem}",
            "hot_water_problem": "{problem}",
            "switch_unavailable": "Can't ask the boiler for heat: the Call for heat switch is unavailable",
            "battery_low": "The {device}'s battery is low ({level}%)",
        }[translation].format(**words)
        self.hass.async_create_task(self._send_alert(phones, message), "hearth alert")

    async def _send_alert(self, phones: list[str], message: str) -> None:
        for phone in phones:
            try:
                await self.hass.services.async_call(
                    "notify", "send_message", {"entity_id": phone, "title": "Hearth", "message": message},
                    blocking=True, context=self.context,
                )
            except Exception as err:  # noqa: BLE001 - one phone mustn't stop the rest
                _LOGGER.warning("Couldn't tell %s: %s", phone, err)

    def _forget_told(self, problems: dict[str, tuple[str, dict[str, str]]], clock: float) -> None:
        """A problem that's been gone a while is told again if it comes back;
        one that only blinked out (a restart) isn't."""
        now = {self._told_key(key, *problem) for key, problem in problems.items()}
        for told in list(self._told):
            if told in now:
                self._gone_since.pop(told, None)
            elif clock - self._gone_since.setdefault(told, clock) >= PROBLEM_AFTER_SECONDS:
                self._told.discard(told)
                del self._gone_since[told]
                self.async_save()

    # --- the floors and the hot water ---------------------------------------
    def floors_calling(self) -> list[str]:
        return [z.name for z in self.underfloor_zones if z.calling]

    def hold_floors(self) -> None:
        """The hot water can't wait: hold off any floor that's heating."""
        for zone in self.underfloor_zones:
            if zone.calling or zone.state.paused:
                zone.keep_off(True)

    def let_floors_go(self) -> None:
        for zone in self.underfloor_zones:
            zone.keep_off(False)

    def zones_calling(self) -> list[str]:
        return [z.name for z in self.radiator_zones if z.calling]

    def radiators_due(self, now: datetime) -> datetime | None:
        """When a radiator room will next start asking for heat by its
        schedule: its next warmer change, or the early start for it. None
        when nothing is coming that Hearth can see."""
        if self.house_mode == HOUSE_HOLIDAY:
            return None
        soonest: datetime | None = None
        for zone in self.radiator_zones:
            try:
                upcoming = zone.next_scheduled(now)
                room = zone.room_temp()
                if upcoming is None or zone.state.mode != "schedule" or upcoming[1] <= zone.desired(now)[0]:
                    continue
                if zone.set_back(now):
                    continue  # Away: it won't warm for it
                if room is not None and room >= upcoming[1] - DEMAND_BELOW:
                    continue  # already warm enough for it
                start = (zone.warm_from(now, upcoming) if zone.warms_early() else None) or upcoming[0]
            except Exception:  # noqa: BLE001
                continue
            start = min(start, upcoming[0])
            if soonest is None or start < soonest:
                soonest = start
        return soonest

    async def _update_boiler(self) -> None:
        if not self.boiler_switch or not self.radiator_zones:
            return
        raw = any(z.calling for z in self.radiator_zones)
        clock = monotonic.monotonic()
        if raw != self._raw_demand:
            self._raw_demand, self._raw_since = raw, clock
        held = clock - self._raw_since
        if raw and not self.demand and held >= float(self.settings[CONF_ON_DELAY]):
            self.demand = True
        elif not raw and self.demand and held >= float(self.settings[CONF_OFF_DELAY]):
            self.demand = False
        state = self.hass.states.get(self.boiler_switch)
        if state is not None and state.state in ("on", "off"):
            self._switch_missing = False
        await self._send_switch(self.demand)

    async def _send_switch(self, on: bool, force: bool = False) -> None:
        """Call for heat by turning the switch on, or stop by turning it off."""
        state = self.hass.states.get(self.boiler_switch)
        if state is None or state.state not in ("on", "off"):
            if not self._switch_missing:
                _LOGGER.warning("%s is unavailable: Hearth can't ask for heat, or stop asking, until it's back", self.boiler_switch)
            self._switch_missing = True
            return
        self._switch_missing = False
        if not force and state.state == ("on" if on else "off"):
            return
        if not force and self._switch_sent and self._switch_sent[0] == on and monotonic.monotonic() - self._switch_sent[1] < 60:
            return
        self._switch_sent = (on, monotonic.monotonic())
        self.last_boiler_command = f"{'on' if on else 'off'} at {dt_util.now().strftime('%H:%M:%S')}"
        try:
            await self.hass.services.async_call(
                self.boiler_switch.split(".")[0], "turn_on" if on else "turn_off", {"entity_id": self.boiler_switch},
                blocking=True, context=self.context,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Couldn't turn %s %s: %s", self.boiler_switch, "on" if on else "off", err)

    def diagnostics(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        return {
            "house_mode": self.house_mode,
            "holiday_until": self.holiday_until.isoformat() if self.holiday_until else None,
            "away_from": self.away_from.isoformat() if self.away_from else None,
            "not_back": self.not_back(now),
            "batteries": {b.name: batteries.level(self.hass, b) for b in self._batteries},
            "boiler_switch": self.boiler_switch,
            "demand": self.demand,
            "last_boiler_command": self.last_boiler_command,
            "learning_from_history": self.seed_status,
            "settings": {k: v for k, v in self.settings.items() if k != CONF_ZONES},
            "hot_water": {
                "state": self.hot_water.state.as_dict(), "operation": self.hot_water.operation,
                "switch": self.hot_water.switch_state(), **self.hot_water.attributes(now),
            } if self.hot_water else None,
            "zones": {
                zid: {
                    "config": z.config,
                    "state": z.state.as_dict(),
                    "room_temp": z.room_temp(),
                    "target": z.target(),
                    **z.attributes(now),
                }
                for zid, z in self.zones.items()
            },
        }


def _firing(entity_id: str, state: State) -> bool:
    """The call for heat switch was on.

    History rows are the recorder's light states: they have the state and
    attributes, not everything a live State has (no domain, for one)."""
    return state.state == "on"


def _number(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = ["Hearth", "SIGNAL_UPDATE", "KIND_RADIATOR", "HOUSE_AWAY"]

