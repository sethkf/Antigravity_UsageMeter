---
name: usage-meter
description: Open and control the Antigravity Usage Meter side pane (context window usage, prompt cache countdown, 5-hour/weekly usage, Keep-Warm toggle, and lim95 auto-pause). Use when the user asks to open the usage meter, check context/cache/quota usage, toggle keep-warm, or configure lim95.
---

# Usage Meter Skill

Use the `usage-meter` MCP server tools to inspect and control usage telemetry:

- **`open_usage_meter`**: Opens the interactive Usage Meter MCP App in the Side Pane (or refreshes it if already open). Always pass `conversationId` using the `Conversation ID` from `<user_information>` so the pane binds directly to this chat and persists it across Side Pane and Left Sidebar views.
- **`get_usage_snapshot`**: Fetches a structured JSON snapshot of context usage, prompt cache status, rolling 5-hour and weekly usage, Keep-Warm status, and `lim95` status.
- **`select_conversation`**: Pin Usage Meter to a specific `conversationId`, or set `followActive: true` to automatically follow whichever chat is active.
- **`toggle_warm`**: Turns Keep-Warm prompt cache pinging on or off.
- **`toggle_lim95`**: Turns `lim95` 5-hour auto-pause protection on or off.
- **`update_settings`**: Updates cache TTL mode (`auto`, `5m`, `1h`), Keep-Warm shutoff hours, `lim95` threshold percentage, local token budgets, or quota source (`auto`, `local`, `agy`).

## Handling `lim95` Auto-Pause Notices

If a `PreInvocation` hook injects a `lim95` system message indicating the 5-hour usage limit has been reached:

1. Immediately pause the current task without running more expensive work.
2. Call the `schedule` tool with the exact `DurationSeconds` specified in the `lim95` notice and a clear `Prompt` summarizing where to resume.
3. End your turn (call no more tools) so Antigravity sleeps until the timer fires and resumes cleanly in the fresh window.
