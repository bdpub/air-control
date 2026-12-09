# Air control

Purifier speeds and air-quality alerts for Home Assistant, as small pure Python modules with table-driven tests.

**Status: rooms in shadow; ready to make a room active (v0.10.0-beta.3).** Installable from the Marketplace (custom
repository, Integration). It observes each room's PM2.5 and purifier, decides with the pure modules, shows its plan
(one sensor per room: "<room> air control plan", with the reason and its source) and appends **plan** entries to the
room's activity log. Each room has a mode: in `shadow` (where every room starts) the existing automations stay in
charge and Air control only records what it would send; in `active` Air control runs the purifier (below).

### Set up
1. Marketplace → *Add from a GitHub link* → this repo, category Integration → download → restart Home Assistant.
2. Settings → Devices & services → Add integration → **Air control**: pick the purifiers, which are in bedrooms, an
   optional outdoor PM2.5 sensor, then each room's PM2.5 sensor and (optionally) its activity-log `input_text`.

## Principles
- **Act fast, notify carefully.** Purifiers react to 1-minute readings; push alerts follow sustained levels
  (PM2.5 on the rolling 1-hour mean, as Canada's AQHI+ is defined).
- **Rules are data with sources.** Every threshold in `levels.py` names its source: Health Canada / Environment
  Canada, WHO, EU, Germany's UBA (CO₂) and WorkSafeBC (workplace CO₂). The US EPA is deliberately not used.
- **Fail toward quiet and safe.** No data, stale data or an error hands the purifier back to its own Auto mode.
- **Pure decisions, thin glue.** `rules.py` and `alerts.py` never read the clock, do I/O or import Home Assistant;
  the same functions run in tests, in replays over history, and in the integration.

## Modules
| File | Responsibility |
|---|---|
| `levels.py` | thresholds and timings as data, each with its source; `Config` defaults |
| `model.py` | types: `Snapshot` (what the rules see), `RoomState` (what they remember), `Decision` |
| `rules.py` | `decide(snapshot, state, cfg)`: what speed a room's purifier should run at |
| `alerts.py` | `evaluate(value, now, state, tiers)`: whether and how to notify; PM2.5 and CO₂ tiers |
| `stats.py` | time-weighted mean (the 1-hour PM2.5 mean for alerts) |
| `changes.py` | air changes: a reading that has just risen sharply at a monitor (VOC, PM2.5, CO₂, NOx) |
| `executor.py` | the executor: the rules' target vs what the purifier reports → what to send, holds, budget (in shadow: recorded only) |
| `entries.py` | decisions and observations → append-only log entries of codes and numbers (`{"t":"plan","req":"turbo","pm":105,…}`, `{"t":"obs","what":"voc",…}`, ≤ 255 characters; the dashboard card words them) |
| `coordinator.py` | the only module with timing and I/O: observe, call `rules`/`alerts`, record (shadow) |
| `sensor.py`, `config_flow.py` | the plan and air change sensors; set-up in the UI |

## The speed rules (`rules.py`, first match wins)
| # | Condition | Result |
|---|---|---|
| 0 | purifier unavailable / switched off ≥ 30 s | nothing / back on |
| 1 | room sensor unknown or > 10 min old | Winix Auto |
| 2 | PM2.5 alert active (1-hour mean > 60) | Turbo; no step-down while it lasts |
| 3 | band from the 1-minute reading | Medium ≥ 15 (WHO 24 h) · High ≥ 25 (EU daily limit) · Turbo ≥ 37.5 (WHO interim target 3) |
| 4 | bedroom 22:00–07:00 | High capped to Medium; Turbo still allowed for spikes |
| 5 | band above current for 1 min | raise (may skip speeds); at once on start-up |
| 6 | below the current speed's exit (Turbo 25, High 15, Medium 10) for the hold | down one step; hold = time at that speed, 2–10 min. To Auto only if outdoor PM2.5 < 15 (bedrooms at night < 37.5) or unknown |
| 7 | otherwise | no change |

The WHO/EU values are 24-hour averages used as band edges that match the dashboard colours, not minute-level health
requirements. Stability with steady smoke comes from leaving a speed only below the next-lower threshold plus the
outdoor gate.

## Tests
```sh
scripts/test.sh            # Docker: Python 3.14 + pytest, ~2 s; extra arguments go to pytest
```
`tests/test_rules.py` has one test per rule and the named scenarios (puff, night spike in a bedroom, cooking,
steady smoke 150/600 µg/m³, hazy-night and hazy-day gate, restarts, night starting/ending mid-event, a person
changing the speed); `tests/sim.py` runs the rules minute by minute against a one-room air model
(40 m³, 0.5/h exchange, 0.2/h deposition; per-speed clean-air rates are estimates).

## License
MIT

### VOC burst (v0.6.0; daylight too since 0.10.0-beta.6)
**The problem:** in a dark room Winix's Auto drops to its sleep airflow whatever it smells (seen 2026-12-02: living
room dark, VOC 223, fan at Sleep), and waking it to Auto doesn't help (it goes straight back to Sleep). **The rule:**
in the dark, a sharp VOC rise (AirGradient, local) runs **Medium** until it fades, at most **45 min**, then hands back
to Winix's Auto. **Since 0.10.0-beta.6 it starts in daylight too** (owner, 2026-12-07: during midday cooking VOC rose
212 → 311 and neither purifier sharing that monitor came on; Winix's own odour sensor barely reacted); a room can be
set to start it only in the dark, the earlier default. From the indoor-air review of 2026-12-02 (`floors.py`;
`tests/test_floors.py` follows its scenarios). Medium, never more: a thin carbon pre-filter adds little; High/Turbo
cost noise and carbon. PM2.5 still wins when it asks for more; a PM2.5 alert overrides everything.

