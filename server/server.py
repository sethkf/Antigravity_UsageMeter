"""Pure Python 3.12 MCP App stdio server for Antigravity Usage Meter."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")

SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
APP_HTML_PATH = PLUGIN_ROOT / "ui" / "app.html"
APP_URI = "ui://usage-meter/app.html"

sys.path.insert(0, str(SERVER_DIR))
import telemetry  # noqa: E402

PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "usage-meter", "version": "1.3.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "open_usage_meter",
        "title": "Usage Meter",
        "description": (
            "Open the live Usage Meter dashboard showing context window fill, prompt cache "
            "countdown, 5-hour and weekly usage, Keep-Warm toggle, and lim95 auto-pause controls."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversationId": {
                    "type": "string",
                    "description": "Optional conversation ID to inspect (auto-detected from Antigravity side pane).",
                }
            },
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Usage Meter"},
                    {"type": "global", "title": "Usage Meter"},
                ]
            },
        },
    },
    {
        "name": "get_usage_snapshot",
        "title": "Get Usage Snapshot",
        "description": "Return current context usage, cache status, 5-hour/weekly usage, Keep-Warm, and lim95 state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversationId": {"type": "string"},
                "forceQuota": {"type": "boolean"},
            },
        },
        "_meta": {"ui": {"visibility": ["app", "model"]}},
    },
    {
        "name": "select_conversation",
        "title": "Select Conversation",
        "description": "Persist the selected conversation or toggle auto-follow for the Left Sidebar view.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversationId": {
                    "type": "string",
                    "description": "Conversation ID to pin, or empty/null when enabling followActive.",
                },
                "followActive": {
                    "type": "boolean",
                    "description": "True to auto-follow the last viewed/active chat; False to pin to conversationId.",
                },
            },
        },
        "_meta": {"ui": {"visibility": ["app", "model"]}},
    },
    {
        "name": "toggle_warm",
        "title": "Toggle Keep-Warm",
        "description": "Turn Keep-Warm prompt cache pinging on or off.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "on": {"type": "boolean"},
                "reason": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app", "model"]}},
    },
    {
        "name": "toggle_lim95",
        "title": "Toggle lim95",
        "description": "Turn lim95 5-hour auto-pause protection on or off.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "on": {"type": "boolean"},
            },
        },
        "_meta": {"ui": {"visibility": ["app", "model"]}},
    },
    {
        "name": "record_warm_ping",
        "title": "Record Keep-Warm Ping",
        "description": "Prepare or complete a Keep-Warm ping and track before/after 5h usage cost.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "phase": {"type": "string", "enum": ["prepare", "complete", "failed"]},
                "conversationId": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["phase"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "update_settings",
        "title": "Update Usage Meter Settings",
        "description": "Update Usage Meter settings (cache TTL, Keep-Warm shutoff, lim95 threshold, token budgets).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cacheTtlMode": {"type": "string", "enum": ["auto", "5m", "1h"]},
                "allowFiveMinWarm": {"type": "boolean"},
                "keepWarmShutoffHours": {"type": "number"},
                "limPct": {"type": "number"},
                "fiveHourBudgetTokens": {"type": "number"},
                "weekBudgetTokens": {"type": "number"},
                "quotaSource": {"type": "string", "enum": ["auto", "local", "agy"]},
                "customContextWindow": {"type": "number"},
            },
        },
        "_meta": {"ui": {"visibility": ["app", "model"]}},
    },
]

RESOURCES: list[dict[str, Any]] = [
    {
        "uri": APP_URI,
        "name": "Usage Meter App",
        "description": "Interactive Usage Meter MCP App UI for Antigravity",
        "mimeType": "text/html;profile=mcp-app",
        "_meta": {
            "ui": {
                "prefersBorder": False,
            }
        },
    }
]


def _extract_host_conversation_id(params: dict[str, Any]) -> str | None:
    """Read Antigravity's owning conversation ID from MCP request _meta."""
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    candidate_keys = (
        "antigravity.google/conversation_id",
        "antigravity.google/root_conversation_id",
        "conversationId",
        "conversation_id",
    )
    for k in candidate_keys:
        val = meta.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def format_k(n: int | None) -> str:
    if n is None:
        return "?"
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs(n) >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def summarize_snapshot(snap: dict[str, Any]) -> str:
    conv = snap["conversation"]
    five = snap["fiveHour"]
    week = snap["week"]
    warm = snap["warm"]
    lim = snap["lim"]
    ctx_str = (
        f"{format_k(conv['ctxTokens'])}/{format_k(conv['ctxWindow'])} ({conv['ctxPct']}%)"
        if conv["ctxTokens"] is not None
        else "waiting for first reply"
    )
    pace = " ▲" if week.get("paceFast") else ""
    src = "agy quota" if five.get("source") == "agy" else "local token budget"
    return (
        f"Usage Meter [{conv['title']}] ({conv['model']}): "
        f"5h {five['percentUsed']}% ({src}) | "
        f"wk {week['percentUsed']}%{pace} | "
        f"ctx {ctx_str} | "
        f"Warm: {'on' if warm.get('on') else 'off'} | "
        f"lim95: {'on' if lim.get('on') else 'off'}"
    )


