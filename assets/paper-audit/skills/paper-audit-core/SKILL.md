---
name: paper-audit-core
description: Core methodology and evidence discipline for local paper data solidification and internal consistency auditing (/audit). Enforces four-tier verdicts, exact cell/line locators, Python/R recomputation, zero fabrication, and clean Word/CSV export.
---

# Paper Data Solidification & Internal Consistency Audit (Core)

Use this skill whenever auditing local manuscript bundles (main text, figures, supplementary materials, Source Data, raw instrument exports, or analysis code), or when invoked via `/audit`.

## Non-Negotiable Principles

1. **Zero mutation of original assets**: Never modify, rename, overwrite, or delete any file in the user's original paper directory. Write all derived artifacts strictly under this run's output directory (`<out_dir>`) or run-scoped temporary directory (`<run_dir>/tmp`).
2. **Code-first recomputation**: Always compute means, SD/SEM, ratios, percentages, t-tests, ANOVA, and FDR adjustments with the managed Python toolkit (`~/.sisu/tools/paper_audit/paper_audit.py` / its venv) or R. Never rely on LLM mental arithmetic.
3. **Exact traceability**: Every reported finding must cite:
   - File name (relative path)
   - Page / Figure / Panel / Table / Excel Sheet + A1 cell range or code line numbers
   - Original value or quoted text
   - Recomputed value and formula/method used
4. **Four-tier verdict taxonomy (strict)**:
   - `确认错误`: Independently proven calculation error, mathematical impossibility (e.g., `FDR < raw P`, subset > parent population), or direct logical contradiction.
   - `确认不一致`: Verifiable conflict between two or more materials where the authoritative source cannot yet be determined.
   - `需原始数据核实`: Concrete, locatable anomaly or correspondence that requires underlying raw files (e.g., raw FCS, uncropped blots, full cohort table) to adjudicate.
   - `无法核实`: Cannot be reliably audited due to missing files, compressed OLE objects (e.g., Prism OLE in PPTX), low-resolution bitmaps, or inaccessible external servers. Always state honestly; never pretend to have audited it.
5. **Low false-positive discipline**:
   - Never infer fabrication or misconduct without raw data.
   - Distinguish legitimate shared controls, intentional re-displays, rounding/display precision, and unit scaling before escalating.
   - Always include **positive controls** (verified-clean panels/sheets) and a **figure-by-figure coverage matrix** so the PI can distinguish localized slips from systemic defects.
6. **Clean final deliverable**:
   - When the user provides explanations, updated Methods formulas, or newer versions (V7 → V8 → V9) for re-checking, retract disproven items cleanly and export a **clean standalone report** (`--clean`, no diff clutter against previous drafts) in `.docx` + `.csv` + `solidification_bundle.json`.
