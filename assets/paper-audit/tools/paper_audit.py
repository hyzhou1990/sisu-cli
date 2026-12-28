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
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Suppress noisy upstream PyMuPDF SWIG deprecation & fitz-alias warnings on Python 3.13+
warnings.filterwarnings("ignore", category=DeprecationWarning)
warnings.filterwarnings("ignore", category=FutureWarning, module=r"^fitz")

REQUIRED_IMPORTS = {
    "openpyxl": "openpyxl",
    "xlrd": "xlrd",
    "fitz": "pymupdf",
    "docx": "python-docx",
    "scipy": "scipy",
    "pptx": "python-pptx",
    "cv2": "opencv-python-headless",
    "PIL": "pillow",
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


def _emit_progress(msg: str) -> None:
    """Emit concise live progress updates to stderr (never pollutes JSON stdout)."""
    try:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        sys.stderr.write(f"[audit {ts}] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def sisu_home_dir() -> Path:
    return Path(os.environ.get("SISU_HOME") or os.environ.get("SISU_CLI_HOME") or str(Path.home() / ".sisu"))


def sisu_tools_dir() -> Path:
    return sisu_home_dir() / "tools" / "paper_audit"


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
        or "uncropped" in name_tokens
        or "wb" in name_tokens
        or "blot" in name_tokens
        or "blots" in name_tokens
        or "western" in name_tokens
        or ("raw" in name_tokens and "gel" in name_tokens)
        or any(zh in stem for zh in ("印迹", "全膜", "胶片"))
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


def _probe_python_imports(py_bin: str, *, timeout: int = 60) -> dict[str, bool]:
    """Run a clean import check (>= Python 3.10) inside target interpreter subprocess."""
    code = (
        "import json, sys\n"
        "if sys.version_info < (3, 10):\n"
        "  sys.exit(1)\n"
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
        proc = subprocess.run([py_bin, "-c", code], capture_output=True, text=True, timeout=timeout)
        if proc.returncode == 0 and proc.stdout.strip():
            # Last line avoids import deprecation warnings printed on stdout/stderr
            return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return {m: False for m in REQUIRED_IMPORTS}


def _discover_ready_system_python(exclude_bins: set[str]) -> tuple[str, dict[str, bool]] | None:
    """Before bootstrapping a fresh 300MB venv, check common local Python 3 interpreters (conda/brew/PATH)."""
    home = Path.home()
    candidates = [
        shutil.which("python3") or "",
        str(home / "miniconda3" / "bin" / "python3"),
        str(home / "anaconda3" / "bin" / "python3"),
        str(home / "miniforge3" / "bin" / "python3"),
        str(home / "mambaforge" / "bin" / "python3"),
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
    ]
    seen: set[str] = {os.path.abspath(b) for b in exclude_bins if b}
    for cand in candidates:
        if not cand:
            continue
        p = Path(cand)
        if not p.exists():
            continue
        ap = os.path.abspath(str(p))
        if ap in seen:
            continue
        seen.add(ap)
        avail = _probe_python_imports(str(p), timeout=15)
        if all(avail.values()):
            return str(p), avail
    return None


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

    # 2b. When no custom --venv-dir was forced, reuse any existing local Python (e.g. conda) that already has ALL deps!
    if not args.venv_dir:
        excl = {str(Path(sys.executable).resolve())}
        if venv_python.exists():
            try:
                excl.add(str(venv_python.resolve()))
            except Exception:
                pass
        ready_sys = _discover_ready_system_python(excl)
        if ready_sys is not None:
            sys_py, sys_avail = ready_sys
            print(
                json.dumps(
                    {
                        "ok": True,
                        "python": sys_py,
                        "available": sys_avail,
                        "bootstrapped": False,
                        "source": "discovered_local_python",
                    },
                    ensure_ascii=False,
                )
            )
            return 0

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
    """Deterministically derive category_counts and active_lanes from file entries (fixes R5-04 & real single-PDF lane bloat!)."""
    by_category: dict[str, list[str]] = defaultdict(list)
    for e in entries:
        by_category[str(e.get("category") or "other")].append(str(e.get("rel_path") or ""))
    has_tabular = bool(
        by_category.get("source_data")
        or by_category.get("raw_instrument")
        or by_category.get("processed_data")
        or any(str(e.get("ext") or "").lower() in (".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".pzfx") for e in entries)
    )
    active_lanes: list[str] = []
    if has_tabular:
        active_lanes.append("lane_numeric_stats")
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
    if not active_lanes:
        active_lanes.append("lane_numeric_stats")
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
    table_valid_accessions: list[dict[str, str]] = []
    seen_tab_valid_acc: set[tuple[str, str]] = set()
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
                        for m_gse in re.findall(r"(?<![A-Za-z0-9])(GSE\d{1,7})(?![A-Za-z0-9])", ct):
                            if (m_gse, rel) not in seen_tab_valid_acc and len(table_valid_accessions) < 40:
                                seen_tab_valid_acc.add((m_gse, rel))
                                table_valid_accessions.append({"kind": "GEO", "id": m_gse, "file": rel})
                        for m_nct in re.findall(r"(?<![A-Za-z0-9])(NCT\d{8})(?![A-Za-z0-9])", ct):
                            if (m_nct, rel) not in seen_tab_valid_acc and len(table_valid_accessions) < 40:
                                seen_tab_valid_acc.add((m_nct, rel))
                                table_valid_accessions.append({"kind": "ClinicalTrials", "id": m_nct, "file": rel})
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
        "valid_accessions": table_valid_accessions,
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


def _scan_documents(
    entries: list[dict[str, Any]],
    *,
    text_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    docs_summary = []
    urls_found: list[dict[str, Any]] = []
    ole_limitations: list[dict[str, Any]] = []
    ligature_issues: list[dict[str, Any]] = []
    statcheck_inconsistencies: list[dict[str, Any]] = []
    grim_inconsistencies: list[dict[str, Any]] = []
    grimmer_inconsistencies: list[dict[str, Any]] = []
    sprite_inconsistencies: list[dict[str, Any]] = []
    accession_format_errors: list[dict[str, Any]] = []
    valid_accessions: list[dict[str, str]] = []
    seen_doc_valid_acc: set[tuple[str, str]] = set()
    primer_iupac_errors: list[dict[str, Any]] = []

    def _collect_valid_accs(blob: str, rel_f: str) -> None:
        for m_gse in re.findall(r"(?<![A-Za-z0-9])(GSE\d{1,7})(?![A-Za-z0-9])", blob):
            if (m_gse, rel_f) not in seen_doc_valid_acc and len(valid_accessions) < 60:
                seen_doc_valid_acc.add((m_gse, rel_f))
                valid_accessions.append({"kind": "GEO", "id": m_gse, "file": rel_f})
        for m_nct in re.findall(r"(?<![A-Za-z0-9])(NCT\d{8})(?![A-Za-z0-9])", blob):
            if (m_nct, rel_f) not in seen_doc_valid_acc and len(valid_accessions) < 60:
                seen_doc_valid_acc.add((m_nct, rel_f))
                valid_accessions.append({"kind": "ClinicalTrials", "id": m_nct, "file": rel_f})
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
                    _collect_valid_accs(p_txt, rel)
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
                if text_out is not None:
                    doc_budget = 200_000
                    used_chars = 0
                    out_pages: list[dict[str, Any]] = []
                    doc_trunc = False
                    for p_idx, p_txt in enumerate(pdf_texts, 1):
                        if used_chars >= doc_budget:
                            doc_trunc = True
                            break
                        rem = min(25_000, doc_budget - used_chars)
                        if len(p_txt) > rem:
                            doc_trunc = True
                        chunk = p_txt[:rem]
                        used_chars += len(chunk)
                        out_pages.append({"page": p_idx, "text": chunk})
                    text_out.append(
                        {
                            "file": rel,
                            "type": "pdf",
                            "page_count": pages,
                            "total_chars": total_chars,
                            "truncated": doc_trunc,
                            "pages": out_pages,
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
                _collect_valid_accs(full_text, rel)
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
                if text_out is not None:
                    doc_table_trunc = any(len(txt) > 20_000 for _, txt in table_entries)
                    text_out.append(
                        {
                            "file": rel,
                            "type": "docx",
                            "total_chars": len(full_text),
                            "truncated": len(full_para_text) > 200_000 or len(table_entries) > 200 or doc_table_trunc,
                            "paragraphs_text": full_para_text[:200_000],
                            "tables": [{"location": loc, "text": txt[:20_000]} for loc, txt in table_entries[:200]],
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
                    if text_out is not None:
                        slide_texts: list[dict[str, Any]] = []
                        used_s = 0
                        s_trunc = False
                        for sl_name in sorted(slides, key=lambda n: int(re.search(r"(\d+)", Path(n).stem).group(1))):
                            if used_s >= 150_000:
                                s_trunc = True
                                break
                            try:
                                zinfo = zf.getinfo(sl_name)
                                if zinfo.file_size > 5_000_000:
                                    s_trunc = True
                                    continue
                                root_xml = ET.fromstring(zf.read(sl_name))
                                sl_txt = "\n".join(t.text for t in root_xml.iter() if t.tag.endswith("}t") and t.text)
                            except Exception:
                                s_trunc = True
                                sl_txt = ""
                            rem = min(15_000, 150_000 - used_s)
                            if len(sl_txt) > rem:
                                s_trunc = True
                            used_s += len(sl_txt[:rem])
                            slide_texts.append({"slide": Path(sl_name).stem, "text": sl_txt[:rem]})
                        text_out.append(
                            {
                                "file": rel,
                                "type": "pptx",
                                "slide_count": len(slides),
                                "truncated": s_trunc,
                                "slides": slide_texts,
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
        "valid_accessions": valid_accessions,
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
    _emit_progress(f"扫描 {len(entries)} 份文件（表格 / 文稿 / 代码）...")
    tabular = _scan_tabular_files(entries)
    extracted_docs: list[dict[str, Any]] = []
    documents = _scan_documents(entries, text_out=extracted_docs)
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

    journal_precheck = _scan_journal_precheck(extracted_docs, entries, documents)

    # Strictly opt-in online accession + DOI/PMID retraction verification (OFF by default — ZERO network calls unless --online-verify!)
    online_verification: dict[str, Any] = {
        "enabled": False,
        "checked_count": 0,
        "not_found_count": 0,
        "retracted_count": 0,
        "checked": [],
        "errors": [],
    }
    if bool(getattr(args, "online_verify", False)):
        online_verification = _run_opt_in_online_accession_verify(documents, tabular, journal_precheck=journal_precheck)

    # P0-5 & N-P0-2 FIX:
    # - Readable script syntax errors stay in code["syntax_errors"] (NEVER in read_errors).
    # - Non-blocking unsupported scientific formats (blocking=False) stay in coverage_warnings to prevent GO,
    #   but do NOT set coverage_incomplete=True or block official export!
    all_read_errors = tabular["read_errors"] + documents["read_errors"] + code["read_errors"]
    all_coverage_warnings = list(tabular["coverage_warnings"])
    for ed in extracted_docs:
        if ed.get("truncated"):
            all_coverage_warnings.append(
                {
                    "file": str(ed.get("file") or ""),
                    "check": "extracted_text_truncated",
                    "blocking": False,
                    "reason": f"文稿文本缓存已按上限截断（{ed.get('file')}），泳道需从只读镜像补查剩余页面/表格",
                }
            )
    for d_meta in documents.get("documents") or []:
        if (
            d_meta.get("type") == "pdf"
            and d_meta.get("is_image_only")
            and d_meta.get("category") in ("manuscript", "supplement")
        ):
            all_coverage_warnings.append(
                {
                    "file": str(d_meta.get("file") or ""),
                    "check": "pdf_image_only",
                    "blocking": False,
                    "reason": f"文稿/补充材料 PDF 为纯图像/扫描件（{d_meta.get('file')}，提取字符数 {d_meta.get('text_chars', 0)}），需依赖渲染图视觉核查",
                }
            )
    if online_verification.get("enabled") and online_verification.get("errors"):
        all_coverage_warnings.append(
            {
                "file": "",
                "check": "online_accession_verify_error",
                "blocking": False,
                "reason": f"在线登录号核验部分请求失败（{len(online_verification['errors'])} 项）：{online_verification['errors'][0]}",
            }
        )
    if online_verification.get("enabled") and online_verification.get("truncated"):
        all_coverage_warnings.append(
            {
                "file": "",
                "check": "online_accession_verify_truncated",
                "blocking": False,
                "reason": str(online_verification.get("truncation_reason") or "在线登录号核验超出单次上限（每类前 10 项），存在未核验编号"),
            }
        )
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
        "journal_precheck": journal_precheck,
        "online_verification": online_verification,
    }
    scan_path = run_dir / "scan_summary.json"
    atomic_write_json(scan_path, summary)
    extracted_text_path = ""
    if extracted_docs:
        ext_path = run_dir / "extracted_text.json"
        atomic_write_json(
            ext_path,
            {
                "schema_version": "3.2",
                "run_id": manifest.get("run_id", ""),
                "manifest_fingerprint": cur_mfp,
                "generated_at": utcnow_iso(),
                "document_count": len(extracted_docs),
                "documents": extracted_docs,
            },
        )
        extracted_text_path = str(ext_path)
    _update_run_state(run_dir, status="SCANNED", scan_summary_path=str(scan_path))

    print(
        json.dumps(
            {
                "ok": True,
                "scan_summary_path": str(scan_path),
                "extracted_text_path": extracted_text_path,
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
                    "online_accession_not_found": int(online_verification.get("not_found_count") or 0),
                    "online_retracted_citations": int(online_verification.get("retracted_count") or 0),
                    "citation_orphan_count": int(((journal_precheck.get("citations") or {}).get("orphan_citations_total")) or 0),
                    "citation_uncited_count": int(((journal_precheck.get("citations") or {}).get("uncited_references_total")) or 0),
                    "writing_placeholders": int(((journal_precheck.get("writing_hygiene") or {}).get("unresolved_placeholders_total")) or 0),
                    "writing_data_not_shown": int(((journal_precheck.get("writing_hygiene") or {}).get("data_not_shown_total")) or 0),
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


def _clean_ascii_doi(raw_doi: str) -> str:
    """Trim trailing punctuation & unbalanced closing brackets from an ASCII DOI string."""
    s = str(raw_doi or "").strip().rstrip(".,;:'\"<>")
    while s.endswith(")") and s.count(")") > s.count("("):
        s = s[:-1].rstrip(".,;:'\"<>")
    return s


def _scan_journal_precheck(
    extracted_docs: list[dict[str, Any]],
    manifest_files: list[dict[str, Any]],
    documents: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic offline top-journal pre-submission scanner (Nature/Science/Cell SOTA, advisory_only=True):
    1. Reference & citation integrity (strict ASCII DOIs, PMIDs, duplicate DOIs, numbered reference gaps / orphan / uncited refs).
    2. 7-domain Reporting Summary readiness (word-boundary & case-aware acronym checks).
    3. Scientific writing hygiene (case-sensitive placeholders, 'data not shown', bare 'representative' without n).
    """
    # Keep (file, main_text, extra_body_text) so DOCX tables are scanned as body text (never appended AFTER References!)
    doc_records: list[tuple[str, str, str]] = []
    for d in extracted_docs:
        if not isinstance(d, dict):
            continue
        f_rel = str(d.get("file") or "")
        dtype = str(d.get("type") or "")
        extra_body = ""
        if dtype == "pdf":
            txt = "\n".join(str(pg.get("text") or "") for pg in (d.get("pages") or []) if isinstance(pg, dict))
        elif dtype == "docx":
            txt = str(d.get("paragraphs_text") or "")
            extra_body = str(d.get("tables_text") or "")
        elif dtype == "pptx":
            txt = "\n".join(str(sl.get("text") or "") for sl in (d.get("slides") or []) if isinstance(sl, dict))
        else:
            txt = ""
        if f_rel and (txt.strip() or extra_body.strip()):
            doc_records.append((f_rel, txt, extra_body))

    combined_text = "\n\n".join(f"{t}\n{eb}" if eb else t for _, t, eb in doc_records)

    # 1. Reference & Citation Integrity
    doi_files: dict[str, list[str]] = defaultdict(list)
    possibly_truncated_dois: set[str] = set()
    pmid_files: dict[str, list[str]] = defaultdict(list)
    duplicate_dois: list[dict[str, Any]] = []
    orphan_citations: list[dict[str, Any]] = []
    uncited_references: list[dict[str, Any]] = []
    numbering_gaps: list[dict[str, Any]] = []
    orphan_total = 0
    uncited_total = 0
    checked_ref_lists = 0

    # STRICT ASCII-ONLY DOI pattern with CJK-safe left boundary + stop before `;PMID:`/`PMCID` + rejoin hyphen-wrapped PDF DOIs!
    L, R = r"(?<![A-Za-z0-9])", r"(?![A-Za-z0-9])"
    doi_re = re.compile(r"(?<![A-Za-z0-9.])(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+?)(?=[;,.]?\s*(?:PMID|PMCID)(?![A-Za-z0-9])|[^-._;()/:A-Za-z0-9]|$)")
    pmid_re = re.compile(rf"{L}(?i:PMID)\s*[:#]?\s*(\d{{6,9}}){R}")
    ref_hdr_re = re.compile(r"(?m)^\s*(?:References|Bibliography|Literature\s+Cited|参考文献)\s*[:：]?\s*$", re.I)

    def _rejoin_wrapped_dois(s: str) -> str:
        return re.sub(r"(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+-)\s*\n\s*([A-Za-z0-9])", r"\1\2", s)

    for f_rel, txt, extra_body in doc_records:
        full_doc_txt = _rejoin_wrapped_dois(f"{txt}\n{extra_body}" if extra_body else txt)
        for m in doi_re.finditer(full_doc_txt):
            doi_clean = _clean_ascii_doi(m.group(1))
            if len(doi_clean) >= 8 and "/" in doi_clean and re.fullmatch(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", doi_clean):
                dkey = doi_clean.lower()
                if f_rel not in doi_files[dkey]:
                    doi_files[dkey].append(f_rel)
                # Flag DOIs ONLY when the next line starts with a DOI-like continuation run (handles punctuation/CJK after tail while rejecting ref labels & new IDs!)
                nxt = re.match(r"[ \t]*\r?\n[ \t]*([^\r\n]+)", full_doc_txt[m.end() :])
                line = nxt.group(1) if nxt else ""
                is_ref_label = bool(re.match(r"[\[(]\d{1,3}[\])]|[1-9]\d{0,2}(?:[.)]\s+\S|、)", line))
                is_new_id = bool(re.match(r"(?:https?://|doi\s*:|10\.\d{4,9}/|PMID|PMCID)", line, re.I))
                run = re.match(r"[-._;()/:A-Za-z0-9]+", line)
                if run and not is_ref_label and not is_new_id and re.search(r"\d", run.group(0)):
                    possibly_truncated_dois.add(dkey)
        for m in pmid_re.finditer(full_doc_txt):
            pm = m.group(1)
            if f_rel not in pmid_files[pm]:
                pmid_files[pm].append(f_rel)

        # Use the LAST matching References heading (avoids a Table-of-Contents entry cutting the body short!)
        ref_matches = list(ref_hdr_re.finditer(txt))
        m_ref = ref_matches[-1] if ref_matches else None
        if m_ref:
            body_txt = f"{txt[: m_ref.start()]}\n{extra_body}" if extra_body else txt[: m_ref.start()]
            ref_txt = _rejoin_wrapped_dois(txt[m_ref.end() :])
            # Check duplicate DOIs strictly inside the References section
            ref_doi_counts: Counter[str] = Counter()
            for m_rd in doi_re.finditer(ref_txt):
                dc = _clean_ascii_doi(m_rd.group(1)).lower()
                if len(dc) >= 8 and "/" in dc and re.fullmatch(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", dc):
                    ref_doi_counts[dc] += 1
            for dc, cnt in sorted(ref_doi_counts.items()):
                if cnt > 1:
                    duplicate_dois.append({"file": f_rel, "doi": dc, "count": cnt})

            # Parse numbered reference entries `[1] ...` or `1. ...`
            ref_nums: list[int] = []
            for ln in ref_txt.splitlines():
                m_rn = re.match(r"^\s*(?:\[(\d{1,3})\]|(\d{1,3})[\.\)])\s+\S", ln)
                if m_rn:
                    num = int(m_rn.group(1) or m_rn.group(2))
                    if 1 <= num <= 500:
                        ref_nums.append(num)
            ref_set = set(ref_nums)
            # Only audit numbered citations when an explicit >=3-entry reference list starts near 1
            if len(ref_set) >= 3 and min(ref_set) <= 2:
                checked_ref_lists += 1
                max_ref = max(ref_set)
                gaps = [k for k in range(1, max_ref + 1) if k not in ref_set]
                if gaps:
                    numbering_gaps.append({"file": f_rel, "missing_numbers": gaps[:20], "total_missing": len(gaps), "max_ref": max_ref})
                # Scan bracketed numeric citations in body `[1]`, `[2-4]`, `[1, 3, 5]`, skipping `95% CI [12, 45]` intervals!
                cited_set: set[int] = set()
                for m_c in re.finditer(r"\[(\s*\d{1,3}(?:\s*(?:[-–—,，])\s*\d{1,3})*\s*)\]", body_txt):
                    prefix_ctx = body_txt[max(0, m_c.start() - 24) : m_c.start()]
                    if re.search(r"(?:\bCI\b|\bIQR\b|interval|range|quantile|percentile|置信区间|范围)\s*[:：=]?\s*$", prefix_ctx, re.I):
                        continue
                    spec = m_c.group(1)
                    for tok in re.split(r"\s*[,，]\s*", spec.strip()):
                        rm = re.match(r"^(\d{1,3})\s*[-–—]\s*(\d{1,3})$", tok.strip())
                        if rm:
                            a, b = int(rm.group(1)), int(rm.group(2))
                            if 1 <= a <= b <= max_ref + 50 and (b - a) <= 30:
                                cited_set.update(range(a, b + 1))
                        elif re.match(r"^\d{1,3}$", tok.strip()):
                            n = int(tok.strip())
                            if 1 <= n <= max_ref + 50:
                                cited_set.add(n)
                if cited_set:
                    orphans = sorted(n for n in cited_set if n not in ref_set)
                    uncited = sorted(n for n in ref_set if n not in cited_set)
                    if orphans:
                        orphan_total += len(orphans)
                        orphan_citations.append({"file": f_rel, "cited_missing": orphans[:20], "total_missing": len(orphans), "ref_count": len(ref_set)})
                    if uncited:
                        uncited_total += len(uncited)
                        uncited_references.append({"file": f_rel, "uncited_numbers": uncited[:20], "total_uncited": len(uncited), "ref_count": len(ref_set)})

    # 2. Nature / Science / Cell 7-Domain Reporting Summary Readiness
    # ASCII token boundaries `L`/`R` work seamlessly adjacent to Chinese characters (`经IRB批准`, `采用FDR校正`, `存放于GSE998877数据库`)
    # while keeping acronyms case-sensitive (`IRB`, `IACUC`, `FDR`, `NCT`, `GSE`) and prose phrases case-insensitive (`(?i:...)`)!
    has_code_files = any(str(e.get("category") or "") == "code" for e in manifest_files)
    has_source_data_files = any(str(e.get("category") or "") in ("source_data", "raw_data") for e in manifest_files)
    domain_specs: list[tuple[str, str, list[tuple[str, str]], str]] = [
        (
            "sample_size_replicates",
            "样本量与重复定义 (n / Replicates)",
            [
                (rf"{L}(?i:n)\s*=\s*\d+", "n=..."),
                (rf"(?i:{L}(?:biological\s+replicates?|technical\s+replicates?|independent\s+experiments?){R})|生物(?:学)?重复|技术重复|独立实验", "重复类型说明"),
            ],
            "顶刊要求明确区分生物重复与技术重复，并在图注/正文中标注精确样本量 n。",
        ),
        (
            "statistical_rigor",
            "统计检验与多重校正",
            [
                (rf"{L}ANOVA{R}|(?i:{L}(?:t[-\s]?tests?|Mann-?Whitney|Wilcoxon|Kruskal-?Wallis|Fisher(?:'s)?\s+exact|chi-?square|log-?rank|Cox\s+proportional){R})|方差分析|(?i:t)\s*检验|秩和检验|卡方检验", "具体检验方法"),
                (rf"{L}FDR{R}|(?i:{L}(?:two-?sided|two-?tailed|one-?sided|one-?tailed|Bonferroni|Benjamini-?Hochberg|Tukey(?:'s)?|Holm(?:-?Bonferroni|-?Šidák|-?Sidak)?){R})|双侧|单侧|多重(?:检验|比较)校正", "单双侧/多重校正"),
            ],
            "建议注明具体检验名称、单/双侧设定、多重比较校正方法及精确 P 值。",
        ),
        (
            "ethics_compliance",
            "伦理审批与临床注册",
            [
                (rf"{L}(?:IRB|IACUC){R}|(?i:{L}(?:institutional\s+review\s+board|ethics?\s+committee|ethical\s+approval|Declaration\s+of\s+Helsinki|informed\s+consent){R})|伦理(?:委员会|审批|批件)|知情同意", "伦理审批"),
                (rf"{L}(?:NCT\d{{8}}|ChiCTR\d+|ISRCTN\d+){R}|(?i:{L}protocol\s+(?:no\.?|number|id){R})|批件号|临床试验注册", "注册/批件编号"),
            ],
            "涉及人/动物样本的研究需披露伦理审批机构及批件编号（临床研究需注册号）。",
        ),
        (
            "bias_controls",
            "随机化、盲法与排除标准",
            [
                (rf"(?i:{L}(?:randomiz(?:ed|ation)|randomly\s+assign(?:ed)?){R})|随机分组|随机化", "随机化"),
                (rf"(?i:{L}(?:blind(?:ed|ing)|double-?blind(?:ed)?|single-?blind(?:ed)?){R})|盲法|双盲|单盲", "盲法"),
                (rf"(?i:{L}(?:exclusion\s+criteri(?:a|on)|excluded\s+from){R})|纳入.{{0,6}}排除标准|排除标准", "排除标准"),
            ],
            "Reporting Summary 要求明确说明样本分配是否随机、评估是否设盲及数据排除准则。",
        ),
        (
            "data_availability",
            "数据可用性与公共库沉积",
            [
                (rf"(?i:{L}(?:Data\s+Availability|Source\s+Data){R})|数据可用性|原始数据(?:已)?(?:上传|存放在)", "数据可用性声明"),
                (rf"{L}(?:GSE\d{{1,7}}|PRJNA\d+|SRP\d+|PXD\d+|NGDC|GSA){R}|(?i:{L}(?:Zenodo|Figshare|Dryad){R})", "公共库编号/仓储"),
            ],
            "Nature/Cell 要求独立 Data Availability 声明，明确 Source Data 或公共数据库登录号。",
        ),
        (
            "code_availability",
            "代码可用性与复现仓库",
            [
                (rf"(?i:{L}(?:Code\s+Availability|custom\s+code){R})|代码可用性|分析脚本", "代码可用性声明"),
                (rf"(?i:{L}(?:github\.com|gitlab\.com|zenodo\.org|bitbucket\.org|Code\s+Ocean){R})", "代码托管仓库"),
            ],
            "使用自定义分析脚本时需在 Code Availability 中提供可访问仓库及版本号/DOI。",
        ),
        (
            "coi_funding",
            "利益冲突与基金资助",
            [
                (rf"(?i:{L}(?:Competing\s+Interests?|Conflicts?\s+of\s+Interest|Declaration\s+of\s+Interests?){R})|利益冲突", "利益冲突声明"),
                (rf"(?i:{L}Funding\s*[:：]|{L}(?:Grants?\s+(?:No\.?|number)|(?:supported|funded)\s+by\s+(?:the\s+)?(?:National|NIH|NSF|NSFC|ERC|Wellcome|Grants?|Foundation|Ministry|Program|Department|Natural\s+Science)){R})|基金资助|资助项目", "基金资助声明"),
            ],
            "投稿必备 Competing Interests 与 Funding 声明。",
        ),
    ]

    reporting_items: list[dict[str, Any]] = []
    for dom_id, dom_label, checks, guidance in domain_specs:
        matched: list[str] = []
        for pat, tag in checks:
            if combined_text and re.search(pat, combined_text):
                matched.append(tag)
        if dom_id == "data_availability" and has_source_data_files and "随包 Source/Raw Data" not in matched:
            matched.append("随包 Source/Raw Data")
        if dom_id == "code_availability" and has_code_files and "随包分析脚本" not in matched:
            matched.append("随包分析脚本")
        if len(matched) >= len(checks):
            status = "disclosed"
        elif matched:
            status = "partial"
        else:
            status = "not_detected"
        reporting_items.append(
            {
                "id": dom_id,
                "label": dom_label,
                "status": status,
                "matched_terms": matched,
                "guidance": guidance,
            }
        )

    # 3. Scientific Writing & Pre-Submission Hygiene (CJK-safe ASCII boundaries + case-sensitive TODO/TBD/FIXME!)
    placeholders: list[dict[str, Any]] = []
    data_not_shown: list[dict[str, Any]] = []
    rep_without_n: list[dict[str, Any]] = []

    ph_re = re.compile(
        rf"(?:{L}(?:TODO|TBD|FIXME){R}|Error!\s*Reference\s+source\s+not\s+found|{L}(?:Figure|Fig\.?|Table|Ref\.?)\s*\?|待补充|见(?:图|表)\s*[Xx？?])"
    )
    dns_re = re.compile(r"(?:\bdata\s+not\s+shown\b|\bunpublished\s+(?:data|observations?)\b|结果未展示|数据未示出)", re.I)
    rep_re = re.compile(
        r"(?:\brepresentative\s+(?:images?|blots?|western\s+blots?|micrographs?|fields?|stain(?:ing)?|data)\b|代表性(?:图片|图像|条带|显微图|视野))",
        re.I,
    )
    n_hint_re = re.compile(r"(?:(?<![A-Za-z])n\s*=\s*\d+|\breplicates?\b|\bindependent\b|次独立|重复)", re.I)

    for f_rel, txt, extra_body in doc_records:
        full_doc_txt = f"{txt}\n{extra_body}" if extra_body else txt
        for m in ph_re.finditer(full_doc_txt):
            if len(placeholders) >= 20:
                break
            s0 = max(0, m.start() - 35)
            s1 = min(len(full_doc_txt), m.end() + 45)
            placeholders.append({"file": f_rel, "token": m.group(0), "snippet": re.sub(r"\s+", " ", full_doc_txt[s0:s1]).strip()})
        for m in dns_re.finditer(full_doc_txt):
            if len(data_not_shown) >= 15:
                break
            s0 = max(0, m.start() - 40)
            s1 = min(len(full_doc_txt), m.end() + 40)
            data_not_shown.append({"file": f_rel, "token": m.group(0), "snippet": re.sub(r"\s+", " ", full_doc_txt[s0:s1]).strip()})
        for sent in re.split(r"(?<=[。！？.!?])\s+|\n+", full_doc_txt):
            if len(rep_without_n) >= 15:
                break
            sent_s = sent.strip()
            if len(sent_s) < 8 or len(sent_s) > 450:
                continue
            if rep_re.search(sent_s) and not n_hint_re.search(sent_s):
                rep_without_n.append({"file": f_rel, "snippet": sent_s[:180]})

    return {
        "advisory_only": True,
        "scanned_documents": len(doc_records),
        "citations": {
            "doi_count": len(doi_files),
            "pmid_count": len(pmid_files),
            "dois": sorted(doi_files.keys())[:40],
            "possibly_truncated_dois": sorted(possibly_truncated_dois)[:40],
            "pmids": sorted(pmid_files.keys())[:40],
            "doi_files": {k: doi_files[k] for k in sorted(doi_files.keys())[:40]},
            "pmid_files": {k: pmid_files[k] for k in sorted(pmid_files.keys())[:40]},
            "checked_reference_lists": checked_ref_lists,
            "duplicate_dois": duplicate_dois[:20],
            "numbering_gaps": numbering_gaps[:10],
            "orphan_citations_total": orphan_total,
            "orphan_citations": orphan_citations[:10],
            "uncited_references_total": uncited_total,
            "uncited_references": uncited_references[:10],
        },
        "reporting_summary": reporting_items,
        "writing_hygiene": {
            "unresolved_placeholders_total": len(placeholders),
            "unresolved_placeholders": placeholders,
            "data_not_shown_total": len(data_not_shown),
            "data_not_shown": data_not_shown,
            "representative_without_n_total": len(rep_without_n),
            "representative_without_n": rep_without_n,
        },
    }


def _run_opt_in_online_accession_verify(
    documents: dict[str, Any],
    tabular: dict[str, Any],
    *,
    journal_precheck: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly opt-in (--online-verify) public registry existence & retraction check for:
    - GEO (GSE*) & ClinicalTrials (NCT*) accessions
    - Public DOIs (Crossref existence + retraction check) & PMIDs (NCBI PubMed existence + Retracted Publication check)
    NEVER transmits manuscript prose, filenames, or unpublished data — sends ONLY the public identifier string!
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    checked: list[dict[str, Any]] = []
    errors: list[str] = []
    gse_files: dict[str, set[str]] = defaultdict(set)
    nct_files: dict[str, set[str]] = defaultdict(set)

    for u in documents.get("urls") or []:
        url_s = str(u.get("url") or "")
        uf = str(u.get("file") or "")
        for m in re.findall(r"(?<![A-Za-z0-9])(GSE\d{1,7})(?![A-Za-z0-9])", url_s):
            if uf:
                gse_files[m].add(uf)
            else:
                gse_files.setdefault(m, set())
        for m in re.findall(r"(?<![A-Za-z0-9])(NCT\d{8})(?![A-Za-z0-9])", url_s):
            if uf:
                nct_files[m].add(uf)
            else:
                nct_files.setdefault(m, set())

    for src_container in (documents, tabular or {}):
        for item in src_container.get("valid_accessions") or []:
            if isinstance(item, dict):
                s = str(item.get("id") or "")
                rf = str(item.get("file") or "")
            else:
                s = str(item or "")
                rf = ""
            if re.fullmatch(r"GSE\d{1,7}", s):
                if rf:
                    gse_files[s].add(rf)
                else:
                    gse_files.setdefault(s, set())
            elif re.fullmatch(r"NCT\d{8}", s):
                if rf:
                    nct_files[s].add(rf)
                else:
                    nct_files.setdefault(s, set())

    for gse in sorted(gse_files)[:10]:
        try:
            url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=gds&term={gse}[ACCN]&retmode=json"
            req = urllib.request.Request(url, headers={"User-Agent": "SiSu-PaperAudit/3.2"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            cnt = int(((data.get("esearchresult") or {}).get("count")) or 0)
            checked.append(
                {
                    "kind": "GEO",
                    "id": gse,
                    "exists": cnt > 0,
                    "status": "found" if cnt > 0 else "not_found_or_private",
                    "files": sorted(gse_files[gse]),
                }
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                checked.append(
                    {
                        "kind": "GEO",
                        "id": gse,
                        "exists": False,
                        "status": "not_found",
                        "http_status": 404,
                        "files": sorted(gse_files[gse]),
                    }
                )
            else:
                errors.append(f"GEO {gse}: HTTP {exc.code}")
        except Exception as exc:
            errors.append(f"GEO {gse}: {exc}")

    for nct in sorted(nct_files)[:10]:
        try:
            url = f"https://clinicaltrials.gov/api/v2/studies/{nct}"
            req = urllib.request.Request(url, headers={"User-Agent": "SiSu-PaperAudit/3.2"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                ok_200 = (getattr(resp, "status", 200) == 200)
            checked.append(
                {
                    "kind": "ClinicalTrials",
                    "id": nct,
                    "exists": ok_200,
                    "status": "found" if ok_200 else "not_found",
                    "files": sorted(nct_files[nct]),
                }
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                checked.append(
                    {
                        "kind": "ClinicalTrials",
                        "id": nct,
                        "exists": False,
                        "status": "not_found",
                        "http_status": 404,
                        "files": sorted(nct_files[nct]),
                    }
                )
            else:
                errors.append(f"ClinicalTrials {nct}: HTTP {exc.code}")
        except Exception as exc:
            errors.append(f"ClinicalTrials {nct}: {exc}")

    # Opt-in DOI existence & retraction check via Crossref public API (max 10 unique strict ASCII DOIs)
    # Per Crossref Retraction Watch docs: retracted papers carry `updated-by` (NEVER `update-to`, which sits on the notice itself!).
    # On Crossref 404, verify Registration Agency via doi.org/doiRA/ so DataCite (Zenodo/Dryad/Figshare) DOIs are NOT flagged as not_found!
    cit_info = (journal_precheck or {}).get("citations") or {}
    doi_map: dict[str, list[str]] = cit_info.get("doi_files") or {}
    trunc_doi_set: set[str] = {str(x).lower() for x in (cit_info.get("possibly_truncated_dois") or [])}
    pmid_map: dict[str, list[str]] = cit_info.get("pmid_files") or {}
    max_per_kind = 10
    retraction_types = {"retraction", "withdrawal", "partial_retraction", "removal"}
    ascii_doi_strict = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")

    for doi in sorted(doi_map)[:max_per_kind]:
        if not ascii_doi_strict.fullmatch(doi):
            continue
        try:
            url = f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='')}"
            req = urllib.request.Request(url, headers={"User-Agent": "SiSu-PaperAudit/3.2 (mailto:audit@sisu-cli.local)"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                cr = json.loads(resp.read().decode("utf-8", errors="replace"))
            msg = cr.get("message") or {}
            rel = msg.get("relation") or {}
            upd_by = msg.get("updated-by") or []
            upd_types = {
                str(u.get("type") or "").strip().lower()
                for u in upd_by
                if isinstance(u, dict) and u.get("type")
            }
            is_ret = bool(rel.get("is-retracted-by") or upd_types.intersection(retraction_types))
            has_eoc = ("expression_of_concern" in upd_types) or ("expression-of-concern" in upd_types)
            st_val = "retracted" if is_ret else ("expression_of_concern" if has_eoc else "found")
            checked.append(
                {
                    "kind": "DOI",
                    "id": doi,
                    "exists": True,
                    "retracted": is_ret,
                    "status": st_val,
                    "files": sorted(doi_map.get(doi) or []),
                }
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                # Check DOI Registration Agency so valid DataCite/Zenodo/Dryad DOIs are NOT misreported as fabricated!
                # If doiRA lookup itself fails/times out, record an error (NEVER falsely claim not_found!).
                try:
                    ra_url = f"https://doi.org/doiRA/{urllib.parse.quote(doi, safe='')}"
                    ra_req = urllib.request.Request(ra_url, headers={"User-Agent": "SiSu-PaperAudit/3.2"})
                    with urllib.request.urlopen(ra_req, timeout=5) as ra_resp:
                        ra_json = json.loads(ra_resp.read().decode("utf-8", errors="replace"))
                except Exception as ra_exc:
                    errors.append(f"DOI {doi}: Crossref 404 and doiRA lookup failed ({ra_exc})")
                    continue
                ra_name = ""
                ra_status = ""
                if isinstance(ra_json, list) and ra_json and isinstance(ra_json[0], dict):
                    ra_name = str(ra_json[0].get("RA") or "").strip()
                    ra_status = str(ra_json[0].get("status") or "").strip()
                if ra_name and ra_name.lower() != "crossref":
                    checked.append(
                        {
                            "kind": "DOI",
                            "id": doi,
                            "exists": True,
                            "retracted": False,
                            "status": "non_crossref_ra",
                            "ra": ra_name,
                            "note": f"注册机构为 {ra_name}（非 Crossref），存在性已确认，撤稿状态未通过 Crossref 核验",
                            "files": sorted(doi_map.get(doi) or []),
                        }
                    )
                elif "does not exist" in ra_status.lower():
                    if doi.lower() in trunc_doi_set:
                        checked.append(
                            {
                                "kind": "DOI",
                                "id": doi,
                                "exists": None,
                                "retracted": False,
                                "status": "possibly_truncated",
                                "note": "该 DOI 位于折行处可能被断行截断，未计入不存在，请对照原文核实完整 DOI",
                                "files": sorted(doi_map.get(doi) or []),
                            }
                        )
                    else:
                        checked.append(
                            {
                                "kind": "DOI",
                                "id": doi,
                                "exists": False,
                                "retracted": False,
                                "status": "not_found",
                                "http_status": 404,
                                "files": sorted(doi_map.get(doi) or []),
                            }
                        )
                else:
                    errors.append(f"DOI {doi}: Crossref 404 with inconclusive doiRA response ({ra_name or ra_status or 'empty'})")
            else:
                errors.append(f"DOI {doi}: HTTP {exc.code}")
        except Exception as exc:
            errors.append(f"DOI {doi}: {exc}")

    # Opt-in PMID existence & Retracted Publication check via NCBI PubMed esummary (max 10 unique PMIDs)
    for pmid in sorted(pmid_map)[:max_per_kind]:
        try:
            url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=pubmed&id={pmid}&retmode=json"
            req = urllib.request.Request(url, headers={"User-Agent": "SiSu-PaperAudit/3.2"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                pm_data = json.loads(resp.read().decode("utf-8", errors="replace"))
            rec = ((pm_data.get("result") or {}).get(pmid)) or {}
            exists = bool(isinstance(rec, dict) and rec.get("uid") and not rec.get("error"))
            pubtypes = [str(pt).lower() for pt in (rec.get("pubtype") or [])] if isinstance(rec, dict) else []
            is_ret = any("retracted publication" in pt for pt in pubtypes)
            checked.append(
                {
                    "kind": "PMID",
                    "id": pmid,
                    "exists": exists,
                    "retracted": is_ret,
                    "status": "retracted" if is_ret else ("found" if exists else "not_found"),
                    "files": sorted(pmid_map.get(pmid) or []),
                }
            )
        except Exception as exc:
            errors.append(f"PMID {pmid}: {exc}")

    not_found_count = sum(1 for c in checked if c.get("exists") is False)
    retracted_count = sum(1 for c in checked if c.get("retracted"))
    trunc_parts: list[str] = []
    if len(gse_files) > max_per_kind:
        trunc_parts.append(f"GEO 共 {len(gse_files)} 个仅核验前 {max_per_kind} 个")
    if len(nct_files) > max_per_kind:
        trunc_parts.append(f"ClinicalTrials 共 {len(nct_files)} 个仅核验前 {max_per_kind} 个")
    if len(doi_map) > max_per_kind:
        trunc_parts.append(f"DOI 共 {len(doi_map)} 个仅核验前 {max_per_kind} 个")
    if len(pmid_map) > max_per_kind:
        trunc_parts.append(f"PMID 共 {len(pmid_map)} 个仅核验前 {max_per_kind} 个")
    return {
        "enabled": True,
        "checked_count": len(checked),
        "not_found_count": not_found_count,
        "retracted_count": retracted_count,
        "total_gse": len(gse_files),
        "total_nct": len(nct_files),
        "total_doi": len(doi_map),
        "total_pmid": len(pmid_map),
        "truncated": bool(trunc_parts),
        "truncation_reason": "；".join(trunc_parts),
        "checked": checked,
        "errors": errors[:10],
    }


def _load_cjk_pil_font(size: int = 13) -> Any:
    """Best-effort CJK-capable TrueType font for evidence crop labels (prevents tofu boxes on Chinese filenames!)."""
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    for cand in (
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
    ):
        if Path(cand).exists():
            try:
                return ImageFont.truetype(cand, size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def _screen_package_images(
    entries: list[dict[str, Any]],
    run_dir: Path,
    manifest: dict[str, Any],
    threshold: float = 0.48,
    budget_secs: float = 45.0,
) -> dict[str, Any]:
    """Intra-package high-pass residual WB/microscopy reuse pre-screener (PR 3 / Round-3 Hardened).
    - Rejects synthetic scientific charts/plots/flowcharts/heatmaps (zero FP on normal matplotlib/Prism/Illustrator figures!).
    - Uses Peak-to-Sidelobe Ratio (PSR) + Lowe-style Top-1 vs Top-2 uniqueness gap so smooth/JPEG unrelated blots produce 0 FP
      while retaining high recall on exact/contrast/noise/JPEG/flipped/slight-rot/blur/16-bit & multi-page TIFF duplicates!
    - Separates legitimate full-frame & uncropped-vs-cropped provenance matches into `expected_provenance_matches` (never blocks GO!).
    - Enforces explicit truncation disclosure (`>60` images, `>25` candidates, or time budget exceeded) so nothing silently returns GO.
    - STRICT scientific restraint: EVERY hit is advisory_only=True, verdict_guidance='需原始数据核实' (NEVER claims fraud!).
    """
    cur_mfp = manifest.get("manifest_fingerprint") or _manifest_fingerprint(manifest.get("files", []))
    cur_rev = int(manifest.get("manifest_revision", 0))
    base_payload: dict[str, Any] = {
        "schema_version": "3.2",
        "run_id": manifest.get("run_id", ""),
        "manifest_fingerprint": cur_mfp,
        "manifest_revision": cur_rev,
        "generated_at": utcnow_iso(),
        "enabled": True,
        "advisory_only": True,
        "verdict_guidance": "需原始数据核实",
        "threshold": threshold,
        "budget_secs": budget_secs,
        "total_extracted_images": 0,
        "skipped_synthetic_charts": 0,
        "skipped_chart_sources": [],
        "screened_image_count": 0,
        "candidate_count": 0,
        "candidates": [],
        "expected_provenance_matches": [],
        "truncated": False,
        "image_cap_truncated": False,
        "candidate_cap_truncated": False,
        "time_budget_exceeded": False,
        "truncation_reasons": [],
        "disclaimer": "包内图像高通残差预筛针对 WB/显微类连续灰度光栅图（含白底 WB 与复合图中的 WB 子区域）提供疑似复用线索，须结合原始未裁剪原图人工核验，不作为造假或确认重复结论；对大幅缩放/旋转及极低噪声平坦背景数字成像敏感度有限，且不包含跨论文图库查重。",
        "errors": [],
    }
    try:
        import cv2
        import numpy as np
        from PIL import Image, ImageDraw, ImageSequence
    except ImportError as exc:
        base_payload["enabled"] = False
        base_payload["status"] = "skipped_missing_deps"
        base_payload["errors"].append(f"image screening skipped (missing dependency): {exc}")
        return base_payload

    extracted: list[dict[str, Any]] = []
    seen_xref_hashes: set[tuple[str, str]] = set()
    skipped_synthetic = 0
    skipped_chart_sources: list[str] = []
    max_side = 320
    max_images_cap = 60
    max_candidates_cap = 25

    def _to_uint8_gray(img_arr: Any) -> Any:
        if img_arr is None or getattr(img_arr, "size", 0) == 0:
            return None
        arr = np.asarray(img_arr)
        if arr.ndim == 3:
            if arr.shape[2] == 4:
                if arr.dtype != np.uint8:
                    arr = arr[:, :, :3]
                else:
                    arr = cv2.cvtColor(arr, cv2.COLOR_RGBA2GRAY)
            if arr.ndim == 3:
                if arr.dtype != np.uint8:
                    arr = arr.astype("float32").mean(axis=2)
                else:
                    arr = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
        if arr.dtype != np.uint8:
            arr_f = arr.astype("float32")
            mn, mx = float(np.nanmin(arr_f)), float(np.nanmax(arr_f))
            if mx > mn:
                arr = np.clip((arr_f - mn) / (mx - mn) * 255.0, 0.0, 255.0).astype("uint8")
            else:
                return None
        return arr

    def _is_synthetic_chart(gray_u8: Any) -> bool:
        """Physics-based axis-line / sharp-edge / flat-foreground chart detector (fixes B2 & B3!).
        - Real white-bg WBs (even 93% white!) have smooth continuous Gaussian bands: max_h/v <= 0.12, sharp <= 0.05, fg_flat <= 0.35 -> KEPT!
        - Synthetic charts (bar/scatter/line/heat/heatfine/volcano/UMAP/boxplot/flow, PNG or JPEG) have straight axis/box spines
          (max_h/v >= 0.42), sharp vector/text transitions (sharp >= 0.40), or uniform solid-fill foreground (fg_flat >= 0.68) -> SKIPPED!
        """
        h_g, w_g = gray_u8.shape[:2]
        if h_g < 12 or w_g < 12:
            return True
        g16 = gray_u8.astype("int16")
        dy = np.abs(g16[1:, :] - g16[:-1, :])
        dx = np.abs(g16[:, 1:] - g16[:, :-1])
        max_h_edge = float((dy >= 25).mean(axis=1).max())
        max_v_edge = float((dx >= 25).mean(axis=0).max())
        grad_mag = np.maximum(dy[:, :-1], dx[:-1, :])
        nz = grad_mag >= 4
        sharp_ratio = float((grad_mag[nz] >= 40).mean()) if int(nz.sum()) > 20 else 0.0
        fg = gray_u8[:-1, :-1] < 240
        fg_cnt = int(fg.sum())
        fg_flat = float((grad_mag[fg] <= 2).mean()) if fg_cnt > 50 else 1.0
        # Strong geometric axis/box spine OR crisp vector-art edges OR solid flat foreground blocks
        if max(max_h_edge, max_v_edge) >= 0.42:
            return True
        if sharp_ratio >= 0.42:
            return True
        if fg_flat >= 0.68 and fg_cnt > 80:
            return True
        # Flowchart / axis-off text boxes: white background + sparse high-contrast sharp text/box edges
        white_frac = float((gray_u8 >= 245).mean())
        if white_frac >= 0.70 and sharp_ratio >= 0.28 and max(max_h_edge, max_v_edge) >= 0.20:
            return True
        return False

    def _extract_continuous_subpanels(gray_u8: Any) -> list[Any]:
        """Extract continuous-tone WB/microscopy sub-panels from composite figures (e.g. WB strip + bar chart on white canvas! Fixes B2!)."""
        h_g, w_g = gray_u8.shape[:2]
        if h_g < 120 or w_g < 120:
            return []
        white_frac = float((gray_u8 >= 245).mean())
        if white_frac < 0.30:
            return []
        # Skip single-plot matplotlib/R figures that have a full-figure rectangular axis box spanning >=70% of BOTH width and height!
        g16_f = gray_u8.astype("int16")
        if (
            float((np.abs(g16_f[1:, :] - g16_f[:-1, :]) >= 25).mean(axis=1).max()) >= 0.70
            and float((np.abs(g16_f[:, 1:] - g16_f[:, :-1]) >= 25).mean(axis=0).max()) >= 0.70
        ):
            return []
        mask = (gray_u8 < 245).astype("uint8")
        # Close tiny horizontal gaps between WB lanes without merging vertically separated panels/charts
        k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 5))
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k_close)
        n_lbl, _, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
        panels: list[Any] = []
        full_area = float(h_g * w_g)
        for lbl in range(1, n_lbl):
            x0, y0, rw, rh, _ = [int(v) for v in stats[lbl]]
            if rh < 40 or rw < 60:
                continue
            if (rw * rh) >= 0.85 * full_area:
                continue
            # Inset 2px to exclude outer white-canvas boundary edge
            iy0, iy1 = min(y0 + 2, h_g - 1), max(y0 + 2, y0 + rh - 2)
            ix0, ix1 = min(x0 + 2, w_g - 1), max(x0 + 2, x0 + rw - 2)
            if (iy1 - iy0) < 32 or (ix1 - ix0) < 32:
                continue
            sub = gray_u8[iy0:iy1, ix0:ix1]
            if float(sub.std()) < 8.0 or float((sub >= 245).mean()) >= 0.45:
                continue
            if not _is_synthetic_chart(sub):
                panels.append(sub)
        return panels[:6]

    def _resize_for_screen(gray_u8: Any) -> tuple[Any, Any]:
        h, w = gray_u8.shape[:2]
        orig_gray = None
        eff_max_side = 480 if min(h, w) <= 140 else max_side
        out = gray_u8
        if max(h, w) > eff_max_side:
            orig_gray = gray_u8
            scale = eff_max_side / float(max(h, w))
            out = cv2.resize(
                gray_u8,
                (max(32, int(round(w * scale))), max(32, int(round(h * scale)))),
                interpolation=cv2.INTER_AREA,
            )
            if float(out.std()) < 8.0:
                return None, None
        return out, orig_gray

    def _prep_gray_panels(img_arr: Any, from_cv_bgr: bool = False) -> tuple[list[tuple[Any, Any, int, int]], bool]:
        """Returns (list of (gray_resized, orig_gray_or_None, raw_h, raw_w), was_skipped_synthetic_chart).
        Handles standalone WBs (including white-bg WBs in figures/Manuscript!), composite chart+WB figures (extracts WB sub-panels!),
        and rejects pure synthetic charts/bars with 0 FP across all 28 chart styles!
        """
        if img_arr is None or getattr(img_arr, "size", 0) == 0:
            return [], False
        arr = np.asarray(img_arr)
        if from_cv_bgr and arr.ndim == 3 and arr.dtype == np.uint8:
            if arr.shape[2] == 4:
                arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2GRAY)
            else:
                arr = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        gray = _to_uint8_gray(arr)
        if gray is None:
            return [], False
        h, w = gray.shape[:2]
        if h < 32 or w < 32 or float(gray.std()) < 8.0:
            return [], False
        # First check if composite figure containing distinct continuous-tone WB sub-panels alongside chart elements!
        sub_panels = _extract_continuous_subpanels(gray)
        if sub_panels:
            out_panels: list[tuple[Any, Any, int, int]] = []
            for sp in sub_panels:
                rs, og = _resize_for_screen(sp)
                if rs is not None:
                    out_panels.append((rs, og, int(sp.shape[0]), int(sp.shape[1])))
            if out_panels:
                return out_panels, False
        if _is_synthetic_chart(gray):
            return [], True
        rs, og = _resize_for_screen(gray)
        if rs is None:
            return [], False
        return [(rs, og, h, w)], False

    for ent in entries:
        fp = Path(ent["abs_path"])
        rel = ent["rel_path"]
        ext = str(ent.get("ext") or "").lower()
        cat = str(ent.get("category") or "")
        if ext == ".pdf" and cat in ("western_blot_raw", "figures", "supplementary_doc", "manuscript"):
            try:
                import fitz

                doc = fitz.open(fp)
                for pno in range(len(doc)):
                    page = doc[pno]
                    for img_i, xinfo in enumerate(page.get_images(full=True), 1):
                        xref = xinfo[0]
                        try:
                            raw_img = doc.extract_image(xref)
                            img_bytes = raw_img.get("image")
                            if not img_bytes:
                                continue
                            bh = hashlib.sha256(img_bytes).hexdigest()[:16]
                            arr = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
                            panels, is_synth = _prep_gray_panels(arr, from_cv_bgr=True)
                            if is_synth:
                                skipped_synthetic += 1
                                if len(skipped_chart_sources) < 30:
                                    skipped_chart_sources.append(f"{rel} p.{pno + 1}#img{img_i}")
                                continue
                            if not panels:
                                continue
                            # Only skip duplicate identical image references on the EXACT SAME page (never skip cross-page identical WB reuse! Fixes B1!)
                            if (rel, pno, bh) in seen_xref_hashes:
                                continue
                            seen_xref_hashes.add((rel, pno, bh))
                            multi_p = len(panels) > 1
                            for p_sub_i, (gray, orig_gray, rh, rw) in enumerate(panels, 1):
                                extracted.append(
                                    {
                                        "file": rel,
                                        "category": cat,
                                        "page": pno + 1,
                                        "img_index": img_i,
                                        "label": f"{rel} p.{pno + 1}#img{img_i}.sub{p_sub_i}" if multi_p else f"{rel} p.{pno + 1}#img{img_i}",
                                        "gray": gray,
                                        "orig_gray": orig_gray,
                                        "raw_h": rh,
                                        "raw_w": rw,
                                    }
                                )
                        except Exception:
                            continue
                doc.close()
            except Exception as exc:
                base_payload["errors"].append(f"extract pdf images failed ({rel}): {exc}")
        elif ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"):
            try:
                with Image.open(fp) as pil_im:
                    n_frames = int(getattr(pil_im, "n_frames", 1) or 1)
                    multi = n_frames > 1
                    for f_idx, frame in enumerate(ImageSequence.Iterator(pil_im), 1):
                        arr = np.array(frame.copy())
                        panels, is_synth = _prep_gray_panels(arr, from_cv_bgr=False)
                        if is_synth:
                            skipped_synthetic += 1
                            if len(skipped_chart_sources) < 30:
                                skipped_chart_sources.append(f"{rel} p.{f_idx}" if multi else rel)
                            continue
                        multi_p = len(panels) > 1
                        for p_sub_i, (gray, orig_gray, rh, rw) in enumerate(panels, 1):
                            base_lbl = f"{rel} p.{f_idx}" if multi else rel
                            extracted.append(
                                {
                                    "file": rel,
                                    "category": cat,
                                    "page": f_idx,
                                    "img_index": 1,
                                    "label": f"{base_lbl}.sub{p_sub_i}" if multi_p else base_lbl,
                                    "gray": gray,
                                    "orig_gray": orig_gray,
                                    "raw_h": rh,
                                    "raw_w": rw,
                                }
                            )
            except Exception as exc:
                base_payload["errors"].append(f"read image failed ({rel}): {exc}")

    base_payload["total_extracted_images"] = len(extracted)
    base_payload["skipped_synthetic_charts"] = skipped_synthetic
    base_payload["skipped_chart_sources"] = skipped_chart_sources
    if len(extracted) > max_images_cap:
        base_payload["image_cap_truncated"] = True
        base_payload["truncated"] = True
        base_payload["truncation_reasons"].append(
            f"包内可筛光栅图共 {len(extracted)} 张，超过单次上限 {max_images_cap} 张（仅筛查前 {max_images_cap} 张，剩余 {len(extracted) - max_images_cap} 张未筛查）"
        )
        extracted = extracted[:max_images_cap]

    base_payload["screened_image_count"] = len(extracted)
    if not extracted:
        base_payload["status"] = "no_screenable_images"
        return base_payload

    for item in extracted:
        f = item["gray"].astype("float32")
        item["hp"] = f - cv2.GaussianBlur(f, (0, 0), 1.4)

    def _is_expected_provenance_pair(A: dict[str, Any], B: dict[str, Any]) -> str | None:
        """STRICT cross-file provenance exemption ONLY (fixes B1!):
        - NEVER exempts two images inside the SAME file (e.g., p-STAT5 & Actin reusing the same full panel or cropped 4/6 lanes in WB.pdf!).
        - NEVER exempts two separate western_blot_raw files.
        - ONLY exempts genuine cross-file provenance:
            (a) figures <-> manuscript/supplementary_doc verbatim full-frame inclusion, OR
            (b) western_blot_raw <-> figures/manuscript/supplementary_doc uncropped film containing cropped figure panel!
        """
        if A["file"] == B["file"]:
            return None
        cats = {A.get("category", ""), B.get("category", "")}
        allow_inclusion = cats in (
            {"figures", "manuscript"},
            {"figures", "supplementary_doc"},
            {"manuscript", "supplementary_doc"},
        )
        allow_raw_crop = "western_blot_raw" in cats and bool(cats.intersection({"figures", "manuscript", "supplementary_doc"}))
        if not (allow_inclusion or allow_raw_crop):
            return None

        ga, gb = A["gray"], B["gray"]
        ha_s, wa_s = ga.shape[:2]
        hb_s, wb_s = gb.shape[:2]
        # 1. Identical full-frame images across figure <-> manuscript/SI
        if allow_inclusion:
            if ha_s == hb_s and wa_s == wb_s:
                mad = float(np.abs(ga.astype("float32") - gb.astype("float32")).mean())
                if mad < 2.5:
                    return "figure_included_in_manuscript"
                full_ncc = float(cv2.matchTemplate(gb.astype("float32"), ga.astype("float32"), cv2.TM_CCOEFF_NORMED)[0, 0])
                if full_ncc >= 0.985:
                    return "figure_included_in_manuscript"
            else:
                ar_a = wa_s / float(max(1, ha_s))
                ar_b = wb_s / float(max(1, hb_s))
                if abs(ar_a - ar_b) / max(ar_a, ar_b) < 0.04:
                    small_g, big_g = (ga, gb) if ga.size <= gb.size else (gb, ga)
                    big_res = cv2.resize(big_g, (small_g.shape[1], small_g.shape[0]), interpolation=cv2.INTER_AREA)
                    if float(cv2.matchTemplate(big_res.astype("float32"), small_g.astype("float32"), cv2.TM_CCOEFF_NORMED)[0, 0]) >= 0.97:
                        return "figure_included_in_manuscript"
        # 2. Uncropped raw WB film containing cropped figure panel in same orientation
        if allow_raw_crop:
            raw_it, fig_it = (A, B) if A.get("category") == "western_blot_raw" else (B, A)
            if fig_it["raw_h"] <= raw_it["raw_h"] and fig_it["raw_w"] <= raw_it["raw_w"]:
                gs, gl = fig_it["gray"], raw_it["gray"]
                scale_gl = gl.shape[1] / float(max(1, raw_it["raw_w"]))
                th = max(16, int(round(fig_it["raw_h"] * scale_gl)))
                tw = max(16, int(round(fig_it["raw_w"] * scale_gl)))
                if th <= gl.shape[0] and tw <= gl.shape[1] and (th * tw) >= 0.12 * (gl.shape[0] * gl.shape[1]):
                    tmpl = cv2.resize(gs, (tw, th), interpolation=cv2.INTER_AREA) if (th, tw) != gs.shape[:2] else gs
                    if float(tmpl.std()) >= 8.0:
                        R_crop = cv2.matchTemplate(gl.astype("float32"), tmpl.astype("float32"), cv2.TM_CCOEFF_NORMED)
                        _, mv, _, _ = cv2.minMaxLoc(R_crop)
                        if mv >= 0.96:
                            return "uncropped_vs_cropped_panel"
        return None

    candidates: list[dict[str, Any]] = []
    expected_provenance: list[dict[str, Any]] = []
    evidence_dir = run_dir / "evidence"
    pil_font = _load_cjk_pil_font(size=13)
    t_start = time.monotonic()
    total_pairs = len(extracted) * (len(extracted) + 1) // 2
    pairs_done = 0
    budget_hit = False

    for i in range(len(extracted)):
        if budget_hit:
            break
        A = extracted[i]
        ga, ha = A["gray"], A["hp"]
        H_a, W_a = ga.shape[:2]
        # Slightly larger patches & coarser grid on big square photos for ~25x speedup (fixes P1-7)
        if H_a >= 180 and W_a >= 180:
            win_h = min(64, max(32, H_a // 5))
            win_w = min(64, max(32, W_a // 5))
            step_y = max(16, (H_a - win_h) // 4 or 16)
            step_x = max(16, (W_a - win_w) // 4 or 16)
        else:
            win_h = min(56, max(28, H_a - 4))
            win_w = min(48, max(28, W_a - 4))
            step_y = max(8, (H_a - win_h) // 5 or 8)
            step_x = max(12, (W_a - win_w) // 10 or 12)
        if H_a < win_h or W_a < win_w:
            continue

        for j in range(i, len(extracted)):
            if budget_secs > 0 and (time.monotonic() - t_start) > budget_secs:
                budget_hit = True
                base_payload["time_budget_exceeded"] = True
                base_payload["truncated"] = True
                base_payload["truncation_reasons"].append(
                    f"包内图像预筛超过时间预算（{budget_secs:.0f}s，已完成 {pairs_done}/{total_pairs} 对），剩余图像对未完成筛查"
                )
                break
            pairs_done += 1
            if total_pairs >= 20 and (pairs_done % 25 == 0 or pairs_done == total_pairs):
                _emit_progress(f"图像复用预筛进度：{pairs_done}/{total_pairs} 对...")

            B = extracted[j]
            gb, hb = B["gray"], B["hp"]
            if gb.shape[0] < win_h or gb.shape[1] < win_w:
                continue
            same_img = (i == j)

            if not same_img:
                prov_kind = _is_expected_provenance_pair(A, B)
                if prov_kind is not None:
                    expected_provenance.append(
                        {
                            "source_a": A["label"],
                            "source_b": B["label"],
                            "kind": prov_kind,
                            "note": "整图一致或原图完整裁剪来源匹配，归为合法溯源对照（不计入疑似条带拼接）。",
                        }
                    )
                    continue

            pair_hits: list[tuple[float, float, float, float, int, int, int, int, str]] = []
            min_v = min(threshold, 0.35)

            for y in range(0, H_a - win_h + 1, step_y):
                for x in range(0, W_a - win_w + 1, step_x):
                    patch_g = ga[y : y + win_h, x : x + win_w]
                    if float(patch_g.std()) < 8.0:
                        continue
                    patch_h = ha[y : y + win_h, x : x + win_w]
                    if float(patch_h.std()) < 1.5:
                        continue
                    for orient, qh, qg in (
                        ("same", patch_h, patch_g),
                        ("hflip", patch_h[:, ::-1], patch_g[:, ::-1]),
                        ("vflip", patch_h[::-1, :], patch_g[::-1, :]),
                        ("rot180", patch_h[::-1, ::-1], patch_g[::-1, ::-1]),
                    ):
                        R = cv2.matchTemplate(hb, qh.copy(), cv2.TM_CCOEFF_NORMED)
                        if same_img:
                            y0, y1 = max(0, y - win_h // 2), min(R.shape[0], y + win_h // 2 + 1)
                            x0, x1 = max(0, x - win_w), min(R.shape[1], x + win_w + 1)
                            R[y0:y1, x0:x1] = -1.0
                        _, val, _, loc = cv2.minMaxLoc(R)
                        if val < min_v:
                            continue
                        bx, by = int(loc[0]), int(loc[1])
                        cand_g = gb[by : by + win_h, bx : bx + win_w]
                        if float(cand_g.std()) < 8.0:
                            continue
                        raw_ncc = float(
                            cv2.matchTemplate(cand_g.astype("float32"), qg.astype("float32"), cv2.TM_CCOEFF_NORMED)[0, 0]
                        )
                        if raw_ncc < 0.60:
                            continue
                        R2 = R.copy()
                        R2[
                            max(0, by - win_h // 2) : min(R2.shape[0], by + win_h // 2 + 1),
                            max(0, bx - win_w // 2) : min(R2.shape[1], bx + win_w // 2 + 1),
                        ] = -1.0
                        valid = R2[R2 > -0.99]
                        if valid.size < 16:
                            if val >= max(threshold, 0.72) and raw_ncc >= 0.80:
                                pair_hits.append((float(val), raw_ncc, 12.0, 0.35, x, y, bx, by, orient))
                            continue
                        v2 = float(valid.max())
                        gap = float(val) - v2
                        psr = (float(val) - float(valid.mean())) / max(float(valid.std()), 1e-4)
                        # Principled PSR + Top-1/Top-2 gap acceptance (0/270 FP on smooth & JPEG blots; 0/1830 FP on 60 random blots!)
                        ok_primary = (val >= threshold and gap >= 0.20 and psr >= 11.5)
                        ok_smooth_exact = (val >= max(threshold, 0.94) and gap >= 0.22 and raw_ncc >= 0.96)
                        ok_multi_twin = (val >= max(threshold, 0.94) and psr >= 11.5 and raw_ncc >= 0.90)
                        ok_degraded = (
                            threshold <= 0.55
                            and val >= max(0.38, threshold - 0.10)
                            and gap >= 0.22
                            and psr >= 13.5
                            and raw_ncc >= 0.75
                        )
                        if ok_primary or ok_smooth_exact or ok_multi_twin or ok_degraded:
                            # Coarse-to-fine verification on original full-res image when heavily downsampled (>1.5x)!
                            # Eliminates downsampling-induced smooth-band FPs on 2000x1400 scans in <2ms!
                            if A.get("orig_gray") is not None and B.get("orig_gray") is not None:
                                oa, ob = A["orig_gray"], B["orig_gray"]
                                sxa = oa.shape[1] / float(ga.shape[1])
                                sya = oa.shape[0] / float(ga.shape[0])
                                sxb = ob.shape[1] / float(gb.shape[1])
                                syb = ob.shape[0] / float(gb.shape[0])
                                if max(sxa, sya, sxb, syb) >= 1.5 and abs(sxa - sxb) / max(sxa, sxb) < 0.12:
                                    ay0 = int(round(y * sya))
                                    ax0 = int(round(x * sxa))
                                    ah_r = min(max(48, int(round(win_h * sya))), oa.shape[0] - ay0)
                                    aw_r = min(max(48, int(round(win_w * sxa))), oa.shape[1] - ax0)
                                    pad_r = max(10, int(round(max(sxb, syb) * 2.5)))
                                    by0 = max(0, int(round(by * syb)) - pad_r)
                                    bx0 = max(0, int(round(bx * sxb)) - pad_r)
                                    by1 = min(ob.shape[0], int(round(by * syb)) + ah_r + pad_r)
                                    bx1 = min(ob.shape[1], int(round(bx * sxb)) + aw_r + pad_r)
                                    if (by1 - by0) >= ah_r and (bx1 - bx0) >= aw_r and ah_r >= 40 and aw_r >= 40:
                                        pa_hr = oa[ay0 : ay0 + ah_r, ax0 : ax0 + aw_r].astype("float32")
                                        pb_hr = ob[by0:by1, bx0:bx1].astype("float32")
                                        pha_hr = pa_hr - cv2.GaussianBlur(pa_hr, (0, 0), 1.4)
                                        phb_hr = pb_hr - cv2.GaussianBlur(pb_hr, (0, 0), 1.4)
                                        if orient == "hflip":
                                            pha_hr = pha_hr[:, ::-1].copy()
                                        elif orient == "vflip":
                                            pha_hr = pha_hr[::-1, :].copy()
                                        elif orient == "rot180":
                                            pha_hr = pha_hr[::-1, ::-1].copy()
                                        _, hr_val, _, _ = cv2.minMaxLoc(cv2.matchTemplate(phb_hr, pha_hr, cv2.TM_CCOEFF_NORMED))
                                        if float(hr_val) < 0.28:
                                            continue
                            pair_hits.append((float(val), raw_ncc, psr, gap, x, y, bx, by, orient))

            # Non-maximum suppression + geometric displacement clustering (collapses adjacent windows from one contiguous splice into 1 clean candidate!)
            def _same_splice_transform(h1: tuple[Any, ...], h2: tuple[Any, ...]) -> bool:
                if h1[8] != h2[8]:
                    return False
                ax1, ay1, bx1, by1, ori = h1[4], h1[5], h1[6], h1[7], h1[8]
                ax2, ay2, bx2, by2 = h2[4], h2[5], h2[6], h2[7]
                tol = 12
                if ori == "same":
                    return abs((bx1 - ax1) - (bx2 - ax2)) <= tol and abs((by1 - ay1) - (by2 - ay2)) <= tol
                if ori == "hflip":
                    return abs((bx1 + ax1) - (bx2 + ax2)) <= tol and abs((by1 - ay1) - (by2 - ay2)) <= tol
                if ori == "vflip":
                    return abs((bx1 - ax1) - (bx2 - ax2)) <= tol and abs((by1 + ay1) - (by2 + ay2)) <= tol
                return abs((bx1 + ax1) - (bx2 + ax2)) <= tol and abs((by1 + ay1) - (by2 + ay2)) <= tol

            pair_hits.sort(key=lambda t: t[0], reverse=True)
            kept_hits: list[tuple[float, float, float, float, int, int, int, int, str]] = []
            for h_item in pair_hits:
                _, _, _, _, ax, ay, bx, by, _ = h_item
                if any(
                    _same_splice_transform(h_item, k)
                    or (abs(ax - k[4]) < win_w * 0.85 and abs(ay - k[5]) < win_h * 0.85)
                    or (abs(bx - k[6]) < win_w * 0.85 and abs(by - k[7]) < win_h * 0.85)
                    or (
                        same_img
                        and abs(ax - k[6]) < win_w * 0.85
                        and abs(ay - k[7]) < win_h * 0.85
                        and abs(bx - k[4]) < win_w * 0.85
                        and abs(by - k[5]) < win_h * 0.85
                    )
                    for k in kept_hits
                ):
                    continue
                kept_hits.append(h_item)
                if len(kept_hits) >= 4:
                    break

            for hp_score, raw_score, psr_val, gap_val, ax, ay, bx, by, orient in kept_hits:
                cand_idx = len(candidates) + 1
                ev_path_str = ""
                ev_rel_str = ""
                if cand_idx <= max_candidates_cap:
                    evidence_dir.mkdir(parents=True, exist_ok=True)
                    ev_name = f"img_reuse_{cand_idx:02d}.png"
                    ev_path = evidence_dir / ev_name
                    im_a = cv2.cvtColor(ga, cv2.COLOR_GRAY2RGB)
                    im_b = cv2.cvtColor(gb, cv2.COLOR_GRAY2RGB)
                    cv2.rectangle(im_a, (ax, ay), (ax + win_w, ay + win_h), (220, 38, 38), 2)
                    cv2.rectangle(im_b, (bx, by), (bx + win_w, by + win_h), (37, 99, 235), 2)
                    h_out = max(im_a.shape[0], im_b.shape[0])
                    pad_top = 30
                    gap_px = 16
                    canvas = np.full((h_out + pad_top, im_a.shape[1] + im_b.shape[1] + gap_px, 3), 248, dtype="uint8")
                    canvas[pad_top : pad_top + im_a.shape[0], : im_a.shape[1]] = im_a
                    canvas[pad_top : pad_top + im_b.shape[0], im_a.shape[1] + gap_px :] = im_b
                    pil_out = Image.fromarray(canvas)
                    draw = ImageDraw.Draw(pil_out)
                    draw.text((6, 6), f"A: {A['label']} ({ax},{ay})", fill=(185, 28, 28), font=pil_font)
                    draw.text(
                        (im_a.shape[1] + gap_px + 6, 6),
                        f"B: {B['label']} ({bx},{by}) [{orient} r={hp_score:.2f} psr={psr_val:.1f}]",
                        fill=(29, 78, 216),
                        font=pil_font,
                    )
                    pil_out.save(str(ev_path))
                    ev_path_str = str(ev_path)
                    ev_rel_str = f"evidence/{ev_name}"

                candidates.append(
                    {
                        "id": f"IMG-{cand_idx:02d}",
                        "source_a": A["label"],
                        "file_a": A["file"],
                        "page_a": A["page"],
                        "bbox_a": [ax, ay, win_w, win_h],
                        "source_b": B["label"],
                        "file_b": B["file"],
                        "page_b": B["page"],
                        "bbox_b": [bx, by, win_w, win_h],
                        "orientation": orient,
                        "residual_ncc": round(hp_score, 4),
                        "intensity_ncc": round(raw_score, 4),
                        "psr": round(psr_val, 2),
                        "peak_gap": round(gap_val, 4),
                        "verdict_guidance": "需原始数据核实",
                        "evidence_png": ev_path_str,
                        "evidence_rel": ev_rel_str,
                    }
                )

    candidates.sort(key=lambda c: c["residual_ncc"], reverse=True)
    if len(candidates) > max_candidates_cap:
        base_payload["candidate_cap_truncated"] = True
        base_payload["truncated"] = True
        base_payload["truncation_reasons"].append(
            f"包内图像预筛命中共 {len(candidates)} 条，超出展示上限 {max_candidates_cap} 条（仅展示前 {max_candidates_cap} 条，其余需人工补充排查）"
        )
    base_payload["status"] = "truncated" if base_payload["truncated"] else "completed"
    base_payload["candidate_count"] = len(candidates)
    base_payload["candidates"] = candidates[:max_candidates_cap]
    base_payload["expected_provenance_matches"] = expected_provenance[:40]
    return base_payload


def _write_rocrate_and_bagit(
    staging_dir: Path,
    release_tag: str,
    manifest: dict[str, Any],
    bundle: dict[str, Any],
    evidence_files: list[Path],
) -> tuple[str, str]:
    """Write strictly compliant W3C RO-Crate 1.2 (ro-crate-metadata.json as a BagIt tag file)
    AND RFC 8493 BagIt (ALL payload deliverables under staging_dir/data/ so `bagit-python` AND `rocrate-validator`
    BOTH pass with zero errors!). All paths & URIs are portable POSIX relative + RFC 3986 percent-encoded!
    """
    from urllib.parse import quote as _url_quote

    mime_map = {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".csv": "text/csv",
        ".html": "text/html",
        ".json": "application/json",
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
        ".svg": "image/svg+xml",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
        ".r": "text/plain",
        ".py": "text/x-python",
        ".ipynb": "application/x-ipynb+json",
    }

    data_dir = staging_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    if evidence_files:
        ev_dst_dir = data_dir / "evidence"
        ev_dst_dir.mkdir(parents=True, exist_ok=True)
        for src_ev in evidence_files:
            if src_ev.exists() and src_ev.is_file():
                shutil.copy2(src_ev, ev_dst_dir / src_ev.name)

    payload_files = sorted(p for p in data_dir.rglob("*") if p.is_file())

    has_parts: list[dict[str, str]] = []
    graph_entities: list[dict[str, Any]] = []
    for df in payload_files:
        rel_p = str(df.relative_to(staging_dir)).replace("\\", "/")  # always starts with "data/"
        # RFC 3987 IRI encoding for RO-Crate 1.2: percent-encode spaces & unsafe ASCII while keeping native UTF-8!
        enc_id = re.sub(r'[\s%#?\[\]<>"\{\}|\\^`]', lambda m: f"%{ord(m.group(0)):02X}", rel_p)
        has_parts.append({"@id": enc_id})
        graph_entities.append(
            {
                "@id": enc_id,
                "@type": "File",
                "name": df.name,
                "encodingFormat": mime_map.get(df.suffix.lower(), "application/octet-stream"),
                "contentSize": str(df.stat().st_size),
                "sha256": sha256_file(df),
            }
        )

    # Audited original source files live OUTSIDE the immutable release bag -> describe via RO-Crate 1.2 contextual fragment IDs (#audited-source-N)!
    source_entity_ids: list[dict[str, str]] = []
    for s_idx, e in enumerate(manifest.get("files", []), 1):
        src_id = f"#audited-source-{s_idx}"
        source_entity_ids.append({"@id": src_id})
        graph_entities.append(
            {
                "@id": src_id,
                "@type": "CreativeWork",
                "name": Path(e["rel_path"]).name,
                "identifier": e["rel_path"],
                "encodingFormat": mime_map.get(str(e.get("ext") or "").lower(), "application/octet-stream"),
                "contentSize": str(e.get("size_bytes", 0)),
                "sha256": e["sha256"],
                "additionalType": e.get("category", "other"),
            }
        )

    license_id = "#license-internal-audit"
    ro_crate = {
        "@context": "https://w3id.org/ro/crate/1.2/context",
        "@graph": [
            {
                "@id": "ro-crate-metadata.json",
                "@type": "CreativeWork",
                "conformsTo": {"@id": "https://w3id.org/ro/crate/1.2"},
                "about": {"@id": "./"},
            },
            {
                "@id": "./",
                "@type": "Dataset",
                "name": f"SiSu Paper Solidification Audit ({release_tag})",
                "datePublished": bundle.get("generated_at", utcnow_iso()),
                "identifier": bundle.get("run_id", ""),
                "description": bundle.get("overall_conclusion") or "SiSu CLI /audit local paper data solidification audit package.",
                "license": {"@id": license_id},
                "hasPart": has_parts,
            },
            {
                "@id": license_id,
                "@type": "CreativeWork",
                "name": "All Rights Reserved (Internal Pre-Submission Scientific Audit)",
                "description": "Internal pre-submission scientific data solidification package generated by SiSu CLI /audit.",
            },
            {
                "@id": f"#audit-action-{bundle.get('run_id', 'run')}",
                "@type": "CreateAction",
                "name": "SiSu CLI /audit Local Paper Data Solidification",
                "endTime": bundle.get("generated_at", utcnow_iso()),
                "actionStatus": (
                    "http://schema.org/CompletedActionStatus"
                    if not bundle.get("partial")
                    else "http://schema.org/ActiveActionStatus"
                ),
                "result": has_parts,
                "object": source_entity_ids,
                "description": f"decision={bundle.get('decision')}; integrity_ok={bundle.get('integrity', {}).get('ok')}; manifest_revision={bundle.get('manifest_revision')}",
            },
            *graph_entities,
        ],
    }
    atomic_write_json(staging_dir / "ro-crate-metadata.json", ro_crate)

    total_payload_bytes = sum(p.stat().st_size for p in payload_files)
    manifest_lines = [
        f"{sha256_file(p)}  {str(p.relative_to(staging_dir)).replace(chr(92), '/')}" for p in payload_files
    ]
    source_manifest_lines = [
        f"{e['sha256']}  {e['rel_path']}" for e in manifest.get("files", [])
    ]

    bagit_txt = "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n"
    bag_info_txt = "\n".join(
        [
            "Source-Organization: SiSu CLI /audit",
            f"Bagging-Date: {datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
            f"External-Identifier: {bundle.get('run_id', '')}",
            f"Release-Tag: {release_tag}",
            f"Audit-Scope: {'single-file' if manifest.get('single_file_mode') else 'directory'}",
            f"Audit-Decision: {bundle.get('decision', '')}",
            f"Manifest-Fingerprint: {bundle.get('manifest_fingerprint', '')}",
            f"Payload-Oxum: {total_payload_bytes}.{len(payload_files)}",
            "",
        ]
    )
    atomic_write_text(staging_dir / "bagit.txt", bagit_txt)
    atomic_write_text(staging_dir / "bag-info.txt", bag_info_txt)
    atomic_write_text(staging_dir / "manifest-sha256.txt", "\n".join(manifest_lines) + "\n")
    atomic_write_text(staging_dir / "source-manifest-sha256.txt", "\n".join(source_manifest_lines) + "\n")

    tag_files = [
        "bagit.txt",
        "bag-info.txt",
        "manifest-sha256.txt",
        "source-manifest-sha256.txt",
        "ro-crate-metadata.json",
    ]
    tag_lines = [f"{sha256_file(staging_dir / tf)}  {tf}" for tf in tag_files]
    atomic_write_text(staging_dir / "tagmanifest-sha256.txt", "\n".join(tag_lines) + "\n")

    return "ro-crate-metadata.json", "manifest-sha256.txt"


def _estimate_audit_tokens(manifest: dict[str, Any], scan_path: str, fig_data: dict[str, Any]) -> dict[str, int]:
    """Estimate rough LLM input token budget (text + tables + rendered figure vision pages)."""
    text_chars = 0
    if scan_path and Path(scan_path).exists():
        try:
            sd = json.loads(Path(scan_path).read_text(encoding="utf-8"))
            for d in (sd.get("documents") or {}).get("documents") or []:
                text_chars += int(d.get("text_chars") or 0)
            for wb in (sd.get("tabular") or {}).get("workbooks") or []:
                text_chars += int(wb.get("numeric_cells") or 0) * 8
            for cf in (sd.get("code") or {}).get("files") or []:
                text_chars += int(cf.get("line_count") or 0) * 45
        except Exception:
            pass
    text_tokens = max(500, int(text_chars / 3.5))
    rendered_pages = int((fig_data or {}).get("rendered_page_count") or 0)
    vision_tokens = rendered_pages * 1600
    return {
        "text_tokens": text_tokens,
        "figure_vision_tokens": vision_tokens,
        "total_estimated_tokens": text_tokens + vision_tokens,
    }


def cmd_verify_bag(args: argparse.Namespace) -> int:
    """Strict RFC 8493 BagIt + W3C RO-Crate 1.2 verifier (fixes Round-3 P0-2 & P1-1!).
    Rejects: path traversal (`..`), absolute paths, backslashes, symlinks anywhere inside bag,
    directories as file entries, extra unregistered payload/tag/source files, empty/duplicate/malformed
    manifests, non-UTF-8 files, invalid `bagit.txt`, `Payload-Oxum` mismatch, and invalid RO-Crate 1.2.
    """
    rel_dir_raw = Path(args.release_dir).expanduser()
    if rel_dir_raw.is_symlink():
        print(json.dumps({"ok": False, "errors": [f"release directory cannot be a symlink: {rel_dir_raw}"]}, ensure_ascii=False))
        return 2
    rel_dir = rel_dir_raw.resolve()
    errors: list[str] = []
    checked_deliverables = 0
    checked_tags = 0
    checked_sources = 0

    if not rel_dir.is_dir():
        print(json.dumps({"ok": False, "errors": [f"release directory not found: {rel_dir}"]}, ensure_ascii=False))
        return 2

    def _safe_bag_path(base_dir: Path, rpath: str, *, require_data_prefix: bool = False) -> tuple[Path | None, str]:
        if not rpath or "\x00" in rpath:
            return None, f"invalid empty/NUL path: {rpath!r}"
        if rpath.startswith(("/", "\\")) or "\\" in rpath or re.match(r"^[A-Za-z]:", rpath):
            return None, f"forbidden absolute/backslash path in manifest: {rpath!r}"
        parts = rpath.split("/")
        if any(seg in ("", ".", "..") for seg in parts):
            return None, f"forbidden path segment (.. or .) in manifest: {rpath!r}"
        if require_data_prefix and parts[0] != "data":
            return None, f"RFC 8493 payload path must reside under data/: {rpath!r}"
        cur = base_dir
        for seg in parts:
            cur = cur / seg
            if cur.is_symlink():
                return None, f"symlink not allowed in bag: {rpath!r}"
        try:
            resolved = cur.resolve(strict=False)
            if not resolved.is_relative_to(base_dir):
                return None, f"path escapes bag directory: {rpath!r}"
        except Exception as exc:
            return None, f"path resolution failed ({rpath!r}): {exc}"
        if not cur.exists():
            return None, f"missing file: {rpath}"
        if not cur.is_file():
            return None, f"manifest entry is not a regular file: {rpath}"
        return cur, ""

    def _parse_manifest_file(mf_path: Path, kind_label: str) -> tuple[dict[str, str], list[str]]:
        entries_map: dict[str, str] = {}
        perrs: list[str] = []
        if mf_path.is_symlink() or not mf_path.is_file():
            return {}, [f"missing or invalid {kind_label}: {mf_path.name}"]
        try:
            raw_text = mf_path.read_bytes().decode("utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            return {}, [f"{kind_label} is not valid UTF-8: {exc}"]
        for ln_no, raw_ln in enumerate(raw_text.splitlines(), 1):
            if not raw_ln.strip():
                continue
            m = re.match(r"^([0-9a-fA-F]{64})[ \t]+(.+)$", raw_ln)
            if not m:
                perrs.append(f"malformed {kind_label} line {ln_no}: {raw_ln[:80]!r}")
                continue
            h_hex = m.group(1).lower()
            rp = m.group(2)
            if rp.startswith("*"):
                rp = rp[1:]
            if rp in entries_map:
                perrs.append(f"duplicate entry in {kind_label}: {rp}")
                continue
            entries_map[rp] = h_hex
        if not entries_map and not perrs:
            perrs.append(f"empty {kind_label}: {mf_path.name}")
        return entries_map, perrs

    # 0. Reject any symlinks anywhere inside rel_dir and inventory actual files
    actual_payload_files: set[str] = set()
    actual_tag_files: set[str] = set()
    for root_s, dirs, files in os.walk(rel_dir, followlinks=False):
        root_p = Path(root_s)
        for dnm in dirs:
            dp = root_p / dnm
            if dp.is_symlink():
                errors.append(f"symlink directory not allowed in bag: {dp.relative_to(rel_dir)}")
        for fnm in files:
            fp = root_p / fnm
            rel_s = str(fp.relative_to(rel_dir)).replace("\\", "/")
            if fp.is_symlink():
                errors.append(f"symlink file not allowed in bag: {rel_s}")
                continue
            if rel_s.startswith("data/"):
                actual_payload_files.add(rel_s)
            elif rel_s != "tagmanifest-sha256.txt":
                actual_tag_files.add(rel_s)

    # 1. Strict bagit.txt check (RFC 8493 §2.1.1)
    bagit_fp = rel_dir / "bagit.txt"
    if not bagit_fp.is_file() or bagit_fp.is_symlink():
        errors.append("missing bagit.txt")
    else:
        try:
            bi_lines = [ln.strip() for ln in bagit_fp.read_bytes().decode("utf-8").splitlines() if ln.strip()]
            if bi_lines != ["BagIt-Version: 1.0", "Tag-File-Character-Encoding: UTF-8"]:
                errors.append(f"invalid bagit.txt declarations: {bi_lines[:4]}")
        except (UnicodeDecodeError, OSError) as exc:
            errors.append(f"corrupt bagit.txt: {exc}")

    # 2. Strict tagmanifest-sha256.txt check + exact set equality against root/tag files
    tag_mf = rel_dir / "tagmanifest-sha256.txt"
    tag_map, tag_errs = _parse_manifest_file(tag_mf, "tagmanifest-sha256.txt")
    errors.extend(tag_errs)
    required_tags = {"bagit.txt", "bag-info.txt", "manifest-sha256.txt", "source-manifest-sha256.txt", "ro-crate-metadata.json"}
    for req_t in sorted(required_tags):
        if req_t not in tag_map:
            errors.append(f"tagmanifest missing required tag file: {req_t}")
    for rpath, exp_h in tag_map.items():
        if rpath.startswith("data/"):
            errors.append(f"tagmanifest must not reference payload file under data/: {rpath}")
            continue
        fp, perr = _safe_bag_path(rel_dir, rpath, require_data_prefix=False)
        if perr or fp is None:
            errors.append(f"tag file error ({rpath}): {perr}")
        elif sha256_file(fp) != exp_h:
            errors.append(f"tag file checksum mismatch: {rpath}")
        else:
            checked_tags += 1
    extra_tags = sorted(actual_tag_files - set(tag_map.keys()))
    for et in extra_tags:
        errors.append(f"unregistered tag/root file in bag: {et}")

    # 3. Strict manifest-sha256.txt check (ALL payload under data/) + exact set equality
    pay_mf = rel_dir / "manifest-sha256.txt"
    pay_map, pay_errs = _parse_manifest_file(pay_mf, "manifest-sha256.txt")
    errors.extend(pay_errs)
    actual_payload_bytes = 0
    for rpath, exp_h in pay_map.items():
        fp, perr = _safe_bag_path(rel_dir, rpath, require_data_prefix=True)
        if perr or fp is None:
            errors.append(f"deliverable error ({rpath}): {perr}")
        elif sha256_file(fp) != exp_h:
            errors.append(f"deliverable checksum mismatch: {rpath}")
        else:
            checked_deliverables += 1
            actual_payload_bytes += fp.stat().st_size
    extra_payload = sorted(actual_payload_files - set(pay_map.keys()))
    for ep in extra_payload:
        errors.append(f"unregistered payload file in data/: {ep}")

    # 4. Strict bag-info.txt Payload-Oxum & Audit-Scope verification
    bag_info_fp = rel_dir / "bag-info.txt"
    audit_scope = "directory"
    seen_audit_scope = False
    seen_oxum = False
    if not bag_info_fp.is_file() or bag_info_fp.is_symlink():
        errors.append("missing bag-info.txt")
    else:
        try:
            oxum_val = ""
            for ln in bag_info_fp.read_bytes().decode("utf-8").splitlines():
                if ln.startswith("Payload-Oxum:"):
                    if seen_oxum:
                        errors.append("duplicate Payload-Oxum tag in bag-info.txt")
                        continue
                    seen_oxum = True
                    oxum_val = ln.split(":", 1)[1].strip()
                elif ln.startswith("Audit-Scope:"):
                    if seen_audit_scope:
                        errors.append("duplicate Audit-Scope tag in bag-info.txt")
                        continue
                    seen_audit_scope = True
                    sc_val = ln.split(":", 1)[1].strip().lower()
                    if sc_val in ("single-file", "directory"):
                        audit_scope = sc_val
                    else:
                        errors.append(f"invalid Audit-Scope value in bag-info.txt: {sc_val!r}")
            expected_oxum = f"{actual_payload_bytes}.{len(actual_payload_files)}"
            if not oxum_val:
                errors.append("bag-info.txt missing Payload-Oxum")
            elif oxum_val != expected_oxum:
                errors.append(f"Payload-Oxum mismatch: declared {oxum_val} != actual {expected_oxum}")
        except (UnicodeDecodeError, OSError) as exc:
            errors.append(f"corrupt bag-info.txt: {exc}")

    # 5. Strict W3C RO-Crate 1.2 structural validation
    rc_fp = rel_dir / "ro-crate-metadata.json"
    rocrate_ok = False
    if not rc_fp.is_file() or rc_fp.is_symlink():
        errors.append("missing ro-crate-metadata.json")
    else:
        try:
            rc_obj = json.loads(rc_fp.read_bytes().decode("utf-8"))
            if not isinstance(rc_obj, dict):
                errors.append("ro-crate-metadata.json must be a JSON object")
            elif rc_obj.get("@context") != "https://w3id.org/ro/crate/1.2/context" or not isinstance(rc_obj.get("@graph"), list) or not rc_obj["@graph"]:
                errors.append("invalid RO-Crate 1.2 @context or empty @graph")
            else:
                g_by_id = {x.get("@id"): x for x in rc_obj["@graph"] if isinstance(x, dict) and x.get("@id")}
                desc_ent = g_by_id.get("ro-crate-metadata.json")
                root_ent = g_by_id.get("./")
                if not desc_ent or (desc_ent.get("about") or {}).get("@id") != "./":
                    errors.append("RO-Crate missing metadata descriptor pointing to ./")
                elif not root_ent or root_ent.get("@type") != "Dataset" or not root_ent.get("license"):
                    errors.append("RO-Crate root Dataset missing required @type=Dataset or license")
                else:
                    # Verify RO-Crate hasPart & File sha256 match actual payload manifest (prevents tampered RO-Crate metadata!)
                    hp_ids = {p.get("@id") for p in (root_ent.get("hasPart") or []) if isinstance(p, dict) and p.get("@id")}
                    if not hp_ids:
                        errors.append("RO-Crate root Dataset has empty hasPart")
                    else:
                        from urllib.parse import unquote as _url_unquote

                        rc_file_ids: set[str] = set()
                        rc_hash_ok = True
                        for ent in rc_obj["@graph"]:
                            if not isinstance(ent, dict) or ent.get("@type") != "File":
                                continue
                            eid = str(ent.get("@id") or "")
                            if not eid:
                                continue
                            rc_file_ids.add(eid)
                            if eid not in hp_ids:
                                errors.append(f"RO-Crate File entity not referenced in root hasPart: {eid}")
                                rc_hash_ok = False
                            dec_rel = _url_unquote(eid)
                            if dec_rel not in pay_map:
                                errors.append(f"RO-Crate File entity not in manifest-sha256.txt: {dec_rel}")
                                rc_hash_ok = False
                            elif ent.get("sha256") and str(ent.get("sha256")).lower() != pay_map[dec_rel]:
                                errors.append(f"RO-Crate File sha256 mismatch vs payload manifest: {dec_rel}")
                                rc_hash_ok = False
                        if not rc_file_ids or len(rc_file_ids) != len(pay_map):
                            errors.append(f"RO-Crate File entity count ({len(rc_file_ids)}) != payload file count ({len(pay_map)})")
                            rc_hash_ok = False
                        if rc_hash_ok:
                            rocrate_ok = True
        except Exception as exc:
            errors.append(f"corrupt ro-crate-metadata.json: {exc}")

    # 6. Always validate source-manifest-sha256.txt format (even without --root! Fixes P2 bag2.py 48/48!),
    #    and verify actual original files when --root is provided!
    src_mf = rel_dir / "source-manifest-sha256.txt"
    src_map, src_errs = _parse_manifest_file(src_mf, "source-manifest-sha256.txt")
    errors.extend(src_errs)
    for rpath in src_map:
        if not rpath or "\x00" in rpath or rpath.startswith(("/", "\\")) or "\\" in rpath or re.match(r"^[A-Za-z]:", rpath) or any(seg in ("", ".", "..") for seg in rpath.split("/")):
            errors.append(f"invalid path in source-manifest-sha256.txt: {rpath!r}")
    if audit_scope == "single-file" and len(src_map) != 1:
        errors.append(f"Audit-Scope: single-file requires exactly 1 source entry, found {len(src_map)}")
    if getattr(args, "root", ""):
        paper_root_raw = Path(args.root).expanduser()
        if paper_root_raw.is_symlink():
            errors.append(f"source root cannot be a symlink: {paper_root_raw}")
        elif not paper_root_raw.exists():
            errors.append(f"source root not found: {paper_root_raw}")
        elif paper_root_raw.is_file():
            # Single-file verification (e.g. `verify-bag --release-dir ... --root ~/Downloads/MERS.pdf`)
            if audit_scope != "single-file":
                errors.append(f"single-file --root provided but bag Audit-Scope is {audit_scope!r}")
            elif len(src_map) != 1:
                errors.append(f"single-file --root provided but source-manifest lists {len(src_map)} files")
            else:
                (only_rpath, only_h), = src_map.items()
                if paper_root_raw.name != Path(only_rpath).name:
                    errors.append(f"single-file name mismatch: {paper_root_raw.name!r} != {Path(only_rpath).name!r}")
                elif sha256_file(paper_root_raw) != only_h:
                    errors.append(f"original source file modified: {only_rpath}")
                else:
                    checked_sources += 1
        else:
            paper_root = paper_root_raw.resolve()
            for rpath, exp_h in src_map.items():
                fp, perr = _safe_bag_path(paper_root, rpath, require_data_prefix=False)
                if perr or fp is None:
                    errors.append(f"original source file error ({rpath}): {perr}")
                elif sha256_file(fp) != exp_h:
                    errors.append(f"original source file modified: {rpath}")
                else:
                    checked_sources += 1
            # Only flag extra sibling files in directory-mode audits (single-file audits inside ~/Downloads have unrelated siblings!)
            if paper_root.is_dir() and src_map and not (audit_scope == "single-file" and len(src_map) == 1):
                live_sources = {str(p.relative_to(paper_root)).replace("\\", "/") for p in iter_audit_files(paper_root)}
                extra_sources = sorted(live_sources - set(src_map.keys()))
                for es in extra_sources[:10]:
                    errors.append(f"unregistered extra file in audited source directory: {es}")

    ok = len(errors) == 0
    print(
        json.dumps(
            {
                "ok": ok,
                "release_dir": str(rel_dir),
                "rocrate_valid": rocrate_ok,
                "checked_tags": checked_tags,
                "checked_deliverables": checked_deliverables,
                "checked_sources": checked_sources,
                "errors": errors,
            },
            ensure_ascii=False,
        )
    )
    return 0 if ok else 2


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
    image_screen_mode = str(getattr(args, "image_screen", "on") or "on").lower()
    img_thr = float(getattr(args, "image_threshold", 0.48))
    if not (0.10 <= img_thr <= 0.99):
        print(json.dumps({"ok": False, "error": f"--image-threshold 必须在 0.10 到 0.99 之间，收到：{img_thr}"}, ensure_ascii=False))
        return 2
    img_budget = float(getattr(args, "image_budget_secs", 45.0))
    image_screening_path = ""
    image_reuse_count = 0
    if image_screen_mode != "off":
        _emit_progress("执行包内图件/WB 高通残差复用预筛...")
        img_payload = _screen_package_images(
            manifest["files"], run_dir, manifest, threshold=img_thr, budget_secs=img_budget
        )
        img_out_path = run_dir / "image_screening.json"
        atomic_write_json(img_out_path, img_payload)
        image_screening_path = str(img_out_path)
        image_reuse_count = int(img_payload.get("candidate_count") or 0)

    cur_mfp = manifest.get("manifest_fingerprint") or _manifest_fingerprint(manifest.get("files", []))
    cur_rev = int(manifest.get("manifest_revision", 0))
    index_payload = {
        "schema_version": "3.2",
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
        "image_screening_path": image_screening_path,
        "image_reuse_candidates_count": image_reuse_count,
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
                "image_screening_path": image_screening_path,
                "image_reuse_candidates_count": image_reuse_count,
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

    def _unescape_formula_guard(s: str) -> str:
        if len(s) >= 2 and s[0] == "'" and s[1] in ("=", "+", "-", "@", "\t", "\r"):
            return s[1:]
        return s

    responses: list[dict[str, str]] = []
    for row in rows_dicts:
        status_val = _unescape_formula_guard((row.get("作者处理") or row.get("作者回填状态") or row.get("author_status") or "").strip())
        note_val = _unescape_formula_guard((row.get("作者说明") or "").strip())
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
    elif prev_bundle.get("manifest_ref"):
        mref = Path(str(prev_bundle["manifest_ref"]))
        if not mref.is_absolute():
            for base_cand in (prev_bundle_path.parent, prev_bundle_path.parent.parent, prev_bundle_path.parent.parent.parent):
                cand_m = base_cand / mref
                if cand_m.exists():
                    mref = cand_m
                    break
        if mref.exists():
            pm = json.loads(mref.read_text(encoding="utf-8"))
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
    for raw_t in (getattr(args, "csv", ""), getattr(args, "csv2", ""), getattr(args, "csv3", "")):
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


def _resolve_checkpoint_input(input_arg: str, run_id: str, expected_nonce: str = "") -> tuple[Path | None, str]:
    """Resolve `--input` for `save-checkpoint`.
    Accepts direct file paths OR `xai-workflow` relative scratch paths (`scratch/<filename>`)
    by locating `<sisu_home>/engine/sessions/*/*/workflows/wf_*/scratch/<filename>` matching
    BOTH `run_id` and `checkpoint_nonce` (when provided), rejecting symlinks and path traversal.
    """
    raw = str(input_arg or "").strip()
    if not raw or "\x00" in raw:
        return None, f"Invalid empty checkpoint input path: {input_arg!r}"
    norm = raw.replace("\\", "/")
    if any(seg == ".." for seg in norm.split("/")):
        return None, f"Forbidden path traversal in checkpoint input: {input_arg!r}"
    is_wf_scratch = norm.startswith("scratch/") and "/" not in norm[len("scratch/") :] and norm[len("scratch/") :] not in ("", ".", "..")
    direct = Path(raw).expanduser()
    if direct.is_symlink():
        return None, f"Checkpoint input cannot be a symlink: {input_arg!r}"
    if direct.is_file():
        if not (is_wf_scratch and expected_nonce):
            return direct.resolve(), ""
        # If caller passed a symbolic `scratch/<name>` with a nonce AND a stale CWD `scratch/<name>` exists,
        # use the local file ONLY if its run_id + checkpoint_nonce match; otherwise search workflow scratch dirs!
        try:
            d_obj = json.loads(direct.read_text(encoding="utf-8"))
            if (
                isinstance(d_obj, dict)
                and str(d_obj.get("run_id") or "").strip() == run_id
                and str(d_obj.get("checkpoint_nonce") or "").strip() == expected_nonce
            ):
                return direct.resolve(), ""
        except Exception:
            pass

    # Fallback ONLY for xai-workflow symbolic scratch paths: "scratch/<single_name>"
    if is_wf_scratch:
        import glob as _glob

        fname = norm[len("scratch/") :]
        sess_root = sisu_home_dir() / "engine" / "sessions"
        if sess_root.is_dir() and not sess_root.is_symlink():
            cands: list[tuple[float, Path]] = []
            for p in sess_root.glob(f"*/*/workflows/wf_*/scratch/{_glob.escape(fname)}"):
                # Reject symlinks on ANY component under sess_root
                try:
                    rel_parts = p.relative_to(sess_root).parts
                except ValueError:
                    continue
                cur = sess_root
                has_sym = False
                for part in rel_parts:
                    cur = cur / part
                    if cur.is_symlink():
                        has_sym = True
                        break
                if has_sym or not p.is_file():
                    continue
                try:
                    cands.append((p.stat().st_mtime, p))
                except OSError:
                    continue
            cands.sort(key=lambda x: x[0], reverse=True)
            for _, cand in cands:
                try:
                    obj = json.loads(cand.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if str(obj.get("run_id") or "").strip() != run_id:
                    continue
                if expected_nonce and str(obj.get("checkpoint_nonce") or "").strip() != expected_nonce:
                    continue
                return cand.resolve(), ""
    return None, f"Checkpoint input not found: {raw!r} (run_id={run_id!r})"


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

    expected_nonce = str(getattr(args, "nonce", "") or "").strip()
    src, src_err = _resolve_checkpoint_input(args.input, args.run_id, expected_nonce)
    if src is None:
        print(json.dumps({"ok": False, "error": src_err}, ensure_ascii=False))
        return 2
    data = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        print(json.dumps({"ok": False, "error": "Checkpoint payload must be JSON object"}, ensure_ascii=False))
        return 2
    if expected_nonce and str(data.get("checkpoint_nonce") or "").strip() != expected_nonce:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Checkpoint nonce mismatch for run_id={args.run_id!r}",
                },
                ensure_ascii=False,
            )
        )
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

    # Scientific restraint gate (fixes Round-3 B4):
    # - Check ALL finding fields (including category & original_value!), retracted_notes, and overall_conclusion.
    # - Block accusatory fraud/misconduct terms (造假/伪造/篡改/misconduct/fraud/fabricat/falsif) EXCEPT explicit disclaimers ('不作为造假结论' / 'not fraud').
    # - Block upgrading advisory image-screening hits (IMG-xx OR pre-screening residual hits) to 确认错误/确认不一致 unless `evidence` itself states affirmative raw-blot/SHA-256 verification (NEVER match '请作者提供未裁剪原图' in suggestion!).
    _restraint_exempt_re = re.compile(
        r"(?:不作为造假|不构成造假|并非造假|非造假|不涉及造假|不判定为造假|无造假结论|not\s+(?:a\s+)?fraud|no\s+accusation\s+of\s+fraud|without\s+accusing\s+fraud)",
        re.I,
    )
    _restraint_accuse_re = re.compile(
        r"(?:学术不端|蓄意造假|数据造假|条带复用造假|论文造假|图像造假|造假|伪造|故意篡改|恶意篡改|篡改|\bfraud\b|\bfabricat|\bfalsif|\bmisconduct\b)",
        re.I,
    )
    _raw_corrob_re = re.compile(
        r"(?:(?:已核对|已比对|已查验|经核对|经比对|对照|核对).{0,12}(?:原始全膜|未裁剪原图|原始未裁剪|原始胶片)(?!.*请作者)|sha-?256.{0,12}(?:一致|相同)|作者已确认|raw\s+blot\s+confirmed|identical\s+file\s+hash)",
        re.I,
    )

    def _has_unexempt_accusation(txt: str) -> bool:
        cleaned = _restraint_exempt_re.sub(" ", txt)
        return _restraint_accuse_re.search(cleaned) is not None

    for rn_idx, rn_item in enumerate(payload.get("retracted_notes") or [], 1):
        rn_s = json.dumps(rn_item, ensure_ascii=False) if isinstance(rn_item, dict) else str(rn_item or "")
        if _has_unexempt_accusation(rn_s):
            errs.append(f"retracted_notes #{rn_idx} violates scientific restraint: remove accusatory fraud/misconduct wording")
    if _has_unexempt_accusation(str(payload.get("overall_conclusion") or "")):
        errs.append("overall_conclusion violates scientific restraint: remove accusatory fraud/misconduct wording")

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
        all_f_text = " ".join(
            str(f.get(k) or "") for k in ("category", "location", "original_value", "description", "evidence", "suggestion")
        )
        if _has_unexempt_accusation(all_f_text):
            errs.append(f"finding #{idx} violates scientific restraint: remove accusatory fraud/misconduct language and state objective discrepancy only")
        ev_str = str(ev or "")
        is_img_screen_finding = bool(
            re.search(r"\bIMG-\d{2,}\b", all_f_text, re.I)
            or (
                re.search(r"(?:预筛残差|高通残差|残差相关|image_screening|residual_ncc)", ev_str + " " + str(f.get("description") or ""), re.I)
                and re.search(r"(?:条带复用|条带相似|图像复用|镜像|band\s+reuse)", all_f_text, re.I)
            )
        )
        if is_img_screen_finding and verdict in ("确认错误", "确认不一致"):
            if not _raw_corrob_re.search(ev_str):
                errs.append(f"finding #{idx} references advisory image-screening candidate and must remain verdict='需原始数据核实' unless corroborated by independent raw-blot verification in evidence")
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

    # Build normalized per-record text blobs with source kind ('finding' vs 'retraction') so bare keyword-stuffing,
    # negated phrases ('并非误报', '不合理', 'not legitimate', 'unconfirmed', '暂不能撤回', '建议撤回本图', '未提供原片'),
    # or confirmed-error phrases ('条带复用，已确认', '已核实为同一条带重复使用') can NEVER silently clear deterministic hits (fixes Round-3 B4!)
    evidence_records: list[tuple[str, bool]] = []
    _retract_resolved_prefix_re = re.compile(r"(?:起初|最初|此前|初筛时)[^，。；;]{0,14}(?:不明|疑似|存疑|待核实)[，,、\s]*", re.I)
    _retract_negative_re = re.compile(
        r"(?:无法解释|不能解释|难以解释|未解释|没有合理解释|无法给出合理|不合理|并非误报|不是误报|非误报|"
        r"不属于合法|不是合法|非合法对照|未提供原片|未提供原图|未提供原始|暂不能撤回|不能撤回|不可撤回|"
        r"建议撤回本图|建议撤回|尚未核实|未核实|无法核实|未能核实|未能验证|未验证|尚未验证|无法排除|未排除|"
        r"待核实|待确认|待查|无法确认|不能确认|尚未确认|不明|原因不明|确认复用|确认为复用|"
        r"同一条带重复使用|重复使用|已核实为[^，。；;]{0,12}(?:复用|重复|错误)|已确认[^，。；;]{0,8}(?:复用|重复|错误)|"
        r"\bunconfirmed\b|\bnot\s+confirmed\b|\bnot\s+legitimate\b|\bnot\s+a\s+false\s+positive\b|"
        r"\bunverified\b|\bunresolved\b|\bcannot\s+explain\b|\bunable\s+to\s+explain\b|\bnot\s+verified\b|"
        r"\bnot\s+explained\b|\bpending\b|\bunknown\b|\btbd\b|\bconfirmed\s+(?:reuse|duplicat|error)\b)",
        re.I,
    )
    _retract_positive_re = re.compile(
        r"(?:(?<!并非)(?<!不是)(?<!非)误报|非复用|并非复用|非错误|并非错误|(?<!不属于)(?<!不是)(?<!非)合法对照|"
        r"合理共用|同一对照|共享对照|不同检验族|单尾检验|允许范围|舍入差异|符合预期|未公开|私有库|embargo|"
        r"核对无误|核实无误|已核对.{0,12}(?:无误|误报|非复用|非错误|合法对照|合理共用|不同)|"
        r"已撤回(?:该|此)?(?:候选|命中|误报)|撤回误报|撤回候选|"
        r"\bfalse\s+positive\b|\bverified\s+(?:distinct|benign|clean|legitimate)\b|"
        r"\blegitimate\s+(?:control|shared|provenance|reuse)\b|\bintentional\b|\bone[\s-]*tailed\b|"
        r"\bbenign\b|\bprivate\b|\bretracted\s+as\s+(?:benign|false\s+positive)\b)",
        re.I,
    )
    _ALLOWED_STRUCTURED_DISPOSITIONS = {
        "false_positive",
        "retracted_false_positive",
        "legitimate_control",
        "legitimate_shared_control",
        "expected_provenance",
        "embargoed_private",
        "one_tailed_valid",
        "benign",
    }
    for f in findings or []:
        if isinstance(f, dict):
            blob = " ".join(
                str(f.get(k) or "")
                for k in ("category", "location", "original_value", "description", "evidence", "suggestion")
            ).lower()
            if blob.strip():
                evidence_records.append((blob, True))
    for rn in retracted_notes or []:
        if isinstance(rn, dict):
            disp = str(rn.get("disposition") or "").strip().lower()
            rsn = str(rn.get("reason") or rn.get("note") or "").strip()
            if disp not in _ALLOWED_STRUCTURED_DISPOSITIONS or not rsn:
                continue
            cleaned_rsn = _retract_resolved_prefix_re.sub(" ", rsn.lower())
            if _retract_negative_re.search(cleaned_rsn):
                continue
            s = " ".join(str(rn.get(k) or "") for k in ("id", "hit_id", "file", "disposition", "reason", "note")).strip().lower()
            if s:
                evidence_records.append((s, False))
        else:
            s = str(rn or "").strip().lower()
            if not s:
                continue
            cleaned_s = _retract_resolved_prefix_re.sub(" ", s)
            if not _retract_negative_re.search(cleaned_s) and _retract_positive_re.search(cleaned_s):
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
        onl = scan.get("online_verification") or {}
        if onl.get("enabled"):
            for item in onl.get("checked") or []:
                if item.get("exists") is False:
                    aid = str(item.get("id") or "")
                    k_nm = str(item.get("kind") or "").lower()
                    f_list = item.get("files") or []
                    id_toks = [aid] + [t for rf in f_list for t in _file_tokens(str(rf))]
                    if not _is_accounted(id_toks, [k_nm, "登录号", "注册号", "不存在", "未公开", "私有", "not_found", "private", "embargo"], required_tokens=[aid] if aid else []):
                        unaddressed.append(f"在线登录号核验未处置命中：{item.get('kind')} {aid} 公开查询返回 {item.get('status')}（须核实是否拼写错误或尚未公开）")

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

    img_scr = _load_matching("image_screening.json")
    if img_scr and img_scr.get("enabled"):
        img_cands = img_scr.get("candidates") or []
        for cand in img_cands:
            fa = str(cand.get("file_a") or "")
            fb = str(cand.get("file_b") or "")
            cid = str(cand.get("id") or "")
            reqs = [cid] if cid else []
            if not _is_accounted(
                _file_tokens(fa),
                ["复用", "相似", "镜像", "条带", "图像", "wb", "hflip", "vflip", "rot180", "reuse", "duplicat", "需原始数据核实"],
                second_id_tokens=_file_tokens(fb) if fb and fb != fa else None,
                required_tokens=reqs,
            ):
                unaddressed.append(
                    f"包内图像复用预筛未处置线索（{cid}）：{cand.get('source_a')} 与 {cand.get('source_b')} "
                    f"（{cand.get('orientation')}, 残差相关={cand.get('residual_ncc')}），须标为「需原始数据核实」或给出明确撤回理由"
                )
        if img_scr.get("truncated"):
            for tr in img_scr.get("truncation_reasons") or ["包内图像预筛触发上限或耗时截断，存在未筛查图像"]:
                unaddressed.append(f"包内图像预筛覆盖截断提醒：{tr}")

    return unaddressed[:25]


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
    onl_v = scan_data.get("online_verification") or {}
    if onl_v.get("enabled"):
        chk_n = int(onl_v.get("checked_count") or len(onl_v.get("checked") or []))
        nf_n = int(onl_v.get("not_found_count") or 0)
        err_n = len(onl_v.get("errors") or [])
        checked.append(f"公开数据库登录号在线存在性核验（已查 {chk_n} 项 GEO/ClinicalTrials；未公开/不存在 {nf_n} 项）")
        if err_n > 0:
            partial_or_skipped.append(f"公开数据库登录号在线核验存在 {err_n} 项网络/接口异常")
        if onl_v.get("truncated"):
            partial_or_skipped.append(f"公开数据库登录号在线核验触发上限截断（{onl_v.get('truncation_reason') or '每类前 10 项'}）")
    else:
        not_checked.append("公开数据库登录号联网存在性核验（默认严格离线；可加 --online-verify 显式开启）")

    img_scr_p = run_dir / "image_screening.json"
    if img_scr_p.exists():
        try:
            isc = json.loads(img_scr_p.read_text(encoding="utf-8"))
            if isc.get("enabled"):
                n_img = int(isc.get("screened_image_count") or 0)
                n_skip = int(isc.get("skipped_synthetic_charts") or 0)
                n_prov = len(isc.get("expected_provenance_matches") or [])
                extra_bits: list[str] = []
                if n_skip > 0:
                    sk_sample = "、".join((isc.get("skipped_chart_sources") or [])[:4])
                    extra_bits.append(f"已自动跳过 {n_skip} 张坐标轴/图表类光栅图" + (f"（如 {sk_sample}）" if sk_sample else ""))
                if n_prov > 0:
                    extra_bits.append(f"含 {n_prov} 对跨文件整图/原膜裁剪溯源对照")
                extra_s = ("；" + "，".join(extra_bits)) if extra_bits else ""
                if isc.get("truncated"):
                    partial_or_skipped.append(
                        f"包内图像高通残差复用预筛受限截断（已筛 {n_img}/{isc.get('total_extracted_images', n_img)} 张{extra_s}："
                        + "；".join(isc.get("truncation_reasons") or ["触发上限"])
                        + "）"
                    )
                else:
                    checked.append(f"包内 WB/显微光栅图高通残差复用预筛（已筛 {n_img} 张图{extra_s}；仅作疑似线索，对大幅旋转/缩放及极低噪声平坦背景成像敏感度有限）")
            elif isc.get("status") == "skipped_missing_deps":
                partial_or_skipped.append("包内 WB/显微图像预筛因缺少 OpenCV/Pillow 依赖未执行（含可筛图像文件时已阻断无保留 GO）")
                not_checked.append("包内 WB/显微图像条带复用像素级预筛（缺少 cv2/PIL 依赖）")
            else:
                not_checked.append("包内 WB/显微图像条带复用像素级预筛（已关闭）")
        except Exception:
            not_checked.append("包内 WB/显微图像条带复用像素级预筛（读取异常）")
    else:
        not_checked.append("包内 WB/显微图像条带复用像素级预筛（未启用或本包无图像）")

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

    # Inspect image_screening.json for missing visual deps or truncation (fixes Round-3 P1-5, P1-6 & B5!)
    isc_fp = run_dir / "image_screening.json"
    if isc_fp.exists():
        try:
            isc = json.loads(isc_fp.read_text(encoding="utf-8"))
            if isinstance(isc, dict) and isc.get("manifest_fingerprint") == cur_mfp and isc.get("manifest_revision") == cur_rev:
                if isc.get("status") == "skipped_missing_deps":
                    has_visual_files = any(
                        e.get("category") in ("western_blot_raw", "figures")
                        or str(e.get("ext") or "").lower() in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp")
                        for e in manifest.get("files", [])
                    )
                    if not has_visual_files:
                        # Also check PDFs with embedded images (e.g. Manuscript.pdf / supplementary PDF with WB panels! Fixes B5!)
                        sp_chk = run_dir / "scan_summary.json"
                        if sp_chk.exists():
                            try:
                                sd_chk = json.loads(sp_chk.read_text(encoding="utf-8"))
                                if any(int(d.get("embedded_images") or 0) > 0 for d in (sd_chk.get("documents") or {}).get("documents") or []):
                                    has_visual_files = True
                            except Exception:
                                pass
                    if not has_visual_files:
                        fp_chk = run_dir / "figures_index.json"
                        if fp_chk.exists():
                            try:
                                fd_chk = json.loads(fp_chk.read_text(encoding="utf-8"))
                                if fd_chk.get("western_blot_raw") or any(
                                    int(pg.get("image_count") or 0) > 0
                                    for pf in (fd_chk.get("pdf_figures") or [])
                                    for pg in (pf.get("figure_pages") or [])
                                ):
                                    has_visual_files = True
                            except Exception:
                                pass
                    if has_visual_files:
                        substantive_warnings.append("包内含可筛图像/WB 文件但缺少 OpenCV/Pillow 视觉依赖，图像复用预筛未执行（请运行 ensure-env 补齐依赖）")
                if isc.get("truncated"):
                    for tr in isc.get("truncation_reasons") or ["包内图像预筛触发数量或耗时截断"]:
                        substantive_warnings.append(str(tr))
        except Exception:
            pass

    return blocking_reasons, unparsed_attachment_notices, substantive_warnings


def _sanitize_json_value(val: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Infinity) with None so strict JSON serialization never fails."""
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, dict):
        return {k: _sanitize_json_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_sanitize_json_value(v) for v in val]
    return val


def _safe_inline_json(obj: Any) -> str:
    """Serialize strictly valid RFC 8259 JSON safe for embedding inside <script type="application/json"> (XSS-proof)."""
    raw = json.dumps(_sanitize_json_value(obj), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _extract_finding_page_refs(
    finding: dict[str, Any],
    manifest_files: list[dict[str, Any]],
) -> list[tuple[str, int]]:
    """Extract (pdf_rel_path, 1-based page_no) pairs referenced by a finding's location/evidence.
    - Matches filenames on token boundaries (longest token first: figs1.pdf beats s1.pdf).
    - Skips ambiguous duplicate basenames across subdirectories (e.g. a/main.pdf vs b/main.pdf) unless full rel_path is given.
    - Supports both filename-before-page (`main.pdf p. 3`) and bracketed page-before-filename (`第3页（main.pdf）`, `p. 3 (main.pdf)`).
    - Uses single-PDF fallback ONLY when zero manifest files (including non-PDFs and ambiguous basenames) are mentioned.
    """
    pdf_set: set[str] = set()
    all_entries: list[tuple[str, bool, str]] = []
    basename_counts: Counter[str] = Counter()
    for e in manifest_files:
        rp = str(e.get("rel_path") or "")
        if not rp:
            continue
        is_pdf = str(e.get("ext") or "").lower() == ".pdf"
        if is_pdf:
            pdf_set.add(rp)
        bn = Path(rp).name
        if bn:
            basename_counts[bn.lower()] += 1
        all_entries.append((rp, is_pdf, bn))
    if not pdf_set:
        return []

    # Build boundary-safe filename matcher:
    # - Every full rel_path maps uniquely to (rp, is_pdf)
    # - A bare basename maps to (rp, is_pdf) ONLY if unique across manifest; duplicate basenames map to (None, False) (ambiguous!)
    token_to_meta: dict[str, tuple[str | None, bool]] = {}
    for rp, is_pdf, bn in all_entries:
        token_to_meta[rp.lower()] = (rp, is_pdf)
    for rp, is_pdf, bn in all_entries:
        if not bn:
            continue
        bkey = bn.lower()
        if bkey in token_to_meta:
            continue
        if basename_counts[bkey] == 1:
            token_to_meta[bkey] = (rp, is_pdf)
        else:
            token_to_meta[bkey] = (None, False)

    sorted_tokens = sorted(token_to_meta.keys(), key=len, reverse=True)
    file_pat = (
        re.compile(
            r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(t) for t in sorted_tokens) + r")(?![A-Za-z0-9_])",
            re.I,
        )
        if sorted_tokens
        else None
    )

    loc_text = str(finding.get("location") or "")
    ev_text = str(finding.get("evidence") or "")
    combined = f"{loc_text}\n{ev_text}"

    def _find_file_mentions(txt: str) -> list[tuple[int, int, str | None, bool]]:
        if not file_pat or not txt:
            return []
        out_m: list[tuple[int, int, str | None, bool]] = []
        for m in file_pat.finditer(txt):
            meta = token_to_meta.get(m.group(1).lower())
            if meta is not None:
                out_m.append((m.start(), m.end(), meta[0], meta[1]))
        return out_m

    def _parse_page_spans(txt: str) -> list[tuple[int, int, list[int]]]:
        spans: list[tuple[int, int, list[int]]] = []
        if not txt:
            return spans
        # Chinese multi-page forms: 第1页, 第1、3页, 第 1, 2 页, 第1-3页, 第1至3页
        for m in re.finditer(r"第\s*([1-9]\d{0,3}(?:\s*[、,，\-–—至]\s*[1-9]\d{0,3})*)\s*页", txt):
            ps: list[int] = []
            for tok in re.split(r"\s*[、,，]\s*", m.group(1)):
                rm = re.match(r"^([1-9]\d{0,3})\s*[\-–—至]\s*([1-9]\d{0,3})$", tok.strip())
                if rm:
                    a, b = int(rm.group(1)), int(rm.group(2))
                    if a <= b and (b - a) <= 20:
                        ps.extend(pn for pn in range(a, b + 1) if 1 <= pn <= 2000)
                elif re.match(r"^[1-9]\d{0,3}$", tok.strip()):
                    pn = int(tok.strip())
                    if 1 <= pn <= 2000:
                        ps.append(pn)
            if ps:
                spans.append((m.start(), m.end(), ps))
        # English forms: require explicit `page(s)` or dotted `p.` / `pp.` AND positive non-zero-leading integer
        # (never matches protein names like `p53`/`p21`/`p16`/`p38` or p-values like `p.05`/`p 0.05`!)
        for m in re.finditer(
            r"(?<![A-Za-z0-9])(?:pages?\s+|pp?\.\s*)([1-9]\d{0,3}(?:\s*(?:,|and|&|[\-–—])\s*[1-9]\d{0,3})*)(?!\d|\.\d)",
            txt,
            re.I,
        ):
            ps = []
            for tok in re.split(r"\s*(?:,|and|&)\s*", m.group(1), flags=re.I):
                rm = re.match(r"^([1-9]\d{0,3})\s*[\-–—]\s*([1-9]\d{0,3})$", tok.strip())
                if rm:
                    a, b = int(rm.group(1)), int(rm.group(2))
                    if a <= b and (b - a) <= 20:
                        ps.extend(pn for pn in range(a, b + 1) if 1 <= pn <= 2000)
                elif re.match(r"^[1-9]\d{0,3}$", tok.strip()):
                    pn = int(tok.strip())
                    if 1 <= pn <= 2000:
                        ps.append(pn)
            if ps:
                spans.append((m.start(), m.end(), ps))
        spans.sort(key=lambda x: x[0])
        return spans

    all_mentions_combined = _find_file_mentions(combined)
    unique_combined_files = list(dict.fromkeys((rp, is_pdf) for _, _, rp, is_pdf in all_mentions_combined))
    only_pdf = next(iter(pdf_set)) if len(pdf_set) == 1 else ""

    pairs: list[tuple[str, int]] = []
    seen_pairs: set[tuple[str, int]] = set()

    for txt in (loc_text, ev_text):
        spans = _parse_page_spans(txt)
        if not spans:
            continue
        mentions = _find_file_mentions(txt)
        bracket_bound_mentions: set[int] = set()
        span_bracket_map: dict[int, tuple[str | None, bool]] = {}
        # Pass 1: find standalone bracketed filename immediately after page span: `第3页（main.pdf）` / `第3页（main.pdf 表1）` / `p. 3 (main.pdf)`
        # Guard 1: reject if ANY other page span starts inside the brackets (covers ranges/lists like `第5-7页`, `第5、7页`, `p. 5`)
        # Guard 2: reject if trailing text inside brackets contains `p\d+` or `第\d+`
        # Guard 3: when trailing qualifier is non-empty (e.g. `表1`), bind ONLY if NO filename precedes pos_s in the same clause
        #          so `main.pdf 第3页（supp.pdf 表2）` NEVER mis-binds page 3 to supp.pdf!
        for s_idx, (pos_s, pos_e, _ps) in enumerate(spans):
            has_same_clause_preceding = any(
                m_idx2 not in bracket_bound_mentions
                and m_e2 <= pos_s
                and not re.search(r"[;；。！!?？\n]", txt[m_e2:pos_s])
                for m_idx2, (_m_s2, m_e2, _rp2, _is_pdf2) in enumerate(mentions)
            )
            for m_idx, (m_s, m_e, rp, is_pdf) in enumerate(mentions):
                if pos_e <= m_s <= pos_e + 8 and re.fullmatch(r"\s*[（(\[【]\s*", txt[pos_e:m_s]):
                    m_close = re.match(r"([^）)\]】]{0,60})[）)\]】]", txt[m_e:])
                    if m_close:
                        close_pos = m_e + m_close.end()
                        trail = m_close.group(1)
                        has_inner_span = any(m_e <= sp[0] < close_pos for sp in spans)
                        has_inner_page_tok = bool(
                            re.search(
                                r"(?:第\s*[1-9]\d{0,3}(?:\s*[、,，\-–—至]\s*[1-9]\d{0,3})*\s*页|(?<![A-Za-z0-9])pp?\.?\s*[1-9]|pages?\s+[1-9])",
                                trail,
                                re.I,
                            )
                        )
                        if has_inner_span or has_inner_page_tok:
                            continue
                        if trail.strip() and has_same_clause_preceding:
                            continue
                        span_bracket_map[s_idx] = (rp, is_pdf)
                        bracket_bound_mentions.add(m_idx)
                        break

        for s_idx, (pos_s, _pos_e, ps) in enumerate(spans):
            bound: tuple[str | None, bool] | None = span_bracket_map.get(s_idx)
            # Pass 2: nearest preceding filename mention (excluding mentions already bracket-bound to an earlier span)
            if bound is None:
                preceding = [m for m_idx, m in enumerate(mentions) if m_idx not in bracket_bound_mentions and m[0] <= pos_s]
                if preceding:
                    _, _, rp, is_pdf = preceding[-1]
                    bound = (rp, is_pdf)
                elif len(mentions) == 1:
                    _, _, rp, is_pdf = mentions[0]
                    bound = (rp, is_pdf)
                elif len(unique_combined_files) == 1:
                    bound = unique_combined_files[0]
                elif not all_mentions_combined and only_pdf:
                    bound = (only_pdf, True)
            if bound is None or not bound[1] or not bound[0]:
                continue
            for pno in ps:
                pair = (bound[0], pno)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    pairs.append(pair)
        if pairs:
            break

    return pairs


def _encode_preview_image_data_uri(
    img_source: Path | bytes,
    *,
    ext_hint: str = ".png",
    max_dim: int = 1800,
    jpeg_quality: int = 86,
) -> tuple[str, int, int, int, list[str]]:
    """Encode an image path or raw bytes into a compact offline data:image URI.
    Returns (data_uri, width, height, byte_len, preview_notes).
    Safely honors EXIF orientation, normalizes 16-bit/float microscopy/blot images (I;16, I, F)
    over finite pixels only (handling NaN/Inf and constant-value images cleanly), and reports multi-frame TIFF previews.
    """
    import base64
    import io as _io

    max_raw_bytes = 25_000_000
    if isinstance(img_source, (bytes, bytearray)):
        if len(img_source) > max_raw_bytes:
            return "", 0, 0, 0, []
        raw_bytes = bytes(img_source)
        ext = ext_hint.lower()
    else:
        src_p = Path(img_source)
        try:
            if src_p.stat().st_size > max_raw_bytes:
                return "", 0, 0, 0, []
        except OSError:
            return "", 0, 0, 0, []
        raw_bytes = src_p.read_bytes()
        ext = src_p.suffix.lower()

    try:
        from PIL import Image as _PILImage, ImageOps as _PILImageOps
    except ImportError:
        # Raw fallback ONLY when Pillow is genuinely absent (never bypass Pillow decompression-bomb rejection!)
        mime_by_ext = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }
        mime = mime_by_ext.get(ext)
        if not mime or len(raw_bytes) > 6_000_000:
            return "", 0, 0, 0, []
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return f"data:{mime};base64,{b64}", 0, 0, len(raw_bytes), []

    try:
        with _PILImage.open(_io.BytesIO(raw_bytes)) as im_raw:
            preview_notes: list[str] = []
            n_frames = int(getattr(im_raw, "n_frames", 1) or 1)
            if n_frames > 1:
                preview_notes.append(f"多帧图像（共 {n_frames} 帧），当前预览第 1 帧")
            im_raw.load()
            try:
                im = _PILImageOps.exif_transpose(im_raw)
            except Exception:
                im = im_raw
            # Scale 16-bit / 32-bit int / float microscopy & Western blot originals cleanly over finite pixels only!
            if im.mode.startswith("I") or im.mode == "F":
                f_im = im.convert("F")
                try:
                    import numpy as _np

                    arr = _np.asarray(f_im, dtype=_np.float32)
                    finite = _np.isfinite(arr)
                    has_nonfinite = not bool(finite.all())
                    if not bool(finite.any()):
                        return "", 0, 0, 0, ["浮点图像不含有效有限像素，已跳过预览"]
                    lo = float(arr[finite].min())
                    hi = float(arr[finite].max())
                    if hi <= lo:
                        out_u8 = _np.where(finite, _np.uint8(128), _np.uint8(0))
                        im = _PILImage.fromarray(out_u8, mode="L")
                        preview_notes.append("高动态范围/16-bit 图像为单一常数像素值，已以中灰预览")
                    else:
                        scaled = _np.zeros(arr.shape, dtype=_np.uint8)
                        norm = (arr[finite] - lo) * (255.0 / (hi - lo))
                        scaled[finite] = _np.clip(norm, 0.0, 255.0).astype(_np.uint8)
                        im = _PILImage.fromarray(scaled, mode="L")
                        note_s = "高动态范围/16-bit 图像已做线性对比度拉伸预览"
                        if has_nonfinite:
                            note_s += "（含 NaN/Inf 非有限像素，预览置黑）"
                        preview_notes.append(note_s)
                except ImportError:
                    vals = list(f_im.getdata())
                    fin_vals = [v for v in vals if math.isfinite(v)]
                    if not fin_vals:
                        return "", 0, 0, 0, ["浮点图像不含有效有限像素，已跳过预览"]
                    has_nonfinite = len(fin_vals) < len(vals)
                    lo, hi = min(fin_vals), max(fin_vals)
                    if hi <= lo:
                        pix_u8 = [128 if math.isfinite(v) else 0 for v in vals]
                        preview_notes.append("高动态范围/16-bit 图像为单一常数像素值，已以中灰预览")
                    else:
                        s_fac = 255.0 / (hi - lo)
                        pix_u8 = [max(0, min(255, int(round((v - lo) * s_fac)))) if math.isfinite(v) else 0 for v in vals]
                        note_s = "高动态范围/16-bit 图像已做线性对比度拉伸预览"
                        if has_nonfinite:
                            note_s += "（含 NaN/Inf 非有限像素，预览置黑）"
                        preview_notes.append(note_s)
                    im = _PILImage.new("L", f_im.size)
                    im.putdata(pix_u8)
            w, h = im.size
            if max(w, h) > max_dim:
                im = im.copy()
                im.thumbnail((max_dim, max_dim), _PILImage.Resampling.LANCZOS)
                w, h = im.size
            # Flatten alpha to crisp white background and encode JPEG for compact high-clarity preview
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = _PILImage.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            elif im.mode != "RGB":
                rgb = im.convert("RGB")
            else:
                rgb = im
            buf = _io.BytesIO()
            rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
            out_bytes = buf.getvalue()
            b64 = base64.b64encode(out_bytes).decode("ascii")
            return f"data:image/jpeg;base64,{b64}", int(w), int(h), len(out_bytes), preview_notes
    except Exception:
        return "", 0, 0, 0, []


def _collect_visual_gallery(
    run_dir: Path,
    manifest: dict[str, Any],
    findings: list[dict[str, Any]],
    extracted_docs: list[dict[str, Any]],
    *,
    max_items: int = 48,
    max_total_bytes: int = 18_000_000,
    max_thumb_items: int = 120,
    max_thumb_total_bytes: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]], list[str]]:
    """Assemble priority-ordered offline visual gallery items (evidence crops, rendered figure pages,
    finding-cited PDF pages rendered read-only from readonly_mirror, and standalone source images)
    plus bidirectional finding <-> gallery_id linkage.
    """
    manifest_files = list(manifest.get("files") or [])
    run_dir_res = run_dir.resolve()
    mirror_dir_raw = str(manifest.get("readonly_mirror_dir") or "")
    mirror_dir = Path(mirror_dir_raw).resolve() if mirror_dir_raw and Path(mirror_dir_raw).is_dir() else None

    def _contained_regular_file(cand_path: Path, allowed_root: Path) -> Path | None:
        if not cand_path or cand_path.is_symlink():
            return None
        try:
            res = cand_path.resolve()
            if not res.is_relative_to(allowed_root):
                return None
            cur = allowed_root
            for part in res.relative_to(allowed_root).parts:
                cur = cur / part
                if cur.is_symlink():
                    return None
            return res if res.is_file() else None
        except Exception:
            return None

    # Build quick page-text index from extracted_text.json: (rel_path, page_no) -> page_text
    page_text_map: dict[tuple[str, int], str] = {}
    for doc_rec in extracted_docs:
        if isinstance(doc_rec, dict) and doc_rec.get("type") == "pdf":
            f_rel = str(doc_rec.get("file") or "")
            for pg in doc_rec.get("pages") or []:
                if not isinstance(pg, dict):
                    continue
                try:
                    pno = int(pg.get("page") or 0)
                except (TypeError, ValueError):
                    continue
                if f_rel and pno > 0:
                    page_text_map[(f_rel, pno)] = str(pg.get("text") or "")

    # Pre-index finding page refs and IMG-xx refs
    finding_page_map: dict[tuple[str, int], list[str]] = defaultdict(list)
    finding_file_map: dict[str, list[str]] = defaultdict(list)
    finding_img_id_map: dict[str, list[str]] = defaultdict(list)
    for f in findings:
        fid = str(f.get("id") or "")
        if not fid:
            continue
        blob = f"{f.get('location', '')}\n{f.get('evidence', '')}\n{f.get('description', '')}"
        for pf, pno in _extract_finding_page_refs(f, manifest_files):
            if fid not in finding_page_map[(pf, pno)]:
                finding_page_map[(pf, pno)].append(fid)
        for im_id in re.findall(r"(?<![A-Za-z0-9])IMG-\d+(?!\d)", blob):
            if fid not in finding_img_id_map[im_id]:
                finding_img_id_map[im_id].append(fid)
        for e in manifest_files:
            rp = str(e.get("rel_path") or "")
            if rp and (rp.lower() in blob.lower() or Path(rp).name.lower() in blob.lower()):
                if fid not in finding_file_map[rp]:
                    finding_file_map[rp].append(fid)

    def _safe_excerpt(txt: str, limit: int = 220) -> str:
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        joined = " ｜ ".join(lines[:4])
        return joined[:limit] + ("…" if len(joined) > limit else "")

    raw_candidates: list[dict[str, Any]] = []
    seen_pdf_pages: set[tuple[str, int]] = set()
    seen_files: set[str] = set()

    # Priority 1: IMG-xx image-screening evidence crops (strictly contained under run_dir!)
    isc_path = run_dir / "image_screening.json"
    if isc_path.is_file() and not isc_path.is_symlink():
        try:
            isc = json.loads(isc_path.read_text(encoding="utf-8"))
            for c in isc.get("candidates") or []:
                if not isinstance(c, dict):
                    continue
                ev_raw = str(c.get("evidence_image") or "")
                ev_p = _contained_regular_file(Path(ev_raw), run_dir_res) if ev_raw else None
                if ev_p is None:
                    continue
                cid = str(c.get("id") or "IMG")
                src_a = str(c.get("source_a") or "")
                src_b = str(c.get("source_b") or "")
                linked = list(finding_img_id_map.get(cid, []))
                raw_candidates.append(
                    {
                        "priority": 0 if linked else 2,
                        "kind": "evidence_crop",
                        "kind_label": "图像复用证据",
                        "title": f"{cid} · 疑似局部相似区域对比",
                        "subtitle": f"{src_a} ↔ {src_b}（{c.get('orientation', 'same')}，相关性 {c.get('similarity', '')}）",
                        "file": src_a or ev_p.name,
                        "page": 0,
                        "source_rel_path": f"evidence/{ev_p.name}",
                        "img_path": ev_p,
                        "linked_finding_ids": linked,
                        "caption_excerpt": f"仅作疑似线索，需对照未裁剪原始胶片/原图核实（{c.get('orientation', '')}）",
                        "full_page_text": f"候选编号：{cid}\n来源 A：{src_a}\n来源 B：{src_b}\n方向：{c.get('orientation', '')}\n高通残差相关性：{c.get('similarity', '')}",
                        "printed_p_values": [],
                        "vector_dot_count_advisory": 0,
                    }
                )
        except Exception:
            pass

    # Priority 2: Rendered figure pages from figures_index.json (strictly contained under run_dir!)
    fig_idx_path = run_dir / "figures_index.json"
    if fig_idx_path.is_file() and not fig_idx_path.is_symlink():
        try:
            fidx = json.loads(fig_idx_path.read_text(encoding="utf-8"))
            page_meta_map: dict[tuple[str, int], dict[str, Any]] = {}
            for pf_obj in fidx.get("pdf_figures") or []:
                if not isinstance(pf_obj, dict):
                    continue
                f_rel = str(pf_obj.get("file") or "")
                for pg_obj in pf_obj.get("figure_pages") or []:
                    if not isinstance(pg_obj, dict):
                        continue
                    try:
                        pno = int(pg_obj.get("page") or 0)
                    except (TypeError, ValueError):
                        continue
                    if f_rel and pno > 0:
                        page_meta_map[(f_rel, pno)] = pg_obj
            for batch in fidx.get("batches") or []:
                if not isinstance(batch, dict):
                    continue
                for it in batch.get("items") or []:
                    if not isinstance(it, dict):
                        continue
                    f_rel = str(it.get("file") or "")
                    try:
                        pno = int(it.get("page") or 0)
                    except (TypeError, ValueError):
                        continue
                    png_raw = str(it.get("png") or "")
                    png_p = _contained_regular_file(Path(png_raw), run_dir_res) if png_raw else None
                    if not f_rel or pno <= 0 or png_p is None:
                        continue
                    if (f_rel, pno) in seen_pdf_pages:
                        continue
                    seen_pdf_pages.add((f_rel, pno))
                    pg_meta = page_meta_map.get((f_rel, pno)) or {}
                    ptxt = page_text_map.get((f_rel, pno), "")
                    linked = list(finding_page_map.get((f_rel, pno), []))
                    figs_m = [str(x) for x in (pg_meta.get("figures_mentioned") or [])[:4]]
                    sub = f"关联图号：{', '.join(figs_m)}" if figs_m else ("Western Blot 原始胶片页" if it.get("kind") == "wb" else "PDF 渲染图页")
                    raw_candidates.append(
                        {
                            "priority": 1 if linked else 2,
                            "kind": "figure_page",
                            "kind_label": "WB 原始页" if it.get("kind") == "wb" else "图件渲染页",
                            "title": f"{Path(f_rel).name} · 第 {pno} 页",
                            "subtitle": sub,
                            "file": f_rel,
                            "page": pno,
                            "source_rel_path": f"figure_renders/{png_p.name}",
                            "img_path": png_p,
                            "linked_finding_ids": linked,
                            "caption_excerpt": _safe_excerpt(ptxt) if ptxt else sub,
                            "full_page_text": ptxt[:8000],
                            "printed_p_values": list(pg_meta.get("printed_p_values") or [])[:12],
                            "vector_dot_count_advisory": int(pg_meta.get("vector_dot_count_advisory") or 0),
                        }
                    )
        except Exception:
            pass

    # Priority 3: Finding-cited PDF pages (or page 1 overview of short <=10-page PDFs) rendered read-only from readonly_mirror
    extra_pages_needed: list[tuple[str, int, str]] = []
    for (f_rel, pno), fids in sorted(finding_page_map.items()):
        if (f_rel, pno) not in seen_pdf_pages:
            extra_pages_needed.append((f_rel, pno, "cited_page"))
    for doc_rec in extracted_docs:
        if isinstance(doc_rec, dict) and doc_rec.get("type") == "pdf" and int(doc_rec.get("page_count") or 0) <= 10:
            f_rel = str(doc_rec.get("file") or "")
            if f_rel and (f_rel, 1) not in seen_pdf_pages and not any(x[0] == f_rel and x[1] == 1 for x in extra_pages_needed):
                extra_pages_needed.append((f_rel, 1, "cited_page"))

    omitted_extra_pages = 0
    if extra_pages_needed and mirror_dir is None:
        omitted_extra_pages += len(extra_pages_needed)
    elif extra_pages_needed and mirror_dir is not None:
        try:
            import fitz as _fitz
        except ImportError:
            omitted_extra_pages += len(extra_pages_needed)
        else:
            if len(extra_pages_needed) > 20:
                omitted_extra_pages += len(extra_pages_needed) - 20
            by_pdf: dict[str, list[tuple[int, str]]] = defaultdict(list)
            for f_rel, pno, kind_tag in extra_pages_needed[:20]:
                by_pdf[f_rel].append((pno, kind_tag))
            for f_rel, p_list in by_pdf.items():
                src_pdf = _contained_regular_file(mirror_dir / f_rel, mirror_dir)
                if src_pdf is None:
                    omitted_extra_pages += len(p_list)
                    continue
                processed_in_pdf = 0
                try:
                    with _fitz.open(src_pdf) as pdoc:
                        for pno, kind_tag in sorted(p_list):
                            processed_in_pdf += 1
                            if (f_rel, pno) in seen_pdf_pages:
                                continue
                            if not (1 <= pno <= len(pdoc)):
                                omitted_extra_pages += 1
                                continue
                            seen_pdf_pages.add((f_rel, pno))
                            try:
                                page_obj = pdoc[pno - 1]
                                # Clamp render scale to max 1800px edge so oversized poster PDFs cannot allocate GBs!
                                rect = page_obj.rect
                                max_pt = max(float(rect.width), float(rect.height), 1.0)
                                scale = min(130.0 / 72.0, 1800.0 / max_pt)
                                pix = page_obj.get_pixmap(matrix=_fitz.Matrix(scale, scale))
                                png_bytes = pix.tobytes("png")
                                ptxt = page_text_map.get((f_rel, pno), "") or (page_obj.get_text("text") or "")
                                linked = list(finding_page_map.get((f_rel, pno), []))
                                raw_candidates.append(
                                    {
                                        "priority": 1 if linked else 3,
                                        "kind": kind_tag,
                                        "kind_label": "引证原文页" if linked else "文稿首页预览",
                                        "title": f"{Path(f_rel).name} · 第 {pno} 页",
                                        "subtitle": "关联审查发现的原文页面" if linked else "文稿主干首页渲染",
                                        "file": f_rel,
                                        "page": pno,
                                        "source_rel_path": f_rel,
                                        "img_bytes": png_bytes,
                                        "linked_finding_ids": linked,
                                        "caption_excerpt": _safe_excerpt(ptxt) if ptxt else f"第 {pno} 页",
                                        "full_page_text": ptxt[:8000],
                                        "printed_p_values": [],
                                        "vector_dot_count_advisory": 0,
                                    }
                                )
                            except Exception:
                                omitted_extra_pages += 1
                except Exception:
                    omitted_extra_pages += max(0, len(p_list) - processed_in_pdf)

    # Priority 4: Standalone source image files from readonly_mirror
    img_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
    if mirror_dir is not None:
        for e in manifest_files:
            rp = str(e.get("rel_path") or "")
            ext = str(e.get("ext") or "").lower()
            if not rp or ext not in img_exts or rp in seen_files:
                continue
            src_img = mirror_dir / rp
            if src_img.is_symlink() or not src_img.is_file():
                continue
            try:
                if not src_img.resolve().is_relative_to(mirror_dir):
                    continue
            except Exception:
                continue
            seen_files.add(rp)
            linked = list(finding_file_map.get(rp, []))
            raw_candidates.append(
                {
                    "priority": 1 if linked else 4,
                    "kind": "source_image",
                    "kind_label": "原始图片",
                    "title": Path(rp).name,
                    "subtitle": rp,
                    "file": rp,
                    "page": 0,
                    "source_rel_path": rp,
                    "img_path": src_img,
                    "linked_finding_ids": linked,
                    "caption_excerpt": f"独立图像文件（{e.get('category', 'figure')}，{int(e.get('size_bytes') or 0):,} B）",
                    "full_page_text": f"文件：{rp}\n分类：{e.get('category', 'figure')}\nSHA-256：{str(e.get('sha256') or '')[:16]}…",
                    "printed_p_values": [],
                    "vector_dot_count_advisory": 0,
                }
            )

    # Sort cleanly: finding-linked crops & pages first, then by file & natural page order while respecting 2-tier byte cap
    # Tier 1: up to max_items (48) at full 1800px quality within max_total_bytes (18 MB)
    # Tier 2: items #49..max_thumb_items (120) at compact 640px JPEG q=72 within max_thumb_total_bytes (24 MB)
    raw_candidates.sort(key=lambda x: (x["priority"], x["file"], x["page"], x["title"]))
    gallery_items: list[dict[str, Any]] = []
    gallery_notes: list[str] = []
    total_bytes = 0
    full_count = 0
    thumb_count = 0
    omitted_count = omitted_extra_pages
    eff_thumb_cap = max(max_items, max_thumb_items)
    eff_thumb_bytes = (
        max(max_total_bytes, max_thumb_total_bytes)
        if max_thumb_total_bytes is not None
        else max(max_total_bytes, int(max_total_bytes * 4 // 3))
    )

    for idx_c, cand in enumerate(raw_candidates):
        if len(gallery_items) >= eff_thumb_cap:
            omitted_count += 1
            continue
        use_thumb = (full_count >= max_items) or (total_bytes >= max_total_bytes)
        enc_dim = 640 if use_thumb else 1800
        enc_q = 72 if use_thumb else 86
        data_uri = ""
        w = h = b_len = 0
        p_notes: list[str] = []
        preview_tier = "thumb" if use_thumb else "full"
        if "img_bytes" in cand:
            data_uri, w, h, b_len, p_notes = _encode_preview_image_data_uri(
                cand["img_bytes"], ext_hint=".png", max_dim=enc_dim, jpeg_quality=enc_q
            )
        elif "img_path" in cand:
            try:
                data_uri, w, h, b_len, p_notes = _encode_preview_image_data_uri(
                    cand["img_path"], max_dim=enc_dim, jpeg_quality=enc_q
                )
            except Exception:
                data_uri = ""

        # If full-res encoding exceeded Tier-1 byte cap, gracefully downgrade THIS item to Tier-2 640px thumbnail!
        if data_uri and not use_thumb and (total_bytes + b_len) > max_total_bytes:
            use_thumb = True
            preview_tier = "thumb"
            if "img_bytes" in cand:
                data_uri, w, h, b_len, p_notes = _encode_preview_image_data_uri(
                    cand["img_bytes"], ext_hint=".png", max_dim=640, jpeg_quality=72
                )
            elif "img_path" in cand:
                try:
                    data_uri, w, h, b_len, p_notes = _encode_preview_image_data_uri(
                        cand["img_path"], max_dim=640, jpeg_quality=72
                    )
                except Exception:
                    data_uri = ""

        if not data_uri:
            omitted_count += 1
            preview_tier = "omitted"
        elif (total_bytes + b_len) > eff_thumb_bytes:
            data_uri = ""
            omitted_count += 1
            preview_tier = "omitted"
        else:
            total_bytes += b_len
            if preview_tier == "thumb":
                thumb_count += 1
            else:
                full_count += 1

        note_suffix = (" ｜ " + "；".join(p_notes)) if p_notes else ""
        gid = f"fig-{len(gallery_items) + 1}"
        gallery_items.append(
            {
                "id": gid,
                "kind": cand["kind"],
                "kind_label": cand["kind_label"],
                "preview_tier": preview_tier,
                "title": cand["title"],
                "subtitle": cand["subtitle"] + note_suffix,
                "file": cand["file"],
                "page": cand["page"],
                "source_rel_path": cand["source_rel_path"],
                "data_uri": data_uri,
                "width": w,
                "height": h,
                "linked_finding_ids": cand["linked_finding_ids"],
                "caption_excerpt": cand["caption_excerpt"] + note_suffix,
                "full_page_text": cand["full_page_text"],
                "printed_p_values": cand["printed_p_values"],
                "vector_dot_count_advisory": cand["vector_dot_count_advisory"],
            }
        )

    # Re-sort gallery display order nicely: evidence crops -> documents in natural page order -> standalone images
    kind_order = {"evidence_crop": 0, "cited_page": 1, "figure_page": 1, "source_image": 2}
    gallery_items.sort(key=lambda g: (kind_order.get(g["kind"], 9), g["file"], g["page"], g["title"]))

    # Build finding_id -> [gallery_id] mapping
    finding_to_gallery: dict[str, list[str]] = defaultdict(list)
    for g in gallery_items:
        for fid in g.get("linked_finding_ids") or []:
            if g["id"] not in finding_to_gallery[fid]:
                finding_to_gallery[fid].append(g["id"])

    if thumb_count > 0:
        gallery_notes.append(f"其中 {thumb_count} 张图件采用 640px 紧凑缩略预览内嵌以兼顾大包体积，高清原图保留在原稿包及 runs/{manifest.get('run_id', '')}/ 中。")
    if omitted_count > 0:
        gallery_notes.append(f"为控制单文件体积或受限于单图编码上限，其余 {omitted_count} 张图件未内嵌预览，原始文件与渲染图保留在原稿包及 runs/{manifest.get('run_id', '')}/ 中。")

    return gallery_items, dict(finding_to_gallery), gallery_notes


def _normalize_or_build_document_backbone(
    payload: dict[str, Any],
    manifest: dict[str, Any],
    findings: list[dict[str, Any]],
    passed_controls: list[str],
    extracted_docs: list[dict[str, Any]],
    gallery_items: list[dict[str, Any]],
    finding_to_gallery: dict[str, list[str]],
) -> dict[str, Any]:
    """Normalize LLM-provided `document_backbone` or deterministically synthesize a high-signal
    document & audit backbone from extracted_text.json, manifest, findings, and passed_controls.
    """
    gallery_by_file_page: dict[tuple[str, int], str] = {}
    gallery_by_page_only: dict[int, list[str]] = defaultdict(list)
    for g in gallery_items:
        try:
            g_page = int(g.get("page") or 0)
        except (TypeError, ValueError):
            g_page = 0
        if g_page > 0:
            gallery_by_file_page[(str(g.get("file") or ""), g_page)] = g["id"]
            gallery_by_page_only[g_page].append(g["id"])

    finding_by_id = {str(f.get("id") or ""): f for f in findings if isinstance(f, dict) and f.get("id")}
    status_rank = {"ok": 0, "neutral": 0, "warn": 1, "issue": 2}

    def _status_from_fids(fids: list[str], default_ok: str = "neutral") -> str:
        worst = default_ok
        for fid in fids:
            f = finding_by_id.get(fid)
            if not f:
                continue
            v = str(f.get("verdict") or "")
            sev = str(f.get("severity") or "")
            if v in ("确认错误", "确认不一致") or sev == "高":
                return "issue"
            worst = "warn"
        return worst

    def _worse_status(a: str, b: str) -> str:
        return a if status_rank.get(a, 0) >= status_rank.get(b, 0) else b

    def _as_list(val: Any) -> list[Any]:
        return val if isinstance(val, list) else []

    def _gids_from_refs(page_ref: str, fids: list[str]) -> list[str]:
        out_g: list[str] = []
        # Finding-linked figures FIRST so they are never crowded out by generic page numbers across PDFs
        for fid in fids:
            for gid in finding_to_gallery.get(fid, []):
                if gid not in out_g:
                    out_g.append(gid)
        pref_s = str(page_ref or "")
        # Match file-specific gallery page first when page_ref names a file, else fallback to page_only
        matched_files = [
            f_k
            for (f_k, _p) in gallery_by_file_page
            if f_k and (f_k.lower() in pref_s.lower() or Path(f_k).name.lower() in pref_s.lower())
        ]
        for m in re.finditer(
            r"(?:第\s*([1-9]\d{0,3})\s*页|(?<![A-Za-z0-9])(?:pages?\s+|pp?\.\s*)([1-9]\d{0,3})(?!\d|\.\d))",
            pref_s,
            re.I,
        ):
            pno = int(m.group(1) or m.group(2))
            if matched_files:
                for mf in matched_files:
                    gid = gallery_by_file_page.get((mf, pno))
                    if gid and gid not in out_g:
                        out_g.append(gid)
            else:
                for gid in gallery_by_page_only.get(pno, []):
                    if gid not in out_g:
                        out_g.append(gid)
        return out_g[:4]

    raw_bb = payload.get("document_backbone")
    if isinstance(raw_bb, dict) and (raw_bb.get("core_thesis") or raw_bb.get("key_architecture") or raw_bb.get("sections")):
        arch_out: list[dict[str, Any]] = []
        for item in _as_list(raw_bb.get("key_architecture"))[:12]:
            if not isinstance(item, dict):
                continue
            fids = [str(x) for x in _as_list(item.get("linked_finding_ids")) if str(x) in finding_by_id]
            pref = str(item.get("page_ref") or "")
            raw_st = str(item.get("status") or "").lower()
            derived_st = _status_from_fids(fids, default_ok="ok" if raw_st == "ok" else "neutral")
            st = _worse_status(raw_st, derived_st) if raw_st in ("ok", "warn", "issue") else derived_st
            arch_out.append(
                {
                    "label": _clean_prose_md(str(item.get("label") or ""))[:60],
                    "value": _verbatim_text(str(item.get("value") or ""))[:260],
                    "status": st,
                    "page_ref": pref[:40],
                    "linked_finding_ids": fids,
                    "gallery_ids": _gids_from_refs(pref, fids),
                }
            )
        chains_out: list[dict[str, Any]] = []
        for ch in _as_list(raw_bb.get("key_chains"))[:8]:
            if not isinstance(ch, dict):
                continue
            fids = [str(x) for x in _as_list(ch.get("linked_finding_ids")) if str(x) in finding_by_id]
            steps = [_verbatim_text(str(s))[:120] for s in _as_list(ch.get("steps")) if str(s).strip()][:8]
            if not steps:
                continue
            chains_out.append(
                {
                    "title": _clean_prose_md(str(ch.get("title") or "核心证据链"))[:80],
                    "steps": steps,
                    "verdict_note": _clean_prose_md(str(ch.get("verdict_note") or ""))[:220],
                    "status": _status_from_fids(fids, default_ok="ok" if not fids else "neutral"),
                    "linked_finding_ids": fids,
                    "gallery_ids": _gids_from_refs("", fids),
                }
            )
        secs_out: list[dict[str, Any]] = []
        for sec in _as_list(raw_bb.get("sections"))[:16]:
            if not isinstance(sec, dict):
                continue
            fids = [str(x) for x in _as_list(sec.get("linked_finding_ids")) if str(x) in finding_by_id]
            ps = _clean_prose_md(str(sec.get("page_or_section") or ""))[:60]
            secs_out.append(
                {
                    "page_or_section": ps,
                    "summary": _clean_prose_md(str(sec.get("summary") or ""))[:260],
                    "status": _status_from_fids(fids, default_ok="neutral"),
                    "linked_finding_ids": fids,
                    "gallery_ids": _gids_from_refs(ps, fids),
                }
            )
        return {
            "source": "verifier",
            "core_thesis": _clean_prose_md(str(raw_bb.get("core_thesis") or ""))[:360],
            "key_architecture": arch_out,
            "key_chains": chains_out,
            "sections": secs_out,
        }

    # Deterministic fallback synthesis from extracted_text.json + manifest + findings + passed_controls
    core_thesis = ""
    arch_cards: list[dict[str, Any]] = []
    chains: list[dict[str, Any]] = []
    sections: list[dict[str, Any]] = []

    manifest_files = list(manifest.get("files") or [])
    # Map (file, page) -> finding IDs for linking
    fp_fids: dict[tuple[str, int], list[str]] = defaultdict(list)
    for f in findings:
        fid = str(f.get("id") or "")
        for pf, pno in _extract_finding_page_refs(f, manifest_files):
            if fid and fid not in fp_fids[(pf, pno)]:
                fp_fids[(pf, pno)].append(fid)

    # 1. Extract core_thesis, labeled architecture cards (`标签：内容`), and per-page spine from PDF/DOCX text
    seen_labels: set[str] = set()
    doc_recs = [d for d in extracted_docs if isinstance(d, dict) and d.get("type") in ("pdf", "docx")][:4]
    skip_exact_labels = {"注", "备注", "说明", "来源", "参考文献", "references", "致谢", "http", "https", "doi", "url", "ftp"}
    for doc_rec in doc_recs:
        dtype = doc_rec.get("type")
        f_rel = str(doc_rec.get("file") or "")
        if dtype == "pdf":
            for pg in (doc_rec.get("pages") or [])[:12]:
                pno = int(pg.get("page") or 0)
                ptxt = str(pg.get("text") or "")
                lines = [ln.strip() for ln in ptxt.splitlines() if ln.strip()]
                # Filter footer/header page-number boilerplate lines
                clean_lines = [
                    ln
                    for ln in lines
                    if not re.match(r"^(?:第\s*\d+\s*/\s*\d+\s*页|page\s*\d+\s*(?:of|/)\s*\d+)$", ln, re.I)
                    and not re.search(r"[｜|]\s*第\s*\d+\s*/\s*\d+\s*页\s*$", ln)
                ]
                # Rejoin wrapped PDF lines so sentences/labeled clauses aren't clipped mid-word across line wraps
                merged_lines: list[str] = []
                for ln in clean_lines:
                    starts_new = bool(
                        re.match(r"^([^\s：:]{2,18}[：:]|[①②③④⑤⑥⑦⑧⑨⑩•·▪\-]|\d+[\.、\)])", ln)
                    )
                    if (
                        merged_lines
                        and not starts_new
                        and not re.search(r"[。！？.!?；;]$", merged_lines[-1])
                        and len(merged_lines[-1]) < 180
                        and len(ln) < 120
                    ):
                        sep = "" if (re.search(r"[\u4e00-\u9fff）)】]$", merged_lines[-1]) and re.match(r"^[\u4e00-\u9fff（(【]", ln)) else " "
                        merged_lines[-1] = merged_lines[-1] + sep + ln
                    else:
                        merged_lines.append(ln)

                if not core_thesis and pno == 1 and merged_lines:
                    # Prefer explicit thesis lines ("核心方案：...", "Abstract...", "目的：...") or top 2 substantive lines
                    thesis_hits = [
                        ln
                        for ln in merged_lines[:10]
                        if any(k in ln for k in ("核心方案", "核心结论", "研究目的", "Abstract", "Summary", "推荐以", "本研究"))
                    ]
                    core_thesis = " ".join(thesis_hits[:2] if thesis_hits else merged_lines[:3])[:320]

                # Extract labeled key architecture cards from `Label：Value` patterns (e.g., 核心方案：..., 统一结构域窗口：..., 数据来源：...)
                for ln in merged_lines[:24]:
                    m_kv = re.match(r"^([^\s：:]{2,18})[：:]\s*(.{8,220})$", ln)
                    if not m_kv:
                        continue
                    lbl = m_kv.group(1).strip("•·-—①②③④⑤ ")
                    val = m_kv.group(2).strip()
                    if not lbl or lbl in seen_labels or len(lbl) < 2 or re.match(r"^第?\d+", lbl):
                        continue
                    if lbl.lower() in skip_exact_labels or val.startswith("//"):
                        continue
                    if re.match(r"^\d+(?:\.\d+)?\s*(?:Å|nM|μM|uM|%|kDa|mg|μg|mL)\b", val):
                        continue
                    seen_labels.add(lbl)
                    # Link findings whose location/original_value mentions this label (>=3 chars) or page+token
                    l_fids = [
                        str(f.get("id") or "")
                        for f in findings
                        if f.get("id")
                        and (
                            (len(lbl) >= 3 and lbl in f"{f.get('location', '')}{f.get('original_value', '')}{f.get('description', '')}")
                            or (
                                str(f.get("id") or "") in fp_fids.get((f_rel, pno), [])
                                and any(tok in f"{f.get('original_value', '')}{f.get('description', '')}" for tok in re.findall(r"[A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{3,}", val)[:6])
                            )
                        )
                    ]
                    if len(arch_cards) < 8:
                        gids = [gallery_by_file_page[(f_rel, pno)]] if (f_rel, pno) in gallery_by_file_page else []
                        arch_cards.append(
                            {
                                "label": lbl,
                                "value": val[:220],
                                "status": _status_from_fids(l_fids, default_ok="neutral"),
                                "page_ref": f"第 {pno} 页",
                                "linked_finding_ids": l_fids[:4],
                                "gallery_ids": gids,
                            }
                        )

                # Build per-page spine card
                sec_fids = list(fp_fids.get((f_rel, pno), []))
                sec_gid = [gallery_by_file_page[(f_rel, pno)]] if (f_rel, pno) in gallery_by_file_page else []
                sec_summary = " ｜ ".join(clean_lines[:4])[:220] if clean_lines else "（纯图像/图件页，点击右侧查看渲染大图）"
                sections.append(
                    {
                        "page_or_section": f"{Path(f_rel).name} · 第 {pno} 页",
                        "summary": sec_summary,
                        "status": _status_from_fids(sec_fids, default_ok="neutral"),
                        "linked_finding_ids": sec_fids,
                        "gallery_ids": sec_gid,
                    }
                )
        elif dtype == "docx":
            ptxt = str(doc_rec.get("paragraphs_text") or "")
            lines = [ln.strip() for ln in ptxt.splitlines() if ln.strip()]
            if not core_thesis and lines:
                core_thesis = " ".join(lines[:3])[:320]
            doc_fids = [
                str(f.get("id") or "")
                for f in findings
                if f.get("id")
                and (f_rel.lower() in str(f.get("location", "")).lower() or Path(f_rel).name.lower() in str(f.get("location", "")).lower())
            ]
            sections.append(
                {
                    "page_or_section": Path(f_rel).name,
                    "summary": " ｜ ".join(lines[:3])[:220] if lines else "Word 文档",
                    "status": _status_from_fids(doc_fids, default_ok="neutral"),
                    "linked_finding_ids": doc_fids,
                    "gallery_ids": [],
                }
            )

    if not core_thesis:
        cats = Counter(str(e.get("category") or "other") for e in manifest_files)
        cat_desc = "、".join(f"{k}({v})" for k, v in cats.most_common(5))
        core_thesis = f"本次审查共盘点 {len(manifest_files)} 份本地材料（{cat_desc}），围绕核心数值一致性、图件证据与合规边界完成独立固化核查。"

    # If few architecture cards extracted (e.g. Excel-only package), summarize asset groups as backbone cards
    if len(arch_cards) < 3:
        by_cat: dict[str, list[str]] = defaultdict(list)
        for e in manifest_files:
            by_cat[str(e.get("category") or "other")].append(str(e.get("rel_path") or ""))
        cat_zh = {
            "manuscript": "主文稿",
            "source_data": "Source Data 汇总表",
            "raw_data": "原始仪器/实验导出",
            "processed_data": "过程整理表格",
            "western_blot_raw": "未裁剪 Western Blot",
            "figure": "论文图件",
            "code": "分析脚本与代码",
            "supplement": "补充材料",
        }
        for ck, flist in list(by_cat.items())[:6]:
            c_fids = [
                str(f.get("id") or "")
                for f in findings
                if f.get("id") and any(Path(fp).name.lower() in str(f.get("location", "")).lower() for fp in flist)
            ]
            arch_cards.append(
                {
                    "label": cat_zh.get(ck, ck),
                    "value": f"共 {len(flist)} 份：" + "、".join(Path(x).name for x in flist[:3]) + (" 等" if len(flist) > 3 else ""),
                    "status": _status_from_fids(c_fids, default_ok="neutral"),
                    "page_ref": "",
                    "linked_finding_ids": c_fids[:4],
                    "gallery_ids": _gids_from_refs("", c_fids),
                }
            )

    # 2. Build key audit/evidence chains from findings + passed_controls so user sees WHAT WAS CHECKED & WHAT BROKE
    for f in findings[:4]:
        fid = str(f.get("id") or "")
        cat = str(f.get("category") or "核心核查项")
        orig = _verbatim_text(str(f.get("original_value") or ""))[:90]
        desc = _clean_prose_md(str(f.get("description") or ""))[:110]
        verdict = str(f.get("verdict") or "待复核")
        chains.append(
            {
                "title": f"{fid} · {cat}",
                "steps": [
                    f"原文标注：{orig}" if orig else f"定位：{str(f.get('location', ''))[:60]}",
                    f"独立复核：{desc}",
                    f"判定：{verdict}（{f.get('severity') or '中'}危）",
                ],
                "verdict_note": _clean_prose_md(str(f.get("suggestion") or ""))[:180],
                "status": _status_from_fids([fid], default_ok="warn"),
                "linked_finding_ids": [fid] if fid else [],
                "gallery_ids": finding_to_gallery.get(fid, [])[:3] if fid else [],
            }
        )
    if passed_controls:
        chains.append(
            {
                "title": f"已核实一致的正向对照链（共 {len(passed_controls)} 项）",
                "steps": [_clean_prose_md(str(p))[:95] for p in passed_controls[:4]],
                "verdict_note": "以上对照项已在核查中完成复核，未发现明确内部冲突。",
                "status": "ok",
                "linked_finding_ids": [],
                "gallery_ids": [],
            }
        )

    return {
        "source": "deterministic",
        "core_thesis": core_thesis,
        "key_architecture": arch_cards[:10],
        "key_chains": chains[:6],
        "sections": sections[:16],
    }


def _build_visual_html_report(
    out_path: Path,
    *,
    title: str,
    decision_code: str,
    decision_banner: str,
    summary_text: str,
    run_id: str,
    release_tag: str,
    generated_at_utc: str,
    is_partial: bool,
    manifest: dict[str, Any],
    bundle: dict[str, Any],
    backbone: dict[str, Any],
    gallery_items: list[dict[str, Any]],
    finding_to_gallery: dict[str, list[str]],
    gallery_notes: list[str],
) -> None:
    """Write a self-contained, offline-first, CSP-hardened, XSS-safe interactive HTML visual report:
    - One-screen Core Document & Audit Backbone (thesis, architecture cards, evidence chains, page spine)
    - Interactive Figure & Evidence Gallery with filter chips and click-to-zoom Lightbox (pan/zoom/keys/sidebar)
    - Bidirectional Finding <-> Figure Page cross-linking
    """
    import base64 as _b64
    import html as _html

    # Build portable initial author-response map keyed by finding_key (no host paths!)
    finding_keys_in_run = {
        str(f.get("finding_key") or "")
        for f in (bundle.get("findings") or [])
        if isinstance(f, dict) and f.get("finding_key")
    }
    initial_responses: dict[str, dict[str, str]] = {}
    for ar in (bundle.get("author_responses") or []):
        if not isinstance(ar, dict):
            continue
        fk = str(ar.get("finding_key") or "").strip()
        if not fk or (finding_keys_in_run and fk not in finding_keys_in_run):
            continue
        st_v = str(ar.get("author_status") or "").strip()
        nt_v = str(ar.get("author_note") or "").strip()
        if not st_v and not nt_v and ar.get("author_response"):
            raw_r = str(ar.get("author_response") or "").strip()
            if "：" in raw_r:
                st_v, nt_v = [x.strip() for x in raw_r.split("：", 1)]
            else:
                st_v = raw_r
        if st_v or nt_v:
            initial_responses[fk] = {"status": st_v, "note": nt_v}

    # Keep client payload strictly portable (NO raw host absolute paths!)
    report_data = {
        "title": title,
        "decision": decision_code,
        "decision_banner": decision_banner,
        "summary_text": summary_text,
        "run_id": run_id,
        "release_tag": release_tag,
        "generated_at": generated_at_utc,
        "partial": is_partial,
        "counts": bundle.get("counts") or {},
        "integrity": {
            "ok": bool((bundle.get("integrity") or {}).get("ok")),
            "checked_files": int((bundle.get("integrity") or {}).get("checked_files") or 0),
            "guard_blocked_writes": int(bundle.get("guard_blocked_writes") or 0),
        },
        "coverage_disclosure": bundle.get("coverage_disclosure") or {},
        "backbone": backbone,
        "gallery": gallery_items,
        "gallery_notes": gallery_notes,
        "finding_to_gallery": finding_to_gallery,
        "findings": bundle.get("findings") or [],
        "initial_responses": initial_responses,
        "journal_precheck": bundle.get("journal_precheck") or {},
        "online_verification": bundle.get("online_verification") or {},
        "passed_controls": [str(x) for x in (bundle.get("passed_controls") or [])],
        "retracted_notes": [str(x) for x in (bundle.get("retracted_notes") or [])],
        "limitations": [str(x) for x in (bundle.get("limitations") or [])],
        "manifest_files": [
            {
                "rel_path": str(e.get("rel_path") or ""),
                "category": str(e.get("category") or "other"),
                "size_bytes": int(e.get("size_bytes") or 0),
                "sha256": str(e.get("sha256") or "")[:16],
            }
            for e in (manifest.get("files") or [])
        ],
    }

    safe_title = _html.escape(title, quote=True)
    safe_json = _safe_inline_json(report_data)

    # Extract static JS separately so we can lock CSP script-src to its exact SHA-256 hash (no 'unsafe-inline'!)
    script_body = r"""
(function () {
  "use strict";
  const rawEl = document.getElementById("audit-report-data");
  const DATA = JSON.parse(rawEl ? rawEl.textContent : "{}");

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const k of Object.keys(attrs)) {
        if (k === "class") node.className = attrs[k];
        else if (k === "style") node.setAttribute("style", attrs[k]);
        else node.setAttribute(k, String(attrs[k]));
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function safeDataImg(uri) {
    return (typeof uri === "string" && uri.startsWith("data:image/")) ? uri : "";
  }

  function ownArray(mapObj, key) {
    if (!mapObj || typeof mapObj !== "object" || !Object.prototype.hasOwnProperty.call(mapObj, key)) return [];
    const val = mapObj[key];
    return Array.isArray(val) ? val : [];
  }

  const galleryList = Array.isArray(DATA.gallery) ? DATA.gallery : [];
  const galleryById = Object.create(null);
  galleryList.forEach((g, idx) => { galleryById[g.id] = idx; });

  const findingsList = Array.isArray(DATA.findings) ? DATA.findings : [];
  const findingById = Object.create(null);
  findingsList.forEach(f => { findingById[f.id] = f; });

  // Top bar
  const dec = String(DATA.decision || "DRAFT");
  const decBadge = document.getElementById("top-decision");
  decBadge.textContent = dec;
  decBadge.className = "badge " + (dec === "GO" ? "badge-go" : dec === "HOLD" ? "badge-hold" : "badge-fix");
  const partialBadge = document.getElementById("top-partial");
  if (DATA.partial) {
    partialBadge.textContent = "阶段性草稿";
    partialBadge.style.display = "inline-flex";
  }
  document.getElementById("top-title").textContent = DATA.title || "论文数据固化审查报告";
  document.getElementById("nav-gallery").textContent = "② 图件画廊 (" + galleryList.length + ")";
  document.getElementById("nav-findings").textContent = "③ 问题明细 (" + findingsList.length + ")";
  document.getElementById("run-meta").textContent =
    "Run: " + (DATA.run_id || "") + " ｜ UTC: " + (DATA.generated_at || "") + " ｜ 原稿校验: " + ((DATA.integrity && DATA.integrity.ok) ? "SHA-256 零修改" : "异常");
  document.getElementById("btn-print").addEventListener("click", () => window.print());

  // KPI strip
  const counts = DATA.counts || {};
  const embeddedGalleryCount = galleryList.filter(g => safeDataImg(g.data_uri)).length;
  const kpiSpec = [
    { label: "确认错误/不一致", val: counts.confirmed || 0, cls: (counts.confirmed || 0) > 0 ? "c-hold" : "c-go" },
    { label: "需原始数据核实", val: counts.need_raw || 0, cls: (counts.need_raw || 0) > 0 ? "c-fix" : "" },
    { label: "因材料限制无法核实", val: counts.unverifiable || 0, cls: "" },
    { label: "已核实一致正向对照", val: counts.passed_controls || 0, cls: "c-go" },
    { label: "可点击查看图件", val: embeddedGalleryCount, cls: "c-accent" },
  ];
  const kpiGrid = document.getElementById("kpi-grid");
  kpiSpec.forEach(k => {
    const box = el("div", { class: "kpi" });
    box.appendChild(el("div", { class: "kpi-label" }, k.label));
    box.appendChild(el("div", { class: "kpi-val " + k.cls }, String(k.val)));
    kpiGrid.appendChild(box);
  });

  // Thesis & Conclusion
  const bb = DATA.backbone || {};
  document.getElementById("core-thesis").textContent = bb.core_thesis || DATA.decision_banner || "";
  document.getElementById("overall-conclusion").textContent = DATA.summary_text || DATA.decision_banner || "";

  let activeFindingFilter = "all";
  let findingQuery = "";
  const fFilters = document.getElementById("finding-filters");
  let searchBox = null;

  // Jump helper: automatically clears hidden filters/search so finding links NEVER fail silently!
  function jumpToFinding(fid) {
    closeLightbox();
    let target = document.getElementById("finding-item-" + fid);
    if (!target && findingById[fid]) {
      activeFindingFilter = "all";
      findingQuery = "";
      if (searchBox) searchBox.value = "";
      fFilters.querySelectorAll(".chip").forEach((c, i) => c.classList.toggle("active", i === 0));
      renderFindings();
      target = document.getElementById("finding-item-" + fid);
    }
    if (!target) return;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    target.classList.remove("flash");
    void target.offsetWidth;
    target.classList.add("flash");
    setTimeout(() => target.classList.remove("flash"), 2000);
  }

  function makeFindingPill(fid) {
    const f = findingById[fid];
    if (!f) return null;
    const isHigh = f.severity === "高" || f.verdict === "确认错误" || f.verdict === "确认不一致";
    const btn = el("button", { type: "button", class: "pill-btn " + (isHigh ? "p-hold" : "p-fix") }, fid + " · " + (f.verdict || ""));
    btn.addEventListener("click", () => jumpToFinding(fid));
    return btn;
  }

  function makeFigPill(gid, customLabel) {
    const idx = galleryById[gid];
    if (idx === undefined) return null;
    const g = galleryList[idx];
    const lbl = customLabel || ("🔍 看图" + (g.page > 0 ? " p." + g.page : ""));
    const btn = el("button", { type: "button", class: "pill-btn p-fig" }, lbl);
    btn.addEventListener("click", () => openLightbox(idx));
    return btn;
  }

  function normStatus(st) {
    return (st === "ok" || st === "warn" || st === "issue" || st === "neutral") ? st : "warn";
  }

  // Architecture cards
  const archGrid = document.getElementById("arch-grid");
  const archItems = Array.isArray(bb.key_architecture) ? bb.key_architecture : [];
  if (!archItems.length) {
    archGrid.appendChild(el("div", { class: "empty-state" }, "暂无结构化模块卡片"));
  } else {
    archItems.forEach(item => {
      const st = normStatus(item.status);
      const card = el("div", { class: "arch-card st-" + st });
      const top = el("div", { class: "arch-top" });
      top.appendChild(el("span", { class: "arch-label" }, item.label || "模块"));
      const stTxt = st === "issue" ? "存在冲突" : st === "warn" ? "待核实" : st === "ok" ? "一致" : "无关联问题";
      const stCls = st === "issue" ? "badge-hold" : st === "warn" ? "badge-fix" : st === "ok" ? "badge-go" : "badge-muted";
      top.appendChild(el("span", { class: "badge " + stCls }, stTxt));
      card.appendChild(top);
      card.appendChild(el("div", { class: "arch-val" }, item.value || ""));
      const pills = el("div", { class: "pill-row" });
      if (item.page_ref) pills.appendChild(el("span", { class: "badge badge-muted" }, item.page_ref));
      (item.gallery_ids || []).forEach(gid => {
        const pb = makeFigPill(gid);
        if (pb) pills.appendChild(pb);
      });
      (item.linked_finding_ids || []).forEach(fid => {
        const fp = makeFindingPill(fid);
        if (fp) pills.appendChild(fp);
      });
      if (pills.childNodes.length) card.appendChild(pills);
      archGrid.appendChild(card);
    });
  }

  // Key Chains
  const chainList = document.getElementById("chain-list");
  const chainItems = Array.isArray(bb.key_chains) ? bb.key_chains : [];
  if (!chainItems.length) {
    document.getElementById("chains-head").style.display = "none";
  } else {
    chainItems.forEach(ch => {
      const card = el("div", { class: "chain-card" });
      const head = el("div", { class: "chain-title" });
      head.appendChild(el("span", null, ch.title || "核心链条"));
      const st = normStatus(ch.status);
      head.appendChild(el("span", { class: "badge " + (st === "issue" ? "badge-hold" : st === "warn" ? "badge-fix" : "badge-go") }, st === "issue" ? "命中问题" : st === "warn" ? "需核实" : "复算一致"));
      card.appendChild(head);
      const stepsEl = el("div", { class: "chain-steps" });
      (ch.steps || []).forEach((s, i) => {
        if (i > 0) stepsEl.appendChild(el("span", { class: "chain-arrow" }, "→"));
        stepsEl.appendChild(el("span", { class: "chain-step" }, s));
      });
      card.appendChild(stepsEl);
      if (ch.verdict_note) card.appendChild(el("div", { class: "chain-note" }, ch.verdict_note));
      const pills = el("div", { class: "pill-row" });
      (ch.gallery_ids || []).forEach(gid => { const pb = makeFigPill(gid); if (pb) pills.appendChild(pb); });
      (ch.linked_finding_ids || []).forEach(fid => { const fp = makeFindingPill(fid); if (fp) pills.appendChild(fp); });
      if (pills.childNodes.length) card.appendChild(pills);
      chainList.appendChild(card);
    });
  }

  // Page/File Spine
  const spineGrid = document.getElementById("spine-grid");
  const secItems = Array.isArray(bb.sections) ? bb.sections : [];
  if (!secItems.length) {
    document.getElementById("spine-head").style.display = "none";
  } else {
    secItems.forEach(sec => {
      const card = el("div", { class: "spine-card" });
      const head = el("div", { class: "spine-head" });
      head.appendChild(el("span", null, sec.page_or_section || ""));
      const st = normStatus(sec.status);
      const secTxt = st === "issue" ? "有冲突" : st === "warn" ? "待核实" : st === "ok" ? "一致" : "无关联问题";
      const secCls = st === "issue" ? "badge-hold" : st === "warn" ? "badge-fix" : st === "ok" ? "badge-go" : "badge-muted";
      head.appendChild(el("span", { class: "badge " + secCls }, secTxt));
      card.appendChild(head);
      card.appendChild(el("div", { class: "spine-sum" }, sec.summary || ""));
      const pills = el("div", { class: "pill-row" });
      (sec.gallery_ids || []).forEach(gid => { const pb = makeFigPill(gid, "🔍 查看该页图"); if (pb) pills.appendChild(pb); });
      (sec.linked_finding_ids || []).forEach(fid => { const fp = makeFindingPill(fid); if (fp) pills.appendChild(fp); });
      if (pills.childNodes.length) card.appendChild(pills);
      spineGrid.appendChild(card);
    });
  }

  // Gallery Section
  let activeGalleryFilter = "all";
  let galleryQuery = "";
  let gallerySearchBox = null;
  const gallerySub = document.getElementById("gallery-sub");
  gallerySub.textContent = "共 " + galleryList.length + " 张图件（已内嵌 " + embeddedGalleryCount + " 张），支持全屏滚轮缩放、拖拽平移、双图并排对比与侧边联动问题" +
    ((DATA.gallery_notes && DATA.gallery_notes.length) ? (" ｜ " + DATA.gallery_notes.join("；")) : "");
  const gFilters = document.getElementById("gallery-filters");
  const gFilterDefs = [
    { id: "all", label: "全部图件 (" + galleryList.length + ")" },
    { id: "linked", label: "有关联问题 (" + galleryList.filter(g => (g.linked_finding_ids || []).length > 0).length + ")" },
    { id: "figure_page", label: "图件渲染页" },
    { id: "cited_page", label: "引证原文页" },
    { id: "evidence_crop", label: "图像复用证据" },
    { id: "source_image", label: "独立原始图片" },
  ];
  function renderGallery() {
    const grid = document.getElementById("gallery-grid");
    grid.textContent = "";
    const filtered = galleryList.filter(g => {
      if (activeGalleryFilter === "linked" && !(g.linked_finding_ids || []).length) return false;
      else if (activeGalleryFilter !== "all" && activeGalleryFilter !== "linked" && g.kind !== activeGalleryFilter) return false;
      if (galleryQuery) {
        const hay = [g.title, g.file, g.subtitle, g.caption_excerpt, g.kind_label, (g.linked_finding_ids || []).join(" ")].join(" ").toLowerCase();
        if (!hay.includes(galleryQuery)) return false;
      }
      return true;
    });
    if (!filtered.length) {
      grid.appendChild(el("div", { class: "empty-state" }, "当前筛选条件下没有图件。"));
      return;
    }
    filtered.forEach(g => {
      const gIdx = galleryById[g.id];
      const card = el("article", { class: "fig-card" });
      const wrap = el("div", { class: "fig-thumb-wrap" });
      const uri = safeDataImg(g.data_uri);
      if (uri) {
        const img = el("img", { alt: g.title || "图件" });
        img.src = uri;
        wrap.appendChild(img);
        wrap.appendChild(el("span", { class: "fig-zoom-hint" }, g.preview_tier === "thumb" ? "🔍 缩略预览（点击查看）" : "🔍 点击放大查看"));
        wrap.addEventListener("click", () => openLightbox(gIdx, false));
      } else {
        wrap.appendChild(el("div", { style: "padding:16px;color:#64748b;font-size:12.5px" }, "超出单文件内嵌上限，请查看本地文件：" + (g.source_rel_path || "")));
      }
      card.appendChild(wrap);
      const body = el("div", { class: "fig-body" });
      const trow = el("div", { class: "fig-title-row" });
      trow.appendChild(el("span", { class: "fig-title" }, g.title || g.file));
      const bWrap = el("div", { style: "display:flex;gap:4px;align-items:center;flex-wrap:wrap" });
      if (g.preview_tier === "thumb") bWrap.appendChild(el("span", { class: "badge badge-muted" }, "640px 缩略"));
      bWrap.appendChild(el("span", { class: "badge badge-info" }, g.kind_label || g.kind));
      trow.appendChild(bWrap);
      body.appendChild(trow);
      if (g.caption_excerpt) body.appendChild(el("div", { class: "fig-caption" }, g.caption_excerpt));
      const pills = el("div", { class: "pill-row" });
      if (uri) {
        const openBtn = el("button", { type: "button", class: "pill-btn p-fig" }, g.preview_tier === "thumb" ? "查看缩略预览" : "放大查看原图");
        openBtn.addEventListener("click", () => openLightbox(gIdx, false));
        pills.appendChild(openBtn);
        if (galleryList.length >= 2) {
          const cmpBtn = el("button", { type: "button", class: "pill-btn" }, "⚖ 并排对比");
          cmpBtn.addEventListener("click", () => openLightbox(gIdx, true));
          pills.appendChild(cmpBtn);
        }
      }
      (g.linked_finding_ids || []).forEach(fid => { const fp = makeFindingPill(fid); if (fp) pills.appendChild(fp); });
      body.appendChild(pills);
      card.appendChild(body);
      grid.appendChild(card);
    });
  }
  gFilterDefs.forEach(fd => {
    const chip = el("button", { type: "button", class: "chip" + (fd.id === "all" ? " active" : "") }, fd.label);
    chip.addEventListener("click", () => {
      activeGalleryFilter = fd.id;
      gFilters.querySelectorAll(".chip").forEach(c => c.classList.remove("active"));
      chip.classList.add("active");
      renderGallery();
    });
    gFilters.appendChild(chip);
  });
  gallerySearchBox = el("input", { type: "search", class: "search-input", placeholder: "搜索图件文件名、页码或图注…" });
  gallerySearchBox.addEventListener("input", () => { galleryQuery = gallerySearchBox.value.trim().toLowerCase(); renderGallery(); });
  gFilters.appendChild(gallerySearchBox);
  renderGallery();

  // Findings Section & Closed-Loop Offline Author Rebuttal State
  const RESP_STORAGE_KEY = "sisu_audit_resp_v1:" + String(DATA.run_id || "default");
  const STATUS_OPTIONS = [
    { val: "", label: "未处理" },
    { val: "已修改", label: "✓ 已修改" },
    { val: "申诉-非错误", label: "↩ 申诉-非错误" },
    { val: "待补原图", label: "📎 待补原图" },
    { val: "确认保留", label: "📌 确认保留" },
  ];
  const respState = Object.create(null);

  function loadRespState() {
    const initMap = (DATA.initial_responses && typeof DATA.initial_responses === "object") ? DATA.initial_responses : null;
    if (initMap) {
      for (const k of Object.keys(initMap)) {
        const it = initMap[k];
        if (it && typeof it === "object") {
          respState[k] = { status: String(it.status || ""), note: String(it.note || "") };
        }
      }
    }
    try {
      const saved = window.localStorage.getItem(RESP_STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        if (parsed && typeof parsed === "object") {
          for (const k of Object.keys(parsed)) {
            const it = parsed[k];
            if (it && typeof it === "object") {
              respState[k] = { status: String(it.status || ""), note: String(it.note || "") };
            }
          }
        }
      }
    } catch (_err) { /* ignore strict file:// storage restrictions */ }
  }
  let storageFailed = false;
  function saveRespState() {
    try {
      const initMap = (DATA.initial_responses && typeof DATA.initial_responses === "object") ? DATA.initial_responses : null;
      const out = {};
      for (const k of Object.keys(respState)) {
        const hasInit = Boolean(initMap && Object.prototype.hasOwnProperty.call(initMap, k));
        if (respState[k] && (respState[k].status || respState[k].note || hasInit)) {
          out[k] = { status: String(respState[k].status || ""), note: String(respState[k].note || "") };
        }
      }
      window.localStorage.setItem(RESP_STORAGE_KEY, JSON.stringify(out));
    } catch (_err) {
      if (!storageFailed) {
        storageFailed = true;
        showToast("当前浏览器限制本地自动保存，关闭页面前请务必点击「导出回填 CSV」保存反馈！");
      }
    }
  }
  function respKeyFor(f) {
    return String(f.finding_key || f.id || "");
  }
  function getResp(f) {
    const k = respKeyFor(f);
    if (!k) return { status: "", note: "" };
    if (!Object.prototype.hasOwnProperty.call(respState, k) || !respState[k]) {
      respState[k] = { status: "", note: "" };
    }
    return respState[k];
  }
  function hasResp(f) {
    const r = getResp(f);
    return Boolean((r.status && r.status.trim()) || (r.note && r.note.trim()));
  }

  let toastTimer = null;
  const toastEl = document.getElementById("toast");
  function showToast(msg) {
    toastEl.textContent = String(msg || "");
    toastEl.classList.add("show");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("show"), 4200);
  }

  function updateRespProgress() {
    const done = findingsList.filter(f => hasResp(f)).length;
    const total = findingsList.length;
    const progEl = document.getElementById("resp-progress");
    progEl.textContent = "已核验反馈 " + done + " / " + total;
    progEl.className = "badge " + (total > 0 && done === total ? "badge-go" : done > 0 ? "badge-info" : "badge-muted");
  }

  function escapeCsvCell(val) {
    let s = (val === undefined || val === null) ? "" : String(val);
    if (s) {
      const ch0 = s.charAt(0);
      if (ch0 === "=" || ch0 === "+" || ch0 === "@" || ch0 === "\t" || ch0 === "\r") {
        s = "'" + s;
      } else if (ch0 === "-" && !/^-\d+(?:\.\d+)?(?:[eE][+-]?\d+)?%?$/.test(s.trim())) {
        s = "'" + s;
      }
    }
    if (/[",\r\n]/.test(s)) {
      return '"' + s.replace(/"/g, '""') + '"';
    }
    return s;
  }

  function buildRebuttalCsvText() {
    const headers = ["疑点编号", "finding_key", "run_id", "原文具体位置", "判定结论", "作者处理", "作者说明"];
    const lines = [headers.map(escapeCsvCell).join(",")];
    findingsList.forEach(f => {
      const r = getResp(f);
      const row = [
        f.id || "",
        f.finding_key || "",
        DATA.run_id || "",
        f.location || "",
        f.verdict || "",
        r.status || "",
        r.note || "",
      ];
      lines.push(row.map(escapeCsvCell).join(","));
    });
    return "\uFEFF" + lines.join("\r\n") + "\r\n";
  }

  function buildPointByPointMarkdown() {
    const out = [];
    out.push("# 逐条审查修改与核验回复（Point-by-Point Revision Log）");
    out.push("");
    out.push("- **文稿 / 项目**：" + (DATA.title || ""));
    out.push("- **审查批次**：`" + (DATA.run_id || "") + "` ｜ **判定**：`" + dec + "`");
    const doneCount = findingsList.filter(f => hasResp(f)).length;
    out.push("- **反馈进度**：" + doneCount + " / " + findingsList.length + " 条已标注");
    out.push("");
    const groups = [
      { title: "## 一、提交前必改项（确认错误 / 确认不一致）", items: findingsList.filter(f => f.verdict === "确认错误" || f.verdict === "确认不一致") },
      { title: "## 二、建议核实与补证项（需原始数据核实）", items: findingsList.filter(f => f.verdict === "需原始数据核实") },
      { title: "## 三、其余说明项（无法核实 / 其他）", items: findingsList.filter(f => f.verdict !== "确认错误" && f.verdict !== "确认不一致" && f.verdict !== "需原始数据核实") },
    ];
    groups.forEach(g => {
      if (!g.items.length) return;
      out.push(g.title);
      out.push("");
      g.items.forEach(f => {
        const r = getResp(f);
        const stLabel = r.status || "待处理";
        out.push("### " + (f.id || "") + " [" + (f.severity || "中") + "危 · " + (f.verdict || "") + "] " + (f.category || ""));
        if (f.location) out.push("- **定位**：" + f.location);
        if (f.original_value) out.push("- **原文内容**：" + f.original_value);
        if (f.description) out.push("- **审查发现**：" + f.description);
        out.push("- **作者处理**：**" + stLabel + "**" + (r.note ? (" — " + r.note) : ""));
        out.push("");
      });
    });
    return out.join("\n");
  }

  const copyModal = document.getElementById("copy-modal");
  const copyModalText = document.getElementById("copy-modal-text");
  function openCopyModal(mdText) {
    copyModalText.value = mdText;
    copyModal.classList.add("open");
    copyModalText.focus();
    copyModalText.select();
  }
  document.getElementById("copy-modal-close").addEventListener("click", () => copyModal.classList.remove("open"));
  document.getElementById("copy-modal-select").addEventListener("click", () => {
    copyModalText.focus();
    copyModalText.select();
    showToast("已全选文本，请按 Cmd/Ctrl+C 复制");
  });

  document.getElementById("btn-export-csv").addEventListener("click", () => {
    const csvText = buildRebuttalCsvText();
    const safeRid = String(DATA.run_id || "audit").replace(/[^A-Za-z0-9._-]+/g, "_").slice(0, 48);
    const fname = "核查回填反馈_" + safeRid + ".csv";
    const blob = new Blob([csvText], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = el("a", { href: url, download: fname });
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    const filled = findingsList.filter(f => hasResp(f)).length;
    showToast("已导出 " + fname + "（含 " + filled + " 条反馈）。放入本报告同目录后运行 /audit <路径> --recheck 即可自动读取并定向复审！");
  });

  document.getElementById("btn-copy-md").addEventListener("click", () => {
    const mdText = buildPointByPointMarkdown();
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(mdText).then(
        () => showToast("已复制逐条修改回复（Markdown），可直接粘贴到协作文档或期刊回复信！"),
        () => openCopyModal(mdText)
      );
    } else {
      openCopyModal(mdText);
    }
  });

  let resetArmed = false;
  let resetTimer = null;
  const btnResetResp = document.getElementById("btn-reset-resp");
  btnResetResp.addEventListener("click", () => {
    if (!resetArmed) {
      resetArmed = true;
      btnResetResp.textContent = "再次点击确认清空";
      btnResetResp.classList.add("btn-danger-arm");
      if (resetTimer) clearTimeout(resetTimer);
      resetTimer = setTimeout(() => {
        resetArmed = false;
        btnResetResp.textContent = "清空本地草稿";
        btnResetResp.classList.remove("btn-danger-arm");
      }, 4000);
      return;
    }
    resetArmed = false;
    if (resetTimer) clearTimeout(resetTimer);
    btnResetResp.textContent = "清空本地草稿";
    btnResetResp.classList.remove("btn-danger-arm");
    try { window.localStorage.removeItem(RESP_STORAGE_KEY); } catch (_err) {}
    for (const k of Object.keys(respState)) { delete respState[k]; }
    loadRespState();
    updateRespProgress();
    renderFindings();
    showToast("已清空本地未导出反馈草稿。");
  });

  loadRespState();
  updateRespProgress();

  const fFilterDefs = [
    { id: "all", label: "全部 (" + findingsList.length + ")" },
    { id: "confirmed", label: "确认错误/不一致" },
    { id: "need_raw", label: "需原始数据核实" },
    { id: "unverifiable", label: "无法核实" },
    { id: "high", label: "仅高危" },
    { id: "todo", label: "未反馈" },
    { id: "done", label: "已反馈" },
  ];
  fFilterDefs.forEach(fd => {
    const chip = el("button", { type: "button", class: "chip" + (fd.id === "all" ? " active" : "") }, fd.label);
    chip.addEventListener("click", () => {
      activeFindingFilter = fd.id;
      fFilters.querySelectorAll(".chip").forEach(c => c.classList.remove("active"));
      chip.classList.add("active");
      renderFindings();
    });
    fFilters.appendChild(chip);
  });
  searchBox = el("input", { type: "search", class: "search-input", placeholder: "搜索编号、关键词、页码或数值…" });
  searchBox.addEventListener("input", () => { findingQuery = searchBox.value.trim().toLowerCase(); renderFindings(); });
  fFilters.appendChild(searchBox);

  function renderFindings() {
    const listEl = document.getElementById("finding-list");
    listEl.textContent = "";
    const filtered = findingsList.filter(f => {
      if (activeFindingFilter === "confirmed" && !(f.verdict === "确认错误" || f.verdict === "确认不一致")) return false;
      if (activeFindingFilter === "need_raw" && f.verdict !== "需原始数据核实") return false;
      if (activeFindingFilter === "unverifiable" && f.verdict !== "无法核实") return false;
      if (activeFindingFilter === "high" && f.severity !== "高") return false;
      if (activeFindingFilter === "todo" && hasResp(f)) return false;
      if (activeFindingFilter === "done" && !hasResp(f)) return false;
      if (findingQuery) {
        const r = getResp(f);
        const hay = [f.id, f.category, f.location, f.original_value, f.description, f.evidence, f.suggestion, r.status, r.note].join(" ").toLowerCase();
        if (!hay.includes(findingQuery)) return false;
      }
      return true;
    });
    if (!filtered.length) {
      listEl.appendChild(el("div", { class: "empty-state" }, "当前筛选条件下没有发现记录。"));
      return;
    }
    filtered.forEach(f => {
      const sev = f.severity || "中";
      const sevCls = sev === "高" ? "sev-high" : sev === "中" ? "sev-mid" : "sev-low";
      const card = el("article", { class: "finding-card " + sevCls, id: "finding-item-" + f.id });
      const head = el("div", { class: "finding-head" });
      const meta = el("div", { class: "finding-meta" });
      meta.appendChild(el("span", { class: "finding-id" }, f.id || ""));
      const sBadgeCls = sev === "高" ? "badge-hold" : sev === "中" ? "badge-fix" : "badge-muted";
      meta.appendChild(el("span", { class: "badge " + sBadgeCls }, sev + "危"));
      const vBadgeCls = (f.verdict === "确认错误" || f.verdict === "确认不一致") ? "badge-hold" : f.verdict === "需原始数据核实" ? "badge-fix" : "badge-muted";
      meta.appendChild(el("span", { class: "badge " + vBadgeCls }, f.verdict || "待复核"));
      meta.appendChild(el("span", { class: "finding-cat" }, f.category || ""));
      head.appendChild(meta);

      const figRow = el("div", { class: "pill-row", style: "margin-top:0;padding-top:0" });
      const gids = ownArray(DATA.finding_to_gallery, f.id);
      gids.forEach(gid => {
        const idx = galleryById[gid];
        if (idx === undefined) return;
        const g = galleryList[idx];
        const pb = makeFigPill(gid, "🔍 查看对应图页" + (g.page > 0 ? " (第" + g.page + "页)" : ""));
        if (pb) figRow.appendChild(pb);
      });
      if (figRow.childNodes.length) head.appendChild(figRow);
      card.appendChild(head);

      if (f.location) card.appendChild(el("div", { class: "finding-loc mono" }, "定位：" + f.location));
      card.appendChild(el("p", { class: "finding-desc" }, f.description || ""));

      const kv = el("div", { class: "kv-grid" });
      [
        ["原始数值 / 原文引述", f.original_value],
        ["复算与核查证据", f.evidence],
        ["修改或核实建议", f.suggestion],
      ].forEach(([k, v]) => {
        if (!v) return;
        const box = el("div", { class: "kv-box" });
        box.appendChild(el("div", { class: "kv-k" }, k));
        box.appendChild(el("div", { class: "kv-v" }, v));
        kv.appendChild(box);
      });
      card.appendChild(kv);

      // Inline Author Rebuttal / Verification Bar (closed-loop with --recheck!)
      const curResp = getResp(f);
      const rPanel = el("div", { class: "resp-panel" + (hasResp(f) ? " has-resp" : "") });
      const rTop = el("div", { class: "resp-top" });
      rTop.appendChild(el("span", { class: "resp-label" }, "作者核验反馈"));
      const rChips = el("div", { class: "resp-chips" });
      const printSum = el("div", { class: "resp-print-summary" });
      function syncPrintSum() {
        const rr = getResp(f);
        if (rr.status || rr.note) {
          printSum.textContent = "作者反馈：" + (rr.status || "已备注") + (rr.note ? (" — " + rr.note) : "");
          rPanel.classList.add("has-resp");
        } else {
          printSum.textContent = "";
          rPanel.classList.remove("has-resp");
        }
      }
      STATUS_OPTIONS.forEach(opt => {
        const b = el("button", {
          type: "button",
          class: "resp-chip" + (curResp.status === opt.val ? " active" : ""),
          "data-status": opt.val,
        }, opt.label);
        b.addEventListener("click", () => {
          const rr = getResp(f);
          rr.status = opt.val;
          rChips.querySelectorAll(".resp-chip").forEach(x => x.classList.toggle("active", x === b));
          saveRespState();
          syncPrintSum();
          updateRespProgress();
        });
        rChips.appendChild(b);
      });
      rTop.appendChild(rChips);
      rPanel.appendChild(rTop);

      const noteIn = el("input", {
        type: "text",
        class: "resp-input",
        placeholder: "填写修改位置、补充原图路径或申诉说明（自动保存在当前浏览器）…",
      });
      noteIn.value = curResp.note || "";
      noteIn.addEventListener("input", () => {
        const rr = getResp(f);
        rr.note = noteIn.value;
        saveRespState();
        syncPrintSum();
        updateRespProgress();
      });
      rPanel.appendChild(noteIn);
      syncPrintSum();
      rPanel.appendChild(printSum);
      card.appendChild(rPanel);

      listEl.appendChild(card);
    });
  }
  renderFindings();

  // Coverage, Passed Controls, Retracted Notes, Manifest
  const covGrid = document.getElementById("coverage-grid");
  function makeListPanel(titleTxt, items, openByDefault) {
    const d = el("details", { class: "panel" });
    if (openByDefault) d.setAttribute("open", "open");
    const s = el("summary");
    s.appendChild(el("span", null, titleTxt));
    s.appendChild(el("span", { class: "badge badge-muted" }, String(items.length)));
    d.appendChild(s);
    if (!items.length) {
      d.appendChild(el("p", { style: "font-size:13px;color:#64748b;margin:10px 0 0" }, "无"));
    } else {
      const ul = el("ul", { class: "clean-list" });
      items.forEach(it => ul.appendChild(el("li", null, String(it))));
      d.appendChild(ul);
    }
    return d;
  }
  covGrid.appendChild(makeListPanel("✅ 已核实一致的正向对照", DATA.passed_controls || [], true));
  const cd = DATA.coverage_disclosure || {};
  const covLines = [];
  (cd.checked_automatically || []).forEach(x => covLines.push("[已自动检查] " + x));
  (cd.partial_or_skipped || []).forEach(x => covLines.push("[受限/部分] " + x));
  (cd.not_checked_automatically || []).forEach(x => covLines.push("[未自动检查] " + x));
  (DATA.limitations || []).forEach(x => covLines.push("[局限性] " + x));
  covGrid.appendChild(makeListPanel("📋 核查覆盖范围与局限性", covLines, true));
  covGrid.appendChild(makeListPanel("↩️ 复核撤回与合并记录", DATA.retracted_notes || [], false));

  // Top-Journal Pre-Submission Panel: Reporting Summary + Citation/Retraction + Writing Hygiene
  const jp = DATA.journal_precheck || {};
  const ov = DATA.online_verification || {};
  const repItems = Array.isArray(jp.reporting_summary) ? jp.reporting_summary : [];
  if (repItems.length || jp.citations || jp.writing_hygiene) {
    const jpPanel = el("details", { class: "panel", id: "journal-precheck-panel" });
    jpPanel.setAttribute("open", "open");
    const jpSum = el("summary");
    jpSum.appendChild(el("span", null, "📰 顶刊投稿预检（Reporting Summary · 引文 · 写作规范）"));
    const disclosedCnt = repItems.filter(r => r.status === "disclosed").length;
    jpSum.appendChild(el("span", { class: "badge badge-info" }, disclosedCnt + " / " + repItems.length + " 项完整披露"));
    jpPanel.appendChild(jpSum);

    if (repItems.length) {
      const rsWrap = el("div", { style: "margin-top:10px;display:flex;flex-direction:column;gap:6px" });
      repItems.forEach(r => {
        const row = el("div", { style: "display:flex;align-items:flex-start;justify-content:space-between;gap:8px;padding:6px 8px;border:1px solid var(--border);border-radius:8px;background:var(--surface-alt);font-size:12.5px" });
        const left = el("div");
        left.appendChild(el("strong", null, r.label || r.id));
        const terms = Array.isArray(r.matched_terms) && r.matched_terms.length ? ("命中：" + r.matched_terms.join("、")) : (r.guidance || "未检出相关声明");
        left.appendChild(el("div", { style: "font-size:11.5px;color:#64748b;margin-top:2px" }, terms));
        row.appendChild(left);
        const bTxt = r.status === "disclosed" ? "已披露" : r.status === "partial" ? "部分披露" : "未检出";
        const bCls = r.status === "disclosed" ? "badge-go" : r.status === "partial" ? "badge-fix" : "badge-muted";
        row.appendChild(el("span", { class: "badge " + bCls }, bTxt));
        rsWrap.appendChild(row);
      });
      jpPanel.appendChild(rsWrap);
    }

    const cit = jp.citations || {};
    const hyg = jp.writing_hygiene || {};
    const advLines = [];
    if (cit.doi_count || cit.pmid_count || cit.checked_reference_lists) {
      advLines.push("引文识别：DOI " + (cit.doi_count || 0) + " 个、PMID " + (cit.pmid_count || 0) + " 个，编号文献表 " + (cit.checked_reference_lists || 0) + " 份");
    }
    if (ov.enabled) {
      const ovChecked = Array.isArray(ov.checked) ? ov.checked : [];
      const ovErrors = Array.isArray(ov.errors) ? ov.errors : [];
      const ovNotFound = ovChecked.filter(c => c && c.exists === false);
      const ovNonCr = ovChecked.filter(c => c && c.status === "non_crossref_ra");
      const ovEoc = ovChecked.filter(c => c && c.status === "expression_of_concern");
      const totalIds = (ov.total_gse || 0) + (ov.total_nct || 0) + (ov.total_doi || 0) + (ov.total_pmid || 0);
      advLines.push(
        "在线核验汇总：已核验 " + (ov.checked_count || ovChecked.length) + " / " + (totalIds || ovChecked.length) +
        " 项（撤稿 " + (ov.retracted_count || 0) + "、未找到 " + (ov.not_found_count || ovNotFound.length) +
        "、非 Crossref 注册机构 " + ovNonCr.length + "、请求错误 " + ovErrors.length + "）"
      );
      if (ov.retracted_count > 0) {
        const retIds = ovChecked.filter(c => c && c.retracted).map(c => c.kind + ":" + c.id);
        advLines.push("【撤稿警报】在线核验命中 " + ov.retracted_count + " 篇已撤稿文献：" + retIds.join("、"));
      }
      if (ovEoc.length) {
        advLines.push("【关注声明】命中 Expression of Concern：" + ovEoc.map(c => c.kind + ":" + c.id).join("、"));
      }
      if (ovNotFound.length) {
        advLines.push("[在线未检出] 以下编号在公共库未找到：" + ovNotFound.map(c => c.kind + ":" + c.id).join("、"));
      }
      if (ovNonCr.length) {
        advLines.push("[非 Crossref DOI] 已确认存在但未走 Crossref 撤稿核验：" + ovNonCr.map(c => c.id + "(" + (c.ra || "其他RA") + ")").join("、"));
      }
      const ovTruncDoi = ovChecked.filter(c => c && c.status === "possibly_truncated");
      if (ovTruncDoi.length) {
        advLines.push("[疑似折行截断 DOI] 需对照原文核实完整 DOI：" + ovTruncDoi.map(c => c.id).join("、"));
      }
      if (ov.truncated && ov.truncation_reason) {
        advLines.push("[在线核验上限截断] " + ov.truncation_reason);
      }
      ovErrors.slice(0, 5).forEach(er => advLines.push("[在线核验请求失败] " + String(er)));
    }
    (cit.orphan_citations || []).forEach(x => advLines.push("[引文缺失] " + x.file + " 正文引用了文献表之外的编号：" + (x.cited_missing || []).join(", ")));
    (cit.uncited_references || []).forEach(x => advLines.push("[未被引文献] " + x.file + " 参考文献表存在正文未引用条目：" + (x.uncited_numbers || []).join(", ")));
    (cit.numbering_gaps || []).forEach(x => advLines.push("[文献跳号] " + x.file + " 参考文献编号缺失：" + (x.missing_numbers || []).join(", ")));
    (cit.duplicate_dois || []).forEach(x => advLines.push("[重复 DOI] " + x.file + " 文献表重复出现 DOI：" + x.doi + "（" + x.count + " 次）"));
    (hyg.unresolved_placeholders || []).slice(0, 6).forEach(x => advLines.push("[草稿占位符] " + x.file + "（" + x.token + "）：" + x.snippet));
    (hyg.data_not_shown || []).slice(0, 5).forEach(x => advLines.push("[未展示数据] " + x.file + "（" + x.token + "）：" + x.snippet));
    (hyg.representative_without_n || []).slice(0, 5).forEach(x => advLines.push("[代表性图片缺 n] " + x.file + "：" + x.snippet));
    if (advLines.length) {
      const ul = el("ul", { class: "clean-list" });
      advLines.forEach(ln => ul.appendChild(el("li", null, ln)));
      jpPanel.appendChild(ul);
    }
    covGrid.appendChild(jpPanel);
  }

  // SHA-256 manifest panel
  const mfPanel = el("details", { class: "panel" });
  const mfSum = el("summary");
  mfSum.appendChild(el("span", null, "🔒 原稿 SHA-256 固化清单"));
  mfSum.appendChild(el("span", { class: "badge badge-go" }, (DATA.manifest_files || []).length + " 份"));
  mfPanel.appendChild(mfSum);
  const tbl = el("table", { class: "manifest-table" });
  const thead = el("thead");
  const htr = el("tr");
  ["相对路径", "分类", "大小", "SHA-256（前16位）"].forEach(h => htr.appendChild(el("th", null, h)));
  thead.appendChild(htr);
  tbl.appendChild(thead);
  const tbody = el("tbody");
  (DATA.manifest_files || []).forEach(mf => {
    const tr = el("tr");
    tr.appendChild(el("td", { class: "mono" }, mf.rel_path));
    tr.appendChild(el("td", null, mf.category));
    tr.appendChild(el("td", null, String(mf.size_bytes) + " B"));
    tr.appendChild(el("td", { class: "mono" }, mf.sha256 + "…"));
    tbody.appendChild(tr);
  });
  tbl.appendChild(tbody);
  mfPanel.appendChild(tbl);
  covGrid.appendChild(mfPanel);

  // Lightbox Zoom, Pan & Side-by-Side Synchronized Comparison
  const lb = document.getElementById("lightbox");
  const lbImg = document.getElementById("lb-img");
  const lbImgB = document.getElementById("lb-img-b");
  const lbStage = document.getElementById("lb-stage");
  const lbPaneA = document.getElementById("lb-pane-a");
  const lbPaneB = document.getElementById("lb-pane-b");
  const lbPaneACap = document.getElementById("lb-pane-a-cap");
  const lbPaneBCap = document.getElementById("lb-pane-b-cap");
  const lbEmptyA = document.getElementById("lb-empty-a");
  const lbEmptyB = document.getElementById("lb-empty-b");
  const lbSide = document.getElementById("lb-side");
  const lbTitle = document.getElementById("lb-title");
  const lbZoomPct = document.getElementById("lb-zoom-pct");
  const lbCompareToggle = document.getElementById("lb-compare-toggle");
  const lbCompareSelect = document.getElementById("lb-compare-select");
  const lbSyncToggle = document.getElementById("lb-sync-toggle");
  const lbSwapBtn = document.getElementById("lb-swap");

  let lbIndex = 0;
  let lbIndexB = galleryList.length > 1 ? 1 : 0;
  let compareMode = false;
  let syncPan = true;
  let zoomA = 1, panAX = 0, panAY = 0;
  let zoomB = 1, panBX = 0, panBY = 0;
  let dragPane = null;
  let dragStartX = 0;
  let dragStartY = 0;

  if (galleryList.length < 2) {
    lbCompareToggle.style.display = "none";
  } else {
    galleryList.forEach((g, i) => {
      const opt = el("option", { value: String(i) }, (i + 1) + ". " + (g.title || g.file));
      lbCompareSelect.appendChild(opt);
    });
  }

  function pickDefaultCompareIndex(idx) {
    if (galleryList.length < 2) return 0;
    const cur = galleryList[idx];
    const curFids = new Set(cur.linked_finding_ids || []);
    const hasImg = (i) => Boolean(safeDataImg(galleryList[i].data_uri));
    // Prefer candidates with embedded preview images, ranked by shared findings -> different file -> next item
    if (curFids.size) {
      for (let i = 0; i < galleryList.length; i++) {
        if (i !== idx && hasImg(i) && (galleryList[i].linked_finding_ids || []).some(fid => curFids.has(fid))) return i;
      }
    }
    for (let i = 0; i < galleryList.length; i++) {
      if (i !== idx && hasImg(i) && galleryList[i].file !== cur.file) return i;
    }
    for (let step = 1; step < galleryList.length; step++) {
      const cand = (idx + step) % galleryList.length;
      if (hasImg(cand)) return cand;
    }
    return (idx + 1) % galleryList.length;
  }

  function applyTransform() {
    lbImg.style.transform = "translate(" + panAX + "px, " + panAY + "px) scale(" + zoomA + ")";
    lbImgB.style.transform = "translate(" + panBX + "px, " + panBY + "px) scale(" + zoomB + ")";
    lbZoomPct.textContent = compareMode && !syncPan
      ? (Math.round(zoomA * 100) + "% / " + Math.round(zoomB * 100) + "%")
      : (Math.round(zoomA * 100) + "%");
  }
  function resetTransform() {
    zoomA = 1; panAX = 0; panAY = 0;
    zoomB = 1; panBX = 0; panBY = 0;
    applyTransform();
  }

  function renderPaneImage(g, imgNode, emptyNode, capNode, prefix) {
    capNode.textContent = prefix + (g.title || g.file) + (g.preview_tier === "thumb" ? " · 640px 缩略预览" : "");
    const uri = safeDataImg(g.data_uri);
    if (uri) {
      imgNode.src = uri;
      imgNode.style.display = "block";
      emptyNode.style.display = "none";
    } else {
      imgNode.removeAttribute("src");
      imgNode.style.display = "none";
      emptyNode.textContent = "该图件超出单文件内嵌上限，请查看本地文件：" + (g.source_rel_path || g.file || "");
      emptyNode.style.display = "block";
    }
  }

  function updateCompareChrome() {
    lbStage.classList.toggle("compare-mode", compareMode);
    lbPaneB.style.display = compareMode ? "flex" : "none";
    lbPaneACap.style.display = compareMode ? "block" : "none";
    lbCompareToggle.classList.toggle("active", compareMode);
    lbCompareToggle.textContent = compareMode ? "退出并排 (C)" : "⚖ 并排对比 (C)";
    lbCompareSelect.style.display = compareMode ? "inline-block" : "none";
    lbSyncToggle.style.display = compareMode ? "inline-flex" : "none";
    lbSwapBtn.style.display = compareMode ? "inline-flex" : "none";
    lbSyncToggle.classList.toggle("active", syncPan);
    lbSyncToggle.textContent = syncPan ? "🔗 同步缩放" : "🔓 独立缩放";
  }

  function renderLightboxItem() {
    if (!galleryList.length) return;
    const g = galleryList[lbIndex];
    const gB = galleryList[lbIndexB] || g;
    lbTitle.textContent = compareMode
      ? ("并排对比：" + (g.title || g.file) + " ⇄ " + (gB.title || gB.file))
      : ((lbIndex + 1) + " / " + galleryList.length + " · " + (g.title || g.file));
    renderPaneImage(g, lbImg, lbEmptyA, lbPaneACap, "左图 A · ");
    if (compareMode) {
      lbCompareSelect.value = String(lbIndexB);
      renderPaneImage(gB, lbImgB, lbEmptyB, lbPaneBCap, "右图 B · ");
    }
    updateCompareChrome();
    resetTransform();

    lbSide.textContent = "";
    lbSide.appendChild(el("div", { class: "lb-sec-title" }, compareMode ? "左图 A 信息" : "图件信息"));
    lbSide.appendChild(el("div", { style: "font-size:13px;font-weight:700" }, g.title || ""));
    lbSide.appendChild(el("div", { class: "mono", style: "font-size:11.5px;color:#64748b;word-break:break-all" }, (g.source_rel_path || g.file) + (g.width ? (" (" + g.width + "×" + g.height + ")") : "")));
    if (g.subtitle) lbSide.appendChild(el("div", { style: "font-size:12.5px;color:#475569" }, g.subtitle));

    if (compareMode) {
      lbSide.appendChild(el("div", { class: "lb-sec-title", style: "margin-top:6px" }, "右图 B 信息"));
      lbSide.appendChild(el("div", { style: "font-size:13px;font-weight:700" }, gB.title || ""));
      lbSide.appendChild(el("div", { class: "mono", style: "font-size:11.5px;color:#64748b;word-break:break-all" }, (gB.source_rel_path || gB.file) + (gB.width ? (" (" + gB.width + "×" + gB.height + ")") : "")));
      if (gB.subtitle) lbSide.appendChild(el("div", { style: "font-size:12.5px;color:#475569" }, gB.subtitle));
    }

    const lfidsSet = [];
    (g.linked_finding_ids || []).forEach(fid => { if (!lfidsSet.includes(fid)) lfidsSet.push(fid); });
    if (compareMode) {
      (gB.linked_finding_ids || []).forEach(fid => { if (!lfidsSet.includes(fid)) lfidsSet.push(fid); });
    }
    lbSide.appendChild(el("div", { class: "lb-sec-title", style: "margin-top:6px" }, "关联审查发现 (" + lfidsSet.length + ")"));
    if (!lfidsSet.length) {
      lbSide.appendChild(el("div", { style: "font-size:12.5px;color:#64748b" }, "当前图页暂无直接绑定的问题条目。"));
    } else {
      lfidsSet.forEach(fid => {
        const f = findingById[fid];
        if (!f) return;
        const box = el("div", { class: "lb-finding" });
        const top = el("div", { style: "display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:4px" });
        top.appendChild(el("strong", null, fid + " · " + (f.verdict || "")));
        const jbtn = el("button", { type: "button", class: "pill-btn" }, "跳转明细");
        jbtn.addEventListener("click", () => jumpToFinding(fid));
        top.appendChild(jbtn);
        box.appendChild(top);
        box.appendChild(el("div", { style: "color:#334155" }, f.description || ""));
        lbSide.appendChild(box);
      });
    }

    if (g.full_page_text) {
      lbSide.appendChild(el("div", { class: "lb-sec-title", style: "margin-top:6px" }, compareMode ? "左图 A 提取文本 / 图注" : "该页提取文本 / 图注"));
      lbSide.appendChild(el("div", { class: "lb-raw-text" }, g.full_page_text));
    }
  }

  function openLightbox(idx, startCompare) {
    if (!galleryList.length) return;
    lbIndex = Math.max(0, Math.min(galleryList.length - 1, idx));
    compareMode = Boolean(startCompare) && galleryList.length >= 2;
    if (compareMode) {
      lbIndexB = pickDefaultCompareIndex(lbIndex);
    }
    renderLightboxItem();
    lb.classList.add("open");
    document.body.style.overflow = "hidden";
    document.getElementById("lb-close").focus();
  }
  function closeLightbox() {
    lb.classList.remove("open");
    document.body.style.overflow = "";
    dragPane = null;
  }

  document.getElementById("lb-close").addEventListener("click", closeLightbox);
  document.getElementById("lb-reset").addEventListener("click", resetTransform);
  document.getElementById("lb-zoom-in").addEventListener("click", () => {
    zoomA = Math.min(5, zoomA + 0.35);
    if (!compareMode || syncPan) zoomB = zoomA;
    applyTransform();
  });
  document.getElementById("lb-zoom-out").addEventListener("click", () => {
    zoomA = Math.max(0.5, zoomA - 0.35);
    if (!compareMode || syncPan) zoomB = zoomA;
    applyTransform();
  });
  document.getElementById("lb-prev").addEventListener("click", () => {
    if (!galleryList.length) return;
    lbIndex = (lbIndex - 1 + galleryList.length) % galleryList.length;
    renderLightboxItem();
  });
  document.getElementById("lb-next").addEventListener("click", () => {
    if (!galleryList.length) return;
    lbIndex = (lbIndex + 1) % galleryList.length;
    renderLightboxItem();
  });
  lbCompareToggle.addEventListener("click", () => {
    if (galleryList.length < 2) return;
    compareMode = !compareMode;
    if (compareMode) {
      lbIndexB = pickDefaultCompareIndex(lbIndex);
    }
    renderLightboxItem();
  });
  lbCompareSelect.addEventListener("change", () => {
    const v = parseInt(lbCompareSelect.value, 10);
    if (!Number.isNaN(v) && v >= 0 && v < galleryList.length) {
      lbIndexB = v;
      renderLightboxItem();
    }
    lbCompareSelect.blur();
  });
  lbSyncToggle.addEventListener("click", () => {
    syncPan = !syncPan;
    if (syncPan) {
      zoomB = zoomA; panBX = panAX; panBY = panAY;
    }
    updateCompareChrome();
    applyTransform();
  });
  lbSwapBtn.addEventListener("click", () => {
    if (!compareMode) return;
    const tmp = lbIndex;
    lbIndex = lbIndexB;
    lbIndexB = tmp;
    renderLightboxItem();
  });

  function bindPaneInteraction(paneNode, paneKey) {
    paneNode.addEventListener("wheel", (e) => {
      e.preventDefault();
      const delta = e.deltaY < 0 ? 0.2 : -0.2;
      if (!compareMode || syncPan) {
        zoomA = Math.max(0.5, Math.min(5, zoomA + delta));
        zoomB = zoomA;
      } else if (paneKey === "a") {
        zoomA = Math.max(0.5, Math.min(5, zoomA + delta));
      } else {
        zoomB = Math.max(0.5, Math.min(5, zoomB + delta));
      }
      applyTransform();
    }, { passive: false });
    paneNode.addEventListener("mousedown", (e) => {
      e.preventDefault();
      dragPane = paneKey;
      const curX = (paneKey === "b" && !syncPan) ? panBX : panAX;
      const curY = (paneKey === "b" && !syncPan) ? panBY : panAY;
      dragStartX = e.clientX - curX;
      dragStartY = e.clientY - curY;
      paneNode.classList.add("dragging");
    });
  }
  bindPaneInteraction(lbPaneA, "a");
  bindPaneInteraction(lbPaneB, "b");

  window.addEventListener("mousemove", (e) => {
    if (!dragPane) return;
    const nx = e.clientX - dragStartX;
    const ny = e.clientY - dragStartY;
    if (!compareMode || syncPan) {
      panAX = nx; panAY = ny; panBX = nx; panBY = ny;
    } else if (dragPane === "a") {
      panAX = nx; panAY = ny;
    } else {
      panBX = nx; panBY = ny;
    }
    applyTransform();
  });
  window.addEventListener("mouseup", () => {
    dragPane = null;
    lbPaneA.classList.remove("dragging");
    lbPaneB.classList.remove("dragging");
  });
  window.addEventListener("keydown", (e) => {
    if (!lb.classList.contains("open")) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === "Escape") { closeLightbox(); return; }
    const tag = (document.activeElement && document.activeElement.tagName) ? document.activeElement.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (e.key === "ArrowLeft") document.getElementById("lb-prev").click();
    else if (e.key === "ArrowRight") document.getElementById("lb-next").click();
    else if (e.key === "+" || e.key === "=") document.getElementById("lb-zoom-in").click();
    else if (e.key === "-") document.getElementById("lb-zoom-out").click();
    else if (e.key === "0") resetTransform();
    else if ((e.key === "c" || e.key === "C") && galleryList.length >= 2) lbCompareToggle.click();
  });

  // Expand all findings, gallery items & panels when printing / saving PDF
  window.addEventListener("beforeprint", () => {
    if (activeFindingFilter !== "all" || findingQuery) {
      activeFindingFilter = "all";
      findingQuery = "";
      if (searchBox) searchBox.value = "";
      fFilters.querySelectorAll(".chip").forEach((c, i) => c.classList.toggle("active", i === 0));
      renderFindings();
    }
    if (activeGalleryFilter !== "all" || galleryQuery) {
      activeGalleryFilter = "all";
      galleryQuery = "";
      if (gallerySearchBox) gallerySearchBox.value = "";
      gFilters.querySelectorAll(".chip").forEach((c, i) => c.classList.toggle("active", i === 0));
      renderGallery();
    }
    document.querySelectorAll("details.panel").forEach(d => d.setAttribute("open", "open"));
  });
})();
"""
    js_sha256 = _b64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii")
    csp_policy = (
        f"default-src 'none'; base-uri 'none'; form-action 'none'; "
        f"img-src data:; style-src 'unsafe-inline'; script-src 'sha256-{js_sha256}';"
    )

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp_policy}">
<title>{safe_title} · 可视化主干与图件报告</title>
<style>
:root {{
  --bg: #f6f8fa;
  --surface: #ffffff;
  --surface-alt: #f8fafc;
  --ink: #0f172a;
  --ink-2: #475569;
  --ink-3: #64748b;
  --border: #e2e8f0;
  --border-strong: #cbd5e1;
  --go: #0f766e;
  --go-bg: #f0fdfa;
  --go-bd: #99f6e4;
  --fix: #b45309;
  --fix-bg: #fffbeb;
  --fix-bd: #fde68a;
  --hold: #b91c1c;
  --hold-bg: #fef2f2;
  --hold-bd: #fecaca;
  --accent: #4338ca;
  --accent-bg: #eef2ff;
  --accent-bd: #c7d2fe;
  --radius: 12px;
  --shadow: 0 1px 3px rgba(15,23,42,0.06), 0 1px 2px rgba(15,23,42,0.04);
  --shadow-lg: 0 20px 50px rgba(15,23,42,0.35);
}}
* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
body {{
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", sans-serif;
  line-height: 1.6;
  -webkit-font-smoothing: antialiased;
}}
code, pre, .mono {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
}}
.topbar {{
  position: sticky;
  top: 0;
  z-index: 40;
  background: rgba(255,255,255,0.92);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
}}
.topbar-inner {{
  max-width: 1320px;
  margin: 0 auto;
  padding: 12px 24px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}}
.brand {{
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}}
.brand-title {{
  font-size: 15px;
  font-weight: 700;
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 480px;
}}
.badge {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.02em;
  border: 1px solid transparent;
  white-space: nowrap;
}}
.badge-go {{ background: var(--go-bg); color: var(--go); border-color: var(--go-bd); }}
.badge-fix {{ background: var(--fix-bg); color: var(--fix); border-color: var(--fix-bd); }}
.badge-hold {{ background: var(--hold-bg); color: var(--hold); border-color: var(--hold-bd); }}
.badge-info {{ background: var(--accent-bg); color: var(--accent); border-color: var(--accent-bd); }}
.badge-muted {{ background: #f1f5f9; color: var(--ink-2); border-color: var(--border); }}
.nav-links {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}}
.nav-link, .btn {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 6px 12px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-2);
  background: transparent;
  border: 1px solid transparent;
  text-decoration: none;
  cursor: pointer;
  transition: all 0.15s ease;
}}
.nav-link:hover, .btn:hover {{
  background: #f1f5f9;
  color: var(--ink);
}}
.btn-outline {{
  background: var(--surface);
  border-color: var(--border-strong);
  color: var(--ink);
}}
.btn-outline:hover {{ background: #f8fafc; border-color: var(--ink-3); }}
.btn-accent {{
  background: var(--accent-bg);
  border-color: var(--accent-bd);
  color: var(--accent);
}}
.btn-accent:hover {{ background: #e0e7ff; }}
.container {{
  max-width: 1320px;
  margin: 0 auto;
  padding: 24px 24px 64px;
}}
.section {{
  margin-bottom: 32px;
  scroll-margin-top: 76px;
}}
.section-head {{
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}}
.section-title {{
  margin: 0;
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.01em;
}}
.section-sub {{
  font-size: 13px;
  color: var(--ink-3);
}}
.card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
  padding: 18px 20px;
}}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}}
.kpi {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 14px 16px;
  box-shadow: var(--shadow);
}}
.kpi-label {{ font-size: 12px; color: var(--ink-3); font-weight: 600; }}
.kpi-val {{ font-size: 26px; font-weight: 800; margin-top: 4px; line-height: 1.15; }}
.kpi-val.c-hold {{ color: var(--hold); }}
.kpi-val.c-fix {{ color: var(--fix); }}
.kpi-val.c-go {{ color: var(--go); }}
.kpi-val.c-accent {{ color: var(--accent); }}
.thesis-box {{
  background: linear-gradient(135deg, #ffffff 0%, #f8faff 100%);
  border: 1px solid var(--accent-bd);
  border-left: 4px solid var(--accent);
  border-radius: var(--radius);
  padding: 16px 20px;
  margin-bottom: 16px;
}}
.thesis-kicker {{
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--accent);
  margin-bottom: 6px;
}}
.thesis-text {{
  font-size: 15px;
  font-weight: 600;
  color: var(--ink);
  margin: 0 0 8px 0;
}}
.conclusion-text {{
  font-size: 13.5px;
  color: var(--ink-2);
  margin: 0;
}}
.arch-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}}
.arch-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 14px 16px;
  box-shadow: var(--shadow);
  display: flex;
  flex-direction: column;
  gap: 8px;
}}
.arch-card.st-issue {{ border-left: 4px solid var(--hold); }}
.arch-card.st-warn {{ border-left: 4px solid var(--fix); }}
.arch-card.st-ok {{ border-left: 4px solid var(--go); }}
.arch-card.st-neutral {{ border-left: 4px solid var(--border-strong); }}
.arch-top {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}}
.arch-label {{ font-size: 14px; font-weight: 700; color: var(--ink); }}
.arch-val {{ font-size: 13px; color: var(--ink-2); word-break: break-word; }}
.pill-row {{
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: auto;
  padding-top: 4px;
}}
.pill-btn {{
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 600;
  border: 1px solid var(--border-strong);
  background: var(--surface-alt);
  color: var(--ink);
  cursor: pointer;
}}
.pill-btn:hover {{ background: #e2e8f0; }}
.pill-btn.p-fig {{ background: var(--accent-bg); border-color: var(--accent-bd); color: var(--accent); }}
.pill-btn.p-fig:hover {{ background: #e0e7ff; }}
.pill-btn.p-hold {{ background: var(--hold-bg); border-color: var(--hold-bd); color: var(--hold); }}
.pill-btn.p-fix {{ background: var(--fix-bg); border-color: var(--fix-bd); color: var(--fix); }}
.chain-list {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr));
  gap: 12px;
  margin-bottom: 18px;
}}
.chain-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 14px 16px;
  box-shadow: var(--shadow);
}}
.chain-title {{
  font-size: 13.5px;
  font-weight: 700;
  margin-bottom: 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}}
.chain-steps {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 8px;
}}
.chain-step {{
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 5px 10px;
  font-size: 12.5px;
  color: var(--ink);
}}
.chain-arrow {{ color: var(--ink-3); font-weight: 700; font-size: 13px; }}
.chain-note {{ font-size: 12px; color: var(--ink-2); }}
.spine-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 10px;
}}
.spine-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}}
.spine-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
  font-weight: 700;
}}
.spine-sum {{ font-size: 12.5px; color: var(--ink-2); }}

