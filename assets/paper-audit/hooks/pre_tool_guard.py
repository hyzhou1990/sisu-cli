#!/usr/bin/env python3
"""PreToolUse hard read-only & environment-governance guard for SiSu /audit.

Enforces three strict invariants whenever any active per-directory lock exists:
  1. Never allow file-writing tools (including host-engine `write`, `search_replace`,
     `edit`, `hashline_edit`, `apply_patch`, `image_gen`, `image_edit`, etc.) to write
     into a locked original paper directory (resolving relative paths via `cwd`,
     expanding symlinks, and normalizing case on macOS APFS/HFS+).
  2. Never allow shell commands (including redirections with quoted spaces, `>|`, `&>`,
     variable expansion, subshells, brace groups, `for`/`if` loops, `$(...)`, `eval`,
     `bash -lc`, single `&` backgrounding, multi-heredocs, versioned python3.x, `awk`,
     `sort -o`, `gzip`, `ditto`, `curl -o`, `sed -Ei`, `perl -pi`, external scripts,
     or spoofed `paper_audit.py` paths / `--out` into locked dirs) to mutate a locked
     paper directory, while allowing read-only inspection (`cat`, `ls`, `unzip -l/-p`,
     `pdftotext`, `awk '$1 > 0'`, read-only inline Python/R, writing scratch to `/tmp`
     or `_audit_output`, and official `paper_audit.py` invocations).
  3. Block bare system `pip install` STRICTLY inside an active audit session.
  4. Append every denial to `<run_dir>/guard.log.jsonl` for transparent audit reporting.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOCK_LEASE_SECS = 6 * 3600

# Includes ALL host-engine `WRITING_TOOL_WIRE_NAMES` (Write/Edit/ImageGen) + legacy aliases
WRITE_TOOL_NAMES = {
    "write",
    "search_replace",
    "edit",
    "hashline_edit",
    "apply_patch",
    "image_gen",
    "image_edit",
    "image_to_video",
    "reference_to_video",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "create_file",
    "delete_file",
    "delete",
    "move_file",
    "move",
    "rename_file",
    "patch_file",
    "str_replace_editor",
}

SHELL_TOOL_NAMES = {
    "run_terminal_command",
    "run_terminal_cmd",
    "bash",
    "shell",
    "execute_command",
    "run_default",
}

MUTATING_SHELL_BINS = {
    "rm",
    "unlink",
    "rmdir",
    "mv",
    "touch",
    "truncate",
    "dd",
    "tee",
    "chmod",
    "chown",
    "chgrp",
    "chflags",
    "xattr",
    "ln",
    "mkdir",
    "patch",
    "shred",
    "srm",
}

COPY_DEST_ONLY_BINS = {"cp", "ditto", "install", "rsync"}
COMPRESS_INPLACE_BINS = {"gzip", "gunzip", "bzip2", "bunzip2", "xz", "unxz"}

MUTATING_GIT_SUBCMDS = {
    "checkout",
    "restore",
    "reset",
    "clean",
    "rm",
    "mv",
    "apply",
    "am",
    "stash",
    "commit",
    "merge",
    "rebase",
    "cherry-pick",
    "pull",
    "init",
    "clone",
}

GIT_FLAGS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
WRAPPER_BINS = {"env", "command", "nohup", "sudo", "time", "nice", "ionice", "exec", "timeout", "xargs"}
WRAPPER_FLAGS_WITH_ARG: dict[str, set[str]] = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U", "--user", "--group", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "xargs": {"-I", "-L", "-n", "-P", "-s", "-d", "-a", "-E", "--replace", "--max-args", "--max-procs", "--delimiter", "--arg-file"},
    "exec": {"-a"},
}

READONLY_PIPE_FILTERS = {"tail", "head", "jq", "grep", "rg", "cat", "wc", "cut", "sort", "uniq", "tr", "less"}
SHELL_CONTROL_KEYWORDS = {"if", "then", "elif", "else", "fi", "do", "done", "while", "until", "case", "esac", "!"}

# Write/mutation APIs inside inline Python / R / Node / Perl / Ruby / heredoc code.
# Carefully avoids false positives on `open('analysis.csv')`, `str.replace()`, and `df.replace()`!
CODE_WRITE_API_RE = re.compile(
    r"\bopen\s*\((?:[^,\n()]|\([^)\n]*\))+,\s*['\"][^\n'\"]*(?:[wax]|\+)"
    r"|\bopen\s*\((?:[^,\n()]|\([^)\n]*\))+,\s*['\"]\s*(?:>|>>|\+>|\+<)"
    r"|\.open\s*\(\s*(?:mode\s*=\s*)?['\"][^\n'\"]*(?:[wax]|\+)"
    r"|\bmode\s*=\s*['\"][^\n'\"]*(?:[wax]|\+)"
    r"|\bZipFile\s*\([^,\n)]+,\s*['\"][^\n'\"]*[wax]"
    r"|\b(?:np|numpy)\.save(?:txt|z|z_compressed)?\s*\("
    r"|\bExcelWriter\s*\("
    r"|\.(?:save|savefig|to_excel|to_csv|to_parquet|to_pickle|to_json|to_feather|write_text|write_bytes|touch|unlink|rmdir|rename)\s*\("
    r"|\b(?:Path|PosixPath|WindowsPath)\s*\([^)]*\)\.replace\s*\("
    r"|\bshutil\.(?:move|rmtree|copy|copy2|copyfile|copytree)\s*\("
    r"|\bos\.(?:open|remove|unlink|rename|replace|mkdir|makedirs|rmdir|truncate|chmod|chown|system|popen)\s*\("
    r"|\bsubprocess\.(?:run|Popen|call|check_call|check_output)\s*\("
    r"|\b(?:write\.csv|write\.csv2|write\.table|write_csv|write_xlsx|writeLines|writexl::|openxlsx::saveWorkbook|saveRDS|file\.remove|file\.rename|unlink|file\.copy|sink)\s*\("
    r"|\bcat\s*\([^)\n]*\bfile\s*="
    r"|(?:\bfs|['\"]fs['\"]\))\.(?:writeFile|appendFile|rm|unlink|rename|mkdir|cp|truncate|open)\w*\s*\("
    r"|\b(?:File|FileUtils|IO)\.(?:write|open|delete|unlink|rename|truncate|rm|rm_rf|mv|cp|chmod)\b"
    r"|\b(?:unlink|rename|truncate)\s*(?:\(|\s+['\"$])"
    r"|\b(?:exec|eval)\s*\(",
    re.I,
)

# Extract explicit literal destination paths from safe scratch write calls like `to_csv('/tmp/x.csv')`,
# `savefig('/tmp/a.png')`, `open('/tmp/o.txt', 'w')`, `Path('/tmp/o.txt').open('w')`!
SAFE_LITERAL_WRITE_CALL_RE = re.compile(
    r"(?:\.(?:to_csv|to_excel|to_json|to_parquet|to_pickle|savefig|save)\s*\(\s*(['\"])([^'\"]+)\1\s*(?:,|\))"
    r"|\bopen\s*\(\s*(['\"])([^'\"]+)\3\s*,\s*['\"][^\n'\"]*(?:[wax]|\+)[^\n'\"]*['\"]\s*(?:,|\))"
    r"|\bPath\s*\(\s*(['\"])([^'\"]+)\5\s*\)\.open\s*\(\s*(?:mode\s*=\s*)?['\"][^\n'\"]*(?:[wax]|\+)[^\n'\"]*['\"])",
    re.I,
)

BARE_PIP_RE = re.compile(
    r"(?:^|[;&|\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:/\S+/)?(pip3?(?:\.\d+)?|python(?:\d+(?:\.\d+)*)?\s+-m\s+pip)\s+install\b",
    re.I | re.M,
)

ALLOWED_PAPER_AUDIT_SUBCMDS = {
    "ensure-env",
    "preflight",
    "inventory",
    "scan",
    "lineage",
    "figures",
    "calc",
    "recheck-diff",
    "refresh-manifest",
    "save-checkpoint",
    "verify-integrity",
    "export-report",
    "unlock",
}

HEREDOC_START_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z0-9_]+)\1")
PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$", re.I)


def _resolve_sisu_home() -> Path:
    return Path(os.environ.get("SISU_HOME") or os.environ.get("SISU_CLI_HOME") or str(Path.home() / ".sisu")).expanduser()


def locks_dir() -> Path:
    return _resolve_sisu_home() / "tools" / "paper_audit" / "locks"


def load_active_locks() -> list[dict[str, Any]]:
    ldir = locks_dir()
    if not ldir.exists():
        return []
    now = time.time()
    active: list[dict[str, Any]] = []
    for fp in sorted(ldir.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("active") is not True:
            continue
        locked_epoch = data.get("locked_epoch")
        if isinstance(locked_epoch, (int, float)) and (now - float(locked_epoch)) > LOCK_LEASE_SECS:
            continue
        if data.get("locked_root"):
            active.append(data)
    return active


def _lock_matches_session(lk: dict[str, Any], session_id: str) -> bool:
    if not session_id:
        return False
    if str(lk.get("session_id") or "") == session_id:
        return True
    sids = lk.get("session_ids")
    return isinstance(sids, list) and session_id in sids


def _norm_case(p: Path) -> str:
    s = str(p)
    if sys.platform == "darwin":
        return s.lower()
    return os.path.normcase(s)


def _resolve_existing_or_parent(p: Path) -> Path:
    try:
        return p.resolve()
    except Exception:
        return p


def is_under(path: Path, base: Path) -> bool:
    """Path containment check handling symlinks AND case-insensitive macOS APFS/HFS+ paths."""
    p_res = _resolve_existing_or_parent(path)
    b_res = _resolve_existing_or_parent(base)
    p_s = _norm_case(p_res)
    b_s = _norm_case(b_res).rstrip(os.sep)
    if p_s == b_s:
        return True
    return p_s.startswith(b_s + os.sep)


def resolve_with_cwd(raw: str, cwd: Path | None) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute() and cwd is not None:
        p = cwd / p
    return _resolve_existing_or_parent(p)


def _is_locked_target(target: Path, locked_root: Path, allowed_dirs: list[Path]) -> bool:
    return is_under(target, locked_root) and not any(is_under(target, ad) for ad in allowed_dirs)


def _log_denial(lk: dict[str, Any] | None, tool_name: str, reason: str, preview: str) -> None:
    if not lk:
        return
    run_dir_str = str(lk.get("run_dir") or "")
    if not run_dir_str:
        return
    try:
        rdir = Path(run_dir_str)
        if not rdir.exists():
            return
        rec = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "run_id": lk.get("run_id", ""),
            "tool": tool_name,
            "reason": reason,
            "preview": preview[:240],
        }
        with (rdir / "guard.log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def deny(reason: str, lk: dict[str, Any] | None = None, tool_name: str = "", preview: str = "") -> int:
    _log_denial(lk, tool_name, reason, preview)
    print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
    return 2


def _extract_all_heredocs(cmd: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract EVERY heredoc `(header_line, body)` from a shell command and return `(shell_skeleton, heredocs)`."""
    lines = cmd.splitlines()
    out_lines: list[str] = []
    heredocs: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = HEREDOC_START_RE.search(line)
        if m:
            delim = m.group(2)
            out_lines.append(line)
            body_lines: list[str] = []
            i += 1
            while i < len(lines):
                if lines[i].strip() == delim:
                    i += 1
                    break
                body_lines.append(lines[i])
                i += 1
            heredocs.append((line, "\n".join(body_lines)))
        else:
            out_lines.append(line)
            i += 1
    return "\n".join(out_lines), heredocs


