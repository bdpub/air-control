# air-control: working notes for Claude

A Home Assistant custom integration (installed via the Marketplace): purifier speeds and air alerts. Decisions live
in pure, tested modules (`levels`, `model`, `rules`, `floors`, `changes`, `alerts`, `stats`, `entries`); `coordinator`,
`sensor`, `config_flow` are the thin HA glue. Tests: `scripts/test.sh` (Docker, Python 3.14; they must pass before
any release). Releases follow the shared release flow: betas while iterating (`manifest.json`
`X.Y.Z-beta.N`, tag `vX.Y.Z-beta.N`, `gh release create … --prerelease`), the official `vX.Y.Z` when the owner says
a batch is right. Public repo: no personal
data (rooms, people, phones, addresses) in code, tests or docs; house details live in the integration's settings.
Enforced by the personal-data guard: `.githooks/` pre-commit and pre-push (once per clone: `git config core.hooksPath .githooks`) and `scripts/check-private.sh --all` in the tests; the denylist lives only in the private home-assistant repo. Never commit or push with `--no-verify`.

- Log entries are data (codes and numbers), never sentences; the dashboard card words them.
- The executor (`executor.py`, v0.10): the room's mode helper is the only gate (`EXECUTOR_SENDS` is True since
  0.10.0-beta.3). `shadow` records what it would send; `active` sends, outside the room's lock, one send per room at
  a time, `cmd` row first, mode re-checked right before the call. Tests assert shadow/off/fallback never call
  `winix.set_state`.
- 0.10.0-beta.4 (home-assistant docs/attribution-and-versions.md, "As revised", step 2): our mode at another speed
  after our send is "not applied" (resent; on a budget stop Winix's Auto stands in for that speed only), never a person's hold; one `Context()` per
  send (`cid` on the cmd row = the winix.set_state call's context); start rows with every version; the decision ring
  in diagnostics. 0.10.0-beta.7: the verdict is the Winix fork's (2.0.3-bd.7 command state machine), read only under
  our own `command_id`: busy = `fork_busy` (≤ `FORK_BUSY_MAX_S`), confirmed / not_applied / no_report / changed
  (person, unless it's the pre-send state) / failed; no attributes = a repair and no sends (no path for older forks).
  The beta.5 timers (`FORK_VERIFY_S`, `URGENT_SILENT_S`, the count) are gone. Owner decisions in beta.7: after the
  fork's `no_report`, a quick resend and two more 6 min apart outside the budget, then one "Can't reach" note and a
  stop (`silent`; alerts through once per 6 min, an hourly probe; a report, a fork outcome or a restart ends it); `MAX_COMMANDS_PER_HOUR` 20 per room, alerts exempt (`ceiling`, one note); a person's
  turn-down in a bedroom at night holds until the night ends; no VOC bursts in bedrooms at night (#37). 0.10.0-beta.8:
  a bedroom's night is when it is dark by its purifier's light sensor during 19:00-09:00 (`dark_hours`; once started only morning light from 05:00, `morning_from`, ends it;
  `dark_night_hold_s` against flicker; the clock's 22:00-07:00 only without a reading); the PM2.5 night cap and outdoor gate keep the clock. In a dark bedroom only PM2.5 rules and alerts send
  (`quiet`; back to Auto for a VOC burst's end or an offline sensor still goes out, retried once). 0.10.0-beta.9 (#47): an unavailable fan
  (the fork's `connected: false`) is the silent stop at once (no note of its own; nothing sent; its first report ends it).
- The plan sensor's `heartbeat` (0.10.0-beta.2) is what the watchdog automation (home-assistant
  `tools/air-watchdog.ts`) watches: keep it stamped only at the end of a completed room step.
- Don't change what gets logged, or how, without talking it through with the owner first.

## Design principles
Shared by all of the owner's projects; one source, imported here:

@../home-assistant/docs/design-principles.md
