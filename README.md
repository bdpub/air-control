# Air control

Purifier speeds and air-quality alerts for Home Assistant, as small pure Python modules with table-driven tests.

**Status: step 2 of 6, shadow mode.** Installable from the Marketplace (custom repository, Integration). It
observes each room's PM2.5 and purifier, decides with the pure modules, shows its plan (one sensor per room:
"<room> air control plan", with the reason and its source) and appends **plan** entries to the room's activity log,
but **never sends a command**: the existing automations stay in charge. Since v0.10 the executor runs too, in shadow
(below): it records what it would send to each purifier. Active mode comes room by room later.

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

### VOC burst in a dark room (v0.6.0)
**The problem:** in a dark room Winix's Auto drops to its sleep airflow whatever it smells (seen 2026-12-02: living
room dark, VOC 223, fan at Sleep), and waking it to Auto doesn't help (it goes straight back to Sleep). **The rule:**
in the dark, a sharp VOC rise (AirGradient, local) runs **Medium** until it fades, at most **45 min**, then hands back
to Winix's Auto. In daylight Winix's own Auto stays in charge. From the indoor-air review of 2026-12-02 (`floors.py`;
`tests/test_floors.py` follows its scenarios). Medium, never more: a thin carbon pre-filter adds little; High/Turbo
cost noise and carbon. PM2.5 still wins when it asks for more; a PM2.5 alert overrides everything.

| # | Condition | Result |
|---|---|---|
| V0 | VOC unknown or stale; or within 45 min after the monitor returns from a gap ≥ 5 min (or reports 0) | no burst; baseline history cleared |
| V1 | baseline B = median of the last 60 min, leaving out the newest 10 (≥ 20 readings) | — |
| V2 | the purifier's light sensor reads dark (≤ 10; continues if the light comes on) and VOC ≥ 150 and VOC − B ≥ 80 for 2 readings (bedrooms 22–07: ≥ 200 and ≥ 120) | Medium; B0 frozen, peak tracked (`voc_burst`) |
| V3 | VOC < max(120, B0 + 30), or VOC < B0 + 0.3 × (peak − B0) | Auto after the usual hold, regardless of the outdoor PM2.5 gate (`voc_clear`) |
| V4 | not cleared after 45 min | Auto; advice `air_room` (or `range_hood` with PM2.5 ≥ 15, `keep_closed` with outdoor PM2.5 ≥ 15); no new burst for 60 min (`voc_vent`) |
| V6 | CO₂ ≥ 1000 ppm for 10 min with VOC ≥ 150 | advice only (`air_room` / `keep_closed`) |

**No effect** (v0.8): after a raise into High, if PM2.5 hasn't fallen 20 % within 10 minutes, the source is in the
room and a faster fan isn't helping: no climb to Turbo for that reason (a PM2.5 alert still raises to Turbo), and the
plan sensor's `advice` says `source_in_room`. It ends when the speed leaves High. A step down from Turbo into High
doesn't arm it. In bedrooms at night the cap keeps High at Medium, so it doesn't act there.

Per-room settings: Settings → Air control → **Configure** → **Per-room rules**: which rooms use it (default: all)
and which may also start it in daylight (default: none). **Configure → Add a purifier** adds a room later, with the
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

### Executor (shadow) (v0.10.0)
**What it is:** the part that will carry out the plan: it compares the rules' target with what the purifier reports
and decides what to send (`winix.set_state`, from the bdpub Winix fork). In this release it **sends nothing**
(`EXECUTOR_SENDS = False` in `coordinator.py`, with a test); it records what it would do, so a few days of real
reports show how often it would act before any room is switched to `active`. Design: the slim executor (v4.1) in the
owner's home-assistant docs; `executor.py` is pure, with table tests in `tests/test_executor.py`.