def _split_shell_segments_quote_aware(cmd: str) -> list[str]:
    """Split shell command on `;`, `\\n`, `&&`, `||`, `|`, and single `&` (ignoring `2>&1` / `&>` / `>&`)."""
    segs: list[str] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    esc = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            buf.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            buf.append(ch)
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            buf.append(ch)
            i += 1
            continue
        if not in_sq and not in_dq:
            if ch in (";", "\n"):
                s = "".join(buf).strip()
                if s:
                    segs.append(s)
                buf = []
                i += 1
                continue
            if ch == "|":
                if i > 0 and cmd[i - 1] == ">":
                    # `>|` clobber redirect, NOT a pipe!
                    buf.append(ch)
                    i += 1
                    continue
                s = "".join(buf).strip()
                if s:
                    segs.append(s)
                buf = []
                i += 2 if (i + 1 < n and cmd[i + 1] == "|") else 1
                continue
            if ch == "&":
                # Keep `2>&1` / `>&` / `&>` / `&>>` inside segment; split on `&&` OR standalone `&`!
                prev_ch = cmd[i - 1] if i > 0 else ""
                next_ch = cmd[i + 1] if i + 1 < n else ""
                if prev_ch == ">" or next_ch == ">":
                    buf.append(ch)
                    i += 1
                    continue
                s = "".join(buf).strip()
                if s:
                    segs.append(s)
                buf = []
                i += 2 if next_ch == "&" else 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segs.append(tail)
    return segs


def _extract_command_substitutions(cmd: str) -> list[str]:
    """Extract `$(...)` and backtick command substitution bodies outside single quotes."""
    subs: list[str] = []
    in_sq = False
    in_dq = False
    esc = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq:
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                depth = 1
                j = i + 2
                while j < n and depth > 0:
                    if cmd[j] == "(":
                        depth += 1
                    elif cmd[j] == ")":
                        depth -= 1
                    j += 1
                inner = cmd[i + 2 : j - 1].strip()
                if inner:
                    subs.append(inner)
                i = j
                continue
            if ch == "`":
                j = i + 1
                while j < n and cmd[j] != "`":
                    j += 1
                inner = cmd[i + 1 : j].strip()
                if inner:
                    subs.append(inner)
                i = j + 1
                continue
        i += 1
    return subs


def _strip_shell_redirections_outside_quotes(seg: str) -> str:
    """Remove shell output/input redirections ONLY outside single/double quotes (never corrupts `awk '$2>1'`!)."""
    out: list[str] = []
    in_sq = False
    in_dq = False
    esc = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if esc:
            out.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            out.append(ch)
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            out.append(ch)
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            out.append(ch)
            i += 1
            continue
        if not in_sq and not in_dq:
            # Handle `2>&1`, `1>&2`
            if ch in ("1", "2") and i + 3 < n and seg[i : i + 4] in ("2>&1", "1>&2"):
                out.append(" ")
                i += 4
                continue
            redir_len = 0
            if ch == "&" and i + 1 < n and seg[i + 1] == ">":
                redir_len = 3 if (i + 2 < n and seg[i + 2] == ">") else 2
            elif ch in ("1", "2") and i + 1 < n and seg[i + 1] == ">":
                redir_len = 3 if (i + 2 < n and seg[i + 2] in (">", "|")) else 2
            elif ch == ">":
                redir_len = 2 if (i + 1 < n and seg[i + 1] in (">", "|")) else 1
            elif ch == "<" and not (i + 1 < n and seg[i + 1] == "<"):
                redir_len = 1
            if redir_len:
                j = i + redir_len
                while j < n and seg[j].isspace():
                    j += 1
                if j < n and seg[j] in ("'", '"'):
                    q = seg[j]
                    k = j + 1
                    while k < n and seg[k] != q:
                        k += 2 if (seg[k] == "\\" and q == '"') else 1
                    out.append(" ")
                    i = k + 1
                    continue
                k = j
                while k < n and not seg[k].isspace() and seg[k] not in (";", "&", "|", ")", "}"):
                    k += 2 if (seg[k] == "\\" and k + 1 < n) else 1
                out.append(" ")
                i = k
                continue
        out.append(ch)
        i += 1
    return "".join(out).strip()


