# sisu

Official publish channel for the SiSu CLI npm package.

One login. Cloud quota. Local runtime. Auth lives in `~/.sisu`, shared with SiSu Desktop. SiSu cloud is device login, the runtime catalog (`GET /api/runtime/v1/models`), and billed completions (`POST /api/runtime/v1/chat/completions`). Workspace tools stay on the machine. Sessions are local under `~/.sisu/sessions`.

## Install

macOS / Linux / WSL:

```bash
curl -fsSL https://www.sisu.chat/install.sh | bash && export PATH="$HOME/.sisu/bin:$PATH"
sisu login
sisu
```

Windows PowerShell:

```powershell
irm https://www.sisu.chat/install.ps1 | iex
sisu login
sisu
```

Windows CMD:

```bat
curl -fsSL https://www.sisu.chat/install.cmd -o install.cmd && install.cmd && del install.cmd
```

The installer does **not** apt/brew/winget a system Node. If `node` ≥ 20 is already on PATH, it uses that. Otherwise it unpacks official Node 22 into `~/.sisu/node` (user-local, no sudo) and `npm install -g --prefix ~/.sisu @stevezhou/sisu`. Unix gets `~/.sisu/bin` plus a `~/.local/bin/sisu` link; Windows adds `~/.sisu` to the user PATH.

Already have Node 20+ and prefer npm:

```bash
npm install -g @stevezhou/sisu
```

Postinstall also puts `sisu` on a PATH users actually have: `~/.local/bin` on Unix, `%LOCALAPPDATA%\sisu\bin` on Windows (wrappers that call npm's `sisu.cmd`, plus a Git Bash `sisu`). If this shell still cannot see the command, it prints `export PATH=...` (Unix) or `set PATH=` / `$env:Path` (Windows). `npm install -g` installs a small JS host plus one optional platform package (`@stevezhou/sisu-pager-win32-x64` and friends) from the **npm registry** (or your configured mirror). Postinstall copies that pager into `~/.sisu/bin`. 64-bit Windows always uses the `win32-x64` pager even if Node itself is 32-bit. There is no GitHub download on the user path, and no half-finished Node shell when the pager is missing — `sisu` exits and tells you to `sisu update`. GitHub Release `.br` files remain CI artifacts used only to publish the platform packages.

`npx sisu` works without a global install.

`sisu update` upgrades the CLI to the latest npm release (same prefix as this install) and lets postinstall fetch that version's pager. If you are already on latest, it force-reinstalls the pager. It is not a grok-style background auto-updater.

## Login

```bash
sisu login
sisu login --code <grant>
sisu login --email you@example.com --password '…'
sisu login --token <jwt>
sisu status
```

Default API is `https://www.sisu.chat`. Override with `--api` or `SISU_API_BASE`.

## Commands

```
sisu                 interactive TUI (stamped SiSu pager)
sisu update          reinstall the stamped pager for this CLI version
sisu models          list GET /api/runtime/v1/models (SiSu-Lite / Pro / Ultra)
sisu open <dir> --project <id>
sisu exec "<prompt>"
sisu -p "<prompt>"
sisu history
sisu logout
```

## Paper Audit (`/audit`)

Inside the interactive SiSu TUI, run `/audit` to perform local, read-only paper data solidification and internal consistency verification across manuscripts (`.docx`/`.pdf`), Source Data (`.xlsx`/`.csv`), raw instrument exports, unprocessed Western blot PDFs, and analysis scripts (`.R`/`.py`/`.ipynb`):

```
/audit /path/to/paper_folder
/audit --review /path/to/paper_folder
/audit --recheck /path/to/paper_folder "Fig 2b uses one-tailed t-test"
/audit --help
```

- **Read-only protection**: Creates a per-directory lock, OS read-only mirror (`chmod a-w`), SHA-256 baseline manifest, and post-staging integrity verification before publishing. Original manuscript and data files are never modified.
- **Deterministic SOTA checks**: StatCheck (`t`/`F`/`χ²`/`r` across paragraphs & Word tables), GRIM/GRIMMER/SPRITE, survival domain + Mantel-Cox log-rank cross-check, flow cytometry `%` closure, qPCR `2^-ΔΔCt`, WB densitometry ratios, SD/SEM swaps, offline GEO/NCT/RRID/primer IUPAC/ICLAC cell-line watchlist, and intra-package high-pass residual WB image reuse pre-screening (`--image-screen on|off`, strictly labeled `需原始数据核实`). Optional `--online-verify` (OFF by default) checks public GEO/NCT accession existence only.
- **Deliverables & Solidification Archive**: Outputs an A4 Word report (`论文数据固化核查报告.docx`, with embedded evidence crops), Excel author-tracking workbook (`核查追踪表.xlsx` with dropdown status & guidance sheet), CSV checklist, portable relative-path `solidification_bundle.json`, W3C **RO-Crate 1.2** (`ro-crate-metadata.json`), and **RFC 8493 BagIt** manifests (`manifest-sha256.txt` / `tagmanifest-sha256.txt`, verifiable cross-machine via `paper_audit.py verify-bag`) under `<paper_folder>/_audit_output/`.
- **Interactive & recheck loop**: Fill author responses in `核查追踪表.xlsx` and re-run `/audit --recheck <dir>` to diff modified files and re-verify fixes.

## Publish

1. Add repository secret `NPM_TOKEN` (npm automation token with publish rights to `sisu`).
2. Tag a release and push:

```bash
git tag v0.1.0
git push origin v0.1.0
```

The `Publish` workflow runs tests, packs, and `npm publish --access public`.
