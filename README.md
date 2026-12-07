# Antigravity Usage Meter

An Antigravity plugin (MCP App + Lifecycle Hook + Skill) ported from [ClaudeMods_UsageMeter](https://github.com/sethkf/ClaudeMods_UsageMeter).

It keeps your context window fill, prompt cache countdown, rolling 5-hour/weekly usage, **Keep-Warm** auto-pinger, and **lim95** auto-pause guard in a live **Side Pane** (`+` menu) and **Left Sidebar** view — with zero external dependencies (pure Python 3.12 stdlib).

## Features

- **Compact Top Usage Band:** `5h XX% · XhXXm  wk XX% · Xd Xh ▲  ctx XX%` plus one-click **Warm** and **lim95** toggles.
- **Live Session Telemetry (1-second countdowns):**
  - Exact context window tokens (`input_tokens + cache_read_tokens`) and percentage from Antigravity's `transcript.jsonl`, plus estimated auto-compact threshold.
  - Prompt cache countdown, hit rate %, cache lifetime (`5-minute` or `1-hour`), and last refresh timestamp in UTC (`HH:MMz`).
  - Last turn duration, context delta (`+Xk ctx`), and output tokens.
  - Proportional context breakdown by category + estimated per-source skill listing overhead.
- **5-Hour & Weekly Windows:**
  - Automatically queries `agy usage --json` if the Antigravity CLI (`agy`) is installed for official account quotas.
  - Falls back seamlessly to local rolling 5-hour & 7-day effective token budgets aggregated across all Antigravity conversations in `~/.gemini/antigravity/brain/` (with cached reads weighted at 10% and a `▲` pace indicator when burning faster than the week is passing).
- **Keep-Warm (`Warm` toggle):**
  - Sends a lightweight ping into the active chat right before the prompt cache expires (via MCP App `ui/message`), refreshing the cache while the Side Pane is open.
  - Uses the full prompt once per 24 hours per chat (`keep cache warm. respond only with "understood".`) and short follow-ups (`another ping. respond '.'`), waits while a turn is running, and auto-shuts off after 24h without a user message.
- **`lim95` Auto-Pause (`hooks.json`):**
  - Checks 5-hour usage before model invocations (`PreInvocation`).
  - At 95% (configurable), injects a system instruction telling Antigravity to pause and set a native `schedule` timer for the remaining window plus 2 minutes, then resume automatically — plus displays an inline notice in the chat transcript.

## Install

Copy this folder to your Antigravity plugins directory:

- **Windows:** `%USERPROFILE%\.gemini\config\plugins\usage-meter`
- **macOS / Linux:** `~/.gemini/config/plugins/usage-meter`

Antigravity discovers it automatically (no build step or `npm install` needed — requires Python 3.10+).

## Usage

- **Side Pane:** Click **`+`** in the right-hand side pane of any conversation → **Usage Meter**.
- **Left Sidebar:** Click **Usage Meter** in the left sidebar for the full-page view.
- **Chat:** Ask Antigravity *"Open the Usage Meter"* or *"Check my usage"*.

## Architecture

```text
usage-meter/
├── plugin.json             # Antigravity plugin manifest
├── mcp_config.json         # Launches server/server.py over stdio
├── hooks.json              # SessionStart / PreInvocation / Stop hook
├── assets/logo.svg         # Adaptive gauge logo
├── server/
│   ├── server.py           # Pure Python MCP Apps stdio server
│   ├── telemetry.py        # Transcript parser, rolling 5h/7d stats, state store
│   └── lim95_hook.py       # Active session tracker + lim95 auto-pause injector
├── ui/
│   └── app.html            # Self-contained MCP App HTML/CSS/JS UI
└── skills/
    └── usage-meter/
        └── SKILL.md        # Agent skill for driving Usage Meter & lim95
```
