"""Telemetry, transcript parsing, SQLite sidebar titles, quota reading, and persistent state."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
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
    "fiveHourBudgetTokens": 9_500_000,
    "weekBudgetTokens": 34_000_000,
    "quotaSource": "auto",  # "auto" | "local" | "agy"
    "customContextWindow": 0,  # 0 = model default
}

DEFAULT_STATE: dict[str, Any] = {
    "settings": DEFAULT_SETTINGS.copy(),
    "ui": {
        "followActive": True,
        "selectedConversationId": None,
        "lastViewedConversationId": None,
        "lastViewedAt": 0,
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
    "agyCache": {
        "checkedAt": 0,
        "available": None,
        "groups": [],
        "fiveHour": None,
        "week": None,
    },
}


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_iso_ms(ts: str | None) -> int | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        cleaned = ts.strip().replace("Z", "+00:00").replace(" ", "T")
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
                raw.pop("_diag_hook", None)
                raw.pop("_diag_mcp", None)
                raw.pop("conversationMeta", None)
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


def discover_app_data_dirs() -> list[Path]:
    home = Path.home()
    candidates = [
        home / ".gemini" / "antigravity",
        home / ".gemini" / "antigravity-ide",
        home / ".gemini" / "antigravity-cli",
    ]
    return [p for p in candidates if p.is_dir()]


def discover_brain_dirs() -> list[Path]:
    return [d / "brain" for d in discover_app_data_dirs() if (d / "brain").is_dir()]


@dataclass
class _TranscriptCacheEntry:
    mtime_ns: int
    size: int
    parsed: dict[str, Any]


_TRANSCRIPT_CACHE: dict[str, _TranscriptCacheEntry] = {}
_SKILLS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_DB_META_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None


def read_conversation_summaries_db(force: bool = False) -> dict[str, dict[str, Any]]:
    """Read real sidebar titles, run status, and parent links from Antigravity's read-only summaries SQLite DB."""
    global _DB_META_CACHE
    now_s = time.time()
    if not force and _DB_META_CACHE and (now_s - _DB_META_CACHE[0] < 2.0):
        return _DB_META_CACHE[1]

    meta: dict[str, dict[str, Any]] = {}
    for app_dir in discover_app_data_dirs():
        db_path = app_dir / "conversation_summaries.db"
        if not db_path.is_file():
            continue
        conn = None
        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            cur = conn.execute(
                "SELECT conversation_id, title, preview, status, last_modified_time, "
                "last_user_input_time, parent_conversation_id, step_count "
                "FROM conversation_summaries"
            )
            for row in cur.fetchall():
                cid, title, preview, status, last_mod, last_user, parent_id, step_count = row
                if not cid:
                    continue
                clean_title = (title or preview or "").strip()
                mod_ms = parse_iso_ms(last_mod)
                user_ms = parse_iso_ms(last_user)
                is_running = "RUNNING" in str(status or "").upper()
                meta[cid] = {
                    "title": clean_title,
                    "running": is_running,
                    "status": str(status or ""),
                    "updateTimeMs": mod_ms,
                    "lastUserTimeMs": user_ms,
                    "parentId": (parent_id or "").strip(),
                    "stepCount": int(step_count or 0),
                }
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    _DB_META_CACHE = (now_s, meta)
    return meta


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


def find_agy_binary() -> str | None:
    """Locate the Antigravity CLI (`agy`) binary in PATH or standard per-user install paths."""
    found = shutil.which("agy")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        home / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/opt/homebrew/bin/agy"),
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def _clean_reset_time(ts: str | None) -> str | None:
    if not ts or not isinstance(ts, str):
        return None
    if ts.startswith("1970-01-01"):
        return None
    ms = parse_iso_ms(ts)
    if ms is None or ms <= 86_400_000:
        return None
    return ts


def _parse_agy_usage(payload: Any) -> list[dict[str, Any]]:
    """Parse `agy usage --json` groups & buckets into structured multi-pool quota records."""
    groups_raw: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        cmd = payload.get("command") or {}
        data = cmd.get("data") if isinstance(cmd, dict) else None
        if isinstance(data, dict) and isinstance(data.get("groups"), list):
            groups_raw = data["groups"]
        elif isinstance(payload.get("groups"), list):
            groups_raw = payload["groups"]

    parsed_groups: list[dict[str, Any]] = []
    for g in groups_raw:
        if not isinstance(g, dict):
            continue
        g_name = str(g.get("name") or "Models")
        g_key = "claude_gpt" if ("claude" in g_name.lower() or "gpt" in g_name.lower()) else "gemini"
        five_bucket = None
        week_bucket = None
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            win = str(b.get("window") or b.get("id") or "").lower()
            rem_frac = b.get("remaining_fraction")
            if rem_frac is None:
                rem_frac = b.get("remainingFraction")
            if rem_frac is None and b.get("remainingPercent") is not None:
                rem_frac = float(b["remainingPercent"]) / 100.0
            if rem_frac is None:
                continue
            rem_frac = max(0.0, min(1.0, float(rem_frac)))
            pct_left = round(rem_frac * 100)
            pct_used = max(0, min(100, 100 - pct_left))
            resets_at = _clean_reset_time(b.get("reset_time") or b.get("resetsAt") or b.get("resetTime"))
            rec = {
                "percentUsed": pct_used,
                "percentLeft": pct_left,
                "remainingFraction": round(rem_frac, 4),
                "resetsAt": resets_at,
                "source": "agy",
                "pool": g_name,
                "poolKey": g_key,
            }
            if "5h" in win or "five" in win:
                five_bucket = rec
            elif "week" in win or "7d" in win:
                week_bucket = rec
        if five_bucket or week_bucket:
            parsed_groups.append(
                {
                    "key": g_key,
                    "name": g_name,
                    "description": str(g.get("description") or ""),
                    "fiveHour": five_bucket,
                    "week": week_bucket,
                }
            )
    return parsed_groups