def _extract_input_redirection_targets(seg: str) -> list[str]:
    """Quote-aware extractor for `< file` input redirections (ignoring heredocs `<<`)."""
    targets: list[str] = []
    in_sq = False
    in_dq = False
    esc = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and not in_dq and ch == "<":
            if i + 1 < n and seg[i + 1] == "<":
                i += 2
                continue
            j = i + 1
            while j < n and seg[j].isspace():
                j += 1
            if j >= n:
                break
            if seg[j] in ("'", '"'):
                q = seg[j]
                k = j + 1
                while k < n and seg[k] != q:
                    k += 2 if (seg[k] == "\\" and q == '"') else 1
                targets.append(seg[j + 1 : k])
                i = k + 1
                continue
            k = j
            while k < n and not seg[k].isspace() and seg[k] not in (";", "&", "|", ")", "}"):
                k += 2 if (seg[k] == "\\" and k + 1 < n) else 1
            tok = seg[j:k].replace("\\ ", " ")
            if tok:
                targets.append(tok)
            i = k
            continue
        i += 1
    return targets


def _extract_shell_redirection_targets(seg: str) -> list[str]:
    """Quote-aware extractor for shell output redirections (`>`, `>>`, `>|`, `&>`, `&>>`, `1>`, `2>`).
    Properly handles quoted targets with spaces (`echo x > "/path/Source Data.xlsx"`) and ignores `>` inside quotes!
    """
    targets: list[str] = []
    in_sq = False
    in_dq = False
    esc = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and not in_dq:
            redir_len = 0
            if ch == "&" and i + 1 < n and seg[i + 1] == ">":
                redir_len = 3 if (i + 2 < n and seg[i + 2] == ">") else 2
            elif ch == ">":
                if i + 1 < n and seg[i + 1] == "&":
                    # `2>&1` fd dup — skip!
                    i += 2
                    continue
                if i + 1 < n and seg[i + 1] in (">", "|"):
                    redir_len = 2
                else:
                    redir_len = 1
            if redir_len:
                j = i + redir_len
                while j < n and seg[j].isspace():
                    j += 1
                if j >= n:
                    break
                if seg[j] == "&":
                    i = j + 1
                    continue
                if seg[j] in ("'", '"'):
                    q = seg[j]
                    k = j + 1
                    while k < n and seg[k] != q:
                        if seg[k] == "\\" and q == '"':
                            k += 2
                        else:
                            k += 1
                    targets.append(seg[j + 1 : k])
                    i = k + 1
                    continue
                k = j
                while k < n and not seg[k].isspace() and seg[k] not in (";", "&", "|", ")", "}"):
                    if seg[k] == "\\" and k + 1 < n:
                        k += 2
                    else:
                        k += 1
                tok = seg[j:k].replace("\\ ", " ")
                if tok:
                    targets.append(tok)
                i = k
                continue
        i += 1
    return targets


def _expand_vars_outside_single_quotes(text: str, env_vars: dict[str, str]) -> str:
    """Expand `$VAR` / `${VAR}` outside single quotes using tracked shell assignments."""
    if not env_vars or "$" not in text:
        return text
    out: list[str] = []
    in_sq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            in_sq = not in_sq
            out.append(ch)
            i += 1
            continue
        if not in_sq and ch == "$":
            m_brace = re.match(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text[i:])
            if m_brace and m_brace.group(1) in env_vars:
                out.append(env_vars[m_brace.group(1)])
                i += len(m_brace.group(0))
                continue
            m_plain = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)", text[i:])
            if m_plain and m_plain.group(1) in env_vars:
                out.append(env_vars[m_plain.group(1)])
                i += len(m_plain.group(0))
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_group_and_keywords(seg: str) -> str:
    s = seg.strip()
    changed = True
    while changed and s:
        changed = False
        while s.startswith("("):
            s = s[1:].strip()
            changed = True
        while s.startswith("{"):
            s = s[1:].strip()
            changed = True
        while s.endswith(")") and s.count(")") > s.count("("):
            s = s[:-1].strip()
            changed = True
        while s.endswith("}") and s.count("}") > s.count("{"):
            s = s[:-1].strip()
            changed = True
        parts = s.split(None, 1)
        if parts and parts[0] in SHELL_CONTROL_KEYWORDS:
            s = parts[1].strip() if len(parts) > 1 else ""
            changed = True
    return s


def _official_paper_audit_paths() -> set[str]:
    sisu_home = _resolve_sisu_home()
    cands = {
        sisu_home / "tools" / "paper_audit" / "paper_audit.py",
        Path.home() / ".sisu" / "tools" / "paper_audit" / "paper_audit.py",
        Path(__file__).resolve().parent.parent / "tools" / "paper_audit.py",
    }
    res: set[str] = set()
    for p in cands:
        res.add(_norm_case(_resolve_existing_or_parent(p)))
    return res


def _is_official_script_token(tok: str, cwd_path: Path | None) -> bool:
    t = tok.strip().strip('"').strip("'")
    if not t.endswith("paper_audit.py"):
        return False
    # Exact basename MUST be `paper_audit.py` (never `my_paper_audit.py`!)
    if Path(t).name != "paper_audit.py":
        return False
    # Allow canonical workflow templates (`SISU_HOME` / `SISU_CLI_HOME` fallback to `$HOME/.sisu`)
    if re.match(
        r"^\$\{SISU_HOME:-(?:\$\{SISU_CLI_HOME:-)?\$HOME/\.sisu\}?\}/tools/paper_audit/paper_audit\.py$",
        t,
    ):
        return True
    if re.match(r"^\$(?:SISU_HOME|SISU_CLI_HOME|HOME)/\.?sisu(?:/tools/paper_audit)?/paper_audit\.py$", t):
        return True
    # Expand env vars like $HOME / $SISU_HOME / $SISU_CLI_HOME and verify against real official paths!
    expanded = os.path.expandvars(t)
    resolved = _norm_case(resolve_with_cwd(expanded, cwd_path))
    return resolved in _official_paper_audit_paths()


