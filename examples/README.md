# Examples

Requirement docs you can hand to dev-agent as-is. They are deliberately written the way a
stakeholder would write them — what the app must do, never how (no endpoints, stacks, or
env vars: designing those is dev-agent's job).

| Example | What it asks for | What it exercises | How to run |
|---|---|---|---|
| [`hello.md`](hello.md) | One greeting page | Smoke test — cheapest full pipeline pass | `run --build` |
| [`tasks.md`](tasks.md) | Shared team task list | Fullstack + real shared datastore + persistence | `run --build` |
| [`notes-auth.md`](notes-auth.md) | Private notes with login + admin | Auth (sessions, ownership, roles) + persistence | `run --build` |
| [`system-polls.md`](system-polls.md) | Team polls product | **Multi-service system build** (M20/M21): Architect → per-service builds → wired bring-up → cross-service E2E | `build-system` |

Run an example with `python -m devagent.cli run --build examples/hello.md`. The multi-service one
uses the other command: `python -m devagent.cli build-system examples/system-polls.md`.

`corpus.json` is the M5 eval manifest — it pins which of these fixtures the A/B eval
replays and how many runs per arm. It is not an example.