def fetch_agy_usage(store: StateStore, state: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Query `agy usage --json` if `agy` CLI is installed, cached at 60s (15s when lim95 is on)."""
    agy_cache = state.get("agyCache") or {}
    now = now_ms()
    lim_on = bool((state.get("lim") or {}).get("on"))
    ttl = 15_000 if lim_on else 60_000
    if not force and agy_cache.get("checkedAt") and (now - agy_cache["checkedAt"] < ttl) and agy_cache.get("groups"):
        return agy_cache

    agy_bin = find_agy_binary()
    if not agy_bin:
        new_cache = {
            "checkedAt": now,
            "available": False,
            "groups": [],
            "fiveHour": None,
            "week": None,
        }
        state["agyCache"] = new_cache
        store.write(state)
        return new_cache

    groups: list[dict[str, Any]] = []
    try:
        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": 10,
            "check": False,
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run([agy_bin, "usage", "--json"], **run_kwargs)
        if proc.returncode == 0 and proc.stdout.strip():
            raw = json.loads(proc.stdout)
            groups = _parse_agy_usage(raw)
    except Exception:
        pass

    if not groups and agy_cache.get("groups"):
        groups = agy_cache["groups"]

    default_group = groups[0] if groups else {}
    new_cache = {
        "checkedAt": now,
        "available": True,
        "groups": groups,
        "fiveHour": default_group.get("fiveHour"),
        "week": default_group.get("week"),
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


def _empty_conversation_record(conv_id: str, db_meta: dict[str, Any] | None, now: int) -> dict[str, Any]:
    """Synthesize a clean record for a brand-new conversation that has no transcript.jsonl yet."""
    title = (db_meta or {}).get("title") or "New conversation"
    return {
        "conversationId": conv_id,
        "transcriptPath": None,
        "title": "",
        "displayTitle": title,
        "model": None,
        "updatedAt": (db_meta or {}).get("updateTimeMs") or now,
        "stepCount": (db_meta or {}).get("stepCount") or 0,
        "ctxTokens": None,
        "inputTokens": 0,
        "cacheReadTokens": 0,
        "outputTokens": 0,
        "latestPlannerAt": None,
        "observedCacheGapMs": 0,
        "lastRealUserAt": None,
        "lastTurn": None,
        "breakdown": [],
        "events": [],
        "running": bool((db_meta or {}).get("running")),
        "parentId": (db_meta or {}).get("parentId") or "",
    }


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

    db_meta_map = read_conversation_summaries_db(force=force_quota)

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
        if mtime_ms < week_cutoff and idx >= 60:
            break
        parsed = parse_transcript(p)
        if not parsed:
            continue
        cid = parsed["conversationId"]
        db_m = db_meta_map.get(cid) or {}
        parsed = dict(parsed)
        parsed["displayTitle"] = db_m.get("title") or parsed["title"]
        parsed["running"] = bool(db_m.get("running"))
        parsed["parentId"] = db_m.get("parentId") or ""
        if db_m.get("updateTimeMs") and db_m["updateTimeMs"] > parsed["updatedAt"]:
            parsed["updatedAt"] = db_m["updateTimeMs"]
        parsed_by_id[cid] = parsed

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

    for cid, db_m in db_meta_map.items():
        if cid not in parsed_by_id and not db_m.get("parentId"):
            parsed_by_id[cid] = _empty_conversation_record(cid, db_m, now)

    auto_active_id: str | None = None
    auto_active_ts = -1

    for cid, p in parsed_by_id.items():
        if p.get("parentId"):
            continue
        if p.get("running"):
            ts = p.get("updatedAt") or 0
            if ts >= auto_active_ts:
                auto_active_ts = ts
                auto_active_id = cid

    if not auto_active_id:
        for cid, p in parsed_by_id.items():
            if p.get("parentId"):
                continue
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
    if conversation_id:
        desired_conv = conversation_id
        selection_source = "explicit"
    elif host_conversation_id:
        desired_conv = host_conversation_id
        selection_source = "host"
    elif not ui_state.get("followActive", True) and ui_state.get("selectedConversationId"):
        desired_conv = ui_state["selectedConversationId"]
        selection_source = "pinned"
    else:
        last_viewed_id = ui_state.get("lastViewedConversationId")
        last_viewed_at = int(ui_state.get("lastViewedAt") or 0)
        if last_viewed_id and (last_viewed_at >= auto_active_ts or not auto_active_id):
            desired_conv = last_viewed_id
            selection_source = "last_viewed"
        elif auto_active_id:
            desired_conv = auto_active_id
            selection_source = "auto"
        elif last_viewed_id:
            desired_conv = last_viewed_id
            selection_source = "last_viewed"

    target_parsed: dict[str, Any] | None = None
    if desired_conv:
        target_parsed = parsed_by_id.get(desired_conv)
        if target_parsed is None:
            target_parsed = _empty_conversation_record(desired_conv, db_meta_map.get(desired_conv), now)
            parsed_by_id[desired_conv] = target_parsed

    top_level = [p for p in parsed_by_id.values() if not p.get("parentId")]
    top_level.sort(
        key=lambda p: (1 if p.get("running") else 0, p.get("updatedAt") or 0),
        reverse=True,
    )
    recent_conversations: list[dict[str, Any]] = []
    for p in top_level[:60]:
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
                "title": p.get("displayTitle") or p["title"] or "New conversation",
                "firstPrompt": p["title"],
                "model": c_model,
                "ctxTokens": c_tok,
                "ctxPct": c_pct,
                "updatedAt": p["updatedAt"],
                "running": bool(p.get("running")),
                "cacheWarm": c_warm,
                "cacheAt": c_last,
                "cacheTtlMs": c_ttl,
                "isActive": cid == auto_active_id,
            }
        )

    model = (target_parsed or {}).get("model") or (
        active.get("modelName")
        if (target_parsed and target_parsed.get("conversationId") == active.get("conversationId"))
        else None
    )
    active_pool_key = "claude_gpt" if ("claude" in (model or "").lower() or "gpt" in (model or "").lower()) else "gemini"

    quota_source_pref = settings.get("quotaSource", "auto")
    agy_info = (
        fetch_agy_usage(store, state, force=force_quota)
        if quota_source_pref in ("auto", "agy")
        else {"available": False, "groups": [], "fiveHour": None, "week": None, "checkedAt": now}
    )

    agy_groups = agy_info.get("groups") or []
    matched_group = next((g for g in agy_groups if g.get("key") == active_pool_key), None)
    if matched_group is None and agy_groups:
        matched_group = agy_groups[0]

    five_budget = max(100_000, int(settings.get("fiveHourBudgetTokens") or 9_500_000))
    week_budget = max(500_000, int(settings.get("weekBudgetTokens") or 34_000_000))

    if quota_source_pref != "local" and matched_group and matched_group.get("fiveHour"):
        five_hour = dict(matched_group["fiveHour"])
        five_hour["tokens"] = five_h_eff
        five_hour["totalTokens"] = five_h_total
        five_hour["requests"] = five_h_reqs
        five_hour["budget"] = five_budget
    else:
        pct = min(100, round((five_h_eff / five_budget) * 100)) if five_h_eff > 0 else 0
        resets_at = iso_from_ms(five_h_oldest + FIVE_HOURS_MS) if five_h_oldest else None
        five_hour = {
            "percentUsed": pct,
            "percentLeft": max(0, 100 - pct),
            "resetsAt": resets_at,
            "source": "local",
            "pool": "Claude & GPT (est)" if active_pool_key == "claude_gpt" else "Gemini Models (est)",
            "poolKey": active_pool_key,
            "tokens": five_h_eff,
            "totalTokens": five_h_total,
            "requests": five_h_reqs,
            "budget": five_budget,
        }

    if quota_source_pref != "local" and matched_group and matched_group.get("week"):
        week = dict(matched_group["week"])
        week["tokens"] = week_eff
        week["totalTokens"] = week_total
        week["requests"] = week_reqs
        week["budget"] = week_budget
    else:
        pct = min(100, round((week_eff / week_budget) * 100)) if week_eff > 0 else 0
        resets_at = iso_from_ms(week_oldest + WEEK_MS) if week_oldest else None
        week = {
            "percentUsed": pct,
            "percentLeft": max(0, 100 - pct),
            "resetsAt": resets_at,
            "source": "local",
            "pool": "Claude & GPT (est)" if active_pool_key == "claude_gpt" else "Gemini Models (est)",
            "poolKey": active_pool_key,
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
    busy = bool((target_parsed or {}).get("running"))
    if not busy and active.get("busy") and active.get("conversationId") == target_id:
        if not active.get("lastActivityAt") or (now - active["lastActivityAt"] <= 10 * 60 * 1000):
            busy = True

    return {
        "now": now,
        "conversation": {
            "id": target_id,
            "title": (target_parsed or {}).get("displayTitle")
            or (target_parsed or {}).get("title")
            or "New conversation",
            "firstPrompt": (target_parsed or {}).get("title") or "",
            "model": model or "pending",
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
            "hostConversationId": host_conversation_id,
        },
        "cache": cache_obj,
        "fiveHour": five_hour,
        "week": week,
        "quotaGroups": agy_groups,
        "activePoolKey": active_pool_key,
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
