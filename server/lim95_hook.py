"""Antigravity lifecycle hook for Usage Meter (active session tracking + title sync + lim95 auto-pause)."""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import telemetry  # noqa: E402


def clock_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%H:%Mz")


def fmt_hm(ms: int) -> str:
    mins = max(1, round(ms / 60_000))
    if mins >= 60:
        return f"{mins // 60}h{mins % 60:02d}m"
    return f"{mins}m"


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return

    event = payload.get("hookEventName") or ""
    conv_id = payload.get("conversationId")
    transcript_path = payload.get("transcriptPath")
    model_name = payload.get("modelName")
    last_user_input = (payload.get("lastUserInput") or "").strip()

    store = telemetry.StateStore()
    now = telemetry.now_ms()

    is_warm_ping = (
        last_user_input == telemetry.WARM_PROMPT
        or last_user_input == telemetry.SHORT_WARM_PROMPT
    )

    def track_session(state: dict) -> dict:
        active = state["activeSession"]
        if conv_id:
            active["conversationId"] = conv_id
            if state.get("ui", {}).get("followActive", True):
                state["ui"]["lastViewedConversationId"] = conv_id
        if transcript_path:
            active["transcriptPath"] = transcript_path
        if model_name:
            active["modelName"] = model_name
        active["lastActivityAt"] = now

        if event == "PreInvocation":
            active["busy"] = True
            if payload.get("invocationNum", 1) == 1:
                active["turnStartAt"] = now
            if last_user_input and not is_warm_ping:
                active["lastUserMessageAt"] = now
                if state["warm"].get("on"):
                    state["warm"]["since"] = now
        elif event == "Stop":
            active["busy"] = False
        elif event == "SessionStart":
            active["busy"] = False
        return state

    state = store.update(track_session)

    if event in ("SessionStart", "Stop") or not state.get("conversationMeta"):
        try:
            telemetry.sync_conversation_meta_to_store(store)
        except Exception:
            pass

    if event != "PreInvocation":
        print("{}")
        return

    lim = state.get("lim") or {}
    if not lim.get("on"):
        print("{}")
        return

    fired_for_ms = telemetry.parse_iso_ms(lim.get("firedFor"))
    if fired_for_ms and fired_for_ms > now:
        print("{}")
        return

    snap = telemetry.collect_snapshot(store, conversation_id=conv_id, force_quota=False)
    five = snap.get("fiveHour") or {}
    pct = five.get("percentUsed")
    resets_at = five.get("resetsAt")
    lim_pct = int((state.get("settings") or {}).get("limPct") or 95)
    lim_pad_ms = int((state.get("settings") or {}).get("limPadMs") or 120_000)

    if pct is None or pct < lim_pct or not resets_at:
        print("{}")
        return

    reset_ms = telemetry.parse_iso_ms(resets_at)
    if reset_ms is None or reset_ms <= now:
        print("{}")
        return

    left_ms = max(0, reset_ms - now)
    wait_secs = math.ceil((left_ms + lim_pad_ms) / 1000)
    resume_at = now + wait_secs * 1000

    def mark_fired(st: dict) -> dict:
        st["lim"]["pending"] = False
        st["lim"]["firedAt"] = now
        st["lim"]["firedPct"] = pct
        st["lim"]["firedFor"] = resets_at
        st["lim"]["sleepSecs"] = wait_secs
        st["lim"]["resumeAt"] = resume_at
        st["lim"]["conversationId"] = conv_id
        return st

    store.update(mark_fired)

    source_note = "Antigravity quota" if five.get("source") == "agy" else "5-hour token budget"
    system_instruction = (
        f"lim95: the 5-hour usage limit ({source_note}) is at {pct}% and resets at "
        f"{clock_utc(reset_ms)} (in {fmt_hm(left_ms)}). Pause work right here. "
        f"Use the `schedule` tool to set a one-shot timer with `DurationSeconds: {wait_secs}` "
        f"(the remaining window plus 2 minutes) and a Prompt telling yourself to resume "
        f"the paused task where you left off. After calling `schedule`, stop calling tools "
        f"and wait until the timer fires."
    )
    user_notice = (
        f"**lim95:** 5-hour usage reached **{pct}%** ({source_note}). "
        f"Instructed Antigravity to pause and wait **{fmt_hm(wait_secs * 1000)}** "
        f"(until `{clock_utc(resume_at)}`), then resume automatically."
    )

    out = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": system_instruction,
                    "metadata": {
                        "user_markdown": user_notice,
                    },
                }
            }
        ]
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
