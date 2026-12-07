"""The batteries in the valves and sensors Hearth relies on.

Found on each device Hearth uses, from the same integration as the valve or
sensor itself: helpers like Battery Notes add battery entities of their own
to the device, which say the same thing again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import BATTERY_LOW, BATTERY_SILENT_HOURS


@dataclass
class Battery:
    """One device's battery: its entity, and what to call it."""

    entity_id: str
    name: str


def find(hass: HomeAssistant, devices: list[tuple[str, str]]) -> list[Battery]:
    """The batteries of these (entity id, name) devices."""
    registry = er.async_get(hass)
    found: dict[str, Battery] = {}
    for entity_id, name in devices:
        entry = registry.async_get(entity_id)
        if entry is None or entry.device_id is None:
            continue
        for other in er.async_entries_for_device(registry, entry.device_id):
            if (
                other.domain == "sensor" and other.platform == entry.platform
                and (other.device_class or other.original_device_class) == "battery"
            ):
                found.setdefault(other.entity_id, Battery(other.entity_id, name))
                break
    return list(found.values())


def level(hass: HomeAssistant, battery: Battery) -> float | None:
    state = hass.states.get(battery.entity_id)
    try:
        return float(state.state) if state is not None else None
    except ValueError:
        return None


def low(hass: HomeAssistant, battery: Battery) -> bool:
    found = level(hass, battery)
    return found is not None and found <= BATTERY_LOW


def silent(hass: HomeAssistant, battery: Battery) -> bool:
    """No level from it for so long that a flat one wouldn't be noticed."""
    state = hass.states.get(battery.entity_id)
    return (
        state is not None and state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
        and dt_util.utcnow() - state.last_changed >= timedelta(hours=BATTERY_SILENT_HOURS)
    )
