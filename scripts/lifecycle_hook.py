#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import lifecycle


SOURCES = ("qoder", "cursor", "codex", "workbuddy", "antigravity")
EVENTS = ("start", "stop", "end")
_MAX_STDIN_CHARS = 1048576


def _reject_constant(value: str) -> None:
    raise ValueError("non-JSON constant")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _absolute_path(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value and Path(value).is_absolute()


def normalize_event(source: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    event = dict(payload)
    if source == "antigravity":
        if "conversationId" in event and "session_id" not in event:
            event["session_id"] = event["conversationId"]
        if "transcriptPath" in event and "transcript_path" not in event:
            event["transcript_path"] = event["transcriptPath"]
        if "lastUserInput" in event and "last_user_input" not in event:
            event["last_user_input"] = event["lastUserInput"]
        if "terminationReason" in event and "termination_reason" not in event:
            event["termination_reason"] = event["terminationReason"]
        if "workspacePaths" in event:
            roots = event["workspacePaths"]
            if not isinstance(roots, list) or len(roots) > 1:
                return None
            if len(roots) == 1:
                if not _absolute_path(roots[0]):
                    return None
                event["cwd"] = roots[0]
            else:
                event["cwd"] = ""
        elif "cwd" in event:
            raw_cwd = event.get("cwd")
            if raw_cwd not in (None, "") and not _absolute_path(raw_cwd):
                return None
            event["cwd"] = str(raw_cwd or "")
        else:
            event["cwd"] = ""
        return event
    if source == "cursor" and "workspace_roots" in event:
        roots = event["workspace_roots"]
        if not isinstance(roots, list) or len(roots) != 1 or not _absolute_path(roots[0]):
            return None
        event["cwd"] = roots[0]
    if not _absolute_path(event.get("cwd")):
        return None
    return event


def _distiller_autostart_enabled() -> bool:
    value = os.environ.get("AKB_DISTILLER_AUTOSTART", "1")
    return str(value).strip().lower() not in {"0", "false", "no"}


def _maybe_warm_index(context: str) -> None:
    if context:
        return
    if os.environ.get("AKB_INDEX_NEEDS_WARMUP") != "1":
        return
    if not _distiller_autostart_enabled():
        return
    env = dict(os.environ)
    env.pop("AKB_HOOK_FAST_RECALL", None)
    subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("akb.py")), "search", "", "--limit", "1"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )
    os.environ.pop("AKB_INDEX_NEEDS_WARMUP", None)


def _recall_start(source: str, event: dict[str, Any]) -> dict[str, Any] | None:
    if source == "antigravity":
        query = str(event.get("last_user_input") or "").strip()[:300]
        context = lifecycle.recall(event.get("cwd", ""), query=query, allow_global=True)
        _maybe_warm_index(context)
        if not context:
            return {}
        return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
    context = lifecycle.recall(event["cwd"])
    _maybe_warm_index(context)
    if not context:
        return None
    if source == "cursor":
        return {"additional_context": context}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}


def run(source: str, event_name: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    event = normalize_event(source, payload)
    if event is None:
        return {} if source == "antigravity" else None
    if event_name == "start":
        previous_fast = os.environ.get("AKB_HOOK_FAST_RECALL")
        os.environ["AKB_HOOK_FAST_RECALL"] = "1"
        try:
            return _recall_start(source, event)
        finally:
            if previous_fast is None:
                os.environ.pop("AKB_HOOK_FAST_RECALL", None)
            else:
                os.environ["AKB_HOOK_FAST_RECALL"] = previous_fast
    if source == "antigravity":
        if str(event.get("termination_reason") or "").upper() in {"USER_CANCELED", "ERROR"}:
            return {}
        if _absolute_path(event.get("transcript_path")):
            lifecycle.capture(source, event)
        return {}
    if not _absolute_path(event.get("transcript_path")):
        return None
    # stop_hook_active is not a capture guard: no follow-up is ever requested.
    lifecycle.capture(source, event)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local knowledge lifecycle hook")
    parser.add_argument("source", choices=SOURCES)
    parser.add_argument("event", choices=EVENTS)
    args = parser.parse_args(argv)
    raw = sys.stdin.read(_MAX_STDIN_CHARS + 1)
    if len(raw) > _MAX_STDIN_CHARS:
        # Fixed text only: never echo the payload.
        print("akb lifecycle hook: input exceeds size limit", file=sys.stderr)
        if args.source == "antigravity":
            print("{}")
        return 0
    try:
        payload = json.loads(raw, parse_constant=_reject_constant, object_pairs_hook=_object)
        if not isinstance(payload, dict):
            return 0
        output = run(args.source, args.event, payload)
        if output is not None:
            print(json.dumps(output, ensure_ascii=False))
    except Exception:
        # Never print exception messages, paths, payloads or transcript contents.
        print("akb lifecycle hook: input or processing failed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
