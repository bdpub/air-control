# air-control: working notes for Claude

A Home Assistant custom integration (installed via the Marketplace): purifier speeds and air alerts. Decisions live
in pure, tested modules (`levels`, `model`, `rules`, `floors`, `alerts`, `stats`, `entries`); `coordinator`,
`sensor`, `config_flow` are the thin HA glue. Tests: `.venv/bin/python -m pytest -q` (Python 3.10 venv; they must
pass before any release). Releases follow the shared release flow: betas while iterating (`manifest.json`
`X.Y.Z-beta.N`, tag `vX.Y.Z-beta.N`, `gh release create … --prerelease`), the official `vX.Y.Z` when the owner says
a batch is right. Public repo: no personal
data (rooms, people, phones, addresses) in code, tests or docs; house details live in the integration's settings.

- Log entries are data (codes and numbers), never sentences; the dashboard card words them.
- Don't change what gets logged, or how, without talking it through with the owner first.

## Design principles
Shared by all of the owner's projects; one source, imported here:

@~/src/home-assistant/docs/design-principles.md
