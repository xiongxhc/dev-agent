# dev-agent

> This repository is the source of truth; operators deploy by pinning a
> reviewed revision.

A headless, autonomous **web-app builder**: give it a requirement as a PRD file on the command
line, and it designs, builds, verifies, security-probes, repairs, and deploys a working
multi-service web app, unattended. A deterministic Python harness drives bounded Claude calls
(**LLM brain, deterministic hands**), with a deterministic gate between every phase.

**Status:** system builds are live end-to-end from the command line. `build-system` runs
`architect → per-service builds → integration → security verify → repair → live preview` and, when
GitLab is configured, publishes the code to its own GitLab repo (M7). `update-system` changes the
running app in place (M25). Full history: [CHANGELOG.md](CHANGELOG.md).

---

## Quickstart

**Prerequisites**

- Python 3.11+ and Docker (the sandbox, verify, and preview containers)
- An Anthropic **API key** — billing is pay-per-token (~$0.15–0.50 per single build on Haiku,
  more for multi-service systems). Pro/Max subscription auth is **not permitted** for
  programmatic/headless use.

**Install**

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev,operate]'
sandbox/build.sh                       # build the devagent-sandbox:m2 image (once; needs Docker)
mkdir -p ~/.config/local-agent-team
cp .env.example ~/.config/local-agent-team/dev-agent.env     # fill in; chmod 600
set -a; source ~/.config/local-agent-team/dev-agent.env; set +a
```

**First runs**

```bash
.venv/bin/python -m devagent.cli run examples/hello.md           # brain only: scope -> plan (cents)
.venv/bin/python -m devagent.cli run --build examples/hello.md   # + contained build -> verify -> preview URL
```

`--build` is opt-in because it requires Docker and spends build tokens; without it a run stops
after `plan`. Artifacts land in `runs/<id>/` — `scope.json`, `plan.json`, the append-only
`ledger.jsonl`, a self-contained `report.html`, and the built app under `out/`.

`examples/` are **BRD-level** requirement docs (see `examples/README.md`) — what the app must
do, never endpoints/stacks/env vars; designing those is the agent's job.

---

## Architecture

```
PRD/URL ─▶ scope ─▶ plan ─▶ [ Executor ] ─▶ verify ─▶ deploy ─▶ report
           └──────── shared, gated ────┘   │      └────── shared ──────┘
                                ┌──────────┴───────────┐
                          SdkExecutor              ManagedExecutor
                      (Agent SDK, your              (Managed Agents,
                       Docker sandbox)              hosted/self-hosted)
   a deterministic gate (schema-valid? build 0? routes 200?) sits after every phase
   scope → any recipe type (frontend, backend, fullstack, CLI, MCP, ...)
```

- **Deterministic harness** (`orchestrator.py`) owns sequencing, gates, budgets, and stop
  conditions — control flow is code, never the model.
- **Executor seam** (`executor.py`) is the one swappable component; everything else is shared.
  `BuildResult.success` is the executor's claim and is **not trusted** — gates re-check the
  produced repo on disk.
- **Contained builds** — disposable `docker run --rm` containers, egress restricted to
  api.anthropic.com + npm behind an allowlist proxy (`egress.py`), non-root, `out/` the only
  writable mount.

### Two layers — don't conflate them

1. **Runtime brain** — scope / plan / architect phases call the **Anthropic Messages API**
   (forced tool-use → validated pydantic). No code execution.
2. **Build executor** — the A/B seam where code actually gets written and compiled: arm A
   `SdkExecutor` (**Claude Agent SDK** in our Docker sandbox, the default) vs arm B
   `ManagedExecutor` (**Claude Managed Agents**, Anthropic-hosted sandbox). Pick with
   `DEVAGENT_EXECUTOR=sdk|managed`. The A/B comparison itself (M5) has a built harness
   (`devagent eval`) but the live baseline run is still pending.

(The repo is *developed with* Claude Code agent teams, but that's a dev-time tool — not part
of the product.)

### The single-run chain (the CLI primitive)

```
CLI  ──  devagent run --build <prd>  ──▶  orchestrator.py     (host; LLM-brain, deterministic hands)
        ┌─ scope ─ plan ─┬─────────── build ───────────┬─ deploy ─┐   gate after EVERY phase
        │  (Messages API)│        Executor seam         │          │
        │  on the host   │   SdkExecutor (default)      │          │
        │                │   → Docker sandbox + Agent   │          │
        │                │     SDK → Anthropic API      │          │
        │                │   (or ManagedExecutor, hosted)│         │
        │                ▼                               ▼          ▼
        │           rebuild-from-source verify      datastore?  preview container(s)
        │           + acceptance (boots the app,    (agent's    on 127.0.0.1:<port>
        │            persistence_survives_restart)   choice)         │
        └──────────────────────── ledger.jsonl (append-only event stream) ──────────────┘
