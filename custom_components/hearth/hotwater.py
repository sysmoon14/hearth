"""Hot water: heat the cylinder while the radiators don't want the boiler.

Hearth heats the tank one way: it turns on a Call for hot water switch (Fledge's,
on a Nest). Fledge keeps the thermostat's hot water on while the switch is on,
on a short lease, so if Hearth or Home Assistant stops, the hot water stops
soon after.

When the tank wants heat:

- With no tank sensor, ahead of each "ready by" time. From a few hours
  before it, the tank is owed so many minutes of gas, and takes them whenever
  the radiators are quiet. The cylinder's own thermostat stops the boiler
  when the tank is hot, so minutes it didn't need cost nothing.
- With a tank sensor, whenever the tank is below its reheat temperature,
  until it's back at its target. And ahead of each "ready by" time: a tank
  that would cool below its reheat temperature by then is topped up before
  the rooms start warming up, rather than left to wait behind them.

When it may have it: while no radiator room is asking for heat and no floor
is heating. A run doesn't start when a room is about to start warming, and a
run that's going is stopped the moment a room asks. The one exception: with a
tank sensor, a tank that's fallen below the "heat anyway" temperature is
heated straight away, sharing the boiler with the radiators, until it's back
to the reheat temperature.

A tank that's kept below 60° is heated to it once a week, against legionella:
a week after it was last that hot, its next run carries on up to 60°, however
long that takes to fit in.

The hot water and an underfloor room never heat together, though: a floor's
cool water takes the heat the tank should get, and draws heat out of a tank
that's hot. So hot water that can't wait (that, or on by hand) holds the
floors off until it's done.

By hand: the switch turned on by somebody else (or hearth.boost_hot_water)
runs whatever the radiators are doing, until the tank is full (or, with no
tank sensor, for the "heat it for up to" minutes, or a boost's own minutes),
and then Hearth carries on. The switch turned off by somebody else (or
hearth.stop_hot_water) stays off until the next "ready by" time, when Hearth
takes it back, or until it's handed back sooner (hearth.resume_hot_water, or
the switch turned on by hand). If that means a "ready by" time is missed,
it's a problem straight away. Hot water somebody turned on by hand is left
alone.

What counts as by hand is decided as the switch changes, not by comparing
it with what Hearth expects: a switch coming back from unavailable (the Nest
restarting), a change Hearth asked for, and anything in the minute after
the switch is back are never by hand. When the switch isn't what Hearth
wants and nobody's hand did it, Hearth puts it back.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State
from homeassistant.util import dt as dt_util

from .const import (
    CONF_HW_FLOOR,
    CONF_HW_HOT_RUN,
    CONF_HW_MINUTES,
    CONF_HW_READY,
    CONF_HW_REHEAT,
    CONF_HW_SENSOR,
    CONF_HW_SWITCH,
    CONF_HW_TARGET,
    FLOOR_WAIT_SECONDS,
    HOUSE_HOLIDAY,
    HW_AHEAD_BELOW,
    HW_AHEAD_MINUTES,
    HW_CLEAR_MINUTES,
    HW_COOLING_PER_HOUR,
    HW_ECHO_SECONDS,
    HW_HELD_WARN_HOURS,
    HW_HOT_RUN_DAYS,
    HW_HOT_RUN_LATE_DAYS,
    HW_REST_MINUTES,
    HW_SENSOR_STALE_MINUTES,
    HW_WINDOW_HOURS,
    RECONNECT_GRACE_SECONDS,
)

if TYPE_CHECKING:
    from .hub import Hearth

_LOGGER = logging.getLogger(__name__)

BAD_STATES = (STATE_UNAVAILABLE, STATE_UNKNOWN, None, "")
# The longest gap between two looks that still counts as time heating: more
# than this and Hearth wasn't watching (a restart), so it doesn't guess.
MAX_STEP_SECONDS = 120

HEATING = "heating"
WAITING = "waiting"
IDLE = "idle"
OFF = "off"


# --- the sums, with no Home Assistant in them --------------------------------
def parse_times(values: Any) -> list[time]:
    """The "ready by" times, in order, leaving out anything that isn't one."""
    found = set()
    for value in values or []:
        try:
            hours, minutes = str(value).split(":")[:2]
            found.add(time(int(hours), int(minutes)))
        except (ValueError, TypeError):
            continue
    return sorted(found)