def _is_safe_official_paper_audit_segment(
    seg: str,
    env_vars: dict[str, str],
    locks: list[dict[str, Any]],
    cwd_path: Path | None,
) -> tuple[bool, bool]:
    """Return `(is_safe_official, is_attempted_official)` for a single shell segment."""
    expanded = _expand_vars_outside_single_quotes(seg, env_vars)
    # Check redirections inside this segment: allow ONLY `/dev/null` or `allowed_write_dirs`!
    for redir_t in _extract_shell_redirection_targets(expanded):
        if redir_t == "/dev/null":
            continue
        rpath = resolve_with_cwd(redir_t, cwd_path)
        for lk in locks:
            locked_root = Path(lk["locked_root"])
            allowed_dirs = [Path(p) for p in lk.get("allowed_write_dirs", [])]
            if _is_locked_target(rpath, locked_root, allowed_dirs):
                return False, True

    # Remove safe redirections outside quotes before shlex parsing
    seg_no_redir = _strip_shell_redirections_outside_quotes(expanded)
    try:
        toks = shlex.split(seg_no_redir)
    except Exception:
        return False, "paper_audit.py" in expanded

    # Skip leading env assignments (`SISU_HOME=...`)
    idx = 0
    while idx < len(toks) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[idx]):
        idx += 1
    if idx >= len(toks):
        return False, False

    py_tok = toks[idx]
    py_base = Path(py_tok).name
    if not (PYTHON_BIN_RE.match(py_base) or py_tok in ("$PY", "${PY}")):
        return False, ("paper_audit.py" in expanded)

    if idx + 2 >= len(toks):
        return False, ("paper_audit.py" in expanded)

    script_tok = toks[idx + 1]
    subcmd_tok = toks[idx + 2]
    if not _is_official_script_token(script_tok, cwd_path):
        return False, ("paper_audit.py" in expanded)
    if subcmd_tok not in ALLOWED_PAPER_AUDIT_SUBCMDS:
        return False, True

    # Validate `--out` argument: NEVER allow `--out` to write inside a locked root outside `allowed_write_dirs`!
    rest = toks[idx + 3 :]
    for ri, rtok in enumerate(rest):
        out_val = ""
        if rtok in ("--out", "--out-dir") and ri + 1 < len(rest):
            out_val = rest[ri + 1]
        elif rtok.startswith("--out="):
            out_val = rtok.split("=", 1)[1]
        elif rtok.startswith("--out-dir="):
            out_val = rtok.split("=", 1)[1]
        if out_val:
            opath = resolve_with_cwd(out_val, cwd_path)
            for lk in locks:
                locked_root = Path(lk["locked_root"])
                allowed_dirs = [Path(p) for p in lk.get("allowed_write_dirs", [])]
                if _is_locked_target(opath, locked_root, allowed_dirs):
                    return False, True

    return True, True


def _is_readonly_pipe_segment(seg: str) -> bool:
    try:
        toks = shlex.split(seg)
    except Exception:
        return False
    if not toks:
        return False
    b = Path(toks[0]).name
    if b in READONLY_PIPE_FILTERS:
        # Reject `sort -o`!
        if b == "sort" and any(t == "-o" or t.startswith("--output") for t in toks[1:]):
            return False
        return True
    if PYTHON_BIN_RE.match(b) and len(toks) >= 3 and toks[1] == "-m" and toks[2] in ("json.tool", "pprint"):
        return True
    return False


def _is_safe_official_paper_audit_cmd(
    cmd: str,
    locks: list[dict[str, Any]],
    cwd_path: Path | None,
) -> tuple[bool, bool]:
    """Verify whether `cmd` consists EXCLUSIVELY of safe official `paper_audit.py` calls
    (optionally preceded by `VAR=...`, `PY=$(which python3)`, `cd`, chained with `&&`/`\\n`,
    piped to read-only filters, or followed by `|| echo ...` / `|| true`).
    Returns `(is_safe, has_official_attempt)`.
    """
    # Allow ONLY safe python locator command substitutions (`$(which python3)` / `$(command -v python3)`)
    safe_py_sub_re = re.compile(r"^(?:which|command\s+-v)\s+python(?:\d+(?:\.\d+)*)?$")
    for sub in _extract_command_substitutions(cmd):
        if not safe_py_sub_re.match(sub.strip()):
            return False, True
    # Reject standalone `&` (not `&&`, `2>&1`, `&>`, `>&`)
    if re.search(r"(?<![>&])&(?![>&])", cmd):
        return False, True

    segs = _split_shell_segments_quote_aware(cmd)
    if not segs:
        return False, False

    env_vars: dict[str, str] = {}
    cur_cwd = cwd_path
    saw_official = False

    for seg in segs:
        s = seg.strip()
        if not s:
            continue
        # Safe python locator assignment: `PY=$(which python3)` / `PY=$(command -v python3)`
        m_pyloc = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=\$\(\s*(?:which|command\s+-v)\s+(python(?:\d+(?:\.\d+)*)?)\s*\)$", s)
        if m_pyloc:
            env_vars[m_pyloc.group(1)] = m_pyloc.group(2)
            continue
        # Simple variable assignment `TOOL="..."` / `PY="..."`
        m_var = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.+)$", s)
        if m_var and not re.search(r"\s", m_var.group(2).strip().strip('"').strip("'")):
            env_vars[m_var.group(1)] = m_var.group(2).strip().strip('"').strip("'")
            continue
        # Simple `cd <dir>`
        m_cd = re.match(r"^cd\s+(.+)$", s)
        if m_cd:
            try:
                cd_toks = shlex.split(s)
                if len(cd_toks) == 2:
                    cur_cwd = resolve_with_cwd(_expand_vars_outside_single_quotes(cd_toks[1], env_vars), cur_cwd)
                    continue
            except Exception:
                return False, True
        is_safe, is_attempt = _is_safe_official_paper_audit_segment(s, env_vars, locks, cur_cwd)
        if is_safe:
            saw_official = True
            continue
        if saw_official and _is_readonly_pipe_segment(s):
            continue
        # Allow harmless fallback `|| echo ...` or `|| true` after an official `paper_audit.py` command!
        if saw_official and re.match(r"^(?:echo(?:\s+[^;&|<>()]*)?|true)$", s):
            continue
        return False, saw_official or is_attempt

    return saw_official, saw_official


def _unwrap_tokens(toks: list[str]) -> list[str]:
    idx = 0
    while idx < len(toks):
        t = toks[idx]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            idx += 1
            continue
        b = Path(t).name
        if b in WRAPPER_BINS:
            idx += 1
            flags_with_arg = WRAPPER_FLAGS_WITH_ARG.get(b, set())
            while idx < len(toks):
                ft = toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in flags_with_arg:
                    idx += 2
                    continue
                if ft.startswith("-"):
                    idx += 1
                    continue
                if b == "env" and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", ft):
                    idx += 1
                    continue
                if b == "timeout" and re.match(r"^\d+(?:\.\d+)?[smhd]?$", ft):
                    idx += 1
                    break
                break
            continue
        break
    return toks[idx:]


def _arg_targets_locked(arg: str, locked_root: Path, allowed_dirs: list[Path], cwd: Path | None) -> bool:
    if not arg or arg == "-" or arg.startswith("-"):
        return False
    # Strip trailing glob patterns like `/path/locked/*.csv` -> check parent directory!
    clean = arg.strip().strip('"').strip("'")
    if any(ch in clean for ch in ("*", "?", "[")):
        prefix = re.split(r"[*?\[\]]", clean, maxsplit=1)[0].rstrip("/")
        if prefix:
            clean = prefix
    target = resolve_with_cwd(clean, cwd)
    return _is_locked_target(target, locked_root, allowed_dirs)


def _inline_code_may_write_locked(
    code: str,
    locked_root: Path,
    allowed_dirs: list[Path],
    cwd: Path | None,
) -> bool:
    """Inspect inline Python/R/Node/heredoc code for writes that could touch `locked_root`."""
    if not CODE_WRITE_API_RE.search(code):
        return False

    # Never trust relative literal destinations if the snippet calls `os.chdir` / `chdir`!
    has_chdir = bool(re.search(r"\bchdir\s*\(", code))
    all_matches = list(CODE_WRITE_API_RE.finditer(code))
    safe_matches = list(SAFE_LITERAL_WRITE_CALL_RE.finditer(code))
    if not has_chdir and len(all_matches) == len(safe_matches) and safe_matches:
        all_outside = True
        for sm in safe_matches:
            dest_str = (sm.group(2) or sm.group(4) or sm.group(6) or "").strip()
            dest_path = resolve_with_cwd(dest_str, cwd)
            if _is_locked_target(dest_path, locked_root, allowed_dirs):
                all_outside = False
                break
        if all_outside:
            return False

    # Otherwise fail closed whenever locked_root (or cwd inside locked_root) could be touched
    lr_norm = _norm_case(_resolve_existing_or_parent(locked_root))
    code_norm = code.lower() if sys.platform == "darwin" else code
    if lr_norm in code_norm or locked_root.name.lower() in code_norm:
        return True
    if cwd is not None and _is_locked_target(cwd, locked_root, allowed_dirs):
        return True
    # Any dynamic/variable write call inside an inline script while locked is conservatively blocked
    return True


