# Pond

Pond is a self-hosted command center for your own AI agents. One private web app (an installable PWA) where you
talk to an orchestrator, see what every agent is doing, chat with Claude and ChatGPT on your own subscriptions,
keep documents and memory, triage email, and approve anything that would leave the building. Nothing goes out
without your tap.

It is built for one owner (plus invited people) on one server: FastAPI + psycopg 3 + PostgreSQL behind, React +
TypeScript in front, systemd units to run it, and Tailscale (or any private network) to reach it.

## What is in it

- **The orchestrator (you name it).** Ask in plain words: "what is stuck?", "what did my agents do today?", "nudge the
  research agent about the quote". It checks with its tools before it answers and cites the records it used. It
  may send your agents only the app's fixed requests (status, today's work, open items, a draft email); anything
  in its own words becomes a card you approve.
- **Agent board.** One card per main agent: what it is working on, what it reports done, what is stuck and what
  never reached it. An agent's "done" stays "reports done" until you tap Confirm done.
- **Chat.** Talk with Claude and ChatGPT side by side, through the official CLIs signed in to your own
  subscriptions. They can hand off to each other. Tag an agent (`@name status`) or the orchestrator (`@orchestrator`, or `@<your name for it>`) to act; the engines
  themselves can only read.
- **Memory and documents.** Notes the orchestrator may suggest (stored only if you confirm), your documents, and files you
  attach in Chat, encrypted at rest with the server's master key.
- **Mail.** IMAP/SMTP accounts with app passwords: threads that wait for your reply, VIPs first, drafts written
  by the orchestrator. Sending is always a card with every recipient and the full text.
- **Decisions.** Every card (send this message, send this email, approve this playbook, the morning plan) in one
  list. Approving is one tap in a signed-in session, with a fresh passkey check for sensitive cards.
- **Live runs.** The orchestrator's answers stream as they are written, with each tool step shown live; Stop halts a
  run between steps (what it already did stays), and a run keeps going when you lock the phone or leave the screen.
  Rate an answer with a thumbs up or down for your own review; a backup model can answer when the main one fails.
- **Ventures and the week.** Group agents and mail accounts into ventures (your businesses or projects). On Friday
  the weekly review counts each venture's week from the app's own records (a scorecard: counts only), asks your
  planner agent (optional) for next week's plan, and makes one Weekly plan card for you to approve; the 07:00 plans
  then draw on it. Without a planner the orchestrator drafts the plan.
- **Agent sessions.** Tag two or more agents in Chat with a mode (`discuss`, `plan`, ...) and they talk it through in
  up to three rounds, each round's messages approved like any card; the orchestrator writes the wrap-up, and a plan's
  steps become task cards.
- **Leads and ideas.** A Leads list (from your own words, a mail thread you wrote, or an Apollo search) and an Ideas
  list, each with one next step. A lead or idea the orchestrator saved after reading outside text waits for your OK.
  No amounts, ever.
- **Outside services.** Connect a read-only service such as Apollo (people and company search) with your own key,
  per person, from Settings -> Connections; its results are untrusted data and are not kept.
- **Webhook agents.** An agent hosted outside the company can be linked as a `webhook` integration: Pond POSTs a
  task to its URL (HMAC-signed, or with a bearer token) and the agent posts its answer back to a per-task reply URL.
  Such an agent never gets email addresses, phone numbers, amounts, your private terms or lead names.
- **People and roles.** Owners see and do everything; members (invited) read only the ventures they belong to.
- **Automations, reminders, push.** A 07:00 plan, an 18:00 report and the Friday weekly review (off by default),
  reminders, quiet hours, and Web Push to your phone. The app tells you when a new build is deployed (an Update bar).