def handle_tool_call(
    store: telemetry.StateStore,
    name: str,
    args: dict[str, Any],
    host_conv_id: str | None = None,
) -> dict[str, Any]:
    args = args or {}

    if name in ("open_usage_meter", "get_usage_snapshot"):
        explicit_id = args.get("conversationId") or None
        if host_conv_id and not explicit_id:
            now = telemetry.now_ms()

            def record_viewed(state: dict[str, Any]) -> dict[str, Any]:
                ui = state["ui"]
                if ui.get("lastViewedConversationId") != host_conv_id or name == "open_usage_meter":
                    ui["lastViewedConversationId"] = host_conv_id
                    ui["lastViewedAt"] = now
                    if name == "open_usage_meter":
                        ui["followActive"] = True
                        ui["selectedConversationId"] = None
                return state

            store.update(record_viewed)

        snap = telemetry.collect_snapshot(
            store,
            conversation_id=explicit_id,
            force_quota=bool(args.get("forceQuota")),
            host_conversation_id=host_conv_id,
        )
        return {
            "content": [{"type": "text", "text": summarize_snapshot(snap)}],
            "structuredContent": snap,
        }

    if name == "select_conversation":
        conv_id = args.get("conversationId") or None
        follow = args.get("followActive")
        now = telemetry.now_ms()

        def mutate(state: dict[str, Any]) -> dict[str, Any]:
            ui = state["ui"]
            if follow is True:
                ui["followActive"] = True
                ui["selectedConversationId"] = None
                if host_conv_id:
                    ui["lastViewedConversationId"] = host_conv_id
                    ui["lastViewedAt"] = now
            elif conv_id:
                ui["followActive"] = False
                ui["selectedConversationId"] = conv_id
                ui["lastViewedConversationId"] = conv_id
                ui["lastViewedAt"] = now
            elif follow is False:
                ui["followActive"] = False
            return state

        store.update(mutate)
        snap = telemetry.collect_snapshot(
            store,
            conversation_id=conv_id if (not follow and conv_id) else None,
            host_conversation_id=host_conv_id,
        )
        mode_str = "auto-follow" if snap["ui"]["followActive"] else f"pinned to {snap['conversation']['title']}"
        return {
            "content": [{"type": "text", "text": f"Usage Meter now {mode_str}."}],
            "structuredContent": snap,
        }

    if name == "toggle_warm":
        now = telemetry.now_ms()
        desired = args.get("on")
        reason = args.get("reason")

        def mutate(state: dict[str, Any]) -> dict[str, Any]:
            w = state["warm"]
            next_on = (not w.get("on")) if desired is None else bool(desired)
            if next_on:
                w["on"] = True
                w["since"] = now
                w["pings"] = 0
                w["lastPingAt"] = None
                w["stopped"] = None
            else:
                w["on"] = False
                w["stopped"] = reason or None
            return state

        store.update(mutate)
        snap = telemetry.collect_snapshot(store, host_conversation_id=host_conv_id)
        status = "on" if snap["warm"]["on"] else f"off ({reason})" if reason else "off"
        return {
            "content": [{"type": "text", "text": f"Keep-Warm is now {status}."}],
            "structuredContent": snap,
        }

    if name == "toggle_lim95":
        desired = args.get("on")

        def mutate(state: dict[str, Any]) -> dict[str, Any]:
            l = state["lim"]
            next_on = (not l.get("on")) if desired is None else bool(desired)
            if next_on:
                l["on"] = True
                l["pending"] = False
                l["firedFor"] = None
            else:
                l["on"] = False
                l["pending"] = False
            return state

        store.update(mutate)
        snap = telemetry.collect_snapshot(store, host_conversation_id=host_conv_id)
        status = "on" if snap["lim"]["on"] else "off"
        return {
            "content": [{"type": "text", "text": f"lim95 is now {status}."}],
            "structuredContent": snap,
        }

    if name == "record_warm_ping":
        phase = args.get("phase")
        conv_id = args.get("conversationId") or host_conv_id or "default"
        now = telemetry.now_ms()

        if phase == "prepare":
            snap_before = telemetry.collect_snapshot(
                store, conversation_id=conv_id, force_quota=True, host_conversation_id=host_conv_id
            )
            before_pct = snap_before["fiveHour"]["percentUsed"]
            prompt_text = telemetry.compute_ping_prompt(store, conv_id)

            def mark_sent(state: dict[str, Any]) -> dict[str, Any]:
                w = state["warm"]
                w["pings"] = int(w.get("pings") or 0) + 1
                w["lastPingAt"] = now
                w["lastCost"] = {"before": before_pct, "after": None}
                return state

            store.update(mark_sent)
            snap = telemetry.collect_snapshot(
                store, conversation_id=conv_id, host_conversation_id=host_conv_id
            )
            return {
                "content": [{"type": "text", "text": f"Prepared keep-warm ping: {prompt_text}"}],
                "structuredContent": {"prompt": prompt_text, "snapshot": snap},
            }

        if phase == "complete":
            snap_after = telemetry.collect_snapshot(
                store, conversation_id=conv_id, force_quota=True, host_conversation_id=host_conv_id
            )
            after_pct = snap_after["fiveHour"]["percentUsed"]

            def mark_done(state: dict[str, Any]) -> dict[str, Any]:
                w = state["warm"]
                lc = w.get("lastCost") or {"before": None, "after": None}
                lc["after"] = after_pct
                w["lastCost"] = lc
                return state

            store.update(mark_done)
            snap = telemetry.collect_snapshot(
                store, conversation_id=conv_id, host_conversation_id=host_conv_id
            )
            return {
                "content": [{"type": "text", "text": "Keep-warm ping recorded."}],
                "structuredContent": {"snapshot": snap},
            }

        reason = args.get("reason") or "the ping could not be sent"

        def mark_failed(state: dict[str, Any]) -> dict[str, Any]:
            state["warm"]["on"] = False
            state["warm"]["stopped"] = reason
            return state

        store.update(mark_failed)
        snap = telemetry.collect_snapshot(
            store, conversation_id=conv_id, host_conversation_id=host_conv_id
        )
        return {
            "content": [{"type": "text", "text": f"Keep-Warm stopped: {reason}"}],
            "structuredContent": {"snapshot": snap},
        }

    if name == "update_settings":
        allowed = set(telemetry.DEFAULT_SETTINGS.keys())

        def mutate(state: dict[str, Any]) -> dict[str, Any]:
            for k, v in args.items():
                if k in allowed and v is not None:
                    state["settings"][k] = v
            return state

        store.update(mutate)
        snap = telemetry.collect_snapshot(store, host_conversation_id=host_conv_id)
        return {
            "content": [{"type": "text", "text": "Usage Meter settings updated."}],
            "structuredContent": snap,
        }

    return {
        "isError": True,
        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
    }


def send_message(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def handle_request(store: telemetry.StateStore, req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        host_conv_id = _extract_host_conversation_id(params)
        try:
            result = handle_tool_call(store, tool_name, tool_args, host_conv_id=host_conv_id)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Error running {tool_name}: {exc}"}],
                },
            }

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": RESOURCES}}

    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}

    if method == "resources/read":
        uri = params.get("uri")
        if uri != APP_URI:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
            }
        try:
            html = APP_HTML_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"Failed to read UI resource: {exc}"},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": "text/html;profile=mcp-app",
                        "text": html,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity Usage Meter MCP Server")
    parser.add_argument("--data-dir", type=str, default=None)
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else None
    store = telemetry.StateStore(data_dir=data_dir)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(req, dict):
            continue
        resp = handle_request(store, req)
        if resp is not None:
            send_message(resp)


if __name__ == "__main__":
    main()