def _awk_may_write_locked(toks: list[str], locked_root: Path, allowed_dirs: list[Path], cwd: Path | None) -> bool:
    """Detect `awk` file output redirection (`print ... > "path"` or `>> "path"`) without flagging `$1 > 0`."""
    prog_parts = [t for t in toks[1:] if not t.startswith("-")]
    if not prog_parts:
        return False
    prog = prog_parts[0]
    # Look for `>>` anywhere or `print`/`printf` followed by `>`
    if ">>" in prog or re.search(r"\b(?:print|printf)\b[^\n;{}]*>", prog):
        # Extract quoted paths if any
        qpaths = re.findall(r'"([^"]+)"', prog)
        if qpaths:
            for qp in qpaths:
                if _arg_targets_locked(qp, locked_root, allowed_dirs, cwd):
                    return True
            return False
        return True
    return False


def _external_script_may_mutate(
    script_path_str: str,
    kind: str,
    locked_root: Path,
    allowed_dirs: list[Path],
    cwd: Path | None,
    in_locked_session: bool,
    depth: int,
) -> bool:
    """Inspect an external script file on disk (up to 256 KB) so `evil.py`/`evil.sh` are caught in BOTH bound and unbound sessions!"""
    sp = resolve_with_cwd(script_path_str, cwd)
    if sp.exists() and sp.is_file():
        try:
            content = sp.read_bytes()[:262144].decode("utf-8", errors="replace")
        except Exception:
            return True
        if kind == "shell":
            return _command_may_mutate_locked_root(content, locked_root, allowed_dirs, cwd, in_locked_session, depth + 1)
        return _inline_code_may_write_locked(content, locked_root, allowed_dirs, cwd)
    # Non-existent/unreadable external script: fail closed when inside a locked session
    return in_locked_session


