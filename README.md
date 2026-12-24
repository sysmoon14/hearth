# Hearth

**Every room's heating, the same way, whatever heats it.**

Hearth gives every room in the house one model and one card. Each room
has a temperature, a mode, a weekday/weekend schedule and a boost.
Whether a room is a radiator with a smart valve or an underfloor zone on a
Heatmiser stat is a setting you choose once. Nobody using the card ever
sees it.

## What every room has

| | |
|-|-|
| **Mode** | Schedule, Fixed or Off. In Home Assistant these are `auto`, `heat` and `off`. |
| **Schedule** | Weekdays and weekends, up to six changes a day, the same limits in every room. |
| **− and +** | In Schedule mode, a change lasts until the schedule's next change. In Fixed, it changes the fixed temperature. |
| **Boost** | Warmer for an hour (configurable), then back to what the room was doing. |
| **The physical control** | Turning a valve by hand counts the same as − or + on the card. |
| **What it's doing** | Every room says it the same way: "Heating to 21° · about 35 min", "Warming up early · 21° by 07:00", "Up to temperature", "Not heating" or "Off". It learns how fast each room warms to say how long it has to go. |
| **Why** | And why it's aiming there: "19° until 17:00, then 16°", "Away: held at 16°", "21° until 10:30, then 16°" after a tap on + or −. |

The house has one more control, **Home / Away / Holiday**:

- **Away** holds every room no warmer than the away temperature (16° by default).
- **Holiday** keeps every room above frost level (10°) and puts the neoHub in its own away mode. Give it a day and time to come back and the house returns to Home by itself; set that a few hours before you're home.

