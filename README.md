# Air control

Purifier speeds and air-quality alerts for Home Assistant, as small pure Python modules with table-driven tests.

**Status: step 2 of 6, shadow mode.** Installable from the Marketplace (custom repository, Integration). It
observes each room's PM2.5 and purifier, decides with the pure modules, shows its plan (one sensor per room:
"<room> air control plan", with the reason and its source) and appends **plan** entries to the room's activity log,
but **never sends a command**: the existing automations stay in charge. Active mode comes room by room later.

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
| `entries.py` | decisions → append-only log entries of codes and numbers (`{"t":"plan","req":"turbo","pm":105,…}`, ≤ 255 characters; the dashboard card words them) |
| `coordinator.py` | the only module with timing and I/O: observe, call `rules`/`alerts`, record (shadow) |
| `sensor.py`, `config_flow.py` | the plan sensors; set-up in the UI |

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
python3 -m venv .venv && .venv/bin/pip install pytest
.venv/bin/python -m pytest -q
```
`tests/test_rules.py` has one test per rule and the named scenarios (puff, night spike in a bedroom, cooking,
steady smoke 150/600 µg/m³, hazy-night and hazy-day gate, restarts, night starting/ending mid-event, a person
changing the speed); `tests/sim.py` runs the rules minute by minute against a one-room air model
(40 m³, 0.5/h exchange, 0.2/h deposition; per-speed clean-air rates are estimates).

## License
MIT

### Smell in a dark room (v0.3.0, shadow)
Winix Auto drops to its sleep airflow when its light sensor reads dark, whatever its odor sensor says (seen
2026-12-02: living room dark, VOC 223, Winix odor Fair, fan at Sleep). In the rooms where it's turned on (Settings → Air control → **Configure**; before
v0.4.0 and until set: every room that isn't a bedroom), when the room is dark (purifier light sensor ≤ 10) and there is a smell (VOC index ≥ 150, Sensirion's purifier example, or Winix
odor Fair or worse), the plan is at least **Medium** until VOC < 120 and Winix odor is Good; then back to Auto after
the usual hold ("smell cleared"). Darkness is needed to start, not to continue. PM2.5 still wins when it asks for
more. Sensors are found by naming convention (`..._voc_index`, `sensor.winix_<room>_air_quality`,
`..._ambient_brightness`) and shown on the plan sensor, with `smell_rule` (turned on for the room) and
`smell_in_dark_room` (active now). Automations can act on `smell_in_dark_room` without knowing any room names.