def _command_may_mutate_locked_root(
    cmd: str,
    locked_root: Path,
    allowed_dirs: list[Path],
    cwd: Path | None,
    in_locked_session: bool = False,
    depth: int = 0,
) -> bool:
    if depth > 4:
        return True

    # 1. Extract ALL heredocs (fixes multi-heredoc bypass!) and check every heredoc body
    shell_part, heredocs = _extract_all_heredocs(cmd)
    # 2. Check ALL `$(...)` and backtick command substitutions recursively
    for sub_cmd in _extract_command_substitutions(shell_part):
        if _command_may_mutate_locked_root(sub_cmd, locked_root, allowed_dirs, cwd, in_locked_session, depth + 1):
            return True

    # 2b. Extract ONLY real shell function definitions (`f(){ ...; }` or `function f { ...; }`), NEVER `awk 'BEGIN{...}'` or `find -exec rm {}`!
    func_defs: dict[str, str] = {}
    func_re = re.compile(
        r"(?:^|[;\n])\s*(?:function\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(\s*\))?|([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\))\s*\{([^{}]*)\}"
    )

    def _cap_func(m: re.Match) -> str:
        fname = m.group(1) or m.group(2)
        if fname:
            func_defs[fname] = m.group(3).strip()
        return ""

    shell_part = func_re.sub(_cap_func, shell_part)

    segs = _split_shell_segments_quote_aware(shell_part)
    env_vars: dict[str, str] = {}
    cur_cwd = cwd
    heredoc_idx = 0
    pipe_carries_locked = False
    piped_files: list[str] = []

    for raw_seg in segs:
        seg_exp = _expand_vars_outside_single_quotes(raw_seg, env_vars)
        seg = _strip_group_and_keywords(seg_exp)
        if not seg:
            continue

        # Capture PURE shell variable assignment ONLY (`P="/locked/path"` or `export P=...`),
        # NEVER swallowing `PP="<g>" python3 /tmp/viaenv.py`!
        m_assign = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.+)$", seg)
        is_pure_assign = False
        if m_assign:
            rhs_s = m_assign.group(2).strip()
            if rhs_s.startswith("$(") and rhs_s.endswith(")"):
                is_pure_assign = True
            else:
                try:
                    _atoks = shlex.split(seg)
                    is_pure_assign = (len(_atoks) == 1) or (len(_atoks) == 2 and _atoks[0] == "export")
                except Exception:
                    is_pure_assign = not bool(re.search(r"['\"]\s+\S", rhs_s))
        if m_assign and is_pure_assign:
            var_k = m_assign.group(1)
            val_raw = m_assign.group(2).strip()
            # If RHS is a command substitution referencing locked_root (e.g. `D=$(dirname "<g>/d.csv")`), taint var to locked_root!
            if _extract_command_substitutions(val_raw):
                lr_norm = _norm_case(_resolve_existing_or_parent(locked_root))
                v_norm = val_raw.lower() if sys.platform == "darwin" else val_raw
                if lr_norm in v_norm or locked_root.name.lower() in v_norm:
                    env_vars[var_k] = str(locked_root)
                continue
            try:
                parsed_v = shlex.split(val_raw)
                val_clean = parsed_v[0] if len(parsed_v) == 1 else val_raw.strip('"').strip("'")
            except Exception:
                val_clean = val_raw.strip('"').strip("'")
            env_vars[var_k] = _expand_vars_outside_single_quotes(val_clean, env_vars)
            continue

        # Capture `for var in <items>` loop variable binding!
        m_for = re.match(r"^for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg)
        if m_for:
            var_nm = m_for.group(1)
            items_str = _expand_vars_outside_single_quotes(m_for.group(2), env_vars)
            try:
                itoks = shlex.split(items_str)
            except Exception:
                itoks = items_str.split()
            for it in itoks:
                if _arg_targets_locked(it, locked_root, allowed_dirs, cur_cwd):
                    env_vars[var_nm] = str(locked_root)
                    break
            continue

        # Capture `read [-r] <var>` when upstream pipe carries locked paths (e.g., `ls "<g>"/*.csv | while read -r f; do rm "$f"; done`)
        m_read = re.match(r"^read\b(.*)$", seg)
        if m_read and pipe_carries_locked:
            r_args = [t for t in m_read.group(1).split() if not t.startswith("-")]
            for rv in r_args:
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", rv):
                    env_vars[rv] = str(locked_root)
            continue

        # Check shell redirection targets (`>`, `>>`, `>|`, `&>`, `&>>`) with quoted spaces!
        for redir_target in _extract_shell_redirection_targets(seg):
            if redir_target == "/dev/null":
                continue
            if _arg_targets_locked(redir_target, locked_root, allowed_dirs, cur_cwd):
                return True

        # Extract `< file` input redirection targets (for `python3 < evil.py` / `bash < evil.sh`)
        in_redir_targets = _extract_input_redirection_targets(seg)

        # Check associated heredoc body if this segment started a heredoc (shell heredocs -> shell analyzer!)
        if HEREDOC_START_RE.search(raw_seg) and heredoc_idx < len(heredocs):
            hdr_line, hbody = heredocs[heredoc_idx]
            heredoc_idx += 1
            hdr_first = Path(hdr_line.strip().split()[0]).name if hdr_line.strip() else ""
            if hdr_first in ("bash", "sh", "zsh", "dash", "ksh"):
                if _command_may_mutate_locked_root(hbody, locked_root, allowed_dirs, cur_cwd, in_locked_session, depth + 1):
                    return True
            else:
                if _inline_code_may_write_locked(hbody, locked_root, allowed_dirs, cur_cwd):
                    return True

        # Check `env -S "<cmd>"` and `awk` file redirections BEFORE stripping shell redirections or unwrapping `env`!
        try:
            raw_split = shlex.split(seg)
        except Exception:
            raw_split = []
        if raw_split:
            for i_e, et in enumerate(raw_split):
                if Path(et).name == "env":
                    for j_e in range(i_e + 1, len(raw_split)):
                        ej = raw_split[j_e]
                        if ej in ("-S", "--split-string") and j_e + 1 < len(raw_split):
                            if _command_may_mutate_locked_root(raw_split[j_e + 1], locked_root, allowed_dirs, cur_cwd, in_locked_session, depth + 1):
                                return True
                        elif ej.startswith("--split-string="):
                            if _command_may_mutate_locked_root(ej.split("=", 1)[1], locked_root, allowed_dirs, cur_cwd, in_locked_session, depth + 1):
                                return True
                    break
            raw_toks = _unwrap_tokens(raw_split)
            if raw_toks and Path(raw_toks[0]).name in ("awk", "gawk", "mawk"):
                if _awk_may_write_locked(raw_toks, locked_root, allowed_dirs, cur_cwd):
                    return True

        # Strip shell redirections ONLY outside quotes (never corrupts `awk '$2>1'`!)
        seg_clean = _strip_shell_redirections_outside_quotes(seg)
        if not seg_clean:
            continue
        try:
            toks_pre = shlex.split(seg_clean)
        except Exception:
            if _norm_case(locked_root) in _norm_case(Path(seg_clean)):
                return True
            continue
        # Detect `xargs <mutating_cmd>` when upstream pipe carries locked paths (`find "<g>" | xargs -0 rm`)!
        if pipe_carries_locked and toks_pre and Path(toks_pre[0]).name == "xargs":
            x_inner = _unwrap_tokens(toks_pre)
            if x_inner:
                xb = Path(x_inner[0]).name
                if xb in MUTATING_SHELL_BINS or xb in COMPRESS_INPLACE_BINS or xb in ("sed", "perl", "bash", "sh", "zsh"):
                    return True
        toks = _unwrap_tokens(toks_pre)
        if not toks:
            continue

        base = Path(toks[0]).name

        # Expand shell function call (`f "<g>/d.csv"` where `f(){ rm "$1"; }`) and check body recursively!
        if base in func_defs:
            fbody = func_defs[base]
            fargs = toks[1:]
            expanded_body = fbody
            for ai, aval in enumerate(fargs, 1):
                expanded_body = expanded_body.replace(f"${ai}", aval).replace(f"${{{ai}}}", aval)
            all_joined = " ".join(shlex.quote(a) for a in fargs)
            expanded_body = expanded_body.replace("$@", all_joined).replace("$*", all_joined)
            if _command_may_mutate_locked_root(expanded_body, locked_root, allowed_dirs, cur_cwd, in_locked_session, depth + 1):
                return True
            continue

        # Track `cd [--] <dir>` and `pushd [--] <dir>`
        if base in ("cd", "pushd"):
            dir_args = [t for t in toks[1:] if t not in ("--", "-L", "-P", "-e", "-@", "-n")]
            if dir_args:
                cur_cwd = resolve_with_cwd(dir_args[0], cur_cwd)
            continue

        # Track upstream pipe producers (`find`, `ls`, `cat`)
        if base in ("ls", "echo", "printf", "fd", "rg"):
            if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in toks[1:] if not a.startswith("-")):
                pipe_carries_locked = True
            continue
        if base == "cat":
            c_files = [t for t in toks[1:] if not t.startswith("-")]
            piped_files = c_files
            if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in c_files):
                pipe_carries_locked = True
            continue

        # `find`: detect `-delete`, `-fprint*`, `-exec <mutating>` AND propagate `pipe_carries_locked`!
        if base == "find":
            find_targets = []
            for t in toks[1:]:
                if t.startswith("-") or t in ("(", ")", "!", ","):
                    break
                find_targets.append(t)
            if not find_targets and cur_cwd is not None:
                find_targets = [str(cur_cwd)]
            touches_locked = any(_arg_targets_locked(ft, locked_root, allowed_dirs, cur_cwd) for ft in find_targets)
            if touches_locked:
                pipe_carries_locked = True
                for i_f, ft in enumerate(toks[1:], 1):
                    if ft in ("-delete", "-fprint", "-fprint0", "-fprintf", "-fls"):
                        return True
                    if ft in ("-exec", "-execdir", "-ok", "-okdir") and i_f + 1 < len(toks):
                        exec_cmd_toks: list[str] = []
                        for et in toks[i_f + 1 :]:
                            if et in (";", "+"):
                                break
                            exec_cmd_toks.append(str(locked_root) if et == "{}" else et)
                        if exec_cmd_toks:
                            if _command_may_mutate_locked_root(" ".join(shlex.quote(x) for x in exec_cmd_toks), locked_root, allowed_dirs, cur_cwd, in_locked_session, depth + 1):
                                return True
            continue

        # `source <script>` / `. <script>` -> inspect script file on disk!
        if base in ("source", "."):
            s_args = [t for t in toks[1:] if not t.startswith("-")]
            if s_args and _external_script_may_mutate(s_args[0], "shell", locked_root, allowed_dirs, cur_cwd, in_locked_session, depth):
                return True
            continue

        # Recursive shells (`eval`, `bash -lc`, `bash < evil.sh`, `cat evil.sh | bash`, `bash evil.sh`)
        if base == "eval":
            inner = " ".join(toks[1:])
            if inner and _command_may_mutate_locked_root(inner, locked_root, allowed_dirs, cur_cwd, in_locked_session, depth + 1):
                return True
            continue

        if base in ("bash", "sh", "zsh", "dash", "ksh"):
            c_idx = None
            for i_t, tok in enumerate(toks[1:], 1):
                if re.match(r"^-[A-Za-z]*c$", tok):
                    c_idx = i_t
                    break
            if c_idx is not None and c_idx + 1 < len(toks):
                inner = toks[c_idx + 1]
                if _command_may_mutate_locked_root(inner, locked_root, allowed_dirs, cur_cwd, in_locked_session, depth + 1):
                    return True
                continue
            # Check `< script.sh` or piped `cat script.sh | bash`!
            for sf in in_redir_targets + piped_files:
                if _external_script_may_mutate(sf, "shell", locked_root, allowed_dirs, cur_cwd, in_locked_session, depth):
                    return True
            # External shell script file (`bash /tmp/evil.sh`) -> inspect file in BOTH bound & unbound sessions!
            script_args = [t for t in toks[1:] if not t.startswith("-")]
            if script_args:
                if _external_script_may_mutate(script_args[0], "shell", locked_root, allowed_dirs, cur_cwd, in_locked_session, depth):
                    return True
                if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in script_args):
                    return True
            continue

        # Python / R / Node / Perl / Ruby
        if PYTHON_BIN_RE.match(base) or base in ("Rscript", "R", "node", "perl", "ruby"):
            # `perl -pi -e` / `perl -i` in-place edit
            if base == "perl" and any(re.match(r"^-[A-Za-z]*i", t) for t in toks[1:]):
                if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in toks[1:] if not a.startswith("-")):
                    return True
            # Read-only `-m json.tool` / `-m pprint`
            if PYTHON_BIN_RE.match(base) and len(toks) >= 3 and toks[1] == "-m" and toks[2] in ("json.tool", "pprint"):
                continue
            # Inline code (`-c` / `-e`)
            inline_idx = None
            for i_t, tok in enumerate(toks[1:], 1):
                if tok in ("-c", "-e"):
                    inline_idx = i_t
                    break
            if inline_idx is not None and inline_idx + 1 < len(toks):
                code_str = toks[inline_idx + 1]
                if _inline_code_may_write_locked(code_str, locked_root, allowed_dirs, cur_cwd):
                    return True
                continue
            # Check `< script.py` or piped `cat script.py | python3`!
            for sf in in_redir_targets + piped_files:
                if _external_script_may_mutate(sf, "code", locked_root, allowed_dirs, cur_cwd, in_locked_session, depth):
                    return True
            # Heredoc / stdin (`python3 -`) already inspected above
            if "-" in toks[1:] and HEREDOC_START_RE.search(raw_seg):
                continue
            # External script file (`python3 /tmp/evil.py`, `python3 /tmp/my_paper_audit.py`):
            # Inspect file on disk in BOTH bound AND unbound sessions!
            non_flag = [t for t in toks[1:] if not t.startswith("-")]
            if non_flag:
                if _external_script_may_mutate(non_flag[0], "code", locked_root, allowed_dirs, cur_cwd, in_locked_session, depth):
                    return True
                if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in non_flag):
                    return True
            continue

        # `sqlite3`: block `.output` / `.once` / `.save` / `.backup` targeting locked_root OR opening locked DB!
        if base in ("sqlite3", "sqlite"):
            for arg in toks[1:]:
                if _arg_targets_locked(arg, locked_root, allowed_dirs, cur_cwd):
                    return True
                for sm in re.finditer(r"\.(?:output|once|save|backup|excel)\s+(['\"]?)([^'\"\n;]+)\1", arg, re.I):
                    if _arg_targets_locked(sm.group(2).strip(), locked_root, allowed_dirs, cur_cwd):
                        return True
            continue

        # `awk` / `gawk` / `mawk` file redirection
        if base in ("awk", "gawk", "mawk"):
            if _awk_may_write_locked(toks, locked_root, allowed_dirs, cur_cwd):
                return True
            continue

        # `sed` in-place edit (`-i`, `-Ei`, `-ni`, `--in-place`) AND `w <file>` write command!
        if base == "sed":
            if any(re.match(r"^-[A-Za-z]*i", t) or t.startswith("--in-place") for t in toks[1:]):
                if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in toks[1:] if not a.startswith("-")):
                    return True
            for arg in toks[1:]:
                for wm in re.finditer(r"(?:^|[;\s])w\s+(.+)$", arg):
                    if _arg_targets_locked(wm.group(1).strip(), locked_root, allowed_dirs, cur_cwd):
                        return True
            continue

        # `sort -o <out>` / `--output=<out>`
        if base == "sort":
            for i_t, t in enumerate(toks[1:], 1):
                if t == "-o" and i_t + 1 < len(toks):
                    if _arg_targets_locked(toks[i_t + 1], locked_root, allowed_dirs, cur_cwd):
                        return True
                elif t.startswith("--output="):
                    if _arg_targets_locked(t.split("=", 1)[1], locked_root, allowed_dirs, cur_cwd):
                        return True
            continue

        # `curl -o` / `-so` / `-O` / `wget -O` (handles combined short flags like `-so`!)
        if base in ("curl", "wget"):
            for i_t, t in enumerate(toks[1:], 1):
                if (t in ("-o", "-O", "--output", "--output-document") or (base == "curl" and re.match(r"^-[A-Za-z]*o$", t))) and i_t + 1 < len(toks):
                    if _arg_targets_locked(toks[i_t + 1], locked_root, allowed_dirs, cur_cwd):
                        return True
                elif t.startswith(("--output=", "--output-document=")):
                    if _arg_targets_locked(t.split("=", 1)[1], locked_root, allowed_dirs, cur_cwd):
                        return True
                elif base == "curl" and re.match(r"^-[A-Za-z]*O$", t) and cur_cwd is not None and _is_locked_target(cur_cwd, locked_root, allowed_dirs):
                    return True
            continue

        # In-place compressors (`gzip`, `gunzip`, `bzip2`, `xz`) unless `-c` / `--stdout` / `-l` / `-t`
        if base in COMPRESS_INPLACE_BINS:
            flags = {t for t in toks[1:] if t.startswith("-")}
            if not (flags & {"-c", "--stdout", "--to-stdout", "-l", "--list", "-t", "--test"}):
                if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in toks[1:] if not a.startswith("-")):
                    return True
            continue

        # `zip`: block writing archive into locked_root OR `-m` / `--move` deleting locked source files!
        if base == "zip":
            pos = [t for t in toks[1:] if not t.startswith("-")]
            moves_src = any(t in ("-m", "--move") or re.match(r"^-[A-Za-z]*m", t) for t in toks[1:])
            if moves_src and any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in pos):
                return True
            if pos and _arg_targets_locked(pos[0], locked_root, allowed_dirs, cur_cwd):
                return True
            continue

        # `unzip`: ALLOW read-only `-l` / `-p` / `-t` / `-Z`; DENY extracting into locked dir!
        if base == "unzip":
            flags = {t for t in toks[1:] if t.startswith("-")}
            if flags & {"-l", "-p", "-t", "-Z"}:
                continue
            dest_dir = cur_cwd
            for i_t, t in enumerate(toks[1:], 1):
                if t == "-d" and i_t + 1 < len(toks):
                    dest_dir = resolve_with_cwd(toks[i_t + 1], cur_cwd)
            if dest_dir is not None and _is_locked_target(dest_dir, locked_root, allowed_dirs):
                return True
            continue

        # `tar`: mutating on extract `-x` (into `-C`/cwd) OR create `-c` (into `-f <archive>` / `--file=<archive>`!)
        if base == "tar":
            is_extract = any(re.match(r"^-[A-Za-z]*x", t) or t == "--extract" for t in toks[1:])
            is_create = any(re.match(r"^-[A-Za-z]*c", t) or t == "--create" for t in toks[1:])
            if is_create:
                for i_t, t in enumerate(toks[1:], 1):
                    if (t == "-f" or t == "--file" or re.match(r"^-[A-Za-z]*f$", t)) and i_t + 1 < len(toks):
                        if _arg_targets_locked(toks[i_t + 1], locked_root, allowed_dirs, cur_cwd):
                            return True
                    elif t.startswith("--file="):
                        if _arg_targets_locked(t.split("=", 1)[1], locked_root, allowed_dirs, cur_cwd):
                            return True
            if is_extract:
                dest_dir = cur_cwd
                for i_t, t in enumerate(toks[1:], 1):
                    if t == "-C" and i_t + 1 < len(toks):
                        dest_dir = resolve_with_cwd(toks[i_t + 1], cur_cwd)
                if dest_dir is not None and _is_locked_target(dest_dir, locked_root, allowed_dirs):
                    return True
            continue

        # `cp` / `ditto` / `install` / `rsync`: check DESTINATION (AND SOURCE when `rsync --remove-source-files`!)
        if base in COPY_DEST_ONLY_BINS:
            pos = [t for t in toks[1:] if not t.startswith("-")]
            if base == "rsync" and any(t == "--remove-source-files" or t.startswith("--remove-sent-files") for t in toks[1:]):
                if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in pos):
                    return True
            t_dir = None
            for i_t, t in enumerate(toks[1:], 1):
                if t in ("-t", "--target-directory") and i_t + 1 < len(toks):
                    t_dir = toks[i_t + 1]
            dest_arg = t_dir or (pos[-1] if len(pos) >= 2 else "")
            if dest_arg and _arg_targets_locked(dest_arg, locked_root, allowed_dirs, cur_cwd):
                return True
            continue

        # `git` mutating subcommands
        if base == "git":
            git_dir = cur_cwd
            subcmd = ""
            i_g = 1
            while i_g < len(toks):
                gt = toks[i_g]
                if gt == "-C" and i_g + 1 < len(toks):
                    git_dir = resolve_with_cwd(toks[i_g + 1], cur_cwd)
                    i_g += 2
                    continue
                if gt in GIT_FLAGS_WITH_ARG:
                    i_g += 2
                    continue
                if gt.startswith("-"):
                    i_g += 1
                    continue
                subcmd = gt
                break
            if subcmd in MUTATING_GIT_SUBCMDS and git_dir is not None and _is_locked_target(git_dir, locked_root, allowed_dirs):
                return True
            continue

        # General mutating shell binaries (`rm`, `mv`, `touch`, `ln`, `chmod`, `tee`, etc.)
        if base in MUTATING_SHELL_BINS:
            pos = [t for t in toks[1:] if not t.startswith("-")]
            if base == "dd":
                for t in toks[1:]:
                    if t.startswith("of=") and _arg_targets_locked(t[3:], locked_root, allowed_dirs, cur_cwd):
                        return True
                continue
            if base == "ln":
                # Check if creating symlink INSIDE locked_root OR pointing TO locked_root!
                if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in pos):
                    return True
                continue
            if any(_arg_targets_locked(a, locked_root, allowed_dirs, cur_cwd) for a in pos):
                return True
            if not pos and cur_cwd is not None and _is_locked_target(cur_cwd, locked_root, allowed_dirs):
                return True

    # Inspect any remaining heredocs (in case multiple heredocs appeared in lines without matching segment count)
    while heredoc_idx < len(heredocs):
        _, hbody = heredocs[heredoc_idx]
        heredoc_idx += 1
        if _inline_code_may_write_locked(hbody, locked_root, allowed_dirs, cur_cwd):
            return True

    return False