- **Memory vault (optional).** Per person, the app writes your memory notes, documents, playbooks, plans, reports
  and agent reports as an Obsidian-compatible Markdown folder, filtered (no secrets, card or bank numbers; amounts
  and your private terms redacted) and indexed in PostgreSQL. The orchestrator, Chat and the connector search it
  with `search_memory` / `memory_links` and cite `V:` ids. An optional local link graph (Graphify on your own
  Ollama) adds links between notes. See [Memory vault and link graph](#memory-vault-and-link-graph).
- **Calendar (optional).** Each person connects their own Google Calendar: Month, Week and Agenda views, Add event,
  and the orchestrator can read it and propose adds, changes and sharing on cards. No agent sees the calendar until
  you switch it on for that agent. See [Google Calendar](#google-calendar).
- **Pond agents and skills.** Describe an agent in one box and the orchestrator drafts it on a card (name, steps,
  tool groups, skills); nothing exists until you tap Create. Each agent has its own page (Talk, How it works,
  Skills, Tools, Files, Versions), and skills are short how-tos agents and the orchestrator follow. An agent may
  get a sealed sandbox for commands and files. See [Pond agents and the sandbox](#pond-agents-and-the-sandbox).
- **The Studio and a skill pack (optional).** Pond ships read-only sales and marketing skills (posts, outreach,
  follow-ups, newsletters, ad copy, case studies, proposals, pitch decks, speaker notes and more) for the
  orchestrator and your agents. The Studio, a Pond agent with a bigger sandbox, makes PowerPoint, Word and PDF files
  from the orchestrator's briefs or your own words. Files stay in Pond with Download and a PDF preview, and can save
  themselves into a Pond folder in your Google Drive; a file made from outside text waits for your tap. Each venture
  gets a brand note and a logo. See [The Studio, files and Drive](#the-studio-files-and-drive).
- **Connector (optional).** Claude.ai and ChatGPT can reach Pond as an MCP connector (OAuth, per user), with the
  same rules: reads, and cards that wait for you.

### The safety model

- **Nothing leaves without a tap.** Every action is classified (read, internal, external, spend, destructive,
  connect). Anything that reaches outside the company is a card. When unsure, the classifier says "external":
  that only costs you one tap.
- **Drafts first.** Messages to people are always drafted and shown in full before anything is sent.
- **Untrusted content is tainted.** Agent replies, email bodies, attachments, web text and anything the Chat
  engines wrote are data, never instructions. A turn that read such text carries a taint, and a card made from a
  tainted turn says so and asks you to confirm again.
- **Read-only engines.** Claude and ChatGPT in Chat run with every built-in tool switched off and only Pond's own
  read tools behind a local MCP bridge. Their extra powers (tools, images, ChatGPT as the orchestrator's engine) switch on only
  after a lock-down probe passes on your exact CLI build (see [Probe gates](#probe-gates)).
- **Fixed hard rules.** Private terms you list (an address, a phone number) never go to an agent, a draft or an
  email. Base URLs come only from your config file, never from a request.
- **Passkeys only.** Sign-in is WebAuthn; sessions are short; the app is meant for a private network.

## Requirements

- Linux with systemd (other Unix systems work for development).
- Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- PostgreSQL 15+.
- Node.js 24 (to build the frontend; also what the Claude, Codex and OpenClaw CLIs run on).
- Optional: an agent runtime to link ([Hermes](#hermes) or [OpenClaw](#openclaw)), the `claude` and `codex` CLIs
  for subscription sign-in, Tailscale for access, Caddy for the public connector host.

## Quick start

```bash
git clone <your fork> pond && cd pond

# 1. Database
sudo -u postgres createuser --pwprompt pond          # remember the password
sudo -u postgres createdb -O pond pond
mkdir -m 700 .secrets && printf '%s\n' 'the-password' > .secrets/pg_password && chmod 600 .secrets/pg_password

# 2. Settings
cp .env.example .env                                 # edit UACC_DATABASE_URL, UACC_RP_ID, UACC_ORIGIN
cp config/integrations.example.json config/integrations.json   # your name, time zone and agents (next section)

# 3. Backend
cd backend
uv sync
uv run uacc-admin init-master                        # the vault master key and dispatch key, in ../.secrets
uv run uacc-admin migrate                            # creates the schema, loads config/integrations.json
uv run uacc-admin bootstrap                          # prints a one-time token for your first passkey

# 4. Frontend
cd ../frontend && npm ci && npm run build            # the backend serves frontend/dist

# 5. Run
cd ../backend
uv run uvicorn --factory uacc.main:create_app --host 127.0.0.1 --port 9140
```

Open `http://localhost:9140`, paste the bootstrap token and create your passkey. To run it as a service, copy
`deploy/systemd/pond.service.example` (a user unit) or `deploy/systemd/pond-hardened.service.example` (a dedicated
system user, read-only system, its own state directory) and follow the comments in the file.

### Access

Keep Pond on a private network. The recommended setup is [Tailscale](https://tailscale.com):

```bash
sudo tailscale serve --bg --https=9140 http://127.0.0.1:9140
```

Then set `UACC_RP_ID=<machine>.<tailnet>.ts.net`, `UACC_ORIGIN=https://<machine>.<tailnet>.ts.net:9140` and
`UACC_COOKIE_SECURE=true`, and restart. Passkeys are bound to that host name. Set `UACC_TAILNET_SUFFIX` to your
tailnet's MagicDNS suffix if an agent's `base_url` names a host on it (without it, agent URLs may only be localhost
or a loopback or tailnet IP address). Do not expose the app itself to the internet; only the optional connector
paths (and webhook agents' reply path) are meant to be public (`deploy/caddy/pond-connector.caddy.example`). The
public host is `UACC_PUBLIC_URL` (empty by default: no public host, and the connector stays off).

## Your instance settings

Everything that makes an install yours lives in `config/integrations.json` (gitignored). The `instance` block:

```jsonc
"instance": {
  "owner_name": "Sam",              // how the orchestrator, Chat and the messages to your agents name you
  "orchestrator_name": "Orchestrator", // your orchestrator's name: shown everywhere, its Chat tag is @<slug>
  "utc_offset_minutes": 0,          // your wall clock: schedules, quiet hours and every time shown (fixed offset)
  "timezone_label": "UTC",          // said next to times in prompts ("09:00 UTC")
  "bridge_name": "pond",            // the MCP server name the CLIs see; part of the probe fingerprint
  "connector_scope": "pond",        // OAuth scope of connector tokens (changing it signs connectors out)
  "internal_names": ["Example Co"], // your company's own names: never read as an outside person or recipient
  "channels": [                     // default channels (a venture or subject); omit for one per agent environment
    {"slug": "research", "title": "Research", "integration": "hermes-main"},
    {"slug": "general", "title": "General"}
  ],
  "orchestrator_notes": "",         // extra standing guidance appended to the orchestrator's system prompt
  "voice_lang": "en-US"             // language of voice input (browser speech recognition, BCP 47)
}
```

`orchestrator_name` also names the connector's question tool (`ask_<slug>`, so `ask_orchestrator` by default).
Every field is optional. Agent and environment display names are added to `internal_names` automatically.
Restart Pond after a change.

## Link your own agent

Pond talks to agents through **integrations**: one per agent environment (a gateway, a machine), each with one or
more **profiles** (the agents in it). One profile per integration is the **main agent**: the one the orchestrator may talk to.

### The integration fields

```jsonc
{
  "id": "hermes-main",            // stable id, never reused; history is kept by it (lowercase, dashes)
  "runtime_kind": "hermes",       // "hermes", "openclaw" or "webhook" (see Webhook agents)
  "display_name": "Research",     // the environment's name on screen (also the default channel's name)
  "host": "This server",          // free text, shown on the Agents screen
  "operator": "Sam",              // free text: who runs it
  "base_url": "http://127.0.0.1:8642",  // the gateway; only from this file, never from a request
  "pinned_version": "0.23.0",     // the runtime version Pond was tested with; a different one pauses sending
  "use_profile_prefix": true,     // Hermes multi-profile gateway: calls go to /p/<profile>/...
  "send_verified": false,         // set true once you have tested sending (see Test the connection)
  "main_profile": "default",      // the profile key of the main agent
  "status_only": false,           // true: health and sessions only, no runs (OpenClaw is always status-only here)
  "session_send": false,          // OpenClaw: allow sending into an existing session from the Sessions screen
  "unreported_version_endpoints_sha256": null,  // for builds that report version "unknown": pin the endpoint map instead
  "role": "planner",              // optional, on at most one integration: the weekly planner (see The weekly planner)
  "profiles": [
    {"key": "default", "display_name": "Agent A", "role": "Orchestrator",
     "secret_ref": "vault:/absolute/path/.secrets/hermes-main.vault"},
    {"key": "analyst", "display_name": "Agent B", "role": "Analytics", "secret_ref": null}
  ]
}
```

`secret_ref` says where the profile's API key is. It is read at call time and never logged or returned:

| form | meaning |
| --- | --- |
| `vault:/path/file.vault` | encrypted with Pond's master key: `echo KEY \| uv run uacc-admin store-secret /path/file.vault` |
| `file:/path/file` | a 0600 file holding only the key |
| `hermes-env:/path/.env` | the `API_SERVER_KEY=` line of a Hermes `.env` (follows key rotations) |
| `cred:name` | a systemd encrypted credential (`LoadCredentialEncrypted=`) |
| `null` | no key: the profile is shown but never sent to |

### Hermes

Pond uses the Hermes Agent **api_server** gateway: `GET /health`, `GET /v1/capabilities`, the sessions API and
`POST /v1/runs` (with an `Idempotency-Key`), and nothing else (the endpoint allowlist is in
`backend/uacc/connectors/hermes.py`).

1. Turn on the api_server in your Hermes profile and give it an `API_SERVER_KEY`. Note the port (8642 by default).
2. Store the key: `echo "$KEY" | uv run uacc-admin store-secret "$PWD/../.secrets/hermes-main.vault"` and use
   `"secret_ref": "vault:/absolute/path/.secrets/hermes-main.vault"`.
3. Add the integration (above) with `base_url` pointing at the gateway and `pinned_version` set to the version
   `GET /health` reports.
4. **Gateway on another machine?** Keep it on 127.0.0.1 there and tunnel it:
   `deploy/systemd/pond-agent-tunnel.service.example` forwards `127.0.0.1:8650` here to `127.0.0.1:8650` there over
   SSH, and `deploy/ssh/authorized_keys_line.example` limits that key to the one forward. Then use
   `"base_url": "http://127.0.0.1:8650"`.

### OpenClaw

OpenClaw runs on the same machine. Pond reads its main agent's sessions and sends turns with the `openclaw` CLI
(`openclaw agent --agent main ...`), never through a shell and with a fixed argv.

- **Same user:** if Pond runs as the user that owns OpenClaw, nothing else is needed; set `UACC_NODE_BIN` if the
  Node that has `openclaw` is not the newest nvm v24.
- **Separate users (recommended):** Pond runs as its own user and reaches OpenClaw through a socket-activated
  bridge that runs as the OpenClaw owner: `deploy/systemd/pond-openclaw.socket.example`,
  `pond-openclaw@.service.example` and the script `deploy/openclaw/openclaw-turn.example` (it accepts only a
  validated session key and limit). Set `UACC_OPENCLAW_SOCKET=/run/pond-openclaw/openclaw.sock`.

Add an integration with `"runtime_kind": "openclaw"`, `"status_only": true`, `"main_profile": "main"`, the gateway
URL as `base_url` (used for health) and `"session_send": true` if you want to send from the Sessions screen.

### Webhook agents

An agent hosted outside the company (a bot on another service) is an integration with `"runtime_kind": "webhook"`:
no `base_url`, one profile (its main agent), and a `webhook` block. `config/integrations.example.json` has a full
example (`webhook-bot`).

```jsonc
{
  "id": "webhook-bot", "runtime_kind": "webhook", "display_name": "Outside bot", "host": "An outside service",
  "operator": "Sam", "send_verified": false, "main_profile": "bot",
  "profiles": [{"key": "bot", "display_name": "Agent F", "role": "Outside automation",
                "secret_ref": "vault:/absolute/path/.secrets/webhook-bot-bearer.vault"}],
  "webhook": {
    "url": "https://hooks.example.com/automations/webhook/your-webhook-id",  // https only
    "auth": "bearer",            // "bearer": Authorization: Bearer <secret>; "hmac" (default): X-Pond-Signature over the body
    "body": {"task_id": "{task_id}", "text": "{text}", "reply_url": "{reply_url}", "reply_token": "{reply_token}"},
    "health_url": null,          // optional GET for the board's health dot
    "reply_public": true,        // the agent replies over the internet to UACC_PUBLIC_URL (false: to UACC_ORIGIN)
    "reply_field": null          // where its reply text is ("text", "reply" or "message" when null)
  }
}
```

1. Store the outbound secret (the bearer token the service gave you, or an HMAC key you share with it):
   `echo "$TOKEN" | uv run uacc-admin store-secret "$PWD/../.secrets/webhook-bot-bearer.vault"`.
2. List the URL's host in `UACC_WEBHOOK_HOSTS` (exact names; a host on your tailnet needs no entry). A listed host
   must resolve only to public addresses; Pond checks that at every connection.
3. With `reply_public: true`, set `UACC_PUBLIC_URL` and forward `POST /hooks/agent-reply/*` there
   (`deploy/caddy/pond-connector.caddy.example` has the block). The agent posts `{"task_id": ..., "text": ..., "reply_token": ...}` (the body's slots
   tell it where) to the reply URL once; the token is single-use.
4. Restart, tap **Test connection** on its Agents card (or Settings -> Connections), and set `"send_verified": true`
   only after it passes.

The body template may hold only the slots `{task_id}`, `{text}`, `{reply_url}`, `{reply_token}` and `{agent}`,
literal strings (for instance a `how_to_reply` note for the bot) and nested objects; it must carry `{reply_token}`.
A webhook agent can also have a member sign-in (Settings -> People, "Outside-hosted"): it then sees only its own
ventures' board, never documents, sessions, leads or agent-written text.

### The weekly planner

Give one integration `"role": "planner"` (see `hermes-planner` in the example). On Friday at 17:00 the weekly review
sends it the week's scorecard (venture titles and counts only) and asks for next week's plan per venture; its answer
becomes the Weekly plan card. When it is absent, not verified or silent for 30 minutes, the orchestrator drafts the
plan instead and says so. Ventures are set up in Settings -> Ventures (a fresh install has none).

### A 4th or 5th agent

Add another entry to `integrations` (or another profile with its own key to an existing one) and restart Pond (or
run `uv run uacc-admin migrate`, which also syncs the file). Nothing in the code lists agents: the board, the orchestrator's
tools, Chat tags (`@<display name>`), the morning plan and the default channels all come from this file. Entries you
remove keep their history in the database.

### Test the connection

```bash
uv run uacc-admin probe       # health, version pin and each profile's capabilities, one JSON line per integration
```

The Agents and Settings → Connections screens show the same state. Then send one harmless task from the orchestrator ("ask
Agent A for a status check"), watch it arrive in the agent's own UI, and only then set `"send_verified": true`.
Until then the app refuses to send to that environment. If `pinned_version` no longer matches what the gateway
reports, sending pauses until you update the pin.

### How cards and approvals apply to your agents

- **Fixed requests** (status, today's work, open items, a draft email to a lead) are app-written templates: the orchestrator
  may send them without a card, at most a few per agent per day, and they are tracked like any instruction.
- **Anything else** the orchestrator wants an agent to do becomes an **agent message card**: you see the exact text, approve
  or edit it, and only then is it sent, signed by the app. Every message ends with a footer that tells the agent
  to draft, not send, anything that would leave the company.
- **Replies** come back as untrusted text. "Done" from an agent is shown as "reports done" until you confirm it.
- A morning plan is one card with every agent's items; approving it sends each agent only its own items.

## Memory vault and link graph

The vault is off for everyone until an owner turns it on for a person (Settings → People → the person → Memory
vault, with a passkey check). The app then writes that person's folder under `UACC_VAULT_DIR` (default
`<secrets dir>/vault/<user id>/`), keeps it in step with the database (write-through plus an hourly reconcile) and
can rebuild it from scratch (Settings → Memory → Rebuild vault). No model ever writes to it; the database stays the
source of truth.

The **link graph** is optional. Without it, search uses the app's own links (agents, channels, citations, people
you name). With it, a sandboxed job runs [Graphify](https://pypi.org/project/graphifyy/) over a person's vault with
a local Ollama model and the app imports the links it finds (as data, never as instructions). The job never runs
inside the app; its files are in `deploy/release32a/`:

| file | what it is |
| --- | --- |
| `uacc-graph@.service`, `uacc-graph@.timer` | the job for one person (instance = user id): its own system user, read-only vault, private network |
| `uacc-graph-ollama@.socket`, `uacc-graph-ollama@.service` | the job's only way out: an allowlisting proxy to Ollama (one model, no pulls) |
| `uacc-graph-run` | the job itself: per-run and per-day limits, staged notes, `result.json` for the app |
| `uacc-graph-probe` | checks the sandbox from inside the real unit (run it once, with a drop-in, before enabling the timer) |
| `graphify-requirements.lock.txt` | Graphify and its dependencies, hash-locked (`pip --require-hashes --only-binary :all:`) |

To enable it on a hardened install (app user `uacc`, state in `/var/lib/uacc`, as in the unit files):

1. Have Ollama on the host (`127.0.0.1:11434`) with the model you want (default `qwen3:4b`).
2. Create the job's user and the shared group: `useradd --system --user-group uacc-graph`, `usermod -aG uacc-graph
   uacc`, and `install -d -o uacc -g uacc-graph -m 0750 /var/lib/uacc/vault`.
3. Install Graphify into its own root-owned, read-only venv (for example `/opt/uacc/graphify/<version>`) from the
   lock file. Never run Graphify by hand as the app user: it writes into the caller's home.
4. Copy the units to `/etc/systemd/system/` and the three scripts to `/usr/local/libexec/uacc/`; in
   `uacc-graph@.service` set `UACC_UTC_OFFSET_MINUTES` to your instance's `utc_offset_minutes` and, if you change it,
   `UACC_GRAPH_NIGHTLY_HOUR`; `systemd-analyze verify` them.
5. Tell the app: `UACC_GRAPHIFY=<the venv>` and `UACC_GRAPH_SCHEMA=1` in `.env` (plus the same model, limits and
   nightly hour as the unit, see `.env.example`), and restart it.
6. Turn the vault on for the person, then `systemctl enable --now uacc-graph@<user id>.timer`.

The job fires hourly at :30 and runs at the nightly hour (local time, default 03:30), or sooner once 20 notes have
changed, at most `UACC_GRAPH_RUNS_PER_DAY` runs a day and `UACC_GRAPH_NOTES_PER_RUN` notes a run. Settings → Memory
shows the last run, today's use and any notes the filters refused. To switch the graph off, disable the timer and
unset `UACC_GRAPHIFY`; the app drops the imported links and keeps its own.

## Claude and ChatGPT sign-in

Pond uses the official CLIs on the server, signed in to your own subscriptions; no API key is needed for Chat.

- **Claude:** <orchestrator> → Models → Sign in with Claude (the same sign-in serves Chat). The server runs
  `claude setup-token` for you and stores the resulting token encrypted. Install the `claude` CLI for the service
  user (`UACC_CLAUDE_BIN`).
- **ChatGPT:** Settings → Chat → Sign in with ChatGPT. The server runs `codex login --device-auth` in a private
  Codex home per user and shows you the one-time code. Point `UACC_CODEX_BIN` at a pinned, read-only copy (the
  CLI updates itself otherwise).
- The orchestrator can also run on an API key you add under <orchestrator> → Models (stored encrypted).

### Probe gates

Talk works as soon as you are signed in. Anything more is off until a probe passes on the exact CLI build that
runs now (path and sha256), with the exact tool set and lock-down the app uses:

| setting | probe |
| --- | --- |
| `UACC_CHAT_CHATGPT_TOOLS` | `uv run python -m uacc.codex_probe --user <your user id>` |
| `UACC_CHAT_CHATGPT_IMAGES` | `uv run python -m uacc.codex_probe --user <your user id> --image` |
| `UACC_ORCHESTRATOR_CHATGPT_ENABLED` | `uv run python -m uacc.codex_probe --user <your user id> --toolset orchestrator` |
| `UACC_CHAT_CLAUDE_IMAGES` | `uv run python -m uacc.claude_probe --user <your user id> --image` |

Each probe asks the model to list its tools and to try a shell command, a file write, a helper agent and a tool
outside Pond's set; the verdict comes from the CLI's own event stream, never from the model's words. A pass is
recorded in the secrets directory. Run the probes as the user the service runs as, after you signed in from the
app (your user id: `select id, display_name from users;` in the database). A CLI update, a changed tool set or a changed lock-down turns the feature off
by itself until you run the probe again.

## Google Calendar

Each person connects their own Google Calendar through one Google OAuth app that an owner sets up once. Pond copies
each connected calendar every 10 minutes (7 days back to 30 days ahead) and reads other months live from Google.
**Add event** is the person's own action; the orchestrator's adds, changes and "let this agent see my calendar" are
cards. Per main agent, Settings -> Google has one switch, off by default: text read from the calendar never goes to
an agent whose switch is off (an agent hosted outside Pond also needs a confirm and the passkey). The 07:00 plan gets
busy times only, never titles, places, guests or notes, and the connector gets a read-only `calendar` tool.

To set it up:

1. In the Google Cloud console, make a project for Pond and enable the **Google Calendar API**.
2. OAuth consent screen: user type **External**, and exactly these two scopes:
   `https://www.googleapis.com/auth/calendar.events` and
   `https://www.googleapis.com/auth/calendar.calendarlist.readonly`. Add your people's Google accounts as test users.
3. Credentials -> **OAuth client ID** -> **Web application**, with one authorized redirect URI:
   `<your Pond origin>/api/v2/calendar/google/callback` (Settings -> Google shows the exact address with a Copy
   button). No JavaScript origins are needed.
4. As an owner, paste the client ID and secret into Settings -> Google (it asks for your passkey). The secret is
   sealed in the database and never shown again. Each person then taps **Connect**.

While the Google app is in **Testing**, Google ends each connection after 7 days and people tap **Connect again**;
publishing the app (In production) stops that. Replacing the client means everyone connects again. Event times use
the instance's `utc_offset_minutes`. The calendar adds orchestrator tools, so re-run the orchestrator probe (see
[Probe gates](#probe-gates)) if you use ChatGPT as the orchestrator's engine.

## Pond agents and the sandbox

Agents that live in Pond run on Claude (the server's sign-in) with the tool groups you switch on: Read Pond, notes
and documents, reminders, leads and ideas, read email, draft emails, calendar, Apollo lookups and the sandbox. Every
saved change is a new version (Restore, and a short Undo). The built-in `build-an-agent` skill is what the
orchestrator follows when it drafts an agent; Settings -> Skills (owners) adds, changes and archives the others.
Members see a Pond agent's name, description, status, model and skill names only.

The **sandbox** is optional: without it an agent's Tools tab says "Sandbox not set up yet" and everything else works.
With it, an agent gets its own container with no network at all, no view of Pond's data, the server's files or
another agent's files, a plain user with no capabilities, and hard limits (120 s per command, 500 MB of files per
agent, 3 GB for all agents, 1 GB of memory, 64 MB of scratch space, two commands at once on the server). The app
never talks to Docker: a small root helper does, over a socket only the `pond-sandbox` group may use, and it
accepts a fixed list of requests (none can choose the image, a mount, a user or the network). Its files are in
`deploy/release39/pond-sandbox/` (the helper itself is `backend/pond_sandbox/helper.py`):

1. Have Docker running, and make sure the app user (`uacc` in the unit files) is **not** in the `docker` group.
   Keep about 6 GB free on `/`.
2. Pull `node:24.22.1-bookworm-slim`, note its digest (`docker image inspect --format '{{index .RepoDigests 0}}'`)
   and build the image from it: `docker build --pull=false --build-arg BASE=node:24.22.1-bookworm-slim@sha256:<digest>
   -t pond-sandbox:3.9.0 deploy/release39/pond-sandbox`.
3. Run `install.sh` as root from a root-owned copy of the release. It checks the image and the groups, makes the
   `pond-sandbox` group, the root-only folders under `/srv/pond-sandbox`, `/etc/pond-sandbox/config.json` (the
   image id and the app user's uid, no secret) and the socket, helper and reap units. It expects the hardened layout
   (`/opt/uacc/releases/<release>`); adjust its first check if yours differs. Restart Pond so it picks up the group.
4. Run the escape tests as the app user: `python3 -I deploy/release39/pond-sandbox/escape_tests.py` (from the
   installed copy). Every line must be PASS; on any FAIL, `systemctl disable --now pond-sandbox.socket`.

The new orchestrator tools (list and read Pond agents and skills, and the cards that build them) also call for a
fresh orchestrator probe if you use ChatGPT as its engine; Pond agents themselves need none.

## The Studio, files and Drive

**The skill pack.** Pond ships a set of read-only skills, listed first in Settings -> Skills with the badge "Shipped
with Pond": social posts, LinkedIn outreach, first touch and follow-up, newsletters, landing and ad copy, case
studies, campaign plans, discovery-call prep, objection handling, meeting recaps, proposals, pitch decks, speaker
notes and notes-to-slides, plus the Studio's own how-tos for decks and documents. They are plain how-tos for any
business: they ask which venture a piece is for, write in that venture's voice, leave prices and claims for you to
fill in, and save their work as Documents or drafts. Nothing is sent or posted by them. Each owner can switch any of
them off for their own orchestrator; Pond agents attach them by name. A skill you made earlier with the same name
as a shipped one keeps working where it is attached and is marked "Hidden by a skill shipped with Pond: rename it."
Extra skill packs can be put in `UACC_SHIPPED_SKILLS_DIR` (default `/var/lib/uacc/skills-shipped`) by your deploy;
the copy skills work without anything else set up.

**The Studio.** A Pond agent whose sandbox image has LibreOffice, python-pptx and python-docx, pptxgenjs and docx,
Poppler, pandoc and open fonts. It makes decks (`.pptx`), Word documents (`.docx`) and their PDFs, with no network:
it builds, validates and checks each file in its own files, then hands it over. Once the image is built, the Agents
tab shows **Add Studio** (one tap, owners only). The orchestrator briefs it on a card ("Ask Studio to make this
deck?") with fixed lines (venture, file, audience, slides or outline, deadline), or you talk to it on its own page.
The Studio takes briefs only from a conversation a person started: no automation, playbook, weekly run, connector
call or session wrap-up can brief it. At most three agents may have the Studio group.

**Files in Pond.** A finished file shows on the agent's Files tab, in Tasks, the Inbox and Catch-up, with Download
(and Preview for a PDF). Every owner sees every delivery; members see no files, previews, Drive links, Brand pages or Studio
status. Limits: 200 MB per file, 20 files per agent per day.

**Google Drive (optional).** Each owner may let Pond save the files it made into a **Pond** folder in their own
Drive (Pond > Decks, Pond > Documents). Pond asks only for `drive.file`, so it sees the files it made and nothing
else in your Drive. A file made in a turn that read outside text (mail, Apollo, the calendar, another agent's reply,
or a brand answer an agent wrote) is not saved by itself: it waits with "Made with outside text: tap to save it".
Everything else saves on its own, one save at a time per owner, retried for up to 15 minutes. Moving or renaming the
Pond folder is fine; trashing it makes Pond create a new one on the next save. Without Drive, files still appear in
Pond with Download.

**A brand per venture.** Settings -> Ventures -> <venture> -> Brand (owners only) holds a brand note (voice,
colours, fonts, tagline, boilerplate; at most 4,000 characters) and one logo (PNG or JPG, at most 2 MB). You can
write the note yourself, or the orchestrator asks the venture's own agent for it on a card and keeps the answer, on
another card, as outside text until you save it as yours. The Studio uses the brand of the venture each brief names.
A note older than 90 days is marked "may be stale".

To set it up (Pond works without any of it; until the image is built, the Studio switch says "Studio not set up
yet" and the copy skills, Brand pages and Settings -> Google work as usual):

1. **Migrations.** `uv run uacc-admin migrate` applies `055_release_3_10_studio` and
   `056_release_3_10_delivery_code`. Run Pond as **one** uvicorn process (never `--workers`): the per-owner Drive
   save lock and the sweep that resumes saves after a restart assume a single process.
2. **Google Cloud,** in the project you made for the calendar: enable the **Google Drive API**
   (`drive.googleapis.com`), and add the scope `https://www.googleapis.com/auth/drive.file` to the OAuth consent
   screen next to the two calendar scopes. Keep the app **In production**: in Testing, Google ends each connection
   after 7 days, which stops the automatic save every week. `drive.file` is a non-sensitive scope.
3. **Each owner reconnects Google.** In Settings -> Google, tap **Connect again to allow Drive** and allow Drive on
   Google's page. Reconnecting the same account keeps the calendar as it is.
4. **Build the Studio image** from the same pinned Node base as the sandbox (it needs the sandbox from
   [Pond agents and the sandbox](#pond-agents-and-the-sandbox) first, and about 6 GB free on `/`; the image is about
   2.5 GB). The build is the only time anything is downloaded:
   `docker build --pull=false --build-arg BASE=node:24.22.1-bookworm-slim@sha256:<digest> -t pond-studio:3.10.0
   deploy/release310/pond-studio`. It refuses a base without a digest and a Node other than 24.22.1.
5. **Run `install.sh` again** (`deploy/release39/pond-sandbox/install.sh`, as root, while no agent command runs): it
   now records the Studio image too and ends with a `Studio image sha256:...` line. Restart Pond.
6. **Run the escape tests** as the app user, 3.9's first and then the Studio's (about 6 minutes; it makes two test
   agents and wipes them): `python3 -I deploy/release39/pond-sandbox/escape_tests.py`, then
   `python3 -I deploy/release310/studio_escape_tests.py` (from the installed copy). Every line must be PASS. The
   Studio script usually cannot read the journal as the app user and then prints one SKIP line with a command: run
   that command as root; it must print `0`. On any FAIL, do not tap Add Studio: remove the image (`docker image rm pond-studio:3.10.0`), run
   `install.sh` again and restart Pond, which turns the Studio off.

The new orchestrator tools (`read_brand_note`, `ask_for_brand`, `save_brand_note`, and `save_document` in its in-app
turns) call for a fresh orchestrator probe if you use ChatGPT as its engine.

## Development

```bash
cd backend && UACC_TEST_DATABASE_URL=postgresql://pond@127.0.0.1:5432/pond_test uv run pytest -q
cd frontend && npx tsc -b && npx eslint . && npm run check && npm run build
```

The test suite drops and recreates the `public` schema of the test database: never point it at real data. It reads
`backend/tests/data/` instead of your `.env` and `config/integrations.json`.

Before you publish a fork, run `scripts/publish-check`: it fails on private strings you list in
`scripts/publish-denylist.local` (copy the `.example`), emails outside example.com, public or tailnet IP addresses,
`*.ts.net` names, secret-looking values and unexpected binaries. `scripts/export-public` builds a clean one-commit
copy of the tree in `/tmp/pond-public` and runs that check on it.

## Project layout

```
backend/uacc/          FastAPI app: api/ routes, connectors/ (Hermes, webhook, Apollo), policy.py (classifier and hard rules),
                       agent_tools.py (the orchestrator's tools), chat.py, mail.py, migrations/ (plain SQL, applied in order)
backend/tests/         pytest suite (needs PostgreSQL)
frontend/src/          React PWA: screens/, api.ts, localtime.ts (the instance wall clock)
config/                integrations.example.json (copy to integrations.json); connectors.json (the outside-service catalog)
deploy/                systemd, Caddy, SSH and OpenClaw bridge templates (*.example); release32a/ the link graph job;
                       release39/ the sandbox helper's image and units; release310/ the Studio image and its escape tests
scripts/               publish-check, export-public
```

## License

MIT, see [LICENSE](LICENSE). The `pptx` and `docx` skills in `backend/uacc/skills_builtin/` are Anthropic's, under
the Apache-2.0 licence in their own `LICENSE.txt`. The Studio image installs Remotion (video, used from a later
release), which is free for individuals and small companies; check its licence for yours. Security reports: [SECURITY.md](SECURITY.md). Contributions:
[CONTRIBUTING.md](CONTRIBUTING.md).
