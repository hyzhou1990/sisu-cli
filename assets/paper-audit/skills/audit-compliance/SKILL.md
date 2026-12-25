---
name: audit-compliance
description: Research data compliance, reporting-guideline, and pre-submission cross-check rules for /audit — covers Reporting Summary consistency, privacy/ethics identifiers, and CONSORT/STROBE/ARRIVE/STARD checklists.
---

# Research Data Compliance & Pre-Submission Cross-Check Rules

Apply this skill when the bundle includes a Reporting Summary, clinical/cohort tables, or the user asks for compliance/pre-submission checks.

## Checklist

1. **Cross-document declaration consistency**:
   - Reconcile sample sizes (`n`), cohort denominators, animal age/sex/strain, software versions (e.g., Prism v8.0 vs v8.0.1), exclusion criteria ("no data excluded" vs threshold exclusions), and statistical test descriptions across Abstract, Main Text, Methods, Figure Legends, Supplementary Information, and Reporting Summary.
   - Check antibody tables for duplicate RRIDs, host-species contradictions, and spelling errors; verify deterministic hits in `scan_summary.json` (`accession_format_errors` for GEO/NCT/SRA/RRID, `primer_iupac_errors` for non-IUPAC nucleotide bases, and `cell_line_watchlist_hits` for ICLAC misidentified / non-verifiable cell lines such as `BGC-803`, `SMMC-7721`, `BEL-7402`).
2. **Privacy, ethics & regulatory red flags (for human/clinical datasets)**:
   - Flag direct identifiers (names, phone numbers, national IDs, medical record numbers) and high-risk quasi-identifier combinations in local tables before public deposition.
   - Verify ethics approval / informed consent statements and Data Availability Statements match the actual data scope.
3. **Reporting standards & typesetting**:
   - Note missing items against applicable checklists (ARRIVE for animal studies, STARD for diagnostic biomarkers, STROBE for observational cohorts, CONSORT for trials).
   - Flag PDF typesetting defects (e.g., dropped `fi`/`fl` ligatures such as "in ammatory", "di erences") separately as low-severity production notes.
