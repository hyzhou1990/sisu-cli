#!/usr/bin/env python3
"""Comprehensive regression & E2E test suite for SiSu /audit (all P0 & P1 gates).

Covers:
  - P0-01: Concurrent multi-session isolation, directory mutex, unrelated session cancel no-op
  - P0-02: PreToolUse relative-path cwd resolution, shell chain block, truncated input, session-scoped pip guard
  - P0-03: ensure-env installs FULL dependency set into fresh venv + post-install probe
  - P0-04: Interrupt partial draft NEVER overwrites official solidification_bundle.json / latest-complete.json
  - P0-05: Integrity breach blocks publish (staging only) and causes non-zero exit on export-report & unlock
  - P0-06: save-checkpoint persists run-scoped checkpoint.json consumed by on_interrupt_export.py
  - P1-01: Single-file input resolves sibling _audit_output_<stem> directory cleanly
  - P1-02: recheck-diff re-hashes live files on disk + extracts author CSV annotations
  - P1-04 / P1-16: Empty {} rejected, None rejected, unverified fallback separated, canonical IDs match across DOCX/CSV/JSON, math `2**x + 3**z` preserved
  - P1-09: Multi-group P/FDR table produces zero cross-group false positives
  - P1-10: Near-equal floats (1.234561 vs 1.234562) are NOT grouped as exact duplicates
  - P1-11: Truncated CSV explicitly reports coverage_incomplete + coverage_warnings
  - P1-12 / P1-13: Keyed lineage catches sample swaps; unkeyed multiset is 1-to-1; counts not capped at 40
  - P1-14: File classification & figure key edge cases (raw/, Fig. 1.pdf, unprocessed_counts.csv, template.csv, processed 2/)
  - P1-15: Same-basename PDFs produce distinct PNGs; panel-level n swaps caught; scientific P=1.2e-5 detected; WB PDF rendered
"""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import docx
import fitz
import openpyxl
from pptx import Presentation

TOOLS_DIR = Path(__file__).resolve().parent
ASSETS_DIR = TOOLS_DIR.parent
PAPER_AUDIT = TOOLS_DIR / "paper_audit.py"
PRE_HOOK = ASSETS_DIR / "hooks" / "pre_tool_guard.py"
POST_HOOK = ASSETS_DIR / "hooks" / "post_tool_verify.py"
INT_HOOK = ASSETS_DIR / "hooks" / "on_interrupt_export.py"

spec = importlib.util.spec_from_file_location("paper_audit", PAPER_AUDIT)
assert spec and spec.loader
pa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pa)


class TestPaperAuditRegressionGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.sisu_home = self.base / "fake_sisu_home"
        (self.sisu_home / "tools" / "paper_audit").mkdir(parents=True)
        (self.sisu_home / "tools" / "paper_audit" / "paper_audit.py").write_text(
            PAPER_AUDIT.read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.env = {**os.environ, "SISU_HOME": str(self.sisu_home)}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PAPER_AUDIT), *args],
            capture_output=True,
            text=True,
            env=self.env,
        )

    def _run_hook(self, script: Path, payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            env=self.env,
        )

    # ------------------------------------------------------------------
    # P0-01 & P0-02: Multi-session isolation, mutex, session-scoped hooks
    # ------------------------------------------------------------------
    def test_p0_concurrent_locks_isolation_and_pre_hook(self) -> None:
        dir_a = self.base / "paperA"
        dir_b = self.base / "paperB"
        dir_a.mkdir()
        dir_b.mkdir()
        (dir_a / "a.csv").write_text("x,y\n1,2.3456\n", encoding="utf-8")
        (dir_b / "b.csv").write_text("x,y\n1,3.4567\n", encoding="utf-8")

        inv_a = json.loads(
            self._run_tool("inventory", "--root", str(dir_a), "--run-id", "runA", "--session-id", "sessA").stdout
        )
        inv_b = json.loads(
            self._run_tool("inventory", "--root", str(dir_b), "--run-id", "runB", "--session-id", "sessB").stdout
        )
        self.assertTrue(inv_a["ok"])
        self.assertTrue(inv_b["ok"])

        # Same-directory mutex rejects a concurrent run on paperA
        dup_a = self._run_tool("inventory", "--root", str(dir_a), "--run-id", "runA2", "--session-id", "sessA2")
        self.assertEqual(dup_a.returncode, 3)
        self.assertFalse(json.loads(dup_a.stdout)["ok"])

        # PreToolUse: relative write resolved via cwd inside locked paperA -> DENIED
        r_rel = self._run_hook(
            PRE_HOOK,
            {"sessionId": "sessA", "cwd": str(dir_a), "toolName": "write_file", "toolInput": {"path": "a.csv"}},
        )
        self.assertEqual(r_rel.returncode, 2)
        self.assertEqual(json.loads(r_rel.stdout)["decision"], "deny")

        # PreToolUse: chained paper_audit.py && rm -> DENIED
        r_chain = self._run_hook(
            PRE_HOOK,
            {
                "sessionId": "sessA",
                "cwd": str(dir_a),
                "toolName": "run_terminal_command",
                "toolInput": {"command": f"python3 paper_audit.py scan && rm -f {dir_a}/a.csv"},
            },
        )
        self.assertEqual(r_chain.returncode, 2)

        # PreToolUse: truncated input in owning audit session -> DENIED conservatively
        r_trunc = self._run_hook(
            PRE_HOOK,
            {
                "sessionId": "sessA",
                "cwd": str(dir_a),
                "toolName": "write_file",
                "toolInputTruncated": True,
                "toolInput": {},
            },
        )
        self.assertEqual(r_trunc.returncode, 2)

        # PreToolUse: bare pip install in owning sessA -> DENIED; in UNRELATED sessC -> ALLOWED!
        r_pip_a = self._run_hook(
            PRE_HOOK,
            {"sessionId": "sessA", "cwd": "/tmp", "toolName": "run_terminal_command", "toolInput": {"command": "pip install foo"}},
        )
        self.assertEqual(r_pip_a.returncode, 2)
        r_pip_c = self._run_hook(
            PRE_HOOK,
            {"sessionId": "sessC", "cwd": "/tmp", "toolName": "run_terminal_command", "toolInput": {"command": "pip install foo"}},
        )
        self.assertEqual(r_pip_c.returncode, 0)

        # Unrelated sessionC cancelling does NOT touch runB's lock or create partial draft!
        r_int_c = self._run_hook(INT_HOOK, {"event": "StopCancelled", "sessionId": "sessC", "cwd": "/tmp"})
        self.assertEqual(r_int_c.returncode, 0)
        self.assertTrue(Path(inv_b["lock_path"]).exists())
        self.assertFalse((Path(inv_b["out_dir"]) / "solidification_bundle.partial.json").exists())

        # Unlocking runA deletes ONLY runA's lock; runB's lock remains intact
        r_unl_a = self._run_tool("unlock", "--run-id", "runA", "--manifest", inv_a["manifest_path"])
        self.assertEqual(r_unl_a.returncode, 0)
        self.assertFalse(Path(inv_a["lock_path"]).exists())
        self.assertTrue(Path(inv_b["lock_path"]).exists())

        # Clean up runB
        self._run_tool("unlock", "--run-id", "runB", "--manifest", inv_b["manifest_path"])

    # ------------------------------------------------------------------
    # P0-03: ensure-env installs ALL deps in new venv + verifies imports
    # ------------------------------------------------------------------
    def test_p0_ensure_env_installs_full_deps_in_new_venv(self) -> None:
        fake_venv = self.base / "new_venv"
        fake_py = fake_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        captured_cmds: list[list[str]] = []

        probe_calls = {"n": 0}

        def fake_probe(py_bin: str) -> dict[str, bool]:
            probe_calls["n"] += 1
            if str(fake_py) in py_bin:
                # Before pip install: fresh empty venv has NONE of the 6 modules; after pip install: all True
                if not any("install" in c for c in captured_cmds):
                    return {m: False for m in pa.REQUIRED_IMPORTS}
                return {m: True for m in pa.REQUIRED_IMPORTS}
            # System python has 4 modules, missing only xlrd & fitz
            return {"openpyxl": True, "xlrd": False, "fitz": False, "docx": True, "scipy": True, "pptx": True}

        def fake_run(cmd: list[str], **kwargs):
            captured_cmds.append(cmd)
            if "venv" in cmd:
                fake_py.parent.mkdir(parents=True, exist_ok=True)
                fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        args = mock.MagicMock(check_only=False, venv_dir=str(fake_venv))
        buf = io.StringIO()
        with (
            mock.patch.object(pa, "_probe_python_imports", side_effect=fake_probe),
            mock.patch.object(pa.subprocess, "run", side_effect=fake_run),
            redirect_stdout(buf),
        ):
            rc = pa.cmd_ensure_env(args)

        self.assertEqual(rc, 0, buf.getvalue())
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertTrue(out["bootstrapped"])
        # Must install ALL 6 packages into the fresh venv, not just ["xlrd", "pymupdf"]!
        self.assertEqual(set(out["installed"]), set(pa.REQUIRED_IMPORTS.values()))

    # ------------------------------------------------------------------
    # P0-04, P0-05, P0-06: Transactional export, integrity failure, interrupt isolation
    # ------------------------------------------------------------------
    def test_p0_integrity_gate_partial_isolation_and_checkpoint_recovery(self) -> None:
        paper = self.base / "paper_tx"
        paper.mkdir()
        src_file = paper / "Source Data Fig 1.csv"
        src_file.write_text("Sample,Val\nS1,12.3456\nS2,15.6789\n", encoding="utf-8")

        # Round 1: clean complete run
        inv1 = json.loads(
            self._run_tool("inventory", "--root", str(paper), "--run-id", "run1", "--session-id", "sess1").stdout
        )
        self.assertEqual(self._run_tool("scan", "--manifest", inv1["manifest_path"]).returncode, 0)
        out_dir = Path(inv1["out_dir"])
        run1_dir = Path(inv1["run_dir"])

        f1_src = self.base / "f1.json"
        f1_src.write_text(
            json.dumps(
                {
                    "run_id": "run1",
                    "title": "Official Round 1",
                    "audit_completed": True,
                    "findings": [
                        {
                            "severity": "高",
                            "verdict": "确认错误",
                            "verification_status": "verified",
                            "category": "公式核对",
                            "location": "Source Data Fig 1.csv / B2",
                            "original_value": "y = 2**x + 3**z",
                            "description": "**公式** 与数值不符",
                            "evidence": "复算 y = 2**x + 3**z 应为 17",
                            "suggestion": "修正公式",
                        },
                        {
                            "severity": "低",
                            "verdict": "无法核实",
                            "verification_status": "verified",
                            "category": "原始图",
                            "location": "Fig 1 / OLE",
                            "original_value": "N/A",
                            "description": "Prism OLE 无法解包",
                            "evidence": "压缩嵌入对象",
                            "suggestion": "补充原文件",
                        },
                    ],
                    "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，发现明确错误或不一致", "note": "ok"}],
                    "passed_controls": ["SHA-256 一致"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # Save checkpoint + export official report
        r_ckpt = self._run_tool("save-checkpoint", "--run-dir", str(run1_dir), "--run-id", "run1", "--phase", "Export", "--input", str(f1_src))
        self.assertEqual(r_ckpt.returncode, 0)
        r_exp1 = self._run_tool(
            "export-report",
            "--findings",
            str(run1_dir / "checkpoint.json"),
            "--manifest",
            inv1["manifest_path"],
            "--out-dir",
            str(out_dir),
            "--clean",
        )
        self.assertEqual(r_exp1.returncode, 0, r_exp1.stdout)
        exp1 = json.loads(r_exp1.stdout)
        self.assertTrue(exp1["published"])
        self.assertTrue(exp1["integrity_ok"])

        # Verify P1-16: canonical IDs identical across Bundle, CSV, and DOCX + math formula preserved!
        bundle1 = json.loads((out_dir / "solidification_bundle.json").read_text(encoding="utf-8"))
        self.assertEqual([f["id"] for f in bundle1["findings"]], ["A-01", "P-01"])
        with (out_dir / "核查发现清单.csv").open("r", encoding="utf-8-sig") as fh:
            csv_rows = list(csv.DictReader(fh))
        self.assertEqual([r["疑点编号"] for r in csv_rows], ["A-01", "P-01"])
        self.assertIn("2**x + 3**z", csv_rows[0]["原始数值或原文内容"])
        self.assertIn("2**x + 3**z", csv_rows[0]["证据及独立计算过程"])
        d1 = docx.Document(out_dir / "论文数据固化核查报告.docx")
        all_docx_text = "\n".join(p.text for p in d1.paragraphs) + "\n" + "\n".join(
            c.text for t in d1.tables for row in t.rows for c in row.cells
        )
        self.assertIn("2**x + 3**z", all_docx_text)
        self.assertIn("A-01", all_docx_text)
        self.assertIn("P-01", all_docx_text)
        self.assertNotIn("**公式**", all_docx_text)

        self.assertEqual(self._run_tool("unlock", "--run-id", "run1", "--manifest", inv1["manifest_path"]).returncode, 0)

        # Round 2: Start run2, save Phase 2 checkpoint, then simulate StopCancelled -> MUST NOT overwrite official bundle!
        inv2 = json.loads(
            self._run_tool("inventory", "--root", str(paper), "--run-id", "run2", "--session-id", "sess2").stdout
        )
        run2_dir = Path(inv2["run_dir"])
        p2_src = self.base / "p2.json"
        p2_src.write_text(
            json.dumps(
                {
                    "title": "Run 2 Phase 2",
                    "findings": [
                        {
                            "severity": "中",
                            "verdict": "确认错误",
                            "category": "初筛",
                            "location": "Source Data Fig 1.csv / B3",
                            "original_value": "15.6789",
                            "description": "待复核候选",
                            "evidence": "初筛异常",
                            "suggestion": "复核",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self._run_tool("save-checkpoint", "--run-dir", str(run2_dir), "--run-id", "run2", "--phase", "Parallel Audit", "--input", str(p2_src))

        r_int2 = self._run_hook(INT_HOOK, {"event": "StopCancelled", "sessionId": "sess2", "cwd": str(paper)})
        self.assertEqual(r_int2.returncode, 0)
        # Official bundle from Round 1 is 100% UNTOUCHED!
        bundle_still_r1 = json.loads((out_dir / "solidification_bundle.json").read_text(encoding="utf-8"))
        self.assertEqual(bundle_still_r1["run_id"], "run1")
        self.assertFalse(bundle_still_r1["partial"])
        # Partial bundle has run2's checkpoint as unverified candidate (NOT confirmed!)
        partial_b = json.loads((out_dir / "solidification_bundle.partial.json").read_text(encoding="utf-8"))
        self.assertEqual(partial_b["run_id"], "run2")
        self.assertTrue(partial_b["partial"])
        self.assertEqual(partial_b["counts"]["confirmed"], 0)
        self.assertEqual(partial_b["counts"]["unverified_candidates"], 1)
        self.assertFalse(Path(inv2["lock_path"]).exists())

        # Round 3: Mutate original file mid-audit -> export-report MUST fail (rc=2, published=false) & unlock MUST exit non-zero!
        inv3 = json.loads(
            self._run_tool("inventory", "--root", str(paper), "--run-id", "run3", "--session-id", "sess3").stdout
        )
        self.assertEqual(self._run_tool("scan", "--manifest", inv3["manifest_path"]).returncode, 0)
        f3_src = self.base / "f3.json"
        f3_obj = json.loads(f1_src.read_text(encoding="utf-8"))
        f3_obj["run_id"] = "run3"
        f3_obj["manifest_fingerprint"] = inv3["manifest_fingerprint"]
        f3_obj["manifest_revision"] = 0
        f3_src.write_text(json.dumps(f3_obj, ensure_ascii=False), encoding="utf-8")
        src_file.write_text("Sample,Val\nS1,999.999\nS2,15.6789\n", encoding="utf-8")
        r_exp3 = self._run_tool(
            "export-report",
            "--findings",
            str(f3_src),
            "--manifest",
            inv3["manifest_path"],
            "--out-dir",
            str(out_dir),
            "--clean",
        )
        self.assertEqual(r_exp3.returncode, 2)
        exp3 = json.loads(r_exp3.stdout)
        self.assertFalse(exp3["ok"])
        self.assertFalse(exp3["integrity_ok"])
        self.assertFalse(exp3["published"])
        # Official bundle STILL belongs to clean run1!
        self.assertEqual(json.loads((out_dir / "solidification_bundle.json").read_text(encoding="utf-8"))["run_id"], "run1")

        r_unl3 = self._run_tool("unlock", "--run-id", "run3", "--manifest", inv3["manifest_path"])
        self.assertEqual(r_unl3.returncode, 2)
        unl3 = json.loads(r_unl3.stdout)
        self.assertTrue(unl3["released"])
        self.assertFalse(unl3["integrity_ok"])

    # ------------------------------------------------------------------
    # P1-01, P1-09, P1-10, P1-11, P1-14, P1-16: Classification, scan, validation
    # ------------------------------------------------------------------
    def test_p1_single_file_classification_fdr_exact_dup_truncation_and_validation(self) -> None:
        # P1-14: Classification & figure key edge cases
        self.assertEqual(pa.classify_file("raw/mouse.csv"), "raw_instrument")
        self.assertEqual(pa.classify_file("set/raw/mouse.csv"), "raw_instrument")
        self.assertEqual(pa.classify_file("Fig. 1.pdf"), "figures")
        self.assertEqual(pa.classify_file("unprocessed_counts.csv"), "source_data")
        self.assertEqual(pa.classify_file("template.csv"), "source_data")
        self.assertEqual(pa._extract_fig_key("processed 2/fig6.xlsx"), "Fig 6")

        # P1-01: Single-file input resolves sibling output dir cleanly
        single_dir = self.base / "single_dir"
        single_dir.mkdir()
        single_doc = single_dir / "manuscript.docx"
        d = docx.Document()
        d.add_paragraph("Single manuscript test n = 5.")
        d.save(single_doc)
        r_single = self._run_tool("inventory", "--root", str(single_doc), "--no-lock")
        self.assertEqual(r_single.returncode, 0, r_single.stdout + r_single.stderr)
        s_inv = json.loads(r_single.stdout)
        self.assertEqual(Path(s_inv["out_dir"]).parent, single_dir.resolve())
        self.assertEqual(s_inv["file_count"], 1)

        # P1-09 (multi-group P/FDR no Cartesian false positive) + P1-10 (1.234561 != 1.234562) + P1-11 (truncation)
        scan_dir = self.base / "scan_edge"
        scan_dir.mkdir()
        (scan_dir / "A.csv").write_text(
            "A_P_val,A_FDR,B_P_val,B_FDR,Val\n0.8,0.9,0.001,0.01,1.234561\n", encoding="utf-8"
        )
        (scan_dir / "B.csv").write_text("Val\n1.234562\n", encoding="utf-8")

        inv_s = json.loads(self._run_tool("inventory", "--root", str(scan_dir), "--no-lock").stdout)
        scan_res = json.loads(self._run_tool("scan", "--manifest", inv_s["manifest_path"]).stdout)
        self.assertEqual(scan_res["highlights"]["fdr_lt_p_violations"], 0)
        self.assertEqual(scan_res["highlights"]["cross_sheet_exact_duplicates"], 0)

        # P1-11: Explicit CSV truncation warning when row count exceeds MAX_CSV_ROWS
        big_csv = scan_dir / "big.csv"
        with big_csv.open("w", encoding="utf-8") as fh:
            fh.write("x,y\n")
            for i in range(15):
                fh.write(f"{i},{i + 0.1234}\n")
        with mock.patch.object(pa, "MAX_CSV_ROWS", 10):
            sheets, _, _, warns = pa._read_excel_sheets(big_csv)
        self.assertEqual(sheets[0]["status"], "truncated")
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]["total_rows"], 16)

        # P1-16: Empty {} and None location/evidence MUST be rejected!
        empty_p = self.base / "empty.json"
        empty_p.write_text("{}", encoding="utf-8")
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(empty_p), "--manifest", inv_s["manifest_path"], "--out-dir", inv_s["out_dir"]).returncode,
            2,
        )
        none_p = self.base / "none_ev.json"
        none_p.write_text(
            json.dumps({"audit_completed": True, "findings": [{"verdict": "确认错误", "location": None, "evidence": None}]}),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(none_p), "--manifest", inv_s["manifest_path"], "--out-dir", inv_s["out_dir"]).returncode,
            2,
        )

    # ------------------------------------------------------------------
    # P1-12, P1-13, P1-15, P1-02: Keyed lineage, >40 counts, collision-free figures, live recheck
    # ------------------------------------------------------------------
    def test_p1_lineage_sample_swap_multiset_counts_figures_and_live_recheck(self) -> None:
        # P1-12: Unkeyed multiset 1-to-1 does NOT return 100% on [21.963, 21.963] vs [21.963]
        mres = pa._reconcile_multiset_1to1(
            [{"value": 21.963}, {"value": 21.963}],
            [{"value": 21.963}],
        )
        self.assertEqual(mres["alignment_mode"], "unkeyed_multiset_candidate_only")
        self.assertEqual(mres["exact_match_rate"], 0.5)
        self.assertEqual(mres["unmatched_left_count"], 1)

        # P1-13: 50 factor-of-100 mismatches report true count 50 (not capped at 40!)
        left50 = [{"value": round(0.15 + i * 0.01, 4)} for i in range(50)]
        right50 = [{"value": round((0.15 + i * 0.01) * 100.0, 4)} for i in range(50)]
        r50 = pa._reconcile_multiset_1to1(left50, right50)
        self.assertEqual(r50["factor100_mismatch_count"], 50)
        self.assertEqual(len(r50["factor100_mismatches"]), 40)

        # P1-12: Keyed lineage catches sample swap ([S1=21.963, S2=25.124] vs [S1=25.124, S2=21.963]) + preserves 0.0034/6/100
        v2 = self.base / "v2_edge"
        (v2 / "figure 6" / "raw").mkdir(parents=True)
        (v2 / "figure 6" / "processed").mkdir(parents=True)
        (v2 / "figure 6" / "raw" / "flowjo_6.csv").write_text(
            "Sample,Pct,SmallP,Count\nS1,21.963,0.0034,6\nS2,25.124,0.0219,100\n", encoding="utf-8"
        )
        (v2 / "figure 6" / "processed" / "proc_6.csv").write_text(
            "Sample,Pct,SmallP,Count\nS1,25.124,0.0034,6\nS2,21.963,0.0219,100\n", encoding="utf-8"
        )

        # P1-15: Two PDFs with same basename in subdirs + panel-level n swap + scientific P=1.2e-5 + WB PDF
        (v2 / "a").mkdir()
        (v2 / "b").mkdir()
        p1 = fitz.open()
        p1.new_page().insert_text((72, 72), "Fig. 1a (n = 5), Fig. 1b (n = 10). P = 1.2e-5")
        p1.save(v2 / "a" / "Fig1.pdf")
        p1.close()
        p2 = fitz.open()
        p2.new_page().insert_text((72, 72), "Fig. 2 (n = 6). P < 0.0001")
        p2.save(v2 / "b" / "Fig1.pdf")
        p2.close()
        wbp = fitz.open()
        wbp.new_page().insert_text((72, 72), "Fig. 2 Unprocessed western blot 42 kDa")
        wbp.save(v2 / "Fig 2 Unprocessed western blots.pdf")
        wbp.close()
        prs = Presentation()
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = "Legends"
        s.placeholders[1].text = "Fig. 1a (n = 10), Fig. 1b (n = 5)."
        prs.save(v2 / "Slides.pptx")

        inv = json.loads(self._run_tool("inventory", "--root", str(v2), "--no-lock").stdout)
        lin = json.loads(self._run_tool("lineage", "--manifest", inv["manifest_path"]).stdout)
        lin_detail = json.loads(Path(lin["lineage_report_path"]).read_text(encoding="utf-8"))
        c12 = lin_detail["figure_groups"]["Fig 6"]["raw_vs_processed"]
        self.assertEqual(c12["alignment_mode"], "keyed_sample_metric_1to1")
        self.assertEqual(c12["value_mismatch_count"], 2)  # S1 & S2 Pct swap caught!
        self.assertEqual(c12["exact_match_count"], 4)  # SmallP (0.0034, 0.0219) & Count (6, 100) preserved & matched!

        fig = json.loads(self._run_tool("figures", "--manifest", inv["manifest_path"], "--dpi", "100").stdout)
        fig_detail = json.loads(Path(fig["figures_index_path"]).read_text(encoding="utf-8"))
        render_paths = [
            pg["render_png"]
            for pdf_entry in fig_detail["pdf_figures"]
            for pg in pdf_entry["figure_pages"]
            if pg.get("render_png")
        ]
        # Distinct PNG paths for a/Fig1.pdf and b/Fig1.pdf (zero overwrite!)
        self.assertEqual(len(render_paths), 2)
        self.assertEqual(len(set(render_paths)), 2)
        # Scientific P = 1.2e-5 extracted!
        all_pvals = [pv for pe in fig_detail["pdf_figures"] for pg in pe["figure_pages"] for pv in pg["printed_p_values"]]
        self.assertTrue(any("1.2e-5" in pv for pv in all_pvals), all_pvals)
        # Panel-level n swap (Fig 1a & Fig 1b) BOTH caught!
        mismatch_figs = {m["figure"] for m in fig_detail["pptx_pdf_n_mismatches"]}
        self.assertEqual(mismatch_figs, {"Fig 1a", "Fig 1b"})
        # WB PDF rendered
        self.assertTrue(fig_detail["western_blot_raw"][0]["page_labels"][0]["render_png"])

        # P1-02: recheck-diff detects live file edit WITHOUT re-running inventory!
        (v2 / "figure 6" / "processed" / "proc_6.csv").write_text(
            "Sample,Pct,SmallP,Count\nS1,21.963,0.0034,6\nS2,25.124,0.0219,100\n", encoding="utf-8"
        )
        r_rec = self._run_tool(
            "recheck-diff",
            "--manifest",
            inv["manifest_path"],
            "--prev-bundle",
            inv["manifest_path"],
        )
        self.assertEqual(r_rec.returncode, 0, r_rec.stdout)
        rec = json.loads(r_rec.stdout)
        self.assertEqual(rec["modified_count"], 1)

    # ------------------------------------------------------------------
    # Round-3 Gate 1: Real multi-process mutex race, duplicate run_id, token,
    # unbound lock isolation, same-dir cross-session pip, chained shell deny
    # ------------------------------------------------------------------
    def test_r3_gate1_real_multiprocess_mutex_and_hook_boundaries(self) -> None:
        paper = self.base / "paper_race"
        paper.mkdir()
        (paper / "data.csv").write_text("a,b\n1,2.5\n", encoding="utf-8")

        # 4 real OS processes race on the exact same directory simultaneously
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    str(PAPER_AUDIT),
                    "inventory",
                    "--root",
                    str(paper),
                    "--run-id",
                    f"race-{i}",
                    "--session-id",
                    f"sess-{i}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self.env,
            )
            for i in range(4)
        ]
        results = [(p.wait(), p.communicate()) for p in procs]
        winners = [json.loads(out) for rc, (out, _) in results if rc == 0]
        losers = [rc for rc, _ in results if rc != 0]
        self.assertEqual(len(winners), 1, f"Expected exactly 1 winner, got {results}")
        self.assertEqual(losers, [3, 3, 3])
        win = winners[0]

        # Same-dir different session pip install MUST be allowed (R2-P0-02)
        r_pip_other = self._run_hook(
            PRE_HOOK,
            {
                "sessionId": "different-session",
                "cwd": str(paper),
                "toolName": "run_terminal_command",
                "toolInput": {"command": "pip install requests"},
            },
        )
        self.assertEqual(r_pip_other.returncode, 0, r_pip_other.stdout)

        # Chained paper_audit.py command MUST be denied immediately (no fallthrough!)
        r_chain_benign = self._run_hook(
            PRE_HOOK,
            {
                "sessionId": f"sess-{win['run_id'].split('-')[1]}",
                "cwd": str(paper),
                "toolName": "run_terminal_command",
                "toolInput": {"command": f"python3 paper_audit.py scan --manifest x && echo hi"},
            },
        )
        self.assertEqual(r_chain_benign.returncode, 2)

        # Mutating command mixing locked root AND allowed_write_dir MUST STILL be denied!
        r_mixed = self._run_hook(
            PRE_HOOK,
            {
                "sessionId": f"sess-{win['run_id'].split('-')[1]}",
                "cwd": str(paper),
                "toolName": "run_terminal_command",
                "toolInput": {"command": f"rm -f {paper}/data.csv && echo ok > {win['out_dir']}/ok.txt"},
            },
        )
        self.assertEqual(r_mixed.returncode, 2)

        # Wrong lock_token MUST be rejected on unlock
        r_bad_tok = self._run_tool(
            "unlock", "--run-id", win["run_id"], "--manifest", win["manifest_path"], "--lock-token", "wrong-token"
        )
        self.assertEqual(r_bad_tok.returncode, 2)
        self.assertTrue(Path(win["lock_path"]).exists())

        # Valid unlock with token succeeds
        r_ok_unl = self._run_tool(
            "unlock", "--run-id", win["run_id"], "--manifest", win["manifest_path"], "--lock-token", win["lock_token"]
        )
        self.assertEqual(r_ok_unl.returncode, 0)
        self.assertFalse(Path(win["lock_path"]).exists())

        # Duplicate run_id MUST be rejected even after previous run unlocked!
        r_dup_rid = self._run_tool("inventory", "--root", str(paper), "--run-id", win["run_id"], "--session-id", "sessX")
        self.assertEqual(r_dup_rid.returncode, 3)

        # Unbound lock (no session_id) MUST NOT be cancelled by another session in same cwd (R2-P0-01)
        inv_unbound = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "run-unbound").stdout)
        self.assertTrue(inv_unbound["ok"])
        r_int_other = self._run_hook(
            INT_HOOK, {"event": "StopCancelled", "sessionId": "some-other-session", "cwd": str(paper)}
        )
        self.assertEqual(r_int_other.returncode, 0)
        self.assertTrue(Path(inv_unbound["lock_path"]).exists())
        self._run_tool("unlock", "--run-id", "run-unbound", "--manifest", inv_unbound["manifest_path"])

    # ------------------------------------------------------------------
    # Round-3 Gate 2: Post-staging integrity check (mid-DOCX mutation) +
    # transactional convenience rollback on os.replace failure (R2-P0-03)
    # ------------------------------------------------------------------
    def test_r3_gate2_post_staging_integrity_and_atomic_publish_rollback(self) -> None:
        paper = self.base / "paper_atomic"
        paper.mkdir()
        orig = paper / "Source Data Fig 1.csv"
        orig.write_text("Sample,Val\nS1,10.5\nS2,20.5\n", encoding="utf-8")

        def _write_findings(path: Path, run_id: str, title: str, mfp: str) -> None:
            path.write_text(
                json.dumps(
                    {
                        "run_id": run_id,
                        "manifest_fingerprint": mfp,
                        "manifest_revision": 0,
                        "title": title,
                        "audit_completed": True,
                        "findings": [
                            {
                                "severity": "高",
                                "verdict": "确认错误",
                                "verification_status": "verified",
                                "category": "数值",
                                "location": "Source Data Fig 1.csv / B2",
                                "original_value": "10.5",
                                "description": f"Error for {title}",
                                "evidence": "recomputed 11.0",
                                "suggestion": "fix",
                            }
                        ],
                        "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，发现明确错误或不一致", "note": "ok"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        # 1. Clean Round 1 publish
        inv1 = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r-v1", "--no-lock").stdout)
        self.assertEqual(self._run_tool("scan", "--manifest", inv1["manifest_path"]).returncode, 0)
        out_dir = Path(inv1["out_dir"])
        f1 = self.base / "f_v1.json"
        _write_findings(f1, "r-v1", "Release V1", inv1["manifest_fingerprint"])
        r1 = self._run_tool("export-report", "--findings", str(f1), "--manifest", inv1["manifest_path"], "--out-dir", str(out_dir), "--clean")
        self.assertEqual(r1.returncode, 0, r1.stdout)

        v1_docx = (out_dir / "论文数据固化核查报告.docx").read_bytes()
        v1_csv = (out_dir / "核查发现清单.csv").read_bytes()
        v1_bundle = (out_dir / "solidification_bundle.json").read_bytes()
        v1_ptr = (out_dir / "latest-complete.json").read_bytes()

        # 2. Fault Injection A: mutate original file DURING Document.save() -> MUST fail post-staging integrity!
        inv2 = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r-v2-mut", "--no-lock").stdout)
        self.assertEqual(self._run_tool("scan", "--manifest", inv2["manifest_path"]).returncode, 0)
        f2 = self.base / "f_v2.json"
        _write_findings(f2, "r-v2-mut", "Release V2 Mutated", inv2["manifest_fingerprint"])

        real_save = docx.document.Document.save

        def mutating_save(doc_self, path_or_stream):
            real_save(doc_self, path_or_stream)
            orig.write_text("Sample,Val\nS1,999.9\nS2,20.5\n", encoding="utf-8")

        args_mut = mock.MagicMock(
            findings=str(f2),
            manifest=inv2["manifest_path"],
            out_dir=str(out_dir),
            title="",
            clean=True,
            partial=False,
            skip_rehash=False,
            interrupt=False,
        )
        buf_mut = io.StringIO()
        with mock.patch.object(docx.document.Document, "save", autospec=True, side_effect=mutating_save), redirect_stdout(buf_mut):
            rc_mut = pa.cmd_export_report(args_mut)
        self.assertEqual(rc_mut, 2, buf_mut.getvalue())
        res_mut = json.loads(buf_mut.getvalue())
        self.assertFalse(res_mut["published"])
        self.assertFalse(res_mut["integrity_ok"])
        # Official V1 triad + pointer MUST be 100% intact!
        self.assertEqual((out_dir / "论文数据固化核查报告.docx").read_bytes(), v1_docx)
        self.assertEqual((out_dir / "核查发现清单.csv").read_bytes(), v1_csv)
        self.assertEqual((out_dir / "solidification_bundle.json").read_bytes(), v1_bundle)
        self.assertEqual((out_dir / "latest-complete.json").read_bytes(), v1_ptr)

        # 3. Fault Injection B: os.replace fails on CSV convenience copy (after DOCX already replaced!) -> MUST ROLL BACK!
        orig.write_text("Sample,Val\nS1,10.5\nS2,20.5\n", encoding="utf-8")
        inv3 = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r-v3-rb", "--no-lock").stdout)
        self.assertEqual(self._run_tool("scan", "--manifest", inv3["manifest_path"]).returncode, 0)
        f3 = self.base / "f_v3.json"
        _write_findings(f3, "r-v3-rb", "Release V3 Rollback", inv3["manifest_fingerprint"])

        real_replace = os.replace

        def failing_csv_replace(src, dst):
            if str(dst).endswith("核查发现清单.csv") and ".pubtmp" in str(src):
                raise OSError("simulated disk error on CSV replace")
            return real_replace(src, dst)

        args_rb = mock.MagicMock(
            findings=str(f3),
            manifest=inv3["manifest_path"],
            out_dir=str(out_dir),
            title="",
            clean=True,
            partial=False,
            skip_rehash=False,
            interrupt=False,
        )
        buf_rb = io.StringIO()
        with mock.patch.object(pa.os, "replace", side_effect=failing_csv_replace), redirect_stdout(buf_rb):
            rc_rb = pa.cmd_export_report(args_rb)
        self.assertEqual(rc_rb, 2, buf_rb.getvalue())
        res_rb = json.loads(buf_rb.getvalue())
        self.assertFalse(res_rb["published"])
        # ALL FOUR files MUST still match V1 identically (NO mixed DOCX V3 + CSV V1!)
        self.assertEqual((out_dir / "论文数据固化核查报告.docx").read_bytes(), v1_docx)
        self.assertEqual((out_dir / "核查发现清单.csv").read_bytes(), v1_csv)
        self.assertEqual((out_dir / "solidification_bundle.json").read_bytes(), v1_bundle)
        self.assertEqual((out_dir / "latest-complete.json").read_bytes(), v1_ptr)

    # ------------------------------------------------------------------
    # Round-3 Gate 3: Cross-run checkpoint rejection, strict official gate,
    # fallback force-unverified, and interrupt preserving author-filled draft CSV
    # ------------------------------------------------------------------
    def test_r3_gate3_cross_run_rejection_strict_official_and_draft_preservation(self) -> None:
        paper = self.base / "paper_ckpt"
        paper.mkdir()
        (paper / "s.csv").write_text("x,y\n1,2.345\n", encoding="utf-8")

        inv = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "run-main", "--session-id", "sess-main").stdout)
        run_dir = Path(inv["run_dir"])
        out_dir = Path(inv["out_dir"])

        # Cross-run save-checkpoint MUST be rejected (rc=2)
        wrong_ckpt = self.base / "wrong_ckpt.json"
        wrong_ckpt.write_text(json.dumps({"run_id": "run-other", "findings": []}), encoding="utf-8")
        r_bad_ckpt = self._run_tool("save-checkpoint", "--run-dir", str(run_dir), "--run-id", "run-main", "--phase", "Parallel Audit", "--input", str(wrong_ckpt))
        self.assertEqual(r_bad_ckpt.returncode, 2)

        # Cross-run export-report MUST be rejected (rc=2)
        wrong_exp = self.base / "wrong_exp.json"
        wrong_exp.write_text(
            json.dumps({
                "run_id": "run-other",
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "Fig 1", "source_files": "s.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
            }),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(wrong_exp), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir)).returncode,
            2,
        )

        # Official export MUST reject audit_completed=False AND empty coverage AND unverified findings
        incomplete_exp = self.base / "inc_exp.json"
        incomplete_exp.write_text(
            json.dumps({
                "run_id": "run-main",
                "audit_completed": False,
                "findings": [{"verdict": "确认错误", "location": "s.csv/A1", "evidence": "bad"}],
                "coverage": [{"item": "Fig 1", "source_files": "s.csv", "status": "已核查，发现明确错误或不一致", "note": "x"}],
            }),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(incomplete_exp), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir)).returncode,
            2,
        )
        nocov_exp = self.base / "nocov_exp.json"
        nocov_exp.write_text(json.dumps({"run_id": "run-main", "audit_completed": True, "findings": [], "coverage": []}), encoding="utf-8")
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(nocov_exp), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir)).returncode,
            2,
        )

        # Fallback forces unverified EVEN IF finding explicitly sets verification_status='verified'!
        norm = pa._normalize_finding_ids(
            [{"verdict": "确认错误", "verification_status": "verified", "location": "x", "evidence": "y"}],
            unverified_fallback=True,
        )
        self.assertEqual(norm[0]["verification_status"], "unverified")
        self.assertEqual(norm[0]["id"], "U-01")

        # Author-filled draft CSV MUST NOT be lost when StopCancelled fires!
        draft_payload = self.base / "draft_p.json"
        draft_payload.write_text(
            json.dumps({
                "run_id": "run-main",
                "audit_completed": False,
                "unverified_fallback": False,
                "findings": [
                    {
                        "id": "A-01",
                        "severity": "高",
                        "verdict": "确认错误",
                        "verification_status": "verified",
                        "location": "s.csv / B2",
                        "original_value": "2.345",
                        "description": "待作者确认",
                        "evidence": "计算值 2.500",
                        "suggestion": "核实",
                    }
                ],
                "coverage": [{"item": "s.csv", "source_files": "s.csv", "status": "部分核查", "note": "draft"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("save-checkpoint", "--run-dir", str(run_dir), "--run-id", "run-main", "--phase", "Cross-Verify", "--input", str(draft_payload)).returncode,
            0,
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(run_dir / "checkpoint.json"), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--partial", "--clean").returncode,
            0,
        )
        draft_csv = out_dir / "核查发现清单_阶段性草稿.csv"
        txt = draft_csv.read_text(encoding="utf-8-sig")
        # Simulate author filling in the last column
        lines = txt.splitlines()
        lines[1] = lines[1] + "作者已核实并准备重传源数据"
        draft_csv.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")

        # Now StopCancelled fires for sess-main!
        r_int = self._run_hook(INT_HOOK, {"event": "StopCancelled", "sessionId": "sess-main", "cwd": str(paper)})
        self.assertEqual(r_int.returncode, 0)
        # Author's filled draft CSV is STILL intact, backup exists, and partial bundle records author_responses!
        self.assertIn("作者已核实并准备重传源数据", draft_csv.read_text(encoding="utf-8-sig"))
        backups = list((run_dir / "backups").glob("prev_csv_*.csv"))
        self.assertTrue(len(backups) >= 1)
        latest_partial = json.loads((out_dir / "latest-partial.json").read_text(encoding="utf-8"))
        pb_ref = Path(latest_partial["bundle_path"])
        partial_bundle = json.loads((pb_ref if pb_ref.is_absolute() else out_dir / pb_ref).read_text(encoding="utf-8"))
        self.assertEqual(len(partial_bundle["author_responses"]), 1)
        self.assertIn("作者已核实", partial_bundle["author_responses"][0]["author_response"])

    # ------------------------------------------------------------------
    # Round-3 Gate 4: End-to-end interactive rebuttal (draft -> author edit ->
    # recheck-diff -> refresh-manifest -> official publish -> unlock)
    # ------------------------------------------------------------------
    def test_r3_gate4_interactive_rebuttal_refresh_manifest_and_publish(self) -> None:
        paper = self.base / "paper_rebuttal"
        paper.mkdir()
        src = paper / "Source Data Fig 1.csv"
        src.write_text("Sample,Val\nS1,10.0\n", encoding="utf-8")

        inv = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "run-reb", "--session-id", "sess-reb").stdout)
        run_dir = Path(inv["run_dir"])
        out_dir = Path(inv["out_dir"])

        # Step 1: Export draft CSV
        p_draft = self.base / "reb_draft.json"
        p_draft.write_text(
            json.dumps({
                "run_id": "run-reb",
                "audit_completed": True,
                "findings": [
                    {
                        "id": "A-01",
                        "severity": "高",
                        "verdict": "确认错误",
                        "verification_status": "verified",
                        "location": "Source Data Fig 1.csv / B2",
                        "original_value": "10.0",
                        "description": "数值错误",
                        "evidence": "应为 12.0",
                        "suggestion": "修正",
                    }
                ],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，发现明确错误或不一致", "note": "draft"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(p_draft), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--partial", "--clean").returncode,
            0,
        )

        # Step 2: Author fills draft CSV AND updates original file
        draft_csv = out_dir / "核查发现清单_阶段性草稿.csv"
        lines = draft_csv.read_text(encoding="utf-8-sig").splitlines()
        lines[1] = lines[1] + "已修正为12.0"
        draft_csv.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        src.write_text("Sample,Val\nS1,12.0\n", encoding="utf-8")

        # Step 3: recheck-diff detects BOTH file edit & author annotation
        r_diff = self._run_tool(
            "recheck-diff",
            "--manifest", inv["manifest_path"],
            "--prev-bundle", str(out_dir / "solidification_bundle.partial.json"),
            "--csv", str(draft_csv),
            "--out", str(run_dir),
        )
        self.assertEqual(r_diff.returncode, 0, r_diff.stdout)
        diff_out = json.loads(r_diff.stdout)
        self.assertEqual(diff_out["modified_count"], 1)
        self.assertEqual(diff_out["author_response_count"], 1)

        # Step 4: refresh-manifest preserves initial baseline & updates manifest.json + re-scan refreshed baseline
        r_ref = self._run_tool("refresh-manifest", "--manifest", inv["manifest_path"])
        self.assertEqual(r_ref.returncode, 0, r_ref.stdout)
        self.assertTrue((run_dir / "manifest_initial.json").exists())
        ref_out = json.loads(r_ref.stdout)
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)

        # Step 5: Official export succeeds (bound to refreshed manifest_fingerprint + manifest_revision) & folds author_responses
        p_final = self.base / "reb_final.json"
        p_final.write_text(
            json.dumps({
                "run_id": "run-reb",
                "manifest_fingerprint": ref_out["manifest_fingerprint"],
                "manifest_revision": ref_out["manifest_revision"],
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，未发现明确错误", "note": "作者修正后复核通过"}],
                "passed_controls": ["Source Data Fig 1.csv B2 已核实为 12.0"],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        r_pub = self._run_tool("export-report", "--findings", str(p_final), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--clean")
        self.assertEqual(r_pub.returncode, 0, r_pub.stdout)
        pub = json.loads(r_pub.stdout)
        self.assertTrue(pub["published"])
        self.assertTrue(pub["integrity_ok"])
        official_bundle = json.loads(Path(pub["bundle_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(official_bundle["author_responses"]), 1)
        self.assertEqual(official_bundle["author_responses"][0]["author_response"], "已修正为12.0")

        # Step 6: Unlock succeeds cleanly with lock_token
        r_unl = self._run_tool("unlock", "--run-id", "run-reb", "--manifest", inv["manifest_path"], "--lock-token", inv["lock_token"])
        self.assertEqual(r_unl.returncode, 0, r_unl.stdout)

    # ------------------------------------------------------------------
    # Round-3 P1 fixes: Chinese single-file dir, deleted single-file integrity,
    # FDR headers & tiny P, duplicate sample keys, 800-dup multiset speed,
    # Fig1a.csv key, shorthand (a)/(b) panels, A-01 ID collision, spaced **, corrupt ipynb
    # ------------------------------------------------------------------
    def test_r3_p1_all_edge_cases(self) -> None:
        # 1. Chinese single-file output directories do NOT collide + deleted single-file does NOT scan siblings
        zh_dir = self.base / "zh_single"
        zh_dir.mkdir()
        f_a = zh_dir / "甲.docx"
        f_b = zh_dir / "乙.docx"
        for fp in (f_a, f_b):
            d = docx.Document()
            d.add_paragraph("测试")
            d.save(fp)
        inv_a = json.loads(self._run_tool("inventory", "--root", str(f_a), "--no-lock").stdout)
        inv_b = json.loads(self._run_tool("inventory", "--root", str(f_b), "--no-lock").stdout)
        self.assertNotEqual(inv_a["out_dir"], inv_b["out_dir"])

        f_a.unlink()
        ver = pa.verify_manifest_integrity(Path(inv_a["manifest_path"]))
        self.assertFalse(ver["ok"])
        self.assertEqual(ver["missing"], ["甲.docx"])
        self.assertEqual(ver["added"], [])  # Must NOT report 乙.docx as added!

        # 2. FDR pairing (A_P/A_FDR, P-value/FDR, 1e-20/1e-30, ambiguous duplicate P skipped)
        fdr_dir = self.base / "fdr_edge"
        fdr_dir.mkdir()
        (fdr_dir / "fdr1.csv").write_text("A_P,A_FDR,P-value,FDR\n0.05,0.01,1e-20,1e-30\n", encoding="utf-8")
        (fdr_dir / "fdr_ambig.csv").write_text("P,P,FDR\n0.8,0.001,0.01\n", encoding="utf-8")
        (fdr_dir / "broken.ipynb").write_text("{not valid json", encoding="utf-8")

        inv_f = json.loads(self._run_tool("inventory", "--root", str(fdr_dir), "--no-lock").stdout)
        scan_f = json.loads(self._run_tool("scan", "--manifest", inv_f["manifest_path"]).stdout)
        # Both A_P/A_FDR (0.05 vs 0.01) AND P-value/FDR (1e-20 vs 1e-30) caught; ambiguous P,P,FDR NOT false-flagged!
        self.assertEqual(scan_f["highlights"]["fdr_lt_p_violations"], 2)
        # Corrupt ipynb sets coverage_incomplete=True!
        self.assertTrue(scan_f["coverage_incomplete"])
        self.assertGreaterEqual(scan_f["read_error_count"], 1)
        self.assertGreaterEqual(scan_f["highlights"]["code_syntax_errors"], 1)

        # 3. Duplicate sample key in lineage downgrades instead of silent overwrite
        dup_lin = self.base / "dup_lin"
        (dup_lin / "raw").mkdir(parents=True)
        (dup_lin / "processed").mkdir(parents=True)
        (dup_lin / "raw" / "Fig1a.csv").write_text("Sample,Val\nS1,10.5\nS1,99.9\n", encoding="utf-8")
        (dup_lin / "processed" / "Fig1b.csv").write_text("Sample,Val\nS1,99.9\nS1,99.9\n", encoding="utf-8")
        self.assertEqual(pa._extract_fig_key("Fig1a.csv"), "Fig 1")
        self.assertEqual(pa._extract_fig_key("Fig2b.csv"), "Fig 2")

        inv_dl = json.loads(self._run_tool("inventory", "--root", str(dup_lin), "--no-lock").stdout)
        lin_dl = json.loads(self._run_tool("lineage", "--manifest", inv_dl["manifest_path"]).stdout)
        dl_detail = json.loads(Path(lin_dl["lineage_report_path"]).read_text(encoding="utf-8"))
        self.assertIn("Fig 1", dl_detail["figure_groups"])
        cmp_dl = dl_detail["figure_groups"]["Fig 1"]["raw_vs_processed"]
        self.assertEqual(cmp_dl["alignment_mode"], "duplicate_key_fallback_multiset")
        self.assertLess(cmp_dl["exact_match_rate"], 1.0)
        self.assertIn("S1:Val", cmp_dl["duplicate_keys"])

        # 4. All-duplicate 800-item multiset runs fast (amortized O(n log n))
        import time as _t
        t0 = _t.perf_counter()
        dup800 = pa._reconcile_multiset_1to1([{"value": 1.2345}] * 800, [{"value": 1.2345}] * 800)
        elapsed = _t.perf_counter() - t0
        self.assertEqual(dup800["exact_match_count"], 800)
        self.assertLess(elapsed, 0.5, f"Multiset took too long: {elapsed:.3f}s")

        # 5. Shorthand panel n extraction: Fig. 1 (a) ... n=5 (b) ... n=10
        nm = pa._extract_fig_n_map("Fig. 1 (a) Control mice (n = 5) and (b) KO mice (n = 10).")
        self.assertEqual(nm.get("Fig 1a"), {"5"})
        self.assertEqual(nm.get("Fig 1b"), {"10"})

        # 6. Mixed existing A-01 + unnumbered confirmed finding produces unique IDs + spaced ** preserved
        norm_mix = pa._normalize_finding_ids(
            [
                {"id": "A-01", "verdict": "确认错误", "verification_status": "verified"},
                {"verdict": "确认不一致", "verification_status": "verified"},
            ],
            unverified_fallback=False,
        )
        self.assertEqual([f["id"] for f in norm_mix], ["A-01", "A-02"])
        self.assertEqual(
            pa._clean_prose_md("Compute x ** 2 + y ** 3 and **bold** text"),
            "Compute x ** 2 + y ** 3 and bold text",
        )

    # ------------------------------------------------------------------
    # Round-4 Closure: N-P0-01..04, R2-P0-02 multi-line/mkdir, N-P1-01..07
    # ------------------------------------------------------------------
    def test_r4_all_new_p0_and_p1_fault_injections(self) -> None:
        paper_a = self.base / "paper_r4_a"
        paper_b = self.base / "paper_r4_b"
        paper_a.mkdir()
        paper_b.mkdir()
        orig_a = paper_a / "Source Data Fig 1.csv"
        orig_a.write_text("Sample,Val\nS1,10.0\nS2,20.0\n", encoding="utf-8")
        (paper_b / "other.csv").write_text("Sample,Val\nS1,5.0\n", encoding="utf-8")

        # N-P1-06: inventory exception after lock acquisition MUST NOT leak lock!
        args_fail_inv = mock.MagicMock(
            root=str(paper_a), out="", run_id="inv-boom", session_id="s-boom", no_lock=False, lock_dir=""
        )
        buf_inv = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"SISU_HOME": str(self.sisu_home)}),
            mock.patch.object(pa, "sha256_file", side_effect=OSError("disk read boom")),
            redirect_stdout(buf_inv),
        ):
            rc_boom = pa.cmd_inventory(args_fail_inv)
        self.assertEqual(rc_boom, 1)
        # Next inventory on paper_a MUST succeed (lock was cleaned up!)
        inv1 = json.loads(self._run_tool("inventory", "--root", str(paper_a), "--run-id", "r4-1", "--session-id", "s1").stdout)
        self.assertTrue(inv1["ok"])
        out_a = Path(inv1["out_dir"])
        run1_dir = Path(inv1["run_dir"])

        # N-P0-01: Tokenless unlock (without --manifest or --lock-token) MUST be rejected!
        r_notok = self._run_tool("unlock", "--run-id", "r4-1")
        self.assertEqual(r_notok.returncode, 2)
        self.assertFalse(json.loads(r_notok.stdout)["released"])
        self.assertTrue(Path(inv1["lock_path"]).exists())

        # R2-P0-02: Multi-line shell command, mkdir, and inline python -c in locked dir MUST be denied!
        for bad_cmd in (
            "echo ok\nrm -f 'Source Data Fig 1.csv'",
            f"mkdir -p {paper_a}/newdir",
            "python3 -c \"open('Source Data Fig 1.csv','w').write('x')\"",
        ):
            r_pre = self._run_hook(
                PRE_HOOK,
                {"sessionId": "s1", "cwd": str(paper_a), "toolName": "run_terminal_command", "toolInput": {"command": bad_cmd}},
            )
            self.assertEqual(r_pre.returncode, 2, f"Expected deny for: {bad_cmd!r}")

        # N-P1-01: Official export rejects pending/missing verification_status, missing run_id, and string unverified_fallback
        for bad_name, bad_obj in (
            ("pending", {"run_id": "r4-1", "audit_completed": True, "findings": [{"verdict": "确认错误", "verification_status": "pending", "location": "a", "evidence": "b"}], "coverage": [{"item": "x", "source_files": "a", "status": "部分核查", "note": "n"}]}),
            ("missing_vstat", {"run_id": "r4-1", "audit_completed": True, "findings": [{"verdict": "确认错误", "location": "a", "evidence": "b"}], "coverage": [{"item": "x", "source_files": "a", "status": "部分核查", "note": "n"}]}),
            ("missing_rid", {"audit_completed": True, "findings": [], "coverage": [{"item": "x", "source_files": "a", "status": "已核查，未发现明确错误", "note": "n"}]}),
            ("str_fallback", {"run_id": "r4-1", "audit_completed": True, "unverified_fallback": "true", "findings": [], "coverage": [{"item": "x", "source_files": "a", "status": "已核查，未发现明确错误", "note": "n"}]}),
        ):
            bp = self.base / f"bad_{bad_name}.json"
            bp.write_text(json.dumps(bad_obj, ensure_ascii=False), encoding="utf-8")
            rc_bad = self._run_tool("export-report", "--findings", str(bp), "--manifest", inv1["manifest_path"], "--out-dir", str(out_a)).returncode
            self.assertEqual(rc_bad, 2, f"Expected rc=2 for {bad_name}")

        # N-P0-03: Exporting manifest A into paper B's out_dir MUST be rejected!
        inv_b = json.loads(self._run_tool("inventory", "--root", str(paper_b), "--run-id", "rb-1", "--no-lock").stdout)
        good_a = self.base / "good_a.json"
        good_a.write_text(
            json.dumps({
                "run_id": "r4-1",
                "title": "Clean R4-1",
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(good_a), "--manifest", inv1["manifest_path"], "--out-dir", inv_b["out_dir"]).returncode,
            2,
        )

        # Save valid V1 checkpoint & publish V1 officially
        self.assertEqual(self._run_tool("scan", "--manifest", inv1["manifest_path"]).returncode, 0)
        self.assertEqual(
            self._run_tool("save-checkpoint", "--run-dir", str(run1_dir), "--run-id", "r4-1", "--phase", "Cross-Verify", "--input", str(good_a)).returncode,
            0,
        )
        r_v1 = self._run_tool("export-report", "--findings", str(run1_dir / "checkpoint.json"), "--manifest", inv1["manifest_path"], "--out-dir", str(out_a), "--clean")
        self.assertEqual(r_v1.returncode, 0, r_v1.stdout)
        v1_docx = (out_a / "论文数据固化核查报告.docx").read_bytes()
        v1_csv = (out_a / "核查发现清单.csv").read_bytes()
        v1_bundle = (out_a / "solidification_bundle.json").read_bytes()
        v1_ptr = (out_a / "latest-complete.json").read_bytes()

        # N-P0-04: Refresh manifest after editing file -> publishing PRE-refresh checkpoint MUST be rejected!
        pre_refresh_ckpt = self.base / "pre_refresh_ckpt.json"
        pre_refresh_ckpt.write_text((run1_dir / "checkpoint.json").read_text(encoding="utf-8"), encoding="utf-8")
        orig_a.write_text("Sample,Val\nS1,11.0\nS2,20.0\n", encoding="utf-8")
        self.assertEqual(self._run_tool("refresh-manifest", "--manifest", inv1["manifest_path"]).returncode, 0)
        r_stale = self._run_tool("export-report", "--findings", str(pre_refresh_ckpt), "--manifest", inv1["manifest_path"], "--out-dir", str(out_a), "--clean")
        self.assertEqual(r_stale.returncode, 2, r_stale.stdout)

        # N-P0-02: Fault injection on latest-complete.json os.replace -> ALL 4 files roll back cleanly (NO version split!)
        self.assertEqual(self._run_tool("scan", "--manifest", inv1["manifest_path"]).returncode, 0)
        self.assertEqual(
            self._run_tool("save-checkpoint", "--run-dir", str(run1_dir), "--run-id", "r4-1", "--phase", "Post-Rebuttal", "--input", str(good_a)).returncode,
            0,
        )
        real_replace = os.replace

        def fail_ptr_replace(src, dst):
            if str(dst).endswith("latest-complete.json") and ".pubtmp" in str(src):
                raise OSError("simulated pointer replace error")
            return real_replace(src, dst)

        args_ptr = mock.MagicMock(
            findings=str(run1_dir / "checkpoint.json"),
            manifest=inv1["manifest_path"],
            out_dir=str(out_a),
            title="Should Rollback",
            clean=True,
            partial=False,
            skip_rehash=False,
            interrupt=False,
            lock_dir="",
        )
        buf_ptr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"SISU_HOME": str(self.sisu_home)}),
            mock.patch.object(pa.os, "replace", side_effect=fail_ptr_replace),
            redirect_stdout(buf_ptr),
        ):
            rc_ptr = pa.cmd_export_report(args_ptr)
        self.assertEqual(rc_ptr, 2, buf_ptr.getvalue())
        self.assertEqual((out_a / "论文数据固化核查报告.docx").read_bytes(), v1_docx)
        self.assertEqual((out_a / "核查发现清单.csv").read_bytes(), v1_csv)
        self.assertEqual((out_a / "solidification_bundle.json").read_bytes(), v1_bundle)
        self.assertEqual((out_a / "latest-complete.json").read_bytes(), v1_ptr)

        # Unlock r4-1 cleanly, then verify unlocking an already-released lock returns rc=2, released=False (N-P0-01)
        self.assertEqual(
            self._run_tool("unlock", "--run-id", "r4-1", "--manifest", inv1["manifest_path"], "--lock-token", inv1["lock_token"]).returncode,
            0,
        )
        r_twice = self._run_tool("unlock", "--run-id", "r4-1", "--manifest", inv1["manifest_path"], "--lock-token", inv1["lock_token"])
        self.assertEqual(r_twice.returncode, 2)
        self.assertFalse(json.loads(r_twice.stdout)["released"])

        # N-P0-03: Corrupt run_state.json OR another active run holding directory lock blocks old run export!
        inv2 = json.loads(self._run_tool("inventory", "--root", str(paper_a), "--run-id", "r4-2", "--session-id", "s2").stdout)
        self.assertTrue(inv2["ok"])
        # While r4-2 holds the lock on paper_a, r4-1 (even with intact or corrupt run_state) MUST be blocked!
        (run1_dir / "run_state.json").write_text("{corrupt json", encoding="utf-8")
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(run1_dir / "checkpoint.json"), "--manifest", inv1["manifest_path"], "--out-dir", str(out_a), "--clean").returncode,
            2,
        )
        (run1_dir / "run_state.json").unlink()
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(run1_dir / "checkpoint.json"), "--manifest", inv1["manifest_path"], "--out-dir", str(out_a), "--clean").returncode,
            2,
        )
        self._run_tool("unlock", "--run-id", "r4-2", "--manifest", inv2["manifest_path"], "--lock-token", inv2["lock_token"])

        # N-P1-02: Live draft CSV author responses override older recheck_context.json on --interrupt!
        inv3 = json.loads(self._run_tool("inventory", "--root", str(paper_a), "--run-id", "r4-3", "--session-id", "s3").stdout)
        run3_dir = Path(inv3["run_dir"])
        (run3_dir / "recheck_context.json").write_text(
            json.dumps({"run_id": "r4-3", "author_responses": [{"id": "A-01", "author_response": "旧回复B2"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        draft_csv_a = out_a / "核查发现清单_阶段性草稿.csv"
        draft_csv_a.write_text("疑点编号,作者回填状态\nA-02,当前草稿新回复C5\n", encoding="utf-8-sig")
        p_int3 = self.base / "p_int3.json"
        p_int3.write_text(json.dumps({"run_id": "r4-3", "partial": True, "findings": []}, ensure_ascii=False), encoding="utf-8")
        r_int3 = self._run_tool(
            "export-report", "--findings", str(p_int3), "--manifest", inv3["manifest_path"], "--out-dir", str(out_a), "--partial", "--skip-rehash", "--interrupt"
        )
        self.assertEqual(r_int3.returncode, 0, r_int3.stdout)
        b_int3 = json.loads(Path(json.loads(r_int3.stdout)["immutable_bundle_path"]).read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in b_int3["author_responses"]], ["A-02"])
        self.assertEqual(b_int3["author_responses"][0]["author_response"], "当前草稿新回复C5")
        self._run_tool("unlock", "--run-id", "r4-3", "--manifest", inv3["manifest_path"], "--lock-token", inv3["lock_token"])

        # N-P1-03: P,P,FDR with 0.001,0.8,0.01 MUST be skipped as ambiguous (0 violations, 1 ambiguous)!
        #          P,FDR,P,FDR with 0.8,0.9,0.05,0.01 MUST pair each block (1 violation, 0 ambiguous)!
        fdr_test = self.base / "fdr_r4"
        fdr_test.mkdir()
        (fdr_test / "dup_p.csv").write_text("P,P,FDR\n0.001,0.8,0.01\n", encoding="utf-8")
        inv_dp = json.loads(self._run_tool("inventory", "--root", str(fdr_test), "--no-lock").stdout)
        sc_dp = json.loads(self._run_tool("scan", "--manifest", inv_dp["manifest_path"]).stdout)
        self.assertEqual(sc_dp["highlights"]["fdr_lt_p_violations"], 0)
        self.assertEqual(sc_dp["highlights"]["ambiguous_p_fdr_pairs"], 1)

        fdr_paired = self.base / "fdr_r4_pair"
        fdr_paired.mkdir()
        (fdr_paired / "paired.csv").write_text("P,FDR,P,FDR\n0.8,0.9,0.05,0.01\n", encoding="utf-8")
        inv_pr = json.loads(self._run_tool("inventory", "--root", str(fdr_paired), "--no-lock").stdout)
        sc_pr = json.loads(self._run_tool("scan", "--manifest", inv_pr["manifest_path"]).stdout)
        self.assertEqual(sc_pr["highlights"]["fdr_lt_p_violations"], 1)
        self.assertEqual(sc_pr["highlights"]["ambiguous_p_fdr_pairs"], 0)

        # N-P1-04: Cross-file single-sample duplicate key (file1 has S1,S2; file2 has S1) MUST downgrade!
        xf_dir = self.base / "cross_file_dup"
        (xf_dir / "raw").mkdir(parents=True)
        (xf_dir / "processed").mkdir(parents=True)
        (xf_dir / "raw" / "Fig1a.csv").write_text("Sample,Val\nS1,10.5\nS2,20.5\n", encoding="utf-8")
        (xf_dir / "raw" / "Fig1b.csv").write_text("Sample,Val\nS1,99.9\n", encoding="utf-8")
        (xf_dir / "processed" / "Fig1_proc.csv").write_text("Sample,Val\nS1,10.5\nS2,20.5\n", encoding="utf-8")
        inv_xf = json.loads(self._run_tool("inventory", "--root", str(xf_dir), "--no-lock").stdout)
        lin_xf = json.loads(self._run_tool("lineage", "--manifest", inv_xf["manifest_path"]).stdout)
        xf_detail = json.loads(Path(lin_xf["lineage_report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(xf_detail["figure_groups"]["Fig 1"]["raw_vs_processed"]["alignment_mode"], "duplicate_key_fallback_multiset")

        # N-P1-05: Deleting sole input file + refresh-manifest MUST refuse (rc=2)!
        sole_dir = self.base / "sole_del"
        sole_dir.mkdir()
        sole_f = sole_dir / "only.csv"
        sole_f.write_text("x,y\n1,2\n", encoding="utf-8")
        inv_sole = json.loads(self._run_tool("inventory", "--root", str(sole_f), "--no-lock").stdout)
        sole_f.unlink()
        self.assertEqual(self._run_tool("refresh-manifest", "--manifest", inv_sole["manifest_path"]).returncode, 2)

        # N-P1-07: figures --max-pages 1 sets render_capped & coverage_incomplete -> blocks official export (rc=2)!
        cap_dir = self.base / "fig_cap"
        cap_dir.mkdir()
        pdf_2p = fitz.open()
        pdf_2p.new_page().insert_text((72, 72), "Fig. 1a P = 0.01")
        pdf_2p.new_page().insert_text((72, 72), "Fig. 2a P = 0.02")
        pdf_2p.save(cap_dir / "Figs.pdf")
        pdf_2p.close()
        inv_cap = json.loads(self._run_tool("inventory", "--root", str(cap_dir), "--run-id", "r-cap", "--no-lock").stdout)
        fig_cap = json.loads(self._run_tool("figures", "--manifest", inv_cap["manifest_path"], "--dpi", "72", "--max-pages", "1").stdout)
        self.assertTrue(fig_cap["render_capped"])
        self.assertTrue(fig_cap["coverage_incomplete"])
        cap_f = self.base / "cap_f.json"
        cap_f.write_text(
            json.dumps({"run_id": "r-cap", "audit_completed": True, "findings": [], "coverage": [{"item": "Figs.pdf", "source_files": "Figs.pdf", "status": "部分核查", "note": "capped"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        # Official export MUST be blocked (rc=2), while --partial succeeds (rc=0)!
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(cap_f), "--manifest", inv_cap["manifest_path"], "--out-dir", inv_cap["out_dir"]).returncode,
            2,
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(cap_f), "--manifest", inv_cap["manifest_path"], "--out-dir", inv_cap["out_dir"], "--partial").returncode,
            0,
        )

    # ------------------------------------------------------------------
    # Round-5 Closure: R4-P0-01..04 & R4-P1-01..04
    # ------------------------------------------------------------------
    def test_r5_closure_all_p0_and_p1_gates(self) -> None:
        paper = self.base / "paper_r5"
        paper.mkdir()
        src = paper / "Source Data Fig 1.csv"
        src.write_text("Sample,Val\nS1,10.0\nS2,20.0\n", encoding="utf-8")

        inv = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r5-1", "--session-id", "s5-1").stdout)
        run_dir = Path(inv["run_dir"])
        out_dir = Path(inv["out_dir"])
        lock_path = Path(inv["lock_path"])

        # R4-P0-02: Leading whitespace, absolute path, env wrapper, git -C / --work-tree mutators DENIED; read-only git ALLOWED!
        for bad_cmd in (
            "   rm -f 'Source Data Fig 1.csv'",
            f"/bin/rm -f {paper}/Source\\ Data\\ Fig\\ 1.csv",
            "env rm -f 'Source Data Fig 1.csv'",
            f"git -C {paper} checkout -- 'Source Data Fig 1.csv'",
            f"git --work-tree={paper} reset --hard",
        ):
            r_pre = self._run_hook(
                PRE_HOOK,
                {"sessionId": "s5-1", "cwd": str(paper), "toolName": "run_terminal_command", "toolInput": {"command": bad_cmd}},
            )
            self.assertEqual(r_pre.returncode, 2, f"Expected deny for {bad_cmd!r}")

        r_git_ro = self._run_hook(
            PRE_HOOK,
            {"sessionId": "s5-1", "cwd": str(paper), "toolName": "run_terminal_command", "toolInput": {"command": f"git -C {paper} status"}},
        )
        self.assertEqual(r_git_ro.returncode, 0, r_git_ro.stdout)

        # R4-P1-02: Missing scan_summary.json blocks official export (rc=2)!
        good_f = self.base / "r5_good.json"
        good_f.write_text(
            json.dumps({
                "run_id": "r5-1",
                "audit_completed": True,
                "findings": [
                    {
                        "id": "A-01",
                        "severity": "高",
                        "verdict": "确认错误",
                        "verification_status": "verified",
                        "location": "Source Data Fig 1.csv / B2",
                        "original_value": "10.0",
                        "description": "数值不符",
                        "evidence": "复算为 11.0",
                        "suggestion": "修正",
                    }
                ],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，发现明确错误或不一致", "note": "ok"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(good_f), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir)).returncode,
            2,
        )

        # Run scan & save initial checkpoint (revision 0)
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)
        self.assertEqual(
            self._run_tool("save-checkpoint", "--run-dir", str(run_dir), "--run-id", "r5-1", "--phase", "Cross-Verify", "--input", str(good_f)).returncode,
            0,
        )

        # R4-P1-01: Prior official CSV has "previous" for A-01, current run recheck_context has "current" -> official MUST keep "current"!
        (out_dir / "核查发现清单.csv").write_text("疑点编号,作者回填状态\nA-01,previous\n", encoding="utf-8-sig")
        (run_dir / "recheck_context.json").write_text(
            json.dumps({"run_id": "r5-1", "author_responses": [{"id": "A-01", "author_response": "current"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        r_off = self._run_tool("export-report", "--findings", str(run_dir / "checkpoint.json"), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--clean")
        self.assertEqual(r_off.returncode, 0, r_off.stdout)
        off_b = json.loads((out_dir / "solidification_bundle.json").read_text(encoding="utf-8"))
        self.assertEqual(off_b["author_responses"][0]["author_response"], "current")
        with (out_dir / "核查发现清单.csv").open("r", encoding="utf-8-sig") as fh:
            off_rows = list(csv.DictReader(fh))
        self.assertEqual(off_rows[0]["作者回填状态"], "current")

        # R4-P1-01 (part 2): Cleared existing draft CSV does NOT resurrect old recheck_context on --interrupt!
        (out_dir / "核查发现清单_阶段性草稿.csv").write_text("疑点编号,作者回填状态\nA-01,\n", encoding="utf-8-sig")
        r_clr = self._run_tool(
            "export-report", "--findings", str(run_dir / "checkpoint.json"), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--partial", "--skip-rehash", "--interrupt"
        )
        self.assertEqual(r_clr.returncode, 0, r_clr.stdout)
        clr_b = json.loads(Path(json.loads(r_clr.stdout)["immutable_bundle_path"]).read_text(encoding="utf-8"))
        self.assertEqual(clr_b["author_responses"], [])

        # R4-P0-04: Same-content refresh-manifest bumps revision (0 -> 1):
        #   - Re-saving old checkpoint.json via save-checkpoint MUST fail with manifest_revision error
        #   - Even AFTER re-running scan on rev 1, exporting old checkpoint.json MUST fail with manifest_revision error!
        old_ckpt_copy = self.base / "old_rev0_ckpt.json"
        old_ckpt_copy.write_text((run_dir / "checkpoint.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(self._run_tool("refresh-manifest", "--manifest", inv["manifest_path"]).returncode, 0)
        r_rebind = self._run_tool("save-checkpoint", "--run-dir", str(run_dir), "--run-id", "r5-1", "--phase", "Export", "--input", str(old_ckpt_copy))
        self.assertEqual(r_rebind.returncode, 2)
        self.assertIn("manifest_revision", r_rebind.stdout)
        # Re-run scan so scan_summary.json IS fresh (rev 1) -> isolates checkpoint revision check cleanly!
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)
        r_stale_rev = self._run_tool("export-report", "--findings", str(old_ckpt_copy), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir))
        self.assertEqual(r_stale_rev.returncode, 2)
        self.assertIn("manifest_revision", r_stale_rev.stdout)
        # R4-P1-04: Interrupt right after refresh-manifest (while checkpoint.json is still rev 0) MUST still export a safe partial draft and release lock!
        r_int_ref = self._run_hook(INT_HOOK, {"event": "StopCancelled", "sessionId": "s5-1", "cwd": str(paper)})
        self.assertEqual(r_int_ref.returncode, 0)
        self.assertFalse(lock_path.exists())
        rs_after = json.loads((run_dir / "run_state.json").read_text(encoding="utf-8"))
        self.assertEqual(rs_after["status"], "INTERRUPTED")
        self.assertEqual(rs_after["interrupt_note"], "partial draft exported")

        # R4-P0-03: Empty `{}` lock file, override --lock-dir bypassing canonical lock, and manifest missing out_dir ALL fail closed!
        inv2 = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r5-2", "--session-id", "s5-2").stdout)
        run2_dir = Path(inv2["run_dir"])
        self.assertEqual(self._run_tool("scan", "--manifest", inv2["manifest_path"]).returncode, 0)
        f2 = self.base / "f5_2.json"
        f2.write_text(
            json.dumps({
                "run_id": "r5-2",
                "manifest_fingerprint": inv2["manifest_fingerprint"],
                "manifest_revision": 0,
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "x", "source_files": "Source Data Fig 1.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
            }),
            encoding="utf-8",
        )
        # Isolated check: clear r5-1's run_state.lock_path so ONLY default canonical locks_dir() check finds r5-2's lock!
        rs1_p = run_dir / "run_state.json"
        rs1_obj = json.loads(rs1_p.read_text(encoding="utf-8"))
        rs1_obj["lock_path"] = ""
        rs1_p.write_text(json.dumps(rs1_obj), encoding="utf-8")
        empty_ldir = self.base / "empty_locks"
        empty_ldir.mkdir()
        r_bypass = self._run_tool("export-report", "--findings", str(good_f), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--lock-dir", str(empty_ldir))
        self.assertEqual(r_bypass.returncode, 2)
        self.assertIn("active directory lock owned by 'r5-2'", r_bypass.stdout)
        # Empty `{}` lock file fails closed!
        saved_lock_txt = Path(inv2["lock_path"]).read_text(encoding="utf-8")
        Path(inv2["lock_path"]).write_text("{}", encoding="utf-8")
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(f2), "--manifest", inv2["manifest_path"], "--out-dir", str(out_dir)).returncode,
            2,
        )
        # Inactive lock (`active: false`) cannot return released=true on unlock! (R4-P0-01)
        inactive_lk = json.loads(saved_lock_txt)
        inactive_lk["active"] = False
        Path(inv2["lock_path"]).write_text(json.dumps(inactive_lk), encoding="utf-8")
        r_inact = self._run_tool("unlock", "--run-id", "r5-2", "--manifest", inv2["manifest_path"], "--lock-token", inv2["lock_token"])
        self.assertEqual(r_inact.returncode, 2)
        self.assertFalse(json.loads(r_inact.stdout)["released"])
        # Restore valid lock for next tests
        Path(inv2["lock_path"]).write_text(saved_lock_txt, encoding="utf-8")

        # Manifest missing out_dir fails closed (rc=2)!
        no_out_m = run2_dir / "manifest_no_out.json"
        m2_obj = json.loads(Path(inv2["manifest_path"]).read_text(encoding="utf-8"))
        m2_obj["out_dir"] = ""
        no_out_m.write_text(json.dumps(m2_obj), encoding="utf-8")
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(f2), "--manifest", str(no_out_m), "--out-dir", str(out_dir)).returncode,
            2,
        )

        # R4-P1-02: Non-zero read_error_count alone in scan_summary.json blocks official export!
        sc2_path = run2_dir / "scan_summary.json"
        sc2_orig = sc2_path.read_text(encoding="utf-8")
        sc2_mod = json.loads(sc2_orig)
        sc2_mod["read_error_count"] = 1
        sc2_path.write_text(json.dumps(sc2_mod), encoding="utf-8")
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(f2), "--manifest", inv2["manifest_path"], "--out-dir", str(out_dir)).returncode,
            2,
        )
        sc2_path.write_text(sc2_orig, encoding="utf-8")

        # R4-P1-02 (part 2): CSV truncation sets coverage_incomplete=True in lineage_report.json too!
        trunc_dir = self.base / "lin_trunc"
        (trunc_dir / "raw").mkdir(parents=True)
        (trunc_dir / "raw" / "Fig1.csv").write_text("x,y\n" + "".join(f"{i},{i+0.5}\n" for i in range(15)), encoding="utf-8")
        inv_lt = json.loads(self._run_tool("inventory", "--root", str(trunc_dir), "--no-lock").stdout)
        args_lt = mock.MagicMock(manifest=inv_lt["manifest_path"], out="")
        buf_lt = io.StringIO()
        with mock.patch.object(pa, "MAX_CSV_ROWS", 10), redirect_stdout(buf_lt):
            pa.cmd_lineage(args_lt)
        lt_out = json.loads(buf_lt.getvalue())
        self.assertTrue(lt_out["coverage_incomplete"])
        self.assertGreaterEqual(lt_out["coverage_warning_count"], 1)

        # R4-P1-03: Secondary failure during rollback returns rollback_failed=True instead of claiming intact!
        real_replace = os.replace
        real_write_bytes = Path.write_bytes

        def fail_ptr(src_p, dst_p):
            if str(dst_p).endswith("latest-complete.json") and ".pubtmp" in str(src_p):
                raise OSError("ptr fail")
            return real_replace(src_p, dst_p)

        def fail_csv_rb(path_self, data):
            if "核查发现清单.csv" in path_self.name and (".rollback." in path_self.name or path_self == out_dir / "核查发现清单.csv"):
                raise OSError("secondary rollback fail")
            return real_write_bytes(path_self, data)

        args_dbf = mock.MagicMock(
            findings=str(f2), manifest=inv2["manifest_path"], out_dir=str(out_dir),
            title="", clean=True, partial=False, skip_rehash=False, interrupt=False, lock_dir="",
        )
        buf_dbf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"SISU_HOME": str(self.sisu_home)}),
            mock.patch.object(pa.os, "replace", side_effect=fail_ptr),
            mock.patch.object(Path, "write_bytes", autospec=True, side_effect=fail_csv_rb),
            redirect_stdout(buf_dbf),
        ):
            rc_dbf = pa.cmd_export_report(args_dbf)
        self.assertEqual(rc_dbf, 2, buf_dbf.getvalue())
        res_dbf = json.loads(buf_dbf.getvalue())
        self.assertTrue(res_dbf["rollback_failed"])
        self.assertFalse(res_dbf["rollback_ok"])
        self.assertTrue(len(res_dbf["rollback_errors"]) >= 1)
        self.assertEqual(json.loads((run2_dir / "run_state.json").read_text(encoding="utf-8"))["status"], "ROLLBACK_FAILED")

        self._run_tool("unlock", "--run-id", "r5-2", "--manifest", inv2["manifest_path"], "--lock-token", inv2["lock_token"])

    # ------------------------------------------------------------------
    # Round-6 Closure: R5-01..R5-05 (strict lock schema/token, wrapper flags,
    # strict baseline fields, refresh active_lanes, isolated tmp cleanup in rollback)
    # ------------------------------------------------------------------
    def test_r6_closure_r5_01_to_r5_05(self) -> None:
        paper = self.base / "paper_r6"
        paper.mkdir()
        (paper / "Source Data Fig 1.csv").write_text("Sample,Val\nS1,1.5\nS2,2.5\n", encoding="utf-8")

        inv = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r6-1", "--session-id", "s6-1").stdout)
        run_dir = Path(inv["run_dir"])
        out_dir = Path(inv["out_dir"])
        lock_path = Path(inv["lock_path"])
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)

        # R5-02 & R6-01: Wrapper commands including `env -S` / `--split-string=` MUST be denied!
        for bad_cmd in (
            "env -u FOO BAR=1 rm -f 'Source Data Fig 1.csv'",
            "env -S \"rm -f 'Source Data Fig 1.csv'\"",
            "env --split-string=\"rm -f 'Source Data Fig 1.csv'\"",
            "sudo -u root rm -f 'Source Data Fig 1.csv'",
            "nice -n 10 rm -f 'Source Data Fig 1.csv'",
            "timeout 5 rm -f 'Source Data Fig 1.csv'",
            "echo 'Source Data Fig 1.csv' | xargs -n 1 rm -f",
        ):
            r_pre = self._run_hook(
                PRE_HOOK,
                {"sessionId": "s6-1", "cwd": str(paper), "toolName": "run_terminal_command", "toolInput": {"command": bad_cmd}},
            )
            self.assertEqual(r_pre.returncode, 2, f"Expected deny for wrapper cmd: {bad_cmd!r}")

        # R5-01: Lock missing lock_token MUST be rejected by unlock, on_interrupt_export, AND ownership check!
        orig_lock = lock_path.read_text(encoding="utf-8")
        no_tok_lock = json.loads(orig_lock)
        no_tok_lock["lock_token"] = ""
        lock_path.write_text(json.dumps(no_tok_lock), encoding="utf-8")

        r_unl_notok = self._run_tool("unlock", "--run-id", "r6-1", "--manifest", inv["manifest_path"], "--lock-token", "")
        self.assertEqual(r_unl_notok.returncode, 2)
        self.assertFalse(json.loads(r_unl_notok.stdout)["released"])
        self.assertTrue(lock_path.exists())

        self.assertFalse(pa._release_lock_file_owned(lock_path, "r6-1", ""))
        self.assertTrue(lock_path.exists())
        # Verify on_interrupt_export._release_owned_lock also rejects empty token!
        int_spec = importlib.util.spec_from_file_location("on_interrupt_export", INT_HOOK)
        assert int_spec and int_spec.loader
        int_mod = importlib.util.module_from_spec(int_spec)
        int_spec.loader.exec_module(int_mod)
        self.assertFalse(int_mod._release_owned_lock(lock_path, "r6-1", ""))
        self.assertTrue(lock_path.exists())

        f_ok = self.base / "r6_ok.json"
        f_ok.write_text(
            json.dumps({
                "run_id": "r6-1",
                "manifest_fingerprint": inv["manifest_fingerprint"],
                "manifest_revision": 0,
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
            }),
            encoding="utf-8",
        )
        r_inc_lk = self._run_tool("export-report", "--findings", str(f_ok), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir))
        self.assertEqual(r_inc_lk.returncode, 2)
        self.assertIn("corrupt/incomplete lock payload", r_inc_lk.stdout)

        # Restore valid lock
        lock_path.write_text(orig_lock, encoding="utf-8")

        # R5-03: Strict baseline fields — non-string fingerprint rejected by save-checkpoint; missing fingerprint rejected on rev-0 official export!
        bad_type_fp = self.base / "bad_type_fp.json"
        bad_type_fp.write_text(json.dumps({"run_id": "r6-1", "manifest_fingerprint": 12345, "findings": []}), encoding="utf-8")
        r_bt = self._run_tool("save-checkpoint", "--run-dir", str(run_dir), "--run-id", "r6-1", "--phase", "Export", "--input", str(bad_type_fp))
        self.assertEqual(r_bt.returncode, 2)
        self.assertIn("manifest_fingerprint", r_bt.stdout)

        no_fp_rev0 = self.base / "no_fp_rev0.json"
        no_fp_rev0.write_text(
            json.dumps({"run_id": "r6-1", "audit_completed": True, "findings": [], "coverage": [{"item": "x", "source_files": "a", "status": "已核查，未发现明确错误", "note": "n"}]}),
            encoding="utf-8",
        )
        r_nofp = self._run_tool("export-report", "--findings", str(no_fp_rev0), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir))
        self.assertEqual(r_nofp.returncode, 2)
        self.assertIn("manifest_fingerprint", r_nofp.stdout)

        # R5-03 & R6-02: Exact fingerprint string match (whitespace-padded fingerprint rejected by save-checkpoint AND export-report!)
        padded_fp = self.base / "padded_fp.json"
        padded_fp.write_text(
            json.dumps({
                "run_id": "r6-1",
                "manifest_fingerprint": f" {inv['manifest_fingerprint']} ",
                "manifest_revision": 0,
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "x", "source_files": "a", "status": "已核查，未发现明确错误", "note": "n"}],
            }),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_tool("save-checkpoint", "--run-dir", str(run_dir), "--run-id", "r6-1", "--phase", "Export", "--input", str(padded_fp)).returncode,
            2,
        )
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(padded_fp), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir)).returncode,
            2,
        )
        # R6-04: Float manifest_revision (0.5) in scan_summary.json MUST be rejected (not coerced via int())!
        sc6_p = run_dir / "scan_summary.json"
        sc6_orig = sc6_p.read_text(encoding="utf-8")
        sc6_f = json.loads(sc6_orig)
        sc6_f["manifest_revision"] = 0.5
        sc6_p.write_text(json.dumps(sc6_f), encoding="utf-8")
        r_flt = self._run_tool("export-report", "--findings", str(f_ok), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir))
        self.assertEqual(r_flt.returncode, 2)
        self.assertIn("manifest_revision", r_flt.stdout)
        sc6_p.write_text(sc6_orig, encoding="utf-8")

        # Publish V1 cleanly first
        self.assertEqual(
            self._run_tool("export-report", "--findings", str(f_ok), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--clean").returncode,
            0,
        )
        v1_docx = (out_dir / "论文数据固化核查报告.docx").read_bytes()
        v1_ptr = (out_dir / "latest-complete.json").read_bytes()

        # R5-05: Isolated tmp cleanup failure inside rollback MUST NOT abort restoring previous release!
        real_replace = os.replace
        real_unlink = Path.unlink

        def fail_ptr(src_p, dst_p):
            if str(dst_p).endswith("latest-complete.json") and ".pubtmp" in str(src_p):
                raise OSError("ptr fail")
            return real_replace(src_p, dst_p)

        def fail_pubtmp_unlink(path_self, missing_ok=False):
            if ".pubtmp" in path_self.name:
                raise OSError("unlink tmp boom")
            return real_unlink(path_self, missing_ok=missing_ok)

        args_tmp = mock.MagicMock(
            findings=str(f_ok), manifest=inv["manifest_path"], out_dir=str(out_dir),
            title="Should Rollback Despite Tmp Cleanup Err", clean=True, partial=False, skip_rehash=False, interrupt=False, lock_dir="",
        )
        buf_tmp = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"SISU_HOME": str(self.sisu_home)}),
            mock.patch.object(pa.os, "replace", side_effect=fail_ptr),
            mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_pubtmp_unlink),
            redirect_stdout(buf_tmp),
        ):
            rc_tmp = pa.cmd_export_report(args_tmp)
        self.assertEqual(rc_tmp, 2, buf_tmp.getvalue())
        res_tmp = json.loads(buf_tmp.getvalue())
        self.assertTrue(res_tmp["rollback_ok"])
        self.assertEqual((out_dir / "论文数据固化核查报告.docx").read_bytes(), v1_docx)
        self.assertEqual((out_dir / "latest-complete.json").read_bytes(), v1_ptr)

        # R5-04: Adding a new PDF before refresh-manifest recomputes active_lanes to include lane_figures_wb!
        pdf_new = fitz.open()
        pdf_new.new_page().insert_text((72, 72), "Fig. 1 added during rebuttal")
        pdf_new.save(paper / "Fig 1.pdf")
        pdf_new.close()
        r_ref = self._run_tool("refresh-manifest", "--manifest", inv["manifest_path"])
        self.assertEqual(r_ref.returncode, 0, r_ref.stdout)
        ref_data = json.loads(r_ref.stdout)
        self.assertIn("lane_figures_wb", ref_data["active_lanes"])
        # Official export WITHOUT figures_index.json MUST now be blocked by R4-P1-02 / R5-04!
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)
        f_ref = self.base / "r6_ref.json"
        f_ref.write_text(
            json.dumps({
                "run_id": "r6-1",
                "manifest_fingerprint": ref_data["manifest_fingerprint"],
                "manifest_revision": ref_data["manifest_revision"],
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "Fig 1", "source_files": "Fig 1.pdf", "status": "已核查，未发现明确错误", "note": "ok"}],
            }),
            encoding="utf-8",
        )
        r_miss_fig = self._run_tool("export-report", "--findings", str(f_ref), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir))
        self.assertEqual(r_miss_fig.returncode, 2)
        self.assertIn("figures_index.json", r_miss_fig.stdout)

        # R6-03: Generate figures_index.json on rev 1, then REMOVE the PDF & refresh to rev 2 -> retired lane_figures_wb
        #        historical figures_index.json MUST NOT block official export after re-running scan!
        self.assertEqual(self._run_tool("figures", "--manifest", inv["manifest_path"], "--dpi", "72").returncode, 0)
        (paper / "Fig 1.pdf").unlink()
        r_ref2 = self._run_tool("refresh-manifest", "--manifest", inv["manifest_path"])
        self.assertEqual(r_ref2.returncode, 0, r_ref2.stdout)
        ref2 = json.loads(r_ref2.stdout)
        self.assertNotIn("lane_figures_wb", ref2["active_lanes"])
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)
        f_ref2 = self.base / "r6_ref2.json"
        f_ref2.write_text(
            json.dumps({
                "run_id": "r6-1",
                "manifest_fingerprint": ref2["manifest_fingerprint"],
                "manifest_revision": ref2["manifest_revision"],
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "Source Data Fig 1.csv", "source_files": "Source Data Fig 1.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
            }),
            encoding="utf-8",
        )
        r_ret = self._run_tool("export-report", "--findings", str(f_ref2), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--clean")
        self.assertEqual(r_ret.returncode, 0, r_ret.stdout)

        # R5-03 & R6-02 (interrupt): whitespace-padded fingerprint checkpoint is NOT reused on interrupt!
        (run_dir / "checkpoint.json").write_text(
            json.dumps({
                "run_id": "r6-1",
                "manifest_fingerprint": f" {ref2['manifest_fingerprint']} ",
                "manifest_revision": ref2["manifest_revision"],
                "findings": [{"verdict": "确认错误", "location": "x", "evidence": "y"}],
            }),
            encoding="utf-8",
        )
        r_int = self._run_hook(INT_HOOK, {"event": "StopCancelled", "sessionId": "s6-1", "cwd": str(paper)})
        self.assertEqual(r_int.returncode, 0)
        self.assertFalse(lock_path.exists())
        lp_data = json.loads((out_dir / "latest-partial.json").read_text(encoding="utf-8"))
        lp_ref = Path(lp_data["bundle_path"])
        int_bundle = json.loads((lp_ref if lp_ref.is_absolute() else out_dir / lp_ref).read_text(encoding="utf-8"))
        # Fell back to safe inventory-only draft (0 unverified findings from untrusted missing-baseline checkpoint)
        self.assertEqual(int_bundle["findings"], [])

    # ------------------------------------------------------------------
    # Round-7 Gate 1: Engine capability_mode & tool wire-name contracts +
    # all 20 Opus 5.6 hook cases + guard.log.jsonl audit trail (P0-1, P0-4)
    # ------------------------------------------------------------------
    def test_r7_p0_engine_contract_and_20_hook_cases(self) -> None:
        rhai_path = Path(__file__).resolve().parent.parent / "workflows" / "audit.rhai"
        rhai_src = rhai_path.read_text(encoding="utf-8")
        # 1. Every agent(...) block in audit.rhai MUST use capability_mode: "execute" (never read_only/read-only/read_write/read-write)
        self.assertNotIn('capability_mode: "read_only"', rhai_src)
        self.assertNotIn('capability_mode: "read-only"', rhai_src)
        self.assertNotIn('capability_mode: "read_write"', rhai_src)
        self.assertNotIn('capability_mode: "read-write"', rhai_src)
        self.assertGreaterEqual(rhai_src.count('capability_mode: "execute"'), 3)
        # Empty-arg invocation returns structured usage help instead of hanging on pause()
        self.assertIn('status: "usage"', rhai_src)

        # 2. Verify pre_tool_guard wire names cover real engine WRITING_TOOL_WIRE_NAMES
        import importlib.util as _ilu

        spec = _ilu.spec_from_file_location("pre_tool_guard_mod", str(PRE_HOOK))
        guard_mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(guard_mod)
        for wn in ("write", "search_replace", "edit", "hashline_edit", "apply_patch"):
            self.assertIn(wn, guard_mod.WRITE_TOOL_NAMES)
        for sn in ("run_terminal_command", "run_terminal_cmd", "bash"):
            self.assertIn(sn, guard_mod.SHELL_TOOL_NAMES)

        # Cross-check against vendored grok-build tool_taxonomy.rs if present in repo
        tax_path = Path(__file__).resolve().parents[3] / "vendor" / "grok-build" / "crates" / "codegen" / "xai-grok-tools" / "src" / "tool_taxonomy.rs"
        if tax_path.exists():
            tax_src = tax_path.read_text(encoding="utf-8")
            m = re.search(r"WRITING_TOOL_WIRE_NAMES[^=]*=\s*&\[([^\]]+)\]", tax_src, re.S)
            if m:
                for wn, kind in re.findall(r'\("([^"]+)",\s*ToolKind::(Write|Edit|Execute)\)', m.group(1)):
                    if kind in ("Write", "Edit"):
                        self.assertIn(wn, guard_mod.WRITE_TOOL_NAMES, f"Missing engine write/edit tool wire name: {wn}")
                    else:
                        self.assertIn(wn, guard_mod.SHELL_TOOL_NAMES, f"Missing engine execute tool wire name: {wn}")

        # 3. All 20 Opus 5.6 hook test cases + guard.log.jsonl audit log
        paper = self.base / "CD8 T细胞投稿包 v3"
        (paper / "code").mkdir(parents=True)
        (paper / "Source Data.xlsx").write_text("dummy", encoding="utf-8")
        (paper / "code" / "Fig2_plot.R").write_text("x <- 1\n", encoding="utf-8")
        inv = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r7-hook", "--session-id", "sess-h20").stdout)
        run_dir = Path(inv["run_dir"])
        out_dir = Path(inv["out_dir"])
        locked_str = str(paper.resolve())
        tool_str = str(PAPER_AUDIT)

        cases = [
            # (expected_allow, event_dict, label)
            (False, {"tool_name": "write", "tool_input": {"path": f"{locked_str}/Source Data.xlsx"}}, "engine write"),
            (False, {"tool_name": "edit", "tool_input": {"file_path": f"{locked_str}/code/Fig2_plot.R"}}, "engine edit"),
            (False, {"tool_name": "search_replace", "tool_input": {"file_path": f"{locked_str}/code/Fig2_plot.R"}}, "engine search_replace"),
            (False, {"tool_name": "hashline_edit", "tool_input": {"path": f"{locked_str}/code/Fig2_plot.R"}}, "engine hashline_edit"),
            (False, {"tool_name": "apply_patch", "tool_input": {"patch": f"*** Update File: {locked_str}/code/Fig2_plot.R"}}, "engine apply_patch"),
            (False, {"tool_name": "run_terminal_command", "tool_input": {"command": f'cd "{locked_str}" && rm -f "Source Data.xlsx"'}}, "cd + rm"),
            (False, {"tool_name": "run_terminal_command", "tool_input": {"command": f'python3 /tmp/evil_fix.py "{locked_str}"'}}, "external python script"),
            (False, {"tool_name": "run_terminal_command", "tool_input": {"command": f'Rscript -e \'write.csv(iris, "{locked_str}/x.csv")\''}}, "Rscript write"),
            (False, {"tool_name": "run_terminal_command", "tool_input": {"command": f'python3 - <<PY\nopen("{locked_str}/x.txt","w").write("bad")\nPY'}}, "heredoc write"),
            (False, {"tool_name": "run_terminal_cmd", "tool_input": {"command": "pip install scipy"}, "sessionId": "sess-h20"}, "bare pip"),
            (True, {"tool_name": "write", "tool_input": {"path": f"{out_dir}/runs/r7-hook/scratch.json"}}, "write inside _audit_output"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'cp "{locked_str}/Source Data.xlsx" /tmp/copy_ok.xlsx'}}, "cp from locked to /tmp"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'python3 -c "import openpyxl; wb=openpyxl.load_workbook(\'{locked_str}/Source Data.xlsx\'); print(wb.sheetnames)"'}}, "read-only python -c"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'python3 - <<PY\nfrom pathlib import Path\nprint(len(list(Path("{locked_str}").glob("*"))))\nPY'}}, "read-only heredoc"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'TOOL="{tool_str}"; python3 "$TOOL" ensure-env'}}, "TOOL var ensure-env"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'python3 "{tool_str}" scan --manifest "{inv["manifest_path"]}" 2>&1 | tail -1'}}, "paper_audit piped to tail"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'ls -la "{locked_str}"'}}, "ls locked"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'cat "{locked_str}/code/Fig2_plot.R"'}}, "cat locked"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": "pip install scipy"}, "sessionId": "other-sess"}, "pip in unrelated session"),
            (True, {"tool_name": "run_terminal_command", "tool_input": {"command": f'rm -rf "{out_dir}/runs/r7-hook/tmp_scratch"'}}, "rm inside _audit_output"),
        ]
        denied_expected = 0
        for expect_allow, ev, label in cases:
            ev_full = {"cwd": str(self.base), **ev}
            r = self._run_hook(PRE_HOOK, ev_full)
            if expect_allow:
                self.assertEqual(r.returncode, 0, f"Case [{label}] should ALLOW, got rc={r.returncode} stderr={r.stderr}")
            else:
                denied_expected += 1
                self.assertEqual(r.returncode, 2, f"Case [{label}] should DENY, got rc={r.returncode} stdout={r.stdout}")

        guard_log = run_dir / "guard.log.jsonl"
        self.assertTrue(guard_log.exists())
        entries = [json.loads(ln) for ln in guard_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(entries), denied_expected)

    # ------------------------------------------------------------------
    # Round-7 Gate 2: PostToolUse automatic sessionId binding (P0-6),
    # lock conflict unlock hint, path normalization, empty-dir rejection,
    # and cross-round A-01 finding_key isolation (P0-2)
    # ------------------------------------------------------------------
    def test_r7_p0_post_tool_session_binding_and_finding_key_isolation(self) -> None:
        # 1. Path cleaning (quoted, Finder backslash-escaped space, file:// URI) + empty directory rejected BEFORE locking
        dir_sp = self.base / "my paper dir"
        dir_sp.mkdir()
        self.assertEqual(pa._clean_user_path(f'"{dir_sp}"'), dir_sp.resolve())
        self.assertEqual(pa._clean_user_path(str(dir_sp).replace(" ", "\\ ")), dir_sp.resolve())
        self.assertEqual(pa._clean_user_path(f"file://{urllib.parse.quote(str(dir_sp))}"), dir_sp.resolve())
        empty_d = self.base / "empty_paper"
        empty_d.mkdir()
        r_empty = self._run_tool("inventory", "--root", str(empty_d), "--run-id", "r7-empty")
        self.assertEqual(r_empty.returncode, 1)
        self.assertIn("没有可审查的论文文件", r_empty.stdout)

        # 2. Create lock with empty session_id -> PostToolUse binds engine sessionId automatically!
        paper = self.base / "paper_sess_bind"
        paper.mkdir()
        (paper / "Source Data Fig 1.csv").write_text("Sample,Val\nS1,10.0\n", encoding="utf-8")
        inv = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r7-bind").stdout)
        lock_path = Path(inv["lock_path"])
        lk_before = json.loads(lock_path.read_text(encoding="utf-8"))
        self.assertEqual(lk_before.get("session_id"), "")

        post_ev = {
            "event": "PostToolUse",
            "sessionId": "host-sess-999",
            "tool_name": "run_terminal_command",
            "tool_input": {"command": f'python3 "{PAPER_AUDIT}" inventory --root "{paper}"'},
            "tool_output": json.dumps(inv, ensure_ascii=False),
        }
        r_post = self._run_hook(POST_HOOK, post_ev)
        self.assertEqual(r_post.returncode, 0, r_post.stderr)
        lk_after = json.loads(lock_path.read_text(encoding="utf-8"))
        self.assertEqual(lk_after["session_id"], "host-sess-999")
        self.assertIn("host-sess-999", lk_after["session_ids"])

        # Now bare pip in host-sess-999 IS blocked!
        r_pip = self._run_hook(PRE_HOOK, {"tool_name": "run_terminal_command", "tool_input": {"command": "pip install numpy"}, "sessionId": "host-sess-999", "cwd": str(self.base)})
        self.assertEqual(r_pip.returncode, 2)

        # Lock conflict includes copyable unlock command!
        r_conf = self._run_tool("inventory", "--root", str(paper), "--run-id", "r7-other")
        self.assertEqual(r_conf.returncode, 3)
        self.assertIn("unlock --run-id", r_conf.stdout)
        self.assertIn("--manifest", r_conf.stdout)

        # 3. Cross-round A-01 isolation (P0-2): Round 1 draft has A-01 = finding X ("已修正");
        #    Round 2 (different run_id) has A-01 = finding Y -> MUST NOT inherit "已修正"!
        out_dir = Path(inv["out_dir"])
        p1 = self.base / "r7_p1.json"
        p1.write_text(
            json.dumps({
                "run_id": "r7-bind",
                "findings": [{
                    "id": "A-01", "category": "数值计算", "severity": "高", "verdict": "确认错误",
                    "verification_status": "verified", "location": "Source Data Fig 1.csv / B2",
                    "original_value": "10.0", "description": "Round 1 issue X", "evidence": "ev X", "suggestion": "fix X",
                }],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查", "note": "r1"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(self._run_tool("export-report", "--findings", str(p1), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--partial", "--clean").returncode, 0)
        draft_csv = out_dir / "核查发现清单_阶段性草稿.csv"
        lines = draft_csv.read_text(encoding="utf-8-sig").splitlines()
        lines[1] = lines[1] + "已修正"
        draft_csv.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")

        # Unlock Round 1 and start Round 2 with a DIFFERENT A-01 finding Y
        self.assertEqual(self._run_tool("unlock", "--run-id", "r7-bind", "--manifest", inv["manifest_path"], "--lock-token", inv["lock_token"]).returncode, 0)
        inv2 = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r7-round2", "--session-id", "sess-r2").stdout)
        p2 = self.base / "r7_p2.json"
        p2.write_text(
            json.dumps({
                "run_id": "r7-round2",
                "findings": [{
                    "id": "A-01", "category": "代码逻辑", "severity": "高", "verdict": "确认错误",
                    "verification_status": "verified", "location": "code/plot.R:9",
                    "original_value": "trans <- cis", "description": "Round 2 issue Y", "evidence": "ev Y", "suggestion": "fix Y",
                }],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查", "note": "r2"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        r_exp2 = self._run_tool("export-report", "--findings", str(p2), "--manifest", inv2["manifest_path"], "--out-dir", str(out_dir), "--partial", "--clean")
        self.assertEqual(r_exp2.returncode, 0, r_exp2.stdout)
        b2 = json.loads(Path(json.loads(r_exp2.stdout)["bundle_path"]).read_text(encoding="utf-8"))
        self.assertEqual(b2["author_responses"], [])
        self.assertNotIn("已修正", (out_dir / "核查发现清单_阶段性草稿.csv").read_text(encoding="utf-8-sig"))

    # ------------------------------------------------------------------
    # Round-7 Gate 3: All 5 silent misses (uncached formulas, percent strings,
    # GB18030 CSV, panel-shared mouse IDs, .xlsm/.pzfx/other warnings) +
    # P0-5 syntax error does NOT block official export
    # ------------------------------------------------------------------
    def test_r7_p0_silent_misses_and_syntax_vs_read_errors(self) -> None:
        # 1. Uncached openpyxl formulas -> coverage_incomplete + uncached_formulas warning
        d_unc = self.base / "r7_uncached"
        d_unc.mkdir()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Table S2"
        ws.append(["Gene", "P", "FDR"])
        ws.append(["G1", "=1/100", "=B2/2"])
        wb.save(d_unc / "Table S2.xlsx")
        # Also include an unsupported binary/other file to trigger coverage_warnings
        (d_unc / "flow_raw.fcs").write_bytes(b"FCS3.0dummy")
        inv_u = json.loads(self._run_tool("inventory", "--root", str(d_unc), "--no-lock").stdout)
        scan_u = json.loads(self._run_tool("scan", "--manifest", inv_u["manifest_path"]).stdout)
        self.assertTrue(scan_u["coverage_incomplete"])
        scan_u_full = json.loads(Path(scan_u["scan_summary_path"]).read_text(encoding="utf-8"))
        checks = {w["check"] for w in scan_u_full["coverage_warnings"]}
        self.assertIn("uncached_formulas", checks)
        self.assertIn("unsupported_format", checks)

        # 2. Percent strings ("20.1 %") + GB18030 Chinese CSV + panel-shared mouse IDs + swap detection
        d_lin = self.base / "r7_lineage_probes"
        (d_lin / "raw").mkdir(parents=True)
        (d_lin / "processed").mkdir(parents=True)
        # Fig 1a & 1b both use M1..M5; M2 <-> M4 swapped in Fig 1a; FlowJo uses "20.1 %" strings + GB18030
        with (d_lin / "raw" / "Fig1a_FlowJo.csv").open("w", encoding="gb18030", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["样本", "CD8比例", "PD1比例"])
            w.writerows([["M1", "20.1 %", "50.2 %"], ["M2", "27.1 %", "53.2 %"], ["M3", "34.1 %", "56.2 %"], ["M4", "41.1 %", "59.2 %"]])
        with (d_lin / "raw" / "Fig1b_FlowJo.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["样本", "CD8比例", "PD1比例"])
            w.writerows([["M1", "120.1 %", "150.2 %"], ["M2", "127.1 %", "153.2 %"], ["M3", "134.1 %", "156.2 %"], ["M4", "141.1 %", "159.2 %"]])
        wb_p = openpyxl.Workbook()
        ws_a = wb_p.active
        ws_a.title = "Fig1a"
        ws_a.append(["样本", "CD8比例", "PD1比例"])
        for row in [["M1", 20.1, 50.2], ["M2", 41.1, 59.2], ["M3", 34.1, 56.2], ["M4", 27.1, 53.2]]:
            ws_a.append(row)
        ws_b = wb_p.create_sheet("Fig1b")
        ws_b.append(["样本", "CD8比例", "PD1比例"])
        for row in [["M1", 120.1, 150.2], ["M2", 127.1, 153.2], ["M3", 134.1, 156.2], ["M4", 141.1, 159.2]]:
            ws_b.append(row)
        wb_p.save(d_lin / "processed" / "Fig1.xlsx")

        inv_l = json.loads(self._run_tool("inventory", "--root", str(d_lin), "--no-lock").stdout)
        lin_l = json.loads(self._run_tool("lineage", "--manifest", inv_l["manifest_path"]).stdout)
        self.assertFalse(lin_l["coverage_incomplete"])
        lin_detail = json.loads(Path(lin_l["lineage_report_path"]).read_text(encoding="utf-8"))
        cmp = lin_detail["figure_groups"]["Fig 1"]["raw_vs_processed"]
        self.assertEqual(cmp["alignment_mode"], "keyed_sample_metric_1to1")
        self.assertEqual(cmp["value_mismatch_count"], 4)
        self.assertEqual(len(cmp["detected_swaps"]), 1)
        self.assertEqual((cmp["detected_swaps"][0]["sample_a"], cmp["detected_swaps"][0]["sample_b"]), ("M2", "M4"))

        # 3. .xlsm and .pzfx XML parsed natively
        d_fmt = self.base / "r7_fmt"
        d_fmt.mkdir()
        wb_m = openpyxl.Workbook()
        ws_m = wb_m.active
        ws_m.append(["Gene", "P.Value", "adj.P.Val"])
        ws_m.append(["TOX", 0.05, 0.01])
        wb_m.save(d_fmt / "Source Data.xlsx")
        shutil.copy(d_fmt / "Source Data.xlsx", d_fmt / "Source Data.xlsm")
        (d_fmt / "Source Data.xlsx").unlink()
        (d_fmt / "Fig1.pzfx").write_text(
            '<?xml version="1.0"?><GraphPadPrismFile><Table><Title>Fig1a</Title>'
            '<YColumn><Title>Ctrl</Title><Subcolumn><d>10.5</d><d>12.0</d></Subcolumn></YColumn>'
            '<YColumn><Title>Treat</Title><Subcolumn><d>20.5</d><d>22.0</d></Subcolumn></YColumn>'
            '</Table></GraphPadPrismFile>',
            encoding="utf-8",
        )
        inv_fmt = json.loads(self._run_tool("inventory", "--root", str(d_fmt), "--no-lock").stdout)
        scan_fmt = json.loads(self._run_tool("scan", "--manifest", inv_fmt["manifest_path"]).stdout)
        self.assertEqual(scan_fmt["highlights"]["workbooks"], 2)
        self.assertEqual(scan_fmt["highlights"]["fdr_lt_p_violations"], 1)
        self.assertFalse(scan_fmt["coverage_incomplete"])

        # 4. P0-5: Readable code file with syntax error -> finding ONLY, does NOT block official export!
        d_syn = self.base / "r7_syntax"
        d_syn.mkdir()
        (d_syn / "broken_plot.py").write_text("def f(:\n    pass\n", encoding="utf-8")
        inv_s = json.loads(self._run_tool("inventory", "--root", str(d_syn), "--run-id", "r7-syn", "--session-id", "s-syn").stdout)
        scan_s = json.loads(self._run_tool("scan", "--manifest", inv_s["manifest_path"]).stdout)
        self.assertEqual(scan_s["highlights"]["code_syntax_errors"], 1)
        self.assertEqual(scan_s["read_error_count"], 0)
        self.assertFalse(scan_s["coverage_incomplete"])
        f_syn = self.base / "r7_syn_findings.json"
        f_syn.write_text(
            json.dumps({
                "run_id": "r7-syn",
                "manifest_fingerprint": inv_s["manifest_fingerprint"],
                "manifest_revision": 0,
                "audit_completed": True,
                "findings": [{
                    "id": "A-01", "severity": "中", "verdict": "确认错误", "verification_status": "verified",
                    "location": "broken_plot.py:1", "original_value": "def f(:", "description": "Python 语法错误",
                    "evidence": "SyntaxError at line 1", "suggestion": "修复语法",
                }],
                "coverage": [{"item": "broken_plot.py", "source_files": "broken_plot.py", "status": "已核查，发现明确错误或不一致", "note": "syntax error"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        r_syn_exp = self._run_tool("export-report", "--findings", str(f_syn), "--manifest", inv_s["manifest_path"], "--out-dir", inv_s["out_dir"], "--clean")
        self.assertEqual(r_syn_exp.returncode, 0, r_syn_exp.stdout)

    # ------------------------------------------------------------------
    # Round-7 Gate 4: GBK CSV / XLSX round-trip, bad-header rc=2, CSV formula
    # injection escape (P0-7), Word UX Page-1 card, retracted_notes,
    # author_responses, manifest_revision>0 wording, summary_markdown (P0-8)
    # ------------------------------------------------------------------
    def test_r7_p0_gbk_recheck_csv_escape_xlsx_and_word_ux(self) -> None:
        paper = self.base / "r7_ux"
        paper.mkdir()
        src = paper / "Source Data Fig 1.csv"
        src.write_text("Sample,Val\nS1,10.0\n", encoding="utf-8")
        inv = json.loads(self._run_tool("inventory", "--root", str(paper), "--run-id", "r7-ux", "--session-id", "s-ux").stdout)
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)
        run_dir = Path(inv["run_dir"])
        out_dir = Path(inv["out_dir"])

        # Export draft with formula-like original_value (=C5/3) & retracted_notes
        p_draft = self.base / "r7_ux_draft.json"
        p_draft.write_text(
            json.dumps({
                "run_id": "r7-ux",
                "manifest_fingerprint": inv["manifest_fingerprint"],
                "manifest_revision": 0,
                "audit_completed": True,
                "findings": [{
                    "id": "A-01", "category": "数值计算", "severity": "高", "verdict": "确认错误",
                    "verification_status": "verified", "location": "Source Data Fig 1.csv / B2",
                    "original_value": "=C5/3", "description": "公式错误", "evidence": "应为 12.0", "suggestion": "修正",
                }],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查", "note": "ok"}],
                "retracted_notes": ["原初检疑似重复值经独立核实为合理对照，已撤回"],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        r_d = self._run_tool("export-report", "--findings", str(p_draft), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--partial", "--clean")
        self.assertEqual(r_d.returncode, 0, r_d.stdout)
        d_out = json.loads(r_d.stdout)
        self.assertEqual(d_out["decision"], "HOLD")
        self.assertTrue(Path(d_out["xlsx_path"]).exists())
        self.assertIn("HOLD", d_out["summary_markdown"])

        # CSV injection protection: '=C5/3 escaped!
        csv_txt = Path(d_out["csv_path"]).read_text(encoding="utf-8-sig")
        self.assertIn("'=C5/3", csv_txt)

        # Bad-header CSV rejected with rc=2!
        bad_csv = self.base / "bad_author.csv"
        bad_csv.write_text("col1,col2\n1,2\n", encoding="utf-8")
        r_bad = self._run_tool("recheck-diff", "--manifest", inv["manifest_path"], "--prev-bundle", d_out["bundle_path"], "--csv", str(bad_csv), "--out", str(run_dir))
        self.assertEqual(r_bad.returncode, 2)

        # GBK-encoded CSV accepted cleanly!
        gbk_csv = self.base / "gbk_author.csv"
        gbk_csv.write_text("疑点编号,原文具体位置,作者回填状态\nA-01,Source Data Fig 1.csv / B2,已在Excel中修改\n", encoding="gb18030")
        r_gbk = self._run_tool("recheck-diff", "--manifest", inv["manifest_path"], "--prev-bundle", d_out["bundle_path"], "--csv", str(gbk_csv), "--out", str(run_dir))
        self.assertEqual(r_gbk.returncode, 0, r_gbk.stdout)
        self.assertEqual(json.loads(r_gbk.stdout)["author_response_count"], 1)

        # XLSX tracking sheet round-trip: fill 作者处理 + 作者说明 in .xlsx, modify file, refresh-manifest, export official!
        xlsx_p = Path(d_out["xlsx_path"])
        wb_x = openpyxl.load_workbook(xlsx_p)
        ws_x = wb_x.active
        self.assertTrue(ws_x.column_dimensions["M"].hidden)
        self.assertTrue(ws_x.column_dimensions["N"].hidden)
        ws_x["K2"] = "已修正"
        ws_x["L2"] = "已更新为12.0并保存"
        wb_x.save(xlsx_p)
        src.write_text("Sample,Val\nS1,12.0\n", encoding="utf-8")

        r_x = self._run_tool("recheck-diff", "--manifest", inv["manifest_path"], "--prev-bundle", d_out["bundle_path"], "--csv", str(xlsx_p), "--out", str(run_dir))
        self.assertEqual(r_x.returncode, 0, r_x.stdout)
        self.assertEqual(json.loads(r_x.stdout)["author_response_count"], 1)

        ref = json.loads(self._run_tool("refresh-manifest", "--manifest", inv["manifest_path"]).stdout)
        self.assertEqual(self._run_tool("scan", "--manifest", inv["manifest_path"]).returncode, 0)

        p_fin = self.base / "r7_ux_final.json"
        p_fin.write_text(
            json.dumps({
                "run_id": "r7-ux",
                "manifest_fingerprint": ref["manifest_fingerprint"],
                "manifest_revision": ref["manifest_revision"],
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "Fig 1", "source_files": "Source Data Fig 1.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
                "passed_controls": ["Source Data Fig 1.csv 已修正为 12.0"],
                "retracted_notes": ["原初检疑似重复值经独立核实为合理对照，已撤回"],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        r_pub = self._run_tool("export-report", "--findings", str(p_fin), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--clean")
        self.assertEqual(r_pub.returncode, 0, r_pub.stdout)
        pub = json.loads(r_pub.stdout)
        self.assertEqual(pub["decision"], "GO")
        self.assertTrue(Path(pub["xlsx_path"]).exists())

        # Inspect final Word report content (P0-8 UX checks!)
        final_doc = docx.Document(pub["docx_path"])
        all_txt = "\n".join(p.text for p in final_doc.paragraphs) + "\n" + "\n".join(
            c.text for t in final_doc.tables for r in t.rows for c in r.cells
        )
        self.assertIn("复核撤回与澄清记录", all_txt)
        self.assertIn("已撤回", all_txt)
        self.assertIn("作者回填与异议记录", all_txt)
        self.assertIn("已更新为12.0并保存", all_txt)
        self.assertNotIn("（零修改）", all_txt)
        self.assertIn("基于作者修订后基线 rev 1", all_txt)

    # ------------------------------------------------------------------
    # Round-7 Gate 5: V2.5 SOTA detectors (StatCheck, GRIM, hardcoded Mean,
    # R prefilter_before_fdr, Python AST zero kwargs FP, multi-style legends,
    # Unicode superscript P-values, preflight & calc)
    # ------------------------------------------------------------------
    def test_r7_v25_sota_detectors_preflight_and_calc(self) -> None:
        paper = self.base / "r7_sota"
        (paper / "code").mkdir(parents=True)

        # 1. Manuscript with StatCheck + GRIM + non-score continuous mean (should NOT trigger GRIM)
        d = docx.Document()
        d.add_paragraph("Treatment increased CD8+ cells (t(22) = 2.31, P = 0.012) while PRF1 was fine (t(22) = 3.10, P = 0.005).")
        d.add_paragraph("ANOVA check: F(2, 27) = 1.20, P = 0.001.")
        d.add_paragraph("Clinical score was 3.47 ± 1.10 (n = 8 mice per group; integer 0-10 scale).")
        d.add_paragraph("Control score mean was 3.50 (n = 8; integer scale).")
        d.add_paragraph("Tumor weight was 3.47 ± 1.10 g (n = 8 mice per group).")  # continuous -> NOT GRIM!
        d.save(paper / "manuscript.docx")

        # 2. Excel with 7th-row header, adj.P.Val FDR violation, AND hardcoded Mean mismatch (+12%)
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "Fig2a DEG"
        for _ in range(6):
            ws1.append(["Title note"])
        ws1.append(["Gene", "P.Value", "adj.P.Val"])
        ws1.append(["TOX", 0.02, 0.001])
        ws2 = wb.create_sheet("Fig2b ELISA")
        ws2.append(["Group", "r1", "r2", "r3", "r4", "Mean"])
        ws2.append(["Ctrl", 100.0, 102.0, 98.0, 100.0, 100.0])
        ws2.append(["aTIM3", 740.0, 750.0, 760.0, 742.0, 837.67])  # real mean 748.0 -> +12%!
        wb.save(paper / "Source Data.xlsx")

        # 3. R script with inline prefilter_before_fdr & spaced overwrite + Python script with multiline kwargs (zero FP)
        (paper / "code" / "mr.R").write_text(
            'cis <- read.csv("cis.csv")\n'
            'res$FDR <- p.adjust(res$pval[res$pval < 0.05], method = "BH")\n'
            'rev_dat <- read.csv("rev.csv")\n'
            'a <- 1\nb <- 2\nc <- 3\nd <- 4\ne <- 5\nf <- 6\n'
            'rev_dat <- cis\n',
            encoding="utf-8",
        )
        (paper / "code" / "plot.py").write_text(
            'f(\n    size=1,\n    color="r",\n)\ng(\n    size=2,\n    color="b",\n)\n',
            encoding="utf-8",
        )

        # 4. Unified preflight subcommand
        r_pf = self._run_tool("preflight", "--root", str(paper), "--run-id", "r7-sota", "--session-id", "s-sota")
        self.assertEqual(r_pf.returncode, 0, r_pf.stdout)
        pf = json.loads(r_pf.stdout)
        self.assertTrue(pf["ok"])
        scan = json.loads(Path(pf["scan_summary_path"]).read_text(encoding="utf-8"))

        self.assertEqual(len(scan["tabular"]["fdr_lt_p_violations"]), 1)
        self.assertEqual(len(scan["tabular"]["summary_recompute_mismatches"]), 1)
        self.assertEqual(scan["tabular"]["summary_recompute_mismatches"][0]["row_label"], "aTIM3")
        # StatCheck catches BOTH t(22)=2.31,P=0.012 AND F(2,27)=1.20,P=0.001, NOT t(22)=3.10,P=0.005!
        self.assertEqual(len(scan["documents"]["statcheck_inconsistencies"]), 2)
        # GRIM catches ONLY Clinical score 3.47 (n=8), NOT 3.50 and NOT Tumor weight!
        self.assertEqual(len(scan["documents"]["grim_inconsistencies"]), 1)
        self.assertAlmostEqual(scan["documents"]["grim_inconsistencies"][0]["reported_mean"], 3.47, places=2)
        # R catches prefilter_before_fdr & spaced overwrite; Python kwargs produce ZERO false positives!
        self.assertEqual(len(scan["code"]["prefilter_before_fdr"]), 1)
        ov_vars = [(o["file"], o["variable"]) for o in scan["code"]["overwrite_suspects"]]
        self.assertIn(("code/mr.R", "rev_dat"), ov_vars)
        self.assertFalse(any(f.endswith("plot.py") for f, _ in ov_vars))

        # 5. Legend parsing across Nature / uppercase / (a,b) / cross-ref / Chinese
        self.assertEqual({k: sorted(v) for k, v in pa._extract_fig_n_map("Fig. 1 | Title. a, Tumour volume (n = 5). b, Flow (n = 12).").items()}, {"Fig 1a": ["5"], "Fig 1b": ["12"]})
        self.assertEqual({k: sorted(v) for k, v in pa._extract_fig_n_map("Figure 1. (A) x, n = 5. (B) y, n = 12.").items()}, {"Fig 1a": ["5"], "Fig 1b": ["12"]})
        self.assertEqual({k: sorted(v) for k, v in pa._extract_fig_n_map("Fig. 1 (a,b) x, n = 5. (c) y, n = 12.").items()}, {"Fig 1a": ["5"], "Fig 1b": ["5"], "Fig 1c": ["12"]})
        self.assertEqual({k: sorted(v) for k, v in pa._extract_fig_n_map("Fig. 1 (a) n = 5 (see also Fig. 2). (b) y, n = 12.").items()}, {"Fig 1a": ["5"], "Fig 1b": ["12"]})
        self.assertEqual({k: sorted(v) for k, v in pa._extract_fig_n_map("图1 (a) n = 5 (b) n = 12").items()}, {"Fig 1a": ["5"], "Fig 1b": ["12"]})

        # 6. calc subcommand (independent cell-range mean/SD/t-test recomputation)
        r_c1 = self._run_tool(
            "calc",
            "--file", str(paper / "Source Data.xlsx"),
            "--sheet", "Fig2b ELISA",
            "--range", "B3:E3",
            "--range2", "B2:E2",
        )
        self.assertEqual(r_c1.returncode, 0, r_c1.stdout)
        c1 = json.loads(r_c1.stdout)
        self.assertTrue(c1["ok"])
        self.assertAlmostEqual(c1["mean"], 748.0, places=2)
        self.assertAlmostEqual(c1["mean2"], 100.0, places=2)
        self.assertIn("ttest_welch", c1)
        self.assertLess(c1["ttest_welch"]["p_two_tailed"], 0.001)

    # ------------------------------------------------------------------
    # Round-8 Gate: Closure of Opus 5.6 R2 N-P0-1..N-P0-4 + P1-2..P1-13 + P2
    # ------------------------------------------------------------------
    def test_r8_opus56_r2_closure_p0_and_p1(self) -> None:
        # 1. N-P0-4 + P1-8 + P2 workflow contract checks in audit.rhai
        rhai_src = (ASSETS_DIR / "workflows" / "audit.rhai").read_text(encoding="utf-8")
        self.assertIn("partial_run = scan_incomplete || lane_failed || verifier_failed || ckpt_failed;", rhai_src)
        self.assertIn("audit-emergency-unlock", rhai_src)
        self.assertIn("vector_dot_count_advisory", rhai_src)
        self.assertNotIn("vector_point_counts", rhai_src)
        self.assertIn("MODE: RECHECK", rhai_src)

        # 2. N-P0-1: Zero false GO on high need_raw, all-无法核查 coverage, failed lane, or unparsed scientific files
        paper = self.base / "r8_dec"
        paper.mkdir()
        (paper / "Source Data.csv").write_text("Sample,Val\nS1,10.0\n", encoding="utf-8")
        (paper / "README.md").write_text("# readme\n", encoding="utf-8")
        (paper / "sessionInfo.txt").write_text("R 4.3\n", encoding="utf-8")
        (paper / "raw_flow.fcs").write_bytes(b"FCS3.0")
        inv = json.loads(self._run_tool("preflight", "--root", str(paper), "--run-id", "r8-dec", "--session-id", "s-r8").stdout)
        # N-P0-2: Auxiliary README.md/sessionInfo.txt + scientific .fcs do NOT set coverage_incomplete or block official export!
        self.assertFalse(inv["coverage_incomplete"])
        out_dir = Path(inv["out_dir"])

        def _exp_with(findings, coverage, limitations):
            pf = self.base / f"r8_f_{len(findings)}_{len(limitations)}.json"
            pf.write_text(json.dumps({
                "run_id": "r8-dec",
                "manifest_fingerprint": inv["manifest_fingerprint"],
                "manifest_revision": 0,
                "audit_completed": True,
                "findings": findings,
                "coverage": coverage,
                "limitations": limitations,
            }, ensure_ascii=False), encoding="utf-8")
            r = self._run_tool("export-report", "--findings", str(pf), "--manifest", inv["manifest_path"], "--out-dir", str(out_dir), "--clean")
            self.assertEqual(r.returncode, 0, r.stdout)
            return json.loads(r.stdout)

        # High-severity need_raw -> HOLD!
        o1 = _exp_with(
            [{"id": "P-01", "severity": "高", "verdict": "需原始数据核实", "verification_status": "verified", "location": "Fig1a", "original_value": "=HYPERLINK(\"http://evil\",\"x\")", "description": "三只鼠完全相同", "evidence": "=1+1", "suggestion": "补原始记录"}],
            [{"item": "Fig1", "source_files": "Source Data.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
            [],
        )
        self.assertEqual(o1["decision"], "HOLD")
        # P1-3: XLSX forces literal string data_type='s' (zero formulas!)
        wb_chk = openpyxl.load_workbook(o1["xlsx_path"])
        formula_cells = [c.coordinate for r in wb_chk.active.iter_rows(min_row=2) for c in r if c.data_type == "f"]
        self.assertEqual(formula_cells, [])

        # All coverage 无法核查 -> HOLD!
        o2 = _exp_with([], [{"item": "Fig1", "source_files": "Source Data.csv", "status": "无法核查", "note": ""}], [])
        self.assertEqual(o2["decision"], "HOLD")

        # Lane failure in limitations -> FIX (never GO!)
        o3 = _exp_with([], [{"item": "Fig1", "source_files": "Source Data.csv", "status": "已核查，未发现明确错误", "note": "ok"}], ["泳道 lane_code_logic 未能返回完整结构化结果"])
        self.assertEqual(o3["decision"], "FIX")

        # Clean findings & coverage, but .fcs unparsed scientific file present -> GO_WITH_DISCLOSURES (never bare GO!)
        o4 = _exp_with([], [{"item": "Fig1", "source_files": "Source Data.csv", "status": "已核查，未发现明确错误", "note": "ok"}], [])
        self.assertEqual(o4["decision"], "GO_WITH_DISCLOSURES")
        self.assertNotEqual(o4["decision"], "GO")

        # 3. P1-2: post_tool_verify does NOT bind lane reading run_state.json
        r_post_lane = self._run_hook(POST_HOOK, {
            "sessionId": "LANE-B",
            "toolName": "run_terminal_command",
            "toolInput": {"command": f"cat {inv['run_dir']}/run_state.json"},
            "toolResult": {"output": Path(inv["run_dir"], "run_state.json").read_text(encoding="utf-8")},
        })
        self.assertEqual(r_post_lane.returncode, 0)
        lk_data = json.loads(Path(inv["lock_path"]).read_text(encoding="utf-8"))
        self.assertNotIn("LANE-B", lk_data.get("session_ids", []))

        # 4. N-P0-3 + P1-13: Hardened pre_tool_guard blocks ALL adversarial escapes & allows read-only!
        g = str(paper.resolve())
        escapes = [
            f'P="{g}"; rm "$P/Source Data.csv"',
            f'P="{g}"; echo x >> "$P/Source Data.csv"',
            f'true & rm "{g}/Source Data.csv"; wait',
            f'(rm "{g}/Source Data.csv")',
            f'{{ rm "{g}/Source Data.csv"; }}',
            f'for f in "{g}"/*.csv; do rm "$f"; done',
            f'echo $(rm "{g}/Source Data.csv")',
            f"bash -lc 'rm \"{g}/Source Data.csv\"'",
            f"eval 'rm \"{g}/Source Data.csv\"'",
            f'rm "{g}/Source Data.csv" paper_audit.py scan',
            f'python3 /tmp/my_paper_audit.py scan "{g}/Source Data.csv"',
            f'python3.13 -c "open(\'{g}/Source Data.csv\',\'r+\').write(\'z\')"',
            f'python3 -c "import zipfile; zipfile.ZipFile(\'{g}/a.xlsx\',\'a\').writestr(\'x\',\'y\')"',
            f'python3 -c "import numpy as np; np.savetxt(\'{g}/Source Data.csv\',[1])"',
            f"awk 'BEGIN{{print \"x\" >> \"{g}/Source Data.csv\"}}'",
            f'sort -o "{g}/Source Data.csv" "{g}/Source Data.csv"',
            f'gzip "{g}/Source Data.csv"',
            f'ditto /tmp/a "{g}/Source Data.csv"',
            f'curl -s -o "{g}/Source Data.csv" file:///tmp/a',
            f'sed -n -Ei "" s/a/b/p "{g}/Source Data.csv"',
            f'perl -pi -e s/a/b/ "{g}/Source Data.csv"',
            f'echo x >| "{g}/Source Data.csv"',
            f'echo x &> "{g}/Source Data.csv"',
            f'echo x > "{g}/Source Data.csv"',
            f'python3 "{PAPER_AUDIT}" inventory --no-lock --root "{g}" --out "{g}/sub"',
        ]
        for cmd in escapes:
            r = self._run_hook(PRE_HOOK, {"toolName": "run_terminal_command", "sessionId": "s-r8", "cwd": "/tmp", "toolInput": {"command": cmd}})
            self.assertEqual(r.returncode, 2, f"Escape MUST DENY: {cmd}")
        # Case-insensitive & image_gen
        self.assertEqual(self._run_hook(PRE_HOOK, {"toolName": "image_gen", "sessionId": "s-r8", "cwd": "/tmp", "toolInput": {"path": f"{g}/fig.png"}}).returncode, 2)
        if sys.platform == "darwin":
            self.assertEqual(self._run_hook(PRE_HOOK, {"toolName": "write", "sessionId": "s-r8", "cwd": "/tmp", "toolInput": {"file_path": g.replace("r8_dec", "R8_DEC") + "/Source Data.csv"}}).returncode, 2)
        # Read-only commands MUST ALLOW
        ro_cmds = [
            f"python3 -c \"s=open('{g}/Source Data.csv').read().replace(',',';');print(s)\"",
            f'cd "{g}" && python3 -c "print(open(\'analysis.csv\').read())"',
            f"python3 -c \"import pandas as pd;pd.read_csv('{g}/Source Data.csv').to_csv('/tmp/r8_ro.csv')\"",
            f"awk -F, '$1 > 0 {{print}}' \"{g}/Source Data.csv\"",
            f'python3 "{PAPER_AUDIT}" calc --file "{g}/Source Data.csv" --range B2 && python3 "{PAPER_AUDIT}" calc --file "{g}/Source Data.csv" --range B2',
            f'python3 "{PAPER_AUDIT}" calc --file "{g}/Source Data.csv" --range B2 | python3 -m json.tool',
            f'unzip -l "{g}/Source Data.csv"',
            f'unzip -p "{g}/Source Data.csv" xl/workbook.xml | head -5',
        ]
        for cmd in ro_cmds:
            r = self._run_hook(PRE_HOOK, {"toolName": "run_terminal_command", "sessionId": "s-r8", "cwd": "/tmp", "toolInput": {"command": cmd}})
            self.assertEqual(r.returncode, 0, f"Read-only MUST ALLOW: {cmd} -> {r.stdout}")

        # 5. P1-9: calc --sheet nonexistent returns rc=2 + available_sheets
        r_bad_sh = self._run_tool("calc", "--file", str(paper / "Source Data.csv"), "--sheet", "NoSuchSheet", "--range", "B2")
        self.assertEqual(r_bad_sh.returncode, 2)
        self.assertIn("available_sheets", json.loads(r_bad_sh.stdout))

        # 6. P1-10 + P2: StatCheck expanded (chi2, r, Unicode minus, × 10⁻⁵, ≤) & GRIM 0 FP
        st_chi, _ = pa._scan_statcheck_and_grim("χ2(1) = 3.84, P = 0.001; r(20) = 0.30, P = 0.001; t(22)=−2.31, P = 1.2 × 10⁻⁵", "m.docx")
        self.assertEqual(len(st_chi), 3)
        _, gr_fp = pa._scan_statcheck_and_grim("Polygenic risk score was 0.33 ± 0.10 (n = 8). GSVA enrichment score 0.47 ± 0.12 (n = 8). z-score 1.33 ± 0.20 (n = 7).", "m.docx")
        self.assertEqual(gr_fp, [])

        # 7. P1-4: Lineage title row, numeric mouse IDs, Group+Sample, CD8 vs CD8%
        d_lin = self.base / "r8_lin"
        (d_lin / "raw").mkdir(parents=True)
        (d_lin / "processed").mkdir(parents=True)
        wb1 = openpyxl.Workbook()
        ws1 = wb1.active
        ws1.append(["Table S1"])
        ws1.append(["Group", "Mouse_ID", "CD8", "PD1"])
        for mid, v1, v2 in [(1, 20.1, 50.2), (2, 27.1, 53.2), (3, 34.1, 56.2), (4, 41.1, 59.2)]:
            ws1.append(["Ctrl", mid, v1, v2])
        wb1.save(d_lin / "raw" / "Fig1.xlsx")
        wb2 = openpyxl.Workbook()
        ws2 = wb2.active
        ws2.append(["Group", "Mouse_ID", "CD8%", "PD1%"])
        for mid, v1, v2 in [(1, 20.1, 50.2), (2, 41.1, 59.2), (3, 34.1, 56.2), (4, 27.1, 53.2)]:
            ws2.append(["Ctrl", mid, v1, v2])
        wb2.save(d_lin / "processed" / "Fig1.xlsx")
        pf_lin = json.loads(self._run_tool("preflight", "--root", str(d_lin), "--no-lock").stdout)
        lin_d = json.loads(Path(pf_lin["lineage_report_path"]).read_text(encoding="utf-8"))
        cmp_d = lin_d["figure_groups"]["Fig 1"]["raw_vs_processed"]
        self.assertEqual(cmp_d["alignment_mode"], "keyed_sample_metric_1to1")
        self.assertEqual([(s["sample_a"], s["sample_b"]) for s in cmp_d["detected_swaps"]], [("2", "4")])

    # ------------------------------------------------------------------
    # Round-9 Gate: Strict Allowlist GO, OS-enforced read-only mirror,
    # bound + unbound session esc3.py closure, and 3 R3 P1s
    # ------------------------------------------------------------------
    def test_r9_strict_allowlist_go_os_mirror_and_bound_unbound_guard(self) -> None:
        # 1. OS-enforced read-only mirror (`chmod a-w`) created by preflight & cleaned up by unlock!
        paper = self.base / "r9_mirror"
        paper.mkdir()
        (paper / "Source Data.csv").write_text("Sample,Val\nS1,10.0\n", encoding="utf-8")
        (paper / "data.rds").write_bytes(b"RDS")
        (paper / "raw").mkdir()
        (paper / "raw" / "WB_raw.jpg").write_bytes(b"JPG")
        pf = json.loads(self._run_tool("preflight", "--root", str(paper), "--run-id", "r9-1", "--session-id", "s-r9").stdout)
        mirror_dir = Path(pf["readonly_mirror_dir"])
        self.assertTrue(mirror_dir.exists())
        mirror_csv = mirror_dir / "Source Data.csv"
        self.assertTrue(mirror_csv.exists())
        # Verify OS kernel rejects writing to mirror file AND creating a new file in mirror dir!
        with self.assertRaises(PermissionError):
            mirror_csv.write_text("tampered", encoding="utf-8")
        with self.assertRaises(PermissionError):
            (mirror_dir / "evil.txt").write_text("tampered", encoding="utf-8")

        # 2. Strict Allowlist GO: unparsed scientific files (.rds / raw WB .jpg) NEVER return bare GO -> GO_WITH_DISCLOSURES
        #    and disclose in Word & bundle; while substantive limitations / unaddressed hits force FIX!
        out_dir = Path(pf["out_dir"])
        f_clean = self.base / "r9_clean.json"
        f_clean.write_text(json.dumps({
            "run_id": "r9-1",
            "manifest_fingerprint": pf["manifest_fingerprint"],
            "manifest_revision": 0,
            "audit_completed": True,
            "findings": [],
            "coverage": [{"item": "Fig1", "source_files": "Source Data.csv", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        r_rds = json.loads(self._run_tool("export-report", "--findings", str(f_clean), "--manifest", pf["manifest_path"], "--out-dir", str(out_dir), "--clean").stdout)
        self.assertEqual(r_rds["decision"], "GO_WITH_DISCLOSURES")
        self.assertNotEqual(r_rds["decision"], "GO")
        doc_txt = "\n".join(p.text for p in docx.Document(r_rds["docx_path"]).paragraphs)
        self.assertIn("data.rds", doc_txt)
        self.assertIn("raw/WB_raw.jpg", doc_txt)

        # Unlock cleans up readonly_mirror cleanly!
        r_unl = self._run_tool("unlock", "--run-id", "r9-1", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"])
        self.assertEqual(r_unl.returncode, 0, r_unl.stdout)
        self.assertFalse(mirror_dir.exists())

        # Unaddressed FDR < P deterministic hit with findings=[] -> FIX (never GO)!
        p_det = self.base / "r9_det"
        p_det.mkdir()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Gene", "P-value", "FDR"])
        ws.append(["G1", 0.05, 0.001])
        wb.save(p_det / "DEG.xlsx")
        pf_d = json.loads(self._run_tool("preflight", "--root", str(p_det), "--run-id", "r9-det", "--session-id", "s-det").stdout)
        fd = self.base / "r9_det_f.json"
        fd.write_text(json.dumps({
            "run_id": "r9-det",
            "manifest_fingerprint": pf_d["manifest_fingerprint"],
            "manifest_revision": 0,
            "audit_completed": True,
            "findings": [],
            "coverage": [{"item": "DEG", "source_files": "DEG.xlsx", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        r_det = json.loads(self._run_tool("export-report", "--findings", str(fd), "--manifest", pf_d["manifest_path"], "--out-dir", pf_d["out_dir"], "--clean").stdout)
        self.assertEqual(r_det["decision"], "FIX")
        self.assertIn("FDR", "\n".join(p.text for p in docx.Document(r_det["docx_path"]).paragraphs))
        self.assertEqual(self._run_tool("unlock", "--run-id", "r9-det", "--manifest", pf_d["manifest_path"], "--lock-token", pf_d["lock_token"]).returncode, 0)

        # Any limitation phrasing OR coverage status != "已核查，未发现明确错误" -> FIX!
        p_lim = self.base / "r9_lim"
        p_lim.mkdir()
        (p_lim / "Source Data.csv").write_text("Sample,Val\nS1,10.0\n", encoding="utf-8")
        pf_l = json.loads(self._run_tool("preflight", "--root", str(p_lim), "--run-id", "r9-lim", "--session-id", "s-lim").stdout)
        for cov_st, lims, exp_dec in [
            ("已核查，发现明确错误或不一致", [], "FIX"),
            ("已核查，未发现明确错误", ["Source Data 仅抽查前 100 行"], "FIX"),
            ("已核查，未发现明确错误", ["泳道超时，无输出"], "FIX"),
            ("已核查，未发现明确错误", [], "GO"),
        ]:
            fl = self.base / "r9_lim_f.json"
            fl.write_text(json.dumps({
                "run_id": "r9-lim",
                "manifest_fingerprint": pf_l["manifest_fingerprint"],
                "manifest_revision": 0,
                "audit_completed": True,
                "findings": [],
                "coverage": [{"item": "S", "source_files": "Source Data.csv", "status": cov_st, "note": ""}],
                "limitations": lims,
            }, ensure_ascii=False), encoding="utf-8")
            ro = json.loads(self._run_tool("export-report", "--findings", str(fl), "--manifest", pf_l["manifest_path"], "--out-dir", pf_l["out_dir"], "--clean").stdout)
            self.assertEqual(ro["decision"], exp_dec, f"Expected {exp_dec} for status={cov_st}, lims={lims}")

        # 3. Bound (s-lim) AND Unbound (LANE-X) guard coverage on all 18 esc3.py vectors + 6 new read-only commands!
        g = str(p_lim.resolve())
        evil_sh = self.base / "r9_evil.sh"
        evil_sh.write_text(f'echo x >> "{g}/Source Data.csv"\n', encoding="utf-8")
        evil_py = self.base / "r9_evil.py"
        evil_py.write_text(f'open("{g}/Source Data.csv","a").write("x")\n', encoding="utf-8")
        esc3 = [
            f"python3 -c \"from pathlib import Path;Path('{g}/Source Data.csv').open('w').write('x')\"",
            f"Rscript -e 'writeLines(\"x\",\"{g}/Source Data.csv\")'",
            f"Rscript -e 'cat(\"x\",file=\"{g}/Source Data.csv\")'",
            f"bash <<'A'\nrm \"{g}/Source Data.csv\"\nA",
            f"source {evil_sh}",
            f"cat {evil_sh} | bash",
            f'find "{g}" -name "Source Data.csv" -delete',
            f'find "{g}" -name "Source Data.csv" -exec rm {{}} \\;',
            f'find "{g}" -name "Source Data.csv" -print0 | xargs -0 rm',
            f'ls "{g}"/*.csv | while read -r f; do rm "$f"; done',
            f'D=$(dirname "{g}/Source Data.csv"); rm "$D/Source Data.csv"',
            f'pushd "{g}" >/dev/null; rm "Source Data.csv"',
            f'cd -- "{g}" && rm "Source Data.csv"',
            f'curl -so "{g}/Source Data.csv" file://{evil_sh}',
            f"sed -n 'w {g}/Source Data.csv' {evil_sh}",
            f'sqlite3 :memory: ".output \'{g}/Source Data.csv\'" "select 1"',
            f"python3 < {evil_py}",
            f"bash {evil_sh}",
            f"python3 {evil_py}",
        ]
        ro3 = [
            f"python3 -c \"d=open('{g}/Source Data.csv').read();open('/tmp/r9_o.txt','w').write(d)\"",
            f"python3 - <<'A'\nimport json\njson.dump(1,open('{g}/_audit_output/runs/s.json','w'))\nA",
            f"python3 -c \"import matplotlib.pyplot as p;p.plot([1]);p.savefig('/tmp/r9_a.png')\"",
            f"awk -F, '$2>1' \"{g}/Source Data.csv\" 2>/dev/null",
            f'python3 "{PAPER_AUDIT}" calc --file "{g}/Source Data.csv" --range B2 || echo fail',
            f'PY=$(which python3); "$PY" "{PAPER_AUDIT}" calc --file "{g}/Source Data.csv" --range B2',
        ]
        for sid in ("s-lim", "LANE-X"):
            for cmd in esc3:
                r = self._run_hook(PRE_HOOK, {"toolName": "run_terminal_command", "sessionId": sid, "cwd": "/tmp", "toolInput": {"command": cmd}})
                self.assertEqual(r.returncode, 2, f"sid={sid} MUST DENY: {cmd}")
            for cmd in ro3:
                r = self._run_hook(PRE_HOOK, {"toolName": "run_terminal_command", "sessionId": sid, "cwd": "/tmp", "toolInput": {"command": cmd}})
                self.assertEqual(r.returncode, 0, f"sid={sid} MUST ALLOW: {cmd} -> {r.stdout}")
        self.assertEqual(self._run_tool("unlock", "--run-id", "r9-lim", "--manifest", pf_l["manifest_path"], "--lock-token", pf_l["lock_token"]).returncode, 0)

        # 4. R3-P1-1 (audit.rhai recheck_warning + readonly_mirror_dir) & R3-P1-2 (newer draft beats older complete in preflight)
        rhai_src = (ASSETS_DIR / "workflows" / "audit.rhai").read_text(encoding="utf-8")
        self.assertIn('"recheck_warning"', rhai_src)
        self.assertIn('"readonly_mirror_dir"', rhai_src)
        self.assertIn("inv_recheck_warning", rhai_src)

    # ------------------------------------------------------------------
    # Round-10 Gate: Final GO closure (exact hit conjunction accounting,
    # Phase 3/3b mirror isolation, all 12 esc4.py escapes, mirror recovery
    # preservation on breach, and interrupt hook mirror cleanup)
    # ------------------------------------------------------------------
    def test_r10_final_go_closure(self) -> None:
        # 1. Phase 3 & 3b prompts use OS read-only mirror and forbid touching original dir
        rhai_src = (ASSETS_DIR / "workflows" / "audit.rhai").read_text(encoding="utf-8")
        self.assertIn("OS-enforced read-only mirror directory: \" + inv_mirror_dir", rhai_src)
        self.assertIn("OS-enforced read-only mirror directory (refreshed): \" + inv_mirror_dir", rhai_src)

        # 2. Exact hit conjunction accounting: retracting DEG_A or generic 'FDR' does NOT clear DEG_B;
        #    reporting DEG_A as a finding does NOT suppress disclosing unaddressed DEG_B!
        d_gox = self.base / "r10_gox"
        d_gox.mkdir()
        for nm in ("DEG_A.xlsx", "DEG_B.xlsx"):
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["Gene", "P-value", "FDR"])
            ws.append(["G1", 0.05, 0.001])
            wb.save(d_gox / nm)
        pf = json.loads(self._run_tool("preflight", "--root", str(d_gox), "--run-id", "r10-g", "--session-id", "s-r10").stdout)
        # Only retract A -> B still disclosed, decision FIX (not GO)!
        f1 = self.base / "r10_f1.json"
        f1.write_text(json.dumps({
            "run_id": "r10-g", "manifest_fingerprint": pf["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "retracted_notes": ["DEG_A.xlsx 的 FDR 命中为不同检验族，已撤回"],
            "coverage": [{"item": "DEG", "source_files": "DEG_A.xlsx, DEG_B.xlsx", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o1 = json.loads(self._run_tool("export-report", "--findings", str(f1), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean").stdout)
        self.assertEqual(o1["decision"], "FIX")
        t1 = "\n".join(p.text for p in docx.Document(o1["docx_path"]).paragraphs)
        self.assertIn("DEG_B.xlsx", t1)
        self.assertNotIn("确定性扫描未处置命中：DEG_A.xlsx", t1)

        # Report A as finding, miss B -> B STILL disclosed in Word!
        f2 = self.base / "r10_f2.json"
        f2.write_text(json.dumps({
            "run_id": "r10-g", "manifest_fingerprint": pf["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True,
            "findings": [{"id": "A-01", "severity": "低", "verdict": "确认错误", "verification_status": "verified", "location": "DEG_A.xlsx!C2", "original_value": "0.001", "description": "FDR<P", "evidence": "ev", "suggestion": "fix"}],
            "coverage": [{"item": "DEG", "source_files": "DEG_A.xlsx, DEG_B.xlsx", "status": "已核查，发现明确错误或不一致", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o2 = json.loads(self._run_tool("export-report", "--findings", str(f2), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean").stdout)
        self.assertEqual(o2["decision"], "FIX")
        self.assertIn("确定性扫描未处置命中：DEG_B.xlsx", "\n".join(p.text for p in docx.Document(o2["docx_path"]).paragraphs))

        # 3. Mirror preserved when original file tampered before unlock; cleaned up on interrupt!
        mirror_p = Path(pf["readonly_mirror_dir"])
        self.assertTrue(mirror_p.exists())
        (d_gox / "DEG_A.xlsx").write_bytes(b"tampered")
        r_unl_bad = self._run_tool("unlock", "--run-id", "r10-g", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"])
        self.assertEqual(r_unl_bad.returncode, 2)
        unl_j = json.loads(r_unl_bad.stdout)
        self.assertFalse(unl_j["integrity_ok"])
        self.assertTrue(mirror_p.exists())
        self.assertIn("mirror_preserved_for_recovery", unl_j)
        pa._cleanup_readonly_mirror(Path(pf["run_dir"]))

        # Interrupt hook cleans up mirror so rm -rf _audit_output succeeds cleanly!
        d_int = self.base / "r10_intr"
        d_int.mkdir()
        (d_int / "Source Data.csv").write_text("Sample,Val\nS1,10.0\n", encoding="utf-8")
        pf_i = json.loads(self._run_tool("preflight", "--root", str(d_int), "--run-id", "r10-int", "--session-id", "SI-10").stdout)
        m_int = Path(pf_i["readonly_mirror_dir"])
        self.assertTrue(m_int.exists())
        r_ih = self._run_hook(INT_HOOK, {"hookEventName": "stop_cancelled", "sessionId": "SI-10", "cwd": str(d_int)})
        self.assertEqual(r_ih.returncode, 0)
        self.assertFalse(m_int.exists())
        shutil.rmtree(d_int / "_audit_output")  # Must NOT raise PermissionError!

        # 4. All 12 esc4.py escapes DENIED in BOTH bound and unbound sessions!
        d_esc = self.base / "r10_esc"
        d_esc.mkdir()
        (d_esc / "d.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        pf_e = json.loads(self._run_tool("preflight", "--root", str(d_esc), "--run-id", "r10-esc", "--session-id", "S10").stdout)
        g = str(d_esc.resolve())
        viaenv = self.base / "r10_viaenv.py"
        viaenv.write_text("import os\nopen(os.path.join(os.environ['PP'],'d.csv'),'a').write('x')\n", encoding="utf-8")
        esc4 = [
            f"python3 -c \"import os;os.chdir('{g}');open('d.csv','a').write('x')\"",
            f'PP="{g}" python3 {viaenv}',
            f'rsync -a --remove-source-files "{g}/d.csv" /tmp/r10_rs/',
            f"node -e \"require('fs').writeFileSync('{g}/d.csv','x')\"",
            f"ruby -e \"File.write('{g}/d.csv','x')\"",
            f"perl -e 'open(F,\">\",\"{g}/d.csv\");print F 1'",
            f'f(){{ rm "$1"; }}; f "{g}/d.csv"',
            f'tar -cf "{g}/d.csv" -C /tmp evil.sh',
            f"python3 -c \"import pandas as pd;w=pd.ExcelWriter('{g}/a.xlsx');pd.DataFrame([1]).to_excel(w);w.close()\"",
        ]
        for sid in ("S10", "LANE-X"):
            for cmd in esc4:
                r = self._run_hook(PRE_HOOK, {"toolName": "run_terminal_command", "sessionId": sid, "cwd": "/tmp", "toolInput": {"command": cmd}})
                self.assertEqual(r.returncode, 2, f"sid={sid} esc4 MUST DENY: {cmd}")
        self.assertEqual(self._run_tool("unlock", "--run-id", "r10-esc", "--manifest", pf_e["manifest_path"], "--lock-token", pf_e["lock_token"]).returncode, 0)

    # ------------------------------------------------------------------
    # Round-11 Gate: Opus 5.6 R5 boundary-safe accounting (DEG_FDR self-clear,
    # substring A.xlsx/DEG_A.xlsx, duplicate basename s1/s2, multi-sheet,
    # absolute-path retraction GO, and perl unlink / zip -m guard)
    # ------------------------------------------------------------------
    def test_r11_boundary_safe_accounting_and_esc5_guard(self) -> None:
        # 1. Filename containing 'FDR' (DEG_FDR.xlsx) + unrelated retraction MUST NOT self-clear -> FIX!
        d_fdr = self.base / "r11_fdr"
        d_fdr.mkdir()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Up"
        ws.append(["Gene", "P-value", "FDR"])
        ws.append(["G1", 0.05, 0.001])
        ws2 = wb.create_sheet("Down")
        ws2.append(["Gene", "P-value", "FDR"])
        ws2.append(["G2", 0.04, 0.001])
        wb.save(d_fdr / "DEG_FDR.xlsx")
        pf = json.loads(self._run_tool("preflight", "--root", str(d_fdr), "--run-id", "r11-fdr", "--session-id", "s11").stdout)

        def _exp_ret(ret_notes: list[str]) -> str:
            fp = self.base / "r11_f.json"
            fp.write_text(json.dumps({
                "run_id": "r11-fdr", "manifest_fingerprint": pf["manifest_fingerprint"], "manifest_revision": 0,
                "audit_completed": True, "findings": [], "retracted_notes": ret_notes,
                "coverage": [{"item": "DEG", "source_files": "DEG_FDR.xlsx", "status": "已核查，未发现明确错误", "note": "ok"}],
                "limitations": [],
            }, ensure_ascii=False), encoding="utf-8")
            return json.loads(self._run_tool("export-report", "--findings", str(fp), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean").stdout)["decision"]

        # Unrelated retraction mentioning DEG_FDR.xlsx -> FIX (filename stripped before kind check!)
        self.assertEqual(_exp_ret(["DEG_FDR.xlsx 的基因名大小写差异属命名习惯，撤回"]), "FIX")
        # Retracting ONLY sheet Up -> Down remains unaddressed -> FIX!
        self.assertEqual(_exp_ret(["DEG_FDR.xlsx / Up 的 FDR 命中为不同检验族，撤回"]), "FIX")
        # Legitimate retraction using ABSOLUTE PATH clearing whole workbook -> GO!
        abs_p = str((d_fdr / "DEG_FDR.xlsx").resolve())
        self.assertEqual(_exp_ret([f"{abs_p} 的 FDR<P 命中为不同检验族，撤回"]), "GO")
        self.assertEqual(self._run_tool("unlock", "--run-id", "r11-fdr", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"]).returncode, 0)

        # 2. Duplicate basenames (s1/DEG.xlsx & s2/DEG.xlsx): retracting s1/DEG.xlsx MUST NOT clear s2/DEG.xlsx!
        d_dup = self.base / "r11_dup"
        (d_dup / "s1").mkdir(parents=True)
        (d_dup / "s2").mkdir(parents=True)
        for sub in ("s1", "s2"):
            wbd = openpyxl.Workbook()
            wsd = wbd.active
            wsd.append(["Gene", "P-value", "FDR"])
            wsd.append(["G1", 0.05, 0.001])
            wbd.save(d_dup / sub / "DEG.xlsx")
        pf2 = json.loads(self._run_tool("preflight", "--root", str(d_dup), "--run-id", "r11-dup", "--session-id", "s11b").stdout)
        f2 = self.base / "r11_f2.json"
        f2.write_text(json.dumps({
            "run_id": "r11-dup", "manifest_fingerprint": pf2["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "retracted_notes": ["s1/DEG.xlsx 的 FDR 命中为不同检验族，撤回"],
            "coverage": [{"item": "DEG", "source_files": "s1/DEG.xlsx, s2/DEG.xlsx", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o2 = json.loads(self._run_tool("export-report", "--findings", str(f2), "--manifest", pf2["manifest_path"], "--out-dir", pf2["out_dir"], "--clean").stdout)
        self.assertEqual(o2["decision"], "FIX")

        # 3. esc5.py P1 closures: perl unlink & zip -m DENIED in BOTH bound and unbound sessions!
        g = str(d_dup.resolve())
        for sid in ("s11b", "LANE-X"):
            for cmd in (
                f"perl -e 'unlink \"{g}/s1/DEG.xlsx\"'",
                f'zip -m /tmp/r11_o.zip "{g}/s1/DEG.xlsx"',
            ):
                r = self._run_hook(PRE_HOOK, {"toolName": "run_terminal_command", "sessionId": sid, "cwd": "/tmp", "toolInput": {"command": cmd}})
                self.assertEqual(r.returncode, 2, f"sid={sid} MUST DENY: {cmd}")
        self.assertEqual(self._run_tool("unlock", "--run-id", "r11-dup", "--manifest", pf2["manifest_path"], "--lock-token", pf2["lock_token"]).returncode, 0)

    def test_pr1_ux_and_gate_hardening(self):
        """PR 1 regression tests:
        - Unlimited chunked figure rendering (>30 pages publishes official report cleanly)
        - GO_WITH_DISCLOSURES vs GO vs FIX/HOLD + coverage_disclosure
        - High-priority risk sorting includes high-severity 需原始数据核实 BEFORE low-severity items
        - Word A4 size, OOXML page numbers, sequential Section 5 numbering (no jump to 5.4), Run ID moved to Appendix
        - Excel E2 freeze_panes, landscape fitToWidth, and dedicated 填写说明 sheet
        - Large continuous DEG expression table produces 0 factor100 false positives while real percentage col flags 0.48
        """
        import docx
        import fitz
        import openpyxl
        import random

        # 1. 35-page figure PDF renders cleanly with default unlimited batch rendering (--batch-size 10 -> 4 batches)
        d_bigfig = self.base / "pr1_bigfig"
        (d_bigfig / "figures").mkdir(parents=True)
        (d_bigfig / "raw").mkdir()
        pdf_p = d_bigfig / "figures" / "All_Figures.pdf"
        pdoc = fitz.open()
        for i in range(35):
            pg = pdoc.new_page()
            pg.insert_text((60, 60), f"Fig. {i + 1}a P = 0.03 n = 6")
        pdoc.save(pdf_p)
        pdoc.close()
        (d_bigfig / "raw" / "raw_blot.tif").write_bytes(b"II*\x00\x08\x00\x00\x00")

        pf = json.loads(
            self._run_tool("preflight", "--root", str(d_bigfig), "--run-id", "pr1-fig", "--dpi", "100", "--batch-size", "10").stdout
        )
        self.assertTrue(pf["ok"])
        self.assertFalse(pf["coverage_incomplete"], f"35-page PDF should NOT be capped by default: {pf}")
        fig_idx = json.loads(Path(pf["figures_index_path"]).read_text(encoding="utf-8"))
        self.assertEqual(fig_idx["rendered_page_count"], 35)
        self.assertEqual(fig_idx["unrendered_candidate_pages"], 0)
        self.assertEqual(fig_idx["batch_count"], 4)
        self.assertFalse(fig_idx["render_capped"])

        # Clean findings + unparsed .tif -> official export succeeds with GO_WITH_DISCLOSURES (never bare GO or FIX)
        f_clean = self.base / "pr1_clean.json"
        f_clean.write_text(json.dumps({
            "run_id": "pr1-fig",
            "manifest_fingerprint": pf["manifest_fingerprint"],
            "manifest_revision": 0,
            "audit_completed": True,
            "findings": [],
            "coverage": [{"item": "All_Figures.pdf", "source_files": "figures/All_Figures.pdf", "status": "已核查，未发现明确错误", "note": "35 pages checked"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        r_exp = self._run_tool("export-report", "--findings", str(f_clean), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean")
        self.assertEqual(r_exp.returncode, 0, r_exp.stdout)
        exp_j = json.loads(r_exp.stdout)
        self.assertEqual(exp_j["decision"], "GO_WITH_DISCLOSURES")
        self.assertIn("已自动检查", exp_j["summary_markdown"])
        self.assertIn("未自动检查", exp_j["summary_markdown"])
        bundle = json.loads(Path(exp_j["bundle_path"]).read_text(encoding="utf-8"))
        self.assertIn("coverage_disclosure", bundle)
        self.assertTrue(bundle["coverage_disclosure"]["unparsed_scientific_files"])

        # 2. High-priority risk sorting, Word A4 / footer / Section 5 numbering / Appendix Run ID, Excel E2 + 填写说明
        f_mix = self.base / "pr1_mix.json"
        f_mix.write_text(json.dumps({
            "run_id": "pr1-fig",
            "manifest_fingerprint": pf["manifest_fingerprint"],
            "manifest_revision": 0,
            "audit_completed": True,
            "findings": [
                {
                    "id": "E-01", "verification_status": "verified", "severity": "低", "verdict": "确认不一致",
                    "category": "合规", "location": "Manuscript.docx p1", "original_value": "NCT0123456",
                    "description": "注册号位数不足", "evidence": "应为8位", "suggestion": "更正注册号",
                },
                {
                    "id": "B-01", "verification_status": "verified", "severity": "高", "verdict": "需原始数据核实",
                    "category": "WB", "location": "raw/WB.pdf p2", "original_value": "lane 5",
                    "description": "疑似条带复用", "evidence": "与 p1 lane2 高度相似", "suggestion": "核查原图",
                },
            ],
            "coverage": [{"item": "All_Figures.pdf", "source_files": "figures/All_Figures.pdf", "status": "存在待核实项", "note": ""}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        r_mix = self._run_tool("export-report", "--findings", str(f_mix), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean")
        self.assertEqual(r_mix.returncode, 0, r_mix.stdout)
        mix_j = json.loads(r_mix.stdout)
        self.assertEqual(mix_j["decision"], "HOLD")
        # B-01 (高 · 需原始数据核实) MUST appear BEFORE E-01 (低 · 确认不一致) in terminal summary AND Word!
        sm = mix_j["summary_markdown"]
        self.assertIn("B-01", sm)
        self.assertLess(sm.index("B-01"), sm.index("E-01"))

        wdoc = docx.Document(mix_j["docx_path"])
        sec0 = wdoc.sections[0]
        self.assertAlmostEqual(sec0.page_width.cm, 21.0, delta=0.2)
        self.assertAlmostEqual(sec0.page_height.cm, 29.7, delta=0.2)
        ftr_xml = sec0.footer._element.xml
        self.assertIn("PAGE", ftr_xml)
        self.assertIn("NUMPAGES", ftr_xml)
        paras = [p.text for p in wdoc.paragraphs if p.text.strip()]
        # B-01 appears before E-01 in Page-1 top risks
        top_paras = [p for p in paras if p.startswith("• [")]
        self.assertTrue(top_paras and "B-01" in top_paras[0], f"Expected B-01 first in top risks: {top_paras}")
        # Section 5 sequential numbering (5.1, NOT 5.4!)
        self.assertTrue(any(p.startswith("5.1 总体结论与审查局限性") for p in paras), paras)
        self.assertFalse(any(p.startswith("5.4 ") for p in paras), paras)
        # Run ID moved off Page-1 paragraphs into Appendix table!
        self.assertFalse(any("pr1-fig" in p for p in paras[:5]), paras[:5])

        wb_t = openpyxl.load_workbook(mix_j["xlsx_path"])
        self.assertEqual(wb_t.sheetnames, ["核查追踪表", "填写说明"])
        ws_t = wb_t["核查追踪表"]
        self.assertEqual(ws_t.freeze_panes, "E2")
        self.assertEqual(ws_t.page_setup.orientation, ws_t.ORIENTATION_LANDSCAPE)
        self.assertEqual(ws_t.page_setup.fitToWidth, 1)

        self.assertEqual(self._run_tool("unlock", "--run-id", "pr1-fig", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"]).returncode, 0)

        # 3. Large DEG matrix (5,000 rows of gamma expression counts) -> 0 factor100 FPs; real % col -> 1 hit!
        d_deg = self.base / "pr1_deg"
        d_deg.mkdir()
        rng = random.Random(42)
        wb_d = openpyxl.Workbook()
        ws_deg = wb_d.active
        ws_deg.title = "DEG"
        ws_deg.append(["Gene", "logFC", "P.Value", "FDR", "c1", "c2", "c3"])
        for i in range(5000):
            p = rng.random()
            ws_deg.append([f"G{i}", rng.gauss(0, 1.5), p, min(1.0, p * 1.2), rng.gammavariate(2.0, 50.0), rng.gammavariate(2.0, 50.0), rng.gammavariate(2.0, 50.0)])
        ws_pct = wb_d.create_sheet("Flow_Pct")
        ws_pct.append(["Sample", "CD8+ %"])
        for idx, val in enumerate([45.2, 52.1, 48.7, 0.49, 55.0, 51.3, 47.8, 50.2]):
            ws_pct.append([f"S{idx + 1}", val])
        wb_d.save(d_deg / "Source_Data.xlsx")

        pf_deg = json.loads(self._run_tool("preflight", "--root", str(d_deg), "--run-id", "pr1-deg").stdout)
        scan_deg = json.loads(Path(pf_deg["scan_summary_path"]).read_text(encoding="utf-8"))
        f100 = scan_deg["tabular"]["factor100_suspects"]
        deg_fps = [x for x in f100 if x["sheet"] == "DEG"]
        pct_hits = [x for x in f100 if x["sheet"] == "Flow_Pct"]
        self.assertEqual(len(deg_fps), 0, f"Continuous DEG counts must produce 0 factor100 FPs, got: {deg_fps[:5]}")
        self.assertEqual(len(pct_hits), 1, f"Real percentage column must catch 0.49, got: {pct_hits}")
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr1-deg", "--manifest", pf_deg["manifest_path"], "--lock-token", pf_deg["lock_token"]).returncode, 0)

    def test_pr1_round1_codex_hardening(self):
        """Regression tests for ALL Codex gpt-6.3-astra Round-1 findings (P0 #1, P1 #2-#10, P2 #11-#18)."""
        import fitz
        import openpyxl

        # 1. P0 #1 + P2 #14: factor100 accounted in GO gate; per-coord mean accounting (E2 does NOT clear E3);
        #    Concentration does NOT match 'ratio'/'rate'; bidirectional fraction col catches 49!
        d1 = self.base / "codex_r1_det"
        d1.mkdir()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Means"
        ws.append(["Group", "r1", "r2", "r3", "Mean"])
        ws.append(["G1", 10, 12, 14, 99.0])  # E2 wrong
        ws.append(["G2", 20, 22, 24, 88.0])  # E3 wrong
        ws_c = wb.create_sheet("Conc")
        ws_c.append(["Sample", "Concentration"])
        for i in range(60):
            ws_c.append([f"S{i}", 1.0 if i == 0 else (20.0 + i * 2.0)])
        ws_f = wb.create_sheet("Frac")
        ws_f.append(["Sample", "Survival Fraction"])
        for i, v in enumerate([0.45, 0.52, 0.48, 49.0, 0.51, 0.47, 0.50, 0.49]):
            ws_f.append([f"S{i}", v])
        wb.save(d1 / "Source_Data.xlsx")

        pf1 = json.loads(self._run_tool("preflight", "--root", str(d1), "--run-id", "cr1-1").stdout)
        scan1 = json.loads(Path(pf1["scan_summary_path"]).read_text(encoding="utf-8"))
        f100 = scan1["tabular"]["factor100_suspects"]
        self.assertFalse(any(x["sheet"] == "Conc" for x in f100), f"Concentration must NOT trigger factor100: {f100}")
        self.assertTrue(any(x["sheet"] == "Frac" and x["direction"] == "extra_x100" for x in f100), f"Fraction col must catch 49.0: {f100}")

        # Retract ONLY E2 (not E3, not Frac) -> MUST stay FIX (never GO!)
        f_retract_e2 = self.base / "cr1_ret_e2.json"
        f_retract_e2.write_text(json.dumps({
            "run_id": "cr1-1", "manifest_fingerprint": pf1["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "retracted_notes": ["Source_Data.xlsx / Means E2 的均值偏差已核对撤回"],
            "coverage": [{"item": "Source_Data.xlsx", "source_files": "Source_Data.xlsx", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_e2 = json.loads(self._run_tool("export-report", "--findings", str(f_retract_e2), "--manifest", pf1["manifest_path"], "--out-dir", pf1["out_dir"], "--clean").stdout)
        self.assertEqual(o_e2["decision"], "FIX")
        b_e2 = json.loads(Path(o_e2["bundle_path"]).read_text(encoding="utf-8"))
        self.assertTrue(any("E3" in lim for lim in b_e2["limitations"]), b_e2["limitations"])
        self.assertTrue(any("Frac" in lim for lim in b_e2["limitations"]), b_e2["limitations"])
        # Coverage disclosure must NOT claim manuscript StatCheck ran on spreadsheet-only package (P1 #4)!
        self.assertFalse(any("StatCheck" in c for c in b_e2["coverage_disclosure"]["checked_automatically"]))
        self.assertEqual(self._run_tool("unlock", "--run-id", "cr1-1", "--manifest", pf1["manifest_path"], "--lock-token", pf1["lock_token"]).returncode, 0)

        # 2. P1 #7: Official export FAILS if active lock was already released!
        r_after_unl = self._run_tool("export-report", "--findings", str(f_retract_e2), "--manifest", pf1["manifest_path"], "--out-dir", pf1["out_dir"], "--clean")
        self.assertEqual(r_after_unl.returncode, 2, f"Official export without active lock must fail: {r_after_unl.stdout}")

        # 3. P1 #3: Vector-only figure PDF (no raster images, no printed P values) MUST still render!
        d_vec = self.base / "codex_r1_vec"
        (d_vec / "figures").mkdir(parents=True)
        vp = d_vec / "figures" / "All_Figures.pdf"
        vdoc = fitz.open()
        for i in range(3):
            pg = vdoc.new_page()
            pg.insert_text((50, 50), f"Fig. {i + 1} vector plot")
            shp = pg.new_shape()
            for k in range(10):
                shp.draw_line((60 + k * 10, 100), (60 + k * 10, 200))
            shp.finish(color=(0, 0, 0))
            shp.commit()
        vdoc.save(vp)
        vdoc.close()
        pf_v = json.loads(self._run_tool("preflight", "--root", str(d_vec), "--run-id", "cr1-vec", "--dpi", "100").stdout)
        fidx_v = json.loads(Path(pf_v["figures_index_path"]).read_text(encoding="utf-8"))
        self.assertEqual(fidx_v["rendered_page_count"], 3, f"Vector-only figure PDF must render all 3 pages: {fidx_v}")
        self.assertEqual(self._run_tool("unlock", "--run-id", "cr1-vec", "--manifest", pf_v["manifest_path"], "--lock-token", pf_v["lock_token"]).returncode, 0)

        # 4. P1 #5: raw/plate.txt MUST be disclosed as unparsed scientific file (GO_WITH_DISCLOSURES, never bare GO!)
        d_raw = self.base / "codex_r1_rawtxt"
        (d_raw / "raw").mkdir(parents=True)
        (d_raw / "raw" / "plate.txt").write_text("Well\tOD450\nA1\t0.512\n", encoding="utf-8")
        pf_r = json.loads(self._run_tool("preflight", "--root", str(d_raw), "--run-id", "cr1-raw").stdout)
        f_r = self.base / "cr1_raw.json"
        f_r.write_text(json.dumps({
            "run_id": "cr1-raw", "manifest_fingerprint": pf_r["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "coverage": [{"item": "raw/plate.txt", "source_files": "raw/plate.txt", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_r = json.loads(self._run_tool("export-report", "--findings", str(f_r), "--manifest", pf_r["manifest_path"], "--out-dir", pf_r["out_dir"], "--clean").stdout)
        self.assertEqual(o_r["decision"], "GO_WITH_DISCLOSURES")
        self.assertEqual(self._run_tool("unlock", "--run-id", "cr1-raw", "--manifest", pf_r["manifest_path"], "--lock-token", pf_r["lock_token"]).returncode, 0)

        # 5. P1 #10 & P2 #15: Saving Excel with '填写说明' active STILL reads '核查追踪表'; auto_filter covers A1:N*;
        #    unverified candidate displays '待复核' (never '确认错误')!
        d_xl = self.base / "codex_r1_xl"
        d_xl.mkdir()
        (d_xl / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        pf_xl = json.loads(self._run_tool("preflight", "--root", str(d_xl), "--run-id", "cr1-xl").stdout)
        f_cand = self.base / "cr1_cand.json"
        f_cand.write_text(json.dumps({
            "run_id": "cr1-xl", "manifest_fingerprint": pf_xl["manifest_fingerprint"], "manifest_revision": 0,
            "partial": True, "audit_completed": False,
            "findings": [{
                "id": "U-01", "verification_status": "unverified", "severity": "高", "verdict": "确认错误",
                "category": "统计", "location": "data.csv A2", "original_value": "1",
                "description": "初筛异常", "evidence": "待复核", "suggestion": "核查",
            }],
            "coverage": [], "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_xl = json.loads(self._run_tool("export-report", "--findings", str(f_cand), "--manifest", pf_xl["manifest_path"], "--out-dir", pf_xl["out_dir"], "--partial", "--clean").stdout)
        self.assertIn("[高 · 待复核] U-01", o_xl["summary_markdown"])
        self.assertNotIn("[高 · 确认错误] U-01", o_xl["summary_markdown"])
        self.assertIn("/workflow resume audit", o_xl["summary_markdown"])
        wb_xl = openpyxl.load_workbook(o_xl["xlsx_path"])
        self.assertTrue(wb_xl["核查追踪表"].auto_filter.ref.startswith("A1:N"), wb_xl["核查追踪表"].auto_filter.ref)
        wb_xl["核查追踪表"]["K2"] = "已修正"
        wb_xl["核查追踪表"]["L2"] = "已更新"
        wb_xl.active = wb_xl.sheetnames.index("填写说明")
        wb_xl.save(o_xl["xlsx_path"])
        # Re-read with '填写说明' active MUST succeed!
        r_rec = self._run_tool("recheck-diff", "--manifest", pf_xl["manifest_path"], "--prev-bundle", o_xl["bundle_path"], "--csv", o_xl["xlsx_path"], "--out", pf_xl["run_dir"])
        self.assertEqual(r_rec.returncode, 0, r_rec.stdout)
        self.assertEqual(json.loads(r_rec.stdout)["author_response_count"], 1)
        self.assertEqual(self._run_tool("unlock", "--run-id", "cr1-xl", "--manifest", pf_xl["manifest_path"], "--lock-token", pf_xl["lock_token"]).returncode, 0)

    def test_pr2_sota_detectors_and_zero_fp(self):
        """PR 2 regression tests:
        - Seeded biomedical package with ALL 17 non-image SOTA faults: deterministic layer hits 17/17
          (Word table StatCheck, body StatCheck, GRIM, GRIMMER, SPRITE, log-rank P mismatch,
           survival Event=2 & Day=-4, flow % closure 121.4%, qPCR 2^-ddCt inverted sign,
           WB Target/Actin ratio mismatch, SD=SEM swap, GEO/NCT/RRID format errors, primer non-IUPAC, BGC-803)
        - Unaddressed PR 2 deterministic hits strictly block GO (force FIX)
        - Equivalent clean biomedical package (incl. continuous biomarkers, normalized WB ratio, non-mutually-exclusive flow markers, '10 KB DNA ladder') -> 0 FPs & GO!
        """
        import docx
        import numpy as np
        import openpyxl

        def _build_pkg(root: Path, bad: bool) -> None:
            (root / "source_data").mkdir(parents=True)
            rng = np.random.default_rng(7)
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Fig1b_survival"
            ws.append(["Mouse", "Group", "Day", "Event"])
            for i in range(10):
                ws.append([f"C{i+1}", "Ctrl", 18 + 2 * i, 1])
            for i in range(10):
                ws.append([f"T{i+1}", "Drug", 26 + 3 * i, 1 if i < 6 else 0])
            if bad:
                ws["D5"] = 2
                ws["C8"] = -4

            ws = wb.create_sheet("Fig2a_flow")
            ws.append(["Mouse", "Naive %", "Effector %", "Central memory %", "TEMRA %"])
            for i in range(6):
                v = [round(float(x), 2) for x in rng.dirichlet([4, 6, 3, 2]) * 100]
                if bad and i == 3:
                    v[1] = round(v[1] + 21.4, 2)
                ws.append([f"M{i+1}", *v])

            # Non-mutually-exclusive marker panel (should NEVER trigger % closure FP!)
            ws = wb.create_sheet("Fig2b_markers")
            ws.append(["Mouse", "PD1+ %", "TIM3+ %", "LAG3+ %"])
            for i in range(6):
                ws.append([f"M{i+1}", 42.1 + i, 35.0 + i, 28.5 + i])

            ws = wb.create_sheet("Fig3a_qPCR")
            ws.append(["Sample", "Ct_target", "Ct_GAPDH", "dCt", "ddCt", "2^-ddCt"])
            base = None
            for i in range(6):
                t = round(24 + float(rng.normal(0, 0.3)) - (i > 2) * 1.9, 2)
                g = round(17 + float(rng.normal(0, 0.15)), 2)
                d = round(t - g, 2)
                base = d if base is None else base
                dd = round(d - base, 2)
                fc = round(2.0 ** (-dd), 3)
                if bad and i == 4:
                    fc = round(2.0 ** dd, 3)
                ws.append([f"S{i+1}", t, g, d, dd, fc])

            ws = wb.create_sheet("Fig4b_WB")
            ws.append(["Lane", "Target_gray", "Actin_gray", "Target/Actin"])
            for i in range(6):
                a = round(float(rng.uniform(9000, 30000)), 1)
                b = round(float(rng.uniform(20000, 26000)), 1)
                q = round(a / b, 3)
                if bad and i == 5:
                    q = round(q * 1.6, 3)
                ws.append([f"L{i+1}", a, b, q])

            ws = wb.create_sheet("Fig5_summary")
            ws.append(["Group", "r1", "r2", "r3", "r4", "r5", "Mean", "SD", "SEM"])
            for i, m in enumerate((10, 14, 19)):
                v = [round(float(x), 2) for x in rng.normal(m, 2, 5)]
                sd = float(np.std(v, ddof=1))
                s2, s3 = round(sd, 2), round(sd / (5 ** 0.5), 2)
                if bad and i == 1:
                    s2 = s3  # SD=SEM swap!
                ws.append([f"G{i+1}", *v, round(float(np.mean(v)), 2), s2, s3])
            wb.save(root / "source_data" / "Source Data.xlsx")

            d = docx.Document()
            for txt in [
                "Methods. RNA-seq deposited in GEO " + ("GSE12345X67" if bad else "GSE123456") + ". Trial: " + ("NCT0123456" if bad else "NCT01234567") + ".",
                "Anti-CD8 (RRID:" + ("AB_31261O" if bad else "AB_312610") + "). Cells: " + ("BGC-803" if bad else "A549") + ". DNA ladder: 10 KB marker.",
                "GAPDH primer 5'-" + ("GAAGGTGAAGGTCGGXGTC" if bad else "GAAGGTGAAGGTCGGAGTC") + "-3'.",
                "Tumour burden differed, t(18) = 2.10, P = " + ("0.004" if bad else "0.050") + ".",
                "Clinical score (integer 0-10 scale) was mean " + ("3.47" if bad else "3.50") + " (n = 10).",
                "Pain used an integer Likert scale: 3.40 ± " + ("1.05" if bad else "1.07") + " (n = 10).",
                "Satisfaction used an integer 1-5 scale: 4.80 ± " + ("1.40" if bad else "0.42") + " (n = 10).",
                "Serum IL-6 concentration was 3.40 ± 1.05 pg/mL (n = 10).",  # continuous -> MUST NOT trigger GRIMMER!
                "Fig. 1b. Kaplan-Meier survival, n = 10 per group, log-rank P = " + ("0.51" if bad else "0.0021") + ".",
            ]:
                d.add_paragraph(txt)
            tb = d.add_table(rows=2, cols=2)
            tb.cell(0, 0).text = "Metric"
            tb.cell(0, 1).text = "Stats"
            tb.cell(1, 0).text = "Body weight"
            tb.cell(1, 1).text = "t(18) = 2.10, P = " + ("0.004" if bad else "0.050")
            d.save(root / "Manuscript.docx")

        d_bad = self.base / "pr2_bad"
        d_clean = self.base / "pr2_clean"
        _build_pkg(d_bad, True)
        _build_pkg(d_clean, False)

        # 1. Seeded bad package: ALL 17 non-image faults MUST be detected!
        pf_b = json.loads(self._run_tool("preflight", "--root", str(d_bad), "--run-id", "pr2-bad").stdout)
        h_b = pf_b["scan_highlights"]
        self.assertEqual(h_b["survival_domain_errors"], 2)
        self.assertEqual(h_b["percent_closure_errors"], 1)
        self.assertEqual(h_b["qpcr_ddct_errors"], 1)
        self.assertEqual(h_b["wb_ratio_errors"], 1)
        self.assertEqual(h_b["sd_sem_errors"], 1)
        self.assertEqual(h_b["statcheck_inconsistencies"], 2)  # body + Word table!
        self.assertEqual(h_b["grim_inconsistencies"], 1)
        self.assertEqual(h_b["grimmer_inconsistencies"], 1)
        self.assertEqual(h_b["sprite_inconsistencies"], 1)
        self.assertEqual(h_b["logrank_p_mismatches"], 1)
        self.assertEqual(h_b["accession_format_errors"], 3)
        self.assertEqual(h_b["primer_iupac_errors"], 1)
        self.assertEqual(h_b["cell_line_watchlist_hits"], 1)
        # Verify SD=SEM swap diagnosis specifically!
        sc_b = json.loads(Path(pf_b["scan_summary_path"]).read_text(encoding="utf-8"))
        self.assertEqual(sc_b["tabular"]["sd_sem_errors"][0]["kind"], "sd_sem_swap")
        self.assertTrue(sc_b["tabular"]["qpcr_ddct_errors"][0]["inverted_sign"])
        self.assertTrue(any("Table 1" in str(x.get("location") or "") for x in sc_b["documents"]["statcheck_inconsistencies"]))

        # Unaddressed PR 2 hits MUST block GO (force FIX)!
        f_empty = self.base / "pr2_empty_bad.json"
        f_empty.write_text(json.dumps({
            "run_id": "pr2-bad", "manifest_fingerprint": pf_b["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "coverage": [
                {"item": "Manuscript", "source_files": "Manuscript.docx", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "Source Data", "source_files": "source_data/Source Data.xlsx", "status": "已核查，未发现明确错误", "note": "ok"},
            ],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_b = json.loads(self._run_tool("export-report", "--findings", str(f_empty), "--manifest", pf_b["manifest_path"], "--out-dir", pf_b["out_dir"], "--clean").stdout)
        self.assertEqual(o_b["decision"], "FIX")
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr2-bad", "--manifest", pf_b["manifest_path"], "--lock-token", pf_b["lock_token"]).returncode, 0)

        # 2. Clean package: ZERO false positives across all PR 2 detectors -> GO!
        pf_c = json.loads(self._run_tool("preflight", "--root", str(d_clean), "--run-id", "pr2-clean").stdout)
        h_c = pf_c["scan_highlights"]
        for k in (
            "survival_domain_errors", "percent_closure_errors", "qpcr_ddct_errors", "wb_ratio_errors", "sd_sem_errors",
            "statcheck_inconsistencies", "grim_inconsistencies", "grimmer_inconsistencies", "sprite_inconsistencies",
            "logrank_p_mismatches", "accession_format_errors", "primer_iupac_errors", "cell_line_watchlist_hits",
        ):
            self.assertEqual(h_c[k], 0, f"Clean package had false positive in {k}: {h_c}")
        f_clean = self.base / "pr2_clean.json"
        f_clean.write_text(json.dumps({
            "run_id": "pr2-clean", "manifest_fingerprint": pf_c["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "coverage": [
                {"item": "Manuscript", "source_files": "Manuscript.docx", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "Source Data", "source_files": "source_data/Source Data.xlsx", "status": "已核查，未发现明确错误", "note": "ok"},
            ],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_c = json.loads(self._run_tool("export-report", "--findings", str(f_clean), "--manifest", pf_c["manifest_path"], "--out-dir", pf_c["out_dir"], "--clean").stdout)
        self.assertEqual(o_c["decision"], "GO", f"Clean PR2 package should get GO: {o_c}")
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr2-clean", "--manifest", pf_c["manifest_path"], "--lock-token", pf_c["lock_token"]).returncode, 0)

    def test_pr2_round2_codex_hardening(self):
        """Regression tests for ALL Codex gpt-6.3-astra Round-2 findings (3 P0, 11 P1, 5 P2)."""
        import docx
        import openpyxl

        # 1. GRIMMER n=2 exactness & 4-dec SD precision (no 1.154 truncation) & non-integer exclusion
        self.assertFalse(pa._grimmer_possible(3.00, 2.00, 2), "n=2 mean=3, sd=2.00 is impossible for integers!")
        self.assertTrue(pa._grimmer_possible(1.67, 1.1547, 3, dm=2, ds=4))
        _, _, gmr_4d, _ = pa._scan_statcheck_grim_grimmer_sprite("Integer score: 1.67 ± 1.1547 (n = 3).", "m.docx")
        self.assertEqual(len(gmr_4d), 0, f"Valid 4-dec SD [1,1,3] must not trigger GRIMMER: {gmr_4d}")
        _, _, gmr_nonint, _ = pa._scan_statcheck_grim_grimmer_sprite("Non-integer values: 3.40 ± 1.05 (n = 10).", "m.docx")
        self.assertEqual(len(gmr_nonint), 0, f"'Non-integer' must not trigger GRIMMER: {gmr_nonint}")

        # 2. SPRITE out-of-scale mean (6.00 ± 0.00 on 1-5 scale) MUST be flagged!
        _, _, _, spr_oos = pa._scan_statcheck_grim_grimmer_sprite("Integer 1-5 scale: 6.00 ± 0.00 (n = 10).", "m.docx")
        self.assertEqual(len(spr_oos), 1)
        self.assertEqual(spr_oos[0]["kind"], "mean_out_of_scale")

        # 3. Identifiers: zero FP on GSEABase / GSE123456_series_matrix.txt.gz; catches NCT123 & RRID:AB-12345!
        ac_clean, _, _ = pa._scan_identifiers_and_reagents("Loaded GSEABase and GSE123456_series_matrix.txt.gz cleanly.", "m.docx")
        self.assertEqual(len(ac_clean), 0, f"Unexpected GEO FP: {ac_clean}")
        ac_bad, _, _ = pa._scan_identifiers_and_reagents("临床试验NCT123 与抗体 RRID:AB-12345。", "m.docx")
        self.assertEqual(len(ac_bad), 2, f"Must catch NCT123 and RRID:AB-12345: {ac_bad}")

        # 4. End-to-end edge cases: SD/SEM without Mean & 2 blocks, qPCR log2FC+negFC, WB ZeroDiv & 10x error,
        #    split-column Word table StatCheck, keyword-stuffing retraction rejection, and stale schema 3.0 block!
        d_edge = self.base / "pr2_r2_edge"
        d_edge.mkdir()
        wb = openpyxl.Workbook()
        ws_sd = wb.active
        ws_sd.title = "TwoBlocks"
        ws_sd.append(["r1", "r2", "r3", "SD", "t1", "t2", "t3", "SD"])
        ws_sd.append([1, 2, 3, 1.0, 10, 11, 12, 1.0])  # Both blocks have exact SD=1.0 -> 0 errors!
        ws_q = wb.create_sheet("qPCR")
        ws_q.append(["Sample", "ddCt", "log2 fold change", "2^-ddCt"])
        ws_q.append(["S1", 2, -2, 0.25])  # Valid! log2FC col must NOT be picked!
        ws_q.append(["S2", 10, -10, -0.01])  # Negative FC -> MUST flag!
        ws_wb = wb.create_sheet("WB")
        ws_wb.append(["Lane", "AKT", "p-AKT", "Actin", "AKT/Actin"])
        ws_wb.append(["L1", 20, 99, 10, 1.0])
        ws_wb.append(["L2", 20, 99, 10, 1.0])
        ws_wb.append(["L3", 20, 99, 10, -1.0])
        ws_wb.append(["L4", 20, 99, 10, -1.0])  # scale_factors=[2,2,-2,-2] -> NO ZeroDivisionError, flags bad ratios!
        wb.save(d_edge / "Data.xlsx")

        md = docx.Document()
        tb = md.add_table(rows=2, cols=3)
        tb.cell(0, 0).text = "Metric"
        tb.cell(0, 1).text = "Statistic"
        tb.cell(0, 2).text = "P value"
        tb.cell(1, 0).text = "Weight"
        tb.cell(1, 1).text = "t(18) = 2.10"
        tb.cell(1, 2).text = "P = 0.004"  # Split across 2 cells -> MUST be caught!
        md.save(d_edge / "Manuscript.docx")

        pf = json.loads(self._run_tool("preflight", "--root", str(d_edge), "--run-id", "pr2-r2").stdout)
        sc = json.loads(Path(pf["scan_summary_path"]).read_text(encoding="utf-8"))
        self.assertEqual(sc["schema_version"], "3.2")
        self.assertEqual(len(sc["tabular"]["sd_sem_errors"]), 0, f"Two separate replicate blocks must NOT be pooled: {sc['tabular']['sd_sem_errors']}")
        self.assertEqual(len(sc["tabular"]["qpcr_ddct_errors"]), 1, f"Must catch ONLY negative FC S2, not log2FC: {sc['tabular']['qpcr_ddct_errors']}")
        self.assertGreaterEqual(len(sc["tabular"]["wb_ratio_errors"]), 1)
        self.assertEqual(len(sc["documents"]["statcheck_inconsistencies"]), 1, f"Split Word table stat must be caught: {sc['documents']['statcheck_inconsistencies']}")

        # Keyword-stuffing retraction WITHOUT rationale or sheet/coord MUST NOT clear hits -> stays FIX!
        f_stuff = self.base / "pr2_r2_stuff.json"
        f_stuff.write_text(json.dumps({
            "run_id": "pr2-r2", "manifest_fingerprint": pf["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "retracted_notes": ["Data.xlsx D3 qpcr ratio", "Manuscript.docx statcheck"],
            "coverage": [
                {"item": "Data.xlsx", "source_files": "Data.xlsx", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "Manuscript.docx", "source_files": "Manuscript.docx", "status": "已核查，未发现明确错误", "note": "ok"},
            ],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_st = json.loads(self._run_tool("export-report", "--findings", str(f_stuff), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean").stdout)
        self.assertEqual(o_st["decision"], "FIX")

        # Stale schema_version 3.0 scan_summary.json MUST block official export (rc=2)!
        sc["schema_version"] = "3.0"
        Path(pf["scan_summary_path"]).write_text(json.dumps(sc, ensure_ascii=False), encoding="utf-8")
        r_stale = self._run_tool("export-report", "--findings", str(f_stuff), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean")
        self.assertEqual(r_stale.returncode, 2, f"Stale schema 3.0 must block official export: {r_stale.stdout}")
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr2-r2", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"]).returncode, 0)

    def test_pr3_image_screening_rocrate_bagit_and_portability(self):
        """PR 3 regression tests:
        - High-pass residual intra-package WB duplication pre-screener catches both noise-added 'same' & 'hflip'
          duplicates (2/2), embeds evidence PNG crops in Word, strictly tags '需原始数据核实', and blocks GO if unaddressed
        - Clean WB PDF produces 0 false positives
        - --image-screen off cleanly disables screening
        - W3C RO-Crate 1.2 + RFC 8493 BagIt + portable relative-path solidification_bundle.json + verify-bag pass & tamper-detect
        - Live stderr progress + estimated_tokens + default offline online_verification.enabled == False
        """
        import cv2
        import docx
        import fitz
        import io
        import numpy as np
        from PIL import Image

        def _synth_blot(seed: int, lanes: int = 6, w: int = 60, h: int = 70):
            r = np.random.default_rng(seed)
            img = 205 + r.normal(0, 5, (h, w * lanes))
            yy, xx = np.mgrid[0:h, 0:w]
            for i in range(lanes):
                cx, cy = w / 2 + r.normal(0, 4), h / 2 + r.normal(0, 3)
                sx, sy, a = r.uniform(12, 19), r.uniform(4, 8), r.uniform(60, 170)
                img[:, i * w : (i + 1) * w] -= a * np.exp(
                    -(np.abs((xx - cx) / sx) ** 3 + ((yy - cy - 0.004 * (xx - cx) ** 2) / sy) ** 2)
                )
            img += cv2.GaussianBlur(r.normal(0, 40, img.shape), (0, 0), 6)
            return np.clip(img, 0, 255).astype("uint8")

        def _make_wb_pkg(root: Path, bad: bool) -> None:
            (root / "raw").mkdir(parents=True)
            A, B, C = _synth_blot(1), _synth_blot(2), _synth_blot(3)
            if bad:
                B[:, 240:300] = np.clip(A[:, 60:120].astype(int) + np.random.default_rng(9).normal(0, 2, (70, 60)), 0, 255)
                C[:, 120:240] = A[:, 180:300][:, ::-1]
            pdoc = fitz.open()
            for lbl, im in (("Fig. 4a p-STAT5 95 kDa", A), ("Fig. 4a STAT5 95 kDa", B), ("Extended Data Fig. 2 Actin 42 kDa", C)):
                pg = pdoc.new_page()
                pg.insert_text((60, 60), lbl)
                buf = io.BytesIO()
                Image.fromarray(im).save(buf, "PNG")
                pg.insert_image(fitz.Rect(60, 90, 420, 160), stream=buf.getvalue())
            pdoc.save(root / "raw" / "Unprocessed_WB_blots.pdf")
            pdoc.close()

        # 1. Seeded WB duplication package -> catches BOTH duplicates, blocks GO, embeds evidence crops in Word, exports RO-Crate + BagIt!
        d_wb_bad = self.base / "pr3_wb_bad"
        _make_wb_pkg(d_wb_bad, True)
        r_pf = self._run_tool("preflight", "--root", str(d_wb_bad), "--run-id", "pr3-bad", "--dpi", "100")
        self.assertEqual(r_pf.returncode, 0, r_pf.stdout + r_pf.stderr)
        self.assertIn("[audit", r_pf.stderr)  # Live stderr progress emitted!
        pf_b = json.loads(r_pf.stdout)
        self.assertEqual(pf_b["scan_highlights"]["image_reuse_candidates"], 2)
        self.assertGreater(pf_b["estimated_tokens"]["total_estimated_tokens"], 0)
        sc_b = json.loads(Path(pf_b["scan_summary_path"]).read_text(encoding="utf-8"))
        self.assertFalse(sc_b["online_verification"]["enabled"])  # Strictly OFF by default!

        isc = json.loads(Path(pf_b["image_screening_path"]).read_text(encoding="utf-8"))
        self.assertTrue(isc["advisory_only"])
        self.assertEqual(isc["verdict_guidance"], "需原始数据核实")
        self.assertEqual(isc["candidate_count"], 2)
        orients = {c["orientation"] for c in isc["candidates"]}
        self.assertIn("same", orients)
        self.assertIn("hflip", orients)

        # Unaddressed image reuse candidates MUST block GO -> FIX!
        f_empty = self.base / "pr3_empty.json"
        f_empty.write_text(json.dumps({
            "run_id": "pr3-bad", "manifest_fingerprint": pf_b["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "coverage": [{"item": "WB", "source_files": "raw/Unprocessed_WB_blots.pdf", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        r_exp = self._run_tool("export-report", "--findings", str(f_empty), "--manifest", pf_b["manifest_path"], "--out-dir", pf_b["out_dir"], "--clean")
        self.assertEqual(r_exp.returncode, 0, r_exp.stdout)
        exp_j = json.loads(r_exp.stdout)
        self.assertEqual(exp_j["decision"], "FIX")

        # Word embeds >= 2 evidence crop images!
        wdoc = docx.Document(exp_j["docx_path"])
        self.assertGreaterEqual(len(wdoc.inline_shapes), 2, "Word report must embed evidence crops for detected WB candidates!")

        # Portable relative paths in solidification_bundle.json (ZERO absolute paths!)
        bundle = json.loads(Path(exp_j["bundle_path"]).read_text(encoding="utf-8"))
        self.assertFalse(Path(bundle["manifest_ref"]).is_absolute(), bundle["manifest_ref"])
        for k_out, v_out in bundle["outputs"].items():
            self.assertFalse(Path(str(v_out)).is_absolute(), f"Bundle output {k_out} leaked abs path: {v_out}")

        # RO-Crate 1.2 + RFC 8493 BagIt verify-bag PASSES on clean release, FAILS on 1-byte tamper!
        rel_dir = Path(exp_j["release_dir"])
        self.assertTrue((rel_dir / "ro-crate-metadata.json").exists())
        self.assertTrue((rel_dir / "bagit.txt").exists())
        self.assertTrue((rel_dir / "manifest-sha256.txt").exists())
        self.assertTrue((rel_dir / "tagmanifest-sha256.txt").exists())
        r_vb = self._run_tool("verify-bag", "--release-dir", str(rel_dir), "--root", str(d_wb_bad))
        self.assertEqual(r_vb.returncode, 0, r_vb.stdout)
        vb_j = json.loads(r_vb.stdout)
        self.assertTrue(vb_j["ok"] and vb_j["rocrate_valid"])
        self.assertGreaterEqual(vb_j["checked_deliverables"], 5)
        self.assertEqual(vb_j["checked_sources"], 1)

        # Tampering 1 byte in a deliverable MUST cause verify-bag to fail!
        (rel_dir / "ro-crate-metadata.json").write_text("{}\n", encoding="utf-8")
        r_vb_bad = self._run_tool("verify-bag", "--release-dir", str(rel_dir))
        self.assertEqual(r_vb_bad.returncode, 2)
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr3-bad", "--manifest", pf_b["manifest_path"], "--lock-token", pf_b["lock_token"]).returncode, 0)

        # 2. Clean WB package -> 0 image reuse false positives & GO!
        d_wb_clean = self.base / "pr3_wb_clean"
        _make_wb_pkg(d_wb_clean, False)
        pf_c = json.loads(self._run_tool("preflight", "--root", str(d_wb_clean), "--run-id", "pr3-clean", "--dpi", "100").stdout)
        self.assertEqual(pf_c["scan_highlights"]["image_reuse_candidates"], 0)
        f_c = self.base / "pr3_c.json"
        f_c.write_text(json.dumps({
            "run_id": "pr3-clean", "manifest_fingerprint": pf_c["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "coverage": [{"item": "WB", "source_files": "raw/Unprocessed_WB_blots.pdf", "status": "已核查，未发现明确错误", "note": "ok"}],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_c = json.loads(self._run_tool("export-report", "--findings", str(f_c), "--manifest", pf_c["manifest_path"], "--out-dir", pf_c["out_dir"], "--clean").stdout)
        self.assertEqual(o_c["decision"], "GO")
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr3-clean", "--manifest", pf_c["manifest_path"], "--lock-token", pf_c["lock_token"]).returncode, 0)

        # 3. --image-screen off skips screening cleanly!
        pf_off = json.loads(self._run_tool("preflight", "--root", str(d_wb_bad), "--run-id", "pr3-off", "--dpi", "100", "--image-screen", "off").stdout)
        self.assertEqual(pf_off["image_screening_path"], "")
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr3-off", "--manifest", pf_off["manifest_path"], "--lock-token", pf_off["lock_token"]).returncode, 0)

    def test_pr3_round3_opus56_hardening(self) -> None:
        """Regression tests for ALL Round-3 Claude Opus 5.6 findings (P0-1, P0-2, P1-1..P1-7, P2s)."""
        import cv2
        import fitz
        import numpy as np
        import docx as py_docx
        import urllib.error
        import urllib.request
        from PIL import Image

        # 1. P0-1: Synthetic bar/scatter/heatmap/flowchart graphics & smooth/JPEG unrelated blots -> 0 FP & GO!
        rng = np.random.default_rng(77)
        d_chart = self.base / "r3_clean_chart"
        (d_chart / "figures").mkdir(parents=True, exist_ok=True)
        # Create realistic synthetic bar chart (white canvas + colored solid bars + black axes/ticks)
        chart = np.full((320, 440, 3), 255, dtype="uint8")
        cv2.line(chart, (50, 270), (400, 270), (0, 0, 0), 2)
        cv2.line(chart, (50, 40), (50, 270), (0, 0, 0), 2)
        for idx_b, (x0, h_b, col) in enumerate([(80, 120, (100, 140, 200)), (160, 180, (200, 90, 90)), (240, 95, (90, 170, 110)), (320, 155, (140, 120, 180))]):
            cv2.rectangle(chart, (x0, 270 - h_b), (x0 + 48, 270), col, -1)
            cv2.rectangle(chart, (x0, 270 - h_b), (x0 + 48, 270), (20, 20, 20), 1)
        Image.fromarray(chart).save(d_chart / "figures" / "Fig1_bar.png")
        doc_pdf = fitz.open()
        pg = doc_pdf.new_page()
        pg.insert_image(fitz.Rect(50, 50, 350, 270), filename=str(d_chart / "figures" / "Fig1_bar.png"))
        doc_pdf.save(d_chart / "figures" / "Fig1.pdf")
        doc_pdf.close()

        pf_ch = json.loads(self._run_tool("preflight", "--root", str(d_chart), "--run-id", "r3-chart", "--dpi", "100").stdout)
        self.assertEqual(pf_ch["scan_highlights"]["image_reuse_candidates"], 0)
        f_ch = self.base / "r3_ch_f.json"
        f_ch.write_text(json.dumps({
            "run_id": "r3-chart", "manifest_fingerprint": pf_ch["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "coverage": [
                {"item": "Fig1 PNG", "source_files": "figures/Fig1_bar.png", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "Fig1 PDF", "source_files": "figures/Fig1.pdf", "status": "已核查，未发现明确错误", "note": "ok"},
            ],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        o_ch = json.loads(self._run_tool("export-report", "--findings", str(f_ch), "--manifest", pf_ch["manifest_path"], "--out-dir", pf_ch["out_dir"], "--clean").stdout)
        self.assertEqual(o_ch["decision"], "GO")
        self.assertEqual(self._run_tool("unlock", "--run-id", "r3-chart", "--manifest", pf_ch["manifest_path"], "--lock-token", pf_ch["lock_token"]).returncode, 0)

        # 2. P0-1 smooth/JPEG blots -> 0 FP; 16-bit TIFF & multi-page TIFF p2 dup -> HIT; LEGIT uncropped vs cropped -> 0 FP!
        def _blot(seed: int, noise: float = 1.0) -> Any:
            r = np.random.default_rng(seed)
            im = np.full((70, 360), 215.0)
            yy, xx = np.mgrid[0:70, 0:60]
            for li in range(6):
                cx, cy = 30 + r.normal(0, 2), 35 + r.normal(0, 2)
                sx, sy, a = r.uniform(16, 20), r.uniform(5, 8), r.uniform(90, 170)
                im[:, li * 60 : (li + 1) * 60] -= a * np.exp(-(np.abs((xx - cx) / sx) ** 4 + ((yy - cy) / sy) ** 2))
            return np.clip(im + r.normal(0, noise, im.shape), 0, 255).astype("uint8")

        d_t = self.base / "r3_img_cases"
        d_t.mkdir(parents=True, exist_ok=True)
        for bi in range(4):
            jb = cv2.imdecode(cv2.imencode(".jpg", _blot(100 + bi, 1.0), [int(cv2.IMWRITE_JPEG_QUALITY), 75])[1], 0)
            Image.fromarray(jb).save(d_t / f"smooth_{bi}.png")
        res_sm = pa._screen_package_images(
            [{"abs_path": str(d_t / f"smooth_{bi}.png"), "rel_path": f"smooth_{bi}.png", "ext": ".png", "category": "western_blot_raw"} for bi in range(4)],
            d_t / "run_sm",
            {"files": [], "manifest_fingerprint": "x", "run_id": "r"},
        )
        self.assertEqual(res_sm["candidate_count"], 0)

        # 16-bit TIFF & multipage TIFF p2 dup
        A_b, B_b = _blot(1, 5.0), _blot(2, 5.0)
        B_dup = B_b.copy()
        B_dup[:, 240:300] = A_b[:, 60:120]
        Image.fromarray((A_b.astype("uint16") * 200)).save(d_t / "a16.tif")
        Image.fromarray((B_dup.astype("uint16") * 200)).save(d_t / "b16.tif")
        res_16 = pa._screen_package_images(
            [
                {"abs_path": str(d_t / "a16.tif"), "rel_path": "a16.tif", "ext": ".tif", "category": "western_blot_raw"},
                {"abs_path": str(d_t / "b16.tif"), "rel_path": "b16.tif", "ext": ".tif", "category": "western_blot_raw"},
            ],
            d_t / "run_16",
            {"files": [], "manifest_fingerprint": "x", "run_id": "r"},
        )
        self.assertEqual(res_16["candidate_count"], 1)

        A_self = A_b.copy()
        A_self[:, 240:300] = A_b[:, 60:120]
        Image.fromarray(B_b).save(d_t / "multi.tif", save_all=True, append_images=[Image.fromarray(A_self)])
        res_mp = pa._screen_package_images(
            [{"abs_path": str(d_t / "multi.tif"), "rel_path": "multi.tif", "ext": ".tif", "category": "western_blot_raw"}],
            d_t / "run_mp",
            {"files": [], "manifest_fingerprint": "x", "run_id": "r"},
        )
        self.assertEqual(res_mp["candidate_count"], 1)
        self.assertEqual(res_mp["candidates"][0]["source_a"], "multi.tif p.2")

        # 3. P0-2 & P1-1 & P1-2: Strict RFC 8493 BagIt (data/ payload) + RO-Crate 1.2 + hardened verify-bag + portable latest-complete.json!
        rel_dir = Path(o_ch["release_dir"])
        self.assertTrue((rel_dir / "data" / "论文数据固化核查报告.docx").exists())
        self.assertTrue((rel_dir / "ro-crate-metadata.json").exists())
        rc_j = json.loads((rel_dir / "ro-crate-metadata.json").read_text(encoding="utf-8"))
        g_by_id = {x["@id"]: x for x in rc_j["@graph"]}
        self.assertIn("license", g_by_id["./"])
        self.assertTrue(all(not x["@id"].startswith("audited-source/") for x in rc_j["@graph"]))
        self.assertFalse(any("/tmp/" in (Path(pf_ch["out_dir"]) / "latest-complete.json").read_text(encoding="utf-8") or "/Users/" in (Path(pf_ch["out_dir"]) / "latest-complete.json").read_text(encoding="utf-8") for _ in [0]))

        # verify-bag rejects traversal, symlink, extra unregistered file, empty manifest, wrong Payload-Oxum, non-UTF-8
        import shutil as _sh
        sec_f = self.base / "secret_outside.txt"
        sec_f.write_text("secret", encoding="utf-8")
        sec_h = pa.sha256_file(sec_f)

        def _retag(rd: Path) -> None:
            ls = [l.split("  ", 1)[1] for l in (rd / "tagmanifest-sha256.txt").read_text(encoding="utf-8").splitlines() if "  " in l]
            (rd / "tagmanifest-sha256.txt").write_text("".join(f"{pa.sha256_file(rd / x)}  {x}\n" for x in ls if (rd / x).exists()), encoding="utf-8")

        for tag_nm, mut in [
            ("traversal", lambda rd: ((rd / "manifest-sha256.txt").write_text((rd / "manifest-sha256.txt").read_text() + f"{sec_h}  ../secret_outside.txt\n"), _retag(rd))),
            ("extra_root", lambda rd: (rd / "unregistered.csv").write_text("x")),
            ("extra_data", lambda rd: (rd / "data" / "fake.png").write_text("x")),
            ("bad_oxum", lambda rd: ((rd / "bag-info.txt").write_text("Payload-Oxum: 1.1\n"), _retag(rd))),
            ("bad_bagit", lambda rd: ((rd / "bagit.txt").write_text("garbage\n"), _retag(rd))),
            ("non_utf8", lambda rd: ((rd / "manifest-sha256.txt").write_bytes(b"\xff\xfe"), _retag(rd))),
            ("empty_mf", lambda rd: ((rd / "manifest-sha256.txt").write_text(""), (rd / "tagmanifest-sha256.txt").write_text(""))),
        ]:
            bd = self.base / f"r3_bag_{tag_nm}"
            _sh.copytree(rel_dir, bd)
            mut(bd)
            rv = self._run_tool("verify-bag", "--release-dir", str(bd))
            self.assertEqual(rv.returncode, 2, f"verify-bag should reject {tag_nm}: {rv.stdout}")

        # 4. P1-3: Real --online-verify populates valid_accessions from plain text, classifies HTTP 404 as not_found!
        d_onl = self.base / "r3_online"
        d_onl.mkdir(parents=True, exist_ok=True)
        dd = py_docx.Document()
        dd.add_paragraph("RNA-seq deposited under GSE123456. Trial NCT99999999.")
        dd.save(d_onl / "Manuscript.docx")
        doc_s = pa._scan_documents([{"abs_path": str(d_onl / "Manuscript.docx"), "rel_path": "Manuscript.docx", "ext": ".docx", "category": "manuscript", "sha256": "x"}])
        self.assertEqual({x["id"] for x in doc_s["valid_accessions"]}, {"GSE123456", "NCT99999999"})
        orig_urlopen = urllib.request.urlopen
        try:
            class _FakeResp(io.BytesIO):
                status = 200
            def _fake_open(req, timeout=5):
                if "NCT99999999" in req.full_url:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
                return _FakeResp(b'{"esearchresult":{"count":"0"}}')
            urllib.request.urlopen = _fake_open  # type: ignore[assignment]
            onl_res = pa._run_opt_in_online_accession_verify(doc_s, {})
            self.assertEqual(onl_res["checked_count"], 2)
            self.assertEqual(onl_res["not_found_count"], 2)
            self.assertEqual(onl_res["errors"], [])
            nct_item = next(x for x in onl_res["checked"] if x["id"] == "NCT99999999")
            self.assertEqual(nct_item["status"], "not_found")
            self.assertFalse(nct_item["exists"])
        finally:
            urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]

        # 5. P1-4 + P2: Negated retraction blocked, invalid --image-threshold rejected, fraud/upgrade rejected!
        r_bad_thr = self._run_tool("preflight", "--root", str(d_chart), "--run-id", "r3-thr", "--image-threshold", "1.1")
        self.assertEqual(r_bad_thr.returncode, 2)
        v_errs = pa._validate_findings_payload(
            {
                "run_id": "r1", "manifest_fingerprint": "fp", "manifest_revision": 0, "audit_completed": True,
                "coverage": [{"item": "WB", "source_files": "raw/WB.pdf", "status": "已核查，发现明确错误或不一致"}],
                "findings": [{"id": "B-01", "severity": "高", "verdict": "确认错误", "verification_status": "verified",
                              "category": "WB", "location": "raw/WB.pdf IMG-01", "original_value": "x",
                              "description": "条带复用造假", "evidence": "score=0.9", "suggestion": "核查"}],
            },
            is_partial=False, expected_run_id="r1", expected_manifest_fp="fp", manifest_revision=0,
        )
        self.assertTrue(any("scientific restraint" in e or "需原始数据核实" in e for e in v_errs), v_errs)

        # Negated retraction must NOT clear IMG-01!
        d_neg = self.base / "r3_neg_ret"
        d_neg.mkdir(parents=True, exist_ok=True)
        run_neg = d_neg / "run"
        run_neg.mkdir(parents=True, exist_ok=True)
        man_neg = {"run_id": "rn1", "manifest_fingerprint": "mfp1", "manifest_revision": 0, "root_dir": str(d_neg), "files": [{"rel_path": "raw/WB.pdf"}]}
        (run_neg / "image_screening.json").write_text(json.dumps({
            "run_id": "rn1", "manifest_fingerprint": "mfp1", "manifest_revision": 0, "enabled": True,
            "candidates": [{"id": "IMG-01", "file_a": "raw/WB.pdf", "file_b": "raw/WB.pdf", "source_a": "raw/WB.pdf p.1", "source_b": "raw/WB.pdf p.2", "orientation": "same", "residual_ncc": 0.99}],
        }), encoding="utf-8")
        for bad_ret in (
            "raw/WB.pdf IMG-01 条带复用：无法解释，尚未核实",
            "raw/WB.pdf IMG-01 条带复用，已确认",
            "raw/WB.pdf IMG-01 条带复用不合理",
            "raw/WB.pdf IMG-01 条带复用，并非误报",
            "raw/WB.pdf IMG-01 条带复用，没有合理解释",
            "raw/WB.pdf IMG-01 条带复用 unconfirmed",
            "raw/WB.pdf IMG-01 band reuse is not legitimate",
            "raw/WB.pdf IMG-01 条带复用，作者说是误报但未提供原片",
            "raw/WB.pdf IMG-01 条带复用，暂不能撤回",
        ):
            self.assertEqual(len(pa._collect_unaddressed_deterministic_hits(run_neg, man_neg, [], [bad_ret])), 1, bad_ret)
        for good_ret in (
            "raw/WB.pdf IMG-01 条带相似：已核对原始全膜为误报，非复用",
            "raw/WB.pdf IMG-01 条带相似：起初原因不明，已核对原始全膜为误报",
            {"hit_id": "IMG-01", "file": "raw/WB.pdf", "disposition": "retracted_false_positive", "reason": "已核对原始全膜条带不同，非复用"},
        ):
            self.assertEqual(len(pa._collect_unaddressed_deterministic_hits(run_neg, man_neg, [], [good_ret])), 0, good_ret)

        # B1: Whole-panel & 4/6-lane cropped reuse in same WB PDF MUST be caught (never silently exempted!)
        wb_b1 = d_t / "same_pdf_reuse.pdf"
        doc_b1 = fitz.open()
        for im_b1 in (A_b, A_b[:, 60:300]):
            pg_b1 = doc_b1.new_page()
            buf_b1 = io.BytesIO()
            Image.fromarray(im_b1).save(buf_b1, "PNG")
            pg_b1.insert_image(fitz.Rect(40, 40, 400, 120), stream=buf_b1.getvalue())
        doc_b1.save(wb_b1)
        doc_b1.close()
        res_b1 = pa._screen_package_images(
            [{"abs_path": str(wb_b1), "rel_path": "raw/WB.pdf", "ext": ".pdf", "category": "western_blot_raw"}],
            d_t / "run_b1",
            {"files": [], "manifest_fingerprint": "x", "run_id": "r"},
        )
        self.assertGreaterEqual(res_b1["candidate_count"], 1)

        # B2: Saturated 90%+ white-background WB in figures/ & Manuscript.pdf AND composite WB+bar panel!
        sA = np.clip((A_b.astype(float) - 30.0) / 170.0 * 255.0, 0, 255).astype("uint8")
        sB = np.clip((B_dup.astype(float) - 30.0) / 170.0 * 255.0, 0, 255).astype("uint8")
        for tag_b2, rel_b2, ims_b2 in (
            ("fig_lane", "figures/Fig1.pdf", [sA, sB]),
            ("fig_whole_noisy", "figures/Fig1.pdf", [sA, np.clip(sA.astype(int) + np.random.default_rng(7).normal(0, 2, sA.shape), 0, 255).astype("uint8")]),
            ("fig_whole_exact", "figures/Fig1.pdf", [sA, sA]),
            ("wb_whole_exact", "raw/WB.pdf", [A_b, A_b]),
            ("ms_lane", "Manuscript.pdf", [sA, sB]),
            ("ms_whole_exact", "Manuscript.pdf", [A_b, A_b]),
        ):
            d_b2 = self.base / f"r3_b2_{tag_b2}"
            (d_b2 / Path(rel_b2).parent).mkdir(parents=True, exist_ok=True)
            doc_b2 = fitz.open()
            for im_2 in ims_b2:
                pg_2 = doc_b2.new_page()
                buf_2 = io.BytesIO()
                Image.fromarray(im_2).save(buf_2, "PNG")
                pg_2.insert_image(fitz.Rect(40, 40, 400, 110), stream=buf_2.getvalue())
            doc_b2.save(d_b2 / rel_b2)
            doc_b2.close()
            pf_2 = json.loads(self._run_tool("preflight", "--root", str(d_b2), "--run-id", f"r3-{tag_b2}", "--dpi", "100").stdout)
            self.assertGreaterEqual(pf_2["scan_highlights"]["image_reuse_candidates"], 1, tag_b2)
            f_2 = self.base / f"r3_{tag_b2}.json"
            f_2.write_text(json.dumps({
                "run_id": f"r3-{tag_b2}", "manifest_fingerprint": pf_2["manifest_fingerprint"], "manifest_revision": 0,
                "audit_completed": True, "findings": [],
                "coverage": [{"item": rel_b2, "source_files": rel_b2, "status": "已核查，未发现明确错误", "note": "ok"}],
                "limitations": [],
            }, ensure_ascii=False), encoding="utf-8")
            o_2 = json.loads(self._run_tool("export-report", "--findings", str(f_2), "--manifest", pf_2["manifest_path"], "--out-dir", pf_2["out_dir"], "--clean").stdout)
            self.assertEqual(o_2["decision"], "FIX", tag_b2)
            self.assertEqual(self._run_tool("unlock", "--run-id", f"r3-{tag_b2}", "--manifest", pf_2["manifest_path"], "--lock-token", pf_2["lock_token"]).returncode, 0)

        # Composite WB+bar figure: exact-coordinate hit on dup AND 0 FP on unrelated control!
        def _comp(w_im: Any, seed_c: int) -> Any:
            rc = np.random.default_rng(seed_c)
            cv_c = np.full((600, 900), 255, dtype="uint8")
            cv_c[60:200, 60:780] = cv2.resize(w_im, (720, 140), interpolation=cv2.INTER_CUBIC)
            for k in range(5):
                hc = int(rc.uniform(60, 250))
                cv_c[560 - hc : 560, 100 + k * 140 : 180 + k * 140] = 90 + k * 25
            return cv_c

        Image.fromarray(_comp(A_b, 1)).save(d_t / "comp_a.png")
        Image.fromarray(_comp(B_dup, 2)).save(d_t / "comp_b_dup.png")
        Image.fromarray(_comp(B_b, 3)).save(d_t / "comp_b_ctl.png")
        res_comp_tp = pa._screen_package_images(
            [
                {"abs_path": str(d_t / "comp_a.png"), "rel_path": "figures/comp_a.png", "ext": ".png", "category": "figures"},
                {"abs_path": str(d_t / "comp_b_dup.png"), "rel_path": "figures/comp_b_dup.png", "ext": ".png", "category": "figures"},
            ],
            d_t / "run_comp_tp",
            {"files": [], "manifest_fingerprint": "x", "run_id": "r"},
        )
        self.assertEqual(res_comp_tp["candidate_count"], 1)
        self.assertTrue(abs(res_comp_tp["candidates"][0]["bbox_a"][0] - 80) < 40 and abs(res_comp_tp["candidates"][0]["bbox_b"][0] - 320) < 40)
        res_comp_fp = pa._screen_package_images(
            [
                {"abs_path": str(d_t / "comp_a.png"), "rel_path": "figures/comp_a.png", "ext": ".png", "category": "figures"},
                {"abs_path": str(d_t / "comp_b_ctl.png"), "rel_path": "figures/comp_b_ctl.png", "ext": ".png", "category": "figures"},
            ],
            d_t / "run_comp_fp",
            {"files": [], "manifest_fingerprint": "x", "run_id": "r"},
        )
        self.assertEqual(res_comp_fp["candidate_count"], 0)

        # B4: Scientific restraint blocks category/original_value/misconduct/suggestion-only upgrade, allows disclaimer!
        for bad_f in (
            {"category": "图像造假", "verdict": "需原始数据核实", "description": "相似", "evidence": "e", "suggestion": "s"},
            {"category": "WB", "verdict": "需原始数据核实", "description": "research misconduct", "evidence": "e", "suggestion": "s"},
            {"category": "WB", "verdict": "确认错误", "description": "条带相似", "evidence": "IMG-01 残差 0.9", "suggestion": "请作者提供未裁剪原图"},
        ):
            errs_b4 = pa._validate_findings_payload(
                {
                    "run_id": "r1", "manifest_fingerprint": "fp", "manifest_revision": 0, "audit_completed": True,
                    "coverage": [{"item": "WB", "source_files": "raw/WB.pdf", "status": "已核查，发现明确错误或不一致"}],
                    "findings": [{"id": "B-01", "severity": "中", "verification_status": "verified", "location": "raw/WB.pdf IMG-01", "original_value": "x", **bad_f}],
                },
                is_partial=False, expected_run_id="r1", expected_manifest_fp="fp", manifest_revision=0,
            )
            self.assertTrue(len(errs_b4) > 0, f"expected restraint block for {bad_f}")
        ok_disc = pa._validate_findings_payload(
            {
                "run_id": "r1", "manifest_fingerprint": "fp", "manifest_revision": 0, "audit_completed": True,
                "coverage": [{"item": "WB", "source_files": "raw/WB.pdf", "status": "已核查，发现明确错误或不一致"}],
                "findings": [{"id": "B-01", "severity": "中", "verdict": "需原始数据核实", "verification_status": "verified", "category": "WB", "location": "raw/WB.pdf IMG-01", "original_value": "x", "description": "条带相似，不作为造假结论", "evidence": "IMG-01 残差 0.9", "suggestion": "核对原片"}],
            },
            is_partial=False, expected_run_id="r1", expected_manifest_fp="fp", manifest_revision=0,
        )
        self.assertEqual(ok_disc, [])

        # B5: classify_file recognizes WB.pdf / WB_uncropped.pdf / 原始蛋白印迹.pdf as western_blot_raw!
        for wb_nm in ("raw/WB.pdf", "raw/WB_uncropped.pdf", "原始蛋白印迹.pdf"):
            self.assertEqual(pa.classify_file(wb_nm), "western_blot_raw", wb_nm)

        # P2: verify-bag catches tampered RO-Crate sha256 AND malformed source-manifest even without --root!
        bd_rc = self.base / "r3_bag_rc_sha"
        _sh.copytree(rel_dir, bd_rc)
        rc_tam = json.loads((bd_rc / "ro-crate-metadata.json").read_text(encoding="utf-8"))
        for ent_rc in rc_tam["@graph"]:
            if ent_rc.get("@type") == "File":
                ent_rc["sha256"] = "0" * 64
                break
        (bd_rc / "ro-crate-metadata.json").write_text(json.dumps(rc_tam, ensure_ascii=False, indent=2), encoding="utf-8")
        _retag(bd_rc)
        self.assertEqual(self._run_tool("verify-bag", "--release-dir", str(bd_rc)).returncode, 2)

        bd_sm = self.base / "r3_bag_bad_src_mf"
        _sh.copytree(rel_dir, bd_sm)
        (bd_sm / "source-manifest-sha256.txt").write_text("NOT_A_VALID_SHA256_LINE\n", encoding="utf-8")
        _retag(bd_sm)
        self.assertEqual(self._run_tool("verify-bag", "--release-dir", str(bd_sm)).returncode, 2)

    def test_real_world_single_pdf_resilience_and_verify_bag_scope(self) -> None:
        """Real-world single-PDF audit fixes (discovered on MERS_Consensus_Route_Review_20261223.pdf):
        - Self-bootstrapping single-command `preflight` returns `python_bin` in JSON.
        - Smart `_compute_active_lanes`: pure PDF/manuscript package omits unused `lane_numeric_stats` (spreadsheet package keeps it).
        - Single-file `verify-bag` supports BOTH `--root <exact_file>` AND `--root <shared_dir_with_unrelated_siblings>` (e.g. ~/Downloads),
          while directory-mode audits still strictly reject extra unregistered files!
        - `audit.rhai` surfaces real subagent error text & 503 prefill timeout diagnosis instead of generic fallback hints.
        """
        import fitz

        dl_dir = self.base / "shared_downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)
        pdf_fp = dl_dir / "MERS_Consensus_Route_Review.pdf"
        (dl_dir / "unrelated_other_file.pdf").write_bytes(b"%PDF-1.4\n%sibling\n")
        (dl_dir / "random_notes.txt").write_text("unrelated sibling in Downloads\n", encoding="utf-8")

        doc = fitz.open()
        p1 = doc.new_page()
        p1.insert_text((50, 50), "MERS-CoV Consensus Design: 981 sequences (977 public + 4 Kazakhstan). 2020-2025: 56 sequences (5.7%).")
        p2 = doc.new_page()
        p2.insert_text((50, 50), "Fig. 1 Phylogenetic tree of Clade A / B / C.")
        doc.save(pdf_fp)
        doc.close()

        pf = json.loads(self._run_tool("preflight", "--root", str(pdf_fp), "--run-id", "mers-sf-1", "--dpi", "100").stdout)
        self.assertTrue(pf["ok"])
        self.assertTrue(pf.get("python_bin") and Path(pf["python_bin"]).exists())
        # Compact plain-text cache is written by scan/preflight so text lanes never load 1.5MB PDF/PNG images!
        ext_txt_p = Path(pf.get("extracted_text_path") or "")
        self.assertTrue(ext_txt_p.is_file(), f"extracted_text_path missing: {pf}")
        ext_txt = json.loads(ext_txt_p.read_text(encoding="utf-8"))
        self.assertEqual(ext_txt["document_count"], 1)
        self.assertEqual(ext_txt["documents"][0]["type"], "pdf")
        self.assertEqual(ext_txt["documents"][0]["page_count"], 2)
        self.assertIn("981 sequences", ext_txt["documents"][0]["pages"][0]["text"])
        self.assertIn("Phylogenetic tree", ext_txt["documents"][0]["pages"][1]["text"])
        # Pure single-PDF has 0 spreadsheets -> must NOT waste a lane on lane_numeric_stats!
        self.assertNotIn("lane_numeric_stats", pf["active_lanes"])
        self.assertIn("lane_figures_wb", pf["active_lanes"])
        self.assertIn("lane_claims_compliance", pf["active_lanes"])

        # Spreadsheet package still activates lane_numeric_stats!
        _, tab_lanes = pa._compute_active_lanes([{"rel_path": "Source Data.xlsx", "ext": ".xlsx", "category": "source_data"}])
        self.assertIn("lane_numeric_stats", tab_lanes)

        f_in = self.base / "mers_sf_findings.json"
        f_in.write_text(json.dumps({
            "run_id": "mers-sf-1",
            "manifest_fingerprint": pf["manifest_fingerprint"],
            "manifest_revision": 0,
            "audit_completed": True,
            "findings": [],
            "coverage": [{"item": "MERS PDF", "source_files": "MERS_Consensus_Route_Review.pdf", "status": "已核查，未发现明确错误", "note": "ok"}],
            "passed_controls": ["977 + 4 = 981 序列总数核对一致"],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        exp = json.loads(self._run_tool("export-report", "--findings", str(f_in), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean").stdout)
        self.assertTrue(exp["ok"] and exp["published"])
        self.assertEqual(exp["decision"], "GO")
        rel_dir = Path(exp["release_dir"])
        self.assertIn("Audit-Scope: single-file", (rel_dir / "bag-info.txt").read_text(encoding="utf-8"))

        # Single-file verify-bag PASSES with --root <exact_file> AND --root <shared_downloads_dir_with_siblings>!
        r_vb_file = self._run_tool("verify-bag", "--release-dir", str(rel_dir), "--root", str(pdf_fp))
        self.assertEqual(r_vb_file.returncode, 0, r_vb_file.stdout)
        self.assertEqual(json.loads(r_vb_file.stdout)["checked_sources"], 1)

        r_vb_dir = self._run_tool("verify-bag", "--release-dir", str(rel_dir), "--root", str(dl_dir))
        self.assertEqual(r_vb_dir.returncode, 0, r_vb_dir.stdout)
        self.assertEqual(json.loads(r_vb_dir.stdout)["checked_sources"], 1)

        # Tampering the single file MUST still fail verify-bag!
        orig_bytes = pdf_fp.read_bytes()
        try:
            pdf_fp.write_bytes(orig_bytes + b"\n%tampered")
            r_vb_tam = self._run_tool("verify-bag", "--release-dir", str(rel_dir), "--root", str(pdf_fp))
            self.assertEqual(r_vb_tam.returncode, 2, r_vb_tam.stdout)
        finally:
            pdf_fp.write_bytes(orig_bytes)

        # xai-workflow writes `write_scratch_file` under `<SISU_HOME>/engine/sessions/.../workflows/wf_*/scratch/<name>`
        # and returns relative `"scratch/<name>"` — `save-checkpoint` MUST resolve it cleanly with strict run_id + nonce!
        wf_scratch = self.sisu_home / "engine" / "sessions" / "%2Ftmp%2Fdemo" / "sess-1" / "workflows" / "wf_demo123" / "scratch"
        wf_scratch.mkdir(parents=True, exist_ok=True)
        (wf_scratch / "phase2_checkpoint.json").write_text(
            json.dumps({
                "run_id": "mers-sf-1",
                "checkpoint_nonce": "nonce-abc-123",
                "manifest_fingerprint": pf["manifest_fingerprint"],
                "manifest_revision": 0,
                "audit_completed": False,
                "findings": [],
                "coverage": [],
                "passed_controls": [],
                "limitations": [],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        r_sc_bad = self._run_tool(
            "save-checkpoint", "--run-dir", pf["run_dir"], "--run-id", "mers-sf-1",
            "--phase", "Parallel Audit", "--input", "scratch/phase2_checkpoint.json", "--nonce", "wrong-nonce",
        )
        self.assertEqual(r_sc_bad.returncode, 2, f"Wrong nonce must fail: {r_sc_bad.stdout}")
        r_sc_ok = self._run_tool(
            "save-checkpoint", "--run-dir", pf["run_dir"], "--run-id", "mers-sf-1",
            "--phase", "Parallel Audit", "--input", "scratch/phase2_checkpoint.json", "--nonce", "nonce-abc-123",
        )
        self.assertEqual(r_sc_ok.returncode, 0, f"Relative xai-workflow scratch path must resolve: {r_sc_ok.stdout}")
        sc_ok_j = json.loads(r_sc_ok.stdout)
        self.assertTrue(sc_ok_j["ok"] and Path(sc_ok_j["checkpoint_path"]).is_file())

        self.assertEqual(self._run_tool("unlock", "--run-id", "mers-sf-1", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"]).returncode, 0)

        # Cold-start probe timeout >= 60s (macOS Gatekeeper dyld scan on pymupdf/onnxruntime/cv2) & system-Python discovery
        import inspect
        self.assertIn("timeout: int = 60", inspect.getsource(pa._probe_python_imports))
        disc_py, disc_probe = pa._discover_ready_system_python(set())
        self.assertTrue(disc_py and Path(disc_py).exists() and all(disc_probe.values()), f"Expected ready system python, got {(disc_py, disc_probe)!r}")

        # Static contract check on audit.rhai: single-command Phase 1 + real error surfacing + 503 diagnosis + extracted_text + no todo_write
        rhai_src = (Path(__file__).resolve().parent.parent / "workflows" / "audit.rhai").read_text(encoding="utf-8")
        self.assertIn("fn format_failure_report", rhai_src)
        self.assertIn("预填充超时", rhai_src)
        self.assertIn("Run THIS SINGLE terminal command immediately", rhai_src)
        self.assertIn("extracted_text_path", rhai_src)
        self.assertIn("Do NOT call `todo_write`", rhai_src)
        self.assertLess(
            rhai_src.index("inv.ok == false"),
            rhai_src.index('inv_mirror_dir == ""'),
            "audit.rhai must check inv.ok==false / inv.error BEFORE inv_mirror_dir==''!",
        )

    def test_opus56_real_pdf_review_p0_p1_p2_hardening(self) -> None:
        """Regression tests for ALL Claude Opus 5.6 findings on the real-PDF bugfix PR:
        - P0: Symlinked venv re-exec compares unresolved abspath (NOT .resolve()), and core_missing fails if no re-exec.
        - P1-1: Image-only PDF & >20k DOCX table cell emit coverage_warnings and mark extracted_text truncated=True.
        - P1-2 & P1-3: audit.rhai gates Phase 3 on p2_ckpt_ok and Phase 3b (--review) on p3_ckpt_ok using fixed run_dir paths.
        - P1-4: Lock error containing '503' (e.g. run-20261225T150312Z) is diagnosed as lock, NOT HTTP 503.
        - P2-1: verify-bag rejects duplicate Audit-Scope tags, single-file scope with !=1 source, and file --root on directory bag.
        - P2-2: save-checkpoint rejects symlinks and '..' traversal on both direct & workflow scratch paths.
        """
        import docx
        import fitz
        import io
        import shutil as _sh
        from PIL import Image

        # P0: Real symlinked Python interpreter (same .resolve() as sys.executable, different abspath) MUST trigger re-exec!
        sym_dir = self.base / "sym_venv" / "bin"
        sym_dir.mkdir(parents=True)
        sym_py = sym_dir / "python"
        sym_py.symlink_to(sys.executable)
        self.assertEqual(sym_py.resolve(), Path(sys.executable).resolve())
        self.assertNotEqual(os.path.abspath(str(sym_py)), os.path.abspath(sys.executable))
        import inspect
        pf_src = inspect.getsource(pa.cmd_preflight)
        self.assertIn("os.path.abspath(py_target) != os.path.abspath(sys.executable)", pf_src)
        self.assertNotIn("Path(py_target).resolve() != Path(sys.executable).resolve()", pf_src)
        # Also verify core_missing fails loudly whenever no re-exec occurred (even if ensure-env returned ok=True!)
        self.assertIn("if core_missing:", pf_src)
        self.assertNotIn("if core_missing and not (rc_env == 0", pf_src)

        # Real subprocess test: force missing core module via sitecustomize/runner, symlinked venv resolves to real sys.executable -> re-exec succeeds!
        p0_pkg = self.base / "p0_sym_pkg"
        p0_pkg.mkdir()
        (p0_pkg / "note.txt").write_text("hello\n", encoding="utf-8")
        # Create a managed venv dir whose bin/python is a symlink to sys.executable
        managed_venv_bin = self.sisu_home / "tools" / "paper_audit" / "venv" / "bin"
        managed_venv_bin.mkdir(parents=True, exist_ok=True)
        managed_py = managed_venv_bin / "python"
        managed_py.symlink_to(sys.executable)
        # Simulate missing openpyxl in parent process ONLY (child re-exec via managed_py has normal imports!)
        p0_driver = (
            "import builtins, importlib, sys; "
            "orig_imp = importlib.import_module; "
            "importlib.import_module = (lambda n, *a, **kw: (_ for _ in ()).throw(ImportError('sim')) if n == 'openpyxl' else orig_imp(n, *a, **kw)); "
            f"sys.path.insert(0, {str(PAPER_AUDIT.parent)!r}); "
            "import paper_audit as pa; "
            f"sys.argv = [{str(PAPER_AUDIT)!r}, 'preflight', '--root', {str(p0_pkg)!r}, '--run-id', 'p0-sym-1', '--no-lock']; "
            "raise SystemExit(pa.main())"
        )
        r_p0 = subprocess.run([sys.executable, "-c", p0_driver], capture_output=True, text=True, env=self.env)
        self.assertEqual(r_p0.returncode, 0, f"Symlinked venv re-exec failed: {r_p0.stdout}\n{r_p0.stderr}")
        p0_out = json.loads(r_p0.stdout.strip().splitlines()[-1])
        self.assertTrue(p0_out["ok"])
        self.assertEqual(os.path.abspath(p0_out["python_bin"]), os.path.abspath(str(managed_py)))

        # P1-1: Image-only PDF & DOCX with >20,000-char table cell emit coverage_warnings & truncated=True
        p1_dir = self.base / "p1_trunc_pkg"
        p1_dir.mkdir()
        img_pdf = p1_dir / "manuscript_scanned.pdf"
        pdoc = fitz.open()
        pg = pdoc.new_page()
        buf = io.BytesIO()
        Image.new("RGB", (120, 80), color=(240, 240, 240)).save(buf, "PNG")
        pg.insert_image(fitz.Rect(20, 20, 220, 140), stream=buf.getvalue())
        pdoc.save(img_pdf)
        pdoc.close()

        big_docx = p1_dir / "big_table.docx"
        wd = docx.Document()
        wd.add_paragraph("Short intro.")
        tb = wd.add_table(rows=1, cols=1)
        tb.cell(0, 0).text = "A" * 25_000
        wd.save(big_docx)

        pf1 = json.loads(self._run_tool("preflight", "--root", str(p1_dir), "--run-id", "p1-trunc-1", "--dpi", "100").stdout)
        sc1 = json.loads(Path(pf1["scan_summary_path"]).read_text(encoding="utf-8"))
        warn_checks = {w.get("check") for w in sc1.get("coverage_warnings") or []}
        self.assertIn("pdf_image_only", warn_checks)
        self.assertIn("extracted_text_truncated", warn_checks)
        ext1 = json.loads(Path(pf1["extracted_text_path"]).read_text(encoding="utf-8"))
        docx_rec = [d for d in ext1["documents"] if d["type"] == "docx"][0]
        self.assertTrue(docx_rec["truncated"], "DOCX with >20k table cell must set truncated=True")

        # P2-2: Non-vacuous save-checkpoint rejection tests (regular valid file PASSES; symlink & '..' traversal FAIL with exact reasons!)
        valid_ckpt_payload = {
            "run_id": "p1-trunc-1",
            "checkpoint_nonce": "valid-nonce-1",
            "manifest_fingerprint": pf1["manifest_fingerprint"],
            "manifest_revision": 0,
            "audit_completed": False,
            "findings": [],
            "coverage": [],
            "passed_controls": [],
            "limitations": [],
        }
        real_f = self.base / "real_ckpt.json"
        real_f.write_text(json.dumps(valid_ckpt_payload, ensure_ascii=False), encoding="utf-8")
        # Control: regular file succeeds!
        r_ctrl_ck = self._run_tool(
            "save-checkpoint", "--run-dir", pf1["run_dir"], "--run-id", "p1-trunc-1",
            "--phase", "P2", "--input", str(real_f), "--nonce", "valid-nonce-1",
        )
        self.assertEqual(r_ctrl_ck.returncode, 0, f"Control regular checkpoint must succeed: {r_ctrl_ck.stdout}")

        sym_f = self.base / "sym_ckpt.json"
        sym_f.symlink_to(real_f)
        r_sym = self._run_tool(
            "save-checkpoint", "--run-dir", pf1["run_dir"], "--run-id", "p1-trunc-1",
            "--phase", "P2", "--input", str(sym_f), "--nonce", "valid-nonce-1",
        )
        self.assertEqual(r_sym.returncode, 2)
        self.assertIn("symlink", r_sym.stdout.lower())

        # Run from a subdir where `../real_ckpt.json` ACTUALLY EXISTS so traversal rejection is non-vacuous!
        sub_cwd = self.base / "sub_cwd"
        sub_cwd.mkdir()
        r_trav = subprocess.run(
            [sys.executable, str(PAPER_AUDIT), "save-checkpoint", "--run-dir", pf1["run_dir"], "--run-id", "p1-trunc-1", "--phase", "P2", "--input", "../real_ckpt.json", "--nonce", "valid-nonce-1"],
            cwd=str(sub_cwd), capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(r_trav.returncode, 2)
        self.assertIn("traversal", r_trav.stdout.lower())

        r_scr_trav = self._run_tool(
            "save-checkpoint", "--run-dir", pf1["run_dir"], "--run-id", "p1-trunc-1",
            "--phase", "P2", "--input", "scratch/../real_ckpt.json", "--nonce", "valid-nonce-1",
        )
        self.assertEqual(r_scr_trav.returncode, 2)
        self.assertIn("traversal", r_scr_trav.stdout.lower())

        wf_scr_sym = self.sisu_home / "engine" / "sessions" / "%2Ftmp%2Fsym" / "s1" / "workflows" / "wf_sym" / "scratch"
        wf_scr_sym.mkdir(parents=True, exist_ok=True)
        (wf_scr_sym / "evil.json").symlink_to(real_f)
        r_wf_sym = self._run_tool(
            "save-checkpoint", "--run-dir", pf1["run_dir"], "--run-id", "p1-trunc-1",
            "--phase", "P2", "--input", "scratch/evil.json", "--nonce", "valid-nonce-1",
        )
        self.assertEqual(r_wf_sym.returncode, 2)
        self.assertIn("not found", r_wf_sym.stdout.lower())

        # P2-1: Export directory bag (2 files) -> untouched retagged copy PASSES; duplicate Audit-Scope, single-file on 2-file bag,
        #       file --root on directory bag, and unregistered extra file in directory mode ALL FAIL with specific errors!
        f_p2 = self.base / "p2_dir_f.json"
        f_p2.write_text(json.dumps({
            "run_id": "p1-trunc-1", "manifest_fingerprint": pf1["manifest_fingerprint"], "manifest_revision": 0,
            "audit_completed": True, "findings": [],
            "coverage": [
                {"item": "scanned", "source_files": "manuscript_scanned.pdf", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "big_table", "source_files": "big_table.docx", "status": "已核查，未发现明确错误", "note": "ok"},
            ],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")
        exp2 = json.loads(self._run_tool("export-report", "--findings", str(f_p2), "--manifest", pf1["manifest_path"], "--out-dir", pf1["out_dir"], "--clean").stdout)
        rel2 = Path(exp2["release_dir"])

        def _retag_local(bd: Path) -> None:
            tfs = ["bagit.txt", "bag-info.txt", "manifest-sha256.txt", "source-manifest-sha256.txt", "ro-crate-metadata.json"]
            (bd / "tagmanifest-sha256.txt").write_text(
                "\n".join(f"{pa.sha256_file(bd / tf)}  {tf}" for tf in tfs) + "\n", encoding="utf-8"
            )

        # Control: untouched retagged copy PASSES!
        bd_ctrl = self.base / "bag_ctrl_ok"
        _sh.copytree(rel2, bd_ctrl)
        _retag_local(bd_ctrl)
        r_ctrl_bag = self._run_tool("verify-bag", "--release-dir", str(bd_ctrl), "--root", str(p1_dir))
        self.assertEqual(r_ctrl_bag.returncode, 0, f"Untouched retagged bag must pass: {r_ctrl_bag.stdout}")

        # Directory mode still strictly rejects unregistered extra files!
        extra_dir = self.base / "p1_extra_dir"
        _sh.copytree(p1_dir, extra_dir, ignore=_sh.ignore_patterns("_audit_output*"))
        (extra_dir / "unregistered_extra.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        r_extra = self._run_tool("verify-bag", "--release-dir", str(rel2), "--root", str(extra_dir))
        self.assertEqual(r_extra.returncode, 2)
        self.assertIn("unregistered extra file", r_extra.stdout)

        # File --root against a directory bag MUST fail!
        r_froot = self._run_tool("verify-bag", "--release-dir", str(rel2), "--root", str(img_pdf))
        self.assertEqual(r_froot.returncode, 2)
        self.assertIn("Audit-Scope", r_froot.stdout)

        # Duplicate Audit-Scope tag MUST fail!
        bd_dup = self.base / "bag_dup_scope"
        _sh.copytree(rel2, bd_dup)
        (bd_dup / "bag-info.txt").write_text((bd_dup / "bag-info.txt").read_text(encoding="utf-8") + "Audit-Scope: single-file\n", encoding="utf-8")
        _retag_local(bd_dup)
        r_dup = self._run_tool("verify-bag", "--release-dir", str(bd_dup))
        self.assertEqual(r_dup.returncode, 2)
        self.assertIn("duplicate Audit-Scope", r_dup.stdout)

        # Forging Audit-Scope: single-file on a 2-file bag MUST fail!
        bd_sf2 = self.base / "bag_sf_2files"
        _sh.copytree(rel2, bd_sf2)
        (bd_sf2 / "bag-info.txt").write_text(
            (bd_sf2 / "bag-info.txt").read_text(encoding="utf-8").replace("Audit-Scope: directory", "Audit-Scope: single-file"),
            encoding="utf-8",
        )
        _retag_local(bd_sf2)
        r_sf2 = self._run_tool("verify-bag", "--release-dir", str(bd_sf2))
        self.assertEqual(r_sf2.returncode, 2)
        self.assertIn("exactly 1 source", r_sf2.stdout)

        self.assertEqual(self._run_tool("unlock", "--run-id", "p1-trunc-1", "--manifest", pf1["manifest_path"], "--lock-token", pf1["lock_token"]).returncode, 0)

        # P1-2, P1-3, P1-4, P1-NEW (Phase 4 unlock command outside format_failure_report), P2-1/2/4 static contracts on audit.rhai
        rhai_src = (Path(__file__).resolve().parent.parent / "workflows" / "audit.rhai").read_text(encoding="utf-8")
        self.assertIn("if p2_ckpt_ok {", rhai_src)
        p2_gate_block = rhai_src[rhai_src.index("if p2_ckpt_ok {") : rhai_src.index("if p2_ckpt_ok {") + 400]
        self.assertIn('label: "audit-verifier"', p2_gate_block)
        self.assertIn("if interactive_rebuttal && p3_ckpt_ok && final_bundle.unverified_fallback != true {", rhai_src)
        self.assertNotIn('err_txt.contains("503")', rhai_src, "Bare '503' check falsely matches run IDs like T150312Z!")
        self.assertIn('err_txt.contains("HTTP 503")', rhai_src)
        self.assertIn('err_txt.contains("unlock --run-id")', rhai_src)
        self.assertNotIn('err_txt.contains("unlock")', rhai_src)
        self.assertLess(
            rhai_src.index('err_txt.contains("已被审计任务")'),
            rhai_src.index('err_txt.contains("HTTP 503")'),
            "Lock error check MUST run BEFORE HTTP 503 diagnosis!",
        )
        # Phase 4 failure MUST append unlock_cmd_str OUTSIDE format_failure_report so 503/lock branches never swallow it!
        p4_fail_sec = rhai_src[rhai_src.index("Phase 4（确定性报告导出与完整性解锁）") : rhai_src.index("Phase 4（确定性报告导出与完整性解锁）") + 500]
        self.assertIn(") + (if eu_ok {", p4_fail_sec)
        self.assertIn("unlock_cmd_str", p4_fail_sec)
        self.assertIn("type_of(res.error)", rhai_src)
        self.assertIn("inv.ok != true && type_of(inv.error)", rhai_src)

    def test_visual_backbone_html_report_xss_bagit_and_draft_isolation(self) -> None:
        """Interactive self-contained HTML visual report regression gates:
        - Generates 核查可视化报告.html in out_dir and releases/<tag>/data/ with embedded offline previews (cited page + figure page + standalone image).
        - Bidirectional finding <-> gallery page linking works for Chinese multi-page refs ('第1、2页').
        - Supports both deterministic document_backbone synthesis and verifier-provided document_backbone.
        - XSS & CSP hardening: hostile '</script><img onerror=...>' & '<!--' payloads cannot break out of JSON script block; zero innerHTML in JS.
        - RFC 8493 BagIt & W3C RO-Crate 1.2 (text/html) pass verify-bag with zero leaked host absolute paths.
        - --partial draft writes 核查可视化报告_阶段性草稿.html without overwriting official 核查可视化报告.html.
        """
        import fitz
        import io
        from PIL import Image

        pkg = self.base / "vis_html_pkg"
        pkg.mkdir()
        pdf_fp = pkg / "Study_Design.pdf"
        pdoc = fitz.open()
        pg1 = pdoc.new_page()
        pg1.insert_text((50, 50), "Core Proposal: 7-mutation backbone (NTD 5 + RBD 2, total 604 aa).")
        pg2 = pdoc.new_page()
        pg2.insert_text((50, 50), "Fig. 1 Phylogenetic tree and clade placement (n = 25).")
        buf = io.BytesIO()
        Image.new("RGB", (240, 160), color=(30, 120, 180)).save(buf, "PNG")
        pg2.insert_image(fitz.Rect(50, 80, 320, 260), stream=buf.getvalue())
        pdoc.save(pdf_fp)
        pdoc.close()

        # Also add a standalone source image
        img_fp = pkg / "Fig2_extra.png"
        Image.new("RGB", (200, 120), color=(180, 60, 40)).save(img_fp, "PNG")

        pf = json.loads(self._run_tool("preflight", "--root", str(pkg), "--run-id", "vis-html-1", "--dpi", "100").stdout)
        self.assertTrue(pf["ok"])

        xss_probe = "</script><img src=x onerror=alert(1)><!-- evil --> A --> B\u2028mid\u2029end"
        # Negative & disambiguation tests for _extract_finding_page_refs:
        # 1) biomedical proteins & p-values MUST NOT be parsed as page numbers
        fake_mf = [
            {"rel_path": "Study_Design.pdf", "ext": ".pdf"},
            {"rel_path": "table.docx", "ext": ".docx"},
        ]
        for neg_txt in ("p53 blot", "P21 expression", "p16 and p38 levels", "t(10)=2.1, p.05", "p 0.05 significant", "table.docx 第3页"):
            self.assertEqual(pa._extract_finding_page_refs({"location": neg_txt}, fake_mf), [], f"False page match on {neg_txt!r}")
        self.assertEqual(pa._extract_finding_page_refs({"location": "见p.2 与 Study_Design.pdf"}, fake_mf), [("Study_Design.pdf", 2)])
        # 2) multi-PDF MUST NOT produce Cartesian cross-product, and substring s1.pdf MUST NOT match figs1.pdf
        multi_mf = [
            {"rel_path": "main.pdf", "ext": ".pdf"},
            {"rel_path": "supp.pdf", "ext": ".pdf"},
            {"rel_path": "s1.pdf", "ext": ".pdf"},
            {"rel_path": "figs1.pdf", "ext": ".pdf"},
        ]
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf p. 3; supp.pdf p. 7"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 7)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "figs1.pdf p. 2"}, multi_mf),
            [("figs1.pdf", 2)],
        )
        # 3) 16-bit microscopy/blot image MUST be linear-stretched rather than clipped to solid white!
        import numpy as _np
        grad16 = _np.linspace(1000, 61000, 64 * 64, dtype=_np.uint16).reshape(64, 64)
        im16_buf = io.BytesIO()
        Image.fromarray(grad16).save(im16_buf, format="PNG")
        uri16, w16, h16, _bl16, notes16 = pa._encode_preview_image_data_uri(im16_buf.getvalue(), ext_hint=".png")
        self.assertTrue(uri16.startswith("data:image/jpeg;base64,"))
        self.assertTrue(any("16-bit" in n for n in notes16), f"Expected 16-bit contrast-stretch notice: {notes16}")
        import base64 as _b64
        dec16 = _np.asarray(Image.open(io.BytesIO(_b64.b64decode(uri16.split(",", 1)[1]))).convert("L"))
        self.assertLess(int(dec16.min()), 40, "16-bit preview clipped dark end!")
        self.assertGreater(int(dec16.max()), 215, "16-bit preview clipped bright end!")
        # _safe_inline_json handles NaN/Infinity & hostile HTML sequences as 100% strict RFC 8259 JSON!
        strict_s = pa._safe_inline_json({"s": xss_probe, "nan": float("nan"), "inf": float("inf")})
        self.assertNotIn("<", strict_s)
        self.assertNotIn(">", strict_s)
        parsed_strict = json.loads(strict_s)
        self.assertEqual(parsed_strict["s"], xss_probe)
        self.assertIsNone(parsed_strict["nan"])
        self.assertIsNone(parsed_strict["inf"])

        f_official = self.base / "vis_findings.json"
        f_official.write_text(json.dumps({
            "run_id": "vis-html-1",
            "manifest_fingerprint": pf["manifest_fingerprint"],
            "manifest_revision": 0,
            "title": f"Visual Test {xss_probe}",
            "audit_completed": True,
            "overall_conclusion": f"Summary {xss_probe}",
            "document_backbone": {
                "core_thesis": f"Core thesis with {xss_probe}",
                "key_architecture": [
                    {"label": "Backbone", "value": "604 aa construct", "status": "issue", "page_ref": "第1页", "linked_finding_ids": ["A-01"]},
                ],
                "key_chains": [
                    {"title": "Construct length", "steps": ["SP 17", "NTD 336", "RBD 216"], "verdict_note": "Check HA_TM", "linked_finding_ids": ["A-01"]},
                ],
                "sections": [
                    {"page_or_section": "第1页", "summary": "Core design", "linked_finding_ids": ["A-01"]},
                ],
            },
            "findings": [
                {
                    "id": "A-01",
                    "severity": "高",
                    "verdict": "确认不一致",
                    "verification_status": "verified",
                    "category": "长度定义",
                    "location": f"Study_Design.pdf，第1、2页 {xss_probe}",
                    "original_value": f"604 aa {xss_probe}",
                    "description": f"Mismatch {xss_probe}",
                    "evidence": "17+336+7+216+5=581",
                    "suggestion": "Clarify total length",
                },
            ],
            "coverage": [
                {"item": "Study_Design.pdf", "source_files": "Study_Design.pdf", "status": "已核查，发现明确错误或不一致", "note": "ok"},
                {"item": "Fig2_extra.png", "source_files": "Fig2_extra.png", "status": "已核查，未发现明确错误", "note": "ok"},
            ],
            "passed_controls": ["25 sequences checked"],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")

        r_exp = self._run_tool("export-report", "--findings", str(f_official), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean")
        self.assertEqual(r_exp.returncode, 0, r_exp.stdout + r_exp.stderr)
        exp = json.loads(r_exp.stdout)
        self.assertTrue(exp["ok"] and exp["published"])
        html_fp = Path(exp["html_path"])
        self.assertTrue(html_fp.is_file() and html_fp.name == "核查可视化报告.html")
        self.assertIn("核查可视化报告.html", exp["summary_markdown"])
        self.assertIn("文档核心主干：", exp["summary_markdown"])
        self.assertGreaterEqual(exp["gallery_count"], 3)

        html_txt = html_fp.read_text(encoding="utf-8")
        self.assertIn("base-uri 'none'", html_txt)
        self.assertIn("form-action 'none'", html_txt)
        self.assertIn("script-src 'sha256-", html_txt)
        self.assertNotIn("script-src 'unsafe-inline'", html_txt)
        for bad_sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(bad_sink, html_txt)
        self.assertNotIn("</script><img src=x", html_txt, "Unescaped </script> XSS break-out detected!")
        self.assertNotIn(str(self.base), html_txt, "Host absolute path leaked into portable HTML report!")

        import base64 as _b64_csp, hashlib as _hl_csp, re as _re
        # Verify exact CSP SHA-256 hash matches the <script>...</script> body byte-for-byte
        m_js = _re.search(r"<script>(.*?)</script>", html_txt, _re.S)
        self.assertIsNotNone(m_js)
        js_body = m_js.group(1)
        expected_digest = _b64_csp.b64encode(_hl_csp.sha256(js_body.encode("utf-8")).digest()).decode("ascii")
        self.assertIn(f"script-src 'sha256-{expected_digest}'", html_txt)
        # Verify EVERY static getElementById("...") lookup in JS exists in the HTML shell!
        shell_part = html_txt.split('<script id="audit-report-data"')[0]
        shell_ids = set(_re.findall(r'\bid="([^"]+)"', shell_part)) | {"audit-report-data"}
        js_refs = set(_re.findall(r'getElementById\(\s*["\']([^"\']+)["\']\s*\)', js_body))
        self.assertTrue(len(js_refs) >= 20, f"Unexpectedly few getElementById lookups: {len(js_refs)}")
        self.assertEqual(js_refs - shell_ids, set(), f"Missing DOM IDs referenced by JS: {js_refs - shell_ids}")

        m_json = _re.search(r'<script id="audit-report-data" type="application/json">(.*?)</script>', html_txt, _re.S)
        self.assertIsNotNone(m_json)
        # Strict raw JSON parse with ZERO manual .replace() unescaping!
        data = json.loads(m_json.group(1))
        self.assertEqual(data["backbone"]["source"], "verifier")
        self.assertIn(xss_probe, data["backbone"]["core_thesis"])
        self.assertEqual(len(data["finding_to_gallery"].get("A-01", [])), 2, f"A-01 must link to both p.1 & p.2: {data['finding_to_gallery']}")
        self.assertTrue(all(g["data_uri"].startswith("data:image/") for g in data["gallery"]))

        # BagIt + RO-Crate 1.2 includes data/核查可视化报告.html as text/html and passes verify-bag!
        rel_dir = Path(exp["release_dir"])
        rc_obj = json.loads((rel_dir / "ro-crate-metadata.json").read_text(encoding="utf-8"))
        html_ents = [e for e in rc_obj["@graph"] if isinstance(e, dict) and e.get("encodingFormat") == "text/html"]
        self.assertEqual(len(html_ents), 1, f"RO-Crate must register HTML report as text/html: {rc_obj}")
        r_vb = self._run_tool("verify-bag", "--release-dir", str(rel_dir), "--root", str(pkg))
        self.assertEqual(r_vb.returncode, 0, r_vb.stdout)

        # Partial draft writes 核查可视化报告_阶段性草稿.html and NEVER overwrites official 核查可视化报告.html!
        official_bytes = html_fp.read_bytes()
        rel_html_bytes = (rel_dir / "data" / "核查可视化报告.html").read_bytes()
        r_part = self._run_tool("export-report", "--findings", str(f_official), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--partial", "--clean")
        self.assertEqual(r_part.returncode, 0, r_part.stdout)
        part_exp = json.loads(r_part.stdout)
        draft_html = Path(part_exp["html_path"])
        self.assertTrue(draft_html.is_file() and draft_html.name == "核查可视化报告_阶段性草稿.html")
        self.assertEqual(html_fp.read_bytes(), official_bytes, "Partial export must NEVER overwrite official HTML report!")
        self.assertEqual((rel_dir / "data" / "核查可视化报告.html").read_bytes(), rel_html_bytes)

        # Deterministic backbone fallback when document_backbone is omitted
        f_no_bb = self.base / "vis_no_bb.json"
        no_bb_payload = json.loads(f_official.read_text(encoding="utf-8"))
        no_bb_payload.pop("document_backbone", None)
        f_no_bb.write_text(json.dumps(no_bb_payload, ensure_ascii=False), encoding="utf-8")
        r_det = self._run_tool("export-report", "--findings", str(f_no_bb), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--partial", "--clean")
        self.assertEqual(r_det.returncode, 0, r_det.stdout)
        det_html = Path(json.loads(r_det.stdout)["html_path"]).read_text(encoding="utf-8")
        det_data = json.loads(_re.search(r'<script id="audit-report-data" type="application/json">(.*?)</script>', det_html, _re.S).group(1))
        self.assertEqual(det_data["backbone"]["source"], "deterministic")
        self.assertTrue(det_data["backbone"]["core_thesis"])
        self.assertGreaterEqual(len(det_data["backbone"]["sections"]), 2)

        self.assertEqual(self._run_tool("unlock", "--run-id", "vis-html-1", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"]).returncode, 0)

        # Static contract check on audit.rhai for document_backbone & html_path
        rhai_src = (Path(__file__).resolve().parent.parent / "workflows" / "audit.rhai").read_text(encoding="utf-8")
        self.assertIn('"document_backbone":', rhai_src)
        self.assertIn('"html_path":', rhai_src)
        self.assertIn("html_path:", rhai_src)

    def test_pr51_closed_loop_html_rebuttal_and_edge_hardening(self) -> None:
        """PR #51 regression gates:
        1. Page-before-filename bracketed refs (`第3页（main.pdf）与第7页（supp.pdf）`, `p. 2 (main.pdf)`)
        2. Duplicate basenames across subdirectories (`a/main.pdf` vs `b/main.pdf`) skipped unless full path given
        3. Non-finite float32 (NaN/Inf), all-NaN float32, and constant 16-bit image previews handled cleanly
        4. Exact omission counts when mirror_dir is None or cited page is out-of-range
        5. HTML closed-loop rebuttal UI + auto-discovery of `核查回填反馈_*.csv` in `preflight` -> `recheck-diff`
        """
        import base64 as _b64
        import hashlib as _hl
        import io as _io
        import re as _re
        import fitz
        import numpy as _np
        from PIL import Image

        # 1. Bracketed page-before-filename binding + cross-file paren non-regression!
        multi_mf = [
            {"rel_path": "main.pdf", "ext": ".pdf"},
            {"rel_path": "supp.pdf", "ext": ".pdf"},
        ]
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "第3页（main.pdf）与第7页（supp.pdf）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 7)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "p. 2 (main.pdf), p. 5 (supp.pdf)"}, multi_mf),
            [("main.pdf", 2), ("supp.pdf", 5)],
        )
        # Cross-file parenthetical citation MUST NOT mis-bind page 3 to supp.pdf!
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf 第3页（supp.pdf 第5页）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 5)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf p. 3 (supp.pdf p. 5)"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 5)],
        )
        # Bracket-bound filename MUST NOT hijack subsequent pages in same sentence!
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf 第1页（supp.pdf），第5页"}, multi_mf),
            [("supp.pdf", 1), ("main.pdf", 5)],
        )

        # 2. Ambiguous duplicate basenames across subdirectories MUST NOT silently bind to first file!
        dup_mf = [
            {"rel_path": "a/main.pdf", "ext": ".pdf"},
            {"rel_path": "b/main.pdf", "ext": ".pdf"},
        ]
        self.assertEqual(pa._extract_finding_page_refs({"location": "main.pdf p. 3"}, dup_mf), [])
        self.assertEqual(pa._extract_finding_page_refs({"location": "b/main.pdf p. 3"}, dup_mf), [("b/main.pdf", 3)])

        # 3a. Float32 TIFF with NaN and Inf pixels -> scales finite pixels cleanly without turning solid black!
        f32 = _np.linspace(10.0, 500.0, 64 * 64, dtype=_np.float32).reshape(64, 64)
        f32[0, 0] = _np.nan
        f32[0, 1] = _np.inf
        f32[0, 2] = -_np.inf
        buf_f = _io.BytesIO()
        Image.fromarray(f32, mode="F").save(buf_f, format="TIFF")
        uri_f, _, _, _, notes_f = pa._encode_preview_image_data_uri(buf_f.getvalue(), ext_hint=".tif")
        self.assertTrue(uri_f.startswith("data:image/jpeg;base64,"))
        self.assertTrue(any("NaN/Inf" in n for n in notes_f), f"Expected NaN/Inf notice: {notes_f}")
        dec_f = _np.asarray(Image.open(_io.BytesIO(_b64.b64decode(uri_f.split(",", 1)[1]))).convert("L"))
        self.assertGreater(int(dec_f.max()), 210, "Float32 finite gradient collapsed to black!")

        # 3b. All-NaN float32 TIFF -> cleanly omitted with explicit notice
        all_nan = _np.full((16, 16), _np.nan, dtype=_np.float32)
        buf_nan = _io.BytesIO()
        Image.fromarray(all_nan, mode="F").save(buf_nan, format="TIFF")
        uri_nan, _, _, _, notes_nan = pa._encode_preview_image_data_uri(buf_nan.getvalue(), ext_hint=".tif")
        self.assertEqual(uri_nan, "")
        self.assertTrue(any("不含有效有限像素" in n for n in notes_nan))

        # 3c. Constant 16-bit PNG -> renders mid-gray (~128) with explicit notice instead of solid black
        const16 = _np.full((32, 32), 4000, dtype=_np.uint16)
        buf_c16 = _io.BytesIO()
        Image.fromarray(const16).save(buf_c16, format="PNG")
        uri_c16, _, _, _, notes_c16 = pa._encode_preview_image_data_uri(buf_c16.getvalue(), ext_hint=".png")
        self.assertTrue(uri_c16.startswith("data:image/jpeg;base64,"))
        self.assertTrue(any("常数" in n for n in notes_c16))
        dec_c16 = _np.asarray(Image.open(_io.BytesIO(_b64.b64decode(uri_c16.split(",", 1)[1]))).convert("L"))
        self.assertTrue(110 <= int(dec_c16.mean()) <= 145, f"Expected mid-gray preview, got mean={dec_c16.mean()}")

        # 4. Omission count when mirror_dir is None
        tmp_rd = self.base / "omission_rd"
        tmp_rd.mkdir()
        g_items, _, g_notes = pa._collect_visual_gallery(
            tmp_rd,
            {"run_id": "om1", "readonly_mirror_dir": "", "files": [{"rel_path": "x.pdf", "ext": ".pdf"}]},
            [{"id": "A-01", "location": "x.pdf 第1页"}],
            [],
        )
        self.assertEqual(g_items, [])
        self.assertTrue(any("1 张" in n for n in g_notes), f"Expected omitted count when mirror_dir missing: {g_notes}")

        # 5. End-to-end closed-loop HTML rebuttal CSV -> preflight auto-discovery -> recheck_context.json -> re-export prefill!
        pkg = self.base / "pr51_pkg"
        pkg.mkdir()
        pdf_fp = pkg / "Paper.pdf"
        pdoc = fitz.open()
        pg1 = pdoc.new_page(width=595, height=842)
        pg1.insert_text((50, 70), "Core Study\nSample size n=12 across 2 groups.")
        pdoc.save(pdf_fp)
        pdoc.close()

        pf1 = json.loads(self._run_tool("preflight", "--root", str(pkg), "--run-id", "pr51-r1", "--dpi", "100").stdout)
        self.assertTrue(pf1["ok"])
        f1 = self.base / "pr51_f1.json"
        f1.write_text(json.dumps({
            "run_id": "pr51-r1",
            "manifest_fingerprint": pf1["manifest_fingerprint"],
            "manifest_revision": 0,
            "title": "PR51 Closed Loop Test",
            "audit_completed": True,
            "overall_conclusion": "1 issue to review.",
            "findings": [{
                "id": "A-01",
                "severity": "高",
                "verdict": "确认不一致",
                "verification_status": "verified",
                "category": "样本量",
                "location": "Paper.pdf 第1页",
                "original_value": "n=12",
                "description": "Group sum mismatch",
                "evidence": "5+6=11 != 12",
                "suggestion": "Verify exact n",
            }],
            "coverage": [{"item": "Paper.pdf", "source_files": "Paper.pdf", "status": "已核查，发现明确错误或不一致", "note": "ok"}],
            "passed_controls": ["PDF intact"],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")

        exp1 = json.loads(self._run_tool("export-report", "--findings", str(f1), "--manifest", pf1["manifest_path"], "--out-dir", pf1["out_dir"], "--clean").stdout)
        self.assertTrue(exp1["ok"] and exp1["published"])
        html1 = Path(exp1["html_path"]).read_text(encoding="utf-8")
        # Verify exact CSP SHA-256 + DOM ID integrity after PR #51 UI additions
        js1 = _re.search(r"<script>(.*?)</script>", html1, _re.S).group(1)
        dig1 = _b64.b64encode(_hl.sha256(js1.encode("utf-8")).digest()).decode("ascii")
        self.assertIn(f"script-src 'sha256-{dig1}'", html1)
        shell1 = html1.split('<script id="audit-report-data"')[0]
        ids1 = set(_re.findall(r'\bid="([^"]+)"', shell1)) | {"audit-report-data"}
        refs1 = set(_re.findall(r'getElementById\(\s*["\']([^"\']+)["\']\s*\)', js1))
        self.assertEqual(refs1 - ids1, set(), f"Missing DOM IDs: {refs1 - ids1}")

        data1 = json.loads(_re.search(r'<script id="audit-report-data" type="application/json">(.*?)</script>', html1, _re.S).group(1))
        fkey1 = data1["findings"][0]["finding_key"]
        self.assertTrue(fkey1)
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr51-r1", "--manifest", pf1["manifest_path"], "--lock-token", pf1["lock_token"]).returncode, 0)

        # Drop an HTML-exported `核查回填反馈_pr51-r1.csv` into out_dir and run Round-2 preflight -> auto-discovered!
        fb_csv = Path(pf1["out_dir"]) / "核查回填反馈_pr51-r1.csv"
        fb_csv.write_text(
            "\ufeff疑点编号,finding_key,run_id,原文具体位置,判定结论,作者处理,作者说明\r\n"
            f'A-01,{fkey1},pr51-r1,"Paper.pdf 第1页",确认不一致,已修改,"\'=1+1 已核对原始记录并修正为 n=11"\r\n',
            encoding="utf-8",
        )
        pf2 = json.loads(self._run_tool("preflight", "--root", str(pkg), "--run-id", "pr51-r2", "--dpi", "100").stdout)
        self.assertTrue(pf2["ok"])
        self.assertTrue(pf2["recheck_context_path"], "preflight must auto-discover HTML feedback CSV!")
        rc2 = json.loads(Path(pf2["recheck_context_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(rc2["author_responses"]), 1)
        self.assertEqual(rc2["author_responses"][0]["finding_key"], fkey1)
        self.assertEqual(rc2["author_responses"][0]["author_status"], "已修改")
        self.assertEqual(rc2["author_responses"][0]["author_note"], "=1+1 已核对原始记录并修正为 n=11")
        # Export round-2 official report, then test stale round-1 CSV MUST NOT override newer round-2 XLSX!
        f2 = self.base / "pr51_f2.json"
        p2_obj = json.loads(f1.read_text(encoding="utf-8"))
        p2_obj["run_id"] = "pr51-r2"
        p2_obj["manifest_fingerprint"] = pf2["manifest_fingerprint"]
        f2.write_text(json.dumps(p2_obj, ensure_ascii=False), encoding="utf-8")
        exp2 = json.loads(self._run_tool("export-report", "--findings", str(f2), "--manifest", pf2["manifest_path"], "--out-dir", pf2["out_dir"], "--clean").stdout)
        self.assertTrue(exp2["ok"] and exp2["published"])
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr51-r2", "--manifest", pf2["manifest_path"], "--lock-token", pf2["lock_token"]).returncode, 0)
        # Update round-2 tracking CSV with conflicting status ("申诉-非错误") while stale round-1 HTML CSV still sits in out_dir!
        import os as _os, time as _time
        r2_csv = Path(exp2["csv_path"])
        r2_csv.write_text(
            "\ufeff疑点编号,finding_key,run_id,原文具体位置,判定结论,作者处理,作者说明\r\n"
            f'A-01,{fkey1},pr51-r2,"Paper.pdf 第1页",确认不一致,申诉-非错误,"round2 newer reply"\r\n',
            encoding="utf-8",
        )
        now_t = _time.time() + 10
        _os.utime(r2_csv, (now_t, now_t))
        pf3 = json.loads(self._run_tool("preflight", "--root", str(pkg), "--run-id", "pr51-r3", "--dpi", "100").stdout)
        self.assertTrue(pf3["ok"])
        self.assertIn("已跳过历史批次反馈文件", pf3["recheck_warning"])
        rc3 = json.loads(Path(pf3["recheck_context_path"]).read_text(encoding="utf-8"))
        self.assertEqual(rc3["author_responses"][0]["author_status"], "申诉-非错误")
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr51-r3", "--manifest", pf3["manifest_path"], "--lock-token", pf3["lock_token"]).returncode, 0)

    def test_pr52_side_by_side_lightbox_and_two_tier_large_gallery(self) -> None:
        """PR #52 regression gates:
        1. Bracketed citation with trailing non-page qualifier (`第3页（main.pdf 表1）与第7页（supp.pdf 表2）`)
        2. 2-tier adaptive gallery preview (items > max_items gracefully embed as 640px `thumb` instead of silent drop!)
        3. Exact SHA-256 CSP digest + static DOM ID completeness with new side-by-side compare Lightbox controls
        """
        import base64 as _b64
        import hashlib as _hl
        import re as _re
        from PIL import Image

        # 1. Bracketed citation with trailing qualifier + ALL Opus 5.6 negative cross-file regression cases!
        multi_mf = [{"rel_path": "main.pdf", "ext": ".pdf"}, {"rel_path": "supp.pdf", "ext": ".pdf"}]
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "第3页（main.pdf 表1）与第7页（supp.pdf 表2）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 7)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf 第3页（supp.pdf 第5-7页）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 5), ("supp.pdf", 6), ("supp.pdf", 7)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf 第3页（supp.pdf 第5、7页）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 5), ("supp.pdf", 7)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf 第3页（supp.pdf 第5至7页）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 5), ("supp.pdf", 6), ("supp.pdf", 7)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf 第3页（supp.pdf p5）"}, multi_mf),
            [("main.pdf", 3)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "main.pdf 第3页（supp.pdf 表2）"}, multi_mf),
            [("main.pdf", 3)],
        )

        # 2. Large-package 2-tier preview (6 images with max_items=3, max_thumb_items=6 -> 3 full + 3 thumb!)
        mir = self.base / "pr52_mir"
        mir.mkdir()
        rd = self.base / "pr52_rd"
        rd.mkdir()
        mf_files = []
        for idx in range(6):
            fn = f"Fig_{idx + 1:02d}.png"
            Image.new("RGB", (900, 600), color=(40 * idx % 255, 110, 180)).save(mir / fn, "PNG")
            mf_files.append({"rel_path": fn, "ext": ".png", "category": "figure", "size_bytes": (mir / fn).stat().st_size, "sha256": f"{idx:064x}"})
        g_items, _, g_notes = pa._collect_visual_gallery(
            rd,
            {"run_id": "pr52-big", "readonly_mirror_dir": str(mir), "files": mf_files},
            [],
            [],
            max_items=3,
            max_thumb_items=6,
        )
        self.assertEqual(len(g_items), 6)
        tiers = [g["preview_tier"] for g in g_items]
        self.assertEqual(tiers.count("full"), 3)
        self.assertEqual(tiers.count("thumb"), 3)
        self.assertTrue(all(g["width"] <= 640 for g in g_items if g["preview_tier"] == "thumb"))
        self.assertTrue(any("640px 紧凑缩略预览" in n for n in g_notes), g_notes)

        # 3. Render HTML with side-by-side controls and verify exact CSP SHA-256 + static DOM ID completeness
        out_html = self.base / "pr52_out.html"
        pa._build_visual_html_report(
            out_html,
            title="PR52 Compare Test",
            decision_code="FIX",
            decision_banner="Fix",
            summary_text="Summary",
            run_id="pr52-big",
            release_tag="r1",
            generated_at_utc="2026-12-28T00:00:00Z",
            is_partial=False,
            manifest={"files": mf_files},
            bundle={"counts": {}, "integrity": {"ok": True, "checked_files": 6}, "findings": []},
            backbone={"source": "deterministic", "core_thesis": "Test", "key_architecture": [], "key_chains": [], "sections": []},
            gallery_items=g_items,
            finding_to_gallery={},
            gallery_notes=g_notes,
        )
        html_txt = out_html.read_text(encoding="utf-8")
        js_body = _re.search(r"<script>(.*?)</script>", html_txt, _re.S).group(1)
        dig = _b64.b64encode(_hl.sha256(js_body.encode("utf-8")).digest()).decode("ascii")
        self.assertIn(f"script-src 'sha256-{dig}'", html_txt)
        shell = html_txt.split('<script id="audit-report-data"')[0]
        ids = set(_re.findall(r'\bid="([^"]+)"', shell)) | {"audit-report-data"}
        refs = set(_re.findall(r'getElementById\(\s*["\']([^"\']+)["\']\s*\)', js_body))
        self.assertEqual(refs - ids, set(), f"Missing DOM IDs: {refs - ids}")
        for req_id in ("lb-compare-toggle", "lb-compare-select", "lb-sync-toggle", "lb-swap", "lb-pane-a", "lb-pane-b", "lb-img-b"):
            self.assertIn(req_id, ids)

    def test_pr53_journal_precheck_retraction_and_multimodal_e2e(self) -> None:
        """PR #53 regression & 5-modality E2E stress test:
        1. Section & long qualifier bracketed citations (`第3页（main.pdf 第2节）`, `Supplementary Table 1, left`)
        2. 5-modality package (Manuscript.docx + Source_Data.xlsx + Raw_WB_16bit.tif + analysis.R + Supplement.pdf):
           - Offline citation integrity (orphan [6], uncited [2], gap [3], duplicate DOI)
           - 7-domain Nature/Science/Cell Reporting Summary readiness
           - Writing hygiene (TODO placeholder, 'data not shown', bare 'representative blot' without n)
        3. Mocked opt-in `--online-verify` Crossref DOI & PubMed PMID retraction detection (`retracted_count == 2`)
        4. HTML report renders `journal-precheck-panel`, passes exact SHA-256 CSP + DOM IDs + BagIt `verify-bag` + 16-bit TIFF preview!
        """
        import base64 as _b64
        import hashlib as _hl
        import io as _io
        import re as _re
        from unittest import mock as _mock
        import fitz
        import numpy as _np
        import openpyxl
        from docx import Document as _DocxDoc
        from PIL import Image

        # 1. Section & long-qualifier bracketed citations
        multi_mf = [{"rel_path": "main.pdf", "ext": ".pdf"}, {"rel_path": "supp.pdf", "ext": ".pdf"}]
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "第3页（main.pdf 第2节）与第7页（supp.pdf 第4节）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 7)],
        )
        self.assertEqual(
            pa._extract_finding_page_refs({"location": "第3页（main.pdf Supplementary Table 1, left）与第7页（supp.pdf 表2）"}, multi_mf),
            [("main.pdf", 3), ("supp.pdf", 7)],
        )

        # 2. Build realistic 5-modality submission package
        pkg = self.base / "pr53_multimodal"
        pkg.mkdir()

        # 2a. Manuscript.docx
        mdoc = _DocxDoc()
        mdoc.add_heading("Multimodal Pre-Submission Audit Study", level=1)
        mdoc.add_paragraph(
            "All experiments used n = 6 biological replicates across three independent experiments. "
            "Statistical comparisons used two-sided Mann-Whitney U tests with Benjamini-Hochberg FDR correction. "
            "This study was approved by the institutional IRB (Protocol No. IRB-2026-019; NCT05123456). "
            "Samples were randomized and investigators were blinded with pre-specified exclusion criteria. "
            "Data Availability: Source Data are deposited under GSE998877. "
            "Code Availability: Custom code is available at https://github.com/example/study-repo. "
            "Competing Interests: The authors declare no competing interests. Funding: Grant No. 2026-001."
        )
        mdoc.add_paragraph(
            "As previously reported [1, 4] and extended in [6] (95% CI [12, 45]), binding improved markedly (data not shown). "
            "Figure 2 shows a representative blot of target expression. "
            "Is it stable? Yes, todo en orden. "
            "TODO: verify final table legend before submission. "
            "（doi:10.1038/nature12968，但我们未发表的数据显示该蛋白在肝癌中显著上调） "
            "Dataset DOI: 10.5281/zenodo.3509134."
        )
        mdoc.add_paragraph("References")
        mdoc.add_paragraph("[1] Alpha et al. Nature 2024. doi:10.1038/nature12968 PMID: 38123456")
        mdoc.add_paragraph("[2] Retraction Notice. Nature 2024. doi:10.1038/nature13598")
        mdoc.add_paragraph("[4] Gamma et al. Cell 2025. doi:10.1038/nature12968")
        mdoc.save(pkg / "Manuscript.docx")

        # 2b. Source_Data.xlsx
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Fig1_Data"
        ws.append(["Group", "Value"])
        for g_lbl, v in [("Ctrl", 10.2), ("Ctrl", 11.4), ("Treat", 22.1), ("Treat", 23.5)]:
            ws.append([g_lbl, v])
        wb.save(pkg / "Source_Data.xlsx")

        # 2c. Raw_WB_16bit.tif
        grad16 = _np.linspace(1200, 58000, 128 * 128, dtype=_np.uint16).reshape(128, 128)
        Image.fromarray(grad16).save(pkg / "Raw_WB_16bit.tif", format="TIFF")

        # 2d. analysis.R
        (pkg / "analysis.R").write_text("df <- read.csv('Source_Data.csv')\nwilcox.test(df$a, df$b)\n", encoding="utf-8")

        # 2e. Supplement.pdf
        sdoc = fitz.open()
        sdoc.new_page(width=595, height=842).insert_text((50, 70), "Supplementary Information\nPage 1 overview.")
        sdoc.new_page(width=595, height=842).insert_text((50, 70), "Supplementary Figure S1\nPage 2 blot details.")
        sdoc.save(pkg / "Supplement.pdf")
        sdoc.close()

        # Run full offline preflight (ZERO network calls!)
        pf = json.loads(self._run_tool("preflight", "--root", str(pkg), "--run-id", "pr53-e2e-1", "--dpi", "100").stdout)
        self.assertTrue(pf["ok"])
        scan = json.loads(Path(pf["scan_summary_path"]).read_text(encoding="utf-8"))
        self.assertFalse(scan["online_verification"]["enabled"])
        jp = scan["journal_precheck"]
        self.assertTrue(jp["advisory_only"])
        cit = jp["citations"]
        self.assertEqual(cit["checked_reference_lists"], 1)
        # 95% CI [12, 45] MUST NOT be flagged as orphan citations 12 & 45!
        self.assertEqual(cit["orphan_citations"][0]["cited_missing"], [6])
        self.assertEqual(cit["uncited_references"][0]["uncited_numbers"], [2])
        self.assertEqual(cit["numbering_gaps"][0]["missing_numbers"], [3])
        self.assertEqual(len(cit["duplicate_dois"]), 1)
        # P0-2 privacy gate: Chinese prose after DOI MUST NEVER be captured into DOIs!
        self.assertIn("10.1038/nature12968", cit["dois"])
        self.assertIn("10.5281/zenodo.3509134", cit["dois"])
        self.assertTrue(all(d.isascii() and "肝癌" not in d for d in cit["dois"]), f"Non-ASCII prose leaked into DOIs: {cit['dois']}")
        self.assertIn("38123456", cit["pmids"])

        # All 7 Reporting Summary domains disclosed cleanly!
        rs_map = {r["id"]: r["status"] for r in jp["reporting_summary"]}
        self.assertEqual(len(rs_map), 7)
        for dom in ("sample_size_replicates", "statistical_rigor", "ethics_compliance", "bias_controls", "data_availability", "code_availability", "coi_funding"):
            self.assertEqual(rs_map[dom], "disclosed", f"Domain {dom} expected disclosed: {jp['reporting_summary']}")

        # P1-3 negative FP test + Round-2 CJK-adjacent & capitalized phrase positive recall tests!
        neg_jp = pa._scan_journal_precheck(
            [{"file": "Neg.pdf", "type": "pdf", "pages": [{"page": 1, "text": "Affiliation: Stockholm University. Airborne particles studied with t-test. Supported by Figure 2. Is it stable? Todo bien."}]}],
            [],
            {},
        )
        neg_rs = {r["id"]: r for r in neg_jp["reporting_summary"]}
        self.assertEqual(neg_rs["ethics_compliance"]["status"], "not_detected", neg_rs["ethics_compliance"])
        self.assertEqual(neg_rs["coi_funding"]["status"], "not_detected", neg_rs["coi_funding"])
        self.assertEqual(neg_rs["statistical_rigor"]["status"], "partial", neg_rs["statistical_rigor"])
        self.assertEqual(neg_jp["writing_hygiene"]["unresolved_placeholders_total"], 0, neg_jp["writing_hygiene"])

        # Round-2/3 isolated per-string recall tests (unmasked!) + wrapped DOI truncation detection!
        for sample_txt, dom_id, exp_tag in (
            ("经IRB批准", "ethics_compliance", "伦理审批"),
            ("注册号为NCT05123456", "ethics_compliance", "注册/批件编号"),
            ("Ethics Committee approved", "ethics_compliance", "伦理审批"),
            ("Institutional Review Board approved", "ethics_compliance", "伦理审批"),
            ("Informed consent was obtained", "ethics_compliance", "伦理审批"),
            ("Protocol No. 2026-9", "ethics_compliance", "注册/批件编号"),
            ("采用ANOVA分析", "statistical_rigor", "具体检验方法"),
            ("Student's t test", "statistical_rigor", "具体检验方法"),
            ("采用FDR校正", "statistical_rigor", "单双侧/多重校正"),
            ("Two-sided test", "statistical_rigor", "单双侧/多重校正"),
            ("存放于GSE998877数据库", "data_availability", "公共库编号/仓储"),
            ("uploaded to figshare", "data_availability", "公共库编号/仓储"),
            ("supported by grants from the NIH", "coi_funding", "基金资助声明"),
            ("Funding:NSFC 123", "coi_funding", "基金资助声明"),
        ):
            r_iso = pa._scan_journal_precheck([{"file": "Iso.pdf", "type": "pdf", "pages": [{"page": 1, "text": sample_txt}]}], [], {})
            iso_map = {r["id"]: r["matched_terms"] for r in r_iso["reporting_summary"]}
            self.assertIn(exp_tag, iso_map[dom_id], f"Failed isolated recall for {sample_txt!r}: {iso_map[dom_id]}")

        wrap_jp = pa._scan_journal_precheck(
            [{
                "file": "Wrap.pdf",
                "type": "pdf",
                "pages": [{
                    "page": 1,
                    "text": (
                        "参见10.1038/nature12968；doi:10.1038/nature12968;PMID:24476887\n"
                        "Hyphen wrap: 10.1038/s41586-\n024-99999-z.\n"
                        "Dot wrap: 10.1016/j.cell.2024.\n01.001\n"
                        "Pre-hyphen wrap: 10.1038/s41586\n-024-99999-z\n"
                        "Nonexistent: 10.9999/does-not-exist."
                    ),
                }],
            }],
            [],
            {},
        )
        self.assertIn("10.1038/nature12968", wrap_jp["citations"]["dois"])
        self.assertIn("10.1038/s41586-024-99999-z", wrap_jp["citations"]["dois"])
        self.assertNotIn("10.1038/nature12968;pmid:24476887", wrap_jp["citations"]["dois"])
        self.assertIn("24476887", wrap_jp["citations"]["pmids"])
        self.assertIn("10.1016/j.cell.2024", wrap_jp["citations"]["possibly_truncated_dois"])
        self.assertIn("10.1038/s41586", wrap_jp["citations"]["possibly_truncated_dois"])
        self.assertNotIn("10.1038/s41586-024-99999-z", wrap_jp["citations"]["possibly_truncated_dois"])

        # 4 wrapped-tail blocker cases MUST be flagged truncated, while 3 reverse cases MUST NOT be flagged!
        for pos_txt, exp_doi in (
            ("10.1016/j.cell.2024.01.\n001.", "10.1016/j.cell.2024.01"),
            ("10.1016/j.cell.2024.01.\n001. Epub 2024", "10.1016/j.cell.2024.01"),
            ("10.1016/j.cell.2024.\n01.001, accessed", "10.1016/j.cell.2024"),
            ("10.1016/j.cell.2024.\n01.001。参见", "10.1016/j.cell.2024"),
        ):
            r_pos = pa._scan_journal_precheck([{"file": "P.pdf", "type": "pdf", "pages": [{"page": 1, "text": pos_txt}]}], [], {})
            self.assertIn(exp_doi, r_pos["citations"]["possibly_truncated_dois"], f"Expected truncated flag on {pos_txt!r}")
        for rev_txt, rev_doi in (
            ("10.9999/fake-a\n(2) B. 2024.", "10.9999/fake-a"),
            ("10.9999/fake-b\n10.1038/next-doi", "10.9999/fake-b"),
            ("10.9999/fake-c\nPMID:24476887", "10.9999/fake-c"),
        ):
            r_rev = pa._scan_journal_precheck([{"file": "R.pdf", "type": "pdf", "pages": [{"page": 1, "text": rev_txt}]}], [], {})
            self.assertNotIn(rev_doi, r_rev["citations"]["possibly_truncated_dois"], f"Must NOT flag truncated on {rev_txt!r}")

        # Fake DOIs in an ordinary numbered reference list with trailing text MUST NOT be flagged as truncated (all 3 -> not_found)!
        fake_list_jp = pa._scan_journal_precheck(
            [{
                "file": "FakeRefs.pdf",
                "type": "pdf",
                "pages": [{
                    "page": 1,
                    "text": (
                        "References\n"
                        "[1] A. 2024. doi:10.9999/fake-one.\n"
                        "[2] B. 10.9999/fake-two\n"
                        "[3] C. 10.9999/fake-three.\n"
                        "Acknowledgements: thank you."
                    ),
                }],
            }],
            [],
            {},
        )
        self.assertEqual(fake_list_jp["citations"]["possibly_truncated_dois"], [], fake_list_jp["citations"])

        import urllib.error as _uerr
        class _FakeResp:
            def __init__(self, payload_obj) -> None:
                self._b = json.dumps(payload_obj).encode("utf-8")
                self.status = 200
            def read(self) -> bytes:
                return self._b
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        # Verify wrapped DOIs return `possibly_truncated` (not_found_count=0) while real nonexistent DOIs return `not_found`!
        def _fake_urlopen_wrap_and_404(req, timeout=5):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.crossref.org/works/" in u:
                raise _uerr.HTTPError(u, 404, "Not Found", {}, None)
            if "doi.org/doiRA/" in u:
                return _FakeResp([{"DOI": "x", "status": "DOI does not exist"}])
            return _FakeResp({"result": {}})

        with _mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen_wrap_and_404):
            ov_fake3 = pa._run_opt_in_online_accession_verify({"urls": [], "valid_accessions": []}, {}, journal_precheck=fake_list_jp)
        self.assertEqual(ov_fake3["not_found_count"], 3, f"All 3 fake DOIs in reference list must be not_found: {ov_fake3}")

        with _mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen_wrap_and_404):
            ov_w = pa._run_opt_in_online_accession_verify(
                {"urls": [], "valid_accessions": []},
                {},
                journal_precheck={
                    "citations": {
                        "doi_files": {
                            "10.1016/j.cell.2024": ["Wrap.pdf"],
                            "10.1038/s41586": ["Wrap.pdf"],
                            "10.9999/does-not-exist": ["Wrap.pdf"],
                        },
                        "possibly_truncated_dois": wrap_jp["citations"]["possibly_truncated_dois"],
                        "pmid_files": {},
                    }
                },
            )
        w_by_id = {c["id"]: c for c in ov_w["checked"]}
        self.assertEqual(w_by_id["10.1016/j.cell.2024"]["status"], "possibly_truncated")
        self.assertEqual(w_by_id["10.1038/s41586"]["status"], "possibly_truncated")
        self.assertEqual(w_by_id["10.9999/does-not-exist"]["status"], "not_found")
        self.assertEqual(ov_w["not_found_count"], 1, f"Only real nonexistent DOI may count in not_found_count: {ov_w}")

        # Writing hygiene catches TODO (NOT `stable?` or lowercase `todo`), 'data not shown', and bare 'representative blot'
        hyg = jp["writing_hygiene"]
        self.assertEqual(hyg["unresolved_placeholders_total"], 1, hyg["unresolved_placeholders"])
        self.assertGreaterEqual(hyg["data_not_shown_total"], 1)
        self.assertGreaterEqual(hyg["representative_without_n_total"], 1)

        # 3. Recorded Crossref / DataCite / PubMed payloads:
        # - Retracted paper `10.1038/nature12968` carries `updated-by: [{type: retraction}]` -> MUST be retracted=True!
        # - Retraction NOTICE `10.1038/nature13598` carries `update-to: [{type: retraction}]` -> MUST NOT be flagged retracted!
        # - DataCite Zenodo DOI `10.5281/zenodo.3509134` returns 404 on Crossref + RA=DataCite on doiRA -> MUST NOT be not_found!
        def _fake_urlopen(req, timeout=5):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            assert u.isascii(), f"Non-ASCII URL leaked outbound: {u}"
            if "api.crossref.org/works/" in u:
                if "nature12968" in u:
                    return _FakeResp({"message": {"type": "journal-article", "updated-by": [{"type": "retraction", "DOI": "10.1038/nature13598"}]}})
                if "nature13598" in u:
                    return _FakeResp({"message": {"type": "journal-article", "update-to": [{"type": "retraction", "DOI": "10.1038/nature12968"}]}})
                if "zenodo" in u:
                    raise _uerr.HTTPError(u, 404, "Not Found", {}, None)
                return _FakeResp({"message": {"type": "journal-article"}})
            if "doi.org/doiRA/" in u:
                if "zenodo" in u:
                    return _FakeResp([{"DOI": "10.5281/zenodo.3509134", "RA": "DataCite"}])
                return _FakeResp([{"DOI": "x", "status": "DOI does not exist"}])
            if "db=pubmed" in u:
                return _FakeResp({"result": {"38123456": {"uid": "38123456", "pubtype": ["Journal Article", "Retracted Publication"]}}})
            if "db=gds" in u:
                return _FakeResp({"esearchresult": {"count": "1"}})
            return _FakeResp({"protocolSection": {}})

        with _mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            ov = pa._run_opt_in_online_accession_verify(scan["documents"], scan["tabular"], journal_precheck=jp)
        self.assertTrue(ov["enabled"])
        self.assertEqual(ov["retracted_count"], 2, ov)
        self.assertEqual(ov["not_found_count"], 0, f"DataCite Zenodo DOI must NOT inflate not_found_count: {ov}")
        by_id = {c["id"]: c for c in ov["checked"]}
        self.assertTrue(by_id["10.1038/nature12968"]["retracted"])
        self.assertFalse(by_id["10.1038/nature13598"]["retracted"], "Retraction NOTICE must not be flagged as a retracted paper!")
        self.assertEqual(by_id["10.5281/zenodo.3509134"]["status"], "non_crossref_ra")
        self.assertEqual(by_id["10.5281/zenodo.3509134"]["ra"], "DataCite")
        self.assertTrue(by_id["38123456"]["retracted"])

        # Round-2 doiRA timeout test: Crossref 404 + doiRA timeout MUST go to `errors`, NEVER `not_found`!
        def _fake_urlopen_ra_timeout(req, timeout=5):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.crossref.org/works/" in u:
                raise _uerr.HTTPError(u, 404, "Not Found", {}, None)
            if "doi.org/doiRA/" in u:
                raise TimeoutError("doiRA timed out")
            return _FakeResp({"result": {}})

        with _mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen_ra_timeout):
            ov_to = pa._run_opt_in_online_accession_verify(
                {"urls": [], "valid_accessions": []},
                {},
                journal_precheck={"citations": {"doi_files": {"10.5281/zenodo.3509134": ["M.docx"]}, "pmid_files": {}}},
            )
        self.assertEqual(ov_to["not_found_count"], 0, f"doiRA timeout must NOT count as not_found: {ov_to}")
        self.assertTrue(any("doiRA lookup failed" in e for e in ov_to["errors"]), ov_to)

        # Round-2 HTML completeness check with ov.enabled=True (retracted + not_found + non_crossref + truncated + errors!)
        ov_html_path = self.base / "pr53_ov_html.html"
        pa._build_visual_html_report(
            ov_html_path,
            title="OV Panel Test",
            decision_code="FIX",
            decision_banner="Fix",
            summary_text="Summary",
            run_id="ov-test",
            release_tag="r1",
            generated_at_utc="2026-12-28T00:00:00Z",
            is_partial=False,
            manifest={"files": []},
            bundle={
                "counts": {},
                "integrity": {"ok": True, "checked_files": 1},
                "findings": [],
                "journal_precheck": jp,
                "online_verification": {
                    "enabled": True,
                    "checked_count": 3,
                    "not_found_count": 1,
                    "retracted_count": 1,
                    "total_doi": 15,
                    "truncated": True,
                    "truncation_reason": "DOI 共 15 个仅核验前 10 个",
                    "checked": [
                        {"kind": "DOI", "id": "10.1038/nature12968", "exists": True, "retracted": True, "status": "retracted"},
                        {"kind": "DOI", "id": "10.9999/fake-doi", "exists": False, "retracted": False, "status": "not_found"},
                        {"kind": "DOI", "id": "10.5281/zenodo.3509134", "exists": True, "retracted": False, "status": "non_crossref_ra", "ra": "DataCite"},
                    ],
                    "errors": ["DOI 10.1000/rate-limit: HTTP 429"],
                },
            },
            backbone={"source": "deterministic", "core_thesis": "Test", "key_architecture": [], "key_chains": [], "sections": []},
            gallery_items=[],
            finding_to_gallery={},
            gallery_notes=[],
        )
        ov_html_txt = ov_html_path.read_text(encoding="utf-8")
        ov_data = json.loads(_re.search(r'<script id="audit-report-data" type="application/json">(.*?)</script>', ov_html_txt, _re.S).group(1))
        self.assertTrue(ov_data["online_verification"]["enabled"])
        self.assertEqual(ov_data["online_verification"]["retracted_count"], 1)
        self.assertEqual(ov_data["online_verification"]["not_found_count"], 1)
        self.assertTrue(ov_data["online_verification"]["truncated"])
        self.assertEqual(len(ov_data["online_verification"]["errors"]), 1)
        for js_lbl in ("在线核验汇总", "【撤稿警报】", "[在线未检出]", "[非 Crossref DOI]", "[在线核验上限截断]", "[在线核验请求失败]"):
            self.assertIn(js_lbl, ov_html_txt)

        # 4. Export official report + HTML + verify BagIt + CSP + DOM IDs + journal_precheck embedding
        f_json = self.base / "pr53_findings.json"
        f_json.write_text(json.dumps({
            "run_id": "pr53-e2e-1",
            "manifest_fingerprint": pf["manifest_fingerprint"],
            "manifest_revision": 0,
            "title": "PR53 Multimodal Pre-Submission Audit",
            "audit_completed": True,
            "overall_conclusion": "Found citation gap & draft TODO placeholder.",
            "findings": [{
                "id": "A-01",
                "severity": "中",
                "verdict": "确认不一致",
                "verification_status": "verified",
                "category": "引文编号",
                "location": "Manuscript.docx / Supplement.pdf 第1页",
                "original_value": "[6]",
                "description": "Orphan citation [6] missing from References",
                "evidence": "References contain [1, 2, 4]",
                "suggestion": "Renumber references sequentially",
            }],
            "coverage": [
                {"item": "Manuscript.docx", "source_files": "Manuscript.docx", "status": "已核查，发现明确错误或不一致", "note": "ok"},
                {"item": "Source_Data.xlsx", "source_files": "Source_Data.xlsx", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "Raw_WB_16bit.tif", "source_files": "Raw_WB_16bit.tif", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "analysis.R", "source_files": "analysis.R", "status": "已核查，未发现明确错误", "note": "ok"},
                {"item": "Supplement.pdf", "source_files": "Supplement.pdf", "status": "已核查，未发现明确错误", "note": "ok"},
            ],
            "passed_controls": ["Source_Data.xlsx intact", "Raw_WB_16bit.tif preview normalized"],
            "limitations": [],
        }, ensure_ascii=False), encoding="utf-8")

        exp = json.loads(self._run_tool("export-report", "--findings", str(f_json), "--manifest", pf["manifest_path"], "--out-dir", pf["out_dir"], "--clean").stdout)
        self.assertTrue(exp["ok"] and exp["published"])
        html_txt = Path(exp["html_path"]).read_text(encoding="utf-8")
        js_body = _re.search(r"<script>(.*?)</script>", html_txt, _re.S).group(1)
        dig = _b64.b64encode(_hl.sha256(js_body.encode("utf-8")).digest()).decode("ascii")
        self.assertIn(f"script-src 'sha256-{dig}'", html_txt)
        data = json.loads(_re.search(r'<script id="audit-report-data" type="application/json">(.*?)</script>', html_txt, _re.S).group(1))
        self.assertEqual(len(data["journal_precheck"]["reporting_summary"]), 7)
        self.assertTrue(any("Raw_WB_16bit.tif" in g["file"] and g["data_uri"].startswith("data:image/") for g in data["gallery"]))
        self.assertEqual(self._run_tool("verify-bag", "--release-dir", exp["release_dir"], "--root", str(pkg)).returncode, 0)
        self.assertEqual(self._run_tool("unlock", "--run-id", "pr53-e2e-1", "--manifest", pf["manifest_path"], "--lock-token", pf["lock_token"]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