def next_ready(now: datetime, times: list[time]) -> datetime | None:
    """The next "ready by" moment after now (local time in, local time out)."""
    for day in (0, 1):
        for at in times:
            moment = datetime.combine(now.date() + timedelta(days=day), at, now.tzinfo)
            if moment > now:
                return moment
    return None


def due(now: datetime, times: list[time], window: timedelta) -> datetime | None:
    """The "ready by" moment the tank is being heated for now, if it's within
    the window before one."""
    moment = next_ready(now, times)
    return moment if moment is not None and now >= moment - window else None


def may_start(quiet: bool, radiators_due: datetime | None, now: datetime, clear: timedelta) -> bool:
    """A run may start while the radiators are quiet and look like staying so."""
    return quiet and (radiators_due is None or radiators_due - now > clear)


def top_up_ahead(
    temp: float, target: float, line: float, now: datetime, ready: datetime, radiators_due: datetime | None
) -> bool:
    """Whether to top the tank up now for a "ready by" time: left alone it
    would be below its top-up line by then, and it's time to start if it's to
    be done before the rooms want the boiler."""
    if temp > target - HW_AHEAD_BELOW:
        return False
    if temp - HW_COOLING_PER_HOUR * (ready - now).total_seconds() / 3600 >= line:
        return False
    done_by = min(ready, radiators_due) if radiators_due is not None else ready
    return now >= done_by - timedelta(minutes=HW_AHEAD_MINUTES)


@dataclass
class TankState:
    """What the hot water remembers across restarts."""

    # The "ready by" moment being heated for, and the minutes it's had.
    heating_for: datetime | None = None
    delivered: float = 0.0
    # The switch is on because Hearth turned it on, not somebody by hand.
    mine: bool = False
    # On by hand (the switch, or hearth.boost_hot_water): runs until the tank
    # is full, or until boost_until if that comes first.
    by_hand: bool = False
    boost_until: datetime | None = None
    # Off by hand since then: Hearth leaves the tank alone until held_until
    # (the next "ready by" time), or until handed back if there isn't one.
    held_since: datetime | None = None
    held_until: datetime | None = None
    # With a sensor: on its way up to the target, rather than waiting to
    # fall below the reheat temperature.
    reheating: bool = False
    # With a sensor: fell below the "heat anyway" temperature, so heating
    # whatever the radiators are doing until back to the reheat temperature.
    urgent: bool = False
    # With a sensor: from when the tank is due its weekly run.
    hot_due: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "heating_for": self.heating_for.isoformat() if self.heating_for else None,
            "delivered": round(self.delivered, 1),
            "mine": self.mine,
            "reheating": self.reheating,
            "urgent": self.urgent,
            "by_hand": self.by_hand,
            "boost_until": self.boost_until.isoformat() if self.boost_until else None,
            "held_since": self.held_since.isoformat() if self.held_since else None,
            "held_until": self.held_until.isoformat() if self.held_until else None,
            "hot_due": self.hot_due.isoformat() if self.hot_due else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> TankState:
        state = cls()
        if not data:
            return state
        try:
            state.heating_for = dt_util.parse_datetime(data["heating_for"]) if data.get("heating_for") else None
            state.delivered = float(data.get("delivered") or 0)
        except (TypeError, ValueError):
            state.heating_for, state.delivered = None, 0.0
        state.mine = bool(data.get("mine"))
        state.reheating = bool(data.get("reheating"))
        state.urgent = bool(data.get("urgent"))
        for key in ("boost_until", "held_since", "held_until", "hot_due"):
            try:
                setattr(state, key, dt_util.parse_datetime(data[key]) if data.get(key) else None)
            except (TypeError, ValueError):
                setattr(state, key, None)
        # Before 1.0.0b12 a boost was only its end time.
        state.by_hand = bool(data.get("by_hand", state.boost_until is not None))
        return state


def _hhmm(moment: datetime) -> str:
    return dt_util.as_local(moment).strftime("%H:%M")


def _since(moment: datetime, now: datetime) -> str:
    """14:05 today, or Thu 14:05 before that."""
    local = dt_util.as_local(moment)
    return local.strftime("%H:%M" if local.date() == dt_util.as_local(now).date() else "%a %H:%M")