| # | Condition | Result |
|---|---|---|
| V0 | VOC unknown or stale; or within 45 min after the monitor returns from a gap ≥ 5 min (or reports 0) | no burst; baseline history cleared |
| V1 | baseline B = median of the last 60 min, leaving out the newest 10 (≥ 20 readings) | — |
| V2 | (rooms set to dark only: the purifier's light sensor reads dark, ≤ 10; continues if the light comes on) VOC ≥ 150 and VOC − B ≥ 80 for 2 readings; never in a bedroom at night (owner, 2026-12-07/08): night is when the room is dark by its purifier's light sensor (held 3 min each way against flicker) **during 19:00–09:00** (a dark room at 14:00 is day); once started, only morning light ends it (light from 05:00, or 09:00; a lamp at 23:00 doesn't), or 22:00–07:00 without a reading; a burst running when the night begins ends, and none starts in the evening hours within 3 min of a dark reading | Medium; B0 frozen, peak tracked (`voc_burst`) |
| V3 | VOC < max(120, B0 + 30), or VOC < B0 + 0.3 × (peak − B0) | Auto after the usual hold, regardless of the outdoor PM2.5 gate (`voc_clear`) |
| V4 | not cleared after 45 min | Auto; advice `air_room` (or `range_hood` with PM2.5 ≥ 15, `keep_closed` with outdoor PM2.5 ≥ 15); no new burst for 60 min (`voc_vent`) |
| V6 | CO₂ ≥ 1000 ppm for 10 min with VOC ≥ 150 | advice only (`air_room` / `keep_closed`) |

**No effect** (v0.8): after a raise into High, if PM2.5 hasn't fallen 20 % within 10 minutes, the source is in the
room and a faster fan isn't helping: no climb to Turbo for that reason (a PM2.5 alert still raises to Turbo), and the
plan sensor's `advice` says `source_in_room`. It ends when the speed leaves High. A step down from Turbo into High
doesn't arm it. In bedrooms at night the cap keeps High at Medium, so it doesn't act there.

Per-room settings: Settings → Air control → **Configure** → **Per-room rules**: which rooms use it (default: all)
and which start it only in the dark (default: none; `voc_dark_rooms`; the earlier "daylight too" list is no longer
used). **Configure → Add a purifier** adds a room later, with the
same questions as set-up; the other rooms keep what they've learned. A room without its own monitor can use a nearby
room's PM2.5 sensor (its VOC and CO₂ then come from that monitor; the dark check uses the room's own purifier). The plan sensor shows `floor` ("medium" while the rule holds the room, including the
hold before stepping down), `floor_reason`, `floor_end`, `voc_base`, `voc_warming`, `advice`, so automations can act
on `floor` without knowing room names. v0.3–v0.5 also had a "smell in a dark room" rule on Winix's own (cloud) odor
sensor; v0.6 removed it: one rule, on local readings.

### Air changes (v0.9.0)
**The problem:** a sharp rise (2026-12-04: Bedroom VOC 130 → 485 from 10:54, the Living Room a few minutes later) was
invisible on Home and in 24-hour charts. **What it does:** once a minute, each monitor (each distinct PM2.5 sensor; a
room sharing another room's monitor, like a kitchen, uses that one) is checked for a reading that has just risen
sharply. Observation only: nothing changes a purifier. From the analytics review of 2026-12-04 (`changes.py`;
`tests/test_changes.py`: table tests per rule and synthetic events; replays of real minute data run only where that
private file is present, in the git-ignored `tests/data/private/`, and are skipped otherwise).

| Reading | Window W | Condition | Held D |
|---|---|---|---|
| VOC index | 30 min | rise ≥ 150 points and now ≥ 300 | 10 min |
| PM2.5 | 20 min | rise ≥ 10 µg/m³, now ≥ 10 and now ≥ 2 × before | 3 min |
| CO₂ | 30 min | rise ≥ 300 ppm | 5 min |
| NOx index | 20 min | now ≥ 10 | 3 min |

Rises only. *Now* is the median of the last 3 minute readings; *before* (`from`) is the lowest of those in the window
(and `from_at` the last time it was that low). A change is shown until the reading falls below from + 0.3 × (peak −
from), or for 60 min, whichever comes first; the next one for that reading rises from a value seen after it ended.
None starts while the monitor's VOC is warming up (45 min after a gap or a restart, as for VOC bursts), and a gap of 5
min or more in a reading starts its window over. Over Nov 30 – Dec 4 this found VOC about once a room a day, PM2.5 a
few times a day in one bedroom only, and no CO₂ or NOx changes.

**The sensor:** `sensor.<monitor>_air_change` per monitor (from the PM2.5 sensor's id: `sensor.airgradient_living_room
_pm2_5` → `sensor.living_room_air_change`), named after the first room using it. State `none`, or the main reading
changing now (`pm25` > `co2` > `nox` > `voc`). Attributes: `changes` (one per reading changing now: `reading`, `dir`
"up", `from`, `from_at`, `now`, `peak`, `peak_at`, `also_in`: other rooms where the same reading changed within 15 min,
`unit`), then, for 10 min after a rise ends by decaying, a recovery (`dir` "down", `from`: the peak, `now`: the
reading at the end, `since`: when it ended, `rose_from`, `rose_at`, `unit`) so Home can say "back down to 160 since
11:46"; the state stays `none` then (it names only rising readings). Recorded, so history shows when each change began
and ended.

**The log:** one entry per change, once, when it starts, in that room's activity log (`{"t":"obs","what":"voc","dir":
"up","from":130,"to":402,"since":…,"also":["Living Room"],"at":…}`; `to` is the reading then; `also` only when another
room changed first or at the same time). Entries are never rewritten: the second room's entry names the first.
When the change ends by decaying, one more entry says it is back to normal (ISA-18.2 style: `{"t":"obs","what":"voc",
"dir":"down","from":<peak>,"to":<now>,"since":<the rise's since>,"at":…}`), once, also across restarts. A change still
high at 60 min writes nothing more: it isn't back to normal, and the level's own caution or alert takes over.

### Executor (v0.10.0)
**What it is:** the part that carries out the plan: it compares the rules' target with what the purifier reports and
decides what to send (`winix.set_state`, from the bdpub Winix fork). Design: the slim executor (v4.1, with the v4.2
amendments) in the owner's home-assistant docs; `executor.py` is pure, with table tests in `tests/test_executor.py`.

**Mode per room:** `input_select.air_control_<room>` (from the purifier's id: `fan.winix_living_room` →
`input_select.air_control_living_room`), the only gate:

| Mode | Who commands the purifier | Air control |
|---|---|---|
| `shadow` (the start) | the legacy automation and alert script | records what it would send; plan rows `mode: shadow` |
| `active` | **Air control only** (the legacy writers stand aside) | sends; plan rows `mode: active` |
| `off` | nobody | nothing (no plan rows) |
| `fallback` | the watchdog put it on Winix Auto | nothing (no plan rows) |

A missing or unknown helper counts as `shadow`.

**Making a room active:** set its helper (Settings → Devices & services → Helpers → "Air control <room>") to
`active`. Air control waits for two reports of the purifier, then sends when the purifier doesn't match the plan.
**Rollback:** set it back to `shadow` (the legacy automation takes over at its next run). If Air control stops
responding, the watchdog (an automation in the owner's set-up; below) sets the room to `fallback` and puts the
purifier on Winix Auto; set it back to `active` when Air control is healthy.

**A send, in an active room:** decided in the room's step; carried out outside the room's lock (a slow call, up to
~3 min with the fork's device lock, never holds up the room's next step; one send per room at a time: the next step
waits for it, "sending"): the mode checked; a `cmd` row appended (`{"t":"cmd","req":"medium",…,"by":"air_control",
"cid":"01KC…","at":1796441910.123}`, the rules' reason as in the plan row; `cid` is the send's own Home Assistant
context, which the row's write and `winix.set_state` share, so the Winix fork's command trace joins on it; `at` has
milliseconds since 0.10.0-beta.4, on every row); never held back by the plans' 10-min dedupe; if writing it fails,
that is logged and the send goes ahead); then, **under the room's lock**, the last check (still `active`, and no
person's hold started meanwhile unless an alert is on: the watchdog's fallback, a switch to shadow or a new hold always
wins → nothing sent, `exec_reason: mode_changed` / `held`), the send recorded (the executor's `last_request` only now)
and `winix.set_state` started with the whole target; its result recorded. `ok: false` or an error → `exec_reason:
send_failed` and `send_error` (the code, until a call succeeds); the next reports retry, spaced from the call's end.
No call timeout (cancelling doesn't stop the fork's sequence, and sends must never overlap): a send still in flight
after 5 min stops the room's heartbeat, so the watchdog takes the room over. An alert's send through a person's hold
ends the hold (when the alert ends, the room returns to the rules' target). The card shows a command with no
matching change as "Not applied". New in 0.10.0-beta.4: start rows (below) and `why: "budget"` on the Auto release.

**Plan rows in active rooms** carry `mode: "active"` and, when the executor didn't send that plan at that step, why
(`held`: person with `until`, budget with `until`, spacing, satisfied, unavailable, waiting; see `entries.py`), so the
card can say "Not sent: Medium · …".

**Budget notification:** Configure → **Notifications**: a notify action (default none). The budget counts only resends
whose call returned ok (the purifier took it and then reported something else); failed calls (a Winix cloud outage)
don't use it, and a call that succeeds after failures clears it. When a purifier keeps changing back (4 resends of the
same request in an hour), that speed is stopped until the hour is over and **Winix's Auto stands in for it**
(PlasmaWave off; its `cmd` rows say `why: "budget"`; a failed call is retried, at most 3 failed calls). Only that
speed is stopped (owner, 2026-12-06): an alert's Turbo, PlasmaWave off and turning a switched-off purifier back on still
go out. One passive note per incident (until the purifier holds its target again), written once the Auto call has
returned: "Air control can't keep the <room> purifier at <speed>: it keeps changing back. It's back on Winix Auto; Air
control won't send <speed> again for an hour." (or, when the Auto release's calls all failed, "…and couldn't put it
back on Winix Auto (Winix <error>). It stops sending <speed> for an hour."). When Auto itself or PlasmaWave off is what doesn't hold, only that request stops ("It stops trying for an
hour.") (or, if the last call failed, "Air control can't reach the <room>
purifier (Winix <error>)…"). Without a target, only the plan sensor shows it (`exec_reason: budget`, diagnostics
`budget_hits`).

| Rule | |
|---|---|
| Report | a new `last_reported` on the fan entity (each poll, also when nothing changed); steps on sensor changes aren't reports |
| Satisfied | target Auto: in Auto (any airflow). Medium/High/Turbo: in Manual at exactly that airflow, or in Winix's Auto at that airflow or more. Always on, PlasmaWave off |
| Send | the last two reports both unsatisfied (since the last send or baseline), no hold (or an alert), ≥ 60 s since the last send, budget left: the whole target (`{mode: auto, plasmawave: false}` / `{mode: manual, airflow, plasmawave: false}`, plus `on: true` when off) |
| Ours | a report equal to the last whole-target request (at any age; not after `{plasmawave: false}` alone), or, until the first report that fully matches it, one whose every field is the request's or the value before (a half-updated report; airflow may differ only when both are Auto) |
| A person | a change that isn't ours in on/off, preset or PlasmaWave, or in airflow while Manual, seen on two reports → a 30-min hold (a turn-down — lower speed, Sleep or off; choosing Auto never is — in a bedroom at night holds until the night ends — the room is light again, 09:00 at the latest, or 07:00 without a light reading — and at least 30 min) (none while the room's PM2.5 alert is High or Very high, which also overrides a hold). Off is held 30 min, then the target with `on: true`. PlasmaWave alone starts no hold; during a hold, PlasmaWave on gets `{plasmawave: false}` alone. Winix's own Auto moving its airflow is not a person |
| Not applied | after our send the Winix fork (2.0.3-bd.7, required) verifies the command and resends it once itself; Air control reads its verdict only under its own `command_id`: while `sending`/`verifying`/`resending` nothing is judged or resent (`fork_busy`, at most `FORK_BUSY_MAX_S` = 240 s); `confirmed` = applied (a later change is judged by the person rule); `not_applied` / `no_report` = not applied: resent (one report is enough) within the budget, with its stand-in Auto; `changed` = a person's change (30-min hold), unless it shows the state before our send (a dropped command: not applied); `failed` = as a failed call. Another command id alone isn't a person. Without the fork's word (it restarted, or busy past the cap): a change since the send decides, and with none a resend waits `VERDICT_WINDOW_S` (`verdict_wait`). A fork without these attributes: a repair, and no sends in active rooms (`fork_required`) |
| Silent purifier | after the fork's `no_report` (the fork doesn't resend on it): one quick resend (once spacing allows), then two more `VERDICT_WINDOW_S` (6 min) apart, all outside the budget; then one note ("Can't reach the <room> purifier…"; time-sensitive during an alert) and a stop (`silent`): an alert still goes through at most once per 6 min, one probe goes out an hour; any fresh report, a fork outcome or a restart ends it. An unreachable purifier (`connected: false`, which the Winix fork shows as an unavailable fan, or failing polls) is silent at once (#47; 0.10.0-beta.9): no note of its own (the offline alert after 30 min is the only one), nothing sent while Home Assistant shows it unavailable (a call to it is refused), and its first report when it's back ends the stop |
| Ceiling | at most `MAX_COMMANDS_PER_HOUR` (20) commands to one purifier an hour; then no sends but alerts until half of them have aged out of the hour, with one note per episode (`ceiling`) |
| Quiet bedroom | in a bedroom at night (dark by its purifier's light sensor during 19:00–09:00, or 22:00–07:00 without a reading; owner, 2026-12-08: every command lights the Winix display and wakes people) only the PM2.5 rules (`raise`, `step_down`, `night_cap`) and alerts send: no VOC Medium, no stand-in Auto, no PlasmaWave-only send, no probe or silent-purifier resend (`quiet`). Back to Auto when the rules ask for it (a VOC burst ending, `voc_clear`/`voc_vent`; the PM2.5 sensor offline) goes out (it quiets the purifier, so Medium never stays on all night), retried once if it doesn't take. The plan sensor's `quiet` attribute says so (the legacy automation reads it) |
| Budget | at most 4 resends of the same request an hour (not ladder steps, not the first send after a person). For a speed, that speed is stopped for the hour and Winix's Auto stands in for it (other requests, alerts included, still go out); for Auto or PlasmaWave off, a `budget_hit` for that request. A resend also needs a report ≥ 60 s after the send |
| Baseline | after a restart, an unavailable spell or a mode change, two new reports before acting; a mode change also clears pending, hold and budget |

**Where to see it:** the plan sensor's attributes `would_send` (the last request decided, as for `winix.set_state`;
in shadow it would have sent it), `would_send_at`, `hold_until`, `exec_reason` (the last step's code: `satisfied`,
`waiting`, `checking`, `hold`, `spacing`, `budget`, `baseline`, `unavailable`, `off`, `fallback`, `would_repeat`,
`legacy`, `sending`, `mode_changed`, `held`, `send_failed`; a send: `two_reports`, `resend`, `not_applied`, `urgent`,
`hold_ended`, `plasmawave`, `budget` (the Auto release); `person` when a hold starts), and in active rooms `sent_at` (the last call that returned ok) and
`send_error`. Diagnostics add per-day counters for the last 7 days (`would_send`, `holds`, `budget_hits`, `persons`,
`legacy`, `reports`, `sent`, `send_failed`, `not_applied`), the executor's state, and its **decisions** per room (the last 300,
repeats skipped: at least 2 hours even with a new report every poll; `not_applied` counts incidents, not polls)
(`{at, target, report: {mode, airflow, state_source, reports_since_command}, action, reason, cid}`, plus
each send's outcome `{at, action: sent | send_failed | dropped, reason, cid}`). The state (hold, last request, budget,
the last 50 decisions) is kept across restarts.

**Start rows (0.10.0-beta.4):** after Air control starts, one row in every room's log says which versions are running:
`{"t":"start","by":"air_control","v":{"ha":"2026.12.0","air_control":"0.10.0-beta.4","winix":"2.0.3-bd.6-beta.2",
"card":"0.25.0-beta.3","swipe":"1.16.3-bd.4"},"at":…}` (178 characters). Home Assistant's version is its own; Air
control's and the Winix fork's come from their manifests as loaded (the running ones); the card's and
swipe-navigation's from the `?v=…-v<version>` tag of their dashboard resources (an internal Home Assistant API: any
failure leaves them out and never affects anything else). Re-stamped daily (the recorder keeps 10 days) and when a
version changes (checked hourly: a card update needs no restart). Rows after a start row were written while those
versions ran.