```

Verify is the trusted re-check: it rebuilds the executor's output **from source** in a clean
container (`--frozen-lockfile`), boots it, and runs the scope's acceptance checks
(HTTP `route_status`, Playwright `selector_present`, auth-aware multi-actor flows, and
`persistence_survives_restart`). Failures feed a bounded repair loop (cap 2).

### The system lane

`devagent build-system <prd.md>` wraps the single-run pipeline once per service. **The design
is decided ONCE**: the Architect's `SystemDesign` (service DAG + frozen contracts) is the only
scope authority — each sub-build gets a mechanically derived frozen scope, and both per-service
acceptance checks AND cross-service integration checks derive from the frozen contracts, so one
route can never be graded against two contradictory shapes.

```
PRD ─▶ architect ─▶ SystemDesign (service DAG + contracts) ─▶ [architect gate]
 ├─ per service, in dependency order (independent siblings concurrent · ONE shared budget):
 │      frozen scope ─▶ plan ─▶ build ─▶ verify      (the gated pipeline above, as a sub-run;
 │      datastore nodes skip the LLM build entirely — recipe image at bring-up)
 ├─ bring-up of the ACTUAL built targets on a per-run docker network
 │      · DATABASE_URL injected from design-level datastore deps · frontend config.json → live api
 ├─ cross-service E2E over real HTTP — the SAME derived checks ─▶ [integration gate]
 ├─ security verify (M24) — deterministic probes (mass-assignment, missing-authz, IDOR, ...)
 │      gate the run; LLM triage is advisory-only
 ├─ system repair loop (M23) — failing steps attributed to services, targeted re-invoke,
 │      fresh bring-up, full re-verify (bounded by DEVAGENT_MAX_SYSTEM_REPAIRS)
 └─ on SUCCESS the system STAYS UP as the preview · runs/<id>/system-report.json
    · git publishing (M7): each green service committed to the app's GitLab repo
```

**Persistence is the agent's decision** — the scope phase picks none / in-process SQLite / a
managed Postgres or Mongo datastore target per PRD. Verify holds every choice to the same bar:
`persistence_survives_restart` (write → restart the app while the datastore stays up → read
back). Deploy uses named volumes so preview data survives container restarts.

**Where it runs:** the agent, builds, verify, and previews are all local (your Docker); only
model inference goes to `api.anthropic.com`. The model weights never run locally.
`DEVAGENT_EXECUTOR=managed` flips the build itself to Anthropic's hosted sandbox — useful for
CI/shared runners with no docker-in-docker; pricier (session-hour charge on top of tokens).

**One-page visual overview:** [`docs/how-dev-agent-works.html`](docs/how-dev-agent-works.html).
Full design docs: [`docs/specs/`](docs/specs/).

### Modules

| Module | Job | Uses Claude? |
|---|---|---|
| `orchestrator.py` `tree.py` `budget.py` `ledger.py` `gates.py` `config.py` | harness: phase loop + recursive service tree, hard ceilings, audit ledger, deterministic gates, env-driven config | no |
| `schema.py` | pydantic `ProjectScope`/`Plan`/`SystemDesign` + contracts | no |
| `llm.py` | `generate_structured()` — Messages API forced tool-use → validated pydantic | **Messages API** |
| `phases/scope.py` `phases/plan.py` `phases/architect.py` | the brain: classify + clarify scope, task the plan, design the service DAG | **Messages API** |
| `executor.py` `phases/build.py` | the `Executor` Protocol seam; `BuildPhase` owns the build → verify → repair loop (cap 2) | via Executor |
| `executor_sdk.py` `sdk_runner.py` | arm A: contained Agent-SDK build; parallel per-target sessions (M12) | **Agent SDK** |
| `managed_executor.py` | arm B: builds on Claude Managed Agents, pulls the tarball back | **Managed Agents** |
| `verifier.py` `acceptance_runner.py` | rebuild-from-source + acceptance: HTTP/Playwright/auth-aware checks, restart-survival | no |
| `system_build.py` `contract_utils.py` `integration.py` | system lane: architect → sub-builds → bring-up → cross-service E2E; checks derived from frozen contracts; M23 repair loop | no |
| `security/` | M24 red-team: deterministic probes (gate) + LLM triage (advisory) | triage only |
| `design_diff.py` | M25 updates: mechanical prior-vs-new design diff → rebuild set + data fate | no |
| `gitops.py` | M7 publishing: lazy repo creation, per-green-service commits, finalize snapshot | no |
| `egress.py` `egress_proxy.py` | egress allowlist: internal network + CONNECT proxy (api.anthropic.com + npm only) | no |
| `deploy.py` `phases/deploy.py` `preview_server.py` | previews: datastore → backend → frontend bring-up, conn-URL injection, named volumes | no |
| `report.py` | self-contained `report.html` per run (phases, gates, cost, acceptance, preview URL) | no |
| `eval/` | M5 A/B harness: frozen fixtures, deterministic + blinded-judge + cost scoring | judge only |
| `adopt/` | M9 brownfield: survey → read-only mapping session → assemble (two gates) → rebuild-to-prove, into a `build-system`-shaped run dir | mapping only |
| `recipes/` | open recipe registry; external JSON manifests + declarative toolchain images (M11) | no |
| `channels/` | Feishu group webhook, outbound only | no |
| `operate/` | the chat service: reads a group, keeps the task list, carries out approved plans | no, Codex |

---

## Usage

### CLI

```bash
python -m devagent.cli run <prd.md>                # brain only: scope -> plan
python -m devagent.cli run --build <prd.md>        # + build -> verify -> repair -> preview URL
python -m devagent.cli run --answers answers.md <prd.md>   # re-run with clarification answers