**Mode per room:** `input_select.air_control_<room>` (from the purifier's id: `fan.winix_living_room` →
`input_select.air_control_living_room`): `shadow` and `active` run the executor, `off` and `fallback` don't. A missing
or unknown helper counts as `shadow`. In this release `active` also only records.

| Rule | |
|---|---|
| Report | a new `last_reported` on the fan entity (each poll, also when nothing changed); steps on sensor changes aren't reports |
| Satisfied | target Auto: in Auto (any airflow). Medium/High/Turbo: in Manual at exactly that airflow, or in Winix's Auto at that airflow or more. Always on, PlasmaWave off |
| Send | the last two reports both unsatisfied (since the last send or baseline), no hold (or an alert), ≥ 60 s since the last send, budget left: the whole target (`{mode: auto, plasmawave: false}` / `{mode: manual, airflow, plasmawave: false}`, plus `on: true` when off) |
| Ours | a report equal to the last whole-target request (at any age; not after `{plasmawave: false}` alone), or, until the first report that fully matches it, one whose every field is the request's or the value before (a half-updated report; airflow may differ only when both are Auto) |
| A person | a change that isn't ours in on/off, preset or PlasmaWave, or in airflow while Manual, seen on two reports → a 30-min hold (none while the room's PM2.5 alert is High or Very high, which also overrides a hold). Off is held 30 min, then the target with `on: true`. PlasmaWave alone starts no hold; during a hold, PlasmaWave on gets `{plasmawave: false}` alone. Winix's own Auto moving its airflow is not a person |
| Budget | at most 4 resends of the same request an hour (not ladder steps, not the first send after a person); the next is a `budget_hit`, once. A resend also needs a report ≥ 60 s after the send |
| Baseline | after a restart, an unavailable spell or a mode change, two new reports before acting; a mode change also clears pending, hold and budget |

**Where to see it:** the plan sensor's attributes `would_send` (the last request it would have sent, as for
`winix.set_state`, or none), `would_send_at`, `hold_until`, `exec_reason` (the last step's code: `satisfied`,
`waiting`, `checking`, `hold`, `spacing`, `budget`, `baseline`, `unavailable`, `off`, `fallback`, `would_repeat`,
`legacy`, `sends_disabled`; a send: `two_reports`, `resend`, `urgent`, `hold_ended`, `plasmawave`; `person` when a
hold starts). Diagnostics add per-day counters for the last 7 days (`would_send`, `holds`, `budget_hits`, `persons`,
`legacy`, `reports`) and the executor's state. No new log rows, no change to the plan rows. The state (hold, last
request, budget) is kept across restarts.

**Shadow and the legacy automation:** in shadow the legacy automation still moves the purifiers. Its writes are
recognised from its `cmd` rows in the room's activity log (`by` anything but `air_control`/`watchdog`, e.g.
`pm25_auto` or `Air quality alerts`; `req` compared lower-case): a change matching a row logged within 3 min either
side counts as `legacy`, not a person (no hold), and nothing is recorded against it until the rules' target changes.
A would-send never applies in shadow, so the same one isn't recorded again (`would_repeat`) until the target changes,
a person's change intervenes or a report satisfies it: **resends and the budget go unused in shadow**; their first
real exercise is the first `active` room. What to expect per room and day: `reports` ≈ 2,800 (a poll every 30 s);
`persons`/`holds` only for what people did; `legacy` ≈ the legacy automation's `cmd` rows; `would_send` single
digits on a quiet day; `budget_hits` 0.

**`active` in this release:** nothing commands the purifier (the legacy automation stands aside, the executor doesn't
send, no watchdog yet). Air control logs a warning and the plan sensor shows `exec_reason: sends_disabled`; set the
room back to `shadow`.

**In `active` rooms** (implemented, not used yet): the rules take their PM2.5 alert from the room's
`sensor.<monitor>_pm2_5_alert` (High / Very high; the sensor that sends the push), and rule 0b (switched off → back
on) is left to the executor. In `shadow` rooms the plans are unchanged.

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