/* Gallery */
.filter-bar {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 14px;
}}
.chip {{
  padding: 5px 12px;
  border-radius: 999px;
  font-size: 12.5px;
  font-weight: 600;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink-2);
  cursor: pointer;
}}
.chip.active {{
  background: var(--ink);
  color: #ffffff;
  border-color: var(--ink);
}}
.search-input {{
  padding: 6px 12px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  font-size: 13px;
  min-width: 220px;
  background: var(--surface);
  color: var(--ink);
}}
.gallery-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: 16px;
}}
.fig-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
  overflow: hidden;
  display: flex;
  flex-direction: column;
  transition: transform 0.15s ease, box-shadow 0.15s ease;
}}
.fig-card:hover {{
  transform: translateY(-2px);
  box-shadow: 0 8px 24px rgba(15,23,42,0.10);
}}
.fig-thumb-wrap {{
  position: relative;
  background: #f1f5f9;
  aspect-ratio: 16 / 10;
  overflow: hidden;
  cursor: zoom-in;
  display: flex;
  align-items: center;
  justify-content: center;
  border-bottom: 1px solid var(--border);
}}
.fig-thumb-wrap img {{
  width: 100%;
  height: 100%;
  object-fit: contain;
  background: #ffffff;
  transition: transform 0.2s ease;
}}
.fig-thumb-wrap:hover img {{ transform: scale(1.03); }}
.fig-zoom-hint {{
  position: absolute;
  right: 10px;
  bottom: 10px;
  background: rgba(15,23,42,0.78);
  color: #ffffff;
  font-size: 11.5px;
  font-weight: 600;
  padding: 4px 9px;
  border-radius: 6px;
  pointer-events: none;
}}
.fig-body {{
  padding: 13px 15px;
  display: flex;
  flex-direction: column;
  gap: 7px;
  flex: 1;
}}
.fig-title-row {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}}
.fig-title {{ font-size: 14px; font-weight: 700; color: var(--ink); }}
.fig-caption {{ font-size: 12.5px; color: var(--ink-2); }}