python -m devagent.cli build-system <prd.md>       # multi-service system from one PRD
python -m devagent.cli build-system --repo <url> <prd.md>  # publish into an existing repo
python -m devagent.cli update-system <run_dir> <change.md> # apply a change to a prior system, in place

python -m devagent.cli adopt <repo>... [--out DIR] [--skip-map] [--title T]   # M9: adopt existing repo(s)

python -m devagent.cli eval examples/corpus.json   # M5 A/B eval harness (real builds, real tokens)

DEVAGENT_EXECUTOR=managed  python -m devagent.cli run --build <prd.md>   # hosted build arm
DEVAGENT_BUILD_MODEL=claude-haiku-4-5-20251001 python -m devagent.cli run --build <prd.md>
#   cheap model for test builds; brain model is separate (DEVAGENT_LLM_MODEL)
```

### Adopting an existing repo

`adopt` points dev-agent at a repo it did not build. It runs four stages:

1. **Survey.** A deterministic walk finds the service roots (Maven modules and node apps), the
   libraries, and every service no recipe fits. Maven modules are read from `<modules>`, and a
   module that is itself an aggregator is followed into its own modules. A module listed only in
   a profile is noted and not adopted. A node package with no `build` or `build:*` script is
   not a service. A repo with an `index.html` at its root and no Maven or node service and no
   library is one static site, unless a `package.json` beside it declares a framework or
   workspaces. A linked directory that leads outside the repo is not surveyed.
2. **Map.** One contained model session per service reads the source and returns a description
   and the API contract the service provides. The repo is mounted read-only. The session can
   use only the Read, Grep and Glob tools, and a call whose target resolves outside the repo is
   denied.
3. **Assemble.** The fragments are composed into a `SystemDesign` by deterministic code. Two
   gates apply: every surveyed service is in the design, and every contract in it has a
   producing service. A contract the system consumes but does not own is listed as an external
   dependency.
4. **Prove.** Each service's source is copied into the run dir and rebuilt with its recipe.
   The verdict is `proven`, `unproven` or `unmappable`.

The run dir has the shape of a `build-system` run: `design.json`, `services/<name>/out` (a copy
of the source), `ledger.jsonl` and `report.html`, plus `survey.json`. The source repo is never
written to. A `--out` inside a source repo, a source repo inside `--out`, or an `--out` that is
not empty is refused.

`report.html` is a human review gate. It lists unmapped services, recipe gaps, failed rebuilds
and contracts the system consumes but does not provide. Review it before treating the adoption
as a description of the system.

Give several repos to adopt them as one system. Two services with the same id are refused. A
service's id is its name in lower case with `_` read as `-`, so `Api` and `api`, or `my_api` and
`my-api`, collide.

`--skip-map` leaves out the mapping stage. Services are described from survey evidence and
marked NOT MAPPED. No tokens are spent and no source leaves the machine. Without it, mapping
uses Claude and needs `ANTHROPIC_API_KEY`; `DEVAGENT_ADOPT_ARM=deepseek` switches it to the
DeepSeek arm and needs `DEEPSEEK_API_KEY`. An unknown arm or a missing key is refused before
anything is created. A session that fails on one service marks that service NOT MAPPED and the
run continues.

Exit codes: 0 adopted (some services may be unproven or unmappable), 1 gate failed or no
services found, 2 bad input (including a repo that cannot be read or a run dir that cannot be
written), a bad mapping setup, or, with egress on, Docker missing or an egress proxy that cannot
be started or shared.

### Chat service

`devagent/operate/` works in a group chat. It answers questions about its repositories, keeps one
task list, writes changes as pull requests and changes a live server only through operations from a
fixed list. One person, the approver, agrees to a plan in the chat before it runs. Only a pull request
or a restart that the approver asks for can start at once, see "Run the service". You cannot start a
build from a chat today, that returns behind this service later. Design:
[`docs/specs/2026-12-29-dev-agent-operate-design.md`](docs/specs/2026-12-29-dev-agent-operate-design.md).

`channels/feishu.py` is a separate, optional group webhook. It only sends: the scope phase posts
its clarifying questions through it when `FEISHU_WEBHOOK_URL` is set.

#### Configuration file

One JSON file tells the chat service its Feishu app, its groups and what it may do. This example has
every key:

```json
{
  "app": {"id": "cli_example", "secret_file": "~/.config/dev-agent/app-secret"},
  "bot": {"id": "ou_helper", "name": "Helper"},
  "tenant": "tenant_example",
  "approver": {"id": "ou_sam", "name": "Sam"},
  "groups": {"oc_web": "Web team"},
  "other_groups": {"Support": "oc_support"},
  "data": "~/.local/share/dev-agent",
  "timezone": "Europe/Paris",
  "worker": {
    "command": ["/usr/bin/sudo", "-n", "-u", "worker", "/usr/local/libexec/dev-agent-worker"],
    "model": "gpt-example",
    "effort": "medium"
  },
  "repositories": [
    {
      "slug": "example/web",
      "branch": "main",
      "token_file": "~/.config/dev-agent/github-token",
      "readable": ["docs/", "services/"],
      "editable": ["services/"],
      "checks": {"services/": ["tests"]}
    },
    {
      "slug": "example/handbook",
      "token_file": "~/.config/dev-agent/github-token",
      "readable": ["guides/"]
    }
  ],
  "extensions": "~/.config/dev-agent/extensions.py",
  "limits": {
    "plan_hours": 24, "wait_days": 7, "check_minutes": 30, "keep_days": 30,
    "turns_per_task": 20, "turns_per_day": 60, "follow_up_minutes": 5, "pause_seconds": 10
  }
}
```

| Key | Holds |
|---|---|
| `app` | the ID of the Feishu app and the file with its secret |
| `tenant` | the `tenant_key` that Feishu gives for the approver, not the name of the organisation. Messages from any other tenant are dropped without a word |
| `bot`, `approver` | two different accounts, each with its ID (`ou_...`) as this app sees it and the name to show. Only the approver can approve |
| `groups` | the groups the bot reads: chat ID (`oc_...`) and name |
| `other_groups` | optional, the groups it can only send a message to: name and chat ID |
| `data` | the folder for the task list and the messages |
| `timezone` | decides when a day begins |
| `worker` | the command that starts the worker as its own user, with absolute paths, and the model. `effort` is `medium` if left out |
| `repositories` | what the worker can read: `readable` holds folders and single files. `branch` is `main` if left out. Exactly one repository has `editable`, the folders the worker can change. Each lies in a readable folder, and `checks` names the checks a change in it has to pass, as GitHub shows them on a commit. For GitHub Actions that is the name of the job |
| `extensions` | optional, see below |
| `limits` | optional, as is each value in it. The example shows the defaults, in this order: how long a plan can be approved, a plan waits for an answer, a pull request waits for its checks, and messages are kept, here and in what the model remembers. How many model turns a task and a day have. The small checks whether a message is meant for the bot have a limit of their own, three times that of the day. How long after a request and after its answer the bot needs no mention, and how long a person pauses before it reads what they wrote |

Feishu's API gives the IDs. Ask it with the token of this app, because every app sees other account
IDs: `im/v1/chats` lists the groups of the bot, `im/v1/chats/<chat ID>/members` the people in one
with their `tenant_key`, and `bot/v3/info` gives the account of the bot.

A path is absolute or starts with `~`, only `worker.command` takes no `~`. A folder in `editable`
and `checks` ends with `/`. The file holds no secrets, only the paths of the files that do. Those
belong to the user of the service and have mode 600. An error names the key, for example
`repositories[0].slug is missing`.

#### Extensions file

A Python file outside this repository says what the bot can look at and do on one installation. It
runs with every right of the service. It defines `build`, which gets the configuration file as it is
written, with every `~` and without what was left out, and the store with the task list. It returns
three parts:

```python
import subprocess

