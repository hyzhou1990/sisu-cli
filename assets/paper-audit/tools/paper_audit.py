#!/usr/bin/env python3
"""Deterministic local paper data solidification & audit toolkit for SiSu CLI (/audit).

Zero-mutation guarantee: original files under --root are strictly read-only.
All run state, staging files, checkpoints, and published artifacts live under <out_dir>.

Subcommands:
  ensure-env        Verify/bootstrap isolated venv with ALL required deps + post-install probe.
  inventory         Build SHA-256 manifest, run_id, per-run lock with dir mutex, classify assets.
  scan              Deterministic Excel/CSV/PDF/DOCX/PPTX/code scan with explicit coverage status.
  lineage           Keyed 1-to-1 + sorted-multiset 3-tier raw/processed/source reconciler.
  figures           Collision-free PDF/WB figure renders, panel-level n diff, scientific P regex.
  recheck-diff      Re-hash live files vs prior complete bundle + parse author CSV annotations.
  save-checkpoint   Persist authoritative run-scoped checkpoint JSON for export & interrupt recovery.
  verify-integrity  Re-hash original files against run manifest (non-zero exit on any mutation).
  export-report     Transactional staging + strict validation + atomic publish (.docx/.csv/bundle).
  unlock            Verify integrity & release ONLY the lock owned by --run-id (non-zero on breach).
"""

from __future__ import annotations

import argparse
import ast
import bisect
import csv
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
import urllib.parse
import uuid
import warnings
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Suppress noisy upstream PyMuPDF SWIG deprecation warnings on Python 3.13+
warnings.filterwarnings("ignore", category=DeprecationWarning)

REQUIRED_IMPORTS = {
    "openpyxl": "openpyxl",
    "xlrd": "xlrd",
    "fitz": "pymupdf",
    "docx": "python-docx",
    "scipy": "scipy",
    "pptx": "python-pptx",
}

VALID_VERDICTS = (
    "确认错误",
    "确认不一致",
    "需原始数据核实",
    "无法核实",
)

VALID_SEVERITIES = ("高", "中", "低")

VALID_COVERAGE_STATUSES = (
    "已核查，未发现明确错误",
    "已核查，发现明确错误或不一致",
    "部分核查",
    "无法核查",
)

SKIP_DIR_NAMES = {
    "_audit_output",
    ".git",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    "review_assets",
}

SKIP_FILE_PREFIXES = ("~$", "._")

MAX_CSV_ROWS = 50_000
MAX_RATIO_COLS = 40
LOCK_LEASE_SECS = 6 * 3600  # 6 hours stale lease threshold

CODE_METHOD_KEYWORDS = [
    "TwoSampleMR",
    "mr_ivw",
    "harmonise",
    "SMR",
    "HEIDI",
    "coloc",
    "clusterProfiler",
    "coxph",
    "Surv(",
    "glm(",
    "lm(",
    "vif(",
    "p.adjust",
    "pROC",
    "ttest",
    "mannwhitneyu",
    "f_oneway",
    "multipletests",
    "DESeq",
    "Seurat",
    "limma",
]


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sisu_tools_dir() -> Path:
    sisu_home = Path(os.environ.get("SISU_HOME") or os.environ.get("SISU_CLI_HOME") or str(Path.home() / ".sisu"))
    return sisu_home / "tools" / "paper_audit"


def locks_dir() -> Path:
    return sisu_tools_dir() / "locks"


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding=encoding)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def col_index_to_letter(idx_1based: int) -> str:
    letters = []
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_lock_stale(lock_data: dict[str, Any]) -> bool:
    locked_epoch = lock_data.get("locked_epoch")
    if isinstance(locked_epoch, (int, float)) and (time.time() - float(locked_epoch)) > LOCK_LEASE_SECS:
        return True
    pid = lock_data.get("owner_pid")
    if isinstance(pid, int) and pid > 0 and not _pid_alive(pid):
        # Only mark stale by PID if lease explicitly opts in (subprocess CLI calls exit immediately!)
        if lock_data.get("pid_bound"):
            return True
    return False


def _tokenize_name(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9\u4e00-\u9fff]+", text.lower()) if t}


def classify_file(rel_path: str) -> str:
    """Classify a file using path components, word-bounded tokens, and extension gates."""
    p = rel_path.replace("\\", "/")
    parts = [part.lower() for part in Path(p).parts]
    dir_parts = parts[:-1]
    name = parts[-1] if parts else ""
    stem = Path(name).stem.lower()
    ext = Path(name).suffix.lower()

    name_tokens = _tokenize_name(stem)
    dir_tokens: set[str] = set()
    for dp in dir_parts:
        dir_tokens.update(_tokenize_name(dp))

    is_image_or_pdf = ext in (".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".svg", ".eps")
    is_tabular = ext in (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".pzfx")

    # 1. Reporting Summary
    if "reporting" in name_tokens and "summary" in name_tokens:
        return "reporting_summary"

    # 2. Unprocessed Western Blots — strictly PDF or image files (never .csv/.xlsx)
    if is_image_or_pdf and (
        "unprocessed" in name_tokens
        or "blot" in name_tokens
        or "blots" in name_tokens
        or ("western" in name_tokens)
        or ("raw" in name_tokens and "gel" in name_tokens)
    ):
        return "western_blot_raw"

    # 3. Analysis code
    if ext in (".r", ".py", ".ipynb", ".sh", ".rmd", ".jl", ".m"):
        return "code"

    # 4. Raw instrument data (exact component / word-boundary matching; never matches 'template')
    if ext == ".fcs":
        return "raw_instrument"
    raw_dir_hit = any(
        d in ("原始数据", "raw", "raw_data", "raw data", "flowjo", "plate", "plates", "酶标", "酶标仪")
        or bool(_tokenize_name(d).intersection({"原始数据", "raw", "flowjo", "plate", "plates", "酶标"}))
        for d in dir_parts
    )
    raw_name_hit = bool(name_tokens.intersection({"flowjo", "酶标", "plate", "plates"}))
    if (raw_dir_hit or raw_name_hit) and ext in (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".txt", ".xml"):
        return "raw_instrument"

    # 5. Processed intermediate data
    proc_dir_hit = any(
        d in ("处理数据", "处理结果", "processed", "processed_data", "processed data")
        or bool(_tokenize_name(d).intersection({"处理数据", "处理结果", "processed"}))
        for d in dir_parts
    )
    if proc_dir_hit and is_tabular:
        return "processed_data"

    # 6. Source data & supplementary tables
    if is_tabular:
        if "source" in name_tokens and "data" in name_tokens:
            return "source_data"
        if name_tokens.intersection({"supp", "supplementary", "additional", "table", "tables", "si"}):
            return "supplementary_table"
        return "source_data"

    # 7. Figures & presentations
    if ext in (".pptx", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".svg", ".eps"):
        return "figures"

    # 8. Archives
    if ext == ".zip":
        return "archives"

    # 9. Documents (.docx / .doc / .pdf)
    if ext in (".docx", ".doc", ".pdf"):
        fig_dir_hit = bool(dir_tokens.intersection({"figures", "figure", "figs", "fig", "图", "图件", "插图"}))
        fig_stem_hit = bool(
            re.search(
                r"(^|[\s_-])(?:extended[\s_-]*data[\s_-]*)?(?:supp(?:lementary)?[\s_-]*)?(?:fig(?:ure)?s?\.?[\s_-]*s?\d+|(?:all[\s_-]*)?figures?|(?:all[\s_-]*)?figs)(?:$|[\s_-])",
                stem,
                re.I,
            )
        )
        if ext == ".pdf" and (fig_dir_hit or fig_stem_hit):
            return "figures"
        if re.search(
            r"(^|[\s_-])(?:extended[\s_-]*data[\s_-]*)?(?:supp(?:lementary)?[\s_-]*)?fig(?:ure)?\.?[\s_-]*s?\d+",
            stem,
            re.I,
        ):
            return "figures"
        if name_tokens.intersection({"supp", "supplementary", "additional", "si", "extended", "说明"}) or "figure_code" in stem:
            return "supplementary_doc"
        return "manuscript"

    return "other"


def iter_audit_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIR_NAMES
            and not d.startswith("_audit_output")
            and not d.startswith(".")
        )
        for fn in sorted(filenames):
            if fn.startswith(".") or any(fn.startswith(pref) for pref in SKIP_FILE_PREFIXES):
                continue
            full = Path(dirpath) / fn
            if full.is_file():
                files.append(full)
    return files


def _probe_python_imports(py_bin: str) -> dict[str, bool]:
    """Run a clean import check inside target interpreter subprocess."""
    code = (
        "import json, sys\n"
        f"mods = {json.dumps(list(REQUIRED_IMPORTS.keys()))}\n"
        "out = {}\n"
        "for m in mods:\n"
        "  try:\n"
        "    __import__(m)\n"
        "    out[m] = True\n"
        "  except Exception:\n"
        "    out[m] = False\n"
        "print(json.dumps(out))\n"
    )
    try:
        proc = subprocess.run([py_bin, "-c", code], capture_output=True, text=True, timeout=20)
        if proc.returncode == 0 and proc.stdout.strip():
            # Last line avoids import deprecation warnings printed on stdout/stderr
            return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return {m: False for m in REQUIRED_IMPORTS}


def cmd_ensure_env(args: argparse.Namespace) -> int:
    venv_dir = Path(args.venv_dir).expanduser().resolve() if args.venv_dir else (sisu_tools_dir() / "venv")
    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    # 1. If managed venv already exists and has ALL deps, prefer it immediately
    if venv_python.exists():
        venv_avail = _probe_python_imports(str(venv_python))
        if all(venv_avail.values()):
            print(
                json.dumps(
                    {
                        "ok": True,
                        "python": str(venv_python),
                        "available": venv_avail,
                        "bootstrapped": False,
                        "source": "managed_venv",
                    },
                    ensure_ascii=False,
                )
            )
            return 0

    # 2. Check current interpreter
    cur_avail = _probe_python_imports(sys.executable)
    cur_missing = [pkg for mod, pkg in REQUIRED_IMPORTS.items() if not cur_avail.get(mod)]
    if not cur_missing:
        print(
            json.dumps(
                {
                    "ok": True,
                    "python": sys.executable,
                    "python_version": sys.version.split()[0],
                    "available": cur_avail,
                    "bootstrapped": False,
                    "source": "current_python",
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.check_only:
        print(
            json.dumps(
                {
                    "ok": False,
                    "python": sys.executable,
                    "missing": cur_missing,
                    "available": cur_avail,
                },
                ensure_ascii=False,
            )
        )
        return 1

    # 3. Bootstrap managed venv with cross-process lock and FULL required package set
    bootstrap_lock = venv_dir.parent / ".venv_bootstrap.lock"
    bootstrap_lock.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = None
    for _ in range(30):
        try:
            lock_fd = os.open(str(bootstrap_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(lock_fd, f"{os.getpid()}\n".encode())
            break
        except FileExistsError:
            time.sleep(0.5)
    if lock_fd is None:
        print(json.dumps({"ok": False, "error": "Timed out waiting for venv bootstrap lock"}, ensure_ascii=False))
        return 2

    try:
        # Re-check after acquiring lock in case another process finished bootstrapping
        if venv_python.exists():
            recheck = _probe_python_imports(str(venv_python))
            if all(recheck.values()):
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "python": str(venv_python),
                            "available": recheck,
                            "bootstrapped": False,
                            "source": "managed_venv",
                        },
                        ensure_ascii=False,
                    )
                )
                return 0

        uv = shutil.which("uv")
        if not venv_python.exists():
            if uv:
                subprocess.run([uv, "venv", str(venv_dir)], check=True)
            else:
                subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)

        # Always install ALL required packages missing inside the TARGET venv (never current sys.executable!)
        target_avail = _probe_python_imports(str(venv_python))
        to_install = [pkg for mod, pkg in REQUIRED_IMPORTS.items() if not target_avail.get(mod)]

        mirrors = [
            "https://pypi.tuna.tsinghua.edu.cn/simple",
            "https://mirrors.aliyun.com/pypi/simple/",
            "https://pypi.org/simple",
        ]
        installed = not to_install
        last_err = ""
        if to_install:
            for index_url in mirrors:
                cmd = (
                    [uv, "pip", "install", "--python", str(venv_python), "-i", index_url, *to_install]
                    if uv
                    else [
                        str(venv_python),
                        "-m",
                        "pip",
                        "install",
                        "--retries",
                        "2",
                        "--timeout",
                        "30",
                        "-i",
                        index_url,
                        *to_install,
                    ]
                )
                proc = subprocess.run(cmd, capture_output=True, text=True)
                if proc.returncode == 0:
                    installed = True
                    break
                last_err = (proc.stderr or proc.stdout)[-400:]

        if not installed:
            print(json.dumps({"ok": False, "error": last_err, "missing": to_install}, ensure_ascii=False))
            return 2

        # Post-install verification inside the target venv!
        verified = _probe_python_imports(str(venv_python))
        still_missing = [pkg for mod, pkg in REQUIRED_IMPORTS.items() if not verified.get(mod)]
        if still_missing:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"Post-install verification failed in {venv_python}",
                        "missing": still_missing,
                        "available": verified,
                    },
                    ensure_ascii=False,
                )
            )
            return 2

        print(
            json.dumps(
                {
                    "ok": True,
                    "python": str(venv_python),
                    "bootstrapped": True,
                    "installed": to_install,
                    "available": verified,
                },
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        bootstrap_lock.unlink(missing_ok=True)


def _resolve_out_dir(root: Path, explicit_out: str) -> Path:
    if explicit_out:
        return Path(explicit_out).expanduser().resolve()
    if root.is_file():
        safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", root.stem).strip("_")[:32] or "file"
        name_hash = hashlib.sha256(root.name.encode("utf-8")).hexdigest()[:8]
        return root.parent / f"_audit_output_{safe_stem}_{name_hash}"
    return root / "_audit_output"


def _dir_lock_path(lock_dir: Path, resolved_root: str) -> Path:
    root_hash = hashlib.sha256(resolved_root.encode("utf-8")).hexdigest()[:16]
    return lock_dir / f"dir_{root_hash}.lock.json"


def _manifest_fingerprint(files: list[dict[str, Any]]) -> str:
    """Deterministic SHA-256 over the canonical (rel_path, sha256) baseline of a manifest."""
    canon = sorted((str(e.get("rel_path") or ""), str(e.get("sha256") or "")) for e in files if isinstance(e, dict))
    return hashlib.sha256(json.dumps(canon, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


@contextmanager
def _dir_lock_mutex(lock_path: Path):
    """Process-wide exclusive mutex protecting lock check/create/reclaim/release (fixes N-P0-01)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path = lock_path.parent / f"{lock_path.name}.flock"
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


def _is_valid_lock_payload(lk: Any) -> bool:
    """Validate complete lock payload schema (fixes R5-01)."""
    return (
        isinstance(lk, dict)
        and isinstance(lk.get("active"), bool)
        and isinstance(lk.get("run_id"), str)
        and bool(lk.get("run_id").strip())
        and isinstance(lk.get("lock_token"), str)
        and bool(lk.get("lock_token").strip())
        and isinstance(lk.get("locked_root"), str)
        and bool(lk.get("locked_root").strip())
        and isinstance(lk.get("manifest_path"), str)
        and bool(lk.get("manifest_path").strip())
        and isinstance(lk.get("run_dir"), str)
        and bool(lk.get("run_dir").strip())
    )


def _compute_active_lanes(entries: list[dict[str, Any]]) -> tuple[dict[str, int], list[str]]:
    """Deterministically derive category_counts and active_lanes from file entries (fixes R5-04)."""
    by_category: dict[str, list[str]] = defaultdict(list)
    for e in entries:
        by_category[str(e.get("category") or "other")].append(str(e.get("rel_path") or ""))
    active_lanes = ["lane_numeric_stats"]
    if by_category.get("raw_instrument") or by_category.get("processed_data"):
        active_lanes.append("lane_wetlab_lineage")
    if by_category.get("code"):
        active_lanes.append("lane_code_logic")
    if by_category.get("figures") or by_category.get("western_blot_raw") or any(
        e.get("ext") == ".pdf" for e in entries
    ):
        active_lanes.append("lane_figures_wb")
    if by_category.get("reporting_summary") or by_category.get("supplementary_doc") or by_category.get("manuscript"):
        active_lanes.append("lane_claims_compliance")
    return {k: len(v) for k, v in sorted(by_category.items())}, active_lanes


def _release_lock_file_owned(lock_path: Path, run_id: str, lock_token: str) -> bool:
    """Atomically release lock_path under mutex ONLY if active, complete, run_id, and non-empty lock_token match (fixes R5-01)."""
    if not lock_token:
        return False
    with _dir_lock_mutex(lock_path):
        if not lock_path.exists():
            return False
        try:
            ldata = json.loads(lock_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not _is_valid_lock_payload(ldata) or ldata.get("active") is not True or ldata.get("run_id") != run_id:
            return False
        if ldata.get("lock_token") != lock_token:
            return False
        lock_path.unlink(missing_ok=True)
        return True


def _clean_user_path(raw: str) -> Path:
    """Clean drag-and-drop / pasted macOS & Windows paths (quotes, backslash-escaped spaces, file:// URIs)."""
    s = raw.strip()
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
        s = s[1:-1].strip()
    if s.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        s = urllib.parse.unquote(parsed.path)
    # Unescape shell-escaped spaces/chars when path does not exist verbatim (macOS Finder drag-and-drop)
    cand = Path(s).expanduser()
    if not cand.exists() and "\\" in s:
        unesc = re.sub(r"\\([ \(\)\[\]'\"&;])", r"\1", s)
        cand2 = Path(unesc).expanduser()
        if cand2.exists():
            return cand2.resolve()
    return cand.resolve()


def _read_text_with_encoding(path: Path) -> tuple[str, str, bool]:
    """Read text file cleanly across UTF-8-SIG, UTF-8, GB18030 (Chinese Excel), and UTF-16.
    Returns (text, encoding_used, had_replacement_chars).
    """
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            txt = raw.decode("utf-16")
            return txt, "utf-16", ("\ufffd" in txt)
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            txt = raw.decode(enc)
            return txt, enc, ("\ufffd" in txt)
        except UnicodeDecodeError:
            continue
    txt = raw.decode("utf-8", errors="replace")
    return txt, "utf-8-replace", ("\ufffd" in txt)


def _check_and_acquire_lock(
    run_id: str,
    locked_root: Path,
    allowed_dirs: list[Path],
    manifest_path: Path,
    run_dir: Path,
    session_id: str,
    lock_dir: Path,
) -> tuple[bool, str, Path, str]:
    """Atomically acquire a per-directory lock with zero initialization window (fixes N-P0-01)."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = str(locked_root.resolve())
    lock_path = _dir_lock_path(lock_dir, resolved_root)
    lock_token = uuid.uuid4().hex
    resolved_sid = session_id or os.environ.get("GROK_SESSION_ID", "") or os.environ.get("SISU_SESSION_ID", "")

    lock_payload = {
        "schema_version": "3.0",
        "active": True,
        "run_id": run_id,
        "lock_token": lock_token,
        "session_id": resolved_sid,
        "session_ids": [resolved_sid] if resolved_sid else [],
        "locked_root": resolved_root,
        "allowed_write_dirs": [str(p.resolve()) for p in allowed_dirs],
        "manifest_path": str(manifest_path.resolve()),
        "run_dir": str(run_dir.resolve()),
        "owner_pid": os.getpid(),
        "locked_epoch": time.time(),
        "locked_at": utcnow_iso(),
    }
    encoded = (json.dumps(lock_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    with _dir_lock_mutex(lock_path):
        if lock_path.exists():
            try:
                existing = json.loads(lock_path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
            if isinstance(existing, dict) and existing.get("active") and not _is_lock_stale(existing):
                ex_rid = existing.get("run_id", "")
                ex_man = existing.get("manifest_path", "")
                unlock_cmd = f'python3 "{Path(__file__).resolve()}" unlock --run-id "{ex_rid}" --manifest "{ex_man}"'
                return (
                    False,
                    f"目录 {resolved_root} 已被审计任务 {ex_rid} 锁定；"
                    f"若确认前一次任务已结束，请运行解锁命令后重试：{unlock_cmd}",
                    lock_path,
                    "",
                )
            lock_path.unlink(missing_ok=True)

        # Write full JSON payload into a private temp file FIRST, then atomically publish via os.link
        # so lock_path NEVER exists empty or half-written!
        tmp_lock = lock_dir / f".{lock_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
        try:
            fd = os.open(str(tmp_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, encoded)
            finally:
                os.close(fd)
            try:
                os.link(str(tmp_lock), str(lock_path))
            except FileExistsError:
                return False, f"目录 {resolved_root} 锁竞争失败，请重试。", lock_path, ""
            except OSError:
                # Filesystems without hardlinks (while still serialized by _dir_lock_mutex)
                os.replace(str(tmp_lock), str(lock_path))
        finally:
            tmp_lock.unlink(missing_ok=True)

    return True, "", lock_path, lock_token


def _cleanup_readonly_mirror(run_dir: Path) -> None:
    """Restore write bits and remove OS-enforced read-only mirror cleanly on unlock/refresh."""
    mirror = run_dir / "readonly_mirror"
    if not mirror.exists():
        return
    try:
        for dp, dns, fns in os.walk(mirror, topdown=True):
            try:
                os.chmod(dp, 0o700)
            except OSError:
                pass
            for fn in fns:
                try:
                    os.chmod(Path(dp) / fn, 0o600)
                except OSError:
                    pass
        shutil.rmtree(mirror, ignore_errors=True)
    except Exception:
        pass


def _build_readonly_mirror(run_dir: Path, entries: list[dict[str, Any]]) -> str:
    """Create an OS-enforced read-only mirror (`chmod a-w`) using zero-space APFS clones on macOS (fail-closed, fixes N-P0-3 & P1 #6)."""
    mirror = run_dir / "readonly_mirror"
    _cleanup_readonly_mirror(run_dir)
    mirror.mkdir(parents=True, exist_ok=True)
    use_apfs_clone = sys.platform == "darwin"
    is_posix_nonroot = os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0
    mirrored_count = 0
    for e in entries:
        src = Path(e["abs_path"])
        if not src.exists() or not src.is_file():
            raise RuntimeError(f"mirror source file missing: {src}")
        dst = mirror / e["rel_path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        cloned = False
        if use_apfs_clone:
            try:
                res = subprocess.run(["cp", "-c", str(src), str(dst)], capture_output=True, timeout=15)
                cloned = (res.returncode == 0 and dst.exists())
            except Exception:
                cloned = False
        if not cloned:
            shutil.copy2(src, dst)
        if not dst.exists():
            raise RuntimeError(f"failed to mirror file: {dst}")
        os.chmod(dst, 0o444)
        if is_posix_nonroot and os.access(dst, os.W_OK):
            raise RuntimeError(f"failed to enforce read-only permissions on mirror file: {dst}")
        mirrored_count += 1
    if mirrored_count != len(entries):
        raise RuntimeError(f"incomplete read-only mirror: mirrored {mirrored_count} != expected {len(entries)}")
    # Lock directories bottom-up so no file can be created, deleted, or renamed inside the mirror by the OS kernel!
    for dp, _, _ in os.walk(mirror, topdown=False):
        os.chmod(dp, 0o555)
        if is_posix_nonroot and os.access(dp, os.W_OK):
            raise RuntimeError(f"failed to enforce read-only permissions on mirror dir: {dp}")
    return str(mirror.resolve())


def cmd_inventory(args: argparse.Namespace) -> int:
    root = _clean_user_path(args.root)
    if not root.exists():
        print(json.dumps({"ok": False, "error": f"路径不存在，请检查路径或引号：{root}"}, ensure_ascii=False))
        return 1

    # Reject empty directory BEFORE acquiring lock (fixes UX empty-dir leak!)
    target_files_preview = [root] if root.is_file() else iter_audit_files(root)
    if not target_files_preview:
        print(json.dumps({"ok": False, "error": f"此目录没有可审查的论文文件：{root}"}, ensure_ascii=False))
        return 1

    out_dir = _resolve_out_dir(root, args.out)
    run_id = args.run_id or f"run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    run_dir = out_dir / "runs" / run_id
    manifest_path = run_dir / "manifest.json"
    base_dir = root.parent if root.is_file() else root

    # Reject duplicate run_id BEFORE touching disk
    if manifest_path.exists():
        print(json.dumps({"ok": False, "error": f"Duplicate run_id already exists: {run_id}", "run_id": run_id}, ensure_ascii=False))
        return 3

    # Acquire exclusive directory lock BEFORE creating manifest/files (fixes R2-P0-01)
    run_tmp_dir = run_dir / "tmp"
    lock_path_str = ""
    lock_token = ""
    acquired_lock_path: Path | None = None
    if not args.no_lock:
        ldir = Path(args.lock_dir).expanduser().resolve() if args.lock_dir else locks_dir()
        ok_lock, err_msg, lpath, ltok = _check_and_acquire_lock(
            run_id=run_id,
            locked_root=base_dir,
            allowed_dirs=[out_dir, run_tmp_dir],
            manifest_path=manifest_path,
            run_dir=run_dir,
            session_id=args.session_id or "",
            lock_dir=ldir,
        )
        if not ok_lock:
            print(json.dumps({"ok": False, "error": err_msg, "run_id": run_id}, ensure_ascii=False))
            return 3
        lock_path_str = str(lpath)
        lock_token = ltok
        acquired_lock_path = lpath

    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        run_tmp_dir.mkdir(parents=True, exist_ok=True)

        target_files = [root] if root.is_file() else iter_audit_files(root)

        entries: list[dict[str, Any]] = []
        by_category: dict[str, list[str]] = defaultdict(list)
        total_bytes = 0

        for fp in target_files:
            rel = str(fp.relative_to(base_dir)).replace("\\", "/")
            cat = classify_file(rel)
            stat = fp.stat()
            digest = sha256_file(fp)
            total_bytes += stat.st_size
            entries.append(
                {
                    "rel_path": rel,
                    "abs_path": str(fp),
                    "category": cat,
                    "ext": fp.suffix.lower(),
                    "size_bytes": stat.st_size,
                    "mtime_utc": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "sha256": digest,
                }
            )
            by_category[cat].append(rel)

        category_counts, active_lanes = _compute_active_lanes(entries)
        readonly_mirror_dir = _build_readonly_mirror(run_dir, entries)

        mfp = _manifest_fingerprint(entries)
        manifest = {
            "schema_version": "3.0",
            "run_id": run_id,
            "manifest_revision": 0,
            "manifest_fingerprint": mfp,
            "created_at": utcnow_iso(),
            "root_dir": str(base_dir),
            "readonly_mirror_dir": readonly_mirror_dir,
            "target_input": str(root),
            "single_file_mode": root.is_file(),
            "single_file_rel": str(root.relative_to(base_dir)).replace("\\", "/") if root.is_file() else "",
            "out_dir": str(out_dir),
            "run_dir": str(run_dir),
            "file_count": len(entries),
            "total_bytes": total_bytes,
            "category_counts": category_counts,
            "active_lanes": active_lanes,
            "files": entries,
        }

        atomic_write_json(manifest_path, manifest)

        run_state = {
            "schema_version": "3.1",
            "run_id": run_id,
            "lock_enabled": not bool(args.no_lock),
            "lock_token": lock_token,
            "session_id": args.session_id or os.environ.get("SISU_SESSION_ID", ""),
            "status": "INVENTORIED",
            "root_dir": str(base_dir),
            "readonly_mirror_dir": readonly_mirror_dir,
            "out_dir": str(out_dir),
            "run_dir": str(run_dir),
            "manifest_path": str(manifest_path),
            "manifest_fingerprint": mfp,
            "lock_path": lock_path_str,
            "checkpoint_path": "",
            "updated_at": utcnow_iso(),
        }
        atomic_write_json(run_dir / "run_state.json", run_state)
    except Exception as exc:
        # Never leak an acquired lock if hashing/manifest writing fails (fixes N-P1-06)
        _cleanup_readonly_mirror(run_dir)
        if acquired_lock_path is not None:
            _release_lock_file_owned(acquired_lock_path, run_id, lock_token)
        print(json.dumps({"ok": False, "error": f"inventory failed: {exc}", "run_id": run_id}, ensure_ascii=False))
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "run_id": run_id,
                "lock_token": lock_token,
                "manifest_fingerprint": mfp,
                "run_dir": str(run_dir),
                "readonly_mirror_dir": readonly_mirror_dir,
                "manifest_path": str(manifest_path),
                "out_dir": str(out_dir),
                "lock_path": lock_path_str,
                "file_count": len(entries),
                "total_bytes": total_bytes,
                "category_counts": manifest["category_counts"],
                "active_lanes": active_lanes,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _read_pzfx_sheets(path: Path) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Native GraphPad Prism .pzfx XML table extractor (fixes P0-3 / V2.5)."""
    sheets: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings_out: list[dict[str, Any]] = []
    try:
        tree = ET.parse(path)
        root = tree.getroot()
        # Strip XML namespaces if present
        def _tag(el: ET.Element) -> str:
            return el.tag.split("}")[-1] if "}" in el.tag else el.tag

        tables = [el for el in root.iter() if _tag(el) == "Table"]
        for t_idx, tbl in enumerate(tables, 1):
            t_title = f"PrismTable{t_idx}"
            headers: list[str] = []
            cols_data: list[list[Any]] = []
            for child in tbl:
                ct = _tag(child)
                if ct == "Title" and child.text and child.text.strip():
                    t_title = child.text.strip()
                elif ct in ("RowTitlesColumn", "XColumn", "YColumn"):
                    base_title = ""
                    subcols: list[list[Any]] = []
                    for sub in child:
                        st = _tag(sub)
                        if st == "Title" and sub.text:
                            base_title = sub.text.strip()
                        elif st == "Subcolumn":
                            vals: list[Any] = []
                            for d in sub:
                                if _tag(d) == "d":
                                    if d.attrib.get("Excluded") == "1":
                                        vals.append(None)
                                    else:
                                        txt = (d.text or "").strip()
                                        vals.append(txt if txt else None)
                            subcols.append(vals)
                    for s_i, sc in enumerate(subcols):
                        col_name = base_title or ct
                        if len(subcols) > 1:
                            col_name = f"{col_name}_r{s_i + 1}"
                        headers.append(col_name)
                        cols_data.append(sc)
            if not cols_data:
                continue
            max_len = max((len(c) for c in cols_data), default=0)
            rows_v: list[list[Any]] = [headers]
            for r_i in range(max_len):
                rows_v.append([c[r_i] if r_i < len(c) else None for c in cols_data])
            sheets.append(
                {
                    "name": t_title,
                    "nrows": len(rows_v),
                    "ncols": len(headers),
                    "formulas": 0,
                    "uncached_formulas": 0,
                    "rows": rows_v,
                    "status": "complete",
                }
            )
        if not sheets:
            warnings_out.append(
                {
                    "file": path.name,
                    "check": "pzfx_parse",
                    "status": "empty_tables",
                    "reason": "Prism .pzfx 文件未解析出数据表（可能仅含图/空壳），请人工核查或导出 Excel",
                }
            )
    except Exception as exc:
        errors.append(f"pzfx XML parse failed ({path.name}): {exc}")
    return sheets, errors, warnings_out


def _read_excel_sheets(path: Path) -> tuple[list[dict[str, Any]], int, list[str], list[dict[str, Any]]]:
    """Return (sheets_data, total_formula_cells, errors, coverage_warnings).
    Supports .xlsx, .xlsm, .xls, .csv/.tsv (UTF-8/GB18030/UTF-16), and .pzfx XML!
    Flags uncached Excel formulas explicitly so silent 0-cell skips NEVER occur (fixes P0-3).
    """
    ext = path.suffix.lower()
    sheets: list[dict[str, Any]] = []
    total_formulas = 0
    errors: list[str] = []
    warnings_out: list[dict[str, Any]] = []

    if ext in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError:
            return [], 0, ["openpyxl not installed"], []
        try:
            wb_val = openpyxl.load_workbook(path, data_only=True, read_only=True)
            wb_frm = openpyxl.load_workbook(path, data_only=False, read_only=True)
            for name in wb_val.sheetnames:
                ws_v = wb_val[name]
                ws_f = wb_frm[name]
                rows_v = [list(r) for r in ws_v.iter_rows(values_only=True)]
                rows_f = [list(r) for r in ws_f.iter_rows(values_only=True)]
                frm_count = 0
                uncached_count = 0
                for r_i, row_f in enumerate(rows_f):
                    row_v = rows_v[r_i] if r_i < len(rows_v) else []
                    for c_i, cell_f in enumerate(row_f):
                        if isinstance(cell_f, str) and cell_f.startswith("="):
                            frm_count += 1
                            val_cell = row_v[c_i] if c_i < len(row_v) else None
                            if val_cell is None:
                                uncached_count += 1
                total_formulas += frm_count
                ncols = max((len(r) for r in rows_v), default=0)
                st = "complete"
                if uncached_count > 0:
                    st = "uncached_formulas"
                    warnings_out.append(
                        {
                            "file": path.name,
                            "sheet": name,
                            "check": "uncached_formulas",
                            "status": "uncached_formulas",
                            "formula_cells": frm_count,
                            "uncached_formula_cells": uncached_count,
                            "reason": f"工作表「{name}」存在 {uncached_count}/{frm_count} 个未保存计算缓存的公式单元格（请在 Excel 中打开并保存以生成缓存值后再复查）",
                        }
                    )
                sheets.append(
                    {
                        "name": name,
                        "nrows": len(rows_v),
                        "ncols": ncols,
                        "formulas": frm_count,
                        "uncached_formulas": uncached_count,
                        "rows": rows_v,
                        "status": st,
                    }
                )
            wb_val.close()
            wb_frm.close()
        except Exception as exc:
            errors.append(f"openpyxl read failed ({path.name}): {exc}")
    elif ext == ".xls":
        try:
            import xlrd
        except ImportError:
            return [], 0, ["xlrd not installed"], []
        try:
            wb = xlrd.open_workbook(path)
            for name in wb.sheet_names():
                sh = wb.sheet_by_name(name)
                rows_v = [
                    [sh.cell_value(r, c) for c in range(sh.ncols)]
                    for r in range(sh.nrows)
                ]
                sheets.append(
                    {
                        "name": name,
                        "nrows": sh.nrows,
                        "ncols": sh.ncols,
                        "formulas": 0,
                        "uncached_formulas": 0,
                        "rows": rows_v,
                        "status": "complete",
                    }
                )
        except Exception as exc:
            errors.append(f"xlrd read failed ({path.name}): {exc}")
    elif ext == ".pzfx":
        p_sheets, p_errs, p_warns = _read_pzfx_sheets(path)
        sheets.extend(p_sheets)
        errors.extend(p_errs)
        warnings_out.extend(p_warns)
    elif ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        try:
            import io as _io

            raw_text, enc_used, had_repl = _read_text_with_encoding(path)
            if had_repl:
                warnings_out.append(
                    {
                        "file": path.name,
                        "check": "csv_encoding",
                        "status": "encoding_replacement_chars",
                        "encoding": enc_used,
                        "reason": f"CSV 存在无法解码字符（U+FFFD，尝试编码 {enc_used}），中文样本名或数值可能受损",
                    }
                )
            total_rows = 0
            truncated = False
            rows_v = []
            reader = csv.reader(_io.StringIO(raw_text), delimiter=delim)
            for r in reader:
                total_rows += 1
                if total_rows <= MAX_CSV_ROWS:
                    parsed = []
                    for cell in r:
                        s = cell.strip()
                        try:
                            parsed.append(float(s))
                        except ValueError:
                            parsed.append(s)
                    rows_v.append(parsed)
                else:
                    truncated = True
            ncols = max((len(r) for r in rows_v), default=0)
            status = "truncated" if truncated else "complete"
            if truncated:
                warnings_out.append(
                    {
                        "file": path.name,
                        "check": "csv_row_read",
                        "status": "truncated",
                        "rows_read": len(rows_v),
                        "total_rows": total_rows,
                        "reason": f"超过单表上限 {MAX_CSV_ROWS} 行，仅扫描前 {MAX_CSV_ROWS} 行",
                    }
                )
            sheets.append(
                {
                    "name": path.stem,
                    "nrows": len(rows_v),
                    "total_rows": total_rows,
                    "ncols": ncols,
                    "formulas": 0,
                    "uncached_formulas": 0,
                    "encoding": enc_used,
                    "rows": rows_v,
                    "status": status,
                }
            )
        except Exception as exc:
            errors.append(f"delimited read failed ({path.name}): {exc}")

    return sheets, total_formulas, errors, warnings_out


_PCT_OR_NUM_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?\s*%?$")


def _as_float(val: Any) -> float | None:
    """Parse numeric values including formatted percentages (`20.1 %`) and thousands commas (`1,234.5`)."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, str):
        s = val.strip()
        if not s or not _PCT_OR_NUM_RE.match(s):
            return None
        cleaned = s.rstrip("%").strip().replace(",", "")
        try:
            f = float(cleaned)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _is_nontrivial_float(v: float) -> bool:
    if abs(v) <= 0.01:
        return False
    if v in (0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 10.0, 50.0, 100.0):
        return False
    if float(v).is_integer():
        return abs(v) >= 1000
    s = f"{v:.10g}"
    digits = re.sub(r"[^0-9]", "", s.split("e")[0]).lstrip("0")
    return len(digits) >= 4


def _strip_stat_role(col_name: str, role: str) -> str:
    s = col_name.strip().lower()
    if role == "fdr":
        s = re.sub(
            r"(?:^|[\s_.-])(?:fdr|q[\s_.-]?val(?:ue)?|padj|p[\s_.-]?adj(?:ust)?|adj[\s_.-]?p(?:[\s_.-]?val(?:ue)?)?|bh|benjamini(?:[\s_.-]?hochberg)?)(?:$|[\s_.-])"
            r"|校正\s*p\s*值?",
            " ",
            s,
        )
    else:
        s = re.sub(
            r"(?:^|[\s_.-])(?:raw[\s_.-]?p|p[\s_.-]?val(?:ue)?|pval|p)(?:$|[\s_.-])|p值",
            " ",
            s,
        )
    return re.sub(r"[\s_.-]+", "_", s).strip("_")


def _pair_p_and_fdr_columns(
    p_cols: list[tuple[int, int, str]], fdr_cols: list[tuple[int, int, str]]
) -> tuple[list[tuple[int, int, str, int, str]], list[dict[str, Any]]]:
    """Pair each FDR column to its corresponding P column (no cross-group Cartesian product)."""
    paired: list[tuple[int, int, str, int, str]] = []
    ambiguous: list[dict[str, Any]] = []

    p_by_row: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for r, c, name in p_cols:
        p_by_row[r].append((c, name))
    fdr_cols_by_row: dict[int, list[int]] = defaultdict(list)
    for r, c, _ in fdr_cols:
        fdr_cols_by_row[r].append(c)

    for fr, fc, fname in fdr_cols:
        row_ps = [(c, n) for c, n in p_by_row.get(fr, []) if c != fc]
        if not row_ps:
            continue
        f_stem = _strip_stat_role(fname, "fdr")

        # 1. Exact group prefix/suffix stem match (e.g. A_P_val <-> A_FDR)
        if f_stem != "":
            exact_stem = [(c, n) for c, n in row_ps if _strip_stat_role(n, "p") == f_stem]
            if len(exact_stem) == 1:
                pc, pname = exact_stem[0]
                paired.append((fr, pc, pname, fc, fname))
                continue
            if len(exact_stem) > 1:
                ambiguous.append({"row": fr + 1, "fdr_col": fname, "candidate_p_cols": [n for _, n in exact_stem]})
                continue

        # 2. Single P column on this header row
        if len(row_ps) == 1:
            pc, pname = row_ps[0]
            p_stem = _strip_stat_role(pname, "p")
            if not f_stem or not p_stem or f_stem == p_stem:
                paired.append((fr, pc, pname, fc, fname))
            else:
                ambiguous.append({"row": fr + 1, "fdr_col": fname, "candidate_p_cols": [pname]})
            continue

        # 3. Multiple P columns with bare FDR: check bare P columns strictly between previous FDR and this FDR.
        #    - `P, FDR, P, FDR` -> 1 bare P in each interval -> paired unambiguously.
        #    - `P, P, FDR` -> 2 bare Ps before FDR -> AMBIGUOUS, skip without pairing! (fixes N-P1-03)
        if not f_stem:
            prev_fdrs = [c for c in fdr_cols_by_row.get(fr, []) if c < fc]
            prev_fdr_c = max(prev_fdrs) if prev_fdrs else -1
            interval_bare_ps = [
                (c, n)
                for c, n in row_ps
                if prev_fdr_c < c < fc and _strip_stat_role(n, "p") == ""
            ]
            if len(interval_bare_ps) == 1:
                pc, pname = interval_bare_ps[0]
                paired.append((fr, pc, pname, fc, fname))
                continue

        ambiguous.append({"row": fr + 1, "fdr_col": fname, "candidate_p_cols": [n for _, n in row_ps]})

    return paired, ambiguous


def _scan_tabular_files(entries: list[dict[str, Any]]) -> dict[str, Any]:
    workbooks_summary = []
    # Exact canonical float key -> {count, contexts: set, samples: list} (fixes P1-10)
    exact_val_index: dict[str, dict[str, Any]] = {}
    consecutive_dups: list[dict[str, Any]] = []
    constant_ratios: list[dict[str, Any]] = []
    fdr_lt_p: list[dict[str, Any]] = []
    ambiguous_fdr_pairs: list[dict[str, Any]] = []
    factor100_suspects: list[dict[str, Any]] = []
    read_errors: list[str] = []
    coverage_warnings: list[dict[str, Any]] = []

    tab_entries = [e for e in entries if e["ext"] in (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".pzfx")]
    all_columns: list[dict[str, Any]] = []
    summary_recompute_mismatches: list[dict[str, Any]] = []
    summary_recompute_total = 0
    factor100_total = 0
    survival_domain_errors: list[dict[str, Any]] = []
    survival_domain_total = 0
    survival_logrank_results: list[dict[str, Any]] = []
    percent_closure_errors: list[dict[str, Any]] = []
    percent_closure_total = 0
    qpcr_ddct_errors: list[dict[str, Any]] = []
    qpcr_ddct_total = 0
    wb_ratio_errors: list[dict[str, Any]] = []
    wb_ratio_total = 0
    sd_sem_errors: list[dict[str, Any]] = []
    sd_sem_total = 0
    table_primer_errors: list[dict[str, Any]] = []
    table_primer_total = 0
    table_accession_errors: list[dict[str, Any]] = []
    table_accession_total = 0
    table_cell_line_hits: list[dict[str, Any]] = []
    table_cell_line_total = 0
    cat_by_rel = {e["rel_path"]: e["category"] for e in entries}

    # Separate harmless auxiliary files from unparsed scientific/manuscript/archive formats (fixes N-P0-2, P1-12 & R3-P1-3)
    AUXILIARY_EXTS = {
        ".txt", ".md", ".rst", ".rtf", ".json", ".jsonl", ".html", ".htm",
        ".lock", ".yml", ".yaml", ".toml", ".log", ".ini",
        ".cfg", ".css", ".js", ".svg", ".eps",
    }
    SCIENTIFIC_UNPARSED_EXTS = {
        ".fcs", ".prism", ".sav", ".mat", ".nd2", ".czi", ".doc", ".zip", ".tif", ".tiff",
        ".rds", ".rdata", ".h5ad", ".h5", ".loom", ".mtx", ".bam", ".fastq", ".fq", ".vcf",
    }
    RAW_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".gif"}
    auxiliary_files: list[str] = []
    for ent in entries:
        ext_l = str(ent.get("ext") or "").lower()
        cat_l = str(ent.get("category") or "")
        rel_l = str(ent.get("rel_path") or "").lower()
        if ext_l in SCIENTIFIC_UNPARSED_EXTS or (
            ext_l in RAW_IMAGE_EXTS and (cat_l in ("western_blot_raw", "raw_instrument") or "raw/" in rel_l or "wb" in rel_l or "blot" in rel_l)
        ):
            coverage_warnings.append(
                {
                    "file": ent["rel_path"],
                    "check": "unsupported_format",
                    "status": "unparsed",
                    "blocking": False,
                    "reason": f"未自动解析的科学数据/原始图像/文档格式（{ext_l}），已登记为明列未覆盖项，需人工核查",
                }
            )
        elif cat_l in ("raw_instrument", "processed_data", "source_data", "supplementary_table") and ext_l not in (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".pzfx"):
            # NEVER treat raw_instrument / data files (e.g. raw/plate.txt, raw/export.xml) as harmless auxiliary! (fixes P1 #5)
            coverage_warnings.append(
                {
                    "file": ent["rel_path"],
                    "check": "unsupported_format",
                    "status": "unparsed",
                    "blocking": False,
                    "reason": f"未自动解析的原始仪器/数据文件（{ext_l or '无后缀'}），已登记为明列未覆盖项，需人工核查",
                }
            )
        elif cat_l == "other":
            if ext_l in AUXILIARY_EXTS or Path(ent["rel_path"]).name.lower() in {"readme", "license", "makefile", "dockerfile"} or ext_l.endswith("~"):
                auxiliary_files.append(ent["rel_path"])
            else:
                coverage_warnings.append(
                    {
                        "file": ent["rel_path"],
                        "check": "unsupported_format",
                        "status": "unparsed",
                        "blocking": False,
                        "reason": f"未支持的原始格式（{ext_l or '无后缀'}），未进行自动数值解析，需人工核查",
                    }
                )

    for ent in tab_entries:
        fp = Path(ent["abs_path"])
        rel = ent["rel_path"]
        sheets, total_formulas, errs, warns = _read_excel_sheets(fp)
        read_errors.extend(errs)
        for w in warns:
            w["file"] = rel
            coverage_warnings.append(w)

        wb_num_cells = 0
        sheet_meta = []
        for sh in sheets:
            rows = sh["rows"]
            sname = sh["name"]
            sh_nums = 0

            # Detect P & FDR columns in header rows (first 15 rows; supports p.adjust, adj.P.Val, Benjamini, 校正P值, P.Value!)
            p_cols: list[tuple[int, int, str]] = []
            fdr_cols: list[tuple[int, int, str]] = []
            fdr_col_indices: set[int] = set()
            p_col_indices: set[int] = set()
            for r_idx in range(min(15, len(rows))):
                for c_idx, cell in enumerate(rows[r_idx]):
                    if not isinstance(cell, str):
                        continue
                    cl = cell.strip().lower()
                    if not cl:
                        continue
                    if re.search(
                        r"(^|[\s_.-])(fdr|q[\s_.-]?val(?:ue)?|padj|p[\s_.-]?adj(?:ust)?|adj[\s_.-]?p(?:[\s_.-]?val(?:ue)?)?|bh|benjamini(?:[\s_.-]?hochberg)?)($|[\s_.-])"
                        r"|校正\s*p\s*值?",
                        cl,
                    ):
                        fdr_cols.append((r_idx, c_idx, cell.strip()))
                        fdr_col_indices.add(c_idx)
                    elif re.search(r"(^|[\s_.-])(p[\s_.-]?val(?:ue)?|pval|raw[\s_.-]?p|p)($|[\s_.-])|^p值$", cl):
                        p_cols.append((r_idx, c_idx, cell.strip()))
                        p_col_indices.add(c_idx)

            paired_cols, ambig = _pair_p_and_fdr_columns(p_cols, fdr_cols)
            for a in ambig:
                ambiguous_fdr_pairs.append({"file": rel, "sheet": sname, **a})

            # V2.5 SOTA: Recompute hardcoded Mean / Average columns against explicit replicate columns (fixes P1-11 & P2)!
            mean_hdr_re = re.compile(r"^(?:mean|avg|average|均值|平均|平均值)(?:[\s_(-].*)?$", re.I)
            mean_exclude_re = re.compile(r"(?:geometric|几何|median|中位|harmonic|调和|trimmed|weighted|加权|log\d*|rank)", re.I)
            rep_explicit_re = re.compile(r"^(?:r|rep|replicate|sample|m|mouse|well|exp|trial|tech|bio|#)?[\s_-]*\d+$", re.I)
            non_rep_re = re.compile(
                r"^(?:age|weight|bw|dose|conc|concentration|n|count|size|log2?fc|fc|lfcse|stat|z|t|f|sd|sem|se|cv|iqr|min|max|median|sum|total|p|pval|p[\s_.-]?val(?:ue)?|fdr|padj|qval|id|no|index|day|time|hour|week|group|gene|sample|mouse)$",
                re.I,
            )

            def _is_replicate_group(indices: list[int], hrow: list[str]) -> bool:
                if len(indices) < 2:
                    return False
                names = [hrow[i] for i in indices]
                if any(not nm or non_rep_re.match(nm.strip()) for nm in names):
                    return False
                if all(rep_explicit_re.match(nm.strip()) for nm in names):
                    return True
                # Also accept identical-prefix numbered replicates (e.g. Ctrl_1, Ctrl_2, Ctrl_3)
                prefixes = set()
                for nm in names:
                    pm = re.match(r"^([A-Za-z\u4e00-\u9fff]+[\s_-]*)(\d+)$", nm.strip())
                    if not pm:
                        return False
                    prefixes.add(pm.group(1).lower())
                return len(prefixes) == 1

            for hdr_r in range(min(10, len(rows))):
                hdr_row = [str(c).strip() if c is not None else "" for c in rows[hdr_r]]
                mean_cols = [
                    ci
                    for ci, h in enumerate(hdr_row)
                    if h and mean_hdr_re.match(h) and not mean_exclude_re.search(h)
                ]
                if not mean_cols:
                    continue
                for mc in mean_cols:
                    # Gather contiguous explicit replicate columns immediately LEFT of Mean (excluding label col 0), or RIGHT if Mean is on the left
                    left_cols: list[int] = []
                    for ci in range(mc - 1, 0, -1):
                        h_c = hdr_row[ci]
                        if h_c and not mean_hdr_re.match(h_c) and ci not in p_col_indices and ci not in fdr_col_indices and not non_rep_re.match(h_c):
                            if rep_explicit_re.match(h_c) or re.match(r"^[A-Za-z\u4e00-\u9fff]+[\s_-]*\d+$", h_c):
                                left_cols.append(ci)
                            else:
                                break
                        else:
                            break
                    left_cols.reverse()
                    right_cols: list[int] = []
                    for ci in range(mc + 1, len(hdr_row)):
                        h_c = hdr_row[ci]
                        if h_c and not mean_hdr_re.match(h_c) and ci not in p_col_indices and ci not in fdr_col_indices and not non_rep_re.match(h_c):
                            if rep_explicit_re.match(h_c) or re.match(r"^[A-Za-z\u4e00-\u9fff]+[\s_-]*\d+$", h_c):
                                right_cols.append(ci)
                            else:
                                break
                        else:
                            break
                    if _is_replicate_group(left_cols, hdr_row):
                        rep_cols = left_cols
                    elif _is_replicate_group(right_cols, hdr_row):
                        rep_cols = right_cols
                    else:
                        continue
                    for r_idx in range(hdr_r + 1, len(rows)):
                        row = rows[r_idx]
                        if mc >= len(row):
                            continue
                        rep_val = _as_float(row[mc])
                        if rep_val is None:
                            continue
                        r_vals = [_as_float(row[ci]) for ci in rep_cols if ci < len(row)]
                        r_nums = [v for v in r_vals if v is not None]
                        if len(r_nums) >= 2:
                            calc_m = statistics.mean(r_nums)
                            tol = max(1e-2, 0.005 * max(abs(calc_m), abs(rep_val)))
                            if abs(rep_val - calc_m) > tol:
                                summary_recompute_total += 1
                                if len(summary_recompute_mismatches) < 40:
                                    summary_recompute_mismatches.append(
                                        {
                                            "file": rel,
                                            "sheet": sname,
                                            "row": r_idx + 1,
                                            "coord": f"{col_index_to_letter(mc + 1)}{r_idx + 1}",
                                            "row_label": str(row[0]).strip() if row and row[0] is not None else f"row {r_idx + 1}",
                                            "reported_mean": rep_val,
                                            "recomputed_mean": round(calc_m, 6),
                                            "rel_diff_pct": round(abs(rep_val - calc_m) / max(abs(calc_m), 1e-9) * 100.0, 2),
                                            "replicate_cols": [hdr_row[ci] for ci in rep_cols],
                                        }
                                    )
                break

            # PR 2 (P1): Independent SD/SEM recomputation per contiguous replicate block (works with or without Mean col, never pools 2 blocks!)
            sd_hdr_re = re.compile(r"^(?:sd|s\.?d\.?|std|stdev|标准差)(?:\s*\(.*\))?$", re.I)
            sem_hdr_re = re.compile(r"^(?:sem|s\.?e\.?m\.?|se|标准误)(?:\s*\(.*\))?$", re.I)
            for hdr_r in range(min(10, len(rows))):
                hdr_row = [str(c).strip() if c is not None else "" for c in rows[hdr_r]]
                sd_cols = [ci for ci, h in enumerate(hdr_row) if h and sd_hdr_re.match(h)]
                sem_cols = [ci for ci, h in enumerate(hdr_row) if h and sem_hdr_re.match(h)]
                if not (sd_cols or sem_cols):
                    continue

                def _find_adjacent_rep_block(stat_col: int) -> list[int]:
                    # Walk left past immediately adjacent Mean/SD/SEM summary columns, then collect contiguous replicate cols (including col 0 if replicate-named!)
                    cursor = stat_col - 1
                    while cursor >= 0 and (
                        mean_hdr_re.match(hdr_row[cursor]) or sd_hdr_re.match(hdr_row[cursor]) or sem_hdr_re.match(hdr_row[cursor])
                    ):
                        cursor -= 1
                    left_blk: list[int] = []
                    for ci in range(cursor, -1, -1):
                        h_c = hdr_row[ci]
                        if (
                            h_c
                            and not mean_hdr_re.match(h_c)
                            and not sd_hdr_re.match(h_c)
                            and not sem_hdr_re.match(h_c)
                            and ci not in p_col_indices
                            and ci not in fdr_col_indices
                            and not non_rep_re.match(h_c)
                            and (rep_explicit_re.match(h_c) or re.match(r"^[A-Za-z\u4e00-\u9fff]+[\s_-]*\d+$", h_c))
                        ):
                            left_blk.append(ci)
                        else:
                            break
                    left_blk.reverse()
                    if _is_replicate_group(left_blk, hdr_row):
                        return left_blk
                    # Fallback: walk right past summary cols
                    cursor_r = stat_col + 1
                    while cursor_r < len(hdr_row) and (
                        mean_hdr_re.match(hdr_row[cursor_r]) or sd_hdr_re.match(hdr_row[cursor_r]) or sem_hdr_re.match(hdr_row[cursor_r])
                    ):
                        cursor_r += 1
                    right_blk: list[int] = []
                    for ci in range(cursor_r, len(hdr_row)):
                        h_c = hdr_row[ci]
                        if (
                            h_c
                            and not mean_hdr_re.match(h_c)
                            and not sd_hdr_re.match(h_c)
                            and not sem_hdr_re.match(h_c)
                            and ci not in p_col_indices
                            and ci not in fdr_col_indices
                            and not non_rep_re.match(h_c)
                            and (rep_explicit_re.match(h_c) or re.match(r"^[A-Za-z\u4e00-\u9fff]+[\s_-]*\d+$", h_c))
                        ):
                            right_blk.append(ci)
                        else:
                            break
                    return right_blk if _is_replicate_group(right_blk, hdr_row) else []

                for sc in sd_cols:
                    rep_blk = _find_adjacent_rep_block(sc)
                    if not rep_blk:
                        continue
                    for r_idx in range(hdr_r + 1, len(rows)):
                        row = rows[r_idx]
                        if sc >= len(row):
                            continue
                        rep_sd = _as_float(row[sc])
                        if rep_sd is None or rep_sd < 0:
                            continue
                        r_nums = [v for v in (_as_float(row[ci]) for ci in rep_blk if ci < len(row)) if v is not None]
                        if len(r_nums) < 2:
                            continue
                        sd_sample = statistics.stdev(r_nums)
                        sd_pop = statistics.pstdev(r_nums)
                        sem_calc = sd_sample / math.sqrt(len(r_nums))
                        tol_sd = max(0.02, 0.02 * max(sd_sample, rep_sd))
                        if abs(rep_sd - sd_sample) > tol_sd and abs(rep_sd - sd_pop) > tol_sd:
                            tol_sem = max(0.02, 0.025 * max(sem_calc, rep_sd))
                            is_swap = abs(rep_sd - sem_calc) <= tol_sem and abs(sd_sample - sem_calc) > tol_sd
                            sd_sem_total += 1
                            if len(sd_sem_errors) < 40:
                                sd_sem_errors.append(
                                    {
                                        "file": rel,
                                        "sheet": sname,
                                        "row": r_idx + 1,
                                        "coord": f"{col_index_to_letter(sc + 1)}{r_idx + 1}",
                                        "kind": "sd_sem_swap" if is_swap else "sd_mismatch",
                                        "reported_value": rep_sd,
                                        "recomputed_sd": round(sd_sample, 4),
                                        "recomputed_sem": round(sem_calc, 4),
                                        "n": len(r_nums),
                                    }
                                )
                for ec in sem_cols:
                    rep_blk = _find_adjacent_rep_block(ec)
                    if not rep_blk:
                        continue
                    for r_idx in range(hdr_r + 1, len(rows)):
                        row = rows[r_idx]
                        if ec >= len(row):
                            continue
                        rep_sem = _as_float(row[ec])
                        if rep_sem is None or rep_sem < 0:
                            continue
                        r_nums = [v for v in (_as_float(row[ci]) for ci in rep_blk if ci < len(row)) if v is not None]
                        if len(r_nums) < 2:
                            continue
                        sd_sample = statistics.stdev(r_nums)
                        sem_calc = sd_sample / math.sqrt(len(r_nums))
                        tol_sem = max(0.02, 0.025 * max(sem_calc, rep_sem))
                        if abs(rep_sem - sem_calc) > tol_sem:
                            tol_sd = max(0.02, 0.025 * max(sd_sample, rep_sem))
                            is_rev_swap = abs(rep_sem - sd_sample) <= tol_sd and abs(sd_sample - sem_calc) > tol_sem
                            sd_sem_total += 1
                            if len(sd_sem_errors) < 40:
                                sd_sem_errors.append(
                                    {
                                        "file": rel,
                                        "sheet": sname,
                                        "row": r_idx + 1,
                                        "coord": f"{col_index_to_letter(ec + 1)}{r_idx + 1}",
                                        "kind": "sem_sd_swap" if is_rev_swap else "sem_mismatch",
                                        "reported_value": rep_sem,
                                        "recomputed_sd": round(sd_sample, 4),
                                        "recomputed_sem": round(sem_calc, 4),
                                        "n": len(r_nums),
                                    }
                                )
                break

            # PR 2 (P1 #3 & P2): Score candidate header rows across first 10 rows (avoids picking title rows!)
            wetlab_hdr_r = None
            wetlab_hdr: list[str] = []
            best_hdr_score = -1
            wl_kw_re = re.compile(
                r"(?:event|status|censor|day|time|survival|group|arm|ddct|ΔΔct|2\^|fold|%|percent|pct|actin|gapdh|tubulin|primer|sequence|seq|oligo|sample|mouse|lane|target|sd|sem|mean|/)",
                re.I,
            )
            for hr in range(min(10, len(rows))):
                cand_h = [str(c).strip() if c is not None else "" for c in rows[hr]]
                non_empty = [c for c in cand_h if c and _as_float(c) is None]
                if len(non_empty) < 2:
                    continue
                kw_hits = sum(1 for c in non_empty if wl_kw_re.search(c))
                score = kw_hits * 10 + min(len(non_empty), 8)
                if score > best_hdr_score:
                    best_hdr_score = score
                    wetlab_hdr_r = hr
                    wetlab_hdr = cand_h

            if wetlab_hdr_r is not None:
                wl_lower = [h.lower() for h in wetlab_hdr]
                wl_body = rows[wetlab_hdr_r + 1 :]

                def _find_wl_col(pat: str, exclude_pat: str = "") -> int | None:
                    for i, h in enumerate(wl_lower):
                        if h and re.search(pat, h):
                            if exclude_pat and re.search(exclude_pat, h):
                                continue
                            return i
                    return None

                # (a) Survival domain check + Mantel-Cox log-rank P computation (handles Censored coding & numeric group 0!)
                ev_col = _find_wl_col(r"^(?:event|status|censor(?:ed|ing)?|death|dead|outcome|结局|事件|状态)(?:[\s_(]|$)")
                dy_col = _find_wl_col(r"^(?:day|days|time|survival(?:[\s_]*(?:day|time|month|week))?|os(?:[\s_]*(?:time|day|month))?|pfs(?:[\s_]*(?:time|day|month))?|天数|生存时间|时间)(?:[\s_(]|$)")
                gr_col = _find_wl_col(r"^(?:group|arm|treatment|cohort|condition|组别|分组)(?:[\s_(]|$)")
                if ev_col is not None and dy_col is not None:
                    ev_is_censored_flag = bool(re.search(r"^censor(?:ed|ing)?(?:[\s_(]|$)", wl_lower[ev_col]))
                    clean_times: list[float] = []
                    clean_events: list[int] = []
                    clean_groups: list[str] = []
                    excluded_surv_rows = 0
                    for bi, r in enumerate(wl_body):
                        row_num = wetlab_hdr_r + 2 + bi
                        if ev_col >= len(r) or dy_col >= len(r):
                            continue
                        raw_ev = r[ev_col]
                        raw_dy = r[dy_col]
                        if (raw_ev is None or str(raw_ev).strip() == "") and (raw_dy is None or str(raw_dy).strip() == ""):
                            continue
                        ev_v = _as_float(raw_ev)
                        dy_v = _as_float(raw_dy)
                        row_ok = True
                        if ev_v is None or ev_v not in (0.0, 1.0):
                            row_ok = False
                            survival_domain_total += 1
                            if len(survival_domain_errors) < 40:
                                survival_domain_errors.append(
                                    {
                                        "file": rel,
                                        "sheet": sname,
                                        "row": row_num,
                                        "coord": f"{col_index_to_letter(ev_col + 1)}{row_num}",
                                        "kind": "invalid_event_code",
                                        "value": ev_v if ev_v is not None else str(raw_ev),
                                        "detail": f"生存事件编码应为 0/1，检出 {raw_ev!r}",
                                    }
                                )
                        if dy_v is None or dy_v < 0:
                            row_ok = False
                            survival_domain_total += 1
                            if len(survival_domain_errors) < 40:
                                survival_domain_errors.append(
                                    {
                                        "file": rel,
                                        "sheet": sname,
                                        "row": row_num,
                                        "coord": f"{col_index_to_letter(dy_col + 1)}{row_num}",
                                        "kind": "negative_survival_time",
                                        "value": dy_v if dy_v is not None else str(raw_dy),
                                        "detail": f"生存时间非法或为负值：{raw_dy!r}",
                                    }
                                )
                        if not row_ok:
                            excluded_surv_rows += 1
                            continue
                        if gr_col is not None and gr_col < len(r) and r[gr_col] is not None:
                            g_str = str(r[gr_col]).strip()
                            if g_str != "":
                                ev_int = (1 - int(ev_v)) if ev_is_censored_flag else int(ev_v)
                                clean_times.append(float(dy_v))
                                clean_events.append(ev_int)
                                clean_groups.append(g_str)
                    if len(clean_times) >= 4 and len(set(clean_groups)) == 2:
                        lr_chi2, lr_p, lr_grps = _compute_mantel_cox_logrank(clean_times, clean_events, clean_groups)
                        if lr_p is not None:
                            fk_panel = _extract_fig_key(sname, keep_panel=True)
                            if fk_panel == "UNGROUPED":
                                fk_panel = _extract_fig_key(rel, keep_panel=True)
                            survival_logrank_results.append(
                                {
                                    "file": rel,
                                    "sheet": sname,
                                    "figure_key": fk_panel,
                                    "figure_base": _extract_fig_key(sname, keep_panel=False) if _extract_fig_key(sname, keep_panel=False) != "UNGROUPED" else _extract_fig_key(rel, keep_panel=False),
                                    "groups": lr_grps,
                                    "n_valid": len(clean_times),
                                    "excluded_rows": excluded_surv_rows,
                                    "event_inverted_from_censored": ev_is_censored_flag,
                                    "chi2": round(lr_chi2, 4) if lr_chi2 is not None else None,
                                    "logrank_p": float(f"{lr_p:.10g}"),
                                }
                            )

                # (b) Flow cytometry / composition percentage closure (supports BOTH 0..100% AND 0..1 Excel fraction scales!)
                pct_cols = [
                    i
                    for i, h in enumerate(wetlab_hdr)
                    if h and ("%" in h or re.search(r"\b(?:percent|pct|proportion|fraction)\b|占比|百分比", h, re.I))
                    and not re.search(r"\b(?:total|sum)\b|合计|总计", h, re.I)
                ]
                if len(pct_cols) >= 3:
                    row_sums: list[tuple[int, float, float]] = []
                    for bi, r in enumerate(wl_body):
                        vals = [_as_float(r[ci]) for ci in pct_cols if ci < len(r)]
                        if len(vals) == len(pct_cols) and all(v is not None for v in vals):
                            num_v = [float(v) for v in vals if v is not None]
                            row_sums.append((wetlab_hdr_r + 2 + bi, sum(num_v), max(num_v)))
                    if len(row_sums) >= 3:
                        near100 = sum(1 for _, s, _ in row_sums if abs(s - 100.0) <= 2.0)
                        near1 = sum(1 for _, s, mx in row_sums if abs(s - 1.0) <= 0.02 and mx <= 1.05)
                        if near100 >= 0.60 * len(row_sums):
                            for row_num, s_val, _ in row_sums:
                                if abs(s_val - 100.0) > 2.0:
                                    percent_closure_total += 1
                                    if len(percent_closure_errors) < 40:
                                        percent_closure_errors.append(
                                            {
                                                "file": rel,
                                                "sheet": sname,
                                                "row": row_num,
                                                "coord": f"Row {row_num}",
                                                "scale": "percent_100",
                                                "sum_pct": round(s_val, 3),
                                                "pct_cols": [wetlab_hdr[ci] for ci in pct_cols],
                                            }
                                        )
                        elif near1 >= 0.60 * len(row_sums):
                            for row_num, s_val, _ in row_sums:
                                if abs(s_val - 1.0) > 0.02:
                                    percent_closure_total += 1
                                    if len(percent_closure_errors) < 40:
                                        percent_closure_errors.append(
                                            {
                                                "file": rel,
                                                "sheet": sname,
                                                "row": row_num,
                                                "coord": f"Row {row_num}",
                                                "scale": "fraction_1",
                                                "sum_pct": round(s_val * 100.0, 3),
                                                "pct_cols": [wetlab_hdr[ci] for ci in pct_cols],
                                            }
                                        )

                # (c) qPCR 2^-ddCt direction & arithmetic consistency (prioritizes explicit 2^-ddCt col, excludes log2/log10 FC, requires fc > 0!)
                ddct_col = _find_wl_col(r"^(?:ddct|ΔΔct|δδct|delta[\s_-]*delta[\s_-]*ct)$")
                fc_col = _find_wl_col(r"2\s*\^\s*\(?\s*[-−–]?\s*(?:dd|ΔΔ|δδ)ct", exclude_pat=r"\blog\d*\b|\bln\b")
                if fc_col is None:
                    fc_col = _find_wl_col(r"(?:fold[\s_-]*change|relative[\s_-]*(?:expression|mrna|level))", exclude_pat=r"\blog\d*\b|\bln\b")
                if ddct_col is not None and fc_col is not None and ddct_col != fc_col:
                    for bi, r in enumerate(wl_body):
                        row_num = wetlab_hdr_r + 2 + bi
                        if ddct_col >= len(r) or fc_col >= len(r):
                            continue
                        dd_v = _as_float(r[ddct_col])
                        fc_v = _as_float(r[fc_col])
                        if dd_v is None or fc_v is None or abs(dd_v) > 40:
                            continue
                        exp_fc = 2.0 ** (-dd_v)
                        inv_fc = 2.0 ** dd_v
                        tol_fc = max(1e-6, 0.03 * max(abs(exp_fc), abs(fc_v)))
                        if fc_v <= 0 or abs(fc_v - exp_fc) > tol_fc:
                            inverted = fc_v > 0 and abs(dd_v) > 0.05 and abs(fc_v - inv_fc) <= max(1e-4, 0.03 * max(abs(inv_fc), abs(fc_v)))
                            qpcr_ddct_total += 1
                            if len(qpcr_ddct_errors) < 40:
                                qpcr_ddct_errors.append(
                                    {
                                        "file": rel,
                                        "sheet": sname,
                                        "row": row_num,
                                        "coord": f"{col_index_to_letter(fc_col + 1)}{row_num}",
                                        "ddct": dd_v,
                                        "reported_fc": fc_v,
                                        "expected_2_neg_ddct": round(exp_fc, 6),
                                        "inverted_sign": inverted,
                                    }
                                )

                # (d) WB / Densitometry explicit A/B ratio consistency (exact match priority, safe positive normalization ONLY when justified!)
                unit_slash_re = re.compile(r"^(?:mg|ug|μg|ng|pg|mmol|umol|μmol|cells?|cfu|pfu|u|iu|g|kg|ml|ul|μl|n|m)/(?:ml|l|ul|μl|dl|kg|g|m2|a|min|h|hr|s|day|wk|well)$", re.I)

                def _match_wb_col(q: str, skip_cols: set[int]) -> int | None:
                    # Priority 1: exact match; Priority 2: exact prefix + separator (e.g. 'akt_gray', NOT 'p-akt' for 'akt'!)
                    for k, x in enumerate(wl_lower):
                        if k not in skip_cols and x == q:
                            return k
                    cands = [
                        k
                        for k, x in enumerate(wl_lower)
                        if k not in skip_cols and x and (x.startswith(q + "_") or x.startswith(q + " ") or x.startswith(q + "("))
                    ]
                    return cands[0] if len(cands) == 1 else None

                for ci, h in enumerate(wetlab_hdr):
                    if not h or "/" not in h or unit_slash_re.match(h.strip()):
                        continue
                    m_rat = re.match(r"^(?:(?:rel(?:ative)?|norm(?:alized)?|fold)[\s_-]*)?([^/()]+?)\s*/\s*([^/()]+?)(?:\s*\(.*\))?$", h.strip(), re.I)
                    if not m_rat:
                        continue
                    num_q = m_rat.group(1).strip().lower()
                    den_q = m_rat.group(2).strip().lower()
                    if len(num_q) < 2 or len(den_q) < 2 or num_q.isdigit() or den_q.isdigit():
                        continue
                    a_col = _match_wb_col(num_q, {ci})
                    b_col = _match_wb_col(den_q, {ci, a_col} if a_col is not None else {ci})
                    if a_col is not None and b_col is not None:
                        triples: list[tuple[int, float, float]] = []
                        for bi, r in enumerate(wl_body):
                            row_num = wetlab_hdr_r + 2 + bi
                            if max(a_col, b_col, ci) >= len(r):
                                continue
                            av, bv, rv = _as_float(r[a_col]), _as_float(r[b_col]), _as_float(r[ci])
                            if av is not None and bv is not None and rv is not None and abs(bv) > 1e-9:
                                triples.append((row_num, av / bv, rv))
                        if len(triples) >= 2:
                            hdr_claims_norm = bool(re.search(r"(?:norm|rel|fold|ctrl|control|相对|归一)", h, re.I))
                            has_unit_ctrl = any(abs(rep_r - 1.0) <= 0.02 for _, _, rep_r in triples)
                            pos_factors = [
                                raw_r / rep_r
                                for _, raw_r, rep_r in triples
                                if rep_r > 1e-9 and raw_r > 1e-9 and math.isfinite(raw_r / rep_r)
                            ]
                            norm_k = 1.0
                            raw_ok_cnt = sum(1 for _, raw_r, rep_r in triples if abs(raw_r - rep_r) <= max(0.01, 0.02 * max(abs(raw_r), abs(rep_r))))
                            # Only allow positive control normalization if header says normalized OR a control row is normalized to 1.0!
                            if (hdr_claims_norm or has_unit_ctrl) and raw_ok_cnt < 0.60 * len(triples) and len(pos_factors) >= 2:
                                med_k = statistics.median(pos_factors)
                                if med_k > 1e-9 and math.isfinite(med_k):
                                    norm_ok_cnt = sum(
                                        1
                                        for _, raw_r, rep_r in triples
                                        if abs((raw_r / med_k) - rep_r) <= max(0.01, 0.02 * max(abs(raw_r / med_k), abs(rep_r)))
                                    )
                                    if norm_ok_cnt >= 0.60 * len(triples):
                                        norm_k = med_k
                            for row_num, raw_r, rep_r in triples:
                                exp_r = raw_r / norm_k
                                tol_r = max(0.01, 0.02 * max(abs(exp_r), abs(rep_r)))
                                if abs(rep_r - exp_r) > tol_r:
                                    wb_ratio_total += 1
                                    if len(wb_ratio_errors) < 40:
                                        wb_ratio_errors.append(
                                            {
                                                "file": rel,
                                                "sheet": sname,
                                                "row": row_num,
                                                "coord": f"{col_index_to_letter(ci + 1)}{row_num}",
                                                "ratio_col": h,
                                                "reported_ratio": rep_r,
                                                "expected_ratio": round(exp_r, 4),
                                                "normalized_factor": round(norm_k, 4) if norm_k != 1.0 else 1.0,
                                            }
                                        )

                # (e) Table-level primer / accession / cell-line check across ALL rows (explicit warning if >50k rows, no silent 2k drop!)
                primer_seq_cols = {
                    i
                    for i, h in enumerate(wl_lower)
                    if h
                    and re.search(r"(?:sequence|\bseq\b|oligo|sirna|shrna|sgrna|grna|序列|primer(?:[\s_-]*(?:f|r|fwd|rev|forward|reverse|seq|sequence))?$)", h)
                    and not re.search(r"\b(?:name|id|gene|target|symbol|length|tm|gc|product|amplicon)\b|名称|基因|长度", h)
                }
                if len(wl_body) > 50000:
                    coverage_warnings.append(
                        {
                            "file": rel,
                            "sheet": sname,
                            "check": "table_reagent_row_limit",
                            "status": "partial",
                            "blocking": False,
                            "reason": f"{sname} 超过 50,000 行，仅对前 50,000 行执行试剂/引物/细胞系扫描",
                        }
                    )
                for bi, r in enumerate(wl_body[:50000]):
                    row_num = wetlab_hdr_r + 2 + bi
                    for ci, cell in enumerate(r):
                        if not isinstance(cell, str):
                            continue
                        ct = cell.strip()
                        if len(ct) < 2:
                            continue
                        coord_str = f"{sname}!{col_index_to_letter(ci + 1)}{row_num}"
                        cell_primer_hit = False
                        if ci in primer_seq_cols:
                            p_err = _validate_primer_candidate(ct, rel, coord_str)
                            if p_err is not None:
                                cell_primer_hit = True
                                table_primer_total += 1
                                if len(table_primer_errors) < 30:
                                    table_primer_errors.append(p_err)
                        a_e, p_e, c_e = _scan_identifiers_and_reagents(ct, rel, source_tag=coord_str)
                        for x in a_e:
                            table_accession_total += 1
                            if len(table_accession_errors) < 30:
                                table_accession_errors.append(x)
                        if not cell_primer_hit:
                            for x in p_e:
                                table_primer_total += 1
                                if len(table_primer_errors) < 30:
                                    table_primer_errors.append(x)
                        for x in c_e:
                            table_cell_line_total += 1
                            if len(table_cell_line_hits) < 30:
                                table_cell_line_hits.append(x)

            for hdr_r, pc, pname, fc, fname in paired_cols:
                bad_rows = []
                total_bad = 0
                for r_idx in range(hdr_r + 1, len(rows)):
                    row = rows[r_idx]
                    if pc >= len(row) or fc >= len(row):
                        continue
                    pv = _as_float(row[pc])
                    fv = _as_float(row[fc])
                    if pv is not None and fv is not None and 0.0 <= pv <= 1.0 and 0.0 <= fv <= 1.0:
                        # Pure relative precision tolerance catches 1e-20 vs 1e-30 cleanly!
                        if pv > 0.0 and fv < pv * (1.0 - 1e-6):
                            total_bad += 1
                            if len(bad_rows) < 10:
                                bad_rows.append(
                                    {
                                        "row": r_idx + 1,
                                        "p_coord": f"{col_index_to_letter(pc + 1)}{r_idx + 1}",
                                        "fdr_coord": f"{col_index_to_letter(fc + 1)}{r_idx + 1}",
                                        "p": pv,
                                        "fdr": fv,
                                    }
                                )
                if total_bad > 0:
                    fdr_lt_p.append(
                        {
                            "file": rel,
                            "sheet": sname,
                            "p_col": pname,
                            "fdr_col": fname,
                            "violation_count": total_bad,
                            "examples": bad_rows,
                        }
                    )

            col_series: dict[int, list[tuple[int, float]]] = defaultdict(list)
            for r_idx, row in enumerate(rows):
                prev_val = None
                prev_c = None
                for c_idx, cell in enumerate(row):
                    fv = _as_float(cell)
                    if fv is None:
                        prev_val = None
                        continue
                    sh_nums += 1
                    col_series[c_idx].append((r_idx, fv))
                    coord = f"{col_index_to_letter(c_idx + 1)}{r_idx + 1}"
                    if _is_nontrivial_float(fv):
                        # Exact canonical key (15 sig digits) prevents 1.234561 == 1.234562 false exact dup!
                        key = f"{fv:.15g}"
                        bucket = exact_val_index.get(key)
                        if bucket is None:
                            bucket = {"count": 0, "contexts": set(), "samples": []}
                            exact_val_index[key] = bucket
                        bucket["count"] += 1
                        ctx = (rel, sname)
                        is_new_ctx = ctx not in bucket["contexts"]
                        bucket["contexts"].add(ctx)
                        if len(bucket["samples"]) < 12 or (is_new_ctx and len(bucket["samples"]) < 24):
                            bucket["samples"].append(
                                {"file": rel, "sheet": sname, "coord": coord, "value": fv}
                            )
                        if prev_val is not None and prev_c == c_idx - 1 and fv == prev_val:
                            # Suppress BH max-P legitimate equality where adjacent P and FDR columns are equal!
                            is_p_fdr_pair = (prev_c in p_col_indices and c_idx in fdr_col_indices) or (
                                prev_c in fdr_col_indices and c_idx in p_col_indices
                            )
                            if not is_p_fdr_pair:
                                consecutive_dups.append(
                                    {
                                        "direction": "horizontal",
                                        "file": rel,
                                        "sheet": sname,
                                        "coords": [
                                            f"{col_index_to_letter(prev_c + 1)}{r_idx + 1}",
                                            coord,
                                        ],
                                        "value": fv,
                                    }
                                )
                    prev_val = fv
                    prev_c = c_idx

            for c_idx, series in col_series.items():
                for idx in range(1, len(series)):
                    r_prev, v_prev = series[idx - 1]
                    r_cur, v_cur = series[idx]
                    if r_cur == r_prev + 1 and _is_nontrivial_float(v_cur) and v_cur == v_prev:
                        consecutive_dups.append(
                            {
                                "direction": "vertical",
                                "file": rel,
                                "sheet": sname,
                                "coords": [
                                    f"{col_index_to_letter(c_idx + 1)}{r_prev + 1}",
                                    f"{col_index_to_letter(c_idx + 1)}{r_cur + 1}",
                                ],
                                "value": v_cur,
                            }
                        )

                # Suppress false positives on continuous unbounded expression/count/concentration tables:
                # 1. Word-bounded percentage/proportion header tokens (never match 'rate'/'ratio' inside 'Concentration'!)
                # 2. Genuine distribution gap check (not tautological p10 on already-filtered main_vals!)
                # 3. Bidirectional detection: catches BOTH 0.49 in a [0..100]% column AND 49 in a [0..1] fraction column!
                if c_idx not in p_col_indices and c_idx not in fdr_col_indices:
                    pos_vals = [(r, v) for r, v in series if v > 0]
                    if len(pos_vals) >= 4:
                        col_hdr_txt = " ".join(
                            str(rows[hr][c_idx]).strip()
                            for hr in range(min(3, len(rows)))
                            if c_idx < len(rows[hr]) and rows[hr][c_idx] is not None and _as_float(rows[hr][c_idx]) is None
                        )
                        is_pct_hdr = bool(
                            re.search(
                                r"(?:%|\b(?:percent|percentage|pct|proportion|fraction|rate|ratio)\b|比例|百分比|占比|率)",
                                col_hdr_txt,
                                re.I,
                            )
                        )
                        max_v = max(v for _, v in pos_vals)
                        bounded_pct_scale = (max_v <= 100.5) and (len(pos_vals) <= 500)
                        if is_pct_hdr or bounded_pct_scale:
                            med = statistics.median([v for _, v in pos_vals])
                            n_pos = len(pos_vals)
                            # Direction A: majority in [5, 100], isolated outlier in [0.05, 1.0] (forgot ×100)
                            if 5.0 <= med <= 100.0:
                                main_vals = [v for _, v in pos_vals if 5.0 <= v <= 100.5]
                                gap_vals = [v for _, v in pos_vals if 1.0 < v < 5.0]
                                cand_small = [
                                    (r, v)
                                    for r, v in pos_vals
                                    if 0.05 <= v <= 1.0 and 5.0 <= v * 100.0 <= 100.0 and (med / v) >= 15.0
                                ]
                                if (
                                    cand_small
                                    and (len(main_vals) / n_pos) >= 0.70
                                    and (len(cand_small) / n_pos) <= 0.25
                                    and (len(gap_vals) / n_pos) <= 0.05
                                ):
                                    for r, v in cand_small:
                                        factor100_total += 1
                                        if len(factor100_suspects) < 60:
                                            factor100_suspects.append(
                                                {
                                                    "file": rel,
                                                    "sheet": sname,
                                                    "col": col_index_to_letter(c_idx + 1),
                                                    "col_header": col_hdr_txt[:60],
                                                    "coord": f"{col_index_to_letter(c_idx + 1)}{r + 1}",
                                                    "direction": "missing_x100",
                                                    "value": v,
                                                    "col_median": round(med, 4),
                                                    "value_x100": round(v * 100.0, 5),
                                                }
                                            )
                            # Direction B: majority in [0.05, 1.0], isolated outlier in [10, 100] (extra ×100 in fraction col!)
                            elif 0.05 <= med <= 0.99:
                                frac_vals = [v for _, v in pos_vals if 0.0 <= v <= 1.0]
                                gap_vals = [v for _, v in pos_vals if 1.0 < v < 10.0]
                                cand_big = [
                                    (r, v)
                                    for r, v in pos_vals
                                    if 10.0 <= v <= 100.0 and 0.05 <= (v / 100.0) <= 1.0 and (v / med) >= 15.0
                                ]
                                if (
                                    cand_big
                                    and (len(frac_vals) / n_pos) >= 0.70
                                    and (len(cand_big) / n_pos) <= 0.25
                                    and (len(gap_vals) / n_pos) <= 0.05
                                ):
                                    for r, v in cand_big:
                                        factor100_total += 1
                                        if len(factor100_suspects) < 60:
                                            factor100_suspects.append(
                                                {
                                                    "file": rel,
                                                    "sheet": sname,
                                                    "col": col_index_to_letter(c_idx + 1),
                                                    "col_header": col_hdr_txt[:60],
                                                    "coord": f"{col_index_to_letter(c_idx + 1)}{r + 1}",
                                                    "direction": "extra_x100",
                                                    "value": v,
                                                    "col_median": round(med, 4),
                                                    "value_div100": round(v / 100.0, 5),
                                                }
                                            )

                if len(series) >= 4:
                    all_columns.append(
                        {
                            "file": rel,
                            "sheet": sname,
                            "col_idx": c_idx,
                            "col_letter": col_index_to_letter(c_idx + 1),
                            "rows_map": dict(series),
                        }
                    )

            sheet_cols = [c for c in all_columns if c["file"] == rel and c["sheet"] == sname]
            if len(sheet_cols) > MAX_RATIO_COLS:
                coverage_warnings.append(
                    {
                        "file": rel,
                        "sheet": sname,
                        "check": "constant_ratio_pairs",
                        "status": "skipped",
                        "numeric_col_count": len(sheet_cols),
                        "reason": f"有效数值列 {len(sheet_cols)} > {MAX_RATIO_COLS}，跳过全列对固定比例扫描",
                    }
                )
            else:
                for c1, c2 in itertools.combinations(sheet_cols, 2):
                    shared_rows = sorted(set(c1["rows_map"]).intersection(c2["rows_map"]))
                    if len(shared_rows) < 4:
                        continue
                    row_ratios: list[tuple[int, float]] = []
                    for r in shared_rows:
                        v1 = c1["rows_map"][r]
                        v2 = c2["rows_map"][r]
                        if abs(v1) > 1e-6 and abs(v2) > 1e-6:
                            row_ratios.append((r, v2 / v1))
                    run_start = 0
                    while run_start < len(row_ratios):
                        base_r, base_val = row_ratios[run_start]
                        run_end = run_start + 1
                        while run_end < len(row_ratios):
                            cur_r, cur_val = row_ratios[run_end]
                            if (
                                cur_r == row_ratios[run_end - 1][0] + 1
                                and abs(cur_val - base_val) / abs(base_val) < 1e-3
                            ):
                                run_end += 1
                            else:
                                break
                        run_slice = row_ratios[run_start:run_end]
                        if len(run_slice) >= 4:
                            vals = [x[1] for x in run_slice]
                            mean_r = statistics.mean(vals)
                            if abs(mean_r) > 1e-6 and not (0.999 <= abs(mean_r) <= 1.001):
                                max_rel_dev = max(abs(x - mean_r) / abs(mean_r) for x in vals)
                                is_pow10 = any(
                                    abs(abs(mean_r) - p) / p < 1e-4
                                    for p in (0.001, 0.01, 0.1, 10.0, 100.0, 1000.0)
                                )
                                if max_rel_dev < 1e-3 and not is_pow10:
                                    constant_ratios.append(
                                        {
                                            "file": rel,
                                            "sheet": sname,
                                            "col_a": c1["col_letter"],
                                            "col_b": c2["col_letter"],
                                            "row_range": f"{run_slice[0][0] + 1}-{run_slice[-1][0] + 1}",
                                            "shared_n": len(vals),
                                            "ratio_b_over_a": round(mean_r, 6),
                                            "max_rel_dev": round(max_rel_dev, 7),
                                        }
                                    )
                        run_start = run_end

            wb_num_cells += sh_nums
            sheet_meta.append(
                {
                    "sheet": sname,
                    "nrows": sh["nrows"],
                    "ncols": sh["ncols"],
                    "numeric_cells": sh_nums,
                    "formula_cells": sh["formulas"],
                    "status": sh.get("status", "complete"),
                }
            )

        workbooks_summary.append(
            {
                "file": rel,
                "category": ent["category"],
                "ext": ent["ext"],
                "sheet_count": len(sheets),
                "numeric_cells": wb_num_cells,
                "formula_cells": total_formulas,
                "zero_formula_warning": (ent["ext"] in (".xlsx", ".xlsm") and wb_num_cells >= 20 and total_formulas == 0),
                "status": "failed" if errs else (
                    "uncached_formulas" if any(s["status"] == "uncached_formulas" for s in sheet_meta)
                    else ("truncated" if any(s["status"] == "truncated" for s in sheet_meta) else "complete")
                ),
                "sheets": sheet_meta,
            }
        )

    # Lineage-aware cross-sheet duplicate denoising: exclude expected raw -> processed -> source pass-through
    # within the SAME figure group so genuine cross-figure duplicates stand out cleanly!
    cross_dups = []
    lineage_cats = {"raw_instrument", "processed_data", "source_data", "supplementary_table"}
    for val_key, bucket in exact_val_index.items():
        if len(bucket["contexts"]) >= 2:
            ctx_figs = set()
            ctx_cats = set()
            for c_rel, c_sh in bucket["contexts"]:
                fk = _extract_fig_key(c_sh)
                if fk == "UNGROUPED":
                    fk = _extract_fig_key(c_rel)
                ctx_figs.add(fk)
                ctx_cats.add(cat_by_rel.get(c_rel, "other"))
            # Expected 3-tier pass-through: same concrete Figure across distinct tiers (e.g. raw + processed + source)
            if len(ctx_figs) == 1 and next(iter(ctx_figs)) != "UNGROUPED" and ctx_cats.issubset(lineage_cats) and len(ctx_cats) >= 2:
                continue
            cross_dups.append(
                {
                    "value_key": val_key,
                    "total_count": bucket["count"],
                    "distinct_sheet_count": len(bucket["contexts"]),
                    "locations": bucket["samples"][:12],
                }
            )
    cross_dups.sort(key=lambda x: x["total_count"], reverse=True)

    return {
        "workbook_count": len(workbooks_summary),
        "workbooks": workbooks_summary,
        "zero_formula_workbooks": [w["file"] for w in workbooks_summary if w["zero_formula_warning"]],
        "fdr_lt_p_violations_total": len(fdr_lt_p),
        "fdr_lt_p_violations": fdr_lt_p[:50],
        "ambiguous_p_fdr_pairs": ambiguous_fdr_pairs[:30],
        "summary_recompute_mismatches_total": summary_recompute_total,
        "summary_recompute_mismatches": summary_recompute_mismatches[:40],
        "constant_ratio_pairs": constant_ratios[:40],
        "factor100_suspects_total": factor100_total,
        "factor100_suspects": factor100_suspects[:60],
        "survival_domain_errors_total": survival_domain_total,
        "survival_domain_errors": survival_domain_errors[:40],
        "survival_logrank_results": survival_logrank_results,
        "percent_closure_errors_total": percent_closure_total,
        "percent_closure_errors": percent_closure_errors[:40],
        "qpcr_ddct_errors_total": qpcr_ddct_total,
        "qpcr_ddct_errors": qpcr_ddct_errors[:40],
        "wb_ratio_errors_total": wb_ratio_total,
        "wb_ratio_errors": wb_ratio_errors[:40],
        "sd_sem_errors_total": sd_sem_total,
        "sd_sem_errors": sd_sem_errors[:40],
        "table_accession_errors_total": table_accession_total,
        "table_accession_errors": table_accession_errors[:30],
        "table_primer_errors_total": table_primer_total,
        "table_primer_errors": table_primer_errors[:30],
        "table_cell_line_hits_total": table_cell_line_total,
        "table_cell_line_hits": table_cell_line_hits[:30],
        "consecutive_duplicates": consecutive_dups[:60],
        "cross_sheet_exact_duplicates_total": len(cross_dups),
        "cross_sheet_exact_duplicates": cross_dups[:60],
        "auxiliary_files": auxiliary_files,
        "coverage_warnings": coverage_warnings,
        "read_errors": read_errors,
    }


_SUPERSCRIPT_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")

# Curated offline watchlist of misidentified / contaminated / non-verifiable cell lines (ICLAC v13 + Cabanac/Byrne)
_UNAMBIGUOUS_BAD_CELL_LINES: dict[str, str] = {
    "BGC-803": "不可核实/疑似错拼胃癌细胞系（Cabanac/Byrne 名单，常见于 BGC-823 混淆，且 BGC-823 为 HeLa 污染系）",
    "BGC-823": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "MGC-803": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "MGC-823": "不可核实/疑似错拼细胞系（Cabanac/Byrne 名单）",
    "SGC-7901": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "HGC-7901": "不可核实/疑似错拼细胞系（Cabanac/Byrne 名单）",
    "BSG-803": "不可核实/疑似错拼细胞系（Cabanac/Byrne 名单）",
    "BSG-823": "不可核实/疑似错拼细胞系（Cabanac/Byrne 名单）",
    "BEL-7402": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "BEL-7404": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "SMMC-7721": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "QSG-7701": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "HL-7702": "ICLAC 登记被 HeLa 交叉污染的细胞系（L-02/LO2 同源）",
    "L-02": "ICLAC 登记被 HeLa 交叉污染的细胞系（常称正常肝细胞）",
    "Eca-109": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "EC109": "ICLAC 登记被 HeLa 交叉污染的细胞系（Eca-109）",
    "Tca-8113": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "HEp-2": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "HBL-100": "ICLAC 登记含 Y 染色体/非正常乳腺上皮来源细胞系",
    "MDA-MB-435": "ICLAC 登记实为黑色素瘤 M14 而非乳腺癌细胞系",
    "INT 407": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "INT-407": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "Chang liver": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "WISH": "ICLAC 登记被 HeLa 交叉污染的细胞系",
}
_CONTEXT_GATED_BAD_CELL_LINES: dict[str, str] = {
    "KB": "ICLAC 登记被 HeLa 交叉污染的细胞系",
    "LO2": "ICLAC 登记被 HeLa 交叉污染的细胞系（L-02）",
}


def _compute_mantel_cox_logrank(
    times: list[float], events: list[int], groups: list[str]
) -> tuple[float | None, float | None, list[str]]:
    """Exact two-group Mantel-Cox log-rank test (returns chi2, p_value, sorted_groups)."""
    uniq = sorted(set(groups))
    if len(uniq) != 2:
        return None, None, uniq
    g0 = uniq[0]
    obs_0 = 0.0
    exp_0 = 0.0
    var_0 = 0.0
    event_times = sorted({t for t, e in zip(times, events) if e == 1})
    if not event_times:
        return None, None, uniq
    for t in event_times:
        n_risk = sum(1 for ti in times if ti >= t)
        n1_risk = sum(1 for ti, gi in zip(times, groups) if ti >= t and gi == g0)
        d_all = sum(1 for ti, ei in zip(times, events) if ti == t and ei == 1)
        d1 = sum(1 for ti, ei, gi in zip(times, events, groups) if ti == t and ei == 1 and gi == g0)
        if n_risk <= 0:
            continue
        obs_0 += d1
        e_t = d_all * (n1_risk / n_risk)
        exp_0 += e_t
        if n_risk > 1:
            var_0 += d_all * (n1_risk / n_risk) * (1.0 - n1_risk / n_risk) * ((n_risk - d_all) / (n_risk - 1.0))
    if var_0 <= 1e-12:
        return None, None, uniq
    chi2_val = ((obs_0 - exp_0) ** 2) / var_0
    try:
        from scipy import stats as sp_stats

        p_val = float(sp_stats.chi2.sf(chi2_val, 1))
    except Exception:
        p_val = math.erfc(math.sqrt(chi2_val / 2.0))
    return chi2_val, p_val, uniq


def _grimmer_possible(mean: float, sd: float, n: int, dm: int = 2, ds: int = 2) -> bool:
    """GRIMMER (Anaya 2016 / Allard 2018): for integer data of size n, test whether an integer sum T
    and integer sum-of-squares Q can produce the reported mean and sample SD (ddof=1), including exact
    checks for n=2 (|x1-x2|=sd*sqrt(2) integer with parity T), exact minimum integer sum-of-squares q_min(T,n),
    and n=3 exact integer decomposition! (fixes Round-2 P1)
    """
    if n < 2:
        return True
    em = 0.5 * (10.0 ** -dm) + 1e-9
    es = 0.5 * (10.0 ** -ds) + 1e-9
    t_lo = math.ceil((mean - em) * n)
    t_hi = math.floor((mean + em) * n)
    if t_lo > t_hi:
        return False
    sd_lo = max(0.0, sd - es)
    sd_hi = sd + es

    # Exact n == 2: SD = |x1 - x2| / sqrt(2), so d = |x1 - x2| must be a non-negative integer with d % 2 == T % 2!
    if n == 2:
        d_lo = math.ceil(sd_lo * math.sqrt(2.0) - 1e-9)
        d_hi = math.floor(sd_hi * math.sqrt(2.0) + 1e-9)
        for T in range(t_lo, t_hi + 1):
            for d in range(max(0, d_lo), d_hi + 1):
                if (d & 1) == (T & 1):
                    return True
        return False

    for T in range(t_lo, t_hi + 1):
        # Exact minimum integer sum of squares for n integers summing to T!
        q_base, r_up = divmod(T, n)
        q_min_int = r_up * ((q_base + 1) ** 2) + (n - r_up) * (q_base ** 2)
        q_lo_f = (sd_lo ** 2) * (n - 1) + (T * T) / n
        q_hi_f = (sd_hi ** 2) * (n - 1) + (T * T) / n
        q_lo = max(math.ceil(q_lo_f - 1e-9), q_min_int)
        q_hi = math.floor(q_hi_f + 1e-9)
        if q_lo > q_hi:
            continue
        for Q in range(q_lo, q_hi + 1):
            if (Q & 1) != (T & 1):
                continue
            if n == 3:
                # Exact check for n=3: 3*Q - T^2 = (a-b)^2 + (b-c)^2 + (a-c)^2 = 2*(u^2 + u*v + v^2)
                rem3 = 3 * Q - T * T
                if rem3 < 0 or (rem3 & 1) != 0:
                    continue
                target_form = rem3 // 2
                lim = math.isqrt(target_form) + 1
                found3 = False
                for u in range(0, lim + 1):
                    # Solve v^2 + u*v + (u^2 - target_form) = 0
                    disc = 4 * target_form - 3 * u * u
                    if disc < 0:
                        break
                    s_disc = math.isqrt(disc)
                    if s_disc * s_disc == disc and (s_disc - u) >= 0 and ((s_disc - u) & 1) == 0:
                        v = (s_disc - u) // 2
                        # Need (T - u - 2*v) divisible by 3 so c is an integer
                        if (T - u - 2 * v) % 3 == 0 or (T + u + 2 * v) % 3 == 0 or (T - v - 2 * u) % 3 == 0:
                            found3 = True
                            break
                if found3:
                    return True
            else:
                return True
    return False


def _sprite_sd_bounds(mean: float, n: int, lo: int, hi: int, dm: int = 2) -> tuple[str, float, float] | None:
    """SPRITE (Heathers et al. 2018): returns ('ok', min_sd, max_sd) or ('out_of_scale', lo, hi)
    when reported mean lies outside [lo, hi] (never fabricates a clamped sum!).
    """
    if n < 2 or hi <= lo:
        return None
    em = 0.5 * (10.0 ** -dm) + 1e-9
    if mean < lo - em or mean > hi + em:
        return ("out_of_scale", float(lo), float(hi))
    t_lo = max(n * lo, math.ceil((mean - em) * n))
    t_hi = min(n * hi, math.floor((mean + em) * n))
    if t_lo > t_hi:
        return ("grim_infeasible", float(lo), float(hi))
    t_candidates = list(range(t_lo, t_hi + 1))

    min_sd = float("inf")
    max_sd = 0.0
    span = hi - lo
    for T in t_candidates:
        k_hi, rem = divmod(T - n * lo, span)
        if k_hi == n:
            x_max = [hi] * n
        else:
            x_max = [hi] * k_hi + [lo + rem] + [lo] * (n - k_hi - 1)
        sd_mx = statistics.stdev(x_max)
        if sd_mx > max_sd:
            max_sd = sd_mx

        q_base, r_up = divmod(T, n)
        x_min = [q_base + 1] * r_up + [q_base] * (n - r_up)
        sd_mn = statistics.stdev(x_min)
        if sd_mn < min_sd:
            min_sd = sd_mn
    return ("ok", min_sd, max_sd)


def _validate_primer_candidate(raw_seq: str, rel: str, loc: str) -> dict[str, Any] | None:
    """Shared primer normalization & IUPAC validation (handles 5'/3' wrappers, en-dash/em-dash, line-wraps)."""
    s = re.sub(r"^\s*5['′]?\s*[-–—−]?\s*", "", raw_seq.strip())
    s = re.sub(r"\s*[-–—−]?\s*3['′]?\s*$", "", s)
    s = re.sub(r"[\s-]+", "", s).upper()
    if not (12 <= len(s) <= 80):
        return None
    # Skip obvious English prose / primer labels containing many spaces or lowercase words like 'GAPDH_forward_primer'
    if re.search(r"_(?:fwd|rev|for|back|forward|reverse|primer|f|r)\b", raw_seq, re.I):
        return None
    bad_chars = sorted(set(re.findall(r"[^ACGTURYSWKMBDHVN]", s)))
    if not bad_chars:
        return None
    # Guard against random non-nucleotide words: at least 55% of characters must look like ACGTU bases!
    base_frac = sum(1 for ch in s if ch in "ACGTU") / len(s)
    if base_frac < 0.55:
        return None
    return {
        "file": rel,
        "location": loc,
        "sequence": raw_seq.strip()[:64],
        "invalid_chars": bad_chars,
    }


def _scan_identifiers_and_reagents(
    text: str, rel: str, source_tag: str = ""
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Offline SOTA validators for GEO/NCT/SRA/RRID formats, primer IUPAC bases, and misidentified/problematic cell lines."""
    acc_errs: list[dict[str, Any]] = []
    primer_errs: list[dict[str, Any]] = []
    cell_hits: list[dict[str, Any]] = []

    loc = f"{rel} ({source_tag})" if source_tag else rel
    # Normalize Unicode hyphens for robust cell-line & primer matching
    norm_text = text.replace("–", "-").replace("—", "-").replace("−", "-")

    # 1. ASCII-aware Accession & RRID format checks (zero FP on GSEABase or GSE123456_series_matrix.txt.gz, catches NCT123 & Chinese-adjacent IDs!)
    for kind, rough, strict, hint in (
        ("GEO", r"(?<![A-Za-z0-9])GSE\d[A-Za-z0-9-]*(?![A-Za-z0-9])", r"^GSE\d{1,7}$", "GEO 登录号应为 GSE + 1~7 位纯数字"),
        ("ClinicalTrials", r"(?<![A-Za-z0-9])NCT[A-Za-z0-9-]+(?![A-Za-z0-9])", r"^NCT\d{8}$", "ClinicalTrials 注册号应为 NCT + 精确 8 位数字"),
        ("BioProject", r"(?<![A-Za-z0-9])PRJNA\d[A-Za-z0-9-]*(?![A-Za-z0-9])", r"^PRJNA\d{4,9}$", "BioProject 登录号应为 PRJNA + 纯数字"),
        ("SRA", r"(?<![A-Za-z0-9])SRR\d[A-Za-z0-9-]*(?![A-Za-z0-9])", r"^SRR\d{5,11}$", "SRA Run 登录号应为 SRR + 纯数字"),
    ):
        for m in re.finditer(rough, norm_text):
            tok = m.group(0).rstrip(".,;:)-")
            if not re.fullmatch(strict, tok):
                acc_errs.append({"file": rel, "location": loc, "kind": kind, "value": tok, "reason": hint})

    for m in re.finditer(r"RRID:\s*([A-Za-z]+[_:\-][A-Za-z0-9:_-]+)", norm_text):
        tok = m.group(1).rstrip(".,;:)")
        ok_rrid = True
        if tok.startswith(("AB_", "AB-", "AB:")):
            ok_rrid = bool(re.fullmatch(r"AB_\d{3,}", tok))
        elif tok.startswith(("CVCL_", "CVCL-", "CVCL:")):
            ok_rrid = bool(re.fullmatch(r"CVCL_[A-Z0-9]{4,5}", tok))
        elif tok.startswith(("SCR_", "SCR-", "SCR:")):
            ok_rrid = bool(re.fullmatch(r"SCR_\d{5,6}", tok))
        elif tok.startswith(("Addgene_", "Addgene-", "Addgene:")):
            ok_rrid = bool(re.fullmatch(r"Addgene_\d{4,7}", tok))
        if not ok_rrid:
            acc_errs.append(
                {
                    "file": rel,
                    "location": loc,
                    "kind": "RRID",
                    "value": f"RRID:{tok}",
                    "reason": "RRID 格式异常（例如分隔符错误、数字位混入字母 O 或位数错误）",
                }
            )

    # 2. Explicit 5'-...-3' nucleotide primer / oligo IUPAC check (handles line-wrapped PDF sequences!)
    for m in re.finditer(r"5['′]\s*-\s*([A-Za-z0-9\s]{12,80}?)\s*-\s*3['′]", norm_text):
        p_err = _validate_primer_candidate(m.group(0), rel, loc)
        if p_err is not None:
            primer_errs.append(p_err)

    # 3. Curated problematic / misidentified cell-line watchlist (case-insensitive & Unicode-hyphen normalized!)
    seen_cl: set[str] = set()
    for cl, note in _UNAMBIGUOUS_BAD_CELL_LINES.items():
        if cl in seen_cl:
            continue
        if re.search(r"(?<![A-Za-z0-9-])" + re.escape(cl) + r"(?![A-Za-z0-9-])", norm_text, re.I):
            seen_cl.add(cl)
            cell_hits.append({"file": rel, "location": loc, "cell_line": cl, "note": note})
    for cl, note in _CONTEXT_GATED_BAD_CELL_LINES.items():
        if cl in seen_cl:
            continue
        for cm in re.finditer(r"(?<!\d\s)(?<!\d)(?<![A-Za-z0-9-])" + re.escape(cl) + r"(?![A-Za-z0-9-])", norm_text):
            before = norm_text[max(0, cm.start() - 30) : cm.start()]
            after = norm_text[cm.end() : min(len(norm_text), cm.end() + 30)]
            if re.search(r"\d\s*$", before):
                continue
            if re.search(r"^\s*(?:cells?|cell\s*lines?|细胞)", after, re.I) or re.search(
                r"(?:cell\s*lines?|cells?|细胞系)[\s:：,，(（]{1,8}$", before, re.I
            ):
                seen_cl.add(cl)
                cell_hits.append({"file": rel, "location": loc, "cell_line": cl, "note": note})
                break

    return acc_errs, primer_errs, cell_hits


def _extract_docx_all_text(doc: Any) -> tuple[list[str], list[tuple[str, str]]]:
    """Extract BOTH body paragraphs AND structured Word table rows (joining split cells with ', ' and pairing column headers!)."""
    para_texts = [p.text for p in doc.paragraphs if p.text.strip()]
    table_entries: list[tuple[str, str]] = []

    def _walk_tables(tables: Any, prefix: str = "") -> None:
        for t_i, tbl in enumerate(tables, 1):
            t_lbl = f"{prefix}Table {t_i}" if not prefix else f"{prefix}.T{t_i}"
            seen_tcs: set[Any] = set()
            header_cells: list[str] = []
            for r_i, row in enumerate(tbl.rows, 1):
                row_vals: list[str] = []
                row_raw_cols: list[tuple[int, str]] = []
                for c_i, cell in enumerate(row.cells, 1):
                    tc_el = cell._tc
                    if tc_el in seen_tcs:
                        continue
                    seen_tcs.add(tc_el)
                    c_txt = " ".join(p.text.strip() for p in cell.paragraphs if p.text.strip())
                    if c_txt:
                        row_vals.append(c_txt)
                        row_raw_cols.append((c_i - 1, c_txt))
                    if cell.tables:
                        _walk_tables(cell.tables, f"{t_lbl} R{r_i}C{c_i}")
                if r_i == 1:
                    header_cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                if row_vals:
                    # Join with ', ' so split stat cells like [t(18)=2.10] [P=0.004] become 't(18)=2.10, P=0.004'!
                    joined = ", ".join(row_vals)
                    if r_i > 1 and header_cells:
                        # Attach column header context when table header names integer/Likert scale or n column!
                        hdr_ctx = " ".join(h for h in header_cells if h)
                        extra_pairs: list[str] = []
                        for col_idx, val_s in row_raw_cols:
                            h_nm = header_cells[col_idx] if col_idx < len(header_cells) else ""
                            if h_nm and re.fullmatch(r"n|sample\s*size", h_nm, re.I) and re.fullmatch(r"\d+", val_s):
                                extra_pairs.append(f"n = {val_s}")
                        if re.search(r"(?:integer|likert|scale|整数|评分)", hdr_ctx, re.I):
                            joined = f"{hdr_ctx}: {joined}"
                        if extra_pairs:
                            joined = f"{joined} ({', '.join(extra_pairs)})"
                    table_entries.append((f"{t_lbl} R{r_i}", joined))

    _walk_tables(doc.tables)
    return para_texts, table_entries


def _extract_manuscript_logrank_claims(text: str, rel: str) -> list[dict[str, Any]]:
    """Extract manuscript-reported log-rank P values paired with their LOCAL clause Figure reference and decimal precision."""
    claims: list[dict[str, Any]] = []
    lr_re = re.compile(
        r"log[\s-]*rank[^\n。！？]{0,45}?\bP(?:\s*value)?\s*(=|<|>|≤|≥)\s*(\d*\.?\d+(?:[eE][-−–+]?\d+|\s*[×xX]\s*10(?:\^?[-−–+]?\d+|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))?)",
        re.I,
    )
    fig_re = re.compile(
        r"(?:Extended\s+Data\s+|Supplementary\s+)?Fig(?:ure)?\.?\s*S?\d+[a-z]?",
        re.I,
    )
    # Split on Chinese terminators, newlines, AND English sentence boundaries (preserving 'Fig. 1b'!)
    for sent in re.split(r"(?:(?<!Fig)(?<!Eq)(?<!vs)(?<!No)(?<!Dr)\.\s+|[。！？\n]+)", text):
        if not re.search(r"log[\s-]*rank", sent, re.I):
            continue
        for m in lr_re.finditer(sent):
            op, p_raw = m.group(1), m.group(2)
            p_val, p_dec = _parse_stat_p_token(p_raw)
            if p_val is None or not (0.0 <= p_val <= 1.0):
                continue
            # Prefer nearest figure reference BEFORE this log-rank match inside the same sentence (else nearest in sentence)
            before_figs = fig_re.findall(sent[: m.start()])
            figs = before_figs if before_figs else fig_re.findall(sent)
            fk_panel = _extract_fig_key(figs[-1], keep_panel=True) if figs else "UNGROUPED"
            fk_base = _extract_fig_key(figs[-1], keep_panel=False) if figs else "UNGROUPED"
            claims.append(
                {
                    "file": rel,
                    "figure_key": fk_panel,
                    "figure_base": fk_base,
                    "op": op,
                    "reported_p": p_val,
                    "reported_p_dec": p_dec,
                    "snippet": sent.strip()[:180],
                }
            )
    return claims


def _parse_stat_p_token(p_raw: str) -> tuple[float | None, int]:
    """Parse standard or Unicode scientific P-value string (e.g. '0.012', '1.2 × 10⁻⁵', '3.4e-4')."""
    s = p_raw.strip().translate(_SUPERSCRIPT_TRANS).replace("−", "-").replace("–", "-")
    m_sci = re.match(r"^(\d+(?:\.\d+)?)\s*[×xX*]\s*10\^?\s*([+-]?\d+)$", s)
    if m_sci:
        try:
            return float(m_sci.group(1)) * (10.0 ** int(m_sci.group(2))), 6
        except ValueError:
            return None, 4
    try:
        val = float(s)
        dec = len(s.split(".")[1]) if "." in s and "e" not in s.lower() else 6
        return val, dec
    except ValueError:
        return None, 4


def _scan_statcheck_grim_grimmer_sprite(
    text: str, rel: str, source_tag: str = ""
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """SOTA deterministic text detectors: StatCheck (t/F/chi2/r) + strict integer-only GRIM, GRIMMER, and SPRITE."""
    stat_issues: list[dict[str, Any]] = []
    grim_issues: list[dict[str, Any]] = []
    grimmer_issues: list[dict[str, Any]] = []
    sprite_issues: list[dict[str, Any]] = []
    loc_tag = f"{rel} ({source_tag})" if source_tag else rel

    try:
        from scipy import stats as sp_stats
    except ImportError:
        sp_stats = None

    p_clause = (
        r"[,;]\s*(?:(?:two|one)[\s-]*tailed\s+)?(?:p[\s-]*value|p)\s*(=|<|>|≤|≥|<=|>=)\s*"
        r"(\d+(?:\.\d+)?\s*[×xX*]\s*10(?:\^?\s*[-−–+]?\d+|[⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹]+)|0?\.\d+(?:[eE][-−–+]?\d+)?)"
    )

    def _eval_p_consistency(op: str, p_rep: float, p_lo: float, p_hi: float, p_tol: float) -> bool:
        if op == "=":
            return (p_lo - p_tol) <= p_rep <= (p_hi + p_tol)
        if op in ("<", "≤", "<="):
            return p_lo <= p_rep + p_tol
        return p_hi >= p_rep - p_tol

    if sp_stats is not None:
        # 1. t-test: t(df)=val, t = val, df = N, or t22 = val (handles Unicode minus −/– and × 10⁻⁵!)
        t_patterns = [
            re.compile(r"\bt\s*\(\s*(\d+(?:\.\d+)?)\s*\)\s*=\s*([+-−–]?\d+(?:\.\d+)?)\s*" + p_clause, re.I),
            re.compile(r"\bt\s*=\s*([+-−–]?\d+(?:\.\d+)?)\s*[,;]\s*df\s*=\s*(\d+(?:\.\d+)?)\s*" + p_clause, re.I),
            re.compile(r"\bt(\d+)\s*=\s*([+-−–]?\d+(?:\.\d+)?)\s*" + p_clause, re.I),
        ]
        seen_spans: set[tuple[int, int]] = set()
        for idx_p, pat in enumerate(t_patterns):
            for m in pat.finditer(text):
                if (m.start(), m.end()) in seen_spans:
                    continue
                seen_spans.add((m.start(), m.end()))
                if idx_p == 1:
                    t_str, df_str, op, p_raw = m.group(1), m.group(2), m.group(3), m.group(4)
                else:
                    df_str, t_str, op, p_raw = m.group(1), m.group(2), m.group(3), m.group(4)
                df_val = float(df_str)
                t_norm = t_str.replace("−", "-").replace("–", "-")
                p_rep, p_dec = _parse_stat_p_token(p_raw)
                if df_val <= 0 or p_rep is None or not (0.0 <= p_rep <= 1.0):
                    continue
                t_val = abs(float(t_norm))
                t_dec = len(t_norm.split(".")[1]) if "." in t_norm else 0
                h = 0.5 * (10.0 ** -t_dec)
                p_lo = float(2.0 * sp_stats.t.sf(t_val + h, df_val))
                p_hi = float(2.0 * sp_stats.t.sf(max(0.0, t_val - h), df_val))
                p_mid = float(2.0 * sp_stats.t.sf(t_val, df_val))
                p_tol = 0.5 * (10.0 ** -min(p_dec, 6)) + 1e-6
                if not _eval_p_consistency(op, p_rep, p_lo, p_hi, p_tol):
                    one_tail_ok = (op == "=" and (p_lo / 2.0 - p_tol) <= p_rep <= (p_hi / 2.0 + p_tol))
                    stat_issues.append(
                        {
                            "file": rel,
                            "test": "t-test",
                            "snippet": m.group(0),
                            "reported_p": p_rep,
                            "recomputed_two_tailed_p": round(p_mid, 6),
                            "one_tailed_match": one_tail_ok,
                        }
                    )

        # 2. F(df1, df2) = val, P op p_rep
        f_re = re.compile(r"\bF\s*\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\)\s*=\s*(\d+(?:\.\d+)?)\s*" + p_clause, re.I)
        for m in f_re.finditer(text):
            df1, df2 = float(m.group(1)), float(m.group(2))
            f_str, op, p_raw = m.group(3), m.group(4), m.group(5)
            p_rep, p_dec = _parse_stat_p_token(p_raw)
            if df1 <= 0 or df2 <= 0 or p_rep is None or not (0.0 <= p_rep <= 1.0):
                continue
            f_val = float(f_str)
            f_dec = len(f_str.split(".")[1]) if "." in f_str else 0
            h = 0.5 * (10.0 ** -f_dec)
            p_lo = float(sp_stats.f.sf(f_val + h, df1, df2))
            p_hi = float(sp_stats.f.sf(max(0.0, f_val - h), df1, df2))
            p_mid = float(sp_stats.f.sf(f_val, df1, df2))
            p_tol = 0.5 * (10.0 ** -min(p_dec, 6)) + 1e-6
            if not _eval_p_consistency(op, p_rep, p_lo, p_hi, p_tol):
                stat_issues.append(
                    {
                        "file": rel,
                        "test": "F-test",
                        "snippet": m.group(0),
                        "reported_p": p_rep,
                        "recomputed_p": round(p_mid, 6),
                    }
                )

        # 3. chi2(df) / χ2(df) = val, P op p_rep
        chi_re = re.compile(r"(?:χ2|χ²|chi[\s-]*2|chi[\s-]*square)\s*\(\s*(\d+(?:\.\d+)?)\s*(?:,\s*n\s*=\s*\d+)?\s*\)\s*=\s*(\d+(?:\.\d+)?)\s*" + p_clause, re.I)
        for m in chi_re.finditer(text):
            df_c, c_str, op, p_raw = float(m.group(1)), m.group(2), m.group(3), m.group(4)
            p_rep, p_dec = _parse_stat_p_token(p_raw)
            if df_c <= 0 or p_rep is None or not (0.0 <= p_rep <= 1.0):
                continue
            c_val = float(c_str)
            c_dec = len(c_str.split(".")[1]) if "." in c_str else 0
            h = 0.5 * (10.0 ** -c_dec)
            p_lo = float(sp_stats.chi2.sf(c_val + h, df_c))
            p_hi = float(sp_stats.chi2.sf(max(0.0, c_val - h), df_c))
            p_mid = float(sp_stats.chi2.sf(c_val, df_c))
            p_tol = 0.5 * (10.0 ** -min(p_dec, 6)) + 1e-6
            if not _eval_p_consistency(op, p_rep, p_lo, p_hi, p_tol):
                stat_issues.append(
                    {
                        "file": rel,
                        "test": "chi2-test",
                        "snippet": m.group(0),
                        "reported_p": p_rep,
                        "recomputed_p": round(p_mid, 6),
                    }
                )

        # 4. Pearson r(df) = val, P op p_rep
        r_re = re.compile(r"\br\s*\(\s*(\d+)\s*\)\s*=\s*([+-−–]?0?\.\d+)\s*" + p_clause, re.I)
        for m in r_re.finditer(text):
            df_r, r_str, op, p_raw = float(m.group(1)), m.group(2).replace("−", "-").replace("–", "-"), m.group(3), m.group(4)
            p_rep, p_dec = _parse_stat_p_token(p_raw)
            r_val = abs(float(r_str))
            if df_r <= 0 or p_rep is None or not (0.0 <= p_rep <= 1.0) or r_val >= 1.0:
                continue
            r_dec = len(r_str.split(".")[1]) if "." in r_str else 2
            h = 0.5 * (10.0 ** -r_dec)
            r_hi = min(0.999999, r_val + h)
            r_lo = max(0.0, r_val - h)
            t_hi = r_hi * math.sqrt(df_r / max(1e-12, 1.0 - r_hi * r_hi))
            t_lo = r_lo * math.sqrt(df_r / max(1e-12, 1.0 - r_lo * r_lo))
            t_mid = r_val * math.sqrt(df_r / max(1e-12, 1.0 - r_val * r_val))
            p_lo = float(2.0 * sp_stats.t.sf(t_hi, df_r))
            p_hi = float(2.0 * sp_stats.t.sf(t_lo, df_r))
            p_mid = float(2.0 * sp_stats.t.sf(t_mid, df_r))
            p_tol = 0.5 * (10.0 ** -min(p_dec, 6)) + 1e-6
            if not _eval_p_consistency(op, p_rep, p_lo, p_hi, p_tol):
                stat_issues.append(
                    {
                        "file": rel,
                        "test": "r-test",
                        "snippet": m.group(0),
                        "reported_p": p_rep,
                        "recomputed_two_tailed_p": round(p_mid, 6),
                    }
                )

    # 5. GRIM test STRICTLY scoped to explicit integer/Likert/count scales (never matches 'non-integer'! Fixes P1-10 & Round-2 P2)
    grim_ctx_re = re.compile(
        r"(?:(?<!non-)(?<!non\s)\binteger\b|(?<!非)整数|\blikert\b|point[\s-]*scale|\b0\s*[-–—]\s*(?:5|10|20|100)\s*scale|\b1\s*[-–—]\s*(?:5|7|10)\s*scale|评分为整数|离散评分|整数评分|计数|次数|clinical\s+score[^.\n]{0,60}(?:(?<!non-)integer|scale|0-10|0-5))",
        re.I,
    )
    grim_exclude_re = re.compile(
        r"(?:non[\s-]*integer|risk\s+score|polygenic|\bprs\b|gsva|enrichment\s+score|module\s+score|z[\s-]*score|composite\s+score|average\s+of\s+\d+\s+items|tumor\s+grade|ng/ml|mg/dl|ug/ml|μg/ml|pg/ml|mm3|mm³|u/l|mmol/l)",
        re.I,
    )
    grim_num_re = re.compile(
        r"(?:mean|均值|平均值)[^\n.;。；]{0,30}?(\d+\.\d{2})(?!\d)[^\n.;。；]{0,50}?\bn\s*=\s*(\d+)\b"
        r"|\bn\s*=\s*(\d+)\b[^\n.;。；]{0,50}?(?:mean|均值|平均值)[^\n.;。；]{0,20}?(\d+\.\d{2})(?!\d)"
        r"|(\d+\.\d{2})(?!\d)\s*±\s*\d+(?:\.\d+)?[^\n.;。；]{0,50}?\bn\s*=\s*(\d+)\b"
        r"|\bn\s*=\s*(\d+)\b[^\n.;。；]{0,50}?(\d+\.\d{2})(?!\d)\s*±\s*\d+(?:\.\d+)?",
        re.I,
    )
    for sent in re.split(r"(?:(?<!Fig)(?<!Eq)(?<!vs)(?<!No)(?<!Dr)\.\s+|[。！？\n]+)", text):
        if not grim_ctx_re.search(sent) or grim_exclude_re.search(sent):
            continue
        for gm in grim_num_re.finditer(sent):
            m_str = gm.group(1) or gm.group(4) or gm.group(5) or gm.group(8)
            n_str = gm.group(2) or gm.group(3) or gm.group(6) or gm.group(7)
            if not m_str or not n_str:
                continue
            mean_val = float(m_str)
            n_val = int(n_str)
            if not (2 <= n_val < 100):
                continue
            # Check if any integer k satisfies round(k / n, 2) == mean_val (with rounding boundary ±0.005)
            k_lo = math.ceil((mean_val - 0.0050001) * n_val)
            k_hi = math.floor((mean_val + 0.0050001) * n_val)
            if k_lo > k_hi:
                grim_issues.append(
                    {
                        "file": rel,
                        "location": loc_tag,
                        "reported_mean": mean_val,
                        "n": n_val,
                        "nearest_possible": [round(math.floor(mean_val * n_val) / n_val, 3), round(math.ceil(mean_val * n_val) / n_val, 3)],
                        "snippet": sent.strip()[:160],
                    }
                )

        # 6. GRIMMER & SPRITE strictly scoped to explicit integer/Likert scales (full decimal precision, never truncates 4-dec SD!)
        if not re.search(r"\b(?:sem|s\.?e\.?m\.?|standard\s+error)\b|标准误", sent, re.I):
            msd_re = re.compile(
                r"(\d+\.\d+)(?!\d)\s*(?:±|\+/-)\s*(\d+\.\d+)(?!\d)[^\n.;。；]{0,50}?\bn\s*=\s*(\d+)\b"
                r"|\bn\s*=\s*(\d+)\b[^\n.;。；]{0,50}?(\d+\.\d+)(?!\d)\s*(?:±|\+/-)\s*(\d+\.\d+)(?!\d)",
                re.I,
            )
            scale_m = re.search(r"\b(\d+)\s*[-–—]\s*(\d+)\s*(?:point\s*)?(?:likert\s*)?scale\b", sent, re.I)
            for mm in msd_re.finditer(sent):
                m_s = mm.group(1) or mm.group(5)
                sd_s = mm.group(2) or mm.group(6)
                n_s = mm.group(3) or mm.group(4)
                if not (m_s and sd_s and n_s):
                    continue
                m_v, sd_v, n_v = float(m_s), float(sd_s), int(n_s)
                dm = len(m_s.split(".")[1])
                ds = len(sd_s.split(".")[1])
                if not (2 <= n_v <= 100):
                    continue
                sprite_flagged = False
                if scale_m:
                    s_lo, s_hi = int(scale_m.group(1)), int(scale_m.group(2))
                    if s_hi > s_lo and (s_hi - s_lo) <= 100:
                        bnds = _sprite_sd_bounds(m_v, n_v, s_lo, s_hi, dm=dm)
                        if bnds is not None:
                            status_sp, b_lo, b_hi = bnds
                            if status_sp == "out_of_scale":
                                sprite_flagged = True
                                sprite_issues.append(
                                    {
                                        "file": rel,
                                        "location": loc_tag,
                                        "kind": "mean_out_of_scale",
                                        "reported_mean": m_v,
                                        "reported_sd": sd_v,
                                        "n": n_v,
                                        "scale": f"{s_lo}-{s_hi}",
                                        "min_possible_sd": 0.0,
                                        "max_possible_sd": 0.0,
                                        "snippet": sent.strip()[:160],
                                    }
                                )
                            elif status_sp == "ok":
                                es = 0.5 * (10.0 ** -ds) + 1e-4
                                if sd_v > b_hi + es or sd_v < b_lo - es:
                                    sprite_flagged = True
                                    sprite_issues.append(
                                        {
                                            "file": rel,
                                            "location": loc_tag,
                                            "kind": "sd_out_of_bounds",
                                            "reported_mean": m_v,
                                            "reported_sd": sd_v,
                                            "n": n_v,
                                            "scale": f"{s_lo}-{s_hi}",
                                            "min_possible_sd": round(b_lo, 3),
                                            "max_possible_sd": round(b_hi, 3),
                                            "snippet": sent.strip()[:160],
                                        }
                                    )
                if not sprite_flagged and dm >= 2 and ds >= 2 and not _grimmer_possible(m_v, sd_v, n_v, dm=dm, ds=ds):
                    grimmer_issues.append(
                        {
                            "file": rel,
                            "location": loc_tag,
                            "reported_mean": m_v,
                            "reported_sd": sd_v,
                            "n": n_v,
                            "snippet": sent.strip()[:160],
                        }
                    )

    if source_tag:
        for st in stat_issues:
            st["location"] = loc_tag
    return stat_issues, grim_issues, grimmer_issues, sprite_issues


def _scan_statcheck_and_grim(text: str, rel: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Backward-compatible wrapper returning (statcheck_issues, grim_issues)."""
    st, gr, _, _ = _scan_statcheck_grim_grimmer_sprite(text, rel)
    return st, gr


def _scan_documents(entries: list[dict[str, Any]]) -> dict[str, Any]:
    docs_summary = []
    urls_found: list[dict[str, Any]] = []
    ole_limitations: list[dict[str, Any]] = []
    ligature_issues: list[dict[str, Any]] = []
    statcheck_inconsistencies: list[dict[str, Any]] = []
    grim_inconsistencies: list[dict[str, Any]] = []
    grimmer_inconsistencies: list[dict[str, Any]] = []
    sprite_inconsistencies: list[dict[str, Any]] = []
    accession_format_errors: list[dict[str, Any]] = []
    primer_iupac_errors: list[dict[str, Any]] = []
    cell_line_watchlist_hits: list[dict[str, Any]] = []
    logrank_claims: list[dict[str, Any]] = []
    read_errors: list[str] = []

    url_re = re.compile(r"https?://[^\s<>\"'\)\]]+")
    n_re = re.compile(r"\bn\s*=\s*\d+(?:\s*[-–—]\s*\d+)?", re.I)

    for ent in entries:
        fp = Path(ent["abs_path"])
        rel = ent["rel_path"]
        ext = ent["ext"]
        if ext == ".pdf":
            try:
                import fitz
            except ImportError:
                read_errors.append("pymupdf (fitz) not installed")
                continue
            try:
                doc = fitz.open(fp)
                pages = len(doc)
                total_chars = 0
                image_count = 0
                n_mentions = []
                pdf_texts: list[str] = []
                for pno in range(pages):
                    page = doc[pno]
                    txt = page.get_text("text") or ""
                    pdf_texts.append(txt)
                    total_chars += len(txt)
                    image_count += len(page.get_images())
                    for m in url_re.findall(txt):
                        urls_found.append({"file": rel, "page": pno + 1, "url": m})
                    if len(n_mentions) < 40:
                        for nm in n_re.findall(txt):
                            n_mentions.append({"page": pno + 1, "match": nm})
                    if re.search(r"\b(in ammatory|e ects|di erences|speci c|signi cant)\b", txt):
                        ligature_issues.append({"file": rel, "page": pno + 1})
                doc.close()
                for p_idx, p_txt in enumerate(pdf_texts, 1):
                    p_tag = f"p.{p_idx}"
                    st_i, gr_i, gmr_i, spr_i = _scan_statcheck_grim_grimmer_sprite(p_txt, rel, source_tag=p_tag)
                    statcheck_inconsistencies.extend(st_i)
                    grim_inconsistencies.extend(gr_i)
                    grimmer_inconsistencies.extend(gmr_i)
                    sprite_inconsistencies.extend(spr_i)
                    ac_e, pr_e, cl_h = _scan_identifiers_and_reagents(p_txt, rel, source_tag=p_tag)
                    accession_format_errors.extend(ac_e)
                    primer_iupac_errors.extend(pr_e)
                    cell_line_watchlist_hits.extend(cl_h)
                    logrank_claims.extend(_extract_manuscript_logrank_claims(p_txt, rel))
                docs_summary.append(
                    {
                        "file": rel,
                        "category": ent["category"],
                        "type": "pdf",
                        "pages": pages,
                        "text_chars": total_chars,
                        "embedded_images": image_count,
                        "is_image_only": total_chars < 100 and image_count > 0,
                        "n_mentions_sample": n_mentions[:15],
                        "status": "complete",
                    }
                )
            except Exception as exc:
                read_errors.append(f"pdf read failed ({rel}): {exc}")

        elif ext == ".docx":
            try:
                import docx as py_docx
            except ImportError:
                read_errors.append("python-docx not installed")
                continue
            try:
                d = py_docx.Document(fp)
                para_texts, table_entries = _extract_docx_all_text(d)
                full_para_text = "\n".join(para_texts)
                full_table_text = "\n".join(txt for _, txt in table_entries)
                full_text = full_para_text + ("\n" + full_table_text if full_table_text else "")
                for m in url_re.findall(full_text):
                    urls_found.append({"file": rel, "page": None, "url": m})
                # Scan BOTH paragraphs AND Word tables with precise table row/cell provenance! (fixes P1 #4)
                st_i, gr_i, gmr_i, spr_i = _scan_statcheck_grim_grimmer_sprite(full_para_text, rel)
                statcheck_inconsistencies.extend(st_i)
                grim_inconsistencies.extend(gr_i)
                grimmer_inconsistencies.extend(gmr_i)
                sprite_inconsistencies.extend(spr_i)
                ac_e, pr_e, cl_h = _scan_identifiers_and_reagents(full_para_text, rel)
                accession_format_errors.extend(ac_e)
                primer_iupac_errors.extend(pr_e)
                cell_line_watchlist_hits.extend(cl_h)
                logrank_claims.extend(_extract_manuscript_logrank_claims(full_para_text, rel))
                for t_loc, t_txt in table_entries:
                    tst_i, tgr_i, tgmr_i, tspr_i = _scan_statcheck_grim_grimmer_sprite(t_txt, rel, source_tag=t_loc)
                    statcheck_inconsistencies.extend(tst_i)
                    grim_inconsistencies.extend(tgr_i)
                    grimmer_inconsistencies.extend(tgmr_i)
                    sprite_inconsistencies.extend(tspr_i)
                    tac_e, tpr_e, tcl_h = _scan_identifiers_and_reagents(t_txt, rel, source_tag=t_loc)
                    accession_format_errors.extend(tac_e)
                    primer_iupac_errors.extend(tpr_e)
                    cell_line_watchlist_hits.extend(tcl_h)
                    logrank_claims.extend(_extract_manuscript_logrank_claims(t_txt, rel))
                docs_summary.append(
                    {
                        "file": rel,
                        "category": ent["category"],
                        "type": "docx",
                        "paragraphs": len(para_texts),
                        "tables": len(d.tables),
                        "text_chars": len(full_text),
                        "n_mentions_sample": [{"match": m} for m in n_re.findall(full_text)[:15]],
                        "status": "complete",
                    }
                )
            except Exception as exc:
                read_errors.append(f"docx read failed ({rel}): {exc}")

        elif ext == ".pptx":
            try:
                with zipfile.ZipFile(fp, "r") as zf:
                    names = zf.namelist()
                    ole_files = [n for n in names if "embeddings/" in n]
                    slides = [n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)]
                    if ole_files:
                        ole_limitations.append(
                            {
                                "file": rel,
                                "ole_count": len(ole_files),
                                "note": "PPTX 含嵌入 OLE 对象（如 Prism），无法直接解包底层绘图数值，需标注为无法从 OLE 提取并通过渲染图/Source Data 核查。",
                            }
                        )
                    docs_summary.append(
                        {
                            "file": rel,
                            "category": ent["category"],
                            "type": "pptx",
                            "slides": len(slides),
                            "ole_objects": len(ole_files),
                            "status": "complete",
                        }
                    )
            except Exception as exc:
                read_errors.append(f"pptx read failed ({rel}): {exc}")

    seen_urls = set()
    clean_urls = []
    for u in urls_found:
        key = (u["file"], u["url"])
        if key in seen_urls:
            continue
        seen_urls.add(key)
        suspect_fmt = bool(re.search(r"\.git$|%20|\s", u["url"]))
        clean_urls.append({**u, "suspect_format": suspect_fmt})

    return {
        "document_count": len(docs_summary),
        "documents": docs_summary,
        "urls": clean_urls[:40],
        "ole_limitations": ole_limitations,
        "ligature_issues": ligature_issues[:20],
        "statcheck_inconsistencies_total": len(statcheck_inconsistencies),
        "statcheck_inconsistencies": statcheck_inconsistencies[:30],
        "grim_inconsistencies_total": len(grim_inconsistencies),
        "grim_inconsistencies": grim_inconsistencies[:20],
        "grimmer_inconsistencies_total": len(grimmer_inconsistencies),
        "grimmer_inconsistencies": grimmer_inconsistencies[:20],
        "sprite_inconsistencies_total": len(sprite_inconsistencies),
        "sprite_inconsistencies": sprite_inconsistencies[:20],
        "accession_format_errors_total": len(accession_format_errors),
        "accession_format_errors": accession_format_errors[:30],
        "primer_iupac_errors_total": len(primer_iupac_errors),
        "primer_iupac_errors": primer_iupac_errors[:30],
        "cell_line_watchlist_hits_total": len(cell_line_watchlist_hits),
        "cell_line_watchlist_hits": cell_line_watchlist_hits[:30],
        "logrank_claims": logrank_claims,
        "read_errors": read_errors,
    }


def _scan_code_files(entries: list[dict[str, Any]]) -> dict[str, Any]:
    code_entries = [e for e in entries if e["category"] == "code"]
    files_info = []
    keyword_hits: dict[str, list[str]] = {k: [] for k in CODE_METHOD_KEYWORDS}
    overwrite_suspects: list[dict[str, Any]] = []
    prefilter_before_fdr: list[dict[str, Any]] = []
    syntax_errors: list[dict[str, Any]] = []
    read_errors: list[str] = []
    hardcoded_paths: list[dict[str, Any]] = []

    rscript = shutil.which("Rscript")

    for ent in code_entries:
        fp = Path(ent["abs_path"])
        rel = ent["rel_path"]
        ext = ent["ext"]
        src_enc = "utf-8"
        ipynb_cells: list[str] = []
        try:
            if ext == ".ipynb":
                nb = json.loads(fp.read_text(encoding="utf-8"))
                src_lines = []
                for cell in nb.get("cells", []):
                    if cell.get("cell_type") == "code":
                        src = cell.get("source", [])
                        c_lines = src if isinstance(src, list) else str(src).splitlines()
                        ipynb_cells.append("\n".join(l.rstrip("\n") for l in c_lines))
                        src_lines.extend(c_lines)
                text = "\n".join(l.rstrip("\n") for l in src_lines)
            else:
                text, src_enc, _ = _read_text_with_encoding(fp)
        except Exception as exc:
            # Unreadable/corrupt notebook or file -> read_errors (coverage_incomplete=True!)
            read_errors.append(f"code file unreadable ({rel}): {exc}")
            syntax_errors.append({"file": rel, "line": None, "error": f"unreadable/corrupt: {exc}"})
            continue

        # Check Python cell syntax inside valid .ipynb notebooks (fixes P2)
        if ext == ".ipynb":
            for c_idx, c_src in enumerate(ipynb_cells, 1):
                cleaned_cell = "\n".join("" if l.lstrip().startswith(("%", "!")) else l for l in c_src.splitlines())
                if not cleaned_cell.strip():
                    continue
                try:
                    ast.parse(cleaned_cell, filename=f"{rel}#cell{c_idx}")
                except (SyntaxError, ValueError) as exc:
                    syntax_errors.append({"file": f"{rel}#cell{c_idx}", "line": getattr(exc, "lineno", None), "error": str(exc)})

        lines = text.splitlines()
        for kw in CODE_METHOD_KEYWORDS:
            if kw in text:
                keyword_hits[kw].append(rel)

        # Hardcoded local path scan
        for idx, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if re.search(r"(/mnt/|/Users/|/home/|C:\\|D:\\|F:\\)", stripped):
                if len(hardcoded_paths) < 30:
                    hardcoded_paths.append({"file": rel, "line": idx, "snippet": stripped[:140]})

        # Python AST-based syntax & real assignment overwrite detection (zero kwargs false positives!)
        if ext == ".py":
            try:
                tree = ast.parse(text, filename=rel)
                recent_py: dict[str, tuple[int, str]] = {}
                for node in tree.body:
                    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                        var = node.targets[0].id
                        ln = node.lineno
                        rhs_src = lines[ln - 1].split("=", 1)[1].strip() if ln - 1 < len(lines) and "=" in lines[ln - 1] else ""
                        if var in recent_py:
                            prev_ln, prev_rhs = recent_py[var]
                            if ln - prev_ln <= 20 and var not in rhs_src:
                                overwrite_suspects.append(
                                    {
                                        "file": rel,
                                        "variable": var,
                                        "first_line": prev_ln,
                                        "overwrite_line": ln,
                                        "first_rhs": prev_rhs[:80],
                                        "overwrite_rhs": rhs_src[:80],
                                    }
                                )
                        recent_py[var] = (ln, rhs_src)
            except (SyntaxError, ValueError) as exc:
                syntax_errors.append({"file": rel, "line": getattr(exc, "lineno", None), "error": str(exc)})
        else:
            # R / Shell / ipynb assignment overwrite detection (20-line window catches spaced overwrites; skips inside parens)
            assign_re = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(?:<-|=)\s*([^,\n]+)$")
            recent_assigns: dict[str, tuple[int, str]] = {}
            paren_depth = 0
            for idx, line in enumerate(lines, 1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if paren_depth == 0:
                    m = assign_re.match(line)
                    if m and not stripped.endswith(","):
                        var, rhs = m.group(1), m.group(2).strip()
                        if var in recent_assigns:
                            prev_line, prev_rhs = recent_assigns[var]
                            if idx - prev_line <= 20 and var not in rhs and not rhs.startswith(var):
                                overwrite_suspects.append(
                                    {
                                        "file": rel,
                                        "variable": var,
                                        "first_line": prev_line,
                                        "overwrite_line": idx,
                                        "first_rhs": prev_rhs[:80],
                                        "overwrite_rhs": rhs[:80],
                                    }
                                )
                        recent_assigns[var] = (idx, rhs)
                paren_depth = max(0, paren_depth + line.count("(") - line.count(")"))

        # V2.5 SOTA: Detect filtering raw P < 0.05 BEFORE FDR / p.adjust in BOTH R and Python!
        # Ignores comments, ignores padj/fdr/qval/percent.mt, supports multi-line filter() and >15-line separation (fixes P2).
        code_no_comments = [re.sub(r"#.*$", "", ln) for ln in lines]
        raw_p_cmp_re = re.compile(
            r"(?<![A-Za-z0-9_])(?:[A-Za-z_][A-Za-z0-9_]*[\$.])?(?:p|pval|p_val|p\.val|p\.value|pvalue|raw_p)\s*<=?\s*0?\.\d+",
            re.I,
        )
        non_raw_p_cmp_re = re.compile(
            r"(?:padj|p_adj|p\.adj|adj\.p|fdr|qval|q_val|q\.val|percent\.[A-Za-z0-9_]*)\s*<=?\s*0?\.\d+",
            re.I,
        )
        if ext in (".r", ".rmd", ".py", ".ipynb"):
            filter_lines: list[int] = []
            in_filter_call = False
            f_depth = 0
            f_start = 0
            for i, cln in enumerate(code_no_comments, 1):
                if not cln.strip():
                    continue
                is_f_hdr = bool(re.search(r"(?:\b(?:filter|subset|query)\b|\[)", cln, re.I))
                if is_f_hdr and raw_p_cmp_re.search(cln) and not non_raw_p_cmp_re.search(cln):
                    filter_lines.append(i)
                elif re.search(r"\b(?:filter|subset)\s*\(", cln, re.I):
                    in_filter_call = True
                    f_start = i
                    f_depth = cln.count("(") - cln.count(")")
                    if f_depth <= 0:
                        in_filter_call = False
                elif in_filter_call:
                    if raw_p_cmp_re.search(cln) and not non_raw_p_cmp_re.search(cln):
                        filter_lines.append(f_start)
                    f_depth += cln.count("(") - cln.count(")")
                    if f_depth <= 0:
                        in_filter_call = False

            padj_re = re.compile(r"\bp\.adjust\s*\(|\b(?:multipletests|fdrcorrection|false_discovery_control)\s*\(", re.I)
            padj_lines = [i for i, cln in enumerate(code_no_comments, 1) if padj_re.search(cln)]
            for pl in padj_lines:
                prior_f = [fl for fl in filter_lines if 0 <= pl - fl <= 40]
                if prior_f:
                    prefilter_before_fdr.append(
                        {
                            "file": rel,
                            "filter_line": prior_f[-1],
                            "padj_line": pl,
                            "filter_snippet": lines[prior_f[-1] - 1].strip()[:120],
                            "padj_snippet": lines[pl - 1].strip()[:120],
                        }
                    )

        if ext == ".r":
            if rscript:
                tmp_r_utf8: Path | None = None
                parse_target = fp
                try:
                    # Convert non-UTF-8 (e.g. GB18030 Chinese comments) to temp UTF-8 before Rscript parse() (fixes P2!)
                    if src_enc.lower() not in ("utf-8", "utf-8-sig"):
                        import tempfile as _tf

                        with _tf.NamedTemporaryFile("w", suffix=".R", encoding="utf-8", delete=False) as tfh:
                            tfh.write(text)
                            tmp_r_utf8 = Path(tfh.name)
                        parse_target = tmp_r_utf8
                    proc = subprocess.run(
                        [rscript, "-e", f"parse(file={json.dumps(str(parse_target))}, encoding='UTF-8')"],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if proc.returncode != 0:
                        syntax_errors.append({"file": rel, "error": (proc.stderr or proc.stdout).strip()[:300]})
                finally:
                    if tmp_r_utf8 is not None:
                        tmp_r_utf8.unlink(missing_ok=True)
            else:
                cleaned_r = "\n".join(re.sub(r"#.*$", "", re.sub(r'"[^"\\]*(?:\\.[^"\\]*)*"|\'[^\'\\]*(?:\\.[^\'\\]*)*\'', '""', ln)) for ln in lines)
                for op_c, cl_c in (("(", ")"), ("{", "}"), ("[", "]")):
                    if cleaned_r.count(op_c) != cleaned_r.count(cl_c):
                        syntax_errors.append({"file": rel, "error": f"unbalanced {op_c}{cl_c}: {cleaned_r.count(op_c)} vs {cleaned_r.count(cl_c)}"})
                        break

        files_info.append({"file": rel, "ext": ext, "line_count": len(lines)})

    return {
        "code_file_count": len(files_info),
        "files": files_info,
        "method_keywords_matched": {k: v for k, v in keyword_hits.items() if v},
        "method_keywords_unmatched": [k for k, v in keyword_hits.items() if not v],
        "overwrite_suspects": overwrite_suspects[:30],
        "prefilter_before_fdr": prefilter_before_fdr[:20],
        "hardcoded_paths": hardcoded_paths[:30],
        "syntax_errors": syntax_errors,
        "read_errors": read_errors,
    }


def _update_run_state(run_dir: Path, **updates: Any) -> None:
    sp = run_dir / "run_state.json"
    if not sp.exists():
        return
    try:
        state = json.loads(sp.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    state.update(updates)
    state["updated_at"] = utcnow_iso()
    atomic_write_json(sp, state)


def cmd_scan(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest).expanduser().resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    run_dir = Path(args.out).expanduser().resolve() if args.out else manifest_path.parent
    run_dir.mkdir(parents=True, exist_ok=True)

    entries = manifest["files"]
    tabular = _scan_tabular_files(entries)
    documents = _scan_documents(entries)
    code = _scan_code_files(entries)

    # Cross-check manuscript-reported log-rank P values against recomputed Mantel-Cox P values (strict unique figure pairing & precision-aware tolerance!)
    logrank_p_mismatches: list[dict[str, Any]] = []
    surv_results = tabular.get("survival_logrank_results") or []
    for cl in documents.get("logrank_claims") or []:
        fk_p = cl.get("figure_key", "UNGROUPED")
        fk_b = cl.get("figure_base", "UNGROUPED")
        matched_surv = None
        if fk_p != "UNGROUPED":
            exact_cands = [s for s in surv_results if s.get("figure_key") == fk_p]
            if len(exact_cands) == 1:
                matched_surv = exact_cands[0]
            elif len(exact_cands) > 1:
                continue  # Ambiguous duplicate figure sheets; do not guess by sheet order!
        if matched_surv is None and fk_b != "UNGROUPED":
            base_cands = [s for s in surv_results if s.get("figure_base") == fk_b]
            if len(base_cands) == 1 and (fk_p == "UNGROUPED" or base_cands[0].get("figure_key") == fk_b):
                matched_surv = base_cands[0]
        if matched_surv is None and fk_p == "UNGROUPED" and fk_b == "UNGROUPED" and len(surv_results) == 1:
            matched_surv = surv_results[0]
        if matched_surv is None:
            continue
        p_rep = float(cl["reported_p"])
        p_dec = int(cl.get("reported_p_dec", 4))
        p_calc = float(matched_surv["logrank_p"])
        op = cl.get("op", "=")
        mismatch = False
        if op == "=":
            p_half = 0.5 * (10.0 ** -min(p_dec, 6))
            # Allow rounding half-width + modest relative margin (50%, i.e. 2x) for continuity-corrected vs asymptotic log-rank,
            # while ALWAYS flagging threshold-crossing (0.05) or >=2x contradictions (never hides small-P errors)!
            tol_eq = max(p_half, 0.50 * max(p_rep, p_calc))
            crossed_05 = (p_rep < 0.05 < p_calc) or (p_calc < 0.05 < p_rep)
            if abs(p_rep - p_calc) > tol_eq or (crossed_05 and abs(p_rep - p_calc) > max(p_half, 0.005)):
                mismatch = True
        elif op in ("<", "≤") and p_calc > p_rep * 1.15 + 1e-9:
            mismatch = True
        elif op in (">", "≥") and p_calc < p_rep / 1.15 - 1e-9:
            mismatch = True
        if mismatch:
            logrank_p_mismatches.append(
                {
                    "manuscript_file": cl["file"],
                    "source_file": matched_surv["file"],
                    "sheet": matched_surv["sheet"],
                    "figure": fk_p if fk_p != "UNGROUPED" else matched_surv["figure_key"],
                    "reported_op": op,
                    "reported_p": p_rep,
                    "recomputed_logrank_p": p_calc,
                    "snippet": cl.get("snippet", ""),
                }
            )
    documents["logrank_p_mismatches_total"] = len(logrank_p_mismatches)
    documents["logrank_p_mismatches"] = logrank_p_mismatches[:20]

    # P0-5 & N-P0-2 FIX:
    # - Readable script syntax errors stay in code["syntax_errors"] (NEVER in read_errors).
    # - Non-blocking unsupported scientific formats (blocking=False) stay in coverage_warnings to prevent GO,
    #   but do NOT set coverage_incomplete=True or block official export!
    all_read_errors = tabular["read_errors"] + documents["read_errors"] + code["read_errors"]
    all_coverage_warnings = tabular["coverage_warnings"]
    blocking_warnings = [w for w in all_coverage_warnings if w.get("blocking", True)]
    coverage_incomplete = bool(all_read_errors or blocking_warnings)

    cur_mfp = manifest.get("manifest_fingerprint") or _manifest_fingerprint(entries)
    cur_rev = int(manifest.get("manifest_revision", 0))
    summary = {
        "schema_version": "3.2",
        "detector_version": "pr2-sota-v1",
        "run_id": manifest.get("run_id", ""),
        "manifest_fingerprint": cur_mfp,
        "manifest_revision": cur_rev,
        "scanned_at": utcnow_iso(),
        "root_dir": manifest["root_dir"],
        "file_count": manifest["file_count"],
        "active_lanes": manifest["active_lanes"],
        "coverage_incomplete": coverage_incomplete,
        "read_error_count": len(all_read_errors),
        "coverage_warning_count": len(all_coverage_warnings),
        "read_errors": all_read_errors,
        "coverage_warnings": all_coverage_warnings,
        "tabular": tabular,
        "documents": documents,
        "code": code,
    }
    scan_path = run_dir / "scan_summary.json"
    atomic_write_json(scan_path, summary)
    _update_run_state(run_dir, status="SCANNED", scan_summary_path=str(scan_path))

    print(
        json.dumps(
            {
                "ok": True,
                "scan_summary_path": str(scan_path),
                "coverage_incomplete": coverage_incomplete,
                "read_error_count": len(all_read_errors),
                "coverage_warning_count": len(all_coverage_warnings),
                "highlights": {
                    "workbooks": tabular["workbook_count"],
                    "zero_formula_workbooks": len(tabular["zero_formula_workbooks"]),
                    "fdr_lt_p_violations": len(tabular["fdr_lt_p_violations"]),
                    "ambiguous_p_fdr_pairs": len(tabular["ambiguous_p_fdr_pairs"]),
                    "summary_recompute_mismatches": len(tabular["summary_recompute_mismatches"]),
                    "constant_ratio_pairs": len(tabular["constant_ratio_pairs"]),
                    "factor100_suspects": tabular.get("factor100_suspects_total", len(tabular["factor100_suspects"])),
                    "survival_domain_errors": tabular.get("survival_domain_errors_total", 0),
                    "percent_closure_errors": tabular.get("percent_closure_errors_total", 0),
                    "qpcr_ddct_errors": tabular.get("qpcr_ddct_errors_total", 0),
                    "wb_ratio_errors": tabular.get("wb_ratio_errors_total", 0),
                    "sd_sem_errors": tabular.get("sd_sem_errors_total", 0),
                    "consecutive_duplicates": len(tabular["consecutive_duplicates"]),
                    "cross_sheet_exact_duplicates": tabular["cross_sheet_exact_duplicates_total"],
                    "documents": documents["document_count"],
                    "statcheck_inconsistencies": documents.get("statcheck_inconsistencies_total", len(documents["statcheck_inconsistencies"])),
                    "grim_inconsistencies": documents.get("grim_inconsistencies_total", len(documents["grim_inconsistencies"])),
                    "grimmer_inconsistencies": documents.get("grimmer_inconsistencies_total", 0),
                    "sprite_inconsistencies": documents.get("sprite_inconsistencies_total", 0),
                    "logrank_p_mismatches": documents.get("logrank_p_mismatches_total", 0),
                    "accession_format_errors": documents.get("accession_format_errors_total", 0) + tabular.get("table_accession_errors_total", 0),
                    "primer_iupac_errors": documents.get("primer_iupac_errors_total", 0) + tabular.get("table_primer_errors_total", 0),
                    "cell_line_watchlist_hits": documents.get("cell_line_watchlist_hits_total", 0) + tabular.get("table_cell_line_hits_total", 0),
                    "ole_limitations": len(documents["ole_limitations"]),
                    "code_files": code["code_file_count"],
                    "code_overwrite_suspects": len(code["overwrite_suspects"]),
                    "code_prefilter_before_fdr": len(code["prefilter_before_fdr"]),
                    "code_syntax_errors": len(code["syntax_errors"]),
                },
            },
            ensure_ascii=False,
        )
    )
    return 0


def _extract_fig_key(text: str, keep_panel: bool = False) -> str:
    """Word-bounded canonical Figure/ED/Supp identifier.
    Always consumes optional panel letter (so Fig1a.csv -> Fig 1 when keep_panel=False, never UNGROUPED).
    """
    s = text.replace("\\", "/")

    m = re.search(
        r"(?:^|[^a-z0-9])(?:extended[\s._-]*data[\s._-]*fig(?:ure)?\.?[\s._-]*|ed(?![a-z])[\s._-]*)(\d+)([a-z])?(?![a-z0-9])",
        s,
        re.I,
    )
    if m:
        p = (m.group(2) or "").lower() if keep_panel else ""
        return f"ED {int(m.group(1))}{p}"

    m = re.search(
        r"(?:^|[^a-z0-9])(?:supp(?:lementary)?[\s._-]*fig(?:ure)?\.?[\s._-]*|fig(?:ure)?\.?[\s._-]*s|s(?=\d))(\d+)([a-z])?(?![a-z0-9])",
        s,
        re.I,
    )
    if m:
        p = (m.group(2) or "").lower() if keep_panel else ""
        return f"S{int(m.group(1))}{p}"

    m = re.search(
        r"(?:^|[^a-z0-9])(?:fig(?:ure)?\.?[\s._-]*|图\s*)(\d+)([a-z])?(?![a-z0-9])",
        s,
        re.I,
    )
    if m:
        p = (m.group(2) or "").lower() if keep_panel else ""
        return f"Fig {int(m.group(1))}{p}"

    return "UNGROUPED"


def _extract_panel_letter(fig_key_with_panel: str) -> str:
    m = re.search(r"(\d+)([a-z])$", fig_key_with_panel)
    return m.group(2).lower() if m else ""


def _norm_metric_key(mh: str) -> str:
    """Normalize metric headers across tiers (e.g. 'CD8 %' vs 'CD8%' vs 'CD8' -> 'cd8')."""
    s = re.sub(r"[\s%()（）\[\]]+", "", mh.strip().lower())
    return s or mh.strip().lower()


def _extract_keyed_table(
    rows: list[list[Any]], rel: str, sname: str
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    """Extract {(sample_id, metric_header): cell_info} plus list of duplicate keys if any.
    Auto-detects header row (skipping title rows), Group+Sample columns, and numeric mouse IDs (fixes P1-4).
    """
    if len(rows) < 2:
        return {}, []

    # 1. Auto-locate header row in first 10 rows (skip single-cell title rows like ['Table S1'])
    hdr_idx = 0
    for r_i in range(min(10, len(rows) - 1)):
        row_c = [str(c).strip() if c is not None else "" for c in rows[r_i]]
        non_empty_str = [c for c in row_c if c and _as_float(c) is None]
        next_nums = sum(1 for c in rows[r_i + 1] if _as_float(c) is not None)
        if len(non_empty_str) >= 2 and next_nums >= 1:
            hdr_idx = r_i
            break

    headers = [str(c).strip() if c is not None else "" for c in rows[hdr_idx]]
    non_empty_headers = [h for h in headers[1:] if h]
    if not non_empty_headers:
        return {}, []

    data_rows = rows[hdr_idx + 1 :]
    # 2. Auto-detect sample-ID column (handles Group + Sample layout AND numeric mouse IDs 1..5!)
    id_hdr_re = re.compile(r"(?:sample|mouse|mice|subject|patient|donor|animal|specimen|id|样本|鼠|编号)", re.I)
    grp_hdr_re = re.compile(r"^(?:group|treatment|arm|cohort|condition|组|组别|分组)$", re.I)
    id_col = 0
    if len(headers) >= 3:
        h0, h1 = headers[0], headers[1]
        c0_vals = [str(r[0]).strip() for r in data_rows if r and len(r) > 0 and r[0] is not None and str(r[0]).strip()]
        c1_vals = [str(r[1]).strip() for r in data_rows if r and len(r) > 1 and r[1] is not None and str(r[1]).strip()]
        c0_all_dup = len(c0_vals) >= 2 and len(set(c0_vals)) < len(c0_vals)
        c1_unique = len(c1_vals) >= 2 and len(set(c1_vals)) == len(c1_vals)
        if (grp_hdr_re.match(h0) or c0_all_dup) and (id_hdr_re.search(h1) or c1_unique):
            id_col = 1

    allow_numeric_sid = bool(id_hdr_re.search(headers[id_col]))

    keyed: dict[tuple[str, str], dict[str, Any]] = {}
    dup_keys: list[str] = []
    sample_ids = set()
    for offset, row in enumerate(data_rows):
        r_idx = hdr_idx + 1 + offset
        if not row or id_col >= len(row):
            continue
        raw_sid = row[id_col]
        sid = str(raw_sid).strip() if raw_sid is not None else ""
        if not sid:
            continue
        if _as_float(raw_sid) is not None:
            if not allow_numeric_sid:
                continue
            # Canonicalize integer mouse ID 1.0 -> "1"
            fv_sid = _as_float(raw_sid)
            if fv_sid is not None and fv_sid == int(fv_sid):
                sid = str(int(fv_sid))
        sample_ids.add(sid)
        for c_idx in range(len(headers)):
            if c_idx == id_col or c_idx >= len(row):
                continue
            mh = headers[c_idx]
            if not mh:
                continue
            fv = _as_float(row[c_idx])
            if fv is None:
                continue
            k = (sid.lower(), mh.lower())
            if k in keyed:
                dup_keys.append(f"{sid}:{mh}")
            else:
                keyed[k] = {
                    "file": rel,
                    "sheet": sname,
                    "coord": f"{col_index_to_letter(c_idx + 1)}{r_idx + 1}",
                    "sample_id": sid,
                    "metric": mh,
                    "value": fv,
                }
    if not sample_ids:
        return {}, []
    return keyed, dup_keys


def _collect_tier_data(entries: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Return ({fig_key: {tier: {cells, keyed, duplicate_keys, keyed_paneled, duplicate_keys_paneled, panels}}}, read_errors, warnings)."""
    tiers: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "tier1_raw": {"cells": [], "keyed": {}, "duplicate_keys": [], "keyed_paneled": {}, "duplicate_keys_paneled": [], "panels": set()},
            "tier2_processed": {"cells": [], "keyed": {}, "duplicate_keys": [], "keyed_paneled": {}, "duplicate_keys_paneled": [], "panels": set()},
            "tier3_source": {"cells": [], "keyed": {}, "duplicate_keys": [], "keyed_paneled": {}, "duplicate_keys_paneled": [], "panels": set()},
        }
    )
    read_errors: list[str] = []
    coverage_warnings: list[dict[str, Any]] = []

    for ent in entries:
        if ent["ext"] not in (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".pzfx"):
            continue
        cat = ent["category"]
        if cat == "raw_instrument":
            tier = "tier1_raw"
        elif cat == "processed_data":
            tier = "tier2_processed"
        elif cat in ("source_data", "supplementary_table"):
            tier = "tier3_source"
        else:
            continue

        fp = Path(ent["abs_path"])
        rel = ent["rel_path"]
        file_key = _extract_fig_key(rel)
        file_panel = _extract_panel_letter(_extract_fig_key(rel, keep_panel=True))
        sheets, _, errs, warns = _read_excel_sheets(fp)
        read_errors.extend(errs)
        for w in warns:
            coverage_warnings.append({"file": rel, **w})
        for sh in sheets:
            sname = sh["name"]
            sh_key = _extract_fig_key(sname)
            sh_panel = _extract_panel_letter(_extract_fig_key(sname, keep_panel=True))
            fig_key = sh_key if sh_key != "UNGROUPED" else file_key
            panel = sh_panel or file_panel
            bucket = tiers[fig_key][tier]
            if panel:
                bucket["panels"].add(panel)
            keyed, dup_keys = _extract_keyed_table(sh["rows"], rel, sname)
            bucket["duplicate_keys"].extend(dup_keys)
            bucket["duplicate_keys_paneled"].extend([f"{panel}:{dk}" if panel else dk for dk in dup_keys])
            for k, v in keyed.items():
                if k in bucket["keyed"]:
                    bucket["duplicate_keys"].append(f"{v['sample_id']}:{v['metric']}")
                else:
                    bucket["keyed"][k] = v
                pk = (panel, k[0], k[1])
                v_pan = {**v, "panel": panel}
                if pk in bucket["keyed_paneled"]:
                    bucket["duplicate_keys_paneled"].append(f"{panel}:{v['sample_id']}:{v['metric']}")
                else:
                    bucket["keyed_paneled"][pk] = v_pan
            for r_idx, row in enumerate(sh["rows"]):
                for c_idx, cell in enumerate(row):
                    fv = _as_float(cell)
                    if fv is None:
                        continue
                    bucket["cells"].append(
                        {
                            "file": rel,
                            "sheet": sname,
                            "coord": f"{col_index_to_letter(c_idx + 1)}{r_idx + 1}",
                            "value": fv,
                        }
                    )
    return tiers, read_errors, coverage_warnings


def _classify_pair_diff(v: float, rv: float) -> str:
    if abs(v - rv) <= max(1e-4, 1e-5 * max(abs(v), abs(rv))):
        return "exact"
    if abs(v) > 1e-9 and abs(rv) > 1e-9:
        if abs(v * 100.0 - rv) <= max(1e-3, 1e-4 * abs(rv)):
            return "left_div_100"
        if abs(v / 100.0 - rv) <= max(1e-5, 1e-4 * abs(rv)):
            return "left_mul_100"
    diff = abs(v - rv)
    if diff <= 0.15 and diff / max(abs(v), abs(rv), 1e-9) <= 1e-3:
        return "rounding"
    return "mismatch"


def _reconcile_keyed_tiers(
    left_keyed: dict[tuple, dict[str, Any]],
    right_keyed: dict[tuple, dict[str, Any]],
) -> dict[str, Any]:
    shared_keys = sorted(set(left_keyed).intersection(right_keyed))
    only_left = sorted(set(left_keyed) - set(right_keyed))
    only_right = sorted(set(right_keyed) - set(left_keyed))

    exact = 0
    f100_total = 0
    rnd_total = 0
    val_mismatch_total = 0
    f100_samples: list[dict[str, Any]] = []
    rnd_samples: list[dict[str, Any]] = []
    mismatch_samples: list[dict[str, Any]] = []
    mismatch_by_panel_metric: dict[tuple[str, str], list[tuple[str, float, float]]] = defaultdict(list)

    for k in shared_keys:
        li = left_keyed[k]
        ri = right_keyed[k]
        kind = _classify_pair_diff(li["value"], ri["value"])
        if kind == "exact":
            exact += 1
        elif kind in ("left_div_100", "left_mul_100"):
            f100_total += 1
            if len(f100_samples) < 40:
                f100_samples.append({"kind": kind, "left": li, "right": ri})
        elif kind == "rounding":
            rnd_total += 1
            if len(rnd_samples) < 25:
                rnd_samples.append({"left": li, "right": ri, "diff": round(abs(li["value"] - ri["value"]), 6)})
        else:
            val_mismatch_total += 1
            mismatch_by_panel_metric[(str(li.get("panel") or ""), li["metric"])].append(
                (li["sample_id"], li["value"], ri["value"])
            )
            if len(mismatch_samples) < 30:
                mismatch_samples.append({"left": li, "right": ri})

    # Summarize symmetric sample swaps (e.g., M07 <-> M09 across metrics!)
    swap_metrics: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for (pan, metric), rows_m in mismatch_by_panel_metric.items():
        for i in range(len(rows_m)):
            sa, la, ra = rows_m[i]
            for j in range(i + 1, len(rows_m)):
                sb, lb, rb = rows_m[j]
                if _classify_pair_diff(la, rb) == "exact" and _classify_pair_diff(lb, ra) == "exact":
                    pair_key = (pan, min(sa, sb), max(sa, sb))
                    swap_metrics[pair_key].append(metric)
    detected_swaps = [
        {"panel": pan, "sample_a": sa, "sample_b": sb, "swapped_metrics": sorted(set(ms))}
        for (pan, sa, sb), ms in sorted(swap_metrics.items())
    ]

    denom = len(shared_keys) + len(only_left) + len(only_right)
    return {
        "alignment_mode": "keyed_sample_metric_1to1",
        "shared_key_count": len(shared_keys),
        "left_only_key_count": len(only_left),
        "right_only_key_count": len(only_right),
        "exact_match_count": exact,
        "exact_match_rate": round(exact / denom, 4) if denom else 1.0,
        "factor100_mismatch_count": f100_total,
        "factor100_mismatches": f100_samples,
        "rounding_diff_count": rnd_total,
        "rounding_diffs": rnd_samples,
        "value_mismatch_count": val_mismatch_total,
        "value_mismatches": mismatch_samples,
        "detected_swaps": detected_swaps,
        "left_only_samples": [left_keyed[k] for k in only_left[:20]],
        "right_only_samples": [right_keyed[k] for k in only_right[:20]],
    }


def _reconcile_multiset_1to1(
    left: list[dict[str, Any]], right: list[dict[str, Any]], mode_label: str = "unkeyed_multiset_candidate_only", extra_warning: str = ""
) -> dict[str, Any]:
    """True O((n+m) log m) 1-to-1 multiset matcher using DSU next-unused pointer (zero O(nm) duplicate scan)."""
    n_r = len(right)
    right_sorted = sorted(enumerate(right), key=lambda x: x[1]["value"])
    right_vals = [x[1]["value"] for x in right_sorted]
    # DSU parent[i] points to the smallest unused index >= i (n_r means exhausted)
    parent = list(range(n_r + 1))

    def find_next(i: int) -> int:
        root = i
        while root < n_r and parent[root] != root:
            root = parent[root]
        while i < n_r and parent[i] != root:
            nxt = parent[i]
            parent[i] = root
            i = nxt
        return root

    def mark_used(i: int) -> None:
        parent[i] = find_next(i + 1)

    def find_and_consume(target: float, tol: float) -> dict[str, Any] | None:
        lo = bisect.bisect_left(right_vals, target - tol)
        hi = bisect.bisect_right(right_vals, target + tol)
        if lo >= hi:
            return None
        # Check unused element at/right of bisect_left(target), then unused element in [lo, hi)
        mid = bisect.bisect_left(right_vals, target, lo, hi)
        cand_r = find_next(mid)
        if cand_r < hi:
            mark_used(cand_r)
            return right_sorted[cand_r][1]
        cand_l = find_next(lo)
        if cand_l < hi:
            mark_used(cand_l)
            return right_sorted[cand_l][1]
        return None

    exact = 0
    f100_total = 0
    rnd_total = 0
    unmatched_left_total = 0
    f100_samples: list[dict[str, Any]] = []
    rnd_samples: list[dict[str, Any]] = []
    unmatched_left_samples: list[dict[str, Any]] = []

    remaining_left: list[dict[str, Any]] = []
    for item in left:
        v = item["value"]
        tol = max(1e-4, 1e-5 * abs(v))
        if find_and_consume(v, tol) is not None:
            exact += 1
        else:
            remaining_left.append(item)

    for item in remaining_left:
        v = item["value"]
        hit = None
        kind = ""
        if abs(v) > 1e-9:
            hit = find_and_consume(v * 100.0, max(1e-3, 1e-4 * abs(v * 100.0)))
            if hit is not None:
                kind = "left_div_100"
            else:
                hit = find_and_consume(v / 100.0, max(1e-5, 1e-4 * abs(v / 100.0)))
                if hit is not None:
                    kind = "left_mul_100"
        if hit is not None:
            f100_total += 1
            if len(f100_samples) < 40:
                f100_samples.append({"kind": kind, "left": item, "right": hit})
            continue

        rnd_tol = min(0.15, max(1e-4, 1e-3 * abs(v)))
        rhit = find_and_consume(v, rnd_tol)
        if rhit is not None:
            rnd_total += 1
            if len(rnd_samples) < 25:
                rnd_samples.append({"left": item, "right": rhit, "diff": round(abs(v - rhit["value"]), 6)})
            continue

        unmatched_left_total += 1
        if len(unmatched_left_samples) < 30:
            unmatched_left_samples.append(item)

    unmatched_right = []
    cur = find_next(0)
    unmatched_right_total = 0
    while cur < n_r:
        unmatched_right_total += 1
        if len(unmatched_right) < 30:
            unmatched_right.append(right_sorted[cur][1])
        cur = find_next(cur + 1)

    denom = max(len(left), len(right))
    warn_msg = extra_warning or "缺少唯一样本 ID/指标表头，仅做 1-to-1 数值多重集比对，不能单独证明样本行未互换。"
    return {
        "alignment_mode": mode_label,
        "warning": warn_msg,
        "left_count": len(left),
        "right_count": len(right),
        "exact_match_count": exact,
        "exact_match_rate": round(exact / denom, 4) if denom else 1.0,
        "factor100_mismatch_count": f100_total,
        "factor100_mismatches": f100_samples,
        "rounding_diff_count": rnd_total,
        "rounding_diffs": rnd_samples,
        "unmatched_left_count": unmatched_left_total,
        "unmatched_left_samples": unmatched_left_samples,
        "unmatched_right_count": unmatched_right_total,
        "unmatched_right_samples": unmatched_right,
    }


def _reconcile_tier_buckets(left_bucket: dict[str, Any], right_bucket: dict[str, Any]) -> dict[str, Any]:
    # Panel-aware keying when BOTH sides carry overlapping non-empty panel labels (fixes P0-3 probe #3!)
    l_panels = set(left_bucket.get("panels") or set())
    r_panels = set(right_bucket.get("panels") or set())
    if l_panels and r_panels and l_panels.intersection(r_panels):
        dup_pan = sorted(set(left_bucket.get("duplicate_keys_paneled", []) + right_bucket.get("duplicate_keys_paneled", [])))
        if dup_pan:
            res = _reconcile_multiset_1to1(
                left_bucket["cells"],
                right_bucket["cells"],
                mode_label="duplicate_key_fallback_multiset",
                extra_warning=f"同一面板内检测到重复样本键（如 {', '.join(dup_pan[:5])}），已降级为 1-to-1 候选多重集比对。",
            )
            res["duplicate_keys"] = dup_pan[:20]
            return res
        lkp = left_bucket.get("keyed_paneled", {})
        rkp = right_bucket.get("keyed_paneled", {})
        l_samples = {(k[0], k[1]) for k in lkp}
        r_samples = {(k[0], k[1]) for k in rkp}
        if lkp and rkp and len(l_samples) >= 2 and len(r_samples) >= 2 and set(lkp).intersection(rkp):
            return _reconcile_keyed_tiers(lkp, rkp)

    dup_keys = sorted(set(left_bucket.get("duplicate_keys", []) + right_bucket.get("duplicate_keys", [])))
    if dup_keys:
        res = _reconcile_multiset_1to1(
            left_bucket["cells"],
            right_bucket["cells"],
            mode_label="duplicate_key_fallback_multiset",
            extra_warning=f"检测到重复样本键（如 {', '.join(dup_keys[:5])}），无法唯一行级对齐，已降级为 1-to-1 候选多重集比对。",
        )
        res["duplicate_keys"] = dup_keys[:20]
        return res
    lk = left_bucket["keyed"]
    rk = right_bucket["keyed"]
    left_samples = {k[0] for k in lk}
    right_samples = {k[0] for k in rk}
    if lk and rk and len(left_samples) >= 2 and len(right_samples) >= 2:
        if set(lk).intersection(rk):
            return _reconcile_keyed_tiers(lk, rk)
        # Fallback: normalized metric headers (e.g. 'CD8' vs 'CD8 %' / 'CD8%') when sample IDs overlap (fixes P1-4!)
        if left_samples.intersection(right_samples):
            lk_norm: dict[tuple[str, str], dict[str, Any]] = {}
            rk_norm: dict[tuple[str, str], dict[str, Any]] = {}
            norm_dup = False
            for (s, m), v in lk.items():
                nk = (s, _norm_metric_key(m))
                if nk in lk_norm:
                    norm_dup = True
                    break
                lk_norm[nk] = v
            if not norm_dup:
                for (s, m), v in rk.items():
                    nk = (s, _norm_metric_key(m))
                    if nk in rk_norm:
                        norm_dup = True
                        break
                    rk_norm[nk] = v
            if not norm_dup and set(lk_norm).intersection(rk_norm):
                return _reconcile_keyed_tiers(lk_norm, rk_norm)
    return _reconcile_multiset_1to1(left_bucket["cells"], right_bucket["cells"])


def cmd_lineage(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest).expanduser().resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    run_dir = Path(args.out).expanduser().resolve() if args.out else manifest_path.parent
    run_dir.mkdir(parents=True, exist_ok=True)

    tiers_by_fig, read_errors, coverage_warnings = _collect_tier_data(manifest["files"])
    comparisons: dict[str, Any] = {}
    total_f100 = 0
    total_rnd = 0
    total_val_mismatches = 0

    for fig_key in sorted(tiers_by_fig):
        tmap = tiers_by_fig[fig_key]
        t1 = tmap["tier1_raw"]
        t2 = tmap["tier2_processed"]
        t3 = tmap["tier3_source"]
        entry: dict[str, Any] = {
            "tier1_raw_cells": len(t1["cells"]),
            "tier2_processed_cells": len(t2["cells"]),
            "tier3_source_cells": len(t3["cells"]),
        }
        if t1["cells"] and t2["cells"]:
            c12 = _reconcile_tier_buckets(t1, t2)
            entry["raw_vs_processed"] = c12
            total_f100 += c12["factor100_mismatch_count"]
            total_rnd += c12["rounding_diff_count"]
            total_val_mismatches += c12.get("value_mismatch_count", 0)
        if t2["cells"] and t3["cells"]:
            c23 = _reconcile_tier_buckets(t2, t3)
            entry["processed_vs_source"] = c23
            total_f100 += c23["factor100_mismatch_count"]
            total_rnd += c23["rounding_diff_count"]
            total_val_mismatches += c23.get("value_mismatch_count", 0)
        if t1["cells"] and t3["cells"] and not t2["cells"]:
            c13 = _reconcile_tier_buckets(t1, t3)
            entry["raw_vs_source"] = c13
            total_f100 += c13["factor100_mismatch_count"]
            total_rnd += c13["rounding_diff_count"]
            total_val_mismatches += c13.get("value_mismatch_count", 0)
        comparisons[fig_key] = entry
        for ck_name in ("raw_vs_processed", "processed_vs_source", "raw_vs_source"):
            cmp_obj = entry.get(ck_name)
            if isinstance(cmp_obj, dict) and cmp_obj.get("alignment_mode") != "keyed_sample_metric_1to1":
                coverage_warnings.append(
                    {
                        "file": fig_key,
                        "check": "lineage_unkeyed_fallback",
                        "status": cmp_obj.get("alignment_mode"),
                        "blocking": False,
                        "reason": f"{fig_key}（{ck_name}）无法按样本编号 1-to-1 对齐（已降级为 {cmp_obj.get('alignment_mode')}），无法排除样本互换，需人工核查",
                    }
                )

    blocking_lin_warns = [w for w in coverage_warnings if w.get("blocking", True)]
    lin_incomplete = bool(read_errors or blocking_lin_warns)
    cur_mfp = manifest.get("manifest_fingerprint") or _manifest_fingerprint(manifest.get("files", []))
    cur_rev = int(manifest.get("manifest_revision", 0))
    report = {
        "schema_version": "3.0",
        "run_id": manifest.get("run_id", ""),
        "manifest_fingerprint": cur_mfp,
        "manifest_revision": cur_rev,
        "generated_at": utcnow_iso(),
        "coverage_incomplete": lin_incomplete,
        "read_error_count": len(read_errors),
        "coverage_warning_count": len(coverage_warnings),
        "figure_groups": comparisons,
        "read_errors": read_errors,
        "coverage_warnings": coverage_warnings,
        "summary": {
            "group_count": len(comparisons),
            "total_factor100_mismatches": total_f100,
            "total_rounding_diffs": total_rnd,
            "total_keyed_value_mismatches": total_val_mismatches,
            "read_error_count": len(read_errors),
            "coverage_warning_count": len(coverage_warnings),
        },
    }
    out_path = run_dir / "lineage_report.json"
    atomic_write_json(out_path, report)
    print(
        json.dumps(
            {
                "ok": len(read_errors) == 0,
                "lineage_report_path": str(out_path),
                "coverage_incomplete": lin_incomplete,
                "read_error_count": len(read_errors),
                "coverage_warning_count": len(coverage_warnings),
                "summary": report["summary"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def _extract_fig_n_map(text: str) -> dict[str, set[str]]:
    """Map canonical figure+panel key (e.g. 'Fig 1a', 'Fig 1') -> set of 'n = ...' strings.
    Supports explicit ('Fig. 1a n=5'), shorthand ('Fig. 1 (a) n=5 (b) n=12'), uppercase '(A)(B)',
    shared '(a,b)', Nature style ('Fig. 1 | Title. a, ... (n=5). b, ... (n=12)'), Chinese ('图1 (a) n=5'),
    and ignores parenthetical cross-refs like '(see also Fig. 2)'.
    """
    # Strip parenthetical cross-references like `(see also Fig. 2)` so they don't break Fig. 1's legend span
    cleaned = re.sub(r"\(\s*(?:see\s+also|cf\.?|compare|also)\s+[^)]{1,40}\)", " ", text, flags=re.I)
    out: dict[str, set[str]] = defaultdict(set)
    fig_pat = re.compile(
        r"((?:Extended\s+Data\s+|Supplementary\s+)?(?:Fig(?:ure)?\.?\s*S?\d+[a-z]?|图\s*\d+[a-z]?))",
        re.I,
    )
    # Match `(a)`, `(A)`, `(a,b)`, `(a–c)`, OR Nature-style `a, ` / `b, ` after sentence boundary
    subpanel_pat = re.compile(
        r"\(\s*([a-zA-Z](?:\s*[,–—-]\s*[a-zA-Z])*)\s*\)"
        r"|(?:(?<=[\.\|。；;:\n])\s*|^)([a-z])\s*,\s+(?=[A-Z\u4e00-\u9fff])"
    )
    n_pat = re.compile(r"\bn\s*=\s*(\d+(?:\s*[-–—]\s*\d+)?)", re.I)

    def _expand_panels(spec: str) -> list[str]:
        s = spec.strip().lower()
        if re.match(r"^[a-z]\s*[–—-]\s*[a-z]$", s):
            a, b = s[0], s[-1]
            if ord(a) <= ord(b) <= ord(a) + 8:
                return [chr(c) for c in range(ord(a), ord(b) + 1)]
        return [p.strip().lower() for p in re.split(r"\s*,\s*", s) if len(p.strip()) == 1 and p.strip().isalpha()]

    matches = list(fig_pat.finditer(cleaned))
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else min(len(cleaned), start + 800)
        chunk = cleaned[start : min(end, start + 800)]
        fkey = _extract_fig_key(m.group(1), keep_panel=True)
        if fkey == "UNGROUPED":
            continue
        has_panel = bool(re.search(r"[a-z]$", fkey))
        sub_matches = [] if has_panel else list(subpanel_pat.finditer(chunk[len(m.group(0)) :]))
        if sub_matches:
            offset = len(m.group(0))
            for si, sm in enumerate(sub_matches):
                s_start = offset + sm.start()
                s_end = (offset + sub_matches[si + 1].start()) if si + 1 < len(sub_matches) else len(chunk)
                sub_chunk = chunk[s_start:s_end]
                spec = sm.group(1) or sm.group(2) or ""
                panels = _expand_panels(spec)
                n_vals = [re.sub(r"\s+", "", nm) for nm in n_pat.findall(sub_chunk)]
                for p in panels:
                    sub_key = f"{fkey}{p}"
                    for nv in n_vals:
                        out[sub_key].add(nv)
        else:
            for nm in n_pat.findall(chunk):
                out[fkey].add(re.sub(r"\s+", "", nm))
    return out


def _count_pdf_vector_dots(page: Any) -> int:
    """Advisory count of small circular/marker vector drawings on a PDF page (V2.5 SOTA)."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return 0
    dots = 0
    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        w = abs(rect.x1 - rect.x0)
        h = abs(rect.y1 - rect.y0)
        # Typical scatter marker in PDF points: small roughly square/circular glyph (1.5..14 pt)
        if 1.5 <= w <= 14.0 and 1.5 <= h <= 14.0 and 0.65 <= (w / max(h, 0.1)) <= 1.55:
            items = d.get("items") or []
            if any(it and it[0] in ("c", "qu", "re") for it in items):
                dots += 1
    return dots


def cmd_figures(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest).expanduser().resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    run_dir = Path(args.out).expanduser().resolve() if args.out else manifest_path.parent
    render_dir = run_dir / "figure_renders"
    render_dir.mkdir(parents=True, exist_ok=True)

    dpi = max(100, min(600, int(args.dpi)))
    # Reject negative --max-pages explicitly; 0 means unlimited chunked batch rendering!
    raw_max_pages = int(getattr(args, "max_pages", 0))
    if raw_max_pages < 0:
        print(json.dumps({"ok": False, "error": f"--max-pages 必须为 0（不限）或正整数，收到：{raw_max_pages}"}, ensure_ascii=False))
        return 2
    max_pages = raw_max_pages
    batch_size = max(1, min(100, int(getattr(args, "batch_size", 20) or 20)))
    rendered_total = 0
    unrendered_candidates = 0
    skipped_non_candidate_pages = 0
    rendered_records: list[dict[str, Any]] = []

    pdf_figures: list[dict[str, Any]] = []
    wb_blots: list[dict[str, Any]] = []
    pdf_n_by_fig: dict[str, set[str]] = defaultdict(set)
    pptx_n_by_fig: dict[str, set[str]] = defaultdict(set)
    docx_n_by_fig: dict[str, set[str]] = defaultdict(set)
    errors: list[str] = []

    # Supports standard decimals, `.03`, scientific notation (1.2e-5 / 3.79E−40), `× 10^-4`, Unicode `× 10⁻⁴` & `× 10–4`!
    p_val_re = re.compile(
        r"\bP(?:\s*value)?\s*(?:=|<|>|≤|≥|:)\s*(?:\d*\.?\d+(?:[eE][-−–+]?\d+|\s*[×xX]\s*10(?:\^?[-−–+]?\d+|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))?)",
        re.I,
    )
    kda_re = re.compile(r"\b\d{2,3}\s*kDa\b", re.I)

    for ent in manifest["files"]:
        fp = Path(ent["abs_path"])
        rel = ent["rel_path"]
        ext = ent["ext"]
        cat = ent["category"]
        rel_hash = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:8]
        safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", fp.stem)[:32] or "doc"

        if ext == ".pdf":
            try:
                import fitz
            except ImportError:
                errors.append("pymupdf (fitz) not installed")
                continue
            try:
                doc = fitz.open(fp)
                if cat == "western_blot_raw":
                    covered_figs = set()
                    fk = _extract_fig_key(rel)
                    if fk != "UNGROUPED":
                        covered_figs.add(fk)
                    page_labels = []
                    for pno in range(len(doc)):
                        page = doc[pno]
                        txt = page.get_text("text") or ""
                        for m in re.findall(
                            r"(?:Extended\s+Data\s+|Supplementary\s+)?Fig(?:ure)?\.?\s*S?\d+[a-z]?",
                            txt,
                            re.I,
                        ):
                            covered_figs.add(_extract_fig_key(m))
                        kdas = kda_re.findall(txt)[:6]
                        snippet = re.sub(r"\s+", " ", txt).strip()[:160]
                        wb_png = None
                        if max_pages == 0 or rendered_total < max_pages:
                            out_png = render_dir / f"{rel_hash}_{safe_stem}_wb_p{pno + 1}.png"
                            pix = page.get_pixmap(dpi=min(dpi, 180))
                            pix.save(str(out_png))
                            del pix
                            wb_png = str(out_png)
                            rendered_total += 1
                            rendered_records.append({"file": rel, "page": pno + 1, "kind": "wb", "png": wb_png})
                        else:
                            unrendered_candidates += 1
                        page_labels.append(
                            {
                                "page": pno + 1,
                                "kda_markers": kdas,
                                "text_preview": snippet,
                                "render_png": wb_png,
                            }
                        )
                    wb_blots.append(
                        {
                            "file": rel,
                            "pages": len(doc),
                            "covered_figures": sorted(covered_figs),
                            "page_labels": page_labels,
                        }
                    )
                else:
                    full_pdf_text = []
                    pages_info = []
                    for pno in range(len(doc)):
                        page = doc[pno]
                        txt = page.get_text("text") or ""
                        full_pdf_text.append(txt)
                        pvals = p_val_re.findall(txt)
                        fig_mentions = sorted(
                            {
                                _extract_fig_key(m)
                                for m in re.findall(
                                    r"(?:Extended\s+Data\s+|Supplementary\s+)?(?:Fig(?:ure)?\.?\s*S?\d+|图\s*\d+)",
                                    txt,
                                    re.I,
                                )
                            }
                        )
                        img_cnt = len(page.get_images())
                        vec_dots = _count_pdf_vector_dots(page)
                        try:
                            vec_drawings = len(page.get_drawings())
                        except Exception:
                            vec_drawings = 0
                        render_path = None
                        # Include vector drawings & figure labels so vector-only figure PDFs NEVER silently render 0 pages (fixes P1 #3!)
                        is_candidate = (
                            cat == "figures"
                            or img_cnt > 0
                            or bool(pvals)
                            or vec_dots > 0
                            or (vec_drawings >= 5 and bool(fig_mentions))
                            or (bool(fig_mentions) and len(txt.strip()) < 1200)
                        )
                        if is_candidate:
                            if max_pages == 0 or rendered_total < max_pages:
                                out_png = render_dir / f"{rel_hash}_{safe_stem}_p{pno + 1}.png"
                                pix = page.get_pixmap(dpi=dpi)
                                pix.save(str(out_png))
                                del pix
                                render_path = str(out_png)
                                rendered_total += 1
                                rendered_records.append({"file": rel, "page": pno + 1, "kind": "figure", "png": render_path})
                            else:
                                unrendered_candidates += 1
                        else:
                            skipped_non_candidate_pages += 1
                        if fig_mentions or pvals or render_path:
                            pages_info.append(
                                {
                                    "page": pno + 1,
                                    "figures_mentioned": fig_mentions,
                                    "printed_p_values": pvals[:25],
                                    "image_count": img_cnt,
                                    "vector_dot_count_advisory": vec_dots,
                                    "render_png": render_path,
                                }
                            )
                    for fk, ns in _extract_fig_n_map("\n".join(full_pdf_text)).items():
                        pdf_n_by_fig[fk].update(ns)
                    pdf_figures.append({"file": rel, "pages": len(doc), "figure_pages": pages_info})
                doc.close()
            except Exception as exc:
                errors.append(f"figures pdf failed ({rel}): {exc}")

        elif ext == ".pptx":
            try:
                from pptx import Presentation
            except ImportError:
                errors.append("python-pptx not installed")
                continue
            try:
                prs = Presentation(fp)
                slide_texts = []
                for s in prs.slides:
                    for shp in s.shapes:
                        if getattr(shp, "has_text_frame", False):
                            slide_texts.append(shp.text_frame.text)
                for fk, ns in _extract_fig_n_map("\n".join(slide_texts)).items():
                    pptx_n_by_fig[fk].update(ns)
            except Exception as exc:
                errors.append(f"figures pptx failed ({rel}): {exc}")

        elif ext == ".docx":
            try:
                import docx as py_docx

                d = py_docx.Document(fp)
                p_txts, t_ents = _extract_docx_all_text(d)
                doc_text = "\n".join(p_txts + [txt for _, txt in t_ents])
                for fk, ns in _extract_fig_n_map(doc_text).items():
                    docx_n_by_fig[fk].update(ns)
            except Exception:
                pass

    pptx_pdf_n_mismatches = []
    for fk in sorted(set(pdf_n_by_fig).intersection(pptx_n_by_fig)):
        if pdf_n_by_fig[fk] != pptx_n_by_fig[fk]:
            pptx_pdf_n_mismatches.append(
                {
                    "figure": fk,
                    "pdf_n_values": sorted(pdf_n_by_fig[fk]),
                    "pptx_n_values": sorted(pptx_n_by_fig[fk]),
                }
            )

    docx_pdf_n_mismatches = []
    for fk in sorted(set(pdf_n_by_fig).intersection(docx_n_by_fig)):
        if pdf_n_by_fig[fk] != docx_n_by_fig[fk]:
            docx_pdf_n_mismatches.append(
                {
                    "figure": fk,
                    "pdf_n_values": sorted(pdf_n_by_fig[fk]),
                    "docx_n_values": sorted(docx_n_by_fig[fk]),
                }
            )

    fig_incomplete = bool(errors or unrendered_candidates > 0)
    render_batches: list[dict[str, Any]] = []
    for b_idx in range(0, len(rendered_records), batch_size):
        chunk = rendered_records[b_idx : b_idx + batch_size]
        render_batches.append(
            {
                "batch_index": (b_idx // batch_size) + 1,
                "page_count": len(chunk),
                "files": sorted({c["file"] for c in chunk}),
                "items": chunk,
            }
        )
    cur_mfp = manifest.get("manifest_fingerprint") or _manifest_fingerprint(manifest.get("files", []))
    cur_rev = int(manifest.get("manifest_revision", 0))
    index_payload = {
        "schema_version": "3.1",
        "run_id": manifest.get("run_id", ""),
        "manifest_fingerprint": cur_mfp,
        "manifest_revision": cur_rev,
        "generated_at": utcnow_iso(),
        "render_dir": str(render_dir),
        "max_pages_limit": max_pages,
        "batch_size": batch_size,
        "batch_count": len(render_batches),
        "batches": render_batches,
        "rendered_page_count": rendered_total,
        "unrendered_candidate_pages": unrendered_candidates,
        "skipped_non_candidate_pages": skipped_non_candidate_pages,
        "render_capped": unrendered_candidates > 0,
        "render_cap_hint": (
            f"图件页数超出 --max-pages {max_pages} 上限（剩余 {unrendered_candidates} 页未渲染）；请使用 --max-pages 0 取消上限进行分批全量渲染。"
            if unrendered_candidates > 0
            else ""
        ),
        "error_count": len(errors),
        "coverage_incomplete": fig_incomplete,
        "pdf_figures": pdf_figures,
        "western_blot_raw": wb_blots,
        "pptx_pdf_n_mismatches": pptx_pdf_n_mismatches,
        "docx_pdf_n_mismatches": docx_pdf_n_mismatches,
        "errors": errors,
    }
    out_path = run_dir / "figures_index.json"
    atomic_write_json(out_path, index_payload)
    print(
        json.dumps(
            {
                "ok": len(errors) == 0,
                "figures_index_path": str(out_path),
                "rendered_page_count": rendered_total,
                "batch_count": len(render_batches),
                "unrendered_candidate_pages": unrendered_candidates,
                "render_capped": unrendered_candidates > 0,
                "render_cap_hint": index_payload["render_cap_hint"],
                "coverage_incomplete": fig_incomplete,
                "wb_pdf_count": len(wb_blots),
                "pptx_pdf_n_mismatches": len(pptx_pdf_n_mismatches),
                "docx_pdf_n_mismatches": len(docx_pdf_n_mismatches),
                "error_count": len(errors),
            },
            ensure_ascii=False,
        )
    )
    return 0


def _live_hash_map(manifest: dict[str, Any]) -> dict[str, str]:
    """Always compute fresh SHA-256 hashes from disk; strictly honor single_file_mode even if file was deleted."""
    base_dir = Path(manifest["root_dir"])
    target_input = Path(manifest["target_input"])
    if manifest.get("single_file_mode"):
        if target_input.exists() and target_input.is_file():
            rel = manifest.get("single_file_rel") or str(target_input.relative_to(base_dir)).replace("\\", "/")
            return {rel: sha256_file(target_input)}
        return {}
    live: dict[str, str] = {}
    for fp in iter_audit_files(base_dir):
        rel = str(fp.relative_to(base_dir)).replace("\\", "/")
        live[rel] = sha256_file(fp)
    return live


def _read_author_tracking_file(path: Path) -> tuple[list[dict[str, str]], list[str], bool]:
    """Read author-filled .xlsx or .csv tracking sheet (UTF-8 / GB18030 / UTF-16).
    Returns (responses, errors, had_valid_headers).
    """
    ext = path.suffix.lower()
    rows_dicts: list[dict[str, str]] = []
    headers: list[str] = []

    if ext == ".xlsx":
        try:
            import openpyxl

            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            # Always read '核查追踪表' by name (fallback to first sheet containing '疑点编号'), so saving Excel with '填写说明' active NEVER breaks recheck! (fixes P1 #10)
            ws = None
            if "核查追踪表" in wb.sheetnames:
                ws = wb["核查追踪表"]
            else:
                for sn in wb.sheetnames:
                    cand_ws = wb[sn]
                    first_row = next(cand_ws.iter_rows(max_row=1, values_only=True), None)
                    if first_row and any(str(c or "").strip() in {"疑点编号", "编号", "id"} for c in first_row):
                        ws = cand_ws
                        break
                if ws is None:
                    ws = wb.active
            raw_rows = [list(r) for r in ws.iter_rows(values_only=True)]
            wb.close()
            if not raw_rows:
                return [], [], True
            headers = [str(c).strip() if c is not None else "" for c in raw_rows[0]]
            for r in raw_rows[1:]:
                d = {headers[i]: (str(r[i]).strip() if i < len(r) and r[i] is not None else "") for i in range(len(headers)) if headers[i]}
                rows_dicts.append(d)
        except Exception as exc:
            return [], [f"读取追踪表 .xlsx 失败（{path.name}）：{exc}"], False
    else:
        try:
            import io as _io

            raw_text, _, _ = _read_text_with_encoding(path)
            reader = csv.DictReader(_io.StringIO(raw_text))
            headers = [h.strip() for h in (reader.fieldnames or []) if h]
            for r in reader:
                rows_dicts.append({(k or "").strip(): (v or "").strip() for k, v in r.items() if k})
        except Exception as exc:
            return [], [f"读取清单 CSV 失败（{path.name}）：{exc}"], False

    if not headers:
        return [], [], True

    id_cols = {"疑点编号", "编号", "id"}
    resp_cols = {"作者回填状态", "作者处理", "作者说明", "author_status", "author_response"}
    has_id_col = any(h in id_cols for h in headers)
    has_resp_col = any(h in resp_cols for h in headers)
    if not (has_id_col and has_resp_col):
        return (
            [],
            [
                f"追踪清单表头未识别到必需列（需包含「疑点编号」与「作者处理」或「作者回填状态」，当前表头：{headers[:8]}）；"
                "请确认未修改列名后重试。"
            ],
            False,
        )

    responses: list[dict[str, str]] = []
    for row in rows_dicts:
        status_val = (row.get("作者处理") or row.get("作者回填状态") or row.get("author_status") or "").strip()
        note_val = (row.get("作者说明") or "").strip()
        combined = f"{status_val}：{note_val}" if (status_val and note_val) else (status_val or note_val)
        if combined:
            responses.append(
                {
                    "id": (row.get("疑点编号") or row.get("编号") or row.get("id") or "").strip(),
                    "finding_key": (row.get("finding_key") or "").strip(),
                    "run_id": (row.get("run_id") or "").strip(),
                    "location": (row.get("原文具体位置") or row.get("位置") or "").strip(),
                    "prior_verdict": (row.get("判定结论") or row.get("结论") or "").strip(),
                    "author_status": status_val,
                    "author_note": note_val,
                    "author_response": combined,
                }
            )
    return responses, [], True


def cmd_recheck_diff(args: argparse.Namespace) -> int:
    cur_manifest_path = Path(args.manifest).expanduser().resolve()
    cur_manifest = json.loads(cur_manifest_path.read_text(encoding="utf-8"))
    run_dir = Path(args.out).expanduser().resolve() if args.out else cur_manifest_path.parent
    run_dir.mkdir(parents=True, exist_ok=True)

    prev_bundle_path = Path(args.prev_bundle).expanduser().resolve()
    prev_bundle = json.loads(prev_bundle_path.read_text(encoding="utf-8"))

    prev_files: dict[str, str] = {}
    if "manifest_files" in prev_bundle and isinstance(prev_bundle["manifest_files"], list):
        prev_files = {e["rel_path"]: e["sha256"] for e in prev_bundle["manifest_files"]}
    elif "files" in prev_bundle and isinstance(prev_bundle["files"], list):
        prev_files = {e["rel_path"]: e["sha256"] for e in prev_bundle["files"]}
    elif prev_bundle.get("manifest_ref") and Path(prev_bundle["manifest_ref"]).exists():
        pm = json.loads(Path(prev_bundle["manifest_ref"]).read_text(encoding="utf-8"))
        prev_files = {e["rel_path"]: e["sha256"] for e in pm.get("files", [])}

    # Re-hash LIVE files on disk (fixes P1-02: detects updates even without re-running inventory)
    cur_files = _live_hash_map(cur_manifest)

    modified = sorted(k for k in set(prev_files).intersection(cur_files) if prev_files[k] != cur_files[k])
    unchanged = sorted(k for k in set(prev_files).intersection(cur_files) if prev_files[k] == cur_files[k])
    added = sorted(set(cur_files) - set(prev_files))
    removed = sorted(set(prev_files) - set(cur_files))

    author_responses: list[dict[str, str]] = []
    seen_resp_keys: set[str] = set()
    track_inputs: list[Path] = []
    for raw_t in (getattr(args, "csv", ""), getattr(args, "csv2", "")):
        if raw_t and Path(raw_t).expanduser().exists():
            tp = Path(raw_t).expanduser().resolve()
            if tp not in track_inputs:
                track_inputs.append(tp)

    for idx_t, csv_path in enumerate(track_inputs):
        backup_ext = csv_path.suffix.lower() or ".csv"
        suffix_tag = "" if idx_t == 0 else f"_{idx_t + 1}"
        shutil.copy2(csv_path, run_dir / f"author_filled_checklist{suffix_tag}{backup_ext}")
        parsed_resps, parse_errs, hdr_ok = _read_author_tracking_file(csv_path)
        if parse_errs or not hdr_ok:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "; ".join(parse_errs),
                        "csv_header_valid": hdr_ok,
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        for item in parsed_resps:
            rk = item.get("finding_key") or f"{item.get('run_id', '')}:{item.get('id', '')}:{item.get('location', '')}"
            if rk not in seen_resp_keys:
                seen_resp_keys.add(rk)
                author_responses.append(item)

    recheck_payload = {
        "schema_version": "3.0",
        "run_id": cur_manifest.get("run_id", ""),
        "prev_run_id": str(prev_bundle.get("run_id") or ""),
        "generated_at": utcnow_iso(),
        "prev_bundle_path": str(prev_bundle_path),
        "file_diff": {
            "modified": modified,
            "unchanged": unchanged,
            "added": added,
            "removed": removed,
        },
        "prior_findings": prev_bundle.get("findings", []),
        "author_responses": author_responses,
        "user_rebuttal_note": args.note or "",
    }
    out_path = run_dir / "recheck_context.json"
    atomic_write_json(out_path, recheck_payload)
    print(
        json.dumps(
            {
                "ok": True,
                "recheck_context_path": str(out_path),
                "modified_count": len(modified),
                "unchanged_count": len(unchanged),
                "added_count": len(added),
                "removed_count": len(removed),
                "author_response_count": len(author_responses),
                "prior_finding_count": len(recheck_payload["prior_findings"]),
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_refresh_manifest(args: argparse.Namespace) -> int:
    """After author-confirmed edits during interactive rebuttal, snapshot initial baseline and refresh manifest hashes."""
    mpath = Path(args.manifest).expanduser().resolve()
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    run_dir = mpath.parent
    init_path = run_dir / "manifest_initial.json"
    if not init_path.exists():
        atomic_write_json(init_path, manifest)

    base_dir = Path(manifest["root_dir"])
    target_input = Path(manifest["target_input"])
    if manifest.get("single_file_mode"):
        target_files = [target_input] if target_input.exists() and target_input.is_file() else []
    else:
        target_files = iter_audit_files(base_dir)

    entries = []
    total_bytes = 0
    for fp in target_files:
        rel = str(fp.relative_to(base_dir)).replace("\\", "/")
        stat = fp.stat()
        total_bytes += stat.st_size
        entries.append(
            {
                "rel_path": rel,
                "abs_path": str(fp),
                "category": classify_file(rel),
                "ext": fp.suffix.lower(),
                "size_bytes": stat.st_size,
                "mtime_utc": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sha256": sha256_file(fp),
            }
        )
    if not entries:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "refresh-manifest refused: zero auditable files remain in target scope",
                    "manifest_path": str(mpath),
                },
                ensure_ascii=False,
            )
        )
        return 2

    new_mfp = _manifest_fingerprint(entries)
    new_rev = int(manifest.get("manifest_revision", 0)) + 1
    category_counts, active_lanes = _compute_active_lanes(entries)
    readonly_mirror_dir = _build_readonly_mirror(run_dir, entries)
    manifest["files"] = entries
    manifest["file_count"] = len(entries)
    manifest["total_bytes"] = total_bytes
    manifest["category_counts"] = category_counts
    manifest["active_lanes"] = active_lanes
    manifest["manifest_revision"] = new_rev
    manifest["manifest_fingerprint"] = new_mfp
    manifest["readonly_mirror_dir"] = readonly_mirror_dir
    manifest["refreshed_at"] = utcnow_iso()
    atomic_write_json(mpath, manifest)
    _update_run_state(run_dir, manifest_fingerprint=new_mfp, manifest_revision=new_rev, readonly_mirror_dir=readonly_mirror_dir)
    print(
        json.dumps(
            {
                "ok": True,
                "manifest_path": str(mpath),
                "file_count": len(entries),
                "active_lanes": active_lanes,
                "manifest_revision": new_rev,
                "manifest_fingerprint": new_mfp,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _verify_run_ownership_fail_closed(
    run_dir: Path,
    manifest: dict[str, Any],
    expected_run_id: str,
    lock_dir_override: str = "",
    require_active_lock: bool = False,
) -> str | None:
    """Fail-closed ownership check over manifest.root_dir, run_state.json, AND active lock ownership (fixes R5-01 & P1 #7)."""
    root_dir_str = str(manifest.get("root_dir") or "").strip()
    if not root_dir_str:
        return "manifest missing required root_dir"

    rs_path = run_dir / "run_state.json"
    rs_lock_path: Path | None = None
    rs_lock_token = ""
    rs_lock_enabled: bool | None = None
    if rs_path.exists():
        try:
            rs_data = json.loads(rs_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return f"corrupt run_state.json cannot be trusted: {exc}"
        if not isinstance(rs_data, dict):
            return "corrupt run_state.json: expected JSON object"
        if rs_data.get("run_id") != expected_run_id:
            return f"run_state run_id mismatch: expected {expected_run_id!r}, found {rs_data.get('run_id')!r}"
        lp_str = str(rs_data.get("lock_path") or "")
        if lp_str:
            rs_lock_path = Path(lp_str)
        rs_lock_token = str(rs_data.get("lock_token") or "")
        if "lock_enabled" in rs_data:
            rs_lock_enabled = bool(rs_data.get("lock_enabled"))
        elif lp_str or rs_lock_token:
            rs_lock_enabled = True
        else:
            rs_lock_enabled = False
    elif require_active_lock:
        return "missing run_state.json: official publication requires valid run state"

    # ALWAYS check default canonical locks_dir() in addition to run_state.lock_path and any override dir!
    candidate_locks: list[Path] = []
    if rs_lock_path is not None:
        candidate_locks.append(rs_lock_path)
    resolved_root = str(Path(root_dir_str).resolve())
    default_canon = _dir_lock_path(locks_dir(), resolved_root)
    if default_canon not in candidate_locks:
        candidate_locks.append(default_canon)
    if lock_dir_override:
        ov_canon = _dir_lock_path(Path(lock_dir_override).expanduser().resolve(), resolved_root)
        if ov_canon not in candidate_locks:
            candidate_locks.append(ov_canon)

    matched_active_owner = False
    for lp in candidate_locks:
        if not lp.exists():
            continue
        try:
            lk = json.loads(lp.read_text(encoding="utf-8"))
        except Exception as exc:
            return f"corrupt active lock file {lp}: {exc}"
        # Fail closed on ANY incomplete lock payload (missing active/run_id/lock_token/locked_root/manifest_path/run_dir)!
        if not _is_valid_lock_payload(lk):
            return f"corrupt/incomplete lock payload in {lp}"
        if lk.get("active") and not _is_lock_stale(lk):
            if lk.get("run_id") != expected_run_id:
                return f"active directory lock owned by {lk.get('run_id')!r}, not {expected_run_id!r}"
            if rs_lock_token and lk.get("lock_token") != rs_lock_token:
                return f"active directory lock token mismatch for run_id={expected_run_id!r}"
            matched_active_owner = True

    if require_active_lock and rs_lock_enabled is True and not matched_active_owner:
        return f"official export requires active owned directory lock for run_id={expected_run_id!r} (lock missing or expired)"

    return None


def cmd_save_checkpoint(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).expanduser().resolve()
    mpath = run_dir / "manifest.json"
    if not mpath.exists():
        print(json.dumps({"ok": False, "error": f"Manifest missing in run_dir: {run_dir}"}, ensure_ascii=False))
        return 2
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    if manifest.get("run_id") != args.run_id:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Manifest run_id mismatch: expected {args.run_id}, found {manifest.get('run_id')}",
                },
                ensure_ascii=False,
            )
        )
        return 2

    own_err = _verify_run_ownership_fail_closed(run_dir, manifest, args.run_id, getattr(args, "lock_dir", ""))
    if own_err:
        print(json.dumps({"ok": False, "error": own_err}, ensure_ascii=False))
        return 2

    src = Path(args.input).expanduser().resolve()
    data = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        print(json.dumps({"ok": False, "error": "Checkpoint payload must be JSON object"}, ensure_ascii=False))
        return 2

    # Reject cross-run contamination (fixes R2-P0-04)
    existing_rid = data.get("run_id")
    if isinstance(existing_rid, str) and existing_rid.strip() and existing_rid.strip() != args.run_id:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Cross-run checkpoint rejected: payload run_id={existing_rid!r} != {args.run_id!r}",
                },
                ensure_ascii=False,
            )
        )
        return 2

    # Refuse re-binding a checkpoint carrying ANY invalid/mismatched manifest baseline field (fixes R5-03)
    cur_mfp = manifest.get("manifest_fingerprint") or _manifest_fingerprint(manifest.get("files", []))
    cur_rev = int(manifest.get("manifest_revision", 0))
    if "manifest_fingerprint" in data:
        prev_mfp = data["manifest_fingerprint"]
        if not isinstance(prev_mfp, str) or not prev_mfp or prev_mfp != cur_mfp:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"Refusing to rebind checkpoint with invalid/stale manifest_fingerprint {prev_mfp!r} != {cur_mfp[:12]!r}",
                    },
                    ensure_ascii=False,
                )
            )
            return 2
    if "manifest_revision" in data:
        prev_rev = data["manifest_revision"]
        if isinstance(prev_rev, bool) or not isinstance(prev_rev, int) or prev_rev != cur_rev:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"Refusing to rebind checkpoint with invalid/stale manifest_revision {prev_rev!r} != {cur_rev!r}",
                    },
                    ensure_ascii=False,
                )
            )
            return 2

    data["run_id"] = args.run_id
    data["manifest_fingerprint"] = cur_mfp
    data["manifest_revision"] = cur_rev
    data["checkpoint_phase"] = args.phase
    data["saved_at"] = utcnow_iso()
    dest = run_dir / "checkpoint.json"
    atomic_write_json(dest, data)
    _update_run_state(run_dir, status=args.phase.upper(), checkpoint_path=str(dest))
    print(
        json.dumps(
            {
                "ok": True,
                "checkpoint_path": str(dest),
                "run_id": args.run_id,
                "manifest_fingerprint": cur_mfp,
                "manifest_revision": cur_rev,
            },
            ensure_ascii=False,
        )
    )
    return 0


def verify_manifest_integrity(manifest_path: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = Path(manifest["root_dir"])
    expected = {e["rel_path"]: e["sha256"] for e in manifest["files"]}

    current = _live_hash_map(manifest)
    missing = sorted(set(expected) - set(current))
    added = sorted(set(current) - set(expected))
    modified = sorted(k for k in set(expected).intersection(current) if expected[k] != current[k])

    return {
        "ok": (not missing and not added and not modified),
        "checked_files": len(expected),
        "missing": missing,
        "added": added,
        "modified": modified,
        "verified_at": utcnow_iso(),
    }


def cmd_verify_integrity(args: argparse.Namespace) -> int:
    res = verify_manifest_integrity(Path(args.manifest).expanduser().resolve())
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 2


def _clean_prose_md(text: Any) -> str:
    """Clean prose markdown bold markers WITHOUT corrupting math exponents like 2**x + 3**z or x ** 2 + y ** 3."""
    s = "" if text is None else str(text)
    # Require non-whitespace immediately inside **...** and not flanked by digits/math operators
    s = re.sub(
        r"(?<![A-Za-z0-9_])\*\*(?!\s)([^\*\n]+?)(?<!\s)\*\*(?![A-Za-z0-9_])",
        lambda m: m.group(0) if re.search(r"[+\-*/=<>]", m.group(1)) else m.group(1),
        s,
    )
    return s.strip()


def _verbatim_text(text: Any) -> str:
    """Preserve raw values, formulas, and code evidence verbatim (never strip ** or backticks)."""
    return "" if text is None else str(text).strip()


def _validate_findings_payload(
    payload: Any,
    is_partial: bool,
    expected_run_id: str = "",
    expected_manifest_fp: str = "",
    manifest_revision: int = 0,
) -> list[str]:
    errs: list[str] = []
    if not isinstance(payload, dict):
        return ["findings payload must be a JSON object"]
    if not payload:
        return ["empty findings payload {} cannot produce an audit report"]

    # Strict type check on unverified_fallback (reject truthy non-bools like "true" or 1! Fixes N-P1-01)
    if "unverified_fallback" in payload and not isinstance(payload["unverified_fallback"], bool):
        errs.append(f"unverified_fallback must be a boolean, got {type(payload['unverified_fallback']).__name__}")

    # Strict cross-run run_id binding (fixes N-P0-03 & R2-P0-04)
    p_rid = payload.get("run_id")
    if expected_run_id:
        if isinstance(p_rid, str) and p_rid.strip():
            if p_rid.strip() != expected_run_id:
                errs.append(f"cross-run findings rejected: payload run_id={p_rid!r} != manifest run_id={expected_run_id!r}")
        elif not is_partial:
            errs.append(f"official report requires explicit matching run_id={expected_run_id!r}")

    # Strict manifest_fingerprint & manifest_revision binding (fixes R5-03):
    # - Whenever present (even on partial), MUST be valid type and match current manifest.
    # - For official reports (not is_partial), BOTH fields are ALWAYS required (including revision 0!).
    if expected_manifest_fp:
        if "manifest_fingerprint" in payload:
            p_mfp = payload["manifest_fingerprint"]
            if not isinstance(p_mfp, str) or not p_mfp or p_mfp != expected_manifest_fp:
                errs.append(
                    f"stale/invalid manifest_fingerprint rejected: payload={p_mfp!r} != current manifest {expected_manifest_fp[:12]!r}"
                )
        elif not is_partial:
            errs.append("official report requires matching manifest_fingerprint")

    if "manifest_revision" in payload:
        p_rev = payload["manifest_revision"]
        if isinstance(p_rev, bool) or not isinstance(p_rev, int) or p_rev != manifest_revision:
            errs.append(f"stale/invalid manifest_revision rejected: payload={p_rev!r} != current manifest {manifest_revision!r}")
    elif not is_partial:
        errs.append("official report requires matching manifest_revision")

    if "findings" not in payload or not isinstance(payload["findings"], list):
        errs.append("missing required list field: findings")

    if not is_partial:
        # Strict official release gate: must have audit_completed=True, not fallback, and non-empty coverage!
        if payload.get("audit_completed") is not True:
            errs.append("official report requires audit_completed=true")
        if payload.get("unverified_fallback") is True:
            errs.append("official report cannot be exported from unverified_fallback")
        if not isinstance(payload.get("coverage"), list) or len(payload.get("coverage", [])) == 0:
            errs.append("official report requires non-empty coverage list")
        else:
            for c_idx, c_item in enumerate(payload.get("coverage", []), 1):
                if not isinstance(c_item, dict):
                    errs.append(f"coverage #{c_idx} must be an object")
                    continue
                for req_k in ("item", "source_files", "status"):
                    if not isinstance(c_item.get(req_k), str) or not str(c_item.get(req_k) or "").strip():
                        errs.append(f"coverage #{c_idx} missing non-empty string field: {req_k}")

    valid_vstats = {"verified", "unverified"}
    for idx, f in enumerate(payload.get("findings", []), 1):
        if not isinstance(f, dict):
            errs.append(f"finding #{idx} must be an object")
            continue
        verdict = f.get("verdict")
        if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
            errs.append(f"finding #{idx} invalid verdict: {verdict!r}")
        vstat = f.get("verification_status")
        if not is_partial:
            # Official report STRICTLY requires explicit verification_status == "verified" (fixes N-P1-01)
            if vstat != "verified":
                errs.append(f"finding #{idx} must have verification_status='verified' in official report, got {vstat!r}")
        elif vstat is not None and vstat not in valid_vstats:
            errs.append(f"finding #{idx} invalid verification_status: {vstat!r}")
        loc = f.get("location")
        if not isinstance(loc, str) or not loc.strip():
            errs.append(f"finding #{idx} missing non-empty string location")
        ev = f.get("evidence")
        if not isinstance(ev, str) or not ev.strip():
            errs.append(f"finding #{idx} missing non-empty string evidence")
    return errs


def _compute_finding_key(f: dict[str, Any]) -> str:
    """Stable content-based fingerprint so author replies NEVER collide across runs or same-location findings (fixes P0-2 & P2)."""
    def _norm(val: Any) -> str:
        return re.sub(r"\s+", " ", str(val or "").strip().lower())

    ov = _norm(f.get("original_value"))
    desc = _norm(f.get("description"))[:80]
    raw = f"{_norm(f.get('category'))}|{_norm(f.get('location'))}|{ov}|{desc}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _escape_csv_cell(val: Any) -> str:
    """Prevent Excel formula execution / CSV injection on cells starting with =, +, @, or non-numeric - (fixes P0-7)."""
    s = "" if val is None else str(val)
    if not s:
        return s
    if s[0] in ("=", "+", "@"):
        return "'" + s
    if s[0] == "-" and not re.match(r"^-\d+(?:\.\d+)?(?:[eE][+-]?\d+)?%?$", s.strip()):
        return "'" + s
    return s


def _normalize_finding_ids(findings: list[dict[str, Any]], unverified_fallback: bool) -> list[dict[str, Any]]:
    """Assign collision-free canonical sequential IDs AND stable finding_key ONCE before writing DOCX/XLSX/CSV/Bundle."""
    used_ids: set[str] = set()
    # First reserve valid unique existing IDs
    prepared: list[dict[str, Any]] = []
    for raw in findings:
        f = dict(raw)
        # Fallback ALWAYS forces unverified; missing/unknown status defaults to unverified (never silently verified! Fixes N-P1-01)
        raw_vstat = f.get("verification_status")
        vstat = "unverified" if unverified_fallback else ("verified" if raw_vstat == "verified" else "unverified")
        f["verification_status"] = vstat
        f["finding_key"] = str(f.get("finding_key") or "").strip() or _compute_finding_key(f)
        existing_id = f.get("id")
        if isinstance(existing_id, str) and existing_id.strip() and existing_id.strip() not in used_ids:
            cid = existing_id.strip()
            used_ids.add(cid)
            f["id"] = cid
        else:
            f["id"] = ""
        prepared.append(f)

    a_seq = 0
    p_seq = 0
    u_seq = 0
    for f in prepared:
        if f["id"]:
            continue
        if f["verification_status"] != "verified":
            while True:
                u_seq += 1
                cand = f"U-{u_seq:02d}"
                if cand not in used_ids:
                    f["id"] = cand
                    used_ids.add(cand)
                    break
        elif f.get("verdict") in ("确认错误", "确认不一致"):
            while True:
                a_seq += 1
                cand = f"A-{a_seq:02d}"
                if cand not in used_ids:
                    f["id"] = cand
                    used_ids.add(cand)
                    break
        else:
            while True:
                p_seq += 1
                cand = f"P-{p_seq:02d}"
                if cand not in used_ids:
                    f["id"] = cand
                    used_ids.add(cand)
                    break
    return prepared


def _set_cell_shading(cell: Any, fill_hex: str) -> None:
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_run_cjk_font(run: Any, font_name: str = "PingFang SC") -> None:
    from docx.oxml.ns import qn

    run.font.name = "Calibri"
    rpr = run._r.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        from docx.oxml import OxmlElement

        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:eastAsia"), font_name)


def _add_styled_table(
    doc: Any,
    headers: list[str],
    rows: list[list[str]],
    verbatim_cols: set[int] | None = None,
    col_widths_cm: list[float] | None = None,
    severity_col: int | None = None,
) -> None:
    from docx.oxml import OxmlElement
    from docx.shared import Cm, Pt, RGBColor

    vcols = verbatim_cols or set()
    tbl = doc.add_table(rows=1, cols=len(headers))
    tbl.style = "Table Grid"
    tbl.autofit = False

    # Repeat header row across page breaks (`w:tblHeader`)
    tr_pr = tbl.rows[0]._tr.get_or_add_trPr()
    tr_pr.append(OxmlElement("w:tblHeader"))

    hdr_cells = tbl.rows[0].cells
    for i, h in enumerate(headers):
        if col_widths_cm and i < len(col_widths_cm):
            hdr_cells[i].width = Cm(col_widths_cm[i])
        hdr_cells[i].text = _clean_prose_md(h)
        _set_cell_shading(hdr_cells[i], "1F3864")
        for p in hdr_cells[i].paragraphs:
            for r in p.runs:
                r.bold = True
                r.font.size = Pt(9.0)
                r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                _set_run_cjk_font(r)

    sev_fills = {"高": ("FCE4D6", RGBColor(0xB0, 0x00, 0x20)), "中": ("FFF2CC", RGBColor(0x8A, 0x5A, 0x00)), "低": ("E2EFDA", RGBColor(0x1E, 0x6B, 0x2F))}
    for r_idx, row_vals in enumerate(rows):
        cells = tbl.add_row().cells
        for i, val in enumerate(row_vals):
            if col_widths_cm and i < len(col_widths_cm):
                cells[i].width = Cm(col_widths_cm[i])
            txt = _verbatim_text(val) if i in vcols else _clean_prose_md(val)
            cells[i].text = txt
            if severity_col is not None and i == severity_col:
                for sk, (sfill, srgb) in sev_fills.items():
                    if sk in txt:
                        _set_cell_shading(cells[i], sfill)
                        for p in cells[i].paragraphs:
                            for r in p.runs:
                                r.bold = True
                                r.font.color.rgb = srgb
                                r.font.size = Pt(8.5)
                                _set_run_cjk_font(r)
                        break
                else:
                    for p in cells[i].paragraphs:
                        for r in p.runs:
                            r.font.size = Pt(8.5)
                            _set_run_cjk_font(r)
            else:
                if r_idx % 2 == 1:
                    _set_cell_shading(cells[i], "F8FAFC")
                for p in cells[i].paragraphs:
                    for r in p.runs:
                        r.font.size = Pt(8.5)
                        _set_run_cjk_font(r)


def _add_page_number_footer(section: Any) -> None:
    """Add centered A4 footer with OOXML PAGE / NUMPAGES fields: 第 X 页 / 共 Y 页."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    footer = section.footer
    p = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER

    def _add_field(field_name: str) -> None:
        r_begin = p.add_run()
        r_begin.font.size = Pt(8.5)
        r_begin.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        fld_b = OxmlElement("w:fldChar")
        fld_b.set(qn("w:fldCharType"), "begin")
        r_begin._r.append(fld_b)

        r_instr = p.add_run()
        r_instr.font.size = Pt(8.5)
        instr = OxmlElement("w:instrText")
        instr.set(qn("xml:space"), "preserve")
        instr.text = f" {field_name} "
        r_instr._r.append(instr)

        r_sep = p.add_run()
        fld_s = OxmlElement("w:fldChar")
        fld_s.set(qn("w:fldCharType"), "separate")
        r_sep._r.append(fld_s)

        r_end = p.add_run()
        fld_e = OxmlElement("w:fldChar")
        fld_e.set(qn("w:fldCharType"), "end")
        r_end._r.append(fld_e)

    def _add_txt(text: str) -> None:
        r = p.add_run(text)
        r.font.size = Pt(8.5)
        r.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        _set_run_cjk_font(r)

    _add_txt("第 ")
    _add_field("PAGE")
    _add_txt(" 页 / 共 ")
    _add_field("NUMPAGES")
    _add_txt(" 页")


def _build_tracking_xlsx(
    dest_path: Path,
    findings: list[dict[str, Any]],
    run_id: str,
    author_resp_by_key: dict[str, dict[str, Any]],
    is_partial: bool = False,
) -> None:
    """Build structured Excel tracking sheet with dropdown validation, severity colors, frozen ID/status cols, hidden keys & guidance tab."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "核查追踪表"

    headers = [
        "疑点编号",
        "复核状态",
        "严重级别",
        "判定结论",
        "审查类别",
        "原文具体位置",
        "原始数值或原文内容",
        "矛盾描述",
        "证据及独立计算过程",
        "建议核查或纠正事项",
        "作者处理",
        "作者说明",
        "finding_key",
        "run_id",
    ]
    ws.append(headers)
    hdr_fill = PatternFill("solid", fgColor="1F3864")
    author_hdr_fill = PatternFill("solid", fgColor="2F5597")
    hdr_font = Font(name="PingFang SC", size=10, bold=True, color="FFFFFF")
    for ci in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=ci)
        cell.fill = author_hdr_fill if ci in (11, 12) else hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    sev_fills = {
        "高": PatternFill("solid", fgColor="FCE4D6"),
        "中": PatternFill("solid", fgColor="FFF2CC"),
        "低": PatternFill("solid", fgColor="E2EFDA"),
    }
    vstat_zh = {"verified": "已复核", "unverified": "待复核"}

    for f in findings:
        fkey = f["finding_key"]
        ar = author_resp_by_key.get(fkey) or {}
        a_stat = str(ar.get("author_status") or "")
        a_note = str(ar.get("author_note") or "")
        if not a_stat and not a_note and ar.get("author_response"):
            a_stat = str(ar["author_response"])
        row_vals = [
            f["id"],
            vstat_zh.get(f["verification_status"], f["verification_status"]),
            f.get("severity", "中"),
            f.get("verdict", ""),
            f.get("category", ""),
            _verbatim_text(f.get("location", "")),
            _verbatim_text(f.get("original_value", "")),
            _clean_prose_md(f.get("description", "")),
            _verbatim_text(f.get("evidence", "")),
            _clean_prose_md(f.get("suggestion", "")),
            a_stat,
            a_note,
            fkey,
            run_id,
        ]
        r_num = ws.max_row + 1
        for ci, val in enumerate(row_vals, 1):
            c = ws.cell(row=r_num, column=ci)
            c.value = "" if val is None else str(val)
            # Force literal string type so values like '=C5/3' or '=HYPERLINK(...)' NEVER execute as Excel formulas (fixes P1-3)
            c.data_type = "s"
            c.font = Font(name="PingFang SC", size=9.5)
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if ci == 3 and row_vals[2] in sev_fills:
                c.fill = sev_fills[row_vals[2]]

    # Freeze row 1 + columns A–D (ID, status, severity, verdict) so filling K/L always keeps row context visible!
    ws.freeze_panes = "E2"
    # Extend auto_filter through hidden identity columns M/N so sorting NEVER desyncs finding_key/run_id! (fixes P1 #10)
    ws.auto_filter.ref = f"A1:N{max(ws.max_row, 2)}"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    dv = DataValidation(type="list", formula1='"已修正,有异议,需补原始数据,暂不处理"', allow_blank=True)
    ws.add_data_validation(dv)
    dv.add(f"K2:K{max(ws.max_row + 50, 100)}")

    col_widths = {
        "A": 10, "B": 10, "C": 9, "D": 15, "E": 14,
        "F": 26, "G": 22, "H": 34, "I": 38, "J": 28,
        "K": 16, "L": 28, "M": 16, "N": 24,
    }
    for col_l, w in col_widths.items():
        ws.column_dimensions[col_l].width = w
    # Hide internal tracking keys (finding_key & run_id) so sheet stays clean for authors
    ws.column_dimensions["M"].hidden = True
    ws.column_dimensions["N"].hidden = True

    # Dedicated guidance sheet for authors
    ws_help = wb.create_sheet("填写说明")
    step4_txt = (
        "修改原稿/Source Data 并保存本草稿表后，直接在当前 SiSu 交互会话运行：/workflow resume audit 即可继续完成终稿（切勿在锁未释放时重开新 /audit）。"
        if is_partial
        else "修改原稿/Source Data 并保存本表后，在 SiSu CLI 运行：/audit --recheck \"<论文目录或文件>\" 即可自动比对改动并重核。"
    )
    guide_rows = [
        ("步骤", "操作说明"),
        ("1. 填写作者处理（K 列）", "点击「核查追踪表」K 列单元格下拉菜单，选择：已修正 / 有异议 / 需补原始数据 / 暂不处理。"),
        ("2. 填写作者说明（L 列）", "简要注明修改位置、统计口径依据（如单尾检验原因）或原始文件补充说明。"),
        ("3. 切勿改动隐藏列（M/N 列）", "M 列（finding_key）与 N 列（run_id）用于跨轮精准对齐回填记录，请勿删除或改写。"),
        ("4. 修订后复核方式", step4_txt),
        ("5. 视图提示", "首行与左侧 A–D 列已冻结，向右滚动填写 K/L 列时始终可见问题编号、级别与结论。"),
    ]
    for r_i, (k_txt, v_txt) in enumerate(guide_rows, 1):
        c1 = ws_help.cell(row=r_i, column=1, value=k_txt)
        c2 = ws_help.cell(row=r_i, column=2, value=v_txt)
        c1.data_type = "s"
        c2.data_type = "s"
        if r_i == 1:
            c1.fill = hdr_fill
            c2.fill = hdr_fill
            c1.font = hdr_font
            c2.font = hdr_font
        else:
            c1.font = Font(name="PingFang SC", size=10, bold=True)
            c2.font = Font(name="PingFang SC", size=10)
        c1.alignment = Alignment(vertical="top", wrap_text=True)
        c2.alignment = Alignment(vertical="top", wrap_text=True)
    ws_help.column_dimensions["A"].width = 28
    ws_help.column_dimensions["B"].width = 76
    ws_help.freeze_panes = "A2"

    wb.save(dest_path)


def _count_guard_blocks(run_dir: Path) -> int:
    gp = run_dir / "guard.log.jsonl"
    if not gp.exists():
        return 0
    try:
        return sum(1 for ln in gp.read_text(encoding="utf-8").splitlines() if ln.strip())
    except Exception:
        return 0


def _collect_unaddressed_deterministic_hits(
    run_dir: Path,
    manifest: dict[str, Any],
    findings: list[dict[str, Any]],
    retracted_notes: list[str],
) -> list[str]:
    """Verify EVERY deterministic scan/lineage/figure hit is explicitly accounted for in either `findings`
    or `retracted_notes` by matching BOTH exact file/sample identity AND hit category (fixes R4 P0-1 & P1-1!).
    """
    run_id = str(manifest.get("run_id") or "")
    cur_mfp = str(manifest.get("manifest_fingerprint") or "")
    cur_rev = int(manifest.get("manifest_revision", 0))

    # Build normalized per-record text blobs with source kind ('finding' vs 'retraction') so bare keyword-stuffing
    # retraction strings without adjudication rationale can NEVER silently clear deterministic hits (fixes Round-2 P0!)
    evidence_records: list[tuple[str, bool]] = []
    _retract_rationale_re = re.compile(
        r"(?:撤回|核对|核实|误报|并非|合理|正常|单尾|不同检验族|允许|已确认|说明|原因|解释|非错误|retract|verif|explain|reason|valid|false\s+positive|intentional|expected|one[\s-]*tailed|legitimate|confirmed|benign)",
        re.I,
    )
    for f in findings or []:
        if isinstance(f, dict):
            blob = " ".join(
                str(f.get(k) or "")
                for k in ("category", "location", "original_value", "description", "evidence", "suggestion")
            ).lower()
            if blob.strip():
                evidence_records.append((blob, True))
    for rn in retracted_notes or []:
        s = str(rn or "").strip().lower()
        if s and _retract_rationale_re.search(s):
            evidence_records.append((s, False))

    _all_rel = [str(e.get("rel_path") or "").lower() for e in manifest.get("files", [])]
    _prefixes = sorted(
        {
            p.rstrip("/") + "/"
            for p in (
                str(manifest.get("root_dir") or "").lower(),
                str(manifest.get("readonly_mirror_dir") or "").lower(),
            )
            if p
        },
        key=len,
        reverse=True,
    )

    def _normalize_rec_paths(rec: str) -> str:
        s = rec
        for pref in _prefixes:
            s = s.replace(pref, " ")
        return s

    def _bounded(tok: str, rec: str) -> bool:
        """Exact token boundary check (prevents 'A.xlsx' matching 'DEG_A.xlsx', 'C100' matching 'C1000', 'grim' matching 'grimmer')."""
        return re.search(r"(?<![a-z0-9_.\-/])" + re.escape(tok) + r"(?![a-z0-9_\-]|\.[a-z0-9])", rec) is not None

    def _match_tok(tok: str, body: str) -> bool:
        t = tok.lower().strip()
        if not t:
            return False
        # Use strict token boundaries for ALL ASCII-alphanumeric tokens so 'grim' never matches 'grimmer' and 'c100' never matches 'c1000'!
        if re.fullmatch(r"[a-z0-9_.\-]+", t):
            return _bounded(t, body)
        return t in body

    def _strip_names(rec: str) -> str:
        """Strip manifest filenames before matching hit-kind keywords so 'DEG_FDR.xlsx' / 'Mean_table.xlsx' never self-clear!"""
        s = rec
        for nm in sorted({x for r in _all_rel for x in (r, Path(r).name) if x}, key=len, reverse=True):
            s = s.replace(nm, " ")
        return s

    def _is_accounted(
        id_tokens: list[str],
        kind_tokens: list[str],
        unit: str = "",
        siblings: list[str] | None = None,
        required_tokens: list[str] | None = None,
        second_id_tokens: list[str] | None = None,
    ) -> bool:
        """A hit is accounted ONLY if ONE single finding/reasoned-retraction record simultaneously matches:
        - exact-boundary file/identity token (and optional second_id_tokens for cross-file checks like log-rank),
        - specific bounded detector kind token outside stripped filenames,
        - EVERY required specificity token (e.g. sheet + coord, or offending accession/cell-line value),
        - AND does not restrict itself to a different sibling unit (sheet/coord/location/sample)!"""
        clean_ids = [t.lower() for t in id_tokens if t and len(t.strip()) >= 2]
        clean_ids2 = [t.lower() for t in (second_id_tokens or []) if t and len(t.strip()) >= 2]
        clean_kinds = [t.lower() for t in kind_tokens if t]
        clean_reqs = [t.lower() for t in (required_tokens or []) if t and t.strip()]
        for raw_rec, _is_finding in evidence_records:
            rec = _normalize_rec_paths(raw_rec)
            if not any(_bounded(tok, rec) for tok in clean_ids):
                continue
            if clean_ids2 and not any(_bounded(tok, rec) for tok in clean_ids2):
                continue
            body = _strip_names(rec)
            if not any(_match_tok(tok, body) for tok in clean_kinds):
                continue
            if clean_reqs and not all(_match_tok(req, body) for req in clean_reqs):
                continue
            named = [u for u in (siblings or []) if u and _match_tok(u.lower(), body)]
            if named and unit and unit not in named:
                continue
            return True
        return False

    def _file_tokens(rel_path: str) -> list[str]:
        if not rel_path:
            return []
        toks = [rel_path]
        bn = Path(rel_path).name
        # Only allow bare basename when unique across manifest (duplicate basenames like s1/DEG.xlsx vs s2/DEG.xlsx require rel_path!)
        if bn and bn != rel_path and sum(1 for r in _all_rel if Path(r).name == bn.lower()) <= 1:
            toks.append(bn)
        return toks

    def _load_matching(fname: str) -> dict[str, Any] | None:
        fp = run_dir / fname
        if not fp.exists():
            return None
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(d, dict):
            return None
        if fname == "scan_summary.json" and (str(d.get("schema_version") or "") < "3.2" or not d.get("detector_version")):
            return None
        if run_id and d.get("run_id") != run_id:
            return None
        if cur_mfp and d.get("manifest_fingerprint") != cur_mfp:
            return None
        if d.get("manifest_revision") != cur_rev:
            return None
        return d

    unaddressed: list[str] = []
    scan = _load_matching("scan_summary.json")
    if scan:
        tab = scan.get("tabular") or {}
        fdr_list = tab.get("fdr_lt_p_violations") or []
        fdr_total = int(tab.get("fdr_lt_p_violations_total") or len(fdr_list))
        for v in fdr_list:
            fn = str(v.get("file") or "")
            sh_nm = str(v.get("sheet") or "")
            sh_sibs = [str(x.get("sheet") or "") for x in fdr_list if x.get("file") == fn]
            if not _is_accounted(_file_tokens(fn), ["fdr", "padj", "p.adjust", "adj.p", "校正p", "qval"], sh_nm, sh_sibs):
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} 检出 {v.get('violation_count', 1)} 处 FDR < 原始 P 值违背")
        if fdr_total > len(fdr_list):
            unaddressed.append(f"确定性扫描命中截断提醒：FDR < P 违背共 {fdr_total} 项（仅展示前 {len(fdr_list)} 项），存在未完整展示的违背项")

        mean_list = tab.get("summary_recompute_mismatches") or []
        mean_total = int(tab.get("summary_recompute_mismatches_total") or len(mean_list))
        for m in mean_list:
            fn = str(m.get("file") or "")
            sh_nm = str(m.get("sheet") or "")
            coord = str(m.get("coord") or "")
            same_sh_coords = [str(x.get("coord") or "") for x in mean_list if x.get("file") == fn and x.get("sheet") == sh_nm and x.get("coord")]
            sh_sibs = [str(x.get("sheet") or "") for x in mean_list if x.get("file") == fn]
            # Per-coord disposition when multiple mean mismatches exist on the same sheet (fixes P0 #1!)
            if len(same_sh_coords) > 1 and coord:
                ok_mean = _is_accounted(_file_tokens(fn), [coord.lower()], sh_nm, sh_sibs) and _is_accounted(_file_tokens(fn), ["均值", "mean", "平均", coord.lower()], coord, same_sh_coords)
            else:
                ok_mean = _is_accounted(_file_tokens(fn), ["均值", "mean", "平均", coord.lower()], sh_nm, sh_sibs)
            if not ok_mean:
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} {coord} 存在硬编码均值重算偏差")
        if mean_total > len(mean_list):
            unaddressed.append(f"确定性扫描命中截断提醒：硬编码均值重算偏差共 {mean_total} 项（仅展示前 {len(mean_list)} 项），存在未完整展示的异常项")

        f100_tab_list = tab.get("factor100_suspects") or []
        f100_tab_total = int(tab.get("factor100_suspects_total") or len(f100_tab_list))
        for item in f100_tab_list:
            fn = str(item.get("file") or "")
            sh_nm = str(item.get("sheet") or "")
            coord = str(item.get("coord") or "")
            same_sh_coords = [str(x.get("coord") or "") for x in f100_tab_list if x.get("file") == fn and x.get("sheet") == sh_nm and x.get("coord")]
            sh_sibs = [str(x.get("sheet") or "") for x in f100_tab_list if x.get("file") == fn]
            if len(same_sh_coords) > 1 and coord:
                ok_f100 = _is_accounted(_file_tokens(fn), [coord.lower()], sh_nm, sh_sibs) and _is_accounted(_file_tokens(fn), ["×100", "x100", "100倍", "÷100", "/100", "量纲", "factor100", "百分比", coord.lower()], coord, same_sh_coords)
            else:
                ok_f100 = _is_accounted(_file_tokens(fn), ["×100", "x100", "100倍", "÷100", "/100", "量纲", "factor100", "百分比", coord.lower()], sh_nm, sh_sibs)
            if not ok_f100:
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} {coord} 存在疑似 ×100/÷100 百分比量纲异常（原值={item.get('value')}）")
        if f100_tab_total > len(f100_tab_list):
            unaddressed.append(f"确定性扫描命中截断提醒：百分比 ×100/÷100 量纲异常共 {f100_tab_total} 项（仅展示前 {len(f100_tab_list)} 项），存在未完整展示的异常项")

        # PR 2 hardened per-hit accounting: ONE single record must match file + sheet + bounded coord/value + bounded detector kind! (fixes Round-2 P0!)
        surv_errs = tab.get("survival_domain_errors") or []
        surv_total = int(tab.get("survival_domain_errors_total") or len(surv_errs))
        for se in surv_errs:
            fn, sh_nm, coord = str(se.get("file") or ""), str(se.get("sheet") or ""), str(se.get("coord") or "")
            reqs = [x for x in (sh_nm, coord) if x]
            if not _is_accounted(_file_tokens(fn), ["event", "生存", "负", "survival", "day", "censored"], required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} {coord} 存在生存数据域值异常（{se.get('detail', '')}）")
        if surv_total > len(surv_errs):
            unaddressed.append(f"确定性扫描命中截断提醒：生存数据域值异常共 {surv_total} 项（仅展示前 {len(surv_errs)} 项）")

        pc_errs = tab.get("percent_closure_errors") or []
        pc_total = int(tab.get("percent_closure_errors_total") or len(pc_errs))
        for pc in pc_errs:
            fn, sh_nm, coord = str(pc.get("file") or ""), str(pc.get("sheet") or ""), str(pc.get("coord") or "")
            row_tok = str(pc.get("row") or "")
            reqs = [x for x in (sh_nm,) if x]
            row_sibs = [str(x.get("coord") or "") for x in pc_errs if x.get("file") == fn and x.get("sheet") == sh_nm and x.get("coord")]
            if len(row_sibs) > 1 and coord:
                reqs.append(coord)
            elif row_tok:
                # At minimum match either coord ('Row 5') or sum_pct when unique
                pass
            if not _is_accounted(_file_tokens(fn), ["100%", "合计", "总和", "closure", "流式", "百分比"], coord, row_sibs, required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} {coord} 百分比合计偏离 100%（合计={pc.get('sum_pct')}%）")
        if pc_total > len(pc_errs):
            unaddressed.append(f"确定性扫描命中截断提醒：百分比闭合异常共 {pc_total} 项（仅展示前 {len(pc_errs)} 项）")

        qp_errs = tab.get("qpcr_ddct_errors") or []
        qp_total = int(tab.get("qpcr_ddct_errors_total") or len(qp_errs))
        for qp in qp_errs:
            fn, sh_nm, coord = str(qp.get("file") or ""), str(qp.get("sheet") or ""), str(qp.get("coord") or "")
            reqs = [x for x in (sh_nm, coord) if x]
            if not _is_accounted(_file_tokens(fn), ["ddct", "qpcr", "2^-", "fold", "方向", "ΔΔct"], required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} {coord} qPCR 2^-ΔΔCt 数值/方向异常（原值={qp.get('reported_fc')}, 应为={qp.get('expected_2_neg_ddct')}）")
        if qp_total > len(qp_errs):
            unaddressed.append(f"确定性扫描命中截断提醒：qPCR 2^-ΔΔCt 异常共 {qp_total} 项（仅展示前 {len(qp_errs)} 项）")

        wb_errs = tab.get("wb_ratio_errors") or []
        wb_total = int(tab.get("wb_ratio_errors_total") or len(wb_errs))
        for wr in wb_errs:
            fn, sh_nm, coord = str(wr.get("file") or ""), str(wr.get("sheet") or ""), str(wr.get("coord") or "")
            reqs = [x for x in (sh_nm, coord) if x]
            if not _is_accounted(_file_tokens(fn), ["比值", "ratio", "灰度", "wb", "actin", "gapdh"], required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} {coord} 灰度比值（{wr.get('ratio_col')}）与原始列不符（原值={wr.get('reported_ratio')}, 应为={wr.get('expected_ratio')}）")
        if wb_total > len(wb_errs):
            unaddressed.append(f"确定性扫描命中截断提醒：灰度比值异常共 {wb_total} 项（仅展示前 {len(wb_errs)} 项）")

        sd_errs = tab.get("sd_sem_errors") or []
        sd_total = int(tab.get("sd_sem_errors_total") or len(sd_errs))
        for sd_e in sd_errs:
            fn, sh_nm, coord = str(sd_e.get("file") or ""), str(sd_e.get("sheet") or ""), str(sd_e.get("coord") or "")
            reqs = [x for x in (sh_nm, coord) if x]
            if not _is_accounted(_file_tokens(fn), ["sd", "sem", "标准差", "标准误"], required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{fn} / {sh_nm} {coord} 存在 {sd_e.get('kind')}（原值={sd_e.get('reported_value')}, SD={sd_e.get('recomputed_sd')}, SEM={sd_e.get('recomputed_sem')}）")
        if sd_total > len(sd_errs):
            unaddressed.append(f"确定性扫描命中截断提醒：SD/SEM 偏差共 {sd_total} 项（仅展示前 {len(sd_errs)} 项）")

        docs = scan.get("documents") or {}
        st_list = docs.get("statcheck_inconsistencies") or []
        for st in st_list:
            fn = str(st.get("file") or "")
            snip = str(st.get("snippet") or "")
            loc_raw = str(st.get("location") or "")
            # Extract sub-location tag like 'Table 1 R2' or 'p.2' when present so Table 1 R1 NEVER clears Table 1 R2!
            m_tag = re.search(r"\(([^)]+)\)\s*$", loc_raw)
            sub_loc = m_tag.group(1) if m_tag else ""
            reqs = [sub_loc] if sub_loc else []
            if not _is_accounted(_file_tokens(fn), ["statcheck", "t(", "f(", "χ2", "chi2", "r(", "p值", "p =", "p=", snip[:24].lower()], required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{loc_raw or fn} 存在 StatCheck 统计检验 P 值不一致（{snip}）")
        if int(docs.get("statcheck_inconsistencies_total") or len(st_list)) > len(st_list):
            unaddressed.append("确定性扫描命中截断提醒：StatCheck 命中存在未完整展示项")

        grim_list = docs.get("grim_inconsistencies") or []
        for gr in grim_list:
            fn = str(gr.get("file") or "")
            m_val = str(gr.get("reported_mean") or "")
            if not _is_accounted(_file_tokens(fn), ["grim", "整数均值"], required_tokens=[m_val] if len(grim_list) > 1 and m_val else []):
                unaddressed.append(f"确定性扫描未处置命中：{gr.get('location') or fn} 存在 GRIM 整数均值不可能值（mean={m_val}, n={gr.get('n')}）")
        if int(docs.get("grim_inconsistencies_total") or len(grim_list)) > len(grim_list):
            unaddressed.append("确定性扫描命中截断提醒：GRIM 命中存在未完整展示项")

        gmr_list = docs.get("grimmer_inconsistencies") or []
        for gmr in gmr_list:
            fn = str(gmr.get("file") or "")
            sd_val = str(gmr.get("reported_sd") or "")
            if not _is_accounted(_file_tokens(fn), ["grimmer", "整数标准差"], required_tokens=[sd_val] if sd_val else []):
                unaddressed.append(f"确定性扫描未处置命中：{gmr.get('location') or fn} 存在 GRIMMER 整数均值/SD 不可能组合（{gmr.get('reported_mean')}±{sd_val}, n={gmr.get('n')}）")
        if int(docs.get("grimmer_inconsistencies_total") or len(gmr_list)) > len(gmr_list):
            unaddressed.append("确定性扫描命中截断提醒：GRIMMER 命中存在未完整展示项")

        spr_list = docs.get("sprite_inconsistencies") or []
        for spr in spr_list:
            fn = str(spr.get("file") or "")
            sd_val = str(spr.get("reported_sd") or "")
            m_val = str(spr.get("reported_mean") or "")
            req_t = [m_val] if spr.get("kind") == "mean_out_of_scale" else ([sd_val] if sd_val else [])
            if not _is_accounted(_file_tokens(fn), ["sprite", "量表上限", "量表越界", "sd超界"], required_tokens=req_t):
                unaddressed.append(f"确定性扫描未处置命中：{spr.get('location') or fn} 存在 SPRITE 量表越界（{m_val}±{sd_val}, 量表 {spr.get('scale')}）")
        if int(docs.get("sprite_inconsistencies_total") or len(spr_list)) > len(spr_list):
            unaddressed.append("确定性扫描命中截断提醒：SPRITE 命中存在未完整展示项")

        lrm_list = docs.get("logrank_p_mismatches") or []
        for lrm in lrm_list:
            fn = str(lrm.get("manuscript_file") or "")
            sfn = str(lrm.get("source_file") or "")
            sh_nm = str(lrm.get("sheet") or "")
            if not _is_accounted(
                _file_tokens(fn),
                ["log-rank", "logrank", "生存"],
                second_id_tokens=_file_tokens(sfn),
                required_tokens=[sh_nm] if sh_nm else [],
            ):
                unaddressed.append(f"确定性扫描未处置命中：{fn} 与 {sfn}（{sh_nm}）的 log-rank P 值不符（正文={lrm.get('reported_p')}, 重算={lrm.get('recomputed_logrank_p')}）")
        if int(docs.get("logrank_p_mismatches_total") or len(lrm_list)) > len(lrm_list):
            unaddressed.append("确定性扫描命中截断提醒：log-rank P 值不一致存在未完整展示项")

        doc_acc = docs.get("accession_format_errors") or []
        tab_acc = tab.get("table_accession_errors") or []
        for ae in list(doc_acc) + list(tab_acc):
            fn = str(ae.get("file") or "")
            val = str(ae.get("value") or "")
            k_nm = str(ae.get("kind") or "").lower()
            # MUST cite exact offending accession value + matching kind so 'RRID' NEVER clears 'GEO' or 'NCT'!
            if not _is_accounted(_file_tokens(fn), [k_nm, "登录号", "注册号", "rrid", "格式"], required_tokens=[val] if val else []):
                unaddressed.append(f"确定性扫描未处置命中：{ae.get('location') or fn} 存在 {ae.get('kind')} 格式异常（{val}：{ae.get('reason')}）")
        if int(docs.get("accession_format_errors_total") or len(doc_acc)) > len(doc_acc) or int(tab.get("table_accession_errors_total") or len(tab_acc)) > len(tab_acc):
            unaddressed.append("确定性扫描命中截断提醒：登录号/RRID 格式异常存在未完整展示项")

        doc_pr = docs.get("primer_iupac_errors") or []
        tab_pr = tab.get("table_primer_errors") or []
        for pe in list(doc_pr) + list(tab_pr):
            fn = str(pe.get("file") or "")
            seq_s = str(pe.get("sequence") or "")
            m_tag = re.search(r"\(([^)]+)\)\s*$", str(pe.get("location") or ""))
            reqs = [m_tag.group(1)] if m_tag else ([seq_s[:16]] if len(doc_pr) + len(tab_pr) > 1 and seq_s else [])
            if not _is_accounted(_file_tokens(fn), ["primer", "引物", "碱基", "iupac"], required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{pe.get('location') or fn} 存在引物/寡核苷酸非法碱基（{seq_s}，非法字符={pe.get('invalid_chars')}）")
        if int(docs.get("primer_iupac_errors_total") or len(doc_pr)) > len(doc_pr) or int(tab.get("table_primer_errors_total") or len(tab_pr)) > len(tab_pr):
            unaddressed.append("确定性扫描命中截断提醒：引物非法碱基异常存在未完整展示项")

        doc_cl = docs.get("cell_line_watchlist_hits") or []
        tab_cl = tab.get("table_cell_line_hits") or []
        for cl in list(doc_cl) + list(tab_cl):
            fn = str(cl.get("file") or "")
            cl_name = str(cl.get("cell_line") or "")
            m_tag = re.search(r"\(([^)]+)\)\s*$", str(cl.get("location") or ""))
            reqs = [cl_name] + ([m_tag.group(1)] if m_tag and len(doc_cl) + len(tab_cl) > 1 else [])
            if not _is_accounted(_file_tokens(fn), ["细胞系", "cell line", "iclac", "hela", "污染", "不可核实"], required_tokens=reqs):
                unaddressed.append(f"确定性扫描未处置命中：{cl.get('location') or fn} 检出问题/错配细胞系 {cl_name}（{cl.get('note')}）")
        if int(docs.get("cell_line_watchlist_hits_total") or len(doc_cl)) > len(doc_cl) or int(tab.get("table_cell_line_hits_total") or len(tab_cl)) > len(tab_cl):
            unaddressed.append("确定性扫描命中截断提醒：问题细胞系命中存在未完整展示项")
        code = scan.get("code") or {}
        for se in code.get("syntax_errors") or []:
            fn = str(se.get("file") or "")
            if not _is_accounted(_file_tokens(fn), ["语法", "syntax", "parse"]):
                unaddressed.append(f"确定性扫描未处置命中：{fn} 存在代码语法错误（{str(se.get('error', ''))[:80]}）")
        for ov in code.get("overwrite_suspects") or []:
            fn = str(ov.get("file") or "")
            var = str(ov.get("variable") or "")
            if not _is_accounted(_file_tokens(fn), [var, "覆盖", "overwrite"]):
                unaddressed.append(f"确定性扫描未处置命中：{fn} 存在变量静默覆盖嫌疑（{var}）")
        for pf in code.get("prefilter_before_fdr") or []:
            fn = str(pf.get("file") or "")
            if not _is_accounted(_file_tokens(fn), ["p.adjust", "先筛", "prefilter", "multipletests", "fdrcorrection", "校正前"]):
                unaddressed.append(f"确定性扫描未处置命中：{fn} 存在先按 P 阈值筛选再做 FDR 校正嫌疑")

    lin = _load_matching("lineage_report.json")
    if lin:
        fg_map = lin.get("figure_groups") or {}
        for fg_name, fg_obj in fg_map.items():
            if not isinstance(fg_obj, dict):
                continue
            for ck_name in ("raw_vs_processed", "processed_vs_source", "raw_vs_source"):
                cmp = fg_obj.get(ck_name)
                if not isinstance(cmp, dict):
                    continue
                if int(cmp.get("factor100_mismatch_count") or 0) > 0:
                    f100_files: list[str] = []
                    f100_samples: list[str] = []
                    for item in (cmp.get("factor100_mismatches") or [])[:5]:
                        for side in ("left", "right"):
                            so = item.get(side) or {}
                            f100_files.extend(_file_tokens(str(so.get("file") or "")))
                            if so.get("sample_id"):
                                f100_samples.append(str(so["sample_id"]))
                    f100_files = list(dict.fromkeys(f100_files))
                    u_f100 = list(dict.fromkeys(f100_samples)) or [""]
                    if not all(
                        _is_accounted(
                            (f100_files + ([x] if x else [])) or [fg_name],
                            ["×100", "x100", "100倍", "÷100", "/100", "乘100", "除100", "量纲", "factor100", "百分比"],
                            x,
                            u_f100,
                        )
                        for x in u_f100
                    ):
                        unaddressed.append(
                            f"三级数据谱系未处置命中：{fg_name}（{ck_name}）检出 {cmp['factor100_mismatch_count']} 处 ×100/÷100 量纲异常"
                        )
                if int(cmp.get("value_mismatch_count") or 0) > 0:
                    vm_files: list[str] = []
                    vm_samples: list[str] = []
                    for sw in (cmp.get("detected_swaps") or [])[:5]:
                        if sw.get("sample_a"):
                            vm_samples.append(str(sw["sample_a"]))
                        if sw.get("sample_b"):
                            vm_samples.append(str(sw["sample_b"]))
                    for item in (cmp.get("value_mismatches") or [])[:5]:
                        for side in ("left", "right"):
                            so = item.get(side) or {}
                            vm_files.extend(_file_tokens(str(so.get("file") or "")))
                            if so.get("sample_id"):
                                vm_samples.append(str(so["sample_id"]))
                    vm_files = list(dict.fromkeys(vm_files))
                    u_vm = list(dict.fromkeys(vm_samples)) or [""]
                    if not all(
                        _is_accounted(
                            (vm_files + ([x] if x else [])) or [fg_name],
                            ["互换", "swap", "错行", "不一致", "mismatch", "篡改"],
                            x,
                            u_vm,
                        )
                        for x in u_vm
                    ):
                        unaddressed.append(
                            f"三级数据谱系未处置命中：{fg_name}（{ck_name}）检出 {cmp['value_mismatch_count']} 处样本值不一致或样本互换"
                        )

    figs = _load_matching("figures_index.json")
    if figs:
        for mm in (figs.get("pptx_pdf_n_mismatches") or []) + (figs.get("docx_pdf_n_mismatches") or []):
            fg = str(mm.get("figure") or "")
            if not _is_accounted([fg], ["图注", "legend", "n =", "n=", "样本量"]):
                unaddressed.append(f"图件核对未处置命中：{fg} 在 PDF 与图注中的样本量 n 不一致")

    return unaddressed[:20]


def _compute_decision_verdict(
    verified_confirmed: list[dict[str, Any]],
    unverified_candidates: list[dict[str, Any]],
    cov_incomplete_reasons: list[str],
    is_partial: bool,
    need_raw: list[dict[str, Any]] | None = None,
    unverifiable: list[dict[str, Any]] | None = None,
    coverage: list[dict[str, Any]] | None = None,
    limitations: list[str] | None = None,
    non_blocking_notices: list[str] | None = None,
    unaddressed_det_hits: list[str] | None = None,
) -> tuple[str, str]:
    """Strict allowlist GO / FIX / HOLD executive decision badge (fixes N-P0-1 permanently!).
    GO is ONLY issued when EVERY allowlist condition is strictly satisfied:
      - zero confirmed/pending/unverified findings
      - zero unaddressed deterministic scan/lineage/figure hits
      - non-empty coverage where EVERY item has status == '已核查，未发现明确错误'
      - empty limitations, empty coverage warnings/notices, and not partial.
    """
    need_raw_l = need_raw or []
    unver_l = unverifiable or []
    cov_l = coverage or []
    lim_l = [str(x).strip() for x in (limitations or []) if str(x).strip()]
    nb_l = non_blocking_notices or []
    det_l = unaddressed_det_hits or []

    high_confirmed = [f for f in verified_confirmed if f.get("severity") == "高"]
    if high_confirmed:
        return "HOLD", f"暂缓投稿（HOLD）：检出 {len(high_confirmed)} 项高危确认问题（共 {len(verified_confirmed)} 项确认问题），建议修正后复核。"

    high_pending = [f for f in (need_raw_l + unver_l) if f.get("severity") == "高"]
    if high_pending:
        return "HOLD", f"暂缓投稿（HOLD）：存在 {len(high_pending)} 项高危待原始数据核实/无法核实事项，必须补齐原始记录复核后再定稿。"

    if cov_l and all("无法核查" in str(c.get("status") or "") for c in cov_l):
        return "HOLD", "暂缓投稿（HOLD）：所有审查对象的核查状态均为「无法核查」，尚未形成有效覆盖结论。"

    if verified_confirmed:
        return "FIX", f"建议修正后再投（FIX）：检出 {len(verified_confirmed)} 项确认数据错误或不一致。"

    non_clean_cov = [c for c in cov_l if str(c.get("status") or "").strip() != "已核查，未发现明确错误"]

    # Strict allowlist gate: separate genuine blocking/actionable faults (FIX) from
    # zero-issue packages that only carry unparsed scientific attachment disclosures (GO_WITH_DISCLOSURES)!
    nb_set = {str(x).strip() for x in nb_l if str(x).strip()}
    substantive_lims = [x for x in lim_l if x not in nb_set]

    if (
        is_partial
        or cov_incomplete_reasons
        or unverified_candidates
        or need_raw_l
        or unver_l
        or (not cov_l)
        or non_clean_cov
        or substantive_lims
        or det_l
    ):
        reasons_zh: list[str] = []
        if det_l:
            reasons_zh.append(f"{len(det_l)} 项确定性扫描命中尚未在发现或撤回说明中处置")
        if need_raw_l or unver_l:
            reasons_zh.append(f"{len(need_raw_l)} 项需原始数据核实、{len(unver_l)} 项无法核实")
        if unverified_candidates:
            reasons_zh.append(f"{len(unverified_candidates)} 项待复核候选项")
        if not cov_l or non_clean_cov or cov_incomplete_reasons:
            reasons_zh.append("存在未完全覆盖或标注异常的审查项")
        if substantive_lims:
            reasons_zh.append(f"存在 {len(substantive_lims)} 项审查局限性需人工确认")
        if is_partial and not reasons_zh:
            reasons_zh.append("当前为阶段性草稿")
        detail = "；".join(reasons_zh)
        return "FIX", f"建议补充核实后再定稿（FIX）：{detail}。"

    if nb_l:
        return (
            "GO_WITH_DISCLOSURES",
            f"可投稿（含披露项 / GO_WITH_DISCLOSURES）：已完成自动核查范围内未发现可确认错误或未处置命中，但存在 {len(nb_l)} 项未自动解析的科学附件（如原始 TIFF/RDS/H5AD/FCS 等）需作者留存原始记录核验。",
        )

    return "GO", "在本次已完整覆盖核查的范围内，未发现可确认的数据错误、待核实风险、未处置扫描命中或审查局限性（GO；注：仅覆盖下述已自动检查项，不代表对未自动检查项或未提供原始实验记录的背书）。"


def _build_coverage_disclosure(
    manifest: dict[str, Any],
    unparsed_attachment_notices: list[str],
    substantive_warnings: list[str],
    run_dir: Path,
) -> dict[str, Any]:
    """Derive coverage disclosure strictly from ACTUAL executed artifacts & counts (never overstates work! Fixes P1 #4)."""
    checked: list[str] = ["原始文件只读保护与发布前 SHA-256 完整性复验"]
    partial_or_skipped: list[str] = []
    not_applicable: list[str] = []

    scan_data: dict[str, Any] = {}
    sp = run_dir / "scan_summary.json"
    if sp.exists():
        try:
            scan_data = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            scan_data = {}

    tab = scan_data.get("tabular") or {}
    wb_cnt = int(tab.get("workbook_count") or 0)
    if wb_cnt > 0:
        checked.append(f"表格数值与湿实验规则扫描（已扫 {wb_cnt} 份表：FDR<P、均值/SD/SEM 重算、双向 ×100、生存域/log-rank、流式 100% 闭合、qPCR 2^-ΔΔCt、WB 灰度比）")
    else:
        not_applicable.append("表格数值扫描（本包未含可解析表格文件）")

    docs = scan_data.get("documents") or {}
    doc_cnt = int(docs.get("document_count") or 0)
    if doc_cnt > 0:
        checked.append(f"文稿正文及 Word 表格扫描（已扫 {doc_cnt} 份文档：StatCheck t/F/χ²/r、GRIM/GRIMMER/SPRITE、log-rank 复核、GEO/NCT/RRID/引物/问题细胞系核验）")
    else:
        not_applicable.append("正文统计一致性扫描（本包未含 Word/PDF 文稿）")

    code = scan_data.get("code") or {}
    code_cnt = int(code.get("code_file_count") or 0)
    if code_cnt > 0:
        checked.append(f"分析脚本静态扫描（已扫 {code_cnt} 份代码：语法、变量覆盖、FDR 前预筛选）")
    else:
        not_applicable.append("分析脚本静态扫描（本包未含 R/Python/Notebook 代码）")

    lp = run_dir / "lineage_report.json"
    if lp.exists():
        try:
            lin_data = json.loads(lp.read_text(encoding="utf-8"))
            fg_cnt = len(lin_data.get("figure_groups") or {})
            if fg_cnt > 0:
                if any("无法按样本编号" in w for w in substantive_warnings):
                    partial_or_skipped.append(f"三级数据谱系对齐（共 {fg_cnt} 组，其中存在无样本键降级比对，无法排除样本互换）")
                else:
                    checked.append(f"三级数据谱系 1-to-1 对齐（共 {fg_cnt} 组）")
            else:
                not_applicable.append("三级数据谱系对齐（未检测到跨层级关联文件组）")
        except Exception:
            partial_or_skipped.append("三级数据谱系产物读取异常")
    else:
        not_applicable.append("三级数据谱系对齐（未启用）")

    fp = run_dir / "figures_index.json"
    if fp.exists():
        try:
            fig_data = json.loads(fp.read_text(encoding="utf-8"))
            ren_cnt = int(fig_data.get("rendered_page_count") or 0)
            unren_cnt = int(fig_data.get("unrendered_candidate_pages") or 0)
            if fig_data.get("render_capped"):
                partial_or_skipped.append(f"图件/WB PDF 渲染受限（已渲染 {ren_cnt} 页，另有 {unren_cnt} 页未渲染）")
            elif ren_cnt > 0:
                checked.append(f"图件/WB PDF 全量分批渲染与索引（共渲染 {ren_cnt} 页，含图号/kDa 与跨文档 n 值比对）")
            else:
                partial_or_skipped.append("图件/WB PDF 已索引但渲染 0 页（请确认是否含候选图页）")
        except Exception:
            partial_or_skipped.append("图件索引产物读取异常")
    else:
        not_applicable.append("图件与未裁剪 WB 渲染索引（本包未含图件 PDF）")

    not_checked: list[str] = [
        "外部文献库跨论文图像查重与未提供原始实验记录核验",
        "代码在独立容器内的实际运行复现与湿实验原始仪器二进制解析",
    ]
    if not (run_dir / "image_screening.json").exists():
        not_checked.append("包内 WB/显微图像条带复用像素级预筛（当前未启用）")

    return {
        "checked_automatically": checked,
        "partial_or_skipped": partial_or_skipped,
        "not_applicable": not_applicable,
        "not_checked_automatically": not_checked,
        "unparsed_scientific_files": list(unparsed_attachment_notices),
    }


def _rank_priority_findings(
    verified_confirmed: list[dict[str, Any]],
    need_raw: list[dict[str, Any]],
    unverifiable: list[dict[str, Any]],
    unverified_candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rank ALL actionable findings strictly by severity (高 > 中 > 低) first, then verdict urgency, then id."""
    sev_rank = {"高": 0, "中": 1, "低": 2}
    verdict_rank = {
        "确认错误": 0,
        "确认不一致": 1,
        "需原始数据核实": 2,
        "无法核实": 3,
    }
    pool = list(verified_confirmed) + list(need_raw) + list(unverifiable) + list(unverified_candidates)
    return sorted(
        pool,
        key=lambda x: (
            sev_rank.get(str(x.get("severity") or "中"), 1),
            0 if x.get("verification_status") == "verified" else 1,
            verdict_rank.get(str(x.get("verdict") or ""), 4),
            str(x.get("id") or ""),
        ),
    )


def _backup_existing_file(src: Path, backup_dir: Path, label: str) -> Path | None:
    if not src.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"{label}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{src.name}"
    shutil.copy2(src, dest)
    return dest


def _collect_deterministic_coverage_incomplete(
    run_dir: Path,
    manifest: dict[str, Any],
    require_active_artifacts: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """Inspect run_dir scan/lineage/figures artifacts with baseline binding (fixes R4-P1-02, N-P0-2 & P1 #2).
    Returns (blocking_reasons, unparsed_attachment_notices, substantive_non_blocking_warnings).
    ONLY `check == 'unsupported_format'` qualifies for `unparsed_attachment_notices` (GO_WITH_DISCLOSURES);
    substantive warnings like `lineage_unkeyed_fallback` go into `substantive_non_blocking_warnings` (force FIX)!
    """
    run_id = str(manifest.get("run_id") or "")
    cur_mfp = str(manifest.get("manifest_fingerprint") or _manifest_fingerprint(manifest.get("files", [])))
    cur_rev = int(manifest.get("manifest_revision", 0))
    active_lanes = set(manifest.get("active_lanes") or [])

    required_files = {"scan_summary.json"}
    if "lane_wetlab_lineage" in active_lanes:
        required_files.add("lineage_report.json")
    if "lane_figures_wb" in active_lanes:
        required_files.add("figures_index.json")

    blocking_reasons: list[str] = []
    unparsed_attachment_notices: list[str] = []
    substantive_warnings: list[str] = []
    for fname, label in (
        ("scan_summary.json", "scan"),
        ("lineage_report.json", "lineage"),
        ("figures_index.json", "figures"),
    ):
        # Ignore retired-lane historical artifacts no longer in active_lanes (fixes R6-03)
        if fname not in required_files:
            continue
        fp = run_dir / fname
        if not fp.exists():
            if require_active_artifacts:
                blocking_reasons.append(f"缺少必需的确定性扫描产物：{fname}")
            continue
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
        except Exception as exc:
            blocking_reasons.append(f"{label} 产物无法读取：{exc}")
            continue
        if not isinstance(d, dict):
            blocking_reasons.append(f"{label} 产物 JSON 结构无效")
            continue
        if fname == "scan_summary.json" and (str(d.get("schema_version") or "") < "3.2" or not d.get("detector_version")):
            blocking_reasons.append(f"scan 产物检测器版本过旧（schema_version={d.get('schema_version')!r}），请重跑 scan 以启用完整 PR 2 检测器")
            continue
        if run_id and d.get("run_id") != run_id:
            blocking_reasons.append(f"{label} 产物 run_id 不一致（{d.get('run_id')!r} != {run_id!r}）")
            continue
        art_mfp = d.get("manifest_fingerprint")
        if cur_mfp and (not isinstance(art_mfp, str) or art_mfp != cur_mfp):
            blocking_reasons.append(f"{label} 产物基线指纹（manifest_fingerprint）已过期，请在刷新基线后重跑 {label}")
            continue
        art_rev = d.get("manifest_revision")
        if isinstance(art_rev, bool) or not isinstance(art_rev, int) or art_rev != cur_rev:
            blocking_reasons.append(f"{label} 产物基线版本号（manifest_revision: {art_rev!r} != {cur_rev!r}）已过期")
            continue

        warns_list = d.get("coverage_warnings") if isinstance(d.get("coverage_warnings"), list) else []
        blocking_warns = [w for w in warns_list if not isinstance(w, dict) or w.get("blocking", True)]
        non_blocking_warns = [w for w in warns_list if isinstance(w, dict) and w.get("blocking") is False]

        for nbw in non_blocking_warns:
            f_str = str(nbw.get("file") or "")
            chk_str = str(nbw.get("check") or "")
            rsn_str = str(nbw.get("reason") or chk_str or "未自动解析")
            msg = f"{f_str}：{rsn_str}" if f_str else rsn_str
            if chk_str == "unsupported_format":
                unparsed_attachment_notices.append(msg)
            else:
                substantive_warnings.append(msg)

        human_block_details: list[str] = []
        for bw in blocking_warns[:5]:
            if isinstance(bw, dict):
                f_str = str(bw.get("file") or "")
                rsn_str = str(bw.get("reason") or bw.get("check") or "覆盖不完整")
                human_block_details.append(f"{f_str}（{rsn_str}）" if f_str else rsn_str)
            else:
                human_block_details.append(str(bw))
        for re_item in (d.get("read_errors") or d.get("errors") or [])[:5]:
            human_block_details.append(str(re_item))

        if d.get("render_capped") is True:
            human_block_details.append("图件 PDF 页数超过单次渲染上限，存在未渲染页面")

        if (
            d.get("coverage_incomplete") is True
            or d.get("render_capped") is True
            or d.get("read_errors")
            or d.get("errors")
            or blocking_warns
            or int(d.get("read_error_count") or 0) > 0
            or int(d.get("error_count") or 0) > 0
        ):
            if human_block_details:
                blocking_reasons.append(f"{label} 覆盖不完整：" + "；".join(human_block_details))
            else:
                blocking_reasons.append(f"{label} 报告存在未完成覆盖或读取错误")

    return blocking_reasons, unparsed_attachment_notices, substantive_warnings


def cmd_export_report(args: argparse.Namespace) -> int:
    findings_path = Path(args.findings).expanduser().resolve()
    manifest_path = Path(args.manifest).expanduser().resolve()
    out_dir = Path(args.out_dir).expanduser().resolve()

    payload = json.loads(findings_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    run_id = manifest.get("run_id") or f"run-{uuid.uuid4().hex[:8]}"
    run_dir = Path(manifest.get("run_dir") or manifest_path.parent)

    # Strictly require manifest["out_dir"] and bind --out-dir to it (fail-closed! Fixes R4-P0-03)
    expected_out_str = str(manifest.get("out_dir") or "").strip()
    if not expected_out_str:
        print(json.dumps({"ok": False, "errors": ["manifest missing required out_dir"]}, ensure_ascii=False))
        return 2
    if out_dir != Path(expected_out_str).expanduser().resolve():
        print(
            json.dumps(
                {
                    "ok": False,
                    "errors": [f"out_dir mismatch: {out_dir} != manifest out_dir {expected_out_str}"],
                },
                ensure_ascii=False,
            )
        )
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    is_partial = bool(args.partial or payload.get("partial", False))
    unverified_fallback = bool(payload.get("unverified_fallback", False))

    # Fail-closed run_state.json + active directory lock ownership check (official export requires continuing active lock when lock_enabled! Fixes R4-P0-03 & P1 #7)
    own_err = _verify_run_ownership_fail_closed(
        run_dir,
        manifest,
        run_id,
        getattr(args, "lock_dir", ""),
        require_active_lock=(not is_partial),
    )
    if own_err:
        print(json.dumps({"ok": False, "errors": [own_err]}, ensure_ascii=False))
        return 2

    # Block official export on 0-file manifests (fixes N-P1-05)
    if not is_partial and len(manifest.get("files", [])) == 0:
        print(json.dumps({"ok": False, "errors": ["official report cannot be exported from a 0-file manifest"]}, ensure_ascii=False))
        return 2

    # Deterministically enforce complete, fresh, active-lane-aligned coverage artifacts (fixes R4-P1-02, N-P0-2 & P1 #2)
    cov_incomplete_reasons, unparsed_attachment_notices, substantive_nb_warnings = _collect_deterministic_coverage_incomplete(
        run_dir, manifest, require_active_artifacts=(not is_partial)
    )
    if not is_partial and cov_incomplete_reasons:
        print(
            json.dumps(
                {
                    "ok": False,
                    "errors": [
                        f"official report blocked due to incomplete deterministic coverage: {'; '.join(cov_incomplete_reasons)}"
                    ],
                },
                ensure_ascii=False,
            )
        )
        return 2

    cur_mfp = manifest.get("manifest_fingerprint") or _manifest_fingerprint(manifest.get("files", []))
    schema_errs = _validate_findings_payload(
        payload,
        is_partial=is_partial,
        expected_run_id=run_id,
        expected_manifest_fp=cur_mfp,
        manifest_revision=int(manifest.get("manifest_revision", 0)),
    )
    if schema_errs:
        print(json.dumps({"ok": False, "errors": schema_errs}, ensure_ascii=False))
        return 2

    staging_dir = run_dir / f"staging_{uuid.uuid4().hex[:8]}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    findings = _normalize_finding_ids(payload.get("findings", []), unverified_fallback=unverified_fallback)
    verified_confirmed = [
        f
        for f in findings
        if f.get("verification_status") == "verified" and f.get("verdict") in ("确认错误", "确认不一致")
    ]
    unverified_candidates = [f for f in findings if f.get("verification_status") != "verified"]
    need_raw = [
        f
        for f in findings
        if f.get("verification_status") == "verified" and f.get("verdict") == "需原始数据核实"
    ]
    unverifiable = [
        f
        for f in findings
        if f.get("verification_status") == "verified" and f.get("verdict") == "无法核实"
    ]
    coverage = payload.get("coverage", [])
    passed_controls = payload.get("passed_controls", [])
    retracted_notes = payload.get("retracted_notes", [])
    unaddressed_det_hits = _collect_unaddressed_deterministic_hits(run_dir, manifest, findings, retracted_notes)
    # Verify material manifest files are accounted for in coverage (prevents 1 clean record clearing a multi-file package! Fixes P1 #5)
    uncovered_material_notices: list[str] = []
    if not is_partial and coverage:
        aux_set: set[str] = set()
        unparsed_file_set: set[str] = set()
        sp_cov = run_dir / "scan_summary.json"
        if sp_cov.exists():
            try:
                sd_cov = json.loads(sp_cov.read_text(encoding="utf-8"))
                aux_set = {str(x).lower() for x in (sd_cov.get("tabular") or {}).get("auxiliary_files") or []}
                for w in sd_cov.get("coverage_warnings") or []:
                    if isinstance(w, dict) and w.get("check") == "unsupported_format" and w.get("file"):
                        unparsed_file_set.add(str(w["file"]).lower())
            except Exception:
                pass
        cov_blob = "\n".join(
            f"{c.get('item', '')} {c.get('source_files', '')} {c.get('note', '')}" for c in coverage if isinstance(c, dict)
        ).lower()
        all_manifest_rels = [str(e.get("rel_path") or "") for e in manifest.get("files", [])]
        for rel in all_manifest_rels:
            rl = rel.lower()
            if not rl or rl in aux_set or rl in unparsed_file_set:
                continue
            bn = Path(rel).name.lower()
            unique_bn = sum(1 for r in all_manifest_rels if Path(r).name.lower() == bn) <= 1
            if rl in cov_blob or (unique_bn and bn in cov_blob):
                continue
            uncovered_material_notices.append(f"覆盖清单未列出材料文件：{rel}")

    limitations = list(payload.get("limitations", []))
    for rsn in cov_incomplete_reasons + substantive_nb_warnings + unparsed_attachment_notices + unaddressed_det_hits + uncovered_material_notices:
        if rsn not in limitations:
            limitations.append(rsn)

    title = args.title or payload.get("title") or "论文数据固化与内部一致性审查报告"
    if is_partial and "阶段性" not in title:
        title = f"{title}（阶段性草稿·未完结）"

    csv_name = "核查发现清单_阶段性草稿.csv" if is_partial else "核查发现清单.csv"
    xlsx_name = "核查追踪表_阶段性草稿.xlsx" if is_partial else "核查追踪表.xlsx"
    docx_name = "论文数据固化核查报告_阶段性草稿.docx" if is_partial else "论文数据固化核查报告.docx"
    bundle_name = "solidification_bundle.partial.json" if is_partial else "solidification_bundle.json"

    # Author annotations with stable finding_key & run_id isolation (fixes P0-2 cross-round A-01 collision!):
    # - Official export NEVER reads prior round's official CSV.
    # - Partial/interrupt export ONLY carries replies from an existing draft tracking file if:
    #     (a) row has `run_id == current run_id` (matched by finding_key or id), OR
    #     (b) legacy file without `run_id` column ONLY when `finding_key` matches OR during same-run `--interrupt`!
    is_interrupt_export = bool(getattr(args, "interrupt", False))
    draft_csv_path = out_dir / "核查发现清单_阶段性草稿.csv"
    draft_xlsx_path = out_dir / "核查追踪表_阶段性草稿.xlsx"
    draft_csv_present = draft_csv_path.exists()
    draft_xlsx_present = draft_xlsx_path.exists()
    draft_any_present = draft_csv_present or draft_xlsx_present

    finding_by_id = {f["id"]: f for f in findings}
    finding_by_key = {f["finding_key"]: f for f in findings}
    existing_author_notes: dict[str, dict[str, Any]] = {}  # keyed by finding_key or legacy id
    draft_has_same_run_rows = False
    if is_partial and draft_any_present:
        src_draft = draft_xlsx_path if (draft_xlsx_present and (not draft_csv_present or draft_xlsx_path.stat().st_mtime >= draft_csv_path.stat().st_mtime)) else draft_csv_path
        parsed_rows, parse_errs, hdr_ok = _read_author_tracking_file(src_draft)
        if not parse_errs and hdr_ok:
            for ar in parsed_rows:
                row_rid = ar.get("run_id", "")
                row_fkey = ar.get("finding_key", "")
                row_id = ar.get("id", "")
                if row_rid and row_rid != run_id:
                    # Strictly ignore replies from a DIFFERENT run_id (fixes P0-2!)
                    continue
                if row_rid == run_id:
                    draft_has_same_run_rows = True
                    target_key = row_fkey if row_fkey in finding_by_key else (finding_by_id[row_id]["finding_key"] if row_id in finding_by_id else (row_fkey or row_id))
                    existing_author_notes[target_key] = {**ar, "finding_key": target_key, "source": str(src_draft)}
                elif row_fkey and row_fkey in finding_by_key:
                    draft_has_same_run_rows = True
                    existing_author_notes[row_fkey] = {**ar, "finding_key": row_fkey, "source": str(src_draft)}
                elif is_interrupt_export and row_id:
                    # Legacy CSV without run_id/finding_key columns during active-run interrupt
                    target_key = finding_by_id[row_id]["finding_key"] if row_id in finding_by_id else row_id
                    existing_author_notes[target_key] = {**ar, "finding_key": target_key, "source": str(src_draft)}

    merged_responses: dict[str, dict[str, Any]] = {}
    # Current-run replies keyed strictly by finding_key for pre-filling new CSV/XLSX rows (fixes P0-2 & P1-5!)
    current_run_cell_responses: dict[str, dict[str, Any]] = {}
    use_recheck_ctx = (not is_partial) or (not draft_any_present)
    if use_recheck_ctx:
        recheck_ctx_path = run_dir / "recheck_context.json"
        if recheck_ctx_path.exists():
            try:
                rc_data = json.loads(recheck_ctx_path.read_text(encoding="utf-8"))
                if isinstance(rc_data, dict) and rc_data.get("run_id") == run_id:
                    rc_prev_rid = str(rc_data.get("prev_run_id") or "").strip()
                    rc_is_cross_run = bool(rc_prev_rid and rc_prev_rid != run_id)
                    for item in rc_data.get("author_responses", []):
                        if not isinstance(item, dict):
                            continue
                        item_fkey = str(item.get("finding_key") or "").strip()
                        item_rid = str(item.get("run_id") or "").strip()
                        item_id = str(item.get("id") or "").strip()
                        # Cross-run legacy CSV rows lacking BOTH finding_key and run_id are strictly rejected (fixes P1-5!)
                        if rc_is_cross_run and not item_fkey and not item_rid:
                            continue
                        rec = {**dict(item), "source_run_id": item_rid or (rc_prev_rid if rc_is_cross_run else run_id)}
                        if item_fkey:
                            rec["finding_key"] = item_fkey
                            merged_responses[f"rc:{item_rid}:{item_fkey}"] = rec
                            if item_fkey in finding_by_key:
                                current_run_cell_responses[item_fkey] = rec
                        elif (not rc_is_cross_run or item_rid == run_id) and item_id:
                            # Same-run interactive rebuttal reply
                            k_same = finding_by_id[item_id]["finding_key"] if item_id in finding_by_id else item_id
                            rec["finding_key"] = k_same
                            merged_responses[f"rc:{item_rid or run_id}:{k_same}"] = rec
                            if k_same in finding_by_key:
                                current_run_cell_responses[k_same] = rec
                        elif item_id:
                            # Prior-round reply kept in audit trail with explicit prior run label, NEVER injected into new A-01!
                            merged_responses[f"rc:{item_rid}:{item_id}"] = rec
            except Exception:
                pass
    for item in payload.get("author_responses", []):
        if not isinstance(item, dict):
            continue
        item_fkey = str(item.get("finding_key") or "").strip()
        item_rid = str(item.get("run_id") or "").strip()
        item_id = str(item.get("id") or "").strip()
        if not item_fkey and not item_id:
            continue
        rec = {**dict(item), "source_run_id": item_rid or run_id}
        if item_fkey:
            rec["finding_key"] = item_fkey
            merged_responses[f"pl:{item_fkey}"] = rec
            if item_fkey in finding_by_key:
                current_run_cell_responses[item_fkey] = rec
        else:
            # Bare id-only payload reply without finding_key: keep in audit trail ONLY, never overwrite unrelated A-01 cell (fixes P1-5!)
            merged_responses[f"pl_id:{item_id}"] = rec
    if is_partial and draft_any_present:
        for k, ar in sorted(existing_author_notes.items()):
            rec = {**ar, "source_run_id": str(ar.get("run_id") or run_id)}
            merged_responses[f"dr:{k}"] = rec
            if k in finding_by_key:
                current_run_cell_responses[k] = rec
    author_responses = [merged_responses[k] for k in sorted(merged_responses)]

    staged_csv = staging_dir / csv_name
    staged_xlsx = staging_dir / xlsx_name
    staged_docx = staging_dir / docx_name
    staged_bundle = staging_dir / bundle_name

    # 1a. Build staged CSV checklist (with finding_key, run_id, and CSV formula injection protection! Fixes P0-2 & P0-7)
    csv_fields = [
        "疑点编号",
        "复核状态",
        "严重级别",
        "判定结论",
        "审查类别",
        "原文具体位置",
        "原始数值或原文内容",
        "矛盾描述",
        "证据及独立计算过程",
        "建议核查或纠正事项",
        "finding_key",
        "run_id",
        "作者回填状态",
    ]
    vstat_zh_map = {"verified": "已复核", "unverified": "待复核"}
    with staged_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(csv_fields)
        for f in findings:
            ar_obj = current_run_cell_responses.get(f["finding_key"]) or {}
            a_txt = str(ar_obj.get("author_response") or ar_obj.get("author_status") or "")
            w.writerow(
                [
                    f["id"],
                    vstat_zh_map.get(f["verification_status"], f["verification_status"]),
                    f.get("severity", "中"),
                    f.get("verdict", ""),
                    f.get("category", ""),
                    _escape_csv_cell(_verbatim_text(f.get("location", ""))),
                    _escape_csv_cell(_verbatim_text(f.get("original_value", ""))),
                    _escape_csv_cell(_clean_prose_md(f.get("description", ""))),
                    _escape_csv_cell(_verbatim_text(f.get("evidence", ""))),
                    _escape_csv_cell(_clean_prose_md(f.get("suggestion", ""))),
                    f["finding_key"],
                    run_id,
                    _escape_csv_cell(a_txt),
                ]
            )

    # 1b. Build staged primary Excel tracking sheet (.xlsx) with dropdown & conditional colors (V2.5 UX)
    _build_tracking_xlsx(staged_xlsx, findings, run_id, current_run_cell_responses, is_partial=is_partial)

    # 2. Build staged Word report (.docx) — Page-1 Decision Card + Chinese fonts + severity colors + retracted/author records
    from docx import Document
    from docx.shared import Cm, Pt, RGBColor

    decision_code, decision_banner = _compute_decision_verdict(
        verified_confirmed,
        unverified_candidates,
        cov_incomplete_reasons,
        is_partial,
        need_raw=need_raw,
        unverifiable=unverifiable,
        coverage=coverage,
        limitations=limitations,
        non_blocking_notices=unparsed_attachment_notices,
        unaddressed_det_hits=unaddressed_det_hits,
    )
    coverage_disclosure = _build_coverage_disclosure(manifest, unparsed_attachment_notices, substantive_nb_warnings, run_dir)
    guard_blocks = _count_guard_blocks(run_dir)
    manifest_rev = int(manifest.get("manifest_revision", 0))
    generated_at_utc = utcnow_iso()

    doc = Document()
    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(2.0)
        sec.bottom_margin = Cm(2.0)
        sec.left_margin = Cm(1.8)
        sec.right_margin = Cm(1.8)
        _add_page_number_footer(sec)

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.0)
    from docx.oxml.ns import qn as _qn
    normal._element.get_or_add_rPr().get_or_add_rFonts().set(_qn("w:eastAsia"), "PingFang SC")

    h0 = doc.add_heading(_clean_prose_md(title), level=0)
    for r in h0.runs:
        r.font.color.rgb = RGBColor(0x1F, 0x38, 0x64)
        _set_run_cjk_font(r)

    if args.skip_rehash and is_partial:
        integrity_label = "跳过（中断快速草稿）"
    elif manifest_rev > 0:
        integrity_label = f"发布前强制复验（基于作者修订后基线 rev {manifest_rev}，无未登记改动）"
    else:
        integrity_label = "发布前强制复验（原始文件零修改）"

    # Page-1 Executive Decision Card (clean: technical Run ID/UTC/guard counts moved to Appendix!)
    dec_colors = {
        "HOLD": ("FCE4D6", RGBColor(0xB0, 0x00, 0x20)),
        "FIX": ("FFF2CC", RGBColor(0x8A, 0x5A, 0x00)),
        "GO_WITH_DISCLOSURES": ("E8F4FD", RGBColor(0x1B, 0x4F, 0x72)),
        "GO": ("E2EFDA", RGBColor(0x1E, 0x6B, 0x2F)),
    }
    d_fill, d_rgb = dec_colors.get(decision_code, ("DEEAF6", RGBColor(0x1F, 0x38, 0x64)))
    card_tbl = doc.add_table(rows=1, cols=1)
    card_tbl.style = "Table Grid"
    c0 = card_tbl.rows[0].cells[0]
    _set_cell_shading(c0, d_fill)
    p_card = c0.paragraphs[0]
    r_card = p_card.add_run(f"审查建议：{decision_banner}")
    r_card.bold = True
    r_card.font.size = Pt(11.0)
    r_card.font.color.rgb = d_rgb
    _set_run_cjk_font(r_card)

    p_cov1 = c0.add_paragraph()
    r_c1 = p_cov1.add_run("已自动核查：" + "；".join(coverage_disclosure["checked_automatically"]))
    r_c1.font.size = Pt(8.5)
    _set_run_cjk_font(r_c1)

    if coverage_disclosure["partial_or_skipped"]:
        p_cov_p = c0.add_paragraph()
        r_cp = p_cov_p.add_run("部分/受限核查：" + "；".join(coverage_disclosure["partial_or_skipped"]))
        r_cp.font.size = Pt(8.5)
        r_cp.font.color.rgb = RGBColor(0x8A, 0x5A, 0x00)
        _set_run_cjk_font(r_cp)

    p_cov2 = c0.add_paragraph()
    r_c2 = p_cov2.add_run("未自动核查（需人工自查）：" + "；".join(coverage_disclosure["not_checked_automatically"]))
    r_c2.font.size = Pt(8.5)
    r_c2.font.color.rgb = RGBColor(0x55, 0x55, 0x55)
    _set_run_cjk_font(r_c2)

    meta_p = doc.add_paragraph(
        f"审查文件数：{manifest['file_count']} 份 ｜ 完整性校验：{integrity_label}（运行元信息与 SHA-256 指纹见附录）"
    )
    for r in meta_p.runs:
        r.font.size = Pt(9.0)
        _set_run_cjk_font(r)
    if is_partial:
        doc.add_paragraph("注意：本报告为阶段性/中断草稿，不构成最终固化结论，亦不会覆盖上一轮正式固化包。")

    # Top-5 Priority Risks on Page 1 — strictly ranked by severity across ALL actionable findings;
    # display label ALWAYS reflects verification_status FIRST (never label unverified candidate as 确认错误! Fixes P2 #15)
    ranked_priority = _rank_priority_findings(verified_confirmed, need_raw, unverifiable, unverified_candidates)
    if ranked_priority:
        doc.add_heading("核心高优先级风险速览", level=2)
        for ti in ranked_priority[:5]:
            v_lbl = "待复核" if ti.get("verification_status") != "verified" else (ti.get("verdict") or "已复核")
            p_top = doc.add_paragraph(
                f"• [{ti.get('severity', '中')} · {v_lbl}] {ti['id']} · {_verbatim_text(ti.get('location', ''))} — {_clean_prose_md(ti.get('description', ''))}"
            )
            for r in p_top.runs:
                r.font.size = Pt(9.5)
                _set_run_cjk_font(r)

    lane_zh = {
        "lane_numeric_stats": "数值与统计核对",
        "lane_wetlab_lineage": "原始数据三级追溯",
        "lane_code_logic": "分析代码与脚本复核",
        "lane_figures_wb": "图件与未裁剪 WB 核查",
        "lane_claims_compliance": "正文/样本量与合规核查",
    }
    doc.add_heading("一、审查概况", level=1)
    overview_rows = [
        ["审查结论", decision_code],
        ["审查文件总数", str(manifest["file_count"])],
        ["启用核查模块", "、".join(lane_zh.get(l, l) for l in manifest.get("active_lanes", []))],
        ["已复核确认错误 / 不一致", f"{len(verified_confirmed)} 项"],
        ["待交叉复核候选项", f"{len(unverified_candidates)} 项"],
        ["需原始数据进一步核实", f"{len(need_raw)} 项"],
        ["无法核实项目", f"{len(unverifiable)} 项"],
        ["核对无误正向对照", f"{len(passed_controls)} 项"],
        ["原目录完整性校验", integrity_label],
    ]
    _add_styled_table(doc, ["指标", "结果"], overview_rows, col_widths_cm=[5.0, 12.4])

    doc.add_heading("二、确认错误与确认不一致", level=1)
    if verified_confirmed:
        rows = [
            [
                f"{f['id']}\n[{f.get('severity', '中')}]",
                f"{_verbatim_text(f.get('location', ''))}\n原值：{_verbatim_text(f.get('original_value', ''))}",
                f"[{f.get('category', '')}] {_clean_prose_md(f.get('description', ''))}",
                _verbatim_text(f.get("evidence", "")),
                f.get("verdict", ""),
                _clean_prose_md(f.get("suggestion", "")),
            ]
            for f in verified_confirmed
        ]
        _add_styled_table(
            doc,
            ["编号/级别", "原文位置与原值", "矛盾描述", "证据与独立计算", "结论", "修改建议"],
            rows,
            verbatim_cols={0, 1, 3},
            col_widths_cm=[1.8, 3.6, 3.8, 4.0, 1.6, 2.6],
            severity_col=0,
        )
    else:
        doc.add_paragraph("在已完成复核的范围内，未发现可确认的数据错误或内部矛盾。")

    if unverified_candidates:
        doc.add_heading("二（附）、待交叉复核候选项（未完成终审，不计入确认错误）", level=2)
        u_rows = [
            [
                f"{f['id']}\n[{f.get('severity', '中')}]",
                f"{_verbatim_text(f.get('location', ''))}\n原值：{_verbatim_text(f.get('original_value', ''))}",
                _clean_prose_md(f.get("description", "")),
                _verbatim_text(f.get("evidence", "")),
            ]
            for f in unverified_candidates
        ]
        _add_styled_table(
            doc,
            ["编号/级别", "位置与原值", "初筛描述", "初筛证据"],
            u_rows,
            verbatim_cols={0, 1, 3},
            col_widths_cm=[2.0, 4.4, 5.5, 5.5],
            severity_col=0,
        )

    doc.add_heading("三、需原始数据进一步核实及无法核实事项", level=1)
    pending_all = need_raw + unverifiable
    if pending_all:
        rows = [
            [
                f["id"],
                f.get("verdict", ""),
                _verbatim_text(f.get("location", "")),
                _clean_prose_md(f.get("description", "")),
                _verbatim_text(f.get("evidence", "")),
                _clean_prose_md(f.get("suggestion", "")),
            ]
            for f in pending_all
        ]
        _add_styled_table(
            doc,
            ["编号", "结论", "位置", "待核实事项", "现有证据/限制原因", "所需补充材料"],
            rows,
            verbatim_cols={0, 2, 4},
            col_widths_cm=[1.4, 2.0, 3.2, 3.8, 4.0, 3.0],
        )
    else:
        doc.add_paragraph("无额外待原始数据核实事项。")

    doc.add_heading("四、逐图逐表审查覆盖清单", level=1)
    if coverage:
        cov_rows = [
            [c.get("item", ""), c.get("source_files", ""), c.get("status", "已核查，未发现明确错误"), c.get("note", "")]
            for c in coverage
        ]
        _add_styled_table(
            doc,
            ["审查对象（图/表/代码）", "对应文件", "核查状态", "备注"],
            cov_rows,
            verbatim_cols={1},
            col_widths_cm=[3.2, 4.8, 3.6, 5.8],
        )
    else:
        doc.add_paragraph("本次导出未附逐图逐表细粒度覆盖项，详见附录文件清单。")

    doc.add_heading("五、正向对照、撤回与作者回填记录", level=1)
    sec5_idx = 1
    if passed_controls:
        doc.add_heading(f"5.{sec5_idx} 核对无误的项目（正向对照）", level=2)
        sec5_idx += 1
        for item in passed_controls:
            doc.add_paragraph(f"• {_clean_prose_md(item)}")

    if retracted_notes:
        doc.add_heading(f"5.{sec5_idx} 复核撤回与澄清记录", level=2)
        sec5_idx += 1
        for rn in retracted_notes:
            doc.add_paragraph(f"• {_clean_prose_md(rn)}")

    if author_responses:
        doc.add_heading(f"5.{sec5_idx} 作者回填与异议记录", level=2)
        sec5_idx += 1
        ar_rows = []
        for ar in author_responses:
            src_rid = str(ar.get("source_run_id") or ar.get("run_id") or "").strip()
            if not src_rid or src_rid == run_id:
                round_lbl = "本轮"
            else:
                round_lbl = f"上一轮（{src_rid}）"
            ar_rows.append(
                [
                    round_lbl,
                    str(ar.get("id", "")),
                    str(ar.get("location", "")),
                    str(ar.get("author_response") or ar.get("author_status") or ""),
                ]
            )
        _add_styled_table(
            doc,
            ["所属轮次", "编号", "涉及位置", "作者回填/异议说明"],
            ar_rows,
            verbatim_cols={1, 2},
            col_widths_cm=[3.2, 1.8, 4.4, 8.0],
        )

    doc.add_heading(f"5.{sec5_idx} 总体结论与审查局限性", level=2)
    summary_text = payload.get("overall_conclusion")
    if not summary_text:
        if verified_confirmed:
            summary_text = (
                f"本次在已完成复核范围内共确认 {len(verified_confirmed)} 项有明确证据的数据错误或内部不一致，"
                f"另有 {len(need_raw)} 项需补充原始数据进一步核实、{len(unverifiable)} 项因材料或格式限制无法核实。"
            )
        elif unverified_candidates:
            summary_text = f"交叉复核尚未完成，当前仅包含 {len(unverified_candidates)} 项待复核候选项。"
        else:
            summary_text = "在已完成核查的范围内，未发现可确认的数据错误或内部矛盾。"
    doc.add_paragraph(_clean_prose_md(summary_text))
    for lim in limitations:
        doc.add_paragraph(f"• 局限性：{_clean_prose_md(lim)}")

    # Move technical run metadata + full SHA-256 fingerprint manifest to Appendix so Page 1 stays clean!
    doc.add_heading("附录：审计技术元信息与文件清单（SHA-256 固化指纹）", level=1)
    tech_rows = [
        ["运行 ID", run_id],
        ["生成时间（UTC）", generated_at_utc],
        ["基线修订版本", f"rev {manifest_rev}"],
        ["只读保护拦截次数", f"{guard_blocks} 次"],
        ["原目录完整性校验", integrity_label],
    ]
    _add_styled_table(doc, ["元信息项", "数值"], tech_rows, verbatim_cols={1}, col_widths_cm=[5.0, 12.4])
    doc.add_paragraph("")
    file_rows = [
        [e["rel_path"], e["category"], f"{e['size_bytes']:,} B", e["sha256"][:16] + "…"]
        for e in manifest["files"]
    ]
    _add_styled_table(
        doc,
        ["相对路径", "分类", "大小", "SHA-256（前16位）"],
        file_rows,
        verbatim_cols={0, 3},
        col_widths_cm=[7.6, 3.2, 2.4, 4.2],
    )

    doc.save(staged_docx)

    # 3. POST-STAGING integrity check (catches mutations occurring DURING DOCX/XLSX/CSV generation! Fixes R2-P0-03)
    if args.skip_rehash and is_partial:
        integrity = {
            "ok": True,
            "checked_files": 0,
            "skipped": True,
            "verified_at": utcnow_iso(),
        }
    else:
        integrity = verify_manifest_integrity(manifest_path)

    release_tag = f"{run_id}-partial-{uuid.uuid4().hex[:6]}" if is_partial else f"{run_id}-{uuid.uuid4().hex[:6]}"
    releases_root = out_dir / "releases"
    releases_root.mkdir(parents=True, exist_ok=True)
    release_dir = releases_root / release_tag

    rel_docx = release_dir / docx_name
    rel_xlsx = release_dir / xlsx_name
    rel_csv = release_dir / csv_name
    rel_bundle = release_dir / bundle_name

    bundle = {
        "schema_version": "3.1",
        "run_id": run_id,
        "release_tag": release_tag,
        "decision": decision_code,
        "generated_at": utcnow_iso(),
        "partial": is_partial,
        "clean_mode": bool(args.clean),
        "manifest_revision": manifest_rev,
        "manifest_fingerprint": cur_mfp,
        "guard_blocked_writes": guard_blocks,
        "integrity": integrity,
        "manifest_ref": str(manifest_path),
        "manifest_files": [
            {"rel_path": e["rel_path"], "sha256": e["sha256"], "size_bytes": e["size_bytes"]}
            for e in manifest.get("files", [])
        ],
        "outputs": {
            "docx": str(rel_docx),
            "xlsx": str(rel_xlsx),
            "csv": str(rel_csv),
            "release_dir": str(release_dir),
        },
        "counts": {
            "confirmed": len(verified_confirmed),
            "unverified_candidates": len(unverified_candidates),
            "need_raw": len(need_raw),
            "unverifiable": len(unverifiable),
            "passed_controls": len(passed_controls),
        },
        "overall_conclusion": summary_text,
        "coverage_disclosure": coverage_disclosure,
        "retracted_notes": retracted_notes,
        "author_responses": author_responses,
        "findings": findings,
        "coverage": coverage,
        "passed_controls": passed_controls,
        "limitations": limitations,
    }
    atomic_write_json(staged_bundle, bundle)

    if not integrity["ok"]:
        _update_run_state(run_dir, status="INTEGRITY_FAILED", staging_dir=str(staging_dir))
        print(
            json.dumps(
                {
                    "ok": False,
                    "integrity_ok": False,
                    "published": False,
                    "staging_dir": str(staging_dir),
                    "integrity": integrity,
                    "counts": bundle["counts"],
                    "error": "原始论文目录在交付前复验时发现变更，已阻止发布；证据保留在 staging 目录。",
                },
                ensure_ascii=False,
            )
        )
        return 2

    # 4. Atomic publish: move complete staging folder into immutable releases/<release_tag>/ first,
    #    then atomically update ALL 5 files (DOCX, XLSX, CSV, Bundle, Pointer) inside ONE rollback transaction!
    final_docx = out_dir / docx_name
    final_xlsx = out_dir / xlsx_name
    final_csv = out_dir / csv_name
    final_bundle = out_dir / bundle_name
    pointer_name = "latest-partial.json" if is_partial else "latest-complete.json"
    final_pointer = out_dir / pointer_name

    # Preserve any author-filled draft/official CSV & XLSX before updating convenience copy
    _backup_existing_file(final_csv, run_dir / "backups", "prev_csv")
    _backup_existing_file(final_xlsx, run_dir / "backups", "prev_xlsx")
    # On interrupt export, NEVER overwrite an existing author-filled draft CSV/XLSX; write standalone snapshot instead
    if is_interrupt_export and is_partial and existing_author_notes:
        final_csv = out_dir / f"核查发现清单_中断草稿_{run_id}.csv"
        final_xlsx = out_dir / f"核查追踪表_中断草稿_{run_id}.xlsx"

    os.replace(staging_dir, release_dir)

    pointer_bytes = (
        json.dumps(
            {
                "run_id": run_id,
                "release_tag": release_tag,
                "decision": decision_code,
                "manifest_fingerprint": cur_mfp,
                "generated_at": utcnow_iso(),
                "partial": is_partial,
                "release_dir": str(release_dir),
                "bundle_path": str(rel_bundle),
                "docx_path": str(rel_docx),
                "xlsx_path": str(rel_xlsx),
                "csv_path": str(rel_csv),
                "convenience_bundle_path": str(final_bundle),
                "convenience_docx_path": str(final_docx),
                "convenience_xlsx_path": str(final_xlsx),
                "convenience_csv_path": str(final_csv),
                "manifest_path": str(manifest_path),
                "counts": bundle["counts"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    prev_backups: list[tuple[Path, bytes | None]] = []
    pairs = [
        (rel_docx, final_docx),
        (rel_xlsx, final_xlsx),
        (rel_csv, final_csv),
        (rel_bundle, final_bundle),
    ]
    tmp_copies: list[tuple[Path, Path]] = []
    try:
        for src, dst in pairs:
            prev_backups.append((dst, dst.read_bytes() if dst.exists() else None))
            tmp_dst = dst.with_name(f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.pubtmp")
            shutil.copy2(src, tmp_dst)
            tmp_copies.append((tmp_dst, dst))
        # Stage authoritative pointer inside the SAME transaction!
        prev_backups.append((final_pointer, final_pointer.read_bytes() if final_pointer.exists() else None))
        tmp_ptr = final_pointer.with_name(f".{final_pointer.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.pubtmp")
        tmp_ptr.write_bytes(pointer_bytes)
        tmp_copies.append((tmp_ptr, final_pointer))

        for tmp_dst, dst in tmp_copies:
            os.replace(tmp_dst, dst)
    except Exception as exc:
        # Roll back ALL 5 files (DOCX, XLSX, CSV, Bundle, Pointer) and track per-file rollback results
        for tmp_dst, _ in tmp_copies:
            try:
                tmp_dst.unlink(missing_ok=True)
            except Exception:
                pass
        rollback_errors: list[str] = []
        for dst, prev_bytes in prev_backups:
            try:
                if prev_bytes is None:
                    dst.unlink(missing_ok=True)
                else:
                    rb_tmp = dst.with_name(f".{dst.name}.rollback.{uuid.uuid4().hex[:6]}.tmp")
                    try:
                        rb_tmp.write_bytes(prev_bytes)
                        os.replace(rb_tmp, dst)
                    except Exception:
                        rb_tmp.unlink(missing_ok=True)
                        dst.write_bytes(prev_bytes)
            except Exception as rb_exc:
                rollback_errors.append(f"{dst.name}: {rb_exc}")

        if rollback_errors:
            _update_run_state(run_dir, status="ROLLBACK_FAILED", publish_error=str(exc), rollback_errors=rollback_errors)
            print(
                json.dumps(
                    {
                        "ok": False,
                        "published": False,
                        "integrity_ok": True,
                        "rollback_ok": False,
                        "rollback_failed": True,
                        "rollback_errors": rollback_errors,
                        "error": f"发布阶段失败且回滚不完整，请从 releases/ 核查恢复：{exc}; rollback_errors={rollback_errors}",
                    },
                    ensure_ascii=False,
                )
            )
            return 2

        _update_run_state(run_dir, status="FAILED", publish_error=str(exc))
        print(
            json.dumps(
                {
                    "ok": False,
                    "published": False,
                    "integrity_ok": True,
                    "rollback_ok": True,
                    "rollback_failed": False,
                    "error": f"发布阶段失败并已回滚，上一完整版本未受影响：{exc}",
                },
                ensure_ascii=False,
            )
        )
        return 2

    _update_run_state(
        run_dir,
        status="PARTIAL" if is_partial else "COMPLETED",
        decision=decision_code,
        release_dir=str(release_dir),
        bundle_path=str(rel_bundle),
        docx_path=str(rel_docx),
        xlsx_path=str(rel_xlsx),
        csv_path=str(rel_csv),
    )

    # Deterministic terminal summary_markdown with decision badge, coverage disclosure & true severity-ranked risks
    top_md_lines = [
        f"- **[{f.get('severity', '中')} · {'待复核' if f.get('verification_status') != 'verified' else (f.get('verdict') or '已复核')}] {f['id']}** `{_verbatim_text(f.get('location', ''))}` — {_clean_prose_md(f.get('description', ''))}"
        for f in ranked_priority[:3]
    ]
    open_cmd = "start" if os.name == "nt" else ("open" if sys.platform == "darwin" else "xdg-open")
    recheck_target = manifest.get("target_input") or manifest["root_dir"]
    next_step_cmd = (
        f"- 填写草稿后恢复终审：`/workflow resume audit`"
        if is_partial
        else f"- 修改后复核：`/audit --recheck \"{recheck_target}\"`"
    )
    summary_md = "\n".join(
        [
            f"### 论文数据固化审查结果 · `{decision_code}`",
            decision_banner,
            "",
            f"- 确认问题：**{len(verified_confirmed)}** 项｜待原始数据核实：**{len(need_raw)}** 项｜无法核实：**{len(unverifiable)}** 项｜正向对照：**{len(passed_controls)}** 项",
            f"- 完整性校验：{integrity_label}（只读保护拦截 {guard_blocks} 次）",
            f"- 已自动检查：{'；'.join(coverage_disclosure['checked_automatically'])}",
            *(
                [f"- 部分/受限核查：{'；'.join(coverage_disclosure['partial_or_skipped'])}"]
                if coverage_disclosure["partial_or_skipped"]
                else []
            ),
            f"- 未自动检查：{'；'.join(coverage_disclosure['not_checked_automatically'])}",
            *(["", "**高优先项：**", *top_md_lines] if top_md_lines else []),
            "",
            "**快速操作：**",
            f"- 打开 Word 报告：`{open_cmd} \"{final_docx}\"`",
            f"- 填写 Excel 追踪表：`{open_cmd} \"{final_xlsx}\"`",
            next_step_cmd,
        ]
    )

    print(
        json.dumps(
            {
                "ok": True,
                "run_id": run_id,
                "release_tag": release_tag,
                "release_dir": str(release_dir),
                "decision": decision_code,
                "published": True,
                "partial": is_partial,
                "docx_path": str(final_docx),
                "xlsx_path": str(final_xlsx),
                "csv_path": str(final_csv),
                "bundle_path": str(final_bundle),
                "immutable_bundle_path": str(rel_bundle),
                "integrity_ok": True,
                "counts": bundle["counts"],
                "summary_markdown": summary_md,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_unlock(args: argparse.Namespace) -> int:
    ldir = Path(args.lock_dir).expanduser().resolve() if args.lock_dir else locks_dir()
    integrity = None
    integrity_ok = True
    manifest_resolved = ""
    expected_root = ""
    expected_token = args.lock_token or ""

    if args.manifest:
        mpath = Path(args.manifest).expanduser().resolve()
        manifest_resolved = str(mpath)
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        expected_root = str(Path(manifest["root_dir"]).resolve())
        integrity = verify_manifest_integrity(mpath)
        integrity_ok = bool(integrity["ok"])
        rs_path = mpath.parent / "run_state.json"
        if not expected_token and rs_path.exists():
            try:
                expected_token = str(json.loads(rs_path.read_text(encoding="utf-8")).get("lock_token") or "")
            except Exception:
                pass

    # Locate the directory lock owned by args.run_id
    lock_candidates: list[Path] = []
    if expected_root:
        p = _dir_lock_path(ldir, expected_root)
        if p.exists():
            lock_candidates.append(p)
    if not lock_candidates and ldir.exists():
        lock_candidates.extend(sorted(ldir.glob("*.json")))

    released = False
    mismatch_err = ""
    for lock_path in lock_candidates:
        with _dir_lock_mutex(lock_path):
            if not lock_path.exists():
                continue
            try:
                ldata = json.loads(lock_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(ldata, dict):
                continue
            if not _is_valid_lock_payload(ldata):
                mismatch_err = f"Corrupt or incomplete lock payload (missing required token/fields) in {lock_path}"
                continue
            if ldata.get("active") is not True:
                mismatch_err = f"Lock is not active for run_id={args.run_id}"
                continue
            if expected_root and ldata.get("locked_root") == expected_root and ldata.get("run_id") != args.run_id:
                mismatch_err = f"Directory lock owned by {ldata.get('run_id')!r}, not {args.run_id!r}"
                continue
            if ldata.get("run_id") != args.run_id:
                continue
            if manifest_resolved and ldata.get("manifest_path") != manifest_resolved:
                mismatch_err = f"Manifest mismatch for run_id={args.run_id}"
                continue
            # Strictly require a non-empty matching lock_token (fixes R5-01)
            stored_token = str(ldata.get("lock_token") or "")
            if not stored_token or not expected_token or stored_token != expected_token:
                mismatch_err = f"Invalid or missing lock_token for run_id={args.run_id}"
                continue
            lock_path.unlink(missing_ok=True)
            released = True
            break

    if not released:
        err_out = mismatch_err or f"No active lock found for run_id={args.run_id}"
        print(
            json.dumps(
                {
                    "ok": False,
                    "run_id": args.run_id,
                    "released": False,
                    "integrity_ok": integrity_ok,
                    "error": err_out,
                },
                ensure_ascii=False,
            )
        )
        return 2

    mirror_preserved = ""
    if args.manifest:
        m_run_dir = Path(args.manifest).expanduser().resolve().parent
        if integrity_ok:
            _cleanup_readonly_mirror(m_run_dir)
        else:
            # Preserve intact read-only mirror for recovery if original files were modified during audit (fixes R4-P1-2!)
            cand_mirror = m_run_dir / "readonly_mirror"
            if cand_mirror.exists():
                mirror_preserved = str(cand_mirror)

    out_unl: dict[str, Any] = {
        "ok": integrity_ok,
        "run_id": args.run_id,
        "released": released,
        "integrity_ok": integrity_ok,
        "integrity": integrity,
    }
    if mirror_preserved:
        out_unl["mirror_preserved_for_recovery"] = mirror_preserved
    print(json.dumps(out_unl, ensure_ascii=False))
    return 0 if integrity_ok else 2


def cmd_preflight(args: argparse.Namespace) -> int:
    """Unified Phase 1 command: inventory + scan + active-lane lineage/figures + recheck-diff in ONE deterministic call.
    Auto-releases the acquired lock if any step raises an unexpected error!
    """
    import io as _io
    from contextlib import redirect_stdout

    def _call_sub(fn, ns: argparse.Namespace) -> tuple[int, dict[str, Any]]:
        buf = _io.StringIO()
        with redirect_stdout(buf):
            rc = fn(ns)
        raw = buf.getvalue().strip()
        try:
            data = json.loads(raw.splitlines()[-1]) if raw else {}
        except Exception:
            data = {"ok": False, "raw": raw}
        return rc, data

    if int(getattr(args, "max_pages", 0)) < 0:
        print(json.dumps({"ok": False, "error": f"--max-pages 必须为 0（不限）或正整数，收到：{args.max_pages}"}, ensure_ascii=False))
        return 2

    inv_ns = argparse.Namespace(
        root=args.root,
        out=args.out,
        run_id=args.run_id,
        session_id=args.session_id,
        no_lock=args.no_lock,
        lock_dir=args.lock_dir,
    )
    rc_inv, inv_data = _call_sub(cmd_inventory, inv_ns)
    if rc_inv != 0 or not inv_data.get("ok"):
        print(json.dumps(inv_data, ensure_ascii=False))
        return rc_inv

    mpath = inv_data["manifest_path"]
    out_dir = Path(inv_data["out_dir"])
    run_dir = Path(inv_data["run_dir"])
    active_lanes = list(inv_data.get("active_lanes", []))
    lock_path = Path(inv_data["lock_path"]) if inv_data.get("lock_path") else None
    lock_token = str(inv_data.get("lock_token") or "")
    run_id = str(inv_data.get("run_id") or "")

    try:
        rc_scan, scan_data = _call_sub(cmd_scan, argparse.Namespace(manifest=mpath, out=""))
        lineage_path = ""
        lineage_incomplete = False
        if "lane_wetlab_lineage" in active_lanes:
            _, lin_data = _call_sub(cmd_lineage, argparse.Namespace(manifest=mpath, out=""))
            lineage_path = str(lin_data.get("lineage_report_path") or "")
            lineage_incomplete = bool(lin_data.get("coverage_incomplete"))

        figures_path = ""
        figures_incomplete = False
        if "lane_figures_wb" in active_lanes:
            _, fig_data = _call_sub(
                cmd_figures,
                argparse.Namespace(
                    manifest=mpath,
                    out="",
                    dpi=args.dpi,
                    max_pages=args.max_pages,
                    batch_size=getattr(args, "batch_size", 20),
                ),
            )
            figures_path = str(fig_data.get("figures_index_path") or "")
            figures_incomplete = bool(fig_data.get("coverage_incomplete"))

        recheck_path = ""
        recheck_warning = ""
        # Pick the NEWER round between latest-complete.json and latest-partial.json (by bundle & tracking mtime! Fixes R3-P1-2)
        round_candidates: list[tuple[float, Path, bool]] = []
        for ptr_name, direct_name, is_p, track_pair in (
            ("latest-complete.json", "solidification_bundle.json", False, ("核查追踪表.xlsx", "核查发现清单.csv")),
            ("latest-partial.json", "solidification_bundle.partial.json", True, ("核查追踪表_阶段性草稿.xlsx", "核查发现清单_阶段性草稿.csv")),
        ):
            cand_bundle: Path | None = None
            ptr_fp = out_dir / ptr_name
            if ptr_fp.exists():
                try:
                    p_obj = json.loads(ptr_fp.read_text(encoding="utf-8"))
                    c_p = Path(str(p_obj.get("bundle_path") or ""))
                    if c_p.exists():
                        cand_bundle = c_p
                except Exception:
                    pass
            if cand_bundle is None and (out_dir / direct_name).exists():
                cand_bundle = out_dir / direct_name
            if cand_bundle is not None:
                ts_vals = [cand_bundle.stat().st_mtime]
                if ptr_fp.exists():
                    ts_vals.append(ptr_fp.stat().st_mtime)
                for tn in track_pair:
                    tf = out_dir / tn
                    if tf.exists():
                        ts_vals.append(tf.stat().st_mtime)
                round_candidates.append((max(ts_vals), cand_bundle, is_p))

        prev_bundle: Path | None = None
        prev_is_partial = False
        if round_candidates:
            round_candidates.sort(key=lambda x: x[0], reverse=True)
            _, prev_bundle, prev_is_partial = round_candidates[0]

        if prev_bundle is not None:
            cand_pair = (
                ("核查追踪表_阶段性草稿.xlsx", "核查发现清单_阶段性草稿.csv")
                if prev_is_partial
                else ("核查追踪表.xlsx", "核查发现清单.csv")
            )
            existing_tracks = [str(out_dir / nm) for nm in cand_pair if (out_dir / nm).exists()]
            track1 = existing_tracks[0] if len(existing_tracks) >= 1 else ""
            track2 = existing_tracks[1] if len(existing_tracks) >= 2 else ""
            rc_rec, rec_data = _call_sub(
                cmd_recheck_diff,
                argparse.Namespace(
                    manifest=mpath,
                    prev_bundle=str(prev_bundle),
                    csv=track1,
                    csv2=track2,
                    note=args.note or "",
                    out=str(run_dir),
                ),
            )
            if rc_rec == 0:
                recheck_path = str(rec_data.get("recheck_context_path") or "")
            else:
                recheck_warning = str(rec_data.get("error") or f"recheck-diff exited with code {rc_rec}")

        cov_incomplete = bool(scan_data.get("coverage_incomplete") or lineage_incomplete or figures_incomplete)
        print(
            json.dumps(
                {
                    "ok": rc_scan == 0,
                    "run_id": run_id,
                    "lock_token": lock_token,
                    "lock_path": str(lock_path) if lock_path else "",
                    "manifest_fingerprint": inv_data.get("manifest_fingerprint", ""),
                    "root_dir": str(json.loads(Path(mpath).read_text(encoding="utf-8")).get("root_dir", "")),
                    "readonly_mirror_dir": str(inv_data.get("readonly_mirror_dir") or ""),
                    "out_dir": str(out_dir),
                    "run_dir": str(run_dir),
                    "manifest_path": mpath,
                    "scan_summary_path": str(scan_data.get("scan_summary_path") or ""),
                    "lineage_report_path": lineage_path,
                    "figures_index_path": figures_path,
                    "recheck_context_path": recheck_path,
                    "recheck_warning": recheck_warning,
                    "file_count": inv_data.get("file_count", 0),
                    "active_lanes": active_lanes,
                    "coverage_incomplete": cov_incomplete,
                    "scan_highlights": scan_data.get("highlights", {}),
                },
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:
        if lock_path is not None and lock_token:
            _release_lock_file_owned(lock_path, run_id, lock_token)
        print(json.dumps({"ok": False, "error": f"preflight failed: {exc}", "run_id": run_id}, ensure_ascii=False))
        return 1


def _parse_a1_range(rng: str) -> tuple[int, int, int, int]:
    """Parse A1 range like B2:B9 into 0-based (r1, c1, r2, c2)."""
    def _col_to_idx(col: str) -> int:
        n = 0
        for ch in col.upper():
            n = n * 26 + (ord(ch) - ord("A") + 1)
        return n - 1

    m = re.match(r"^\s*([A-Za-z]+)(\d+)(?::([A-Za-z]+)(\d+))?\s*$", rng)
    if not m:
        raise ValueError(f"Invalid A1 range: {rng!r}")
    c1, r1 = _col_to_idx(m.group(1)), int(m.group(2)) - 1
    c2 = _col_to_idx(m.group(3)) if m.group(3) else c1
    r2 = int(m.group(4)) - 1 if m.group(4) else r1
    return min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)


def cmd_calc(args: argparse.Namespace) -> int:
    """Official read-only statistical recomputation helper on Excel/CSV ranges (reduces arbitrary shell code)."""
    fp = _clean_user_path(args.file)
    if not fp.exists():
        print(json.dumps({"ok": False, "error": f"File not found: {fp}"}, ensure_ascii=False))
        return 1
    sheets, _, errs, _ = _read_excel_sheets(fp)
    if errs or not sheets:
        print(json.dumps({"ok": False, "error": "; ".join(errs) or "No readable sheets"}, ensure_ascii=False))
        return 1
    if args.sheet:
        sh = next((s for s in sheets if s["name"] == args.sheet), None)
        if sh is None:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"Sheet not found: {args.sheet!r}",
                        "available_sheets": [s["name"] for s in sheets],
                    },
                    ensure_ascii=False,
                )
            )
            return 2
    else:
        sh = sheets[0]
    rows = sh["rows"]

    def _extract_nums(rng_str: str) -> list[float]:
        r1, c1, r2, c2 = _parse_a1_range(rng_str)
        vals: list[float] = []
        for r_i in range(r1, min(r2 + 1, len(rows))):
            row = rows[r_i]
            for c_i in range(c1, min(c2 + 1, len(row))):
                fv = _as_float(row[c_i])
                if fv is not None:
                    vals.append(fv)
        return vals

    try:
        vals_a = _extract_nums(args.range)
        vals_b = _extract_nums(args.range2) if args.range2 else []
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2

    res: dict[str, Any] = {"ok": True, "file": str(fp), "sheet": sh["name"], "range": args.range, "n": len(vals_a)}
    if vals_a:
        res["sum"] = round(sum(vals_a), 8)
        res["mean"] = round(statistics.mean(vals_a), 8)
        res["median"] = round(statistics.median(vals_a), 8)
        res["min"] = min(vals_a)
        res["max"] = max(vals_a)
        if len(vals_a) >= 2:
            sd = statistics.stdev(vals_a)
            res["sd"] = round(sd, 8)
            res["sem"] = round(sd / math.sqrt(len(vals_a)), 8)
    if vals_a and vals_b and len(vals_a) >= 2 and len(vals_b) >= 2:
        try:
            from scipy import stats as sp_stats

            t_s, p_s = sp_stats.ttest_ind(vals_a, vals_b, equal_var=True)
            t_w, p_w = sp_stats.ttest_ind(vals_a, vals_b, equal_var=False)
            res["range2"] = args.range2
            res["n2"] = len(vals_b)
            res["mean2"] = round(statistics.mean(vals_b), 8)
            res["ttest_student"] = {"t": round(float(t_s), 6), "p_two_tailed": float(p_s)}
            res["ttest_welch"] = {"t": round(float(t_w), 6), "p_two_tailed": float(p_w)}
        except Exception as exc:
            res["ttest_error"] = str(exc)
    print(json.dumps(res, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="paper_audit.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_env = sub.add_parser("ensure-env")
    p_env.add_argument("--check-only", action="store_true")
    p_env.add_argument("--venv-dir", default="")

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--root", required=True)
    p_pre.add_argument("--out", default="")
    p_pre.add_argument("--run-id", default="")
    p_pre.add_argument("--session-id", default="")
    p_pre.add_argument("--no-lock", action="store_true")
    p_pre.add_argument("--lock-dir", default="")
    p_pre.add_argument("--note", default="")
    p_pre.add_argument("--dpi", type=int, default=250)
    p_pre.add_argument("--max-pages", type=int, default=0)
    p_pre.add_argument("--batch-size", type=int, default=20)

    p_inv = sub.add_parser("inventory")
    p_inv.add_argument("--root", required=True)
    p_inv.add_argument("--out", default="")
    p_inv.add_argument("--run-id", default="")
    p_inv.add_argument("--session-id", default="")
    p_inv.add_argument("--no-lock", action="store_true")
    p_inv.add_argument("--lock-dir", default="")

    p_scan = sub.add_parser("scan")
    p_scan.add_argument("--manifest", required=True)
    p_scan.add_argument("--out", default="")

    p_lin = sub.add_parser("lineage")
    p_lin.add_argument("--manifest", required=True)
    p_lin.add_argument("--out", default="")

    p_fig = sub.add_parser("figures")
    p_fig.add_argument("--manifest", required=True)
    p_fig.add_argument("--out", default="")
    p_fig.add_argument("--dpi", type=int, default=250)
    p_fig.add_argument("--max-pages", type=int, default=0)
    p_fig.add_argument("--batch-size", type=int, default=20)

    p_calc = sub.add_parser("calc")
    p_calc.add_argument("--file", required=True)
    p_calc.add_argument("--sheet", default="")
    p_calc.add_argument("--range", required=True)
    p_calc.add_argument("--range2", default="")

    p_rec = sub.add_parser("recheck-diff")
    p_rec.add_argument("--manifest", required=True)
    p_rec.add_argument("--prev-bundle", required=True)
    p_rec.add_argument("--csv", default="")
    p_rec.add_argument("--csv2", default="")
    p_rec.add_argument("--note", default="")
    p_rec.add_argument("--out", default="")

    p_ref = sub.add_parser("refresh-manifest")
    p_ref.add_argument("--manifest", required=True)

    p_ckpt = sub.add_parser("save-checkpoint")
    p_ckpt.add_argument("--run-dir", required=True)
    p_ckpt.add_argument("--run-id", required=True)
    p_ckpt.add_argument("--phase", required=True)
    p_ckpt.add_argument("--input", required=True)
    p_ckpt.add_argument("--lock-dir", default="")

    p_ver = sub.add_parser("verify-integrity")
    p_ver.add_argument("--manifest", required=True)

    p_exp = sub.add_parser("export-report")
    p_exp.add_argument("--findings", required=True)
    p_exp.add_argument("--manifest", required=True)
    p_exp.add_argument("--out-dir", required=True)
    p_exp.add_argument("--title", default="")
    p_exp.add_argument("--clean", action="store_true", default=True)
    p_exp.add_argument("--partial", action="store_true", default=False)
    p_exp.add_argument("--skip-rehash", action="store_true", default=False)
    p_exp.add_argument("--interrupt", action="store_true", default=False)
    p_exp.add_argument("--lock-dir", default="")

    p_unl = sub.add_parser("unlock")
    p_unl.add_argument("--run-id", required=True)
    p_unl.add_argument("--manifest", default="")
    p_unl.add_argument("--lock-token", default="")
    p_unl.add_argument("--lock-dir", default="")

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    dispatch = {
        "ensure-env": cmd_ensure_env,
        "preflight": cmd_preflight,
        "inventory": cmd_inventory,
        "scan": cmd_scan,
        "lineage": cmd_lineage,
        "figures": cmd_figures,
        "calc": cmd_calc,
        "recheck-diff": cmd_recheck_diff,
        "refresh-manifest": cmd_refresh_manifest,
        "save-checkpoint": cmd_save_checkpoint,
        "verify-integrity": cmd_verify_integrity,
        "export-report": cmd_export_report,
        "unlock": cmd_unlock,
    }
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
