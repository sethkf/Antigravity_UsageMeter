"""Telemetry, transcript parsing, ConversationService titles, quota reading, and persistent state."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FIVE_MIN_MS = 5 * 60 * 1000
ONE_HOUR_MS = 60 * 60 * 1000
FIVE_HOURS_MS = 5 * ONE_HOUR_MS
WEEK_MS = 7 * 24 * ONE_HOUR_MS

WARM_PROMPT = 'keep cache warm. respond only with "understood".'
SHORT_WARM_PROMPT = "another ping. respond '.'"
FULL_PING_EVERY_MS = 24 * ONE_HOUR_MS

DEFAULT_SETTINGS: dict[str, Any] = {
    "keepWarmShutoffHours": 24,
    "warmLeadMs": 3 * 60 * 1000,
    "warmLead5mMs": 45 * 1000,
    "allowFiveMinWarm": False,
    "cacheTtlMode": "auto",  # "auto" | "5m" | "1h"
    "limPct": 95,
    "limPadMs": 2 * 60 * 1000,
    "fiveHourBudgetTokens": 5_000_000,
    "weekBudgetTokens": 35_000_000,
    "quotaSource": "auto",  # "auto" | "local" | "agy"
    "customContextWindow": 0,  # 0 = model default
}

DEFAULT_STATE: dict[str, Any] = {
    "settings": DEFAULT_SETTINGS.copy(),
    "ui": {
        "followActive": True,
        "selectedConversationId": None,
        "lastViewedConversationId": None,
    },
    "warm": {
        "on": False,
        "since": None,
        "pings": 0,
        "lastPingAt": None,
        "lastCost": None,
        "stopped": None,
        "fullPingAt": {},
    },
    "lim": {
        "on": False,
        "pending": False,
        "firedAt": None,
        "firedPct": None,
        "firedFor": None,
        "sleepSecs": None,
        "resumeAt": None,
        "conversationId": None,
    },
    "activeSession": {
        "conversationId": None,
        "transcriptPath": None,
        "modelName": None,
        "busy": False,
        "turnStartAt": None,
        "lastActivityAt": None,
        "lastUserMessageAt": None,
    },
    "conversationMeta": {},
    "agyCache": {
        "checkedAt": 0,
        "available": None,
        "fiveHour": None,
        "week": None,
        "raw": None,
    },
}


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_iso_ms(ts: str | None) -> int | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        cleaned = ts.replace("Z", "+00:00")
        cleaned = re.sub(r"(\.\d{6})\d+", r"\1", cleaned)
        return int(datetime.fromisoformat(cleaned).timestamp() * 1000)
    except Exception:
        return None


def iso_from_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_default_data_dir() -> Path:
    env_dir = os.environ.get("PLUGIN_DATA")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "config" / "plugins" / "data" / "usage-meter"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class StateStore:
    """Atomic JSON file state shared between the MCP server and lifecycle hooks."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir or get_default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"

    def read(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return _deep_merge(DEFAULT_STATE, {})
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return _deep_merge(DEFAULT_STATE, raw)
        except Exception:
            pass
        return _deep_merge(DEFAULT_STATE, {})

    def write(self, state: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.data_dir / f"state.{os.getpid()}.{time.time_ns()}.tmp"
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, self.state_path)
                return
            except PermissionError:
                time.sleep(0.03 * (attempt + 1))
        try:
            self.state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass

    def update(self, mutator) -> dict[str, Any]:
        state = self.read()
        updated = mutator(state)
        if updated is not None:
            state = updated
        self.write(state)
        return state


def infer_context_window(model: str | None, custom_window: int = 0) -> int:
    if custom_window and custom_window > 0:
        return custom_window
    m = (model or "").lower()
    if "claude" in m:
        if "1m" in m:
            return 1_000_000
        return 200_000
    if "gpt-5" in m or "gpt-4.1" in m:
        return 400_000
    if "gpt-4" in m or "o1" in m or "o3" in m:
        return 200_000
    if "gemini" in m:
        if "2m" in m:
            return 2_000_000
        return 1_000_000
    return 1_000_000


def discover_brain_dirs() -> list[Path]:
    home = Path.home()
    candidates = [
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-ide" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
    ]
    return [p for p in candidates if p.is_dir()]


@dataclass
class _TranscriptCacheEntry:
    mtime_ns: int
    size: int
    parsed: dict[str, Any]


_TRANSCRIPT_CACHE: dict[str, _TranscriptCacheEntry] = {}
_SKILLS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_CONV_META_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None


def fetch_conversation_service_meta(force: bool = False) -> dict[str, dict[str, Any]]:
    """Query Antigravity's documented ConversationService/ListConversations for real sidebar titles & runState."""
    global _CONV_META_CACHE
    now_s = time.time()
    if not force and _CONV_META_CACHE and (now_s - _CONV_META_CACHE[0] < 4.0):
        return _CONV_META_CACHE[1]

    ls = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not ls or not csrf:
        return {}

    meta: dict[str, dict[str, Any]] = {}
    try:
        req = urllib.request.Request(
            f"http://{ls}/product.v1.ConversationService/ListConversations",
            data=json.dumps({"pageSize": 100, "includeArchived": False}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for c in data.get("conversations") or []:
            cid = c.get("id")
            if not cid:
                continue
            ann = c.get("annotations") or {}
            st = c.get("state") or {}
            title = (ann.get("title") or st.get("summary") or "").strip()
            meta[cid] = {
                "title": title,
                "summary": (st.get("summary") or "").strip(),
                "runState": st.get("runState") or "RUN_STATE_IDLE",
                "updateTimeMs": parse_iso_ms(st.get("updateTime")),
                "pinned": bool(ann.get("pinned")),
                "starred": bool(ann.get("starred")),
            }
        _CONV_META_CACHE = (now_s, meta)
    except Exception:
        pass
    return meta


def sync_conversation_meta_to_store(store: StateStore) -> dict[str, dict[str, Any]]:
    """Fetch conversation metadata (titles/runState) and persist non-secret titles to state.json."""
    fresh = fetch_conversation_service_meta(force=True)
    if not fresh:
        return {}

    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        existing = dict(state.get("conversationMeta") or {})
        existing.update(fresh)
        if len(existing) > 200:
            ranked = sorted(
                existing.items(),
                key=lambda kv: kv[1].get("updateTimeMs") or 0,
                reverse=True,
            )[:200]
            existing = dict(ranked)
        state["conversationMeta"] = existing
        return state

    store.update(mutate)
    return fresh


def _extract_user_title(content: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
    text = (m.group(1) if m else content).strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > 72:
        return text[:69] + "..."
    return text or "Untitled conversation"


def _is_warm_ping_text(content: str) -> bool:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
    text = (m.group(1) if m else content).strip()
    return text == WARM_PROMPT or text == SHORT_WARM_PROMPT


def parse_transcript(path: Path) -> dict[str, Any]:
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        return {}
    cached = _TRANSCRIPT_CACHE.get(key)
    if cached and cached.mtime_ns == st.st_mtime_ns and cached.size == st.st_size:
        return cached.parsed

    conv_id = path.parent.parent.parent.name
    title = conv_id[:8]
    model: str | None = None
    step_count = 0
    latest_ctx_tokens: int | None = None
    latest_input_tokens: int = 0
    latest_cache_read_tokens: int = 0
    latest_output_tokens: int = 0
    latest_planner_at: int | None = None
    observed_cache_gap_ms: int = 0
    prev_planner_at: int | None = None
    last_real_user_at: int | None = None

    turn_start_at: int | None = None
    turn_start_ctx: int | None = None
    turn_out_tokens: int = 0
    turn_end_at: int | None = None
    turn_end_ctx: int | None = None

    initial_overhead_tokens: int = 0
    chars_user = 0
    chars_model = 0
    chars_thinking = 0
    chars_tools = 0
    chars_system = 0

    events: list[dict[str, Any]] = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                step_count += 1
                step_type = row.get("type", "")
                ts_ms = parse_iso_ms(row.get("created_at"))
                content = row.get("content") or ""

                if step_type == "USER_INPUT":
                    if title == conv_id[:8] and content:
                        title = _extract_user_title(content)
                    chars_user += len(content)
                    if ts_ms is not None and not _is_warm_ping_text(content):
                        last_real_user_at = ts_ms
                    turn_start_at = ts_ms
                    turn_start_ctx = latest_ctx_tokens
                    turn_out_tokens = 0
                    turn_end_at = ts_ms
                    turn_end_ctx = latest_ctx_tokens
                elif step_type == "PLANNER_RESPONSE":
                    if row.get("model"):
                        model = row["model"]
                    inp = int(row.get("input_tokens") or 0)
                    cache_r = int(row.get("cache_read_tokens") or 0)
                    out = int(row.get("output_tokens") or 0)
                    total_ctx = inp + cache_r
                    if initial_overhead_tokens == 0 and total_ctx > 0:
                        initial_overhead_tokens = max(0, total_ctx - max(1, chars_user // 4))
                    if cache_r > 0 and prev_planner_at is not None and ts_ms is not None:
                        gap = ts_ms - prev_planner_at
                        if gap > observed_cache_gap_ms:
                            observed_cache_gap_ms = gap
                    if ts_ms is not None:
                        prev_planner_at = ts_ms
                        latest_planner_at = ts_ms
                        turn_end_at = ts_ms
                    if total_ctx > 0:
                        latest_ctx_tokens = total_ctx
                        latest_input_tokens = inp
                        latest_cache_read_tokens = cache_r
                        latest_output_tokens = out
                        turn_end_ctx = total_ctx
                    turn_out_tokens += out
                    chars_model += len(content)
                    chars_thinking += len(row.get("thinking") or "")
                    tool_calls = row.get("tool_calls") or []
                    if tool_calls:
                        chars_tools += len(json.dumps(tool_calls))
                    if ts_ms is not None and (inp > 0 or cache_r > 0 or out > 0):
                        eff = inp + out + int(cache_r * 0.1)
                        events.append(
                            {
                                "at": ts_ms,
                                "in": inp,
                                "cache": cache_r,
                                "out": out,
                                "eff": eff,
                                "total": inp + cache_r + out,
                            }
                        )
                elif step_type == "SYSTEM_MESSAGE":
                    chars_system += len(content)
                else:
                    chars_tools += len(content)
    except OSError:
        return {}

    last_turn: dict[str, Any] | None = None
    if turn_start_at is not None and turn_end_at is not None and turn_out_tokens > 0:
        secs = max(0, round((turn_end_at - turn_start_at) / 1000))
        ctx_delta = (
            (turn_end_ctx - turn_start_ctx)
            if (turn_end_ctx is not None and turn_start_ctx is not None)
            else None
        )
        last_turn = {
            "seconds": secs,
            "ctxDelta": ctx_delta,
            "outTokens": turn_out_tokens,
        }

    breakdown_categories: list[dict[str, Any]] = []
    if latest_ctx_tokens and latest_ctx_tokens > 0:
        sys_base = min(initial_overhead_tokens, latest_ctx_tokens)
        remaining = max(0, latest_ctx_tokens - sys_base)
        weights = [
            ("Tool calls & outputs", chars_tools),
            ("Model replies", chars_model),
            ("Model thinking", chars_thinking),
            ("User prompts", chars_user),
            ("System notices", chars_system),
        ]
        total_chars = sum(w for _, w in weights)
        if sys_base > 0:
            breakdown_categories.append({"name": "System prompt & tools", "tokens": sys_base})
        if total_chars > 0 and remaining > 0:
            for name, ch in weights:
                tok = round(remaining * (ch / total_chars))
                if tok > 0:
                    breakdown_categories.append({"name": name, "tokens": tok})
        breakdown_categories.sort(key=lambda x: x["tokens"], reverse=True)

    parsed = {
        "conversationId": conv_id,
        "transcriptPath": str(path),
        "title": title,
        "model": model,
        "updatedAt": int(st.st_mtime * 1000),
        "stepCount": step_count,
        "ctxTokens": latest_ctx_tokens,
        "inputTokens": latest_input_tokens,
        "cacheReadTokens": latest_cache_read_tokens,
        "outputTokens": latest_output_tokens,
        "latestPlannerAt": latest_planner_at,
        "observedCacheGapMs": observed_cache_gap_ms,
        "lastRealUserAt": last_real_user_at,
        "lastTurn": last_turn,
        "breakdown": breakdown_categories,
        "events": events,
    }
    _TRANSCRIPT_CACHE[key] = _TranscriptCacheEntry(
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
        parsed=parsed,
    )
    return parsed


def estimate_skill_listings() -> list[dict[str, Any]]:
    """Estimate per-source token overhead of skill frontmatter listings."""
    global _SKILLS_CACHE
    now = time.time()
    if _SKILLS_CACHE and now - _SKILLS_CACHE[0] < 60:
        return _SKILLS_CACHE[1]

    home = Path.home()
    by_source: dict[str, int] = {}

    def scan_skills_root(root: Path, label: str) -> None:
        if not root.is_dir():
            return
        for skill_md in root.glob("*/SKILL.md"):
            try:
                head = skill_md.read_text(encoding="utf-8", errors="replace")[:1500]
                m = re.match(r"^---\s*\n(.*?)\n---", head, re.DOTALL)
                snippet = m.group(1) if m else head[:400]
                tokens = max(15, len(snippet) // 4)
                by_source[label] = by_source.get(label, 0) + tokens
            except OSError:
                continue

    plugins_dir = home / ".gemini" / "config" / "plugins"
    if plugins_dir.is_dir():
        for pdir in plugins_dir.iterdir():
            if pdir.is_dir() and (pdir / "plugin.json").exists():
                scan_skills_root(pdir / "skills", f"plugin:{pdir.name}")

    scan_skills_root(home / ".gemini" / "config" / "skills", "(user skills)")
    scan_skills_root(home / ".gemini" / "antigravity" / "builtin" / "skills", "(built-in)")

    ranked = [
        {"name": k, "tokens": v}
        for k, v in sorted(by_source.items(), key=lambda kv: kv[1], reverse=True)
    ][:10]
    _SKILLS_CACHE = (now, ranked)
    return ranked


def _parse_agy_usage(payload: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Best-effort extraction of 5-hour and 7-day quota readings from `agy usage --json`."""
    five_hour = None
    week = None

    def inspect_obj(obj: Any) -> None:
        nonlocal five_hour, week
        if isinstance(obj, list):
            for item in obj:
                inspect_obj(item)
            return
        if not isinstance(obj, dict):
            return
        kind = str(obj.get("kind") or obj.get("window") or obj.get("period") or obj.get("type") or "").lower()
        pct = obj.get("percentUsed")
        if pct is None and obj.get("remainingPercent") is not None:
            pct = 100 - float(obj["remainingPercent"])
        if pct is None and obj.get("remainingFraction") is not None:
            pct = round((1.0 - float(obj["remainingFraction"])) * 100)
        resets_at = obj.get("resetsAt") or obj.get("resetTime") or obj.get("reset_at")
        if pct is not None:
            reading = {"percentUsed": round(float(pct)), "resetsAt": resets_at, "source": "agy"}
            if "five" in kind or "5h" in kind or "5_hour" in kind:
                if five_hour is None or reading["percentUsed"] > five_hour["percentUsed"]:
                    five_hour = reading
            elif "seven" in kind or "week" in kind or "7d" in kind:
                if week is None or reading["percentUsed"] > week["percentUsed"]:
                    week = reading
        for v in obj.values():
            if isinstance(v, (dict, list)):
                inspect_obj(v)

    inspect_obj(payload)
    return five_hour, week


def fetch_agy_usage(store: StateStore, state: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Query `agy usage --json` if `agy` CLI is installed, cached at 60s (15s when lim95 is on)."""
    agy_cache = state.get("agyCache") or {}
    now = now_ms()
    lim_on = bool((state.get("lim") or {}).get("on"))
    ttl = 15_000 if lim_on else 60_000
    if not force and agy_cache.get("checkedAt") and (now - agy_cache["checkedAt"] < ttl):
        return agy_cache

    agy_bin = shutil.which("agy")
    if not agy_bin:
        new_cache = {
            "checkedAt": now,
            "available": False,
            "fiveHour": None,
            "week": None,
            "raw": None,
        }
        state["agyCache"] = new_cache
        store.write(state)
        return new_cache

    five_hour = None
    week = None
    try:
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw = json.loads(proc.stdout)
            five_hour, week = _parse_agy_usage(raw)
    except Exception:
        pass

    new_cache = {
        "checkedAt": now,
        "available": True,
        "fiveHour": five_hour,
        "week": week,
        "raw": None,
    }
    state["agyCache"] = new_cache
    store.write(state)
    return new_cache


def _resolve_cache_ttl(settings: dict[str, Any], observed_gap_ms: int) -> int:
    ttl_mode = settings.get("cacheTtlMode", "auto")
    if ttl_mode == "1h":
        return ONE_HOUR_MS
    if ttl_mode == "5m":
        return FIVE_MIN_MS
    return ONE_HOUR_MS if observed_gap_ms > FIVE_MIN_MS + 15_000 else FIVE_MIN_MS


def collect_snapshot(
    store: StateStore,
    conversation_id: str | None = None,
    force_quota: bool = False,
    host_conversation_id: str | None = None,
) -> dict[str, Any]:
    """Build the full Usage Meter snapshot for the MCP App UI and tools."""
    now = now_ms()
    state = store.read()
    settings = state["settings"]
    ui_state = state["ui"]
    warm = state["warm"]
    lim = state["lim"]
    active = state["activeSession"]

    stored_meta = dict(state.get("conversationMeta") or {})
    live_meta = fetch_conversation_service_meta(force=force_quota)
    if live_meta:
        stored_meta.update(live_meta)

    transcript_files: list[Path] = []
    for bdir in discover_brain_dirs():
        for tpath in bdir.glob("*/.system_generated/logs/transcript.jsonl"):
            transcript_files.append(tpath)

    scored_files: list[tuple[float, Path]] = []
    for p in transcript_files:
        try:
            scored_files.append((p.stat().st_mtime, p))
        except OSError:
            continue
    scored_files.sort(key=lambda x: x[0], reverse=True)

    week_cutoff = now - WEEK_MS
    five_h_cutoff = now - FIVE_HOURS_MS

    parsed_by_id: dict[str, dict[str, Any]] = {}
    recent_conversations: list[dict[str, Any]] = []
    five_h_eff = 0
    five_h_total = 0
    five_h_reqs = 0
    five_h_oldest: int | None = None
    week_eff = 0
    week_total = 0
    week_reqs = 0
    week_oldest: int | None = None

    for idx, (mtime_s, p) in enumerate(scored_files):
        mtime_ms = int(mtime_s * 1000)
        if mtime_ms < week_cutoff and idx >= 50:
            break
        parsed = parse_transcript(p)
        if not parsed:
            continue
        cid = parsed["conversationId"]
        parsed_by_id[cid] = parsed

        meta = stored_meta.get(cid) or {}
        display_title = meta.get("title") or parsed["title"]
        parsed["displayTitle"] = display_title
        parsed["pinned"] = bool(meta.get("pinned"))
        parsed["runState"] = meta.get("runState") or "RUN_STATE_IDLE"
        if meta.get("updateTimeMs") and meta["updateTimeMs"] > parsed["updatedAt"]:
            parsed["updatedAt"] = meta["updateTimeMs"]

        for ev in parsed.get("events") or []:
            at = ev["at"]
            if at >= week_cutoff:
                week_eff += ev["eff"]
                week_total += ev["total"]
                week_reqs += 1
                if week_oldest is None or at < week_oldest:
                    week_oldest = at
                if at >= five_h_cutoff:
                    five_h_eff += ev["eff"]
                    five_h_total += ev["total"]
                    five_h_reqs += 1
                    if five_h_oldest is None or at < five_h_oldest:
                        five_h_oldest = at

    auto_active_id: str | None = None
    auto_active_ts = -1

    for cid, p in parsed_by_id.items():
        if p.get("runState") == "RUN_STATE_RUNNING":
            ts = p.get("updatedAt") or 0
            if ts >= auto_active_ts:
                auto_active_ts = ts
                auto_active_id = cid

    if not auto_active_id:
        for cid, p in parsed_by_id.items():
            ts = p.get("updatedAt") or 0
            if ts > auto_active_ts:
                auto_active_ts = ts
                auto_active_id = cid
        hook_cid = active.get("conversationId")
        hook_ts = active.get("lastActivityAt") or 0
        if hook_cid and hook_cid in parsed_by_id and hook_ts >= auto_active_ts:
            auto_active_id = hook_cid
            auto_active_ts = hook_ts

    selection_source = "auto"
    desired_conv: str | None = None
    if conversation_id and conversation_id in parsed_by_id:
        desired_conv = conversation_id
        selection_source = "explicit"
    elif host_conversation_id and host_conversation_id in parsed_by_id:
        desired_conv = host_conversation_id
        selection_source = "host"
    elif not ui_state.get("followActive", True) and ui_state.get("selectedConversationId") in parsed_by_id:
        desired_conv = ui_state["selectedConversationId"]
        selection_source = "pinned"
    elif auto_active_id and auto_active_id in parsed_by_id:
        desired_conv = auto_active_id
        selection_source = "auto"
    elif ui_state.get("lastViewedConversationId") in parsed_by_id:
        desired_conv = ui_state["lastViewedConversationId"]
        selection_source = "last_viewed"

    target_parsed = parsed_by_id.get(desired_conv) if desired_conv else None
    if target_parsed is None and active.get("transcriptPath"):
        ap = Path(active["transcriptPath"])
        if ap.is_file():
            target_parsed = parse_transcript(ap)
            meta = stored_meta.get(target_parsed["conversationId"]) or {}
            target_parsed["displayTitle"] = meta.get("title") or target_parsed["title"]
            target_parsed["pinned"] = bool(meta.get("pinned"))
            target_parsed["runState"] = meta.get("runState") or "RUN_STATE_IDLE"

    if target_parsed and target_parsed.get("conversationId"):
        resolved_id = target_parsed["conversationId"]
        if ui_state.get("lastViewedConversationId") != resolved_id:
            state["ui"]["lastViewedConversationId"] = resolved_id
            store.write(state)

    all_parsed = sorted(
        parsed_by_id.values(),
        key=lambda p: (1 if p.get("runState") == "RUN_STATE_RUNNING" else 0, p.get("updatedAt") or 0),
        reverse=True,
    )
    for p in all_parsed[:60]:
        cid = p["conversationId"]
        c_model = p.get("model") or "unknown"
        c_win = infer_context_window(c_model, int(settings.get("customContextWindow") or 0))
        c_tok = p.get("ctxTokens")
        c_pct = round((c_tok / c_win) * 100, 1) if (c_tok is not None and c_win > 0) else None
        c_ttl = _resolve_cache_ttl(settings, p.get("observedCacheGapMs") or 0)
        c_last = p.get("latestPlannerAt")
        c_warm = bool(c_last and (c_last + c_ttl > now))
        recent_conversations.append(
            {
                "conversationId": cid,
                "title": p.get("displayTitle") or p["title"],
                "firstPrompt": p["title"],
                "model": c_model,
                "ctxTokens": c_tok,
                "ctxPct": c_pct,
                "updatedAt": p["updatedAt"],
                "running": p.get("runState") == "RUN_STATE_RUNNING",
                "pinned": bool(p.get("pinned")),
                "cacheWarm": c_warm,
                "cacheAt": c_last,
                "cacheTtlMs": c_ttl,
                "isActive": cid == auto_active_id,
            }
        )

    quota_source_pref = settings.get("quotaSource", "auto")
    agy_info = (
        fetch_agy_usage(store, state, force=force_quota)
        if quota_source_pref in ("auto", "agy")
        else {"available": False, "fiveHour": None, "week": None, "checkedAt": now}
    )

    five_budget = max(100_000, int(settings.get("fiveHourBudgetTokens") or 5_000_000))
    week_budget = max(500_000, int(settings.get("weekBudgetTokens") or 35_000_000))

    if quota_source_pref != "local" and agy_info.get("fiveHour"):
        five_hour = dict(agy_info["fiveHour"])
        five_hour["tokens"] = five_h_eff
        five_hour["totalTokens"] = five_h_total
        five_hour["requests"] = five_h_reqs
        five_hour["budget"] = five_budget
    else:
        pct = min(100, round((five_h_eff / five_budget) * 100)) if five_h_eff > 0 else 0
        resets_at = iso_from_ms(five_h_oldest + FIVE_HOURS_MS) if five_h_oldest else None
        five_hour = {
            "percentUsed": pct,
            "resetsAt": resets_at,
            "source": "local",
            "tokens": five_h_eff,
            "totalTokens": five_h_total,
            "requests": five_h_reqs,
            "budget": five_budget,
        }

    if quota_source_pref != "local" and agy_info.get("week"):
        week = dict(agy_info["week"])
        week["tokens"] = week_eff
        week["totalTokens"] = week_total
        week["requests"] = week_reqs
        week["budget"] = week_budget
    else:
        pct = min(100, round((week_eff / week_budget) * 100)) if week_eff > 0 else 0
        resets_at = iso_from_ms(week_oldest + WEEK_MS) if week_oldest else None
        week = {
            "percentUsed": pct,
            "resetsAt": resets_at,
            "source": "local",
            "tokens": week_eff,
            "totalTokens": week_total,
            "requests": week_reqs,
            "budget": week_budget,
        }

    week["paceFast"] = False
    week["elapsedPct"] = None
    if week.get("resetsAt"):
        reset_ms = parse_iso_ms(week["resetsAt"])
        if reset_ms is not None:
            left_ms = max(0, reset_ms - now)
            elapsed_pct = ((WEEK_MS - left_ms) / WEEK_MS) * 100.0
            week["elapsedPct"] = round(elapsed_pct, 1)
            week["paceFast"] = week["percentUsed"] > elapsed_pct + 5

    model = (target_parsed or {}).get("model") or active.get("modelName")
    ctx_window = infer_context_window(model, int(settings.get("customContextWindow") or 0))
    ctx_tokens = (target_parsed or {}).get("ctxTokens")
    ctx_pct = round((ctx_tokens / ctx_window) * 100, 1) if (ctx_tokens is not None and ctx_window > 0) else None
    compact_at = round(ctx_window * 0.85) if ctx_window > 0 else None

    observed_gap = (target_parsed or {}).get("observedCacheGapMs") or 0
    cache_ttl_ms = _resolve_cache_ttl(settings, observed_gap)

    cache_obj = None
    latest_planner_at = (target_parsed or {}).get("latestPlannerAt")
    if latest_planner_at:
        inp = (target_parsed or {}).get("inputTokens") or 0
        cr = (target_parsed or {}).get("cacheReadTokens") or 0
        hit_pct = round((cr / (inp + cr)) * 100) if (inp + cr) > 0 else 0
        cache_obj = {
            "at": latest_planner_at,
            "ttlMs": cache_ttl_ms,
            "kind": "1-hour" if cache_ttl_ms == ONE_HOUR_MS else "5-minute",
            "hitPct": hit_pct,
            "cacheReadTokens": cr,
            "freshInputTokens": inp,
        }

    target_id = (target_parsed or {}).get("conversationId")
    busy = (target_parsed or {}).get("runState") == "RUN_STATE_RUNNING"
    if not busy and active.get("busy") and active.get("conversationId") == target_id:
        if not active.get("lastActivityAt") or (now - active["lastActivityAt"] <= 10 * 60 * 1000):
            busy = True

    return {
        "now": now,
        "conversation": {
            "id": target_id,
            "title": (target_parsed or {}).get("displayTitle")
            or (target_parsed or {}).get("title")
            or "No active conversation",
            "firstPrompt": (target_parsed or {}).get("title") or "",
            "model": model or "unknown",
            "stepCount": (target_parsed or {}).get("stepCount") or 0,
            "ctxTokens": ctx_tokens,
            "ctxWindow": ctx_window,
            "ctxPct": ctx_pct,
            "compactAt": compact_at,
            "inputTokens": (target_parsed or {}).get("inputTokens") or 0,
            "cacheReadTokens": (target_parsed or {}).get("cacheReadTokens") or 0,
            "outputTokens": (target_parsed or {}).get("outputTokens") or 0,
            "lastTurn": (target_parsed or {}).get("lastTurn"),
            "breakdown": (target_parsed or {}).get("breakdown") or [],
            "lastRealUserAt": (target_parsed or {}).get("lastRealUserAt"),
            "busy": busy,
        },
        "ui": {
            "followActive": bool(ui_state.get("followActive", True)),
            "selectedConversationId": ui_state.get("selectedConversationId"),
            "lastViewedConversationId": ui_state.get("lastViewedConversationId"),
            "activeConversationId": auto_active_id,
            "selectionSource": selection_source,
            "hostBound": bool(host_conversation_id),
        },
        "cache": cache_obj,
        "fiveHour": five_hour,
        "week": week,
        "agyAvailable": bool(agy_info.get("available")),
        "checkedAt": agy_info.get("checkedAt") or now,
        "warm": warm,
        "lim": lim,
        "settings": settings,
        "skillListings": estimate_skill_listings(),
        "recentConversations": recent_conversations,
    }


def compute_ping_prompt(store: StateStore, conversation_id: str) -> str:
    """Return full warm prompt once per 24h per chat, short prompt otherwise."""
    now = now_ms()
    chosen = WARM_PROMPT

    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        nonlocal chosen
        warm = state["warm"]
        full_map = dict(warm.get("fullPingAt") or {})
        last_at = full_map.get(conversation_id)
        if last_at is not None and (now - last_at) < FULL_PING_EVERY_MS:
            chosen = SHORT_WARM_PROMPT
        else:
            kept = {k: v for k, v in full_map.items() if (now - v) < FULL_PING_EVERY_MS}
            kept[conversation_id] = now
            warm["fullPingAt"] = kept
            chosen = WARM_PROMPT
        return state

    store.update(mutate)
    return chosen