SERVICES = ("web", "worker")


def service(name: str) -> str:
    if name not in SERVICES:
        return f"There is no such service. Known: {', '.join(SERVICES)}"
    return subprocess.run(["systemctl", "--user", "is-active", name],
                          capture_output=True, text=True, timeout=10).stdout


class Restart:
    name = "restart_service"
    about = f"Restarts a service that is running. service: one of {', '.join(SERVICES)}."
    approval, words = "unless_approver", ("restart", "reboot", "重启", "重新启动")
    stage, limit, files = 2, 60, ()
    # its methods follow here: describe, check, before, run, verify, undo


def build(config: dict, store) -> dict:
    return {
        "operations": [Restart()],
        "looks": {"service": (f"Is it running? One of {', '.join(SERVICES)}", service)},
        "search_team": None,
    }
```

- `looks` run without approval, so they must only read. Each is a description for the model and a
  function that gets one text from the model and returns one. It needs a time limit, because one that
  hangs holds up every answer.
- `operations` change something. Each is an object with the members of `Operation` in
  `devagent/operate/operations.py`, among them when it needs approval and how it is undone. Its
  `about` tells the model in one or two sentences what it does and which arguments it takes. No two
  have the same name. `files` names the changed files that it carries out, for example the settings
  file that it puts in place. A plan with a change that none of its operations carries out is refused,
  because people would agree to something that never comes. `open_pull_request` takes every change.
  With `unless_approver` an operation runs at once when the approver orders it. The message has to say
  nothing but one of its `words` and the value of its argument, so choose names for that which people
  write. This works for an operation with exactly one argument, any other one always needs approval. No
  two operations have a word in common, because an order would mean either of them. An empty list of words
  means that any request of the approver will do.
- `search_team` is a function from a question to a text, or `None`. It must only return what the
  whole team can read.

What a function or an operation is asked for comes from the model. Look it up in a fixed list, as
above, before it becomes part of a command, a path or an address. What either returns can appear in
the chat, so it must never hold a key.

#### Run the service

`pip install -e '.[operate]'` installs what it needs.

```bash
python -m devagent.operate --config FILE check   # prints what it found, and what speaks against starting
python -m devagent.operate --config FILE serve   # runs the service, if nothing speaks against it
```

`check` also asks GitHub once for each repository, which finds a wrong name, branch or token. `serve`
does not, because an outage there is no reason to stay away. A wrong clock is only a line in its log.

`check` says how Feishu names the groups and the approver behind the IDs of the file. Compare them once:
with a wrong ID somebody else could approve, or the bot would read another group. A name that differs
does not keep `serve` from starting, because people rename groups. The approver should also write to the
bot in private once. After that it tells them there what goes wrong.

It needs two users on the machine. The service runs as the one that has the keys. The model runs as
the other one, which has none of these keys. The commands of the model have no network. Only
`devagent/operate/launcher.py` starts it there, and `worker.command` in the configuration file is how
the service calls that launcher. The settings of the launcher are in `/etc/dev-agent-worker.json`,
which only root may write. The text at the top of `launcher.py` says what belongs in it, among that
everything that the model must not reach. The launcher is a copy of its own, so install it again after
an update of this package. `check` names a copy of another version, and `serve` does not start with it.

The launcher ends a turn that takes more than 1 GB of the disk, or more than half of what is free
there. What other programs take does not count, unless the disk is nearly full. It deletes what a turn
leaves beside its files, also after a `stop`. When the files themselves take more than 500 MB, they are
deleted too, and the next turn gets new ones.

These messages take effect at once, also while the model works:

| Message | From | What happens |
|---|---|---|
| `stop` | the approver, also without a mention | nothing new starts, the model ends, every plan at work is taken back |
| `resume` | the approver, with a mention | it goes on. What had no answer by then has to be asked again. On a day without model calls left it gets them again, with `resume 7` task 7 gets them |
| `stop 7` | the approver or whoever asked for task 7 | the task is dropped and its plan taken back. A plan that is stuck is tried again, and its task stays on the list until that works |
| `approve 7a`, `reject 7a` | the approver | decides about plan 7a, `approve` as a reply to the plan does too. A plan that nobody approves within `plan_hours` expires, and the bot says so |
| `tasks` | everyone | the task list. A state or a word after it is a filter |
| `quiet` | everyone | for the rest of the day it reacts here only to mentions, to replies to it and to answers it waits for |

In a group everybody else has to mention the bot for these, or reply to it. The approver has to do
that only for `resume`, `tasks` and `quiet`. Whoever the bot has asked something has to mention it for
`tasks` and `quiet`, because as a reply such words can be the answer.

When the bot begins to work on a message, it looks in the chat again: at this one, at what the same person
wrote after it and at what of theirs is not finished. What was recalled by then does not count, and what
was changed counts as it stands then. When an answer is recalled before the work on it is done, its
question is open again. While the chat cannot be read, the bot can look at the message itself alone. A
request that was changed into `stop` stops everything, any other command has to be a new message. Once the work is done a change has no effect any more, and none on an
approval either: `stop 7` takes the work back.

The approver can also say `stop` to the bot in other words, for example "please stop", "stop task 7"
or "停一下". That does not count when the message mentions somebody else. A message that is only a yes
or a no and names or quotes a plan, such as "ok" as a reply to it, starts nothing. The bot answers
with the exact words, or says why this plan cannot be decided any more.

An approval counts only in plain words of the approver's own, written after the plan was shown or as a
reply to it. The answer names what was approved, so a wrong one can be stopped at once.

Opening a pull request needs none when the request comes from the approver, whatever its words are. An
operation of the extensions file, such as a restart, can be free too, but only for an exact order: a
message that says nothing else, for example "please restart web and mail now" or "重启 web". Every other
text about it becomes a plan to approve, also "web hangs, restart it", because "do not restart web",
"restart web tonight" and "restart mail" look much the same to a program. A quote and crossed out text
make it another text too. The plan has to hold exactly what was ordered: with a pull request or a question
beside the restart it needs approval. An order does not count when it was edited or recalled, when a part of
it was not said to the bot, when it replies to anything but a message of the bot itself or answers what
another program asked, or when the approver wrote something after it. For an hour after another program has
written to the approver through the same app it does not count either, unless it replies to the bot itself.
All this is looked at once more before the plan begins. If the order does not stand any more, the plan ends
and the bot says so, and while the chat cannot be read nothing begins. Two things are not looked at: what the
approver wrote before the order in a message of its own, such as "wait for Alex", and the message that a topic
began with when the order is written inside of that topic.

Both need approval all the same when the request is more than 30 minutes old, when the same
operation waits for approval in another plan, while an earlier plan of the task is at work or stuck, and
once somebody else had a turn in that conversation with the model. The report of a plan that needed no
approval begins with a fixed line that says so and names what was carried out. When such a plan has not
begun after 30 minutes, it ends, and the bot says so.

A plan that the approver rejects while the model works on the next one goes back to the model first, so
that the next one does not bring the rejected change again.

`stop` takes effect before it is saved, so it works even when nothing can be saved. Whoever's request
it cuts off in another chat gets one line that says so.

Whoever the bot asks something can answer without a mention until the task is closed, also in a message
to somebody else. Only a newer question to the same person takes the place of an older one. A question
that is part of a plan counts for `wait_days`. When somebody else closes the task first, the bot says that
no answer is needed any more. One message is the answer for one task. When more is open for the same person,
the bot says what, unless only other programs have asked them. It also says so when it cannot tell which
task was meant.

What another program posts through the same Feishu app is the bot's word too: people can quote it, and
whoever it mentions can answer in the same ways, for three days at most. The last three such posts count.
An answer ends the one that it replies to, otherwise the only one that is open. A notice that mentions
somebody counts as such a post too: until it is answered or three days old, each of their messages costs a
small check.

An answer that is read late counts only when nothing that was written since takes it back.

When the model or GitHub gives no answer, the work is not over. The bot says so once and tries again
by itself, after 5, 15 and 60 minutes and then every hour. Several requests take turns, so an outage
costs one call for each new message and one for each try. It gives up after a day, or after three
more failures while other work goes through. When it could not even find out whether a message is an
answer, it tries for the whole day. At the limit of a day it goes on the next day or after `resume`, at
the limit of a task after `resume 7`. It says when it gives something up, once for each question that it
had asked. Only then somebody has to ask again.

To end the process, send it SIGTERM, for example with `systemctl stop`. That is safe at any moment:
messages that are not finished, plans at work and awaited answers are in the data folder, and the
next `serve` goes on from there. A reply inside a topic is lost when it is written while no process
runs or the connection is dead, because Feishu does not list those. After more than a day without a
process the bot does not act on what is older than a day. It says so once, and whoever still needs
it writes again. Answers to its questions and to those of other programs, `stop` and `resume` count
for a week. So it reads all that somebody wrote who still has to answer, and what they ask for in it
needs approval. When the connection to Feishu is dead, the service reads the groups every two
minutes, and an hour after its start at the earliest it ends by itself with exit code 1, so let a
service manager start it again. A second `serve` on the same data folder does not start.

Every 30 seconds it writes `status.json` into the data folder, with the time, its state (`running`,
`paused` or `stopped`), the reason, and the number of open tasks and of plans that wait for approval.
Private tasks are not counted.

#### Task list on the command line

These commands read and change the task list of the chat, also while the service runs. Start them as
the user of the service, because `~` in the file is the home folder of whoever starts them:

```bash
python -m devagent.operate --config FILE tasks [filter]
python -m devagent.operate --config FILE task add <text> [--topic --who --state --private]
python -m devagent.operate --config FILE task change <number> [--what --topic --who --state --next]
```

`tasks` takes the filters of the chat: a state, or one or two words to look for. It also prints
private tasks, marked `(private)`, which the chat never shows in a group. `task add` prints the new
number. The task belongs to the approver and appears in the chat's list, unless `--private` is given.

The states are `planned`, `working`, `needs approval`, `waiting`, `done` and `dropped`. A task with
an open plan cannot be set to `done`. `dropped` takes the plan back.

### Git publishing (M7)

Set all three and every system build publishes to its own private GitLab project (created
lazily on the first green service; updates keep committing to the same repo):

```
DEVAGENT_GITLAB_URL=https://gitlab.example.com
DEVAGENT_GITLAB_TOKEN=<group access token, api scope, Maintainer>
DEVAGENT_GITLAB_GROUP=<group id or full path>
```

To publish into an **existing** repo on the same GitLab host instead, use
`build-system --repo <url>`. dev-agent branches off `develop` (or the default branch) as
`devagent/<app>-<id>` and never touches your branches.

Unset ⇒ publishing is off and the pipeline behaves exactly as before. Repo layout:
`services/<name>/` per service, `README.md`, `.devagent/` (prd, design + contracts, change
history). Publish failures never fail a build. `ledger.jsonl` records the repo's URL as a `repo`
event and a failure as `repo_error`. The token is injected per push from the environment and never
written to disk. **The repo is a one-way projection**: dev-agent writes it, never reads it —
direct pushes to `services/` are replaced by the next update (request changes through
`update-system` instead).

---

## Configuration

All knobs of the app builder are environment variables (see `config.py`; template in
`.env.example`). The chat service has [its own file](#configuration-file).

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | — (required) | pay-per-token key for all model calls |
| `DEVAGENT_EXECUTOR` | `sdk` | build arm: `sdk` (local Docker), `managed` (hosted), or `deepseek` (sdk arm via DeepSeek's Anthropic-compatible API) |
| `DEVAGENT_LLM_MODEL` | `claude-sonnet-5` | brain model (scope / plan / architect) |
| `DEVAGENT_BUILD_MODEL` | Agent SDK default | SDK build executor model (e.g. Haiku for test builds) |
| `DEVAGENT_MANAGED_MODEL` | `claude-opus-5` | managed-arm model |
| `DEEPSEEK_API_KEY` | — (deepseek arm only) | key for the deepseek build arm and for the `adopt` mapper's deepseek arm; brain phases still use `ANTHROPIC_API_KEY` |
| `DEVAGENT_DEEPSEEK_MODEL` | `deepseek-v4-pro` | deepseek-arm model (`deepseek-v4-pro` or `deepseek-v4-flash`) |
| `DEVAGENT_MAX_COST_USD` | `10` | hard $ ceiling per run; `0`/empty disables |
| `DEVAGENT_MAX_TOKENS` | `1000000` | runaway token ceiling per run |
| `DEVAGENT_MAX_SECONDS` | `1800` | wall-clock ceiling per run |
| `DEVAGENT_MAX_RETRIES` | `3` | shared retry budget across phases |
| `DEVAGENT_MAX_SYSTEM_REPAIRS` | `1` | system-lane repair-loop passes (own counter) |
| `DEVAGENT_BUILD_CONCURRENCY` | `3` | parallel per-target build cap: `min(targets, N)` |
| `DEVAGENT_EGRESS` | `1` | egress allowlist on build/verify containers (`0` disables) |
| `DEVAGENT_EGRESS_ALLOW` | api.anthropic.com + api.deepseek.com + npm | comma-separated allowlist **override** for the proxy |
| `DEVAGENT_ADOPT_ARM` | `claude` | `adopt` mapping arm: `claude` or `deepseek` |
| `DEVAGENT_M2_IMAGE` | `devagent-sandbox:m2` | sandbox/runtime image name |
| `DEVAGENT_RECIPES_DIR` | unset | directory of external recipe manifests (M11) |
| `DEVAGENT_RUNS_DIR` | `runs` | where run artifacts land |
| `DEVAGENT_PREVIEW_PORT` | free port | fix the preview port instead of picking one |
| `DEVAGENT_MANAGED_SESSION_HR_USD` | `0.08` | managed-arm session-hour rate folded into cost |
| `DEVAGENT_SESSION_HR_USD` | `2.0` | eval only: machine-hour rate for all-in cost normalization |
| `DEVAGENT_GITLAB_URL` / `_TOKEN` / `_GROUP` | unset | M7 publishing (all three required; unset = off) |
| `FEISHU_WEBHOOK_URL` / `FEISHU_SECRET` | unset | outbound group webhook (optional) |
| `SSL_CERT_FILE` | unset | combined CA bundle — a bare private CA breaks Feishu TLS (see Gotchas) |

## Testing

```bash
.venv/bin/python -m pytest -q                       # unit suite (no Docker, no tokens)
.venv/bin/python -m pytest -q -m docker             # containment + sandbox (needs Docker)
DEVAGENT_RUN_LIVE=1 .venv/bin/python -m pytest -q -m live   # live pipeline (spends tokens)
```

`DEVAGENT_REQUIRE_DOCKER=1` makes the containment suite **fail** rather than silently skip
when no Docker daemon is present (for CI).

## Sandbox image

The product runtime is the `devagent-sandbox:m2` image (node + Agent SDK + pnpm + Playwright);
the harness is just Python + a Docker daemon + an API key, so the loop runs anywhere Docker does.

```bash
sandbox/build.sh            # local: native-arch image into this machine's docker
REGISTRY=ghcr.io/<you>/devagent-sandbox sandbox/build.sh multiarch   # amd64+arm64, pushes
sandbox/build.sh recipes    # build external toolchain images from DEVAGENT_RECIPES_DIR manifests
```

---

## Limitations

- **Previews are local-only.** Deployed apps listen on `http://127.0.0.1:<port>` of the machine
  running the pipeline, so the URL only opens on that host. Public deploys / CI-CD are the open
  M8 milestone.