While the house is Away or on Holiday, − and + on a room are switched off (the house's temperature would win anyway). In Away you can still boost a room.

## Calling for heat

Hearth asks the boiler for heat one way: a **Call for heat switch**. It's on while any radiator room wants heat and off when none does, with short delays so it doesn't flick on and off as valves settle. Any on/off `switch` or `input_boolean` works: a relay on the boiler, a thermostat's own call-for-heat switch, or a helper something else follows. What heats the house is up to what that switch drives; Hearth doesn't need to know.

If Hearth stops, it turns the switch off. When it only reloads (after you save a setting, say), the switch is left as it was for Hearth to pick up again, and turned off if Hearth isn't back within 30 seconds.

## Two kinds of room

**Radiator rooms (Sonoff TRVZB and other Zigbee2MQTT valves).** Home Assistant runs the schedule.
- Hearth sets each valve's target and puts the valve in plain heat mode, so the valve's own weekly schedule never runs.
- It feeds the valve the room's real temperature from a sensor elsewhere in the room, because a valve's own sensor sits on a hot radiator. If that sensor stops reporting for 6 hours (a flat battery), the valve goes back to its own sensor until it reports again, and the room's `room_sensor_stale` attribute is on.
- It asks for heat with the Call for heat switch while the room is below its target, unless none of its valves is online.
- It eases off. A room that's within 0.7° of its target doesn't start the boiler in the hour before its schedule goes cooler (or the second half of a short warm spell), and says "Easing off · 18° at 21:00". A room that's already heating carries on.
- It warms up early. Each room learns how fast it warms, then starts early so a warmer schedule change is reached on time, not started then: "Warming up early for 21° by 07:00". It learns from each warm-up it sees and, the first time, from the recorder's history of when the Call for heat switch was on; once a room has seen two warm-ups of its own, only those count. Set how early it may start (up to 3 hours by default, 0 turns it off) in House settings, and turn it off for one room under Change room. A room on its valve's own sensor learns from that reading, the one it decides it's warm by, but has no history to start from.
- `binary_sensor.hearth_radiators_want_heat` carries the same on/off, with the rooms asking in `rooms_asking`, for anything else that wants to follow it.

**Underfloor rooms (Heatmiser neoStats, through the [heatmiserneo](https://github.com/MindrustUK/Heatmiser-for-home-assistant) integration).** The stat runs the schedule itself.
- Hearth writes the schedule to the neoHub as a 5/2-day profile (`Hearth Kitchen`, or `Hearth Kitchen Fixed` for a fixed temperature) and makes the stat run it. Off is the stat's own standby, which keeps its frost protection.
- The stat keeps its own early start and carries on if Home Assistant is down. When it starts early, the room says "Warming up early", the same as a radiator room.
- Hearth learns how fast the floor warms, from the stat's heating and the room's temperature, so the room can say how long it has to go.
- Writing the schedule to the neoHub can take a minute. It happens in the background, and the room says "Sending the change to the thermostat…" meanwhile.
- A floor is held off while hot water that can't wait is heated, and says "Paused while the hot water heats". The hold lasts 45 minutes and is renewed while it's needed, so a floor can't be left off if Hearth stops.
- − and + set the stat's own temperature, which lasts until its next level. Boost and Away are holds on the stat; − and + during a boost change the hold. The Away hold follows the schedule when that's cooler than the away temperature, and is kept up for as long as the house is away.
- Underfloor rooms call the boiler through their own wiring, so they don't count towards the radiator demand.

## Install

1. Open HACS, then ⋮ → Custom repositories. Add `https://github.com/sysmoon14/hearth` as an Integration.
2. Download **Hearth** and restart Home Assistant.
3. Go to Settings → Devices & services → Add integration → **Hearth**, and choose your Call for heat switch (or leave it and choose it in the panel later).
4. Open **Hearth** in the sidebar to add rooms, edit every room's schedule and change the house settings.

To try a release candidate before it's final, open Hearth in HACS, then ⋮ → Redownload, turn on **Show beta versions** and pick the newest. Turn it off again to stay on final releases.

### Upgrading from 0.x

Hearth 1.0 only calls for heat with a switch. If you had a boiler thermostat set, it's no longer used: choose a Call for heat switch on the House tab. The thermostat's temperatures (on, off and "if Hearth stops") go too. Everything else carries over.

## The Hearth panel

Everyone in the house can open it. Only admins see the House tab and can add, change or remove rooms.

- **Rooms:** Home / Away / Holiday, what the boiler and the underfloor are doing, what happens if Hearth stops, a card per room with its "why" line, and every room's day on one strip. Open a room for its controls, today's temperature against its target, and its devices.
- **History:** every room's last 24 hours, 3 days or 7 days from the recorder: its temperature against its target, and a strip showing when it was heating, warming up early or off. Above them, how long the boiler was asked for the radiators, how long rooms spent warming up early, and how many warmer schedule changes were reached on time. Hover or touch a graph for the reading at that moment.
- **Schedules:** one editor for every room: weekdays and weekends, up to six changes a day, copy to the other days or to other rooms. The card's Schedule button opens the same editor.
- **House:** the Call for heat switch, its delays, Away / Holiday / Boost temperatures, which phones are told about problems, and the rooms with their devices. Add a room walks you through its valves or stat and where its temperature comes from.

The card loads automatically. Add it to a dashboard:

```yaml
type: custom:hearth-card            # every room, with Home/Away/Holiday
```

```yaml
type: custom:hearth-card
entity: climate.office              # one room, opened
```

```yaml
type: custom:hearth-card
entities: [climate.bedroom, climate.office]
show_house: false
title: Upstairs
```

The hot water has its own card, which loads with the other. It shows the tank's temperature against its three lines (too cold to wait, top up, full), what it's doing and why, and buttons to boost it, keep it off, or hand it back to Hearth:

```yaml
type: custom:hearth-hot-water-card
boost_minutes: 60                   # optional: the Boost button's length
title: Hot water                    # optional
```

## Hot water

Hearth can heat the hot water cylinder too, in the gaps the radiators leave, so the two don't share the boiler for longer than the minute or so it takes to hand over. On the House tab, choose the thermostat's **Call for hot water switch** (Fledge's, on a Nest; any `switch` or `input_boolean` will do). While no radiator room is asking for heat, no underfloor room is heating and the tank wants heat, Hearth turns it on; Fledge keeps the thermostat's hot water going while it's on. It starts as soon as the last room stops asking, while Hearth is still calling for heat, so the boiler goes from one to the other without stopping. The moment a room asks, Hearth turns it off, and it doesn't start when a room is due to start warming within 20 minutes.

The hot water and an underfloor room never heat together: a floor sends back cool water, which takes the heat the tank should get and can draw heat out of a hot tank. Normally the hot water waits for the floor. When it can't wait (below "too cold to wait", or on by hand), the floor is held off instead until it's done. If a floor hasn't stopped after five minutes, a tank that's too cold is heated anyway.

When the tank wants heat depends on whether it has a sensor:

- **No tank sensor.** Give the times you want hot water ready by (06:30 and 18:00 to start with). From six hours before each, the tank is owed so many minutes of gas and takes them whenever the radiators are quiet. The cylinder's own thermostat stops the boiler when the tank is hot.
- **A tank sensor.** A temperature probe on the cylinder. Hearth goes by these temperatures, at any time of day, and has the tank hot for the times you need it:
  - **Full** (55° to start with): Hearth stops heating here. Keep the cylinder's own thermostat a few degrees higher, as the backstop.
  - **Top up** (45°): below this, the tank is heated back to full, in the gaps the radiators leave.
  - **Have a hot tank by** (06:30 and 18:00): a tank that would cool below the top-up line by one of these times is topped up ahead of it ("Heating to 57° for 18:00 · 52° now"). It starts an hour and a half before the first radiator room starts warming up, or before the time itself if no room is due sooner, so it isn't left waiting behind the rooms. It still gives way to a room that asks. Hearth reckons on the tank losing 1.25° an hour.
  - **Too cold to wait** (40°): below this, the hot water doesn't wait. The radiators share the boiler with the tank, and underfloor rooms pause, until the tank is back to the top-up line; the rest waits for a gap. This stops a long cold spell, with the radiators on all evening, from leaving nobody a hot shower.
  - **Once a week** (60°): a tank kept cooler than this is heated to it every week, against legionella. A week after the tank was last that hot, its next top-up carries on up to 60° ("Weekly run to 60° · 52° now"). If it hasn't got there a week later, it's a problem. If full is 60° or more, every run does the job.

  If the sensor stops reporting, Hearth goes back to the clock (minutes of gas before each of those times) until it reports again. How many minutes is in a folded "If the tank sensor stops working" section on the House tab.

**By hand.** The switch is yours as well as Hearth's.
- **Turned on by hand** (the switch, or `hearth.boost_hot_water`, the Boost button): it runs whatever the radiators are doing, until the tank reaches full. Without a tank sensor it runs for the "heat it for up to" minutes instead (a boost for its own minutes, stopping sooner if the tank is full). Then Hearth carries on as normal.
- **Turned off by hand** (the switch, or `hearth.stop_hot_water`, the Turn off / Keep off buttons): it stays off, even below "too cold to wait", until the next "ready by" time, when Hearth takes it back (`off_by_hand_until` says when). It can be handed back sooner: `hearth.resume_hot_water` (the Let Hearth decide button), or turning it on by hand. If staying off means the tank won't be hot by that time, it's a problem straight away ("The hot water was turned off by hand, so it won't be hot by 18:00 …"). With no "ready by" times it stays off until handed back, and is raised under Settings → Repairs after a day.
- **Not by hand:** the switch coming back from unavailable (the Nest restarting, or MQTT reconnecting), changes Hearth asked for, and anything in the minute after the switch is back. If the switch comes back different from what Hearth wants, Hearth puts it back. The same goes for valves and underfloor stats coming back.
- A boost started on the Nest itself isn't seen by Hearth.

On Holiday the hot water is off, and is heated before the holiday ends if it has an end. Fledge's switch holds the hot water on for ten minutes at a time, so if Home Assistant stops, the hot water stops within ten minutes; the thermostat's own hot water schedule is never touched, so it can be turned back on by hand.

## Away

Point presence automations at `select.hearth_house_mode`. While the house is Away, rooms are held no warmer than the Away temperature, from 45 minutes after it went Away, so a short trip out doesn't cool the house or stop a warm-up. Set how long under House → Away and Holiday (0 does it at once).

A room can be kept warm for bedtime while the house is Away (Change room → Temperature). It keeps to its schedule while anyone Home Assistant tracks is within 15 miles, until 19:30. If everyone's further away than that, or nobody's home by then, it cools like the rest: not home by 19:30 means out for the night, and it stays cool until someone's back. Set both under House → Away and Holiday. Every room still cools on Holiday.

## Entities

| Entity | What it is |
|-|-|
| `climate.<room>` | One per room. `hvac_action` is `heating`, `preheating` (warming up early), `idle` or `off` in every room. Attributes include `status`, `reason`, `problem` (set when a valve, stat or room sensor is offline), `minutes_to_target`, `preheating`, `warm_up_rate` (degrees an hour), `warm_ups`, `schedule`, `next_change_at`, `next_change_temp`, `calling_for_heat`, `kind` and `devices`; radiator rooms also have `preheat_from`. |
| `select.hearth_house_mode` | Home, Away or Holiday. Point presence automations here. Its attributes carry the boost length and temperature. |
| `binary_sensor.hearth_radiators_want_heat` | On while the boiler is wanted for the radiators. Its attributes list which rooms are asking. |
| `water_heater.hearth_hot_water` | There once a Call for hot water switch is chosen. Its state is `heating`, `waiting` (for the radiators), `idle` or `off`. Attributes include `status`, `heating`, `set_by_hearth`, `on_by_hand`, `boost_until`, `off_by_hand_since`, `by` (`time` or `temperature`), `weekly_to`, `weekly_due`, `ready_by`, `next_ready_by`, `minutes_heated`, `minutes_wanted` and `problem`. |

## Actions

- `hearth.set_schedule`: set a room's `weekdays` and `weekends`, each a list like `[{"time": "06:30", "temp": 19}, {"time": "22:30", "temp": 16}]`.
- `hearth.boost`: boost a room, with optional `minutes` and `temperature`.
- `hearth.cancel_boost`: end a boost early.
- `hearth.add_warm_up`: tell a room about a warm-up it didn't time itself, with `rise` (degrees) and `minutes`. It counts until the room has seen two of its own.
- `hearth.boost_hot_water`: heat the hot water now, whatever the radiators are doing, with optional `minutes` (an hour if not given); it stops then, or sooner once the tank is full.
- `hearth.stop_hot_water`: turn the hot water off, whoever started it, and keep it off until it's handed back.
- `hearth.resume_hot_water`: hand the hot water back to Hearth after it was turned off by hand.
- `hearth.set_holiday`: put the house on Holiday, with an optional `until` (like `2026-12-28 16:00:00`) when it goes back to Home by itself.

## When something looks wrong

1. Read the room's line on the card: amber means one of its devices is offline, its sensor has stopped reporting, or its schedule hasn't reached its thermostat. A problem that lasts 15 minutes also appears under Settings → Repairs, and is sent to any phones chosen under House → Alerts. A valve or sensor with a low battery (15% or less) is treated the same way; one that hasn't given its battery level for three days is only listed under Repairs.
2. If that doesn't explain it, download diagnostics: Settings → Devices & services → Hearth → ⋮ → Download diagnostics. It has every room's settings, schedule, temperature source, devices and the boiler's last command.
