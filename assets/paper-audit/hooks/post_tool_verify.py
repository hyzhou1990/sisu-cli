#!/usr/bin/env python3
"""PostToolUse session binder & diagnostic observer for SiSu /audit.

Note: xai-grok-hooks treats PostToolUse as GateKind::Observe (stdout is not fed back
to the model). This hook performs two critical background duties:
  1. Session binding (fixes P0-6): Because host-engine shell tools may not inherit
     `GROK_SESSION_ID`, while PostToolUse ALWAYS receives the authoritative engine
     `sessionId`, when `paper_audit.py inventory` or `preflight` completes this hook
     atomically binds `event.sessionId` into the active lock's `session_id` /
     `session_ids` under the shared `.flock` mutex so `pre_tool_guard.py` (bare pip
     guard) and `on_interrupt_export.py` (StopCancelled/StopFailure) fire reliably!
  2. Export diagnostics: records lightweight export observation metadata into
     `run_state.json`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def locks_dir() -> Path:
    sisu_home = Path(os.environ.get("SISU_HOME") or os.environ.get("SISU_CLI_HOME") or str(Path.home() / ".sisu"))
    return sisu_home / "tools" / "paper_audit" / "locks"


@contextmanager
def _dir_lock_mutex(lock_file: Path):
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    meta_path = lock_file.parent / f"{lock_file.name}.flock"
    try:
        import fcntl  # POSIX only

        with meta_path.open("a+") as mf:
            fcntl.flock(mf.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(mf.fileno(), fcntl.LOCK_UN)
    except ImportError:
        yield


def _bind_session_id_to_lock(lock_path: Path, session_id: str, expected_run_id: str = "") -> bool:
    if not session_id or not lock_path.exists():
        return False
    try:
        with _dir_lock_mutex(lock_path):
            if not lock_path.exists():
                return False
            data = json.loads(lock_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("active") is not True:
                return False
            if expected_run_id and data.get("run_id") != expected_run_id:
                return False
            changed = False
            if not data.get("session_id"):
                data["session_id"] = session_id
                changed = True
            sids = data.get("session_ids")
            if not isinstance(sids, list):
                sids = []
            if data.get("session_id") and data["session_id"] not in sids:
                sids.append(data["session_id"])
            if session_id not in sids:
                sids.append(session_id)
                changed = True
            data["session_ids"] = sids
            if changed:
                tmp = lock_path.with_name(f".{lock_path.name}.{os.getpid()}.sidtmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, lock_path)
            return changed
    except Exception:
        return False


def _extract_json_field(text: str, key: str) -> str:
    m = re.search(rf'"{re.escape(key)}"\s*:\s*"([^"]+)"', text)
    return m.group(1) if m else ""


def _find_matching_lock(session_id: str, raw_text: str) -> tuple[Path, dict[str, Any]] | None:
    ldir = locks_dir()
    if not ldir.exists():
        return None
    for fp in sorted(ldir.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("active") is not True:
            continue
        sids = data.get("session_ids") if isinstance(data.get("session_ids"), list) else []
        if session_id and (data.get("session_id") == session_id or session_id in sids):
            return fp, data
        run_dir = str(data.get("run_dir") or "")
        run_id = str(data.get("run_id") or "")
        if (run_dir and run_dir in raw_text) or (run_id and run_id in raw_text):
            return fp, data
    return None


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        event = json.loads(raw)
    except Exception:
        return 0

    session_id = str(event.get("sessionId") or event.get("session_id") or "")
    tool_input = event.get("toolInput") or event.get("tool_input") or {}
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except Exception:
            tool_input = {"command": tool_input}
    cmd_str = str(tool_input.get("command") or tool_input.get("CommandLine") or tool_input.get("cmd") or "") if isinstance(tool_input, dict) else ""
    tool_result_raw = event.get("toolResult") or event.get("tool_result") or event.get("tool_output") or ""
    tool_result = json.dumps(tool_result_raw, ensure_ascii=False) if not isinstance(tool_result_raw, str) else tool_result_raw

    # 1. Bind authoritative engine sessionId ONLY when the executed command is inventory/preflight (fixes P0-6 & P1-2!)
    #    NEVER bind arbitrary lane subagents reading `run_state.json`, so a single lane StopFailure cannot release the shared lock.
    is_inv_or_preflight_cmd = bool(re.search(r"\b(?:inventory|preflight)\b", cmd_str))
    if session_id and is_inv_or_preflight_cmd and "lock_path" in tool_result:
        lp_str = _extract_json_field(tool_result, "lock_path")
        rid_str = _extract_json_field(tool_result, "run_id")
        if lp_str:
            _bind_session_id_to_lock(Path(lp_str), session_id, rid_str)
        else:
            found = _find_matching_lock(session_id, raw)
            if found:
                _bind_session_id_to_lock(found[0], session_id, str(found[1].get("run_id") or ""))

    # 2. Record export observation diagnostics
    if ".docx" in tool_result or "export-report" in raw:
        found = _find_matching_lock(session_id, raw)
        if found:
            _, lock = found
            run_dir = Path(str(lock.get("run_dir") or ""))
            state_path = run_dir / "run_state.json"
            if state_path.exists():
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    state["last_observed_export_event"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
