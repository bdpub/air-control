# air-control: working notes for Claude

A Home Assistant custom integration (installed via the Marketplace): purifier speeds and air alerts. Decisions live
in pure, tested modules (`levels`, `model`, `rules`, `floors`, `changes`, `alerts`, `stats`, `entries`); `coordinator`,
`sensor`, `config_flow` are the thin HA glue. Tests: `scripts/test.sh` (Docker, Python 3.14; they must pass before
any release). Releases follow the shared release flow: betas while iterating (`manifest.json`
`X.Y.Z-beta.N`, tag `vX.Y.Z-beta.N`, `gh release create … --prerelease`), the official `vX.Y.Z` when the owner says
a batch is right. Public repo: no personal
data (rooms, people, phones, addresses) in code, tests or docs; house details live in the integration's settings.

- Log entries are data (codes and numbers), never sentences; the dashboard card words them.
- The executor (`executor.py`, v0.10) runs in shadow: it records `would_send`, holds and budget hits, and never calls
  `winix.set_state` while `EXECUTOR_SENDS` is False in `coordinator.py` (a test asserts it). Turning it on is
  migration step 5 of the executor design (v4.1), with the `cmd` row and the budget notification still to build.
- The plan sensor's `heartbeat` (0.10.0-beta.2) is what the watchdog automation (home-assistant
  `tools/air-watchdog.ts`) watches: keep it stamped only at the end of a completed room step.
- Don't change what gets logged, or how, without talking it through with the owner first.

## Design principles
Shared by all of the owner's projects; one source, imported here:

@../home-assistant/docs/design-principles.md
