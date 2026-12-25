---
name: audit-wetlab
description: Wet-lab biomedical data audit rules for /audit — covers keyed 3-tier raw-to-source lineage, Western blots, flow cytometry gating with denominator preconditions, tumor volume endpoints, qPCR, and cytotoxicity formulas.
---

# Wet-Lab Paper Data Solidification Rules

Apply this skill when the local paper directory contains FlowJo exports, plate-reader sheets, processed intermediate tables, Source Data spreadsheets, or unprocessed Western blot PDFs.

## Checklist & Preconditions

1. **Three-tier lineage (`原始导出 → 处理表 → Source Data`)**:
   - Inspect `lineage_report.json` first. Distinguish `alignment_mode`:
     - `keyed_sample_metric_1to1`: sample ID + metric header aligned 1-to-1; mismatches and sample swaps are directly verifiable.
     - `duplicate_key_fallback_multiset`: duplicate sample IDs detected within or across sheets (`duplicate_keys` listed); row-level alignment is ambiguous and has been downgraded to 1-to-1 candidate multiset comparison — inspect the duplicate rows manually before claiming a swap or match.
     - `unkeyed_multiset_candidate_only`: missing unique sample IDs/headers; treat as candidate clues only — **never** declare sample-level identity solely from unkeyed multiset matches.
   - Watch for **factor-of-100 percentage slips** (e.g., `0.21963` vs `21.963%`), **column/header shifts**, and **swapped replicate/sample rows** (e.g., mouse #3 vs #5).
   - Always check whether derived columns are **hardcoded (0 formulas)**; if hardcoded, recompute every derived column from raw columns.
2. **Assay-specific formulas (confirm against manuscript Methods BEFORE flagging errors)**:
   - **Cytotoxicity / specific lysis**: Confirm how `maximum` and `spontaneous` controls are defined per peptide/concentration row (e.g., `% specific lysis = 100 × (maximum − test) / maximum` using that row's own Target-only mean) before declaring any mismatch.
   - **qPCR**: Verify $\Delta C_t$, $\Delta\Delta C_t$, and $2^{-\Delta\Delta C_t}$ anchor group (= 1.0), inverted exponent sign ($2^{+\Delta\Delta C_t}$ vs $2^{-\Delta\Delta C_t}$), and housekeeping gene consistency (check `qpcr_ddct_errors` in `scan_summary.json`).
   - **Ratio panels (e.g., Target/Actin, Bcl-XL/Bim, TMRE/MTG)**: Verify numerator/denominator replicate pairing (watch for crossed pairing replicate 1 ÷ replicate 6), control normalization, and `wb_ratio_errors` / `sd_sem_errors` / `percent_closure_errors` / `survival_domain_errors` in `scan_summary.json`.
3. **Flow cytometry (strict denominator preconditions)**:
   - **Parent vs child gate constraint**: ONLY flag `child% > parent%` as `确认错误` when both percentages are verified to share the **exact same denominator** (e.g., both `% of CD8+ T cells`). A sub-gate expressed as `% of parent` can legitimately exceed the parent's `% of total` — if denominators are ambiguous, classify as `需原始数据核实`.
   - Mutually exclusive subset sums near 100% apply ONLY when gating definitions confirm mutual exclusivity and shared parent gate.
   - Back-calculate total cell counts from `% subset` and `absolute subset count` only when row-level mouse/sample pairing is confirmed.
4. **Animal & survival experiments**:
   - Check Methods euthanasia thresholds (e.g., tumor volume ≤ 1,500 mm³ or 2,000 mm³) against every recorded measurement.
   - Check survival tables: event indicators should be valid `0/1`, no resurrection (`1` followed by `0`), and death count must not exceed `n`.
5. **Unprocessed Western blots**:
   - Verify every blot panel in Main/Extended figures maps to an uncropped raw blot image with molecular weight markers and matching loading control (Actin/GAPDH/Tubulin) clearly labeled. Flag missing blots or unlabeled panels explicitly.
