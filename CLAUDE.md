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
  in diagnostics. 0.10.0-beta.5: fresh = `reports_since_command` ≥ 1 (fork 2.0.3-bd.6-beta.3 counts from the request's
  start; change-after-the-call only for `None`); nothing judged or resent for a speed until `FORK_VERIFY_S` (90 s, above the
  fork's worst case of ~81 s), then a count of 0 (a fork resend in flight) holds speed resends (`no_report`) until a
  report made after it, or 6 min (2 min for an alert's speed, `URGENT_SILENT_S`).
- The plan sensor's `heartbeat` (0.10.0-beta.2) is what the watchdog automation (home-assistant
  `tools/air-watchdog.ts`) watches: keep it stamped only at the end of a completed room step.
- Don't change what gets logged, or how, without talking it through with the owner first.

## Design principles
Shared by all of the owner's projects; one source, imported here:

@../home-assistant/docs/design-principles.md
