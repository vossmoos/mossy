# Mossy

> Ship agents by writing skills, not framework code.

Mossy is a ready-to-run agent with a tiny core and a powerful skill engine inside. You don't learn a Mossy API — you write **skills** in the open agentic `SKILL.md` format and the agent picks them up. Install it, run it, and extend it by dropping a Markdown file.

- **Skill-first.** Every new behavior is a skill folder — a `SKILL.md` in the open agentic skills format, plus any scripts or assets the skill needs. No bespoke API to memorize.
- **Tiny core.** A few hundred lines of Python on top of [`pydantic-ai`](https://github.com/pydantic/pydantic-ai). You can ignore it and just write skills.
- **Works out of the box.** Worker, queue, CLI chat, and HTTP API are already wired up. Run `python main.py` and you have an agent.
- **Extensible channels.** CLI, HTTP, AG-UI (SSE web chat), web chat (`/ui`), an adaptive UI (`/aui`, chat + skill-driven widget panel), Slack (Socket Mode), MCP (`/mcp`, `ask_mossy` for Claude Desktop/Code), A2A (`/a2a`, for other agents), and Microsoft Teams ship in the box. Add Telegram or any other connector as a module under `mossy/channels/` — anything that produces an `Envelope` plugs into the same inbox.
- **Adaptive UI.** Skills can render interactive widget boxes next to the chat — cards, tables, progress, logs, documents — with zero frontend changes per skill. See below.
- **Team-ready.** Agents enqueue work for each other, set priorities, and chain tasks across any channel.

---

## Core concepts

A handful of small pieces, each doing one thing.

- **Runtime** (`mossy/runtime/core.py`) — the heart. Owns the inbox, the queue, the worker agent, the duty sentinel, and the task lifecycle.
- **Task & Envelope** (`mossy/runtime/models.py`) — typed units of work, with `Priority` (`INTERRUPT → IDLE`), `depends_on`, `dedupe_key`, and a structured `result`.
- **Skills** — packaged system skills live in `mossy/skills/<name>/`; downloadable or user-provided skills live in `skills/<name>/`. Each skill is a `SKILL.md` with YAML frontmatter, plus any helper scripts (e.g. `scripts/*.py`) or assets the skill calls. The worker discovers both roots, picks the relevant skill, loads its instructions, and runs the bundled scripts when told to.
- **Duties** (`mossy/duties/`) — a living **sentinel loop**: it runs for as long as Mossy does, and is how the agent starts work on its own. Each pass calls `check()` (cheap, no LLM). If a duty wants work, it enqueues `evaluate_duty`; `evaluate()` runs Python and may enqueue a **goal**. The worker resolves goals with skills, same as chat or HTTP. `dedupe_key` keeps a window from being queued twice. User duties live in repo-root `duties/`.
- **Capabilities** (`mossy/capabilities/`) — toolsets exposed to agents through skills: `system-queue` (enqueue, cancel, inspect tasks), `worker-state` (record results, follow-ups), `mossy-personality` (always-on identity and tone instructions loaded from root `MOSSY.md`), `skill-manager` (install/remove skills from a repository, CLI only), and the dynamic `skills` capability.
- **Channels** (`mossy/channels/`) — input/output surfaces:
  - `cli/chat.py` — interactive terminal agent with conversation history.
  - `http/app.py` — FastAPI endpoints (`/run`, `/status/{id}`, `/queue`, `/health`).
  - `agui/app.py` — AG-UI protocol over SSE for web chat clients (`POST /agui`). See `mossy/channels/agui/README.md`.
  - `web/app.py` — self-contained browser chat page (`GET /ui`) streaming from the AG-UI endpoint.
  - `aui/app.py` — adaptive UI (`GET /aui`): chat plus a skill-driven widget panel. See `mossy/channels/aui/README.md`.
  - `slack/app.py` — Slack Socket Mode bot that replies to `@`-mentions in channels and DMs, with per-thread in-memory history. See `mossy/channels/slack/README.md` for setup.
  - `mcp/app.py` — MCP Streamable HTTP server (`/mcp`) exposing `ask_mossy` so Claude Desktop/Code can talk to Mossy like web chat. See `mossy/channels/mcp/README.md`.
  - `a2a/app.py` — A2A endpoint (`/a2a`) where other agents discover Mossy and ask it questions, read-only by default. See `mossy/channels/a2a/README.md`.
  - `teams/app.py` — Microsoft Teams Bot Framework endpoint (`POST /api/messages`), an optional install. See `mossy/channels/teams/README.md`.
- **HITL** (`mossy/hitl/`) — a task can wait for a person's approval before it enters the queue. The request is stored in DuckDB, shown in a **medium**, and released by a duty once approved. The core registers no medium; a repo does that in repo-root `hitl/`. See [Human approval](#human-approval-hitl).
- **Autonomous follow-ups** — when a task finishes, `think_next` can chain a follow-up goal or run an idle housekeeping task. Disable with `PLATFORMER_DISABLE_AUTONOMOUS=1`.

That's the whole platform. Everything else is a skill.

---

## Install

Requires Python 3.11+. Mossy uses OpenAI by default, but model names are passed to Pydantic AI, so you can use any supported provider in Pydantic AI's `provider:model` format.

```bash
git clone <your-fork-or-this-repo> mossy
cd mossy

python -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt

cp .env.example .env
# then edit .env and set OPENAI_API_KEY=sk-... for the default OpenAI model
```

To use another Pydantic AI-supported provider, set `PLATFORMER_SKILL_MODEL` and `PLATFORMER_CLI_MODEL` in `.env`, for example `anthropic:claude-...` or another provider/model string supported by Pydantic AI.

## Run

From the repo root:

```bash
python main.py
```

This starts everything at once:

- the **runtime** (inbox + worker loop + duty sentinel),
- the **HTTP API** on `http://127.0.0.1:8765`,
- the **CLI chat** on stdin.

Useful flags:

```bash
python main.py --no-http        # just the CLI + runtime
python main.py --no-cli         # headless: HTTP only
python main.py --no-slack       # disable the Slack channel
python main.py --no-agui        # disable the AG-UI web chat endpoint
python main.py --no-aui         # disable the adaptive UI channel
python main.py --no-mcp         # disable the MCP endpoint (ask_mossy)
python main.py --no-a2a         # disable the A2A endpoint
python main.py --no-teams       # disable the Teams endpoint
python main.py --no-duties      # disable the duty sentinel loop
python main.py --port 9000      # change HTTP port
```

Slack starts automatically when both `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` are set in `.env`. Setup steps (creating the Slack app, scopes, tokens) live in `mossy/channels/slack/README.md`.

Connect Claude (Desktop or Code) to the MCP channel while Mossy is running. Setup: `mossy/channels/mcp/README.md`.

Submit work over HTTP:

```bash
curl -X POST http://127.0.0.1:8765/run \
  -H 'content-type: application/json' \
  -d '{"payload": "Summarize today's queue and tell me what's pending."}'
```

---

## Adaptive UI: skill-driven widgets (`/aui`)

Open `http://127.0.0.1:8765/aui` for a chat with an **adaptive side panel**. Skills render interactive widget boxes next to the conversation — no frontend work per skill: the skill's `SKILL.md` tells the agent what to show, the agent calls the generic `panel_*` tools, and the panel updates live over the same SSE stream. Buttons send messages back into the chat, so every action also works by typing it — the same skills run unchanged on `/ui`, CLI, and Slack, where the panel simply doesn't exist.

Six widget types cover the vocabulary:

1. **`card_grid`** — entity teasers with a detail popup and action buttons per card.
2. **`table`** — compact tabular data: columns and rows.
3. **`markdown`** — free-form formatted text, summaries, notes.
4. **`progress`** — status line with a progress bar for long-running work, updated in place.
5. **`log`** — a streaming console for live output, appendable line by line.
6. **`document`** — a shared file such as a generated PDF report, with Open/Download buttons.

Skill-authoring contract, JSON schemas, and worked examples: `mossy/channels/aui/README.md`.

---

## Quick example: chat with Mossy from the CLI

Start it:

```bash
python main.py
```

You'll see:

```text
Mossy CLI — chat mode. Use /quit to exit.
```

Now ask a simple question:

```text
> what skills can you use?
I can load system skills from mossy/skills, plus any extended skills from skills/.
System skills include echo, planner, system-queue, and filesystem.

> /quit
bye.
```

The CLI chat is the fastest way to try Mossy. For background work, the **worker** picks tasks off the queue and resolves them with skills. The same tasks are visible at `GET /queue` and `GET /status/{task_id}`.

---

## Add your own skill

A downloadable or user-provided skill is a folder under the repo-root `skills/` directory containing a `SKILL.md` and, optionally, any helper scripts or assets it needs:

```text
skills/weather/
├── SKILL.md
└── scripts/
    └── fetch_forecast.py
```

`SKILL.md` describes when to use the skill and how to use the scripts:

```markdown
---
name: weather
description: Use this skill when the user asks about the weather.
---

# Weather

## When To Use This Skill
Use whenever the user asks about current or forecast weather.

## Instructions
1. Ask for a city if none is given.
2. Run `scripts/fetch_forecast.py` with the city to get the forecast.
3. Return a one-sentence summary based on the script output.
```

See the built-in `mossy/skills/filesystem/` system skill for a working example that bundles `SKILL.md` with a `scripts/` folder.

Restart (or rely on auto-reload) and the worker will discover the skill on the next task. That's the whole extension model.

---

## Install skills from a repository

Besides hand-authoring skills, Mossy can pull them from a Git repository straight from the CLI chat. The **skill-manager** capability adds two verbs to the interactive CLI:

```text
> install skill weather
Skill 'weather' installed at skills/weather. It is wired to the agent and
available from the next message.

> delete skill weather
Skill 'weather' deleted. It is un-wired from the agent and gone from the next message onward.
```

- **`install skill <name>`** clones the configured skills repository, takes the top-level folder named `<name>` (which must contain a `SKILL.md`), and (re)creates it at `skills/<name>`. Install is always a clean replace: an existing `skills/<name>` is removed first, then copied fresh.
- **`delete skill <name>`** removes `skills/<name>`.
- **`list skills available for install`** clones the repository and lists every installable skill (each top-level folder with a `SKILL.md`), with its description and whether it's already installed.
- **`list skills enabled`** lists the skills currently installed under `skills/` (the ones wired to the agent).

```text
> list skills available for install
weather  — Use this skill when the user asks about the weather.  (installed)
jira      — Triage and comment on Jira issues.

> list skills enabled
weather  — Use this skill when the user asks about the weather.
```

Both take effect on the **next** message — the `skills/` directory is re-scanned before every run, so installing wires the skill to the agent and deleting un-wires it. No code changes or restart needed.

### Point it at your own repository

By default Mossy installs from a sample repository. Set your own in `.env` so your team installs from your catalog:

```bash
# .env
MOSSY_SKILLS_REPO=https://github.com/your-org/your-skills   # public or private
MOSSY_SKILLS_REPO_REF=main                                  # optional branch/tag/commit
```

Private repositories authenticate with the same `GITHUB_PERSONAL_ACCESS_TOKEN` used by the GitHub capability. Each top-level folder in the repo is an installable skill (a folder plus its `SKILL.md`), addressed by its folder name.

---

## Duties

A **skill** is how a task is resolved. A **duty** is autonomous work: Mossy decides to put a task on the queue with no inbound message (chat, HTTP, and Slack still enqueue from the outside).

The **sentinel loop** runs for the life of the process — a permanently repeating loop, not a one-shot schedule. Each pass is not an LLM call.

1. **`check(now)`** — should this duty start work on this pass? If yes, enqueue `kind="evaluate_duty"`.
2. **`evaluate(payload, runtime)`** — Python only (count, filter, fetch). No skill, no model. Return `[]` to stop, or enqueue `kind="goal"` tasks.
3. **Worker** — each goal is a normal queue item. The worker picks a skill and runs it, same as any other task.

`dedupe_key` (for example `ops_digest:2026-08-19`) means that window is queued at most once per process. The queue is in-memory, so a restart can fire again.

Framework: `mossy/duties/`. User duties: a Python module under repo-root `duties/` with `@register`. Restart after adding a file.

### Example: ops digest

Ships **inert**. When enabled, once per day:

- `duties/ops_digest.py` — `check()` at `OPS_DIGEST_HOUR_UTC`; `evaluate()` counts pending / running / failed / done and enqueues a goal that already contains the line.
- `skills/ops-digest/` — the worker prints that line to stderr.

```text
Mossy ops 2026-08-19: 2 pending, 1 running, 0 failed, 14 done
```

```bash
# .env
OPS_DIGEST_ENABLED=true
OPS_DIGEST_HOUR_UTC=13    # 0–23 UTC, default 13
```

Turn the sentinel loop off with `--no-duties` or `PLATFORMER_DISABLE_DUTIES=1`.

### Write a duty

```python
from mossy.duties.base import Duty, EnqueueRequest, register

@register
class Ping(Duty):
    name = "ping"

    async def check(self, now):
        if now.minute != 0 or now.second >= 8:
            return []
        hour = now.strftime("%Y-%m-%dT%H")
        return [EnqueueRequest(
            kind="evaluate_duty",
            payload={"duty": self.name, "hour": hour},
            dedupe_key=f"ping:{hour}",
        )]

    async def evaluate(self, payload, runtime):
        hour = payload.get("hour", "")
        # hardcoded work here, then enqueue a goal (or return [])
        return [EnqueueRequest(
            kind="goal",
            goal=f"Print a one-line ping to stderr for {hour}.",
            dedupe_key=f"ping:print:{hour}",
        )]
```

The goal text should match a skill description so the worker selects that skill.

---

## Human approval (HITL)

A task that must not run without a person's say-so is stored instead of queued, and enters the queue only once approved.

1. **Submit** — `runtime.submit_for_approval(envelope, dedupe_key=...)` stores the task in DuckDB, opens it in a medium and does **not** queue it. A pending request with the same `dedupe_key` is returned instead of opening another. Agents reach this through the `request_approval` tool. The queue worker sends its active task. In a chat (CLI, Slack, Teams) there is no active task, so the agent writes it: the text is stored and shown to the approver exactly as written, and who asked and where come from the channel. Who asked is the caller ids, unless the channel passes a visible name as `requester`.
2. **Review** — the `hitl_review` duty looks once a minute while anything is pending. `check()` reads the clock and the local file; every call to the medium is in `evaluate()`.
3. **Decision** — approved: the stored task enters the queue unchanged, with the decision in `context["hitl"]`. Rejected or cancelled: the stored task is never queued. The agent gets a task with the request id, its short summary, the decision and the comment, and none of the stored task's own words.

A **medium** is where people decide. Three operations, registered like a duty, in a Python module under repo-root `hitl/`:

```python
from mossy.hitl import Decision, Medium, register

@register
class Paper(Medium):
    name = "paper"

    async def open(self, request):        # show it to a person; return the medium's id
        ...
    async def check(self, external_id):   # Decision("pending" | "approved" | "rejected" | "cancelled", by=..., comment=...)
        ...
    async def cancel(self, external_id):  # withdraw it
        ...
```

One medium comes with the core, unregistered: `FreshdeskPrivateNotes` (`mossy/hitl/freshdesk_private_notes.py`). The request is a private note on a Freshdesk ticket, and an agent decides by answering in that note's thread with a mention of Mossy's user and "yes" or "no". It needs `FRESHDESK_DOMAIN` and `FRESHDESK_API_KEY`, and a Freshdesk user for Mossy that nobody else works with. To use it, register it in `hitl/`; subclass it to change the words or the language:

```python
from mossy.hitl import register
from mossy.hitl.freshdesk_private_notes import FreshdeskPrivateNotes

register(FreshdeskPrivateNotes)
```

The core registers no medium, so without one there is no tool and the duty does nothing. Requests live in `MOSSY_DUCKDB_PATH` (default `data/mossy.duckdb`) and survive a restart while pending. The queue is in memory: a task already released and not yet run is lost on a restart, like any queued task. The duty needs the sentinel loop, so `--no-duties` leaves requests unreviewed. Nothing delivers a decision to the conversation a request came from: the origin (channel and conversation) is stored with the request, and no channel can yet be asked to post to it.

---

## Running in production

- **Parallel work.** `PLATFORMER_WORKER_CONCURRENCY` sets how many tasks run at once (default 1).
- **A budget per task.** A queued task may carry `context["budget"]` with `requests`, `tool_calls` and `total_tokens`; `POST /run` takes the same object as `budget`. Fields it leaves out take `PLATFORMER_TASK_REQUEST_LIMIT`, `PLATFORMER_TASK_TOOL_CALLS_LIMIT` and `PLATFORMER_TASK_TOKEN_LIMIT`. A task that goes over fails with `result.budget_exceeded`; a finished task reports what it spent in `result.usage`. A follow-up inherits its parent's budget. Chat channels are unaffected.
- **A narrower worker.** `PLATFORMER_WORKER_EXCLUDE_SKILLS=shell,filesystem` keeps those tools from the worker that runs queued tasks unattended. Chat channels are unaffected.
- **Slow scripts.** `SKILL_SCRIPT_TIMEOUT_SECONDS` sets the limit for one script (default 90).
- **Reproducible installs.** `pip install -c requirements.lock -r requirements.txt` installs the exact tested versions. After changing a requirement, regenerate the lock with `uv pip compile --universal requirements.txt requirements-teams.txt -o requirements.lock`.

### Per-user skill access

```bash
# .env
MOSSY_SKILL_ACCESS="billing=U012ABC,00000000-aaaa-bbbb-cccc-000000000000;shell=U012ABC"
```

A named skill is limited to those callers, and enforced in code rather than in the prompt: other callers don't get the skill or any capability gated on it. Tasks a caller queues keep that caller's access.

| Where the request comes from | Who it counts as |
|---|---|
| Slack, Teams | The caller's id: the Slack user id, or the Teams AAD object id or channel id |
| Web chat, AG-UI, MCP | Anonymous, because one shared key identifies no one: restricted skills are withheld |
| CLI, duties, `POST /run` | A trusted operator: nothing is withheld |

So set `MOSSY_API_KEY` wherever `/run` is reachable. Restrict `shell` too, because a shell can run any skill's scripts directly. People in the same Slack or Teams thread share its history, so they can read what a restricted skill already answered there.

### Per-channel skill options

Each chat channel reads its own variables; the prefix is `SLACK`, `TEAMS`, `MCP` or `AGUI`.

| Variable | Effect |
|---|---|
| `<CHANNEL>_ALLOW_SKILLS` | Comma-separated skills this channel may use (default: all) |
| `<CHANNEL>_DIRECT_SCRIPTS` | `true` puts each `SKILL.md` in the instructions and leaves only `run_skill_script`, for faster replies. Use it with a short allow list and skills that don't need their resource files. Skills are read once, so restart after changing them. |
| `<CHANNEL>_MAX_SCRIPT_RESULTS` | Caps the script arguments `n`, `limit`, `top_k` and `max_results` when the model passes them |

---

## Added capabilities

These do nothing until their variables are set.

| Capability | What turns it on |
|---|---|
| `jira` — gains `create_issue` | `JIRA_SITE`, `JIRA_USER_EMAIL`, `JIRA_API_KEY`, `JIRA_SPACE_NAME` |
| `wrike` — read-only: `get_task`, `get_task_comments` | `WRIKE_TOKEN` |
| `mcp` — tools from external MCP servers, e.g. Myco | `MOSSY_MCP_SERVERS`, `MOSSY_MCP__<NAME>__URL` |

## Connected MCP servers (Myco)

Mossy can take tools from any MCP server over Streamable HTTP. The main one is
[Myco](https://github.com/vossmoos/myco): one endpoint with the company's SaaS tools and its
memory ([etchmem](https://github.com/vossmoos/etchmem)), each curated and permission-checked.

```bash
# .env
MOSSY_MCP_SERVERS=myco
MOSSY_MCP__MYCO__URL=http://myco:8080/mcp
MOSSY_MCP__MYCO__TOKEN=<this agent's Myco key>   # sent as Authorization: Bearer
```

- Each server is gated on a skill, `mcp` by default (`MOSSY_MCP__<NAME>__SKILL`), so channel
  allow lists, `PLATFORMER_WORKER_EXCLUDE_SKILLS` and `MOSSY_SKILL_ACCESS` narrow it like any
  other capability.
- `MOSSY_MCP__<NAME>__HEADERS` (JSON) adds headers, `__TOOL_PREFIX` prefixes tool names,
  `__TIMEOUT` sets seconds per request (default 30). Add more servers with more names.
- A server that is down or refuses the key contributes no tools to that run; the chat goes on.
- Behind Myco, Mossy is one agent: every call runs as that agent's service user in Myco's
  `users.yaml`, and Myco decides which tools and scopes it sees. Mossy does not forward a
  person's SSO token yet (connections are shared between runs; a per-user header needs a
  connection per run).

The `mcp` skill tells the model how to treat Myco's answers (a refusal is a decision; redacted
fields are permissions). The `memory` skill tells it when to recall before answering and what
to remember afterwards, using Myco's `memory_*` tools. Jira, Wrike, Freshdesk and GitHub keep
working as before; when Myco offers the same service, the `mcp` skill prefers Myco's tools.