**Shadow and the legacy automation:** in shadow the legacy automation still moves the purifiers. Its writes are
recognised from its `cmd` rows in the room's activity log (`by` anything but `air_control`/`watchdog`, e.g.
`pm25_auto` or `Air quality alerts`; `req` compared lower-case): a change matching a row logged within 3 min either
side counts as `legacy`, not a person (no hold), and nothing is recorded against it until the rules' target changes.
A would-send never applies in shadow, so the same one isn't recorded again (`would_repeat`) until the target changes,
a person's change intervenes or a report satisfies it: **resends and the budget go unused in shadow**; their first
real exercise is the first `active` room. What to expect per room and day: `reports` ≈ 2,800 (a poll every 30 s);
`persons`/`holds` only for what people did; `legacy` ≈ the legacy automation's `cmd` rows; `would_send` single
digits on a quiet day; `budget_hits` 0.

**The rules in `active` rooms:** they take their PM2.5 alert from the room's `sensor.<monitor>_pm2_5_alert` (High /
Very high; the sensor that sends the push), and rule 0b (switched off → back on) is left to the executor (a person's
off is held 30 min). The purifier's speed isn't fed back (`fan_speed=None`): only the executor compares. In `shadow`
rooms the plans are unchanged.

### Heartbeat for the watchdog (v0.10.0-beta.2)
Each plan sensor has a `heartbeat` attribute (ISO time): the end of the last room step that completed, seeded when
Air control starts (so a room whose step never completes after a restart still goes stale). An error in the executor
doesn't stop it; a room step that fails does. It moves on at most once a minute (steps also run on every sensor change
and purifier report), so a healthy room's heartbeat is at most ~2 minutes old. It is in `_unrecorded_attributes`
(left out of the stored copy), but each change is still a recorder row: about one a minute per plan sensor.
The watchdog (an automation in the owner's Home Assistant set-up, not part of this integration) takes a room in
`active` mode over when its heartbeat is 10 minutes old, missing, or its plan sensor has been unavailable for 10
minutes, and still is 90 s later: it sets the room to `fallback`, logs a `cmd` row with `by: "watchdog"`, puts the
purifier on Winix Auto with PlasmaWave off, and tells the owner whether the purifier confirmed it.