- **API key required.** All model calls are pay-per-token; Pro/Max subscription auth is not
  permitted for headless use. Typical single builds run $0.15–0.50 (Haiku) — multi-service
  systems more; the `DEVAGENT_MAX_COST_USD` cap (default $10) is the backstop.
- **Greenfield builds; adoption is the first slice of brownfield.** `build-system` scaffolds a
  fresh app from a recipe. `adopt` describes and rebuilds an existing repo but does not change
  it; editing adopted code and fitting existing CI are still open (M9).
- **Adopted services are rebuilt, not booted.** No acceptance probes run against them.
- **Adopt recipes are limited.** Built-in recipes cover Maven Spring Boot on Java 8, 11, 17, 21
  and 25 (chosen from the Java version the POM declares; an undeclared, unresolvable or
  unsupported version is a recipe gap), Vite with yarn or npm (a Vite app with a pnpm lockfile
  uses the existing `node-vite-react` recipe), and a static site (root `index.html`, no Maven or
  node service and no library). Everything else, including a node app with no lockfile, is
  reported as a recipe gap and the service is `unmappable`.
- **`update-system` on an adopted run dir is not supported yet**, for any service kind: the
  update architect is not shown the adopt recipes, the rebuild step uses its default image and
  does not fill the `{module}` placeholder, and recipe registry hosts are not allowlisted on that
  path.
