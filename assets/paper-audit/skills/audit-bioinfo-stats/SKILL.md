---
name: audit-bioinfo-stats
description: Bioinformatics, statistical genetics (MR/SMR/HEIDI), and analysis-code reproducibility audit rules for /audit — covers FDR preconditions, Methods-to-code coverage, R/Python static defects, and repository accessibility.
---

# Bioinformatics, Statistics & Code Reproducibility Rules

Apply this skill when the local paper bundle contains `.R`, `.py`, `.ipynb`, `.sh` analysis scripts, supplementary statistical tables (MR/GWAS/Cox/RNA-seq), or Data/Code Availability URLs.

## Checklist & Preconditions

1. **Statistical invariants (verify by code + verify preconditions first)**:
   - **BH-FDR monotonicity (`FDR >= raw P`)**: Confirm first that the P column and FDR/q-value column belong to the **same test family / analysis group** (never compare Group A's P against Group B's FDR) and check display rounding precision before marking `确认错误`. If grouping is ambiguous, classify as `需原始数据核实`.
   - **Pre-filtering before FDR**: Check whether `p.adjust(..., method="BH")` was called *after* filtering `P < 0.05` or inside each protein separately (observable when `FDR / min_P == reported_row_count`).
   - **Word tables, GRIM/GRIMMER/SPRITE & log-rank cross-check**: Inspect `scan_summary.json` hits from both paragraphs and Word tables (`statcheck_inconsistencies`, `grim_inconsistencies`, `grimmer_inconsistencies`, `sprite_inconsistencies`, `logrank_p_mismatches`, `sd_sem_errors`) — verify scale integer bounds, SD vs SEM definition, and one- vs two-tailed test context before marking `确认错误`.
   - **Model vs Methods alignment**: Verify whether the script uses the exact estimator stated in Methods (e.g., `lm()` vs logistic `glm()`, paired vs unpaired test, one- vs two-tailed, single-sample train/evaluate leakage, extreme VIF collinearity).
   - **MR / SMR / HEIDI**: Verify whether highlighted causal genes/loci satisfy the manuscript's stated `p_SMR` and `p_HEIDI > 0.05` cutoffs and match exact chromosome/Ensembl/HGNC gene symbols (watch for alias swaps like `TXNRD1` vs `TXNRD3`).
2. **Code executability & logic bugs**:
   - Run static syntax/global checks (e.g., `parse()` + `codetools::findGlobals` in R, `compile()`/`ast` in Python) to catch undefined objects left behind after deleting sections (e.g., missing `ensembl`).
   - Inspect for **silent variable overwrites** before plotting (e.g., `trans <- cis` overwriting reverse-direction data) and **fragile positional column indexing** (e.g., `15:28` after dropping columns).
   - Check ID matching formats (e.g., bare gene symbol vs `GENE_UNIPROT_ID`) that can silently yield empty joins without throwing errors.
3. **Methods-to-code coverage & external links**:
   - Build a Methods-to-code coverage matrix across all analysis steps claimed in the manuscript; distinguish online platforms (e.g., SMR/HEIDI web tools) from missing local code.
   - Verify Data/Code Availability URLs for malformed syntax (spaces, trailing `.git`), 404s, or login-gated internal servers (e.g., private JupyterHub returning 302 `/hub/login`).
4. **Author-rebuttal discipline**:
   - When the author clarifies that intermediate `test_file/` tables should be ignored or that a figure plots one MR method per protein, re-verify under the stated rule, check live SHA-256 hashes from `recheck_context.json` to confirm whether files actually changed, retract disproven findings cleanly, and output a standalone final report without diff clutter.