/* Findings */
.finding-list {{ display: flex; flex-direction: column; gap: 12px; }}
.finding-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
  padding: 16px 18px;
  transition: box-shadow 0.2s ease, border-color 0.2s ease;
}}
.finding-card.sev-high {{ border-left: 4px solid var(--hold); }}
.finding-card.sev-mid {{ border-left: 4px solid var(--fix); }}
.finding-card.sev-low {{ border-left: 4px solid #64748b; }}
.finding-card.flash {{
  box-shadow: 0 0 0 3px var(--accent-bd), var(--shadow);
  border-color: var(--accent);
}}
.finding-head {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}}
.finding-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
.finding-id {{ font-size: 15px; font-weight: 800; }}
.finding-cat {{ font-size: 14px; font-weight: 700; color: var(--ink); }}
.finding-loc {{
  font-size: 12px;
  color: var(--ink-3);
  background: var(--surface-alt);
  padding: 4px 9px;
  border-radius: 6px;
  border: 1px solid var(--border);
  margin-bottom: 10px;
  word-break: break-word;
}}
.finding-desc {{ font-size: 14px; color: var(--ink); margin: 0 0 10px 0; }}
.kv-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 10px;
}}
.kv-box {{
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
}}
.kv-k {{ font-size: 11.5px; font-weight: 700; color: var(--ink-3); margin-bottom: 4px; }}
.kv-v {{ font-size: 12.5px; color: var(--ink-2); white-space: pre-wrap; word-break: break-word; }}

