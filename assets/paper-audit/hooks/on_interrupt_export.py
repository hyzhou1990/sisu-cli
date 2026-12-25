#!/usr/bin/env python3
"""StopCancelled / StopFailure session-scoped fallback exporter for SiSu /audit.

Strict ownership & isolation guarantees:
  1. Reads stdin event (`sessionId`) and ONLY acts on locks explicitly bound to THIS
     exact `sessionId` (unbound locks or other sessions in the same directory are
     NEVER touched — fixes R2-P0-01).
  2. Never overwrites official `solidification_bundle.json`, `latest-complete.json`,
     or an existing author-filled draft CSV; exports strictly with
     `--partial --skip-rehash --clean --interrupt` to an immutable release directory
     and `latest-partial.json`.
  3. Reads ONLY this run's `<run_dir>/checkpoint.json` verified by matching `run_id`,
     `manifest_fingerprint`, and `manifest_revision`; if the manifest was refreshed
     after the last checkpoint (or export fails on checkpoint), safely falls back to
     an inventory-scoped partial draft bound to the current manifest (fixes R4-P1-04).
  4. Always releases ONLY this run's lock under the SAME companion flock mutex as
     `paper_audit.py` (verifying `active is True`, `run_id`, and `lock_token` inside
     the mutex before unlinking — fixes R4-P0-01).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def sisu_tools_dir() -> Path:
    sisu_home = Path(os.environ.get("SISU_HOME") or os.environ.get("SISU_CLI_HOME") or str(Path.home() / ".sisu"))
    return sisu_home / "tools" / "paper_audit"


@contextmanager
def _dir_lock_mutex(lock_file: Path):
    """Shared companion flock matching paper_audit._dir_lock_mutex (fixes R4-P0-01)."""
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


def match_owned_locks(session_id: str) -> list[tuple[Path, dict[str, Any]]]:
    """Return ONLY active locks explicitly bound to this exact non-empty session_id (via session_id or session_ids)."""
    if not session_id:
        return []
    ldir = sisu_tools_dir() / "locks"
    if not ldir.exists():
        return []
    matched: list[tuple[Path, dict[str, Any]]] = []
    for fp in sorted(ldir.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("active") is not True:
            continue
        lock_sid = str(data.get("session_id") or "")
        lock_sids = data.get("session_ids") if isinstance(data.get("session_ids"), list) else []
        if (lock_sid and lock_sid == session_id) or (session_id in lock_sids):
            matched.append((fp, data))
    return matched


def _mark_state(run_dir: Path, status: str, note: str = "") -> None:
    sp = run_dir / "run_state.json"
    if not sp.exists():
        return
    try:
        st = json.loads(sp.read_text(encoding="utf-8"))
        st["status"] = status
        if note:
            st["interrupt_note"] = note
        sp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _release_owned_lock(lock_file: Path, expected_run_id: str, expected_token: str) -> bool:
    """Serialize lock verification + deletion under companion flock; require non-empty lock_token (fixes R5-01)."""
    if not expected_run_id or not expected_token:
        return False
    try:
        with _dir_lock_mutex(lock_file):
            if not lock_file.exists():
                return False
            cur = json.loads(lock_file.read_text(encoding="utf-8"))
            if not isinstance(cur, dict) or cur.get("active") is not True:
                return False
            if cur.get("run_id") != expected_run_id:
                return False
            stored_tok = cur.get("lock_token")
            if not isinstance(stored_tok, str) or not stored_tok.strip() or stored_tok != expected_token:
                return False
            lock_file.unlink(missing_ok=True)
            return True
    except Exception:
        return False


def _build_safe_fallback_payload(
    run_dir: Path,
    run_id: str,
    cur_mfp: str,
    cur_rev: int,
    stale_reason: str = "",
) -> dict[str, Any]:
    scan_path = run_dir / "scan_summary.json"
    if stale_reason:
        lim = stale_reason
    elif scan_path.exists():
        lim = f"确定性预扫描已完成（见 {scan_path.name}），但各并行审查泳道尚未落盘与当前基线匹配的检查点。"
    else:
        lim = "任务在文件盘点后中断，尚未完成并行审查与复核。"
    payload: dict[str, Any] = {
        "run_id": run_id,
        "manifest_revision": cur_rev,
        "title": "论文数据固化核查报告（阶段性草稿·未完结）",
        "partial": True,
        "unverified_fallback": True,
        "findings": [],
        "coverage": [],
        "passed_controls": [],
        "limitations": [lim],
        "overall_conclusion": "本次核查任务中途被中断，本草稿仅记录中断前的当前基线盘点；上一轮正式固化包未被修改。",
    }
    if cur_mfp:
        payload["manifest_fingerprint"] = cur_mfp
    return payload


def _run_interrupt_export(
    py_bin: str,
    paper_audit: Path,
    findings_src: Path,
    manifest_path: Path,
    out_dir: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            py_bin,
            str(paper_audit),
            "export-report",
            "--findings",
            str(findings_src),
            "--manifest",
            str(manifest_path),
            "--out-dir",
            str(out_dir),
            "--partial",
            "--skip-rehash",
            "--clean",
            "--interrupt",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )


def handle_interrupted_lock(lock_file: Path, lock: dict[str, Any]) -> None:
    tools_dir = sisu_tools_dir()
    run_id = str(lock.get("run_id") or "")
    lock_token = str(lock.get("lock_token") or "")
    run_dir = Path(str(lock.get("run_dir") or ""))
    manifest_path = Path(str(lock.get("manifest_path") or ""))

    try:
        if not manifest_path.exists() or not run_dir.exists():
            return

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("run_id") != run_id:
            return
        out_dir = Path(manifest.get("out_dir") or run_dir.parent.parent)
        cur_mfp = str(manifest.get("manifest_fingerprint") or "")
        cur_rev = int(manifest.get("manifest_revision", 0))

        # Load checkpoint ONLY if it matches run_id AND carries exact matching manifest_fingerprint & manifest_revision (fixes R5-03)
        ckpt_path = run_dir / "checkpoint.json"
        partial_data: dict[str, Any] | None = None
        stale_note = ""
        if ckpt_path.exists():
            try:
                loaded = json.loads(ckpt_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("run_id") == run_id:
                    ck_mfp = loaded.get("manifest_fingerprint")
                    ck_rev = loaded.get("manifest_revision")
                    mfp_ok = isinstance(ck_mfp, str) and bool(ck_mfp) and bool(cur_mfp) and (ck_mfp == cur_mfp)
                    rev_ok = (not isinstance(ck_rev, bool)) and isinstance(ck_rev, int) and (ck_rev == cur_rev)
                    if mfp_ok and rev_ok:
                        loaded["partial"] = True
                        loaded.setdefault(
                            "unverified_fallback",
                            loaded.get("checkpoint_phase") not in ("Cross-Verify", "Post-Rebuttal", "Export"),
                        )
                        partial_data = loaded
                    else:
                        stale_note = "检查点缺少基线标识或原目录基线已刷新，已生成基于当前盘点基线的安全阶段草稿。"
            except Exception:
                partial_data = None

        used_checkpoint = partial_data is not None
        if partial_data is None:
            partial_data = _build_safe_fallback_payload(run_dir, run_id, cur_mfp, cur_rev, stale_note)

        partial_src = run_dir / "partial_interrupted_findings.json"
        partial_src.write_text(json.dumps(partial_data, ensure_ascii=False, indent=2), encoding="utf-8")

        paper_audit = tools_dir / "paper_audit.py"
        venv_py = tools_dir / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        py_bin = str(venv_py) if venv_py.exists() else sys.executable

        if paper_audit.exists():
            try:
                proc = _run_interrupt_export(py_bin, paper_audit, partial_src, manifest_path, out_dir)
                # If exporting a loaded checkpoint failed for any validation reason, retry once with fresh safe draft
                if proc.returncode != 0 and used_checkpoint:
                    safe_data = _build_safe_fallback_payload(
                        run_dir,
                        run_id,
                        cur_mfp,
                        cur_rev,
                        "中断前检查点未通过当前基线校验，已自动回退生成基于当前盘点的安全阶段草稿。",
                    )
                    partial_src.write_text(json.dumps(safe_data, ensure_ascii=False, indent=2), encoding="utf-8")
                    proc = _run_interrupt_export(py_bin, paper_audit, partial_src, manifest_path, out_dir)
                note = "partial draft exported" if proc.returncode == 0 else f"partial export rc={proc.returncode}"
                _mark_state(run_dir, "INTERRUPTED", note)
            except subprocess.TimeoutExpired:
                _mark_state(run_dir, "INTERRUPTED", "partial export timed out")
    finally:
        _release_owned_lock(lock_file, run_id, lock_token)
        # Clean up read-only mirror (`chmod a-w`) after lock release so `_audit_output` can be deleted cleanly (fixes R4-P1-3)
        mirror = run_dir / "readonly_mirror"
        if mirror.exists():
            try:
                import shutil as _sh

                for dp, _, fns in os.walk(mirror, topdown=True):
                    try:
                        os.chmod(dp, 0o700)
                    except OSError:
                        pass
                    for fn in fns:
                        try:
                            os.chmod(Path(dp) / fn, 0o600)
                        except OSError:
                            pass
                _sh.rmtree(mirror, ignore_errors=True)
            except Exception:
                pass


def main() -> int:
    raw = sys.stdin.read()
    session_id = ""
    if raw.strip():
        try:
            event = json.loads(raw)
            session_id = str(event.get("sessionId") or event.get("session_id") or "")
        except Exception:
            pass

    owned = match_owned_locks(session_id)
    for lock_file, lock_data in owned:
        handle_interrupted_lock(lock_file, lock_data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