def _until(moment: datetime, now: datetime) -> str:
    """18:00 today, 06:30 tomorrow, or Thu 06:30 after that."""
    local, today = dt_util.as_local(moment), dt_util.as_local(now).date()
    if local.date() == today:
        return local.strftime("%H:%M")
    if local.date() == today + timedelta(days=1):
        return local.strftime("%H:%M tomorrow")
    return local.strftime("%a %H:%M")


class HotWater:
    """The cylinder, heated in the gaps the radiators leave."""

    def __init__(self, hub: Hearth, state: TankState) -> None:
        self.hub = hub
        self.hass = hub.hass
        self.state = state
        self.operation = IDLE
        self.status = "Starting"
        self._last_look: datetime | None = None
        self._rest_until: datetime | None = None
        self._stale_logged = False
        # What Hearth last asked the switch for, and when.
        self._sent: tuple[bool, datetime] | None = None
        # When the switch last came back from unavailable.
        self._back_at: datetime | None = None
        # The hot water can't wait, so the floors are being held off; and
        # since when one has carried on heating regardless.
        self._first = False
        self._floor_since: datetime | None = None
        # The "ready by" time the tank is being topped up ahead of.
        self._ahead_for: datetime | None = None

    # --- settings --------------------------------------------------------
    @property
    def switch(self) -> str:
        return self.hub.settings[CONF_HW_SWITCH]

    @property
    def sensor(self) -> str | None:
        return self.hub.settings.get(CONF_HW_SENSOR) or None

    @property
    def target(self) -> float:
        return float(self.hub.settings[CONF_HW_TARGET])

    @property
    def hot_run_at(self) -> float:
        return float(self.hub.settings[CONF_HW_HOT_RUN])

    def hot_run_due(self, now: datetime) -> bool:
        """Whether the tank's next run is its weekly one. A tank that's
        always heated that far doesn't need one."""
        due = self.state.hot_due
        return bool(self.sensor) and self.hot_run_at > self.target and due is not None and now >= due

    @property
    def full(self) -> float:
        """Where a run stops: the target, or hotter on the weekly run."""
        return self.hot_run_at if self.hot_run_due(dt_util.utcnow()) else self.target

    @property
    def reheat_below(self) -> float:
        return min(float(self.hub.settings[CONF_HW_REHEAT]), self.target - 1)

    @property
    def heat_anyway_below(self) -> float:
        return min(float(self.hub.settings.get(CONF_HW_FLOOR, 40.0)), self.reheat_below - 1)

    @property
    def minutes(self) -> float:
        return float(self.hub.settings[CONF_HW_MINUTES])

    def watched_entities(self) -> list[str]:
        return [e for e in (self.switch, self.sensor) if e]

    # --- reading ---------------------------------------------------------
    def switch_state(self) -> str | None:
        """"on", "off", or None when the switch can't be reached."""
        state = self.hass.states.get(self.switch)
        return None if state is None or state.state in BAD_STATES else state.state

    def on(self) -> bool:
        return self.switch_state() == "on"

    def tank_temp(self) -> float | None:
        """The tank's temperature, if it has a sensor that's still reporting."""
        state = self.hass.states.get(self.sensor) if self.sensor else None
        if state is None or state.state in BAD_STATES:
            return None
        try:
            temp = float(state.state)
        except ValueError:
            return None
        stale = dt_util.utcnow() - state.last_reported > timedelta(minutes=HW_SENSOR_STALE_MINUTES)
        if stale and not self._stale_logged:
            _LOGGER.warning(
                "%s hasn't reported for %s minutes: heating the hot water by time until it does",
                self.sensor, HW_SENSOR_STALE_MINUTES,
            )
        self._stale_logged = stale
        return None if stale else temp

    def problem(self) -> str | None:
        if self.switch_state() is None:
            return "Can't heat the hot water: the Call for hot water switch is unavailable"
        held, until = self.state.held_since, self.state.held_until
        now = dt_util.utcnow()
        if held is not None and until is not None and self._misses(until):
            return (f"The hot water was turned off by hand, so it won't be hot by {_until(until, now)}. "
                    f"Hearth heats it again from {_until(until, now)}, or press Let Hearth decide to heat it now")
        if held is not None and until is None and now - held >= timedelta(hours=HW_HELD_WARN_HOURS):
            return f"The hot water has been off by hand since {_since(held, now)}: hand it back to Hearth to heat the tank again"
        if self.sensor and self.tank_temp() is None:
            return "The tank sensor isn't reporting: heating the hot water by time"
        if self.hot_run_due(now) and now - self.state.hot_due >= timedelta(days=HW_HOT_RUN_LATE_DAYS):
            return (f"The tank hasn't reached {self.hot_run_at:.0f}° for {HW_HOT_RUN_DAYS + HW_HOT_RUN_LATE_DAYS} days, "
                    "and should every week, against legionella. Press Boost to heat it now")
        return None

    def _misses(self, ready: datetime) -> bool:
        """Whether the tank, kept off until then, won't be ready by then."""
        temp = self.tank_temp()
        if temp is not None:
            return temp < self.reheat_below
        st = self.state
        return not (st.heating_for == ready and st.delivered >= self.minutes)

    # --- deciding --------------------------------------------------------
    def _next_ready_by(self, now: datetime) -> datetime | None:
        """When an off by hand ends, in UTC: the next "ready by" time, or on
        Holiday the end of it. None when there's none to end at."""
        if self.hub.house_mode == HOUSE_HOLIDAY:
            back = self.hub.holiday_until
            return back if back is not None and back > now else None
        moment = next_ready(dt_util.as_local(now), parse_times(self.hub.settings.get(CONF_HW_READY)))
        return dt_util.as_utc(moment) if moment else None

    def _ready_by(self, now: datetime) -> datetime | None:
        """The moment the tank is being heated for, in UTC. On Holiday that's
        the end of the holiday; otherwise the next "ready by" time."""
        window = timedelta(hours=HW_WINDOW_HOURS)
        if self.hub.house_mode == HOUSE_HOLIDAY:
            back = self.hub.holiday_until
            return back if back is not None and back - window <= now < back else None
        local = dt_util.as_local(now)
        moment = due(local, parse_times(self.hub.settings.get(CONF_HW_READY)), window)
        return dt_util.as_utc(moment) if moment else None

    def _count(self, now: datetime, ready: datetime | None) -> None:
        """Keep the minutes of gas the tank has had towards this "ready by"
        time, whoever turned it on."""
        st = self.state
        if ready != st.heating_for:
            st.heating_for, st.delivered = ready, 0.0
            self.hub.async_save()
        last, self._last_look = self._last_look, now
        if ready is None or last is None or not self.on():
            return
        step = (now - last).total_seconds()
        if 0 < step <= MAX_STEP_SECONDS:
            st.delivered += step / 60

    def _wants(self, now: datetime, ready: datetime | None) -> tuple[bool, str]:
        """Whether the tank wants heat, and what to say when it doesn't."""
        temp = self.tank_temp()
        st = self.state
        if temp is None:
            st.urgent = False
        else:
            if self.hub.house_mode == HOUSE_HOLIDAY and ready is None:
                st.reheating = st.urgent = False
                return False, "Holiday: the hot water is off"
            if temp >= self.full:
                st.reheating = False
            elif temp < self.reheat_below:
                st.reheating = True
            elif not st.reheating and ready is not None and top_up_ahead(
                temp, self.target, self.reheat_below, now, ready, self.hub.radiators_due(now)
            ):
                st.reheating, self._ahead_for = True, ready
            if temp < self.heat_anyway_below:
                st.urgent = True
            elif temp >= self.reheat_below:
                st.urgent = False
            if st.reheating:
                return True, ""
            return False, f"Hot · {temp:.0f}°"
        if ready is None:
            if self.hub.house_mode == HOUSE_HOLIDAY:
                return False, "Holiday: the hot water is off"
            upcoming = next_ready(dt_util.as_local(now), parse_times(self.hub.settings.get(CONF_HW_READY)))
            if upcoming is None:
                return False, "No times set to have hot water ready by"
            start = upcoming - timedelta(hours=HW_WINDOW_HOURS)
            return False, f"Next heats from {_hhmm(start)}, for {_hhmm(upcoming)}"
        if self.state.delivered >= self.minutes:
            return False, f"Heated for {_hhmm(ready)}"
        return True, ""

    async def async_update(self, now: datetime) -> None:
        """Look at the tank and the rooms, and turn the hot water on or off."""
        self._first = False
        self._watch_for_hot(now)
        await self._decide(now)
        if not self._first:
            self._floor_since = None
            self.hub.let_floors_go()

    def _watch_for_hot(self, now: datetime) -> None:
        """Once the tank has been hot enough, whoever heated it, it's a week
        until its next weekly run. One Hearth has never seen that hot is due
        straight away."""
        st, temp = self.state, self.tank_temp()
        if temp is not None and temp >= self.hot_run_at:
            due = now + timedelta(days=HW_HOT_RUN_DAYS)
            if st.hot_due is None or due - st.hot_due >= timedelta(hours=1):
                st.hot_due = due
                self.hub.async_save()
        elif self.sensor and st.hot_due is None:
            st.hot_due = now
            self.hub.async_save()
        elif self.hub.house_mode == HOUSE_HOLIDAY and st.hot_due is not None and st.hot_due < now:
            # Still due when the holiday ends, but not late: it couldn't run.
            st.hot_due = now

    def _take_the_boiler(self, now: datetime) -> bool:
        """The hot water can't wait: hold the floors off, and say whether
        they've stopped (or won't, and the tank has waited long enough)."""
        self._first = True
        self.hub.hold_floors()
        if not self.hub.floors_calling():
            self._floor_since = None
            return True
        self._floor_since = self._floor_since or now
        return now - self._floor_since >= timedelta(seconds=FLOOR_WAIT_SECONDS)

    @staticmethod
    def _waiting_words(rooms: list[str], floors: list[str]) -> str:
        what = "radiators" if not floors else "underfloor" if not rooms else "heating"
        names = [*rooms, *floors]
        return f"Waiting for the {what}: {', '.join(names)} {'is' if len(names) == 1 else 'are'} heating"

    async def _decide(self, now: datetime) -> None:
        st = self.state
        switch = self.switch_state()
        if switch is None:
            self.operation, self.status = OFF, "The Call for hot water switch is unavailable"
            self._last_look = None
            return
        # Somebody's hand was seen as it happened (handle_state_change). Any
        # other difference is the switch, not a person: the Nest restarting,
        # or Fledge's lease running out. Hearth puts it back below.
        if switch == "off" and st.mine:
            st.mine = False
            self.hub.async_save()
        elif switch == "on" and not st.mine and not st.by_hand:
            # Taken as Hearth's, so it's turned off below if not wanted.
            st.mine = True
            self.hub.async_save()
        if st.held_since is not None:
            if st.held_until is None:
                # Held before 1.0.0b13, with no end: it ends at the next
                # "ready by" time after it began.
                st.held_until = self._next_ready_by(st.held_since)
                self.hub.async_save()
            if st.held_until is not None and now >= st.held_until:
                _LOGGER.info("The hot water was off by hand until %s: Hearth has it back", _hhmm(st.held_until))
                st.held_since = st.held_until = None
                self._rest_until = None
                self.hub.async_save()
        ready = self._ready_by(now)
        self._count(now, ready)
        wants, idle_words = self._wants(now, ready)
        asking, floors = self.hub.zones_calling(), self.hub.floors_calling()
        # Quiet as soon as no room is asking. Hearth keeps calling for heat
        # for a minute or so after that, and the hot water starts under it:
        # the boiler goes from the radiators to the tank without stopping.
        quiet = not asking and not floors
        temp = self.tank_temp()
        # Too cold to wait: the radiators share the boiler with it.
        urgent = st.urgent and wants

        if st.by_hand:
            if temp is None and st.boost_until is None:
                # No tank sensor (or it's stopped): it runs for a time instead.
                st.boost_until = now + timedelta(minutes=self.minutes)
                self.hub.async_save()
            full = temp is not None and temp >= self.full
            if not full and (st.boost_until is None or now < st.boost_until):
                self._take_the_boiler(now)
                if switch == "off":
                    # Came back off (the Nest restarted): still wanted on.
                    await self._send(True)
                self.operation = HEATING
                self.status = self._by_hand_words(temp, not asking)
                return
            # Full, or its time is up: Hearth carries on from here.
            st.by_hand, st.boost_until = False, None
            await self._send(False)
            self.hub.async_save()

        if st.held_since is not None:
            if st.mine:
                # Came back on while it's meant to be off.
                await self._send(False)
                st.mine = False
                self.hub.async_save()
            self._say_held(now)
            return

        if st.mine:
            if not wants or not (quiet or urgent):
                await self._send(False)
                st.mine = False
                self.hub.async_save()
                if wants:
                    self._rest_until = now + timedelta(minutes=HW_REST_MINUTES)
            else:
                if urgent:
                    self._take_the_boiler(now)
                self.operation = HEATING
                self.status = self._heating_words(temp, ready, not asking)
                return

        if not wants:
            self.operation = OFF if self.hub.house_mode == HOUSE_HOLIDAY and ready is None else IDLE
            self.status = idle_words
            return
        if urgent:
            if not self._take_the_boiler(now):
                self.operation = WAITING
                self.status = f"Too cold to wait: stopping the {' and '.join(floors)} floor first · {temp:.0f}° now"
                return
            if await self._send(True):
                st.mine = True
                self.hub.async_save()
            self.operation = HEATING
            self.status = self._heating_words(temp, ready, not asking)
            return
        if not quiet:
            self.operation = WAITING
            self.status = self._waiting_words(asking, floors)
            return
        due_at = self.hub.radiators_due(now)
        if not may_start(True, due_at, now, timedelta(minutes=HW_CLEAR_MINUTES)):
            self.operation = WAITING
            self.status = f"Waiting: a room starts warming up at {_hhmm(due_at)}"
            return
        if self._rest_until is not None and now < self._rest_until:
            self.operation, self.status = WAITING, "Waiting for the radiators to settle"
            return
        if await self._send(True):
            st.mine = True
            self.hub.async_save()
        self.operation = HEATING
        self.status = self._heating_words(temp, ready, quiet)

    def _say_held(self, now: datetime) -> None:
        st = self.state
        self.operation = OFF
        self.status = (f"Off by hand until {_until(st.held_until, now)}" if st.held_until
                       else f"Off by hand since {_since(st.held_since, now)}")

    def _by_hand_words(self, temp: float | None, quiet: bool) -> str:
        words = "On by hand"
        if self.state.boost_until is not None:
            words += f" until {_hhmm(self.state.boost_until)}"
        if temp is not None:
            words += f" · heating to {self.full:.0f}°, {temp:.0f}° now"
        return words + ("" if quiet else " · sharing the boiler with the radiators")

    def _heating_words(self, temp: float | None, ready: datetime | None, quiet: bool = True) -> str:
        if temp is not None:
            if self.state.urgent and not quiet:
                return f"Too cold to wait: heating to {self.reheat_below:.0f}° alongside the radiators · {temp:.0f}° now"
            what = "Weekly run" if self.hot_run_due(dt_util.utcnow()) else "Heating"
            ahead = f" for {_hhmm(ready)}" if ready is not None and ready == self._ahead_for else ""
            return f"{what} to {self.full:.0f}°{ahead} · {temp:.0f}° now"
        left = max(0.0, self.minutes - self.state.delivered)
        for_words = f" for {_hhmm(ready)}" if ready else ""
        return f"Heating{for_words} · {round(left)} min to go"

    async def _send(self, on: bool) -> bool:
        """Turn the switch on or off. Fledge keeps the thermostat's hot water
        going while it's on."""
        self._sent = (on, dt_util.utcnow())
        try:
            await self.hass.services.async_call(
                self.switch.split(".")[0], "turn_on" if on else "turn_off", {"entity_id": self.switch},
                blocking=True, context=self.hub.context,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Couldn't turn %s %s: %s", self.switch, "on" if on else "off", err)
            return False
        return True

    # --- by hand ---------------------------------------------------------
    def handle_state_change(self, old: State | None, new: State | None) -> None:
        """The switch changed: decide, as it happens, whether a hand did it."""
        now = dt_util.utcnow()
        before = old.state if old is not None else None
        after = new.state if new is not None else None
        if new is None or after not in ("on", "off") or before == after:
            return
        if before not in ("on", "off"):
            # Back from unavailable or unknown: what it says now is what the
            # device woke up with, not anybody's hand.
            self._back_at = now
            _LOGGER.info("%s is back, %s: not taken as by hand", self.switch, after)
            return
        if self._back_at is not None and now - self._back_at < timedelta(seconds=RECONNECT_GRACE_SECONDS):
            return
        ctx = self.hub.context.id
        if new.context.id == ctx or new.context.parent_id == ctx:
            return
        on = after == "on"
        if self._sent is not None and self._sent[0] == on and now - self._sent[1] < timedelta(seconds=HW_ECHO_SECONDS):
            return  # Hearth's own, reported back
        st = self.state
        if on and not st.mine and not st.by_hand:
            # Turned on by somebody: it heats the tank to full.
            st.by_hand, st.held_since, st.held_until = True, None, None
            _LOGGER.info("The hot water was turned on by hand")
            self.hub.async_save()
        elif not on and (st.mine or st.by_hand):
            self._hold(now)
            _LOGGER.info("The hot water was turned off by hand: Hearth leaves it off until %s",
                         _hhmm(st.held_until) if st.held_until else "it's handed back")

    def _hold(self, now: datetime) -> None:
        """Off by hand: kept off until the next "ready by" time."""
        st = self.state
        st.mine = st.by_hand = False
        st.boost_until, st.held_since = None, now
        st.held_until = self._next_ready_by(now)
        self.hub.async_save()

    async def async_boost(self, minutes: int) -> None:
        """A boost somebody asked for: it runs whatever the radiators want,
        for so many minutes or until the tank is full."""
        st = self.state
        st.mine, st.held_since, st.held_until = False, None, None
        st.by_hand, st.boost_until = True, dt_util.utcnow() + timedelta(minutes=minutes)
        self.hub.async_save()
        self.operation = HEATING
        self.status = self._by_hand_words(self.tank_temp(), not self.hub.zones_calling())
        self.hub.show_now()
        await self._send(True)

    async def async_stop(self) -> None:
        """Turn the hot water off, whoever started it, and keep it off until
        the next "ready by" time, or until it's handed back."""
        now = dt_util.utcnow()
        self._hold(now)
        self._say_held(now)
        self.hub.show_now()
        if self.on():
            await self._send(False)

    async def async_resume(self) -> None:
        """Hand the hot water back to Hearth after it was turned off by hand."""
        self.state.held_since = self.state.held_until = None
        self._rest_until = None
        self.hub.async_save()

    async def async_shutdown(self) -> None:
        """Home Assistant is stopping: hot water Hearth turned on is turned
        off rather than left with nobody watching the radiators. Hot water on
        by hand runs on, and is ended after the restart."""
        if self.state.mine and self.on():
            await self._send(False)
            self.state.mine = False

    def attributes(self, now: datetime) -> dict[str, Any]:
        local = dt_util.as_local(now)
        upcoming = next_ready(local, parse_times(self.hub.settings.get(CONF_HW_READY)))
        return {
            "status": self.status,
            "heating": self.on(),
            "set_by_hearth": self.state.mine,
            "on_by_hand": self.state.by_hand,
            "boost_until": self.state.boost_until.isoformat() if self.state.boost_until else None,
            "off_by_hand_since": self.state.held_since.isoformat() if self.state.held_since else None,
            # When Hearth takes the hot water back after it was turned off by hand.
            "off_by_hand_until": self.state.held_until.isoformat() if self.state.held_until else None,
            "by": "temperature" if self.tank_temp() is not None else "time",
            "full_at": self.full if self.sensor else None,
            "top_up_below": self.reheat_below if self.sensor else None,
            "heat_anyway_below": self.heat_anyway_below if self.sensor else None,
            # The weekly run against legionella, and from when it's due.
            "weekly_to": self.hot_run_at if self.sensor and self.hot_run_at > self.target else None,
            "weekly_due": self.state.hot_due.isoformat() if self.sensor and self.state.hot_due else None,
            "tank_sensor": self.sensor,
            "ready_by": list(self.hub.settings.get(CONF_HW_READY) or []),
            "next_ready_by": upcoming.isoformat() if upcoming else None,
            "minutes_heated": round(self.state.delivered) if self.state.heating_for else None,
            "minutes_wanted": int(self.minutes),
            "problem": self.problem(),
        }