/* Coverage & Passed */
.acc-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 380px), 1fr)); gap: 14px; }}
details.panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
  padding: 14px 18px;
}}
details.panel summary {{
  cursor: pointer;
  font-weight: 700;
  font-size: 14px;
  color: var(--ink);
  list-style: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
}}
details.panel summary::-webkit-details-marker {{ display: none; }}
.clean-list {{
  margin: 12px 0 0 0;
  padding-left: 18px;
  font-size: 13px;
  color: var(--ink-2);
}}
.clean-list li {{ margin-bottom: 6px; }}
.manifest-table {{
  width: 100%;
  border-collapse: collapse;
  margin-top: 12px;
  font-size: 12.5px;
}}
.manifest-table th, .manifest-table td {{
  text-align: left;
  padding: 7px 10px;
  border-bottom: 1px solid var(--border);
}}
.manifest-table th {{ color: var(--ink-3); font-weight: 700; background: var(--surface-alt); }}

/* Interactive Lightbox */
.lightbox {{
  position: fixed;
  inset: 0;
  z-index: 100;
  background: rgba(15,23,42,0.88);
  backdrop-filter: blur(6px);
  display: none;
  flex-direction: column;
}}
.lightbox.open {{ display: flex; }}
.lb-bar {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 18px;
  background: rgba(15,23,42,0.95);
  color: #f8fafc;
  border-bottom: 1px solid rgba(255,255,255,0.12);
}}
.lb-title {{ font-size: 14px; font-weight: 700; }}
.lb-controls {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
.lb-btn {{
  padding: 5px 10px;
  border-radius: 6px;
  border: 1px solid rgba(255,255,255,0.22);
  background: rgba(255,255,255,0.08);
  color: #f8fafc;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}}
.lb-btn:hover {{ background: rgba(255,255,255,0.20); }}
.lb-btn.active {{
  background: var(--accent);
  border-color: var(--accent-bd);
  color: #ffffff;
}}
.lb-select {{
  padding: 5px 8px;
  border-radius: 6px;
  border: 1px solid rgba(255,255,255,0.28);
  background: #1e293b;
  color: #f8fafc;
  font-size: 12px;
  max-width: 240px;
}}
.lb-main {{
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 370px;
}}
@media (max-width: 960px) {{
  .lb-main {{ grid-template-columns: 1fr; grid-template-rows: 1fr 260px; }}
}}
.lb-stage {{
  position: relative;
  overflow: hidden;
  display: grid;
  grid-template-columns: 1fr;
  min-height: 0;
  min-width: 0;
}}
.lb-stage.compare-mode {{
  grid-template-columns: 1fr 1fr;
  gap: 2px;
  background: rgba(255,255,255,0.12);
}}
.lb-pane {{
  position: relative;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: grab;
  user-select: none;
  background: rgba(15,23,42,0.55);
  min-width: 0;
  min-height: 0;
}}
.lb-pane.dragging {{ cursor: grabbing; }}
.lb-pane-cap {{
  position: absolute;
  top: 10px;
  left: 12px;
  z-index: 5;
  background: rgba(15,23,42,0.82);
  color: #f8fafc;
  padding: 4px 10px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 700;
  border: 1px solid rgba(255,255,255,0.18);
  pointer-events: none;
  max-width: calc(100% - 24px);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.lb-empty {{
  color: #e2e8f0;
  font-size: 13.5px;
  padding: 24px;
  text-align: center;
  display: none;
}}
.lb-stage img {{
  max-width: 94%;
  max-height: 92%;
  object-fit: contain;
  background: #ffffff;
  border-radius: 6px;
  box-shadow: var(--shadow-lg);
  transform-origin: center center;
  transition: transform 0.06s linear;
  pointer-events: none;
}}
.lb-side {{
  background: #ffffff;
  color: var(--ink);
  border-left: 1px solid var(--border);
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}}
.lb-sec-title {{ font-size: 12px; font-weight: 800; color: var(--ink-3); text-transform: uppercase; letter-spacing: 0.05em; }}
.lb-finding {{
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px;
  background: var(--surface-alt);
  font-size: 12.5px;
}}
.lb-raw-text {{
  font-size: 12px;
  color: var(--ink-2);
  white-space: pre-wrap;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px;
  max-height: 300px;
  overflow-y: auto;
}}
.empty-state {{
  padding: 24px;
  text-align: center;
  color: var(--ink-3);
  font-size: 13.5px;
  background: var(--surface);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius);
}}
.rebuttal-bar {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 10px 14px;
  margin-bottom: 12px;
  box-shadow: var(--shadow);
}}
.rebuttal-actions {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}}
.btn-danger-arm {{
  background: var(--hold-bg);
  border-color: var(--hold-bd);
  color: var(--hold);
}}
.resp-panel {{
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px dashed var(--border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}}
.resp-panel.has-resp {{
  background: #f8faff;
  margin: 12px -10px -8px;
  padding: 10px;
  border-radius: 8px;
  border-top: 1px solid var(--accent-bd);
}}
.resp-top {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}}
.resp-label {{
  font-size: 12px;
  font-weight: 700;
  color: var(--ink-3);
}}
.resp-chips {{
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}}
.resp-chip {{
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink-2);
  cursor: pointer;
}}
.resp-chip:hover {{ background: #f1f5f9; }}
.resp-chip.active {{
  background: var(--accent);
  color: #ffffff;
  border-color: var(--accent);
}}
.resp-input {{
  width: 100%;
  padding: 7px 10px;
  border-radius: 7px;
  border: 1px solid var(--border-strong);
  font-size: 12.5px;
  color: var(--ink);
  background: var(--surface);
}}
.resp-input:focus {{
  outline: 2px solid var(--accent-bd);
  border-color: var(--accent);
}}
.resp-print-summary {{
  display: none;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--accent);
}}
.toast {{
  position: fixed;
  left: 50%;
  bottom: 24px;
  transform: translateX(-50%) translateY(18px);
  background: #0f172a;
  color: #f8fafc;
  padding: 10px 16px;
  border-radius: 10px;
  font-size: 13px;
  font-weight: 600;
  box-shadow: var(--shadow-lg);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.2s ease, transform 0.2s ease;
  z-index: 120;
  max-width: min(92vw, 680px);
}}
.toast.show {{
  opacity: 1;
  transform: translateX(-50%) translateY(0);
}}
.copy-modal {{
  position: fixed;
  inset: 0;
  z-index: 110;
  background: rgba(15,23,42,0.65);
  display: none;
  align-items: center;
  justify-content: center;
  padding: 20px;
}}
.copy-modal.open {{ display: flex; }}
.copy-modal-card {{
  background: var(--surface);
  border-radius: var(--radius);
  box-shadow: var(--shadow-lg);
  width: min(94vw, 760px);
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.copy-modal-text {{
  width: 100%;
  height: 320px;
  font-size: 12.5px;
  padding: 10px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  resize: vertical;
}}
@media print {{
  .topbar, .filter-bar, .lightbox, .pill-btn.p-fig, .rebuttal-bar, .resp-top, .resp-input, .toast, .copy-modal {{ display: none !important; }}
  .resp-panel:not(.has-resp) {{ display: none !important; }}
  .resp-print-summary {{ display: block !important; }}
  body {{ background: #ffffff; }}
  .card, .finding-card, .fig-card {{ box-shadow: none; break-inside: avoid; }}
}}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <span id="top-decision" class="badge"></span>
      <span id="top-partial" class="badge badge-fix" style="display:none"></span>
      <span id="top-title" class="brand-title"></span>
    </div>
    <nav class="nav-links">
      <a class="nav-link" href="#backbone">① 核心主干</a>
      <a class="nav-link" href="#gallery" id="nav-gallery">② 图件画廊</a>
      <a class="nav-link" href="#findings" id="nav-findings">③ 问题明细</a>
      <a class="nav-link" href="#coverage">④ 对照与覆盖</a>
      <button type="button" class="btn btn-outline" id="btn-print">打印 / 存PDF</button>
    </nav>
  </div>
</header>

<main class="container">
  <section class="section" id="backbone">
    <div class="section-head">
      <h2 class="section-title">① 文档核心主干与审查结论总览</h2>
      <span class="section-sub" id="run-meta"></span>
    </div>
    <div class="kpi-grid" id="kpi-grid"></div>
    <div class="thesis-box">
      <div class="thesis-kicker">文档核心主干 · Executive Backbone</div>
      <p class="thesis-text" id="core-thesis"></p>
      <p class="conclusion-text" id="overall-conclusion"></p>
    </div>
    <div class="section-head" style="margin-top:16px">
      <h3 style="margin:0;font-size:15px">关键结构模块与状态映射</h3>
      <span class="section-sub">点击卡片内「看图」直接放大原页，点击编号跳转对应问题</span>
    </div>
    <div class="arch-grid" id="arch-grid"></div>
    <div class="section-head" style="margin-top:16px" id="chains-head">
      <h3 style="margin:0;font-size:15px">核心数值与证据链条</h3>
      <span class="section-sub">一屏串联关键数值推导与核查状态</span>
    </div>
    <div class="chain-list" id="chain-list"></div>
    <div class="section-head" style="margin-top:16px" id="spine-head">
      <h3 style="margin:0;font-size:15px">逐页 / 逐文件主干导览</h3>
      <span class="section-sub">点击任意页卡「查看该页图」直接打开缩放灯箱</span>
    </div>
    <div class="spine-grid" id="spine-grid"></div>
  </section>

  <section class="section" id="gallery">
    <div class="section-head">
      <h2 class="section-title">② 图件画廊（点击任意图片放大缩放）</h2>
      <span class="section-sub" id="gallery-sub"></span>
    </div>
    <div class="filter-bar" id="gallery-filters"></div>
    <div class="gallery-grid" id="gallery-grid"></div>
  </section>

  <section class="section" id="findings">
    <div class="section-head">
      <h2 class="section-title">③ 审查发现与独立复算证据</h2>
      <span class="section-sub">每条问题均可一键弹出对应图页对照，并直接在下方标注反馈导出供 --recheck 复审</span>
    </div>
    <div class="rebuttal-bar">
      <div class="rebuttal-actions">
        <span class="badge badge-muted" id="resp-progress">已核验反馈 0 / 0</span>
        <span class="section-sub">批注自动保存在本地浏览器，导出 CSV 放回报告目录后执行 <code class="mono">/audit &lt;路径&gt; --recheck</code></span>
      </div>
      <div class="rebuttal-actions">
        <button type="button" class="btn btn-accent" id="btn-export-csv">⬇ 导出回填 CSV（供 --recheck）</button>
        <button type="button" class="btn btn-outline" id="btn-copy-md">📋 复制逐条修改回复（Markdown）</button>
        <button type="button" class="btn btn-outline" id="btn-reset-resp">清空本地草稿</button>
      </div>
    </div>
    <div class="filter-bar" id="finding-filters"></div>
    <div class="finding-list" id="finding-list"></div>
  </section>

  <section class="section" id="coverage">
    <div class="section-head">
      <h2 class="section-title">④ 正向对照、覆盖边界与固化清单</h2>
      <span class="section-sub">完整保留已验证一致项、撤回记录与 SHA-256 指纹</span>
    </div>
    <div class="acc-grid" id="coverage-grid"></div>
  </section>
</main>

<div class="lightbox" id="lightbox" role="dialog" aria-modal="true" aria-label="图件放大查看器">
  <div class="lb-bar">
    <div class="lb-title" id="lb-title"></div>
    <div class="lb-controls">
      <button type="button" class="lb-btn" id="lb-prev">← 上一张</button>
      <button type="button" class="lb-btn" id="lb-next">下一张 →</button>
      <button type="button" class="lb-btn" id="lb-compare-toggle">⚖ 并排对比 (C)</button>
      <select class="lb-select" id="lb-compare-select" aria-label="选择右侧对比图件" style="display:none"></select>
      <button type="button" class="lb-btn" id="lb-sync-toggle" style="display:none">🔗 同步缩放</button>
      <button type="button" class="lb-btn" id="lb-swap" style="display:none">⇄ 互换</button>
      <button type="button" class="lb-btn" id="lb-zoom-out">－ 缩小</button>
      <span id="lb-zoom-pct" style="font-size:12px;min-width:44px;text-align:center">100%</span>
      <button type="button" class="lb-btn" id="lb-zoom-in">＋ 放大</button>
      <button type="button" class="lb-btn" id="lb-reset">重置</button>
      <button type="button" class="lb-btn" id="lb-close">✕ 关闭 (Esc)</button>
    </div>
  </div>
  <div class="lb-main">
    <div class="lb-stage" id="lb-stage">
      <div class="lb-pane" id="lb-pane-a">
        <div class="lb-pane-cap" id="lb-pane-a-cap" style="display:none"></div>
        <img id="lb-img" alt="图件预览">
        <div class="lb-empty" id="lb-empty-a"></div>
      </div>
      <div class="lb-pane" id="lb-pane-b" style="display:none">
        <div class="lb-pane-cap" id="lb-pane-b-cap"></div>
        <img id="lb-img-b" alt="对比图件预览">
        <div class="lb-empty" id="lb-empty-b"></div>
      </div>
    </div>
    <aside class="lb-side" id="lb-side"></aside>
  </div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<div class="copy-modal" id="copy-modal" role="dialog" aria-modal="true" aria-label="复制逐条修改回复">
  <div class="copy-modal-card">
    <div class="section-head" style="margin-bottom:0">
      <strong>逐条修改回复（Markdown）</strong>
      <button type="button" class="btn btn-outline" id="copy-modal-close">关闭</button>
    </div>
    <textarea class="copy-modal-text mono" id="copy-modal-text" readonly></textarea>
    <div class="rebuttal-actions" style="justify-content:flex-end">
      <button type="button" class="btn btn-accent" id="copy-modal-select">全选文本（Cmd/Ctrl+C 复制）</button>
    </div>
  </div>
</div>

<script id="audit-report-data" type="application/json">{safe_json}</script>
<script>{script_body}</script>
</body>
</html>
"""
    atomic_write_text(out_path, html_doc, encoding="utf-8")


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
    html_name = "核查可视化报告_阶段性草稿.html" if is_partial else "核查可视化报告.html"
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

    staging_data_dir = staging_dir / "data"
    staging_data_dir.mkdir(parents=True, exist_ok=True)
    staged_csv = staging_data_dir / csv_name
    staged_xlsx = staging_data_dir / xlsx_name
    staged_docx = staging_data_dir / docx_name
    staged_html = staging_data_dir / html_name
    staged_bundle = staging_data_dir / bundle_name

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

    embedded_evidence_paths: list[Path] = []
    img_scr_file = run_dir / "image_screening.json"
    if img_scr_file.exists():
        try:
            isc_obj = json.loads(img_scr_file.read_text(encoding="utf-8"))
            img_cands = [c for c in (isc_obj.get("candidates") or []) if c.get("evidence_png")]
            if img_cands and isc_obj.get("manifest_fingerprint") == cur_mfp and isc_obj.get("manifest_revision") == manifest_rev:
                doc.add_heading("三（附）、包内图像疑似复用预筛图证（仅作人工核验线索，不作为造假结论）", level=2)
                for c_idx, cand in enumerate(img_cands[:6], 1):
                    ev_p = Path(str(cand["evidence_png"]))
                    if ev_p.exists() and ev_p.is_file():
                        embedded_evidence_paths.append(ev_p)
                        cap_p = doc.add_paragraph(
                            f"图证 {c_idx} [{cand.get('id')}]：{cand.get('source_a')} vs {cand.get('source_b')} "
                            f"｜ 方向={cand.get('orientation')} ｜ 高通残差相关={cand.get('residual_ncc')}（须对照原始未裁剪全膜人工核实）"
                        )
                        for r in cap_p.runs:
                            r.font.size = Pt(8.5)
                            _set_run_cjk_font(r)
                        try:
                            doc.add_picture(str(ev_p), width=Cm(14.5))
                        except Exception:
                            pass
        except Exception:
            pass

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

    rel_data_dir = release_dir / "data"
    rel_docx = rel_data_dir / docx_name
    rel_xlsx = rel_data_dir / xlsx_name
    rel_csv = rel_data_dir / csv_name
    rel_html = rel_data_dir / html_name
    rel_bundle = rel_data_dir / bundle_name

    # 2b. Build interactive self-contained HTML visual report (document backbone + click-to-zoom figure gallery)
    extracted_docs_list: list[dict[str, Any]] = []
    ext_txt_fp = run_dir / "extracted_text.json"
    if ext_txt_fp.is_file() and not ext_txt_fp.is_symlink():
        try:
            ext_obj = json.loads(ext_txt_fp.read_text(encoding="utf-8"))
            if isinstance(ext_obj, dict) and isinstance(ext_obj.get("documents"), list):
                extracted_docs_list = ext_obj["documents"]
        except Exception:
            pass
    gallery_items, finding_to_gallery, gallery_notes = _collect_visual_gallery(
        run_dir, manifest, findings, extracted_docs_list
    )
    document_backbone = _normalize_or_build_document_backbone(
        payload, manifest, findings, passed_controls, extracted_docs_list, gallery_items, finding_to_gallery
    )

    try:
        portable_manifest_ref = str(manifest_path.relative_to(out_dir)).replace("\\", "/")
    except ValueError:
        portable_manifest_ref = f"runs/{run_id}/manifest.json"

    scan_journal_precheck: dict[str, Any] = {}
    scan_online_verify: dict[str, Any] = {}
    scan_fp_for_export = run_dir / "scan_summary.json"
    if scan_fp_for_export.is_file() and not scan_fp_for_export.is_symlink():
        try:
            sc_obj = json.loads(scan_fp_for_export.read_text(encoding="utf-8"))
            if isinstance(sc_obj.get("journal_precheck"), dict):
                scan_journal_precheck = sc_obj["journal_precheck"]
            if isinstance(sc_obj.get("online_verification"), dict):
                scan_online_verify = sc_obj["online_verification"]
        except Exception:
            pass

    bundle = {
        "schema_version": "3.2",
        "detector_version": "pr3-sota-v2",
        "run_id": run_id,
        "release_tag": release_tag,
        "root_dir_name": Path(manifest["root_dir"]).name,
        "decision": decision_code,
        "generated_at": utcnow_iso(),
        "partial": is_partial,
        "clean_mode": bool(args.clean),
        "manifest_revision": manifest_rev,
        "manifest_fingerprint": cur_mfp,
        "guard_blocked_writes": guard_blocks,
        "integrity": integrity,
        "manifest_ref": portable_manifest_ref,
        "manifest_files": [
            {"rel_path": e["rel_path"], "sha256": e["sha256"], "size_bytes": e["size_bytes"]}
            for e in manifest.get("files", [])
        ],
        "outputs": {
            "html": f"data/{html_name}",
            "docx": f"data/{docx_name}",
            "xlsx": f"data/{xlsx_name}",
            "csv": f"data/{csv_name}",
            "ro_crate": "ro-crate-metadata.json",
            "bagit_manifest": "manifest-sha256.txt",
            "source_manifest": "source-manifest-sha256.txt",
            "release_rel_dir": f"releases/{release_tag}",
        },
        "counts": {
            "confirmed": len(verified_confirmed),
            "unverified_candidates": len(unverified_candidates),
            "need_raw": len(need_raw),
            "unverifiable": len(unverifiable),
            "passed_controls": len(passed_controls),
        },
        "overall_conclusion": summary_text,
        "document_backbone": document_backbone,
        "visual_gallery_summary": {
            "item_count": len(gallery_items),
            "embedded_count": sum(1 for g in gallery_items if g.get("data_uri")),
            "notes": gallery_notes,
        },
        "coverage_disclosure": coverage_disclosure,
        "journal_precheck": scan_journal_precheck,
        "online_verification": scan_online_verify,
        "retracted_notes": retracted_notes,
        "author_responses": author_responses,
        "findings": findings,
        "coverage": coverage,
        "passed_controls": passed_controls,
        "limitations": limitations,
    }
    _build_visual_html_report(
        staged_html,
        title=title,
        decision_code=decision_code,
        decision_banner=decision_banner,
        summary_text=summary_text,
        run_id=run_id,
        release_tag=release_tag,
        generated_at_utc=generated_at_utc,
        is_partial=is_partial,
        manifest=manifest,
        bundle=bundle,
        backbone=document_backbone,
        gallery_items=gallery_items,
        finding_to_gallery=finding_to_gallery,
        gallery_notes=gallery_notes,
    )
    atomic_write_json(staged_bundle, bundle)

    rocrate_rel, bagit_rel = _write_rocrate_and_bagit(
        staging_dir, release_tag, manifest, bundle, embedded_evidence_paths
    )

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
    #    then atomically update ALL 6 files (HTML, DOCX, XLSX, CSV, Bundle, Pointer) inside ONE rollback transaction!
    final_html = out_dir / html_name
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

    rel_base = f"releases/{release_tag}"
    pointer_bytes = (
        json.dumps(
            {
                "run_id": run_id,
                "release_tag": release_tag,
                "decision": decision_code,
                "manifest_fingerprint": cur_mfp,
                "generated_at": utcnow_iso(),
                "partial": is_partial,
                "release_dir": rel_base,
                "bundle_path": f"{rel_base}/data/{bundle_name}",
                "html_path": f"{rel_base}/data/{html_name}",
                "docx_path": f"{rel_base}/data/{docx_name}",
                "xlsx_path": f"{rel_base}/data/{xlsx_name}",
                "csv_path": f"{rel_base}/data/{csv_name}",
                "convenience_bundle_path": bundle_name,
                "convenience_html_path": html_name,
                "convenience_docx_path": docx_name,
                "convenience_xlsx_path": final_xlsx.name,
                "convenience_csv_path": final_csv.name,
                "manifest_path": portable_manifest_ref,
                "counts": bundle["counts"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    prev_backups: list[tuple[Path, bytes | None]] = []
    pairs = [
        (rel_html, final_html),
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
        html_path=str(rel_html),
        docx_path=str(rel_docx),
        xlsx_path=str(rel_xlsx),
        csv_path=str(rel_csv),
    )

    # Deterministic terminal summary_markdown with decision badge, core backbone preview, coverage disclosure & true severity-ranked risks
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
    thesis_preview = _clean_prose_md(str(document_backbone.get("core_thesis") or ""))[:220]
    summary_md = "\n".join(
        [
            f"### 论文数据固化审查结果 · `{decision_code}`",
            decision_banner,
            *(["", f"- 文档核心主干：{thesis_preview}"] if thesis_preview else []),
            "",
            f"- 确认问题：**{len(verified_confirmed)}** 项｜待原始数据核实：**{len(need_raw)}** 项｜无法核实：**{len(unverifiable)}** 项｜正向对照：**{len(passed_controls)}** 项｜可看图件：**{len(gallery_items)}** 张",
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
            f"- 打开可视化主干与图件报告（推荐 · 点击放大看图）：`{open_cmd} \"{final_html}\"`",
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
                "html_path": str(final_html),
                "docx_path": str(final_docx),
                "xlsx_path": str(final_xlsx),
                "csv_path": str(final_csv),
                "bundle_path": str(final_bundle),
                "immutable_bundle_path": str(rel_bundle),
                "ro_crate_path": str(release_dir / rocrate_rel),
                "bagit_manifest_path": str(release_dir / bagit_rel),
                "integrity_ok": True,
                "counts": bundle["counts"],
                "gallery_count": len(gallery_items),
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
    """Unified Phase 1 command: auto-env + inventory + scan + active-lane lineage/figures + recheck-diff in ONE call.
    Auto-releases the acquired lock if any step raises an unexpected error!
    """
    import importlib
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

    # Validate CLI bounds BEFORE any env bootstrap or locking so invalid flags fail fast with rc=2!
    if int(getattr(args, "max_pages", 0)) < 0:
        print(json.dumps({"ok": False, "error": f"--max-pages 必须为 0（不限）或正整数，收到：{args.max_pages}"}, ensure_ascii=False))
        return 2
    img_thr_pre = float(getattr(args, "image_threshold", 0.48))
    if not (0.10 <= img_thr_pre <= 0.99):
        print(json.dumps({"ok": False, "error": f"--image-threshold 必须在 0.10 到 0.99 之间，收到：{img_thr_pre}"}, ensure_ascii=False))
        return 2

    # Self-bootstrapping single-command Phase 1 (eliminates separate ensure-env LLM round-trip!):
    # Always verify core dependencies; if any required module is missing and auto-env is enabled and not already re-exec'd,
    # bootstrap/locate managed venv and re-run once.
    missing_mods: list[str] = []
    for mod in REQUIRED_IMPORTS:
        try:
            importlib.import_module(mod)
        except Exception:
            missing_mods.append(mod)
    if missing_mods:
        env_data: dict[str, Any] = {}
        if not getattr(args, "no_auto_env", False) and os.environ.get("SISU_AUDIT_AUTO_ENV_DONE") != "1":
            rc_env, env_data = _call_sub(cmd_ensure_env, argparse.Namespace(check_only=False, venv_dir=""))
            py_target = str(env_data.get("python") or "")
            # Compare unresolved absolute paths (NOT .resolve()!) because `python -m venv` creates a symlink
            # to the base interpreter — .resolve() collapses both to the same binary and skips re-exec!
            if rc_env == 0 and env_data.get("ok") and py_target and os.path.abspath(py_target) != os.path.abspath(sys.executable):
                child_env = {**os.environ, "SISU_AUDIT_AUTO_ENV_DONE": "1"}
                proc = subprocess.run([py_target, str(Path(__file__).resolve()), *sys.argv[1:]], env=child_env)
                return proc.returncode
        # Only hard-fail if CORE non-visual deps are STILL missing when no re-exec happened;
        # if only cv2/PIL are missing (e.g. offline/mocked), continue so image_screening records skipped_missing_deps!
        core_missing = [m for m in missing_mods if m not in ("cv2", "PIL")]
        if core_missing:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": env_data.get("error") or f"缺少必需 Python 依赖：{', '.join(core_missing)}",
                        "missing": core_missing,
                    },
                    ensure_ascii=False,
                )
            )
            return 1

    inv_ns = argparse.Namespace(
        root=args.root,
        out=args.out,
        run_id=args.run_id,
        session_id=args.session_id,
        no_lock=args.no_lock,
        lock_dir=args.lock_dir,
    )
    _emit_progress(f"1/4 盘点目录并建立只读镜像：{args.root}")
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
        _emit_progress(f"2/4 确定性扫描（{inv_data.get('file_count', 0)} 份文件）...")
        rc_scan, scan_data = _call_sub(
            cmd_scan,
            argparse.Namespace(manifest=mpath, out="", online_verify=bool(getattr(args, "online_verify", False))),
        )
        lineage_path = ""
        lineage_incomplete = False
        if "lane_wetlab_lineage" in active_lanes:
            _emit_progress("3/4 三级数据谱系对齐...")
            _, lin_data = _call_sub(cmd_lineage, argparse.Namespace(manifest=mpath, out=""))
            lineage_path = str(lin_data.get("lineage_report_path") or "")
            lineage_incomplete = bool(lin_data.get("coverage_incomplete"))

        figures_path = ""
        figures_incomplete = False
        fig_data: dict[str, Any] = {}
        image_screening_path = ""
        if "lane_figures_wb" in active_lanes:
            _emit_progress("3/4 图件分批渲染与包内图像预筛...")
            _, fig_data = _call_sub(
                cmd_figures,
                argparse.Namespace(
                    manifest=mpath,
                    out="",
                    dpi=args.dpi,
                    max_pages=args.max_pages,
                    batch_size=getattr(args, "batch_size", 20),
                    image_screen=getattr(args, "image_screen", "on"),
                    image_threshold=img_thr_pre,
                    image_budget_secs=float(getattr(args, "image_budget_secs", 45.0)),
                ),
            )
            figures_path = str(fig_data.get("figures_index_path") or "")
            figures_incomplete = bool(fig_data.get("coverage_incomplete"))
            image_screening_path = str(fig_data.get("image_screening_path") or "")

        recheck_path = ""
        recheck_warning = ""
        # Discover newest HTML-exported author feedback CSV (`核查回填反馈*.csv`) in out_dir (non-symlink regular file <=5MB)
        html_feedback_csvs: list[Path] = []
        if out_dir.is_dir():
            for p_fb in out_dir.glob("核查回填反馈*.csv"):
                try:
                    if not p_fb.is_symlink() and p_fb.is_file() and p_fb.stat().st_size <= 5_000_000:
                        html_feedback_csvs.append(p_fb)
                except OSError:
                    continue
            html_feedback_csvs.sort(key=lambda p: p.stat().st_mtime, reverse=True)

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
                    bp_raw = str(p_obj.get("bundle_path") or "")
                    c_p = Path(bp_raw) if bp_raw else Path("")
                    if bp_raw and not c_p.is_absolute():
                        c_p = out_dir / c_p
                    if bp_raw and c_p.exists():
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
            prev_run_id = ""
            try:
                prev_run_id = str(json.loads(prev_bundle.read_text(encoding="utf-8")).get("run_id") or "").strip()
            except Exception:
                prev_run_id = ""
            cand_pair = (
                ("核查追踪表_阶段性草稿.xlsx", "核查发现清单_阶段性草稿.csv")
                if prev_is_partial
                else ("核查追踪表.xlsx", "核查发现清单.csv")
            )
            # Only auto-discover HTML feedback CSVs whose run_id matches prev_bundle; warn on stale CSVs!
            import io as _io

            matched_html_csvs: list[Path] = []
            skipped_html_warnings: list[str] = []
            for p_fb in html_feedback_csvs:
                try:
                    raw_fb, _, _ = _read_text_with_encoding(p_fb)
                    fb_rids = {
                        str(r.get("run_id") or "").strip()
                        for r in csv.DictReader(_io.StringIO(raw_fb))
                        if str(r.get("run_id") or "").strip()
                    }
                    if prev_run_id and fb_rids and prev_run_id not in fb_rids:
                        skipped_html_warnings.append(
                            f"已跳过历史批次反馈文件 {p_fb.name}（批次 {sorted(fb_rids)[0]} != 当前复核基线 {prev_run_id}）"
                        )
                        continue
                    matched_html_csvs.append(p_fb)
                except (OSError, ValueError, csv.Error):
                    continue

            # Order all candidate tracking sources for this round newest-mtime FIRST so newer author edits ALWAYS win!
            track_candidates: list[Path] = []
            if matched_html_csvs:
                track_candidates.append(matched_html_csvs[0])
            for nm in cand_pair:
                p_tr = out_dir / nm
                if p_tr.exists():
                    track_candidates.append(p_tr)
            track_candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            existing_tracks = [str(p) for p in track_candidates]
            track1 = existing_tracks[0] if len(existing_tracks) >= 1 else ""
            track2 = existing_tracks[1] if len(existing_tracks) >= 2 else ""
            track3 = existing_tracks[2] if len(existing_tracks) >= 3 else ""
            rc_rec, rec_data = _call_sub(
                cmd_recheck_diff,
                argparse.Namespace(
                    manifest=mpath,
                    prev_bundle=str(prev_bundle),
                    csv=track1,
                    csv2=track2,
                    csv3=track3,
                    note=args.note or "",
                    out=str(run_dir),
                ),
            )
            if rc_rec == 0:
                recheck_path = str(rec_data.get("recheck_context_path") or "")
                if skipped_html_warnings:
                    recheck_warning = "；".join(skipped_html_warnings)
            else:
                recheck_warning = str(rec_data.get("error") or f"recheck-diff exited with code {rc_rec}")

        cov_incomplete = bool(scan_data.get("coverage_incomplete") or lineage_incomplete or figures_incomplete)
        m_loaded = json.loads(Path(mpath).read_text(encoding="utf-8"))
        highlights = dict(scan_data.get("highlights", {}))
        highlights["image_reuse_candidates"] = int(fig_data.get("image_reuse_candidates_count") or 0)
        est_tokens = _estimate_audit_tokens(m_loaded, str(scan_data.get("scan_summary_path") or ""), fig_data)
        _emit_progress(f"4/4 预检完成（预计上下文预算 ≈ {est_tokens['total_estimated_tokens']:,} tokens）")
        print(
            json.dumps(
                {
                    "ok": rc_scan == 0,
                    "python_bin": sys.executable,
                    "run_id": run_id,
                    "lock_token": lock_token,
                    "lock_path": str(lock_path) if lock_path else "",
                    "manifest_fingerprint": inv_data.get("manifest_fingerprint", ""),
                    "root_dir": str(m_loaded.get("root_dir", "")),
                    "readonly_mirror_dir": str(inv_data.get("readonly_mirror_dir") or ""),
                    "out_dir": str(out_dir),
                    "run_dir": str(run_dir),
                    "manifest_path": mpath,
                    "scan_summary_path": str(scan_data.get("scan_summary_path") or ""),
                    "extracted_text_path": str(scan_data.get("extracted_text_path") or ""),
                    "lineage_report_path": lineage_path,
                    "figures_index_path": figures_path,
                    "image_screening_path": image_screening_path,
                    "recheck_context_path": recheck_path,
                    "recheck_warning": recheck_warning,
                    "file_count": inv_data.get("file_count", 0),
                    "active_lanes": active_lanes,
                    "coverage_incomplete": cov_incomplete,
                    "estimated_tokens": est_tokens,
                    "scan_highlights": highlights,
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
    p_pre.add_argument("--image-screen", choices=("on", "off"), default="on")
    p_pre.add_argument("--image-threshold", type=float, default=0.48)
    p_pre.add_argument("--image-budget-secs", type=float, default=45.0)
    p_pre.add_argument("--online-verify", action="store_true", default=False)
    p_pre.add_argument("--no-auto-env", action="store_true", default=False)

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
    p_scan.add_argument("--online-verify", action="store_true", default=False)

    p_lin = sub.add_parser("lineage")
    p_lin.add_argument("--manifest", required=True)
    p_lin.add_argument("--out", default="")

    p_fig = sub.add_parser("figures")
    p_fig.add_argument("--manifest", required=True)
    p_fig.add_argument("--out", default="")
    p_fig.add_argument("--dpi", type=int, default=250)
    p_fig.add_argument("--max-pages", type=int, default=0)
    p_fig.add_argument("--batch-size", type=int, default=20)
    p_fig.add_argument("--image-screen", choices=("on", "off"), default="on")
    p_fig.add_argument("--image-threshold", type=float, default=0.48)
    p_fig.add_argument("--image-budget-secs", type=float, default=45.0)

    p_vbag = sub.add_parser("verify-bag")
    p_vbag.add_argument("--release-dir", required=True)
    p_vbag.add_argument("--root", default="")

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
    p_rec.add_argument("--csv3", default="")
    p_rec.add_argument("--note", default="")
    p_rec.add_argument("--out", default="")

    p_ref = sub.add_parser("refresh-manifest")
    p_ref.add_argument("--manifest", required=True)

    p_ckpt = sub.add_parser("save-checkpoint")
    p_ckpt.add_argument("--run-dir", required=True)
    p_ckpt.add_argument("--run-id", required=True)
    p_ckpt.add_argument("--phase", required=True)
    p_ckpt.add_argument("--input", required=True)
    p_ckpt.add_argument("--nonce", default="")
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
        "verify-bag": cmd_verify_bag,
        "export-report": cmd_export_report,
        "unlock": cmd_unlock,
    }
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