def main() -> int:
    locks = load_active_locks()
    if not locks:
        return 0

    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        event = json.loads(raw)
    except Exception:
        return 0

    tool_name = str(event.get("toolName") or event.get("tool_name") or "").lower()
    session_id = str(event.get("sessionId") or event.get("session_id") or "")
    cwd_str = str(event.get("cwd") or "")
    cwd_path = Path(cwd_str).expanduser().resolve() if cwd_str else None
    truncated = bool(event.get("toolInputTruncated") or False)

    tool_input = event.get("toolInput") or event.get("tool_input") or {}
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except Exception:
            tool_input = {"raw": tool_input}
    if not isinstance(tool_input, dict):
        tool_input = {}

    session_locks = [lk for lk in locks if _lock_matches_session(lk, session_id)]
    cwd_locked = [
        lk
        for lk in locks
        if cwd_path is not None
        and _is_locked_target(cwd_path, Path(lk["locked_root"]), [Path(ad) for ad in lk.get("allowed_write_dirs", [])])
    ]

    if truncated and (session_locks or cwd_locked) and (
        tool_name in WRITE_TOOL_NAMES or tool_name in SHELL_TOOL_NAMES
    ):
        owner_lk = session_locks[0] if session_locks else cwd_locked[0]
        return deny(
            "[/audit 只读保护] 工具输入参数被截断，无法验证是否修改原论文目录，已保守拦截。",
            lk=owner_lk,
            tool_name=tool_name,
            preview="<truncated>",
        )

    # 1. File-writing/editing/image-gen tools
    if tool_name in WRITE_TOOL_NAMES:
        candidate_paths: list[str] = []
        for key in ("path", "file_path", "target_file", "Path", "filename", "output_path", "source", "destination", "dest"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                candidate_paths.append(val.strip())
        for pkey in ("patch", "input", "diff", "raw"):
            pval = tool_input.get(pkey)
            if isinstance(pval, str) and pval.strip():
                for m in re.finditer(
                    r"(?m)^(?:\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*|\*\*\*\s+Move\s+to:\s*|\+\+\+\s+(?:b/)?|---\s+(?:a/)?)(.+?)\s*$",
                    pval,
                ):
                    p_item = m.group(1).strip().strip('"').strip("'")
                    if p_item and p_item != "/dev/null":
                        candidate_paths.append(p_item)
        for val in candidate_paths:
            target = resolve_with_cwd(val, cwd_path)
            for lk in locks:
                locked_root = Path(lk["locked_root"])
                allowed_dirs = [Path(p) for p in lk.get("allowed_write_dirs", [])]
                if _is_locked_target(target, locked_root, allowed_dirs):
                    return deny(
                        f"[/audit 只读保护] 禁止通过 {tool_name} 修改已锁定原始论文目录（run={lk.get('run_id')}）内的文件：{target}。"
                        f"所有审核产物只能写入本次运行的输出目录 {allowed_dirs[0] if allowed_dirs else '_audit_output'}。",
                        lk=lk,
                        tool_name=tool_name,
                        preview=str(target),
                    )

    # 2. Shell commands
    if tool_name in SHELL_TOOL_NAMES or "command" in tool_input:
        cmd = str(tool_input.get("command") or tool_input.get("CommandLine") or tool_input.get("cmd") or "")
        if not cmd:
            return 0

        # Block bare system pip install STRICTLY within the owning audit session
        if session_locks and BARE_PIP_RE.search(cmd) and "paper_audit.py" not in cmd:
            return deny(
                "[/audit 环境守门] 当前审计会话禁止直接对系统 Python 执行裸 pip install。"
                "请使用 `paper_audit.py ensure-env` 返回的托管解释器。",
                lk=session_locks[0],
                tool_name=tool_name,
                preview=cmd,
            )

        # Official paper_audit.py commands: STRICT absolute/canonical script path + `--out` validation!
        if "paper_audit.py" in cmd:
            is_safe_off, is_attempt_off = _is_safe_official_paper_audit_cmd(cmd, locks, cwd_path)
            if is_safe_off:
                return 0
            if is_attempt_off and (
                session_locks
                or cwd_locked
                or any(_norm_case(Path(lk["locked_root"])) in _norm_case(Path(cmd)) for lk in locks)
            ):
                owner_lk = session_locks[0] if session_locks else (cwd_locked[0] if cwd_locked else locks[0])
                return deny(
                    "[/audit 只读保护] 检测到非官方路径、拼接非只读命令或越权 `--out` 的 paper_audit.py 调用，已拦截。",
                    lk=owner_lk,
                    tool_name=tool_name,
                    preview=cmd,
                )

        # Protect every actively locked root from mutating shell commands
        for lk in locks:
            locked_root = Path(lk["locked_root"])
            allowed_dirs = [Path(p) for p in lk.get("allowed_write_dirs", [])]
            in_sess = _lock_matches_session(lk, session_id)
            if _command_may_mutate_locked_root(cmd, locked_root, allowed_dirs, cwd_path, in_locked_session=in_sess):
                return deny(
                    f"[/audit 只读保护] 检测到可能修改原始论文目录（{locked_root}, run={lk.get('run_id')}）的命令，已拦截。"
                    f"请仅以只读方式读取原文件，并将输出写至本次运行输出目录 {allowed_dirs[0] if allowed_dirs else '_audit_output'}。",
                    lk=lk,
                    tool_name=tool_name,
                    preview=cmd,
                )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
