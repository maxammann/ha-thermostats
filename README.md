# TRV Schedule Controller

A Home Assistant custom integration for SONOFF TRVZB radiator valves connected
through Zigbee2MQTT. It stores a weekly schedule in each valve and uses the
valve's physical Auto/Manual button for a manual override that lasts three
hours by default. Weekly schedules, room vacation, and global pause have
been verified with five live valves. The physical button override still
needs a live button test. The integration defaults to `dry_run: true`.

<!-- ha-marketplace:exclude-start -->
## Install the integration

[![Open the integration in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=maxammann&repository=ha-thermostats&category=integration)

On Home Assistant 2026.11 and later, add this repository as a custom integration
in **Settings → Marketplace** and install it. On older versions, use HACS's
custom repository flow. The repository must be public for either route. You
can also copy `custom_components/trv_schedule` into your HA configuration
directory manually.
<!-- ha-marketplace:exclude-end -->

## Configure

Copy the `trv_schedule:` block in [the example](examples/configuration.yaml)
into HA's `configuration.yaml`. Replace the Zigbee2MQTT friendly name, helper
entity IDs, and optional room temperature sensor with your own values. Add
all seven days for every room. A room without a separate thermometer can omit
`room_sensor`; the TRV then uses its radiator sensor. Restart Home Assistant
after changing the YAML or updating the integration. The YAML block defines
rooms and provides each room's initial schedule.

After startup, open **Wochenplan** in the Home Assistant sidebar or use
**Settings → Devices & services → TRV Schedule Controller → Configure**.
Select a room and drag a divider to resize the two adjacent blocks in
15-minute steps. The time appears above the divider. Use the arrow keys
for 15-minute changes or Shift + arrow for single minutes. Escape cancels
a drag. Midnight stays fixed and adjacent dividers cannot cross.

Click one or more existing blocks to assign a temperature. To add a heating
period, choose its days, start and end, then add it. **Save** validates the
whole week and writes all seven days to that valve. Invalid plans remain in
the editor with an error message; the valve is not changed. The 30-minute
choices for new blocks do not round existing YAML transition times.

Planner edits are stored in Home Assistant's `.storage` and override only that
room's YAML schedule on restart. **Reset to YAML** removes its override and
immediately restores the YAML schedule on the valve. Keep the YAML schedule as
a fallback. Changing non-schedule YAML settings still requires a restart.
The planner is available to Home Assistant administrators only. It also opens
directly at `/trv-schedule` if the integration tile has not refreshed yet.

The **Installiert** badge shows the installed version from Home Assistant's
update entity. Commit hashes link to GitHub. If the installed version changes
while the page is open, reload after restarting Home Assistant. For manual
installations without an update entity, **UI** shows the first ten characters
of the planner JavaScript's SHA-256 digest. The same digest versions the
module URL so a changed planner loads under a new cache key.

Each day needs a transition at `00:00` and can have at most six transitions.
Temperatures must be 4–35°C in 0.5°C steps. The valve changes its target at
each transition; this integration does not predict warm-up time.

Keep `dry_run: true` first. The integration logs each control command it would
publish, without changing a valve. It sends a read-only state query to populate
the status sensors. For a live one-room trial, temporarily configure only that
room, disable its Better Thermostat entry and schedule automation, and remove
it from any other automation that writes its mode or target. Then set
`dry_run: false` and restart HA. Only one controller should write a TRV.
If a valve has not reported its mode, or reports an old weekly schedule, the
integration retries with a five-minute backoff.

## Problems shown in Settings

Open **Settings → System → Repairs** for the affected room and suggested
checks in English or German. Home Assistant counts these issues on the
Settings badge. Repeated reports update the same issue for each problem
and room. The existing sidebar notifications for device recognition and
active target mismatches remain available.

| What the controller detects | When it appears | What clears it |
| --- | --- | --- |
| Controller startup failed | Immediately | Successful startup |
| Zigbee2MQTT reports an unsupported valve or an incomplete, failed or late interview | On detection | A new online announcement and healthy live inventory |
| Active target differs from the Auto schedule | After 10 minutes and fresh confirmation of mode and target | The target matches, the slot changes, or Auto verification stops |
| Zigbee2MQTT explicitly reports offline | After 10 minutes offline | An online report |
| Missing initial mode or unconfirmed mode change | After 10 minutes | A corresponding mode report |
| Reported weekly plan differs from the saved plan | After 10 minutes | The reported days match again |
| Configured room thermometer has no valid reading | After 10 minutes | A valid reading |
| Smart temperature control may override a maximum opening below 100% | On detection | The valve reports smart control off |
| Invalid saved room schedule fell back to YAML | On startup | Save the plan or reset it to YAML |
| MQTT publish raised an error | Immediately | The next successful publish for that room |
| Weekly plan or manual deadlines could not be saved | Immediately | A successful write to the affected store |

These are informational repairs with instructions. They never send extra
commands or restart a service. Home Assistant rechecks runtime conditions
after a restart. In dry run, the controller skips warnings about unconfirmed
writes and opening limits. A successful MQTT publish does not establish
that a valve moved. A quiet device that previously reported its mode
does not by itself trigger a missing-mode warning. Individual malformed
messages and normal retries stay in the logs.

## Zigbee2MQTT startup checks

The integration listens to `bridge/state`, `bridge/devices` and `bridge/event`
under the configured MQTT prefix. It only monitors the configured friendly
names. HA shows a persistent notification for an unsupported valve, a pending
or failed interview, or an interview that completes after startup. The room
sensor exposes `bridge_startup_issue` separately from the active heating policy.

Late recognition can leave a TRVZB using the wrong weekday. Check the active
target and the valve's time replies before taking action. Once every valve is
recognized, restarting Zigbee2MQTT can restore its time handler. A fresh online
announcement followed by a healthy live device list clears the warning. A
retained inventory can reveal an outstanding problem when HA starts, but
cannot reconstruct earlier interviews. No automatic restart or write occurs.

## Behavior

The valve runs its own weekly schedule in `auto`. A physical button press from
`auto` to `heat` starts a manual override when Home Assistant receives the
mode change. The default duration is 180 minutes (three hours). If your YAML
sets `manual_minutes: 60`, change it to `180` or remove the setting to use
the new default. Active overrides keep their saved deadlines.
Repeated Heat reports and target changes do not extend it. Returning to
`auto` cancels the override immediately. An `off` report also cancels it
and lets the normal policy resume. At expiry the next controller check
(normally within 30 seconds) requests `auto` and retries until confirmed.

Global or room vacation toggles hold `away_temperature` in `heat`; either
toggle activates Urlaub for that room. The pause toggle holds the current
target in `heat`. For rooms with an external thermometer, the integration
mirrors its temperature to the TRV every 30 minutes and when it changes. It
falls back to the TRV's local sensor if the external sensor is unavailable.

One read-only enum sensor per room explains the selected policy: `Zeitplan`,
`Manuell`, `Urlaub`, `Pausiert`, `Warte auf Ventil` or `Schutzstopp`.
Its attributes include the reported and requested valve modes, the
scheduled target, the preferred temperature source, and `manual_until` for
an active override. `dry_run` distinguishes a preview from live control. The
existing Zigbee2MQTT climate entity remains the thermostat shown in HA.

### Verifying the active schedule

While Auto is following the weekly plan, the controller compares the valve's
reported target with the active slot in HA's local time zone. A five-minute
difference triggers a read of mode and setpoint. After ten minutes, if both
have been reported again and the discrepancy persists, the room sensor shows
`Zeitplanabweichung` and HA creates a persistent notification. It lists other
weekdays with that target at the same time as possible clues. A match alone
cannot establish the valve's date. The warning clears on recovery or when
manual control, pause or vacation takes over.

Unanswered checks retry at five-minute intervals. Retained replays are ignored.
Zigbee2MQTT's optional `last_seen` helps filter old readings, although cached
attributes may arrive with new messages. This check never changes a target,
switches modes or restarts the bridge. It also runs in dry run.

The global `valve_limits` block sets a minimum opening when the TRV closes and
a maximum opening when it heats. The example uses 0% and 100%, allowing full
closure and full opening. For example, a future 10% minimum is sent as a
`valve_closing_degree` of 90. The integration writes both limits at startup;
the TRV still decides when to open or close. Zigbee2MQTT says its
`smart_temperature_control` setting makes opening-degree control unavailable.

## Missing or contradictory valve reports

The controller shows `Warte auf Ventil` when it lacks a current mode. It
also checks for a mode or target command that remains unconfirmed for five
minutes after a valve has reported. Temperature and battery messages alone
cannot refresh the mode. After two hours of silence, even a previous Auto
report expires. During a fault, retries and state queries are each limited
to one per five minutes for an unchanged request.

To request Off for the affected room when either check fails, set
`off_on_report_loss: true` under `trv_schedule` in YAML. This is disabled by
default. A valve that has never reported gets a two-hour startup grace period.
Try dry run first and check typical report intervals. A quiet device or
misconfigured reporting can trigger this option even when heating works.

- `Schutzstopp` takes precedence over manual control, vacation and pause. It
  records the reason and requests `off`. Check `valve_mode` separately. An
  unknown value means HA has no current mode report.
- The stop survives a live restart. After checking the radiator and connection,
  run the admin action `trv_schedule.resume` with `room` set to the exact room
  name. It requires a mode report within five minutes and restores the current
  policy. Disabling the option and restarting live clears all stored stops.
- HA cannot deliver Off over a broken link. [TRVZB Off retains frost
  protection](https://www.zigbee2mqtt.io/devices/TRVZB.html). A mode report
  cannot prove the valve has physically closed.

[Zigbee2MQTT](https://www.zigbee2mqtt.io/guide/configuration/all-settings.html)
can send cached attributes and optimistic replies. Enable its advanced
`last_seen` option (ISO 8601 or epoch) for better replay detection. Otherwise
the controller uses the arrival time of non-retained MQTT reports. Even a
fresh device timestamp can accompany an older cached mode.

## Limits

The physical button has no separate Zigbee press event. The integration
infers a press from an unsolicited mode transition, so another app writing
`system_mode` directly is indistinguishable. It must be the only software
writer of a valve once live. The controller ignores broker-retained replays.
After cancelling an unconfirmed vacation or pause command, it waits for an
Auto acknowledgement before accepting a new manual override. On restart,
an unexpired deadline is restored without forcing Heat before the first
mode report. If a valve is already in `heat` with no saved deadline, the
integration returns it to `auto` rather than guessing when a press happened.

This controller uses the TRVZB's built-in temperature regulation. It does not
reproduce Better Thermostat's AI calibration, direct valve algorithm, or all
of its optional behaviors. Existing dashboards and heating-hour helpers that
refer to Better Thermostat entities need to be updated during migration.

## References

- [SONOFF TRVZB user manual](https://support.sonoff.tech/trvzb-usermanual/)
- [Zigbee2MQTT TRVZB controls](https://www.zigbee2mqtt.io/devices/TRVZB.html)
- [Home Assistant Marketplace repository structure](https://contributors.home-assistant.io/marketplace/reference/repository-structure/)
