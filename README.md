# 🦞 ClawScope

**Local-first, self-hosted observability and diagnostics for [OpenClaw](https://github.com/openclaw/openclaw) agents.**

See your agent think — live message flows, token spend, memory, cron jobs, alerts, and safety approvals — in one mobile-friendly dashboard that runs entirely on your own machine.

> **Forked from [clawmetry](https://github.com/vivekchand/clawmetry) by [Vivek Chand](https://github.com/vivekchand).** ClawScope is a community fork focused on a local-first, self-hosted experience with a modern Nuxt UI.

One command. Zero config. Auto-detects everything.

```bash
pip install clawscope && clawscope
```

Opens at **http://localhost:8900** and you're done.

## What It Is

ClawScope is a **read-only observer** that sits alongside your OpenClaw gateway. It never modifies your agents or their data. It reads what OpenClaw already writes to disk, connects to the gateway's WebSocket API for real-time updates, and renders everything in a single local dashboard.

No cloud account, no sign-up, no paywall. Your data stays on your machine.

## Features

### Live

- **Overview** — Health checks, activity heatmap, session counts, model info.
- **Flow** — Live animated diagram showing messages flowing through channels, brain, tools, and back.
- **Brain** — Live agent event stream.
- **Context** — Context-window usage and token economics.
- **Tracing** — Per-session trace and turn anatomy views.

### History

- **Cost / Tokens** — Token and cost tracking with daily/weekly/monthly breakdowns.
- **Sub agents** — Session tree for spawned sub-agents.
- **Session replay** — Chat-bubble UI for reading session transcripts.
- **Dives** — Deep-dive into individual sessions.
- **Tool catalog** — The tools your agents have access to and how they're used.

### Control

- **Agents** — Node-wide roster of detected agents and runtimes.
- **Crons** — Scheduled jobs with status, next run, and duration.
- **Memory** — Browse `SOUL.md`, `MEMORY.md`, `AGENTS.md`, and daily notes.
- **Alerts** — Budget caps, error-rate triggers, and agent-offline detection.
- **Security** — Posture and audit log.
- **Tool policy** — Inspect and manage which tools are allowed.
- **Skills** — Inventory of installed skills.
- **Approvals** — Gate risky tool calls (destructive deletes, force pushes, DB mutations, sudo, package installs, network calls) behind manual sign-off.
- **Fleet** — Multi-node view (optional).
- **Settings** — Version, install age, and gateway status.

The UI is a **mobile-friendly Nuxt app** — responsive, themeable, and designed to be usable from a phone as well as a desktop browser.

## Install

**pip (recommended):**

```bash
pip install clawscope
clawscope
```

**From source:**

```bash
git clone <your-fork-url>
cd clawscope
pip install -r requirements.txt
python3 dashboard.py
```

## Configuration

Most people don't need any config. ClawScope auto-detects your workspace, logs, sessions, and crons.

If you do need to customize:

```bash
clawscope --port 9000              # Custom port (default: 8900)
clawscope --host 127.0.0.1         # Bind to localhost only
clawscope --workspace ~/mybot      # Custom workspace path
clawscope --name "Alice"           # Your name in Flow visualization
```

All options: `clawscope --help`

## How It Works

ClawScope has three local data sources:

1. **Filesystem** — OpenClaw stores everything as files. ClawScope reads sessions, transcripts, memory files, and cron definitions directly.
2. **Gateway WebSocket** — Connects to the OpenClaw gateway (`ws://localhost:18789`) over JSON-RPC for live events and tool invocations.
3. **OpenTelemetry** — Accepts OTLP metrics and traces for external instrumentation.

Everything is stored locally in DuckDB. No data leaves your machine.

## Requirements

- Python 3.8+
- An OpenClaw installation on the same machine
- Linux or macOS

## Development

ClawScope has a split architecture:

- **`dashboard.py`** — the Flask API-only backend, serving JSON at `/api`.
- **`app/`** — the Nuxt 4 frontend (source in `app/app/`), which talks to the Flask backend over HTTP.

To run the frontend in development:

```bash
# Terminal 1: Flask API server
python3 dashboard.py

# Terminal 2: Nuxt dev server
cd app
npm install
npm run dev
```

The Nuxt app proxies `/api` requests to the Flask backend so there's no extra CORS setup.

## License

MIT. Forked from [clawmetry](https://github.com/vivekchand/clawmetry) by [Vivek Chand](https://github.com/vivekchand).