- **A plain `http://` package mirror cannot be reached with egress on.** The egress proxy
  tunnels HTTPS only. The survey notes such a mirror and does not allowlist it.
- **While an adopt is running, other builds on the machine share its wider allowlist.** The
  egress proxy is shared, and an adopt starts it with its recipe registries and mirror hosts
  added. When the adopt finishes it restores the default list if no other build is attached to
  the egress network. After an adopt that was killed, the wider list stays until the next adopt
  finishes. Two adopts at once can narrow each other's allowlist, so run them one at a time.
- **Symlinks are copied, not followed.** A link that points outside its copied directory dangles
  in the copy, so a build that depends on it is reported `unproven`. A service directory that is
  itself a link is adopted only when it leads to a directory inside the repo.
- **Mapping sends source code to the model API.** The session reads the whole repo and sends
  what it reads to the model API. Adopt a repo you do not trust with `--skip-map`.
- **No URL intake.** "Clone this reference site" is designed-for but not built (reference-URL
  fixtures were deferred with M5's live run).
- **The A/B baseline hasn't been run.** Both executor arms are live-verified individually, but
  the M5 corpus eval that would pick a winner on data is a pending manual kickoff. The managed
  arm's Postgres/Mongo verify path is also not yet live-proven (SQLite is).
- **Schema-changing updates reset app data.** M25 updates preserve the datastore only when the
  `db_schema` contract is unchanged; migrations are a later milestone. `update-system` does not
  warn first. The ledger's `system_update_start` event records it as `schema_changed`.
- **Interactive OAuth/SAML consent can't be deterministically verified** — federated auth is
  verified against a mock IdP service; real-provider consent flows are flagged "not verified",
  never faked.

## Gotchas — read before operating

- **Never delete `runs/` while previews are up** — live preview containers bind-mount
  `runs/<id>/out`; cleaning the directory breaks running apps.
- **On success, a system build STAYS UP as the preview** — containers, volumes, and a per-run
  docker network remain. That's the product (the preview URL), but it accumulates:
  stopped/replaced runs are torn down, successful ones are not.
- **arm64 vs amd64:** a locally-built sandbox image on Apple Silicon is arm64-only and will
  silently fail to run on amd64 servers — use `sandbox/build.sh multiarch` (pushes to a
  registry; Docker limitation) when deploying elsewhere.
- **Private-CA forges and Feishu in one environment:** setting `SSL_CERT_FILE` to just your forge's
  private CA breaks Feishu's TLS — use a **combined** bundle (public CAs + private CA), as noted
  in `.env.example`.
- **Managed-arm costs compound on repairs:** each repair pass re-runs a full hosted session
  (tokens + session-hours). The SDK arm is the sane default on a Docker-capable host.
- **`DEVAGENT_EGRESS_ALLOW` replaces the allowlist** (it doesn't extend it) — include
  api.anthropic.com and the npm registry if you override.
- **The token ceiling counts are calibrated** — cache-read tokens are cheap and excluded from
  budget counting (`BuildResult.budget_tokens`); if you lower `DEVAGENT_MAX_TOKENS` below ~1M,
  multi-target builds will falsely abort.
- **GitLab tokens:** the M7 publisher needs a group access token with `api` scope and Maintainer
  role; the token is env-injected per push and never written to disk.

## Roadmap

| Milestone | What | Status |
|---|---|---|
| M5 | live A/B corpus run (sdk vs managed baseline numbers) | harness ✅ · live run pending |
| M8 | ops: CI/CD + deploy per project (generated `.gitlab-ci.yml` + k8s) | open |
| M9 | brownfield: operate inside existing repos, detect stack (Java/Maven), fit existing CI | `adopt` first slice ◐ ([spec](docs/specs/2026-08-19-dev-agent-m9-brownfield-adopt-design.md)) · editing adopted code, existing CI open |
| M13 | team rollout (~10 users): concurrency, per-user isolation, shared service | open |
| M18/M19 | checkpoint/resume for days-long runs; mutable contracts / renegotiation | open |
| M22 | eval as change-gate: ledger telemetry + corpus replay before prompt/model changes | open |
| M26 | production-bug capture → GitLab issues → confirm-first fix | design ✅ ([spec](docs/specs/2026-07-16-dev-agent-m26-prod-bug-capture-design.md)) · designed inside the removed Feishu listener, moves to the chat service |
| chat service | read a group, keep a task list, do approved work, then take build requests again | service ✅ ([spec](docs/specs/2026-12-29-dev-agent-operate-design.md)) · build requests open |

## Continuing development

- **Read the design docs first** — every milestone has a spec in [`docs/specs/`](docs/specs/),
  authored here. The [CHANGELOG](CHANGELOG.md) records what each live run proved and which
  calibration fixes it forced — read it before re-tuning budgets, gates, or prompts.
- **The invariants to preserve:** control flow is code, never the model; every phase is followed
  by a deterministic gate; executor claims are re-verified from source; the system design is
  decided once and checks derive from its frozen contracts; only deterministic probe findings
  gate (LLM triage is advisory).
- **Extending:** new stacks/languages are recipe manifests (`DEVAGENT_RECIPES_DIR`, M11 — no
  code changes); new auth styles are dispatch-table entries; a new build backend is one
  `Executor` implementation behind the seam.
- **Tests mirror the cost model:** unit (free) → `-m docker` (local containers) → `-m live`
  (real tokens, opt-in via `DEVAGENT_RUN_LIVE=1`). CI should set `DEVAGENT_REQUIRE_DOCKER=1`.
