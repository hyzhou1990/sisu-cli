let meta = #{
    name: "audit",
    description: "One-click local paper data solidification & internal consistency audit across manuscript, Source Data, raw exports, WB PDFs, and code. Usage: /audit [--review] <paper-dir-or-file> [notes]",
    when_to_use: "Audit local paper data integrity, source data consistency, raw-to-source lineage, or code reproducibility. /audit <dir-or-files>, /audit --review <dir>, /audit --recheck <dir>, 论文数据固化, 本地审核, 核查论文数据.",
    phases: [
        #{ title: "Inventory", detail: "Preflight env, run-scoped lock & SHA-256 manifest, deterministic scan, lineage, figures, and recheck diff" },
        #{ title: "Parallel Audit", detail: "Run isolated execute-only audit lanes in parallel with bound domain Skills" },
        #{ title: "Cross-Verify", detail: "Adversarially re-verify every candidate finding, drop false positives, and run optional author rebuttal" },
        #{ title: "Export", detail: "Transactional staging, integrity gate, atomic publish (.html/.docx/.xlsx/.csv/bundle), and run-owned unlock" },
    ],
};

fn trimmed(s) {
    if type_of(s) == "string" {
        s.trim();
        s
    } else {
        ""
    }
}

fn extract_agent_error(res) {
    if res == () { return "子代理未返回任何响应"; }
    let raw = "";
    if type_of(res.output) == "map" && type_of(res.output.error) == "string" && trimmed(res.output.error) != "" {
        raw = res.output.error;
    } else if type_of(res.error) == "string" && trimmed(res.error) != "" {
        raw = res.error;
    } else if type_of(res.output) == "string" && res.output != "" {
        raw = res.output;
    } else if res.output != () {
        raw = json_encode(res.output);
    }
    raw = trimmed(raw);
    if raw.len() > 900 {
        raw = raw.sub_string(0, 900) + "…";
    }
    raw
}

fn format_failure_report(stage_label, res, fallback_hints) {
    let err_txt = extract_agent_error(res);
    let diag = "";
    // Check lock errors FIRST before HTTP 503 matching (a run_id timestamp like T150312Z contains "503"!)
    if err_txt.contains("已被审计任务") || err_txt.contains("unlock --run-id") || err_txt.contains("目录锁定") || err_txt.contains("lock_token") {
        diag = "\n\n**原因诊断：目标目录存在未释放的审计锁。** 请按下方报错中的 `unlock` 命令释放后重试。";
    } else if err_txt.contains("HTTP 503") || err_txt.contains("status 503") || err_txt.contains("503 Service") || err_txt.contains("预填充超时") || err_txt.contains("Service Unavailable") {
        diag = "\n\n**原因诊断：当前模型触发长上下文预填充超时或 HTTP 503 服务不可用。**\n"
            + "- 推荐先执行 `/model` 切换云端模型（如 `sisu-pro` / `grok`）后重新运行 `/audit`；\n"
            + "- 若继续使用本地模型，请先执行 `/compact` 压缩会话上下文后再重试。";
    } else {
        diag = "\n\n" + fallback_hints;
    }
    let detail_block = if err_txt != "" { "\n\n底层报错详情：\n```text\n" + err_txt + "\n```" } else { "" };
    stage_label + "未能完成。" + diag + detail_block
}

let usage_help = "请提供待审核的本地论文目录或文件路径。\n\n"
    + "常用示例：\n"
    + "1. 标准一键审核：`/audit /Users/you/Desktop/paper_folder`\n"
    + "2. 交互复核模式（先出草稿清单，回填修改后重核出终稿）：`/audit --review /Users/you/Desktop/paper_folder`\n"
    + "3. 附口径说明或复查修改稿：`/audit --recheck /Users/you/Desktop/paper_folder 图2b采用单尾t检验`\n"
    + "4. 可选参数：`--max-pages N`（默认 0 不限页数分批渲染）、`--image-screen on|off`（默认 on 开启包内图像复用预筛）、`--image-budget-secs N`（图像预筛耗时上限秒数，默认 45）、`--online-verify`（默认关闭；开启后仅向 NCBI/ClinicalTrials 查询公开登录号存在性）、`--help`\n";

fn is_ascii_digits(s) {
    if type_of(s) != "string" || s == "" { return false; }
    for ch in s.chars() {
        if ch < '0' || ch > '9' { return false; }
    }
    true
}

fn split_shell_words(s) {
    // Quote-aware tokenizer preserving single/double-quoted paths & notes (fixes P2 #11)
    let words = [];
    let cur = "";
    let in_sq = false;
    let in_dq = false;
    let esc = false;
    for ch in s.chars() {
        if esc {
            cur += ch;
            esc = false;
            continue;
        }
        if ch == '\\' && !in_sq {
            cur += ch;
            esc = true;
            continue;
        }
        if ch == '\'' && !in_dq {
            in_sq = !in_sq;
            cur += ch;
            continue;
        }
        if ch == '"' && !in_sq {
            in_dq = !in_dq;
            cur += ch;
            continue;
        }
        if !in_sq && !in_dq && (ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r') {
            if cur != "" {
                words.push(cur);
                cur = "";
            }
        } else {
            cur += ch;
        }
    }
    if cur != "" {
        words.push(cur);
    }
    words
}

fn parse_audit_flags(s) {
    let tokens = split_shell_words(s);
    let remaining = [];
    let interactive = false;
    let recheck = false;
    let show_help = false;
    let max_pages = "";
    let image_screen = "";
    let image_budget_secs = "";
    let online_verify = false;
    let parse_error = "";
    let parsing_flags = true;
    let i = 0;
    while i < tokens.len() {
        let t = trimmed(tokens[i]);
        i += 1;
        if t == "" { continue; }
        if parsing_flags {
            if t == "--" {
                parsing_flags = false;
                continue;
            }
            if t == "--help" || t == "-h" || t == "help" {
                show_help = true;
                continue;
            }
            if t == "--review" || t == "--interactive" {
                interactive = true;
                continue;
            }
            if t == "--recheck" {
                recheck = true;
                continue;
            }
            if t == "--online-verify" {
                online_verify = true;
                continue;
            }
            if t == "--image-screen" {
                if i >= tokens.len() {
                    parse_error = "参数 `--image-screen` 缺少取值（仅允许 `on` 或 `off`）。";
                    break;
                }
                let val = trimmed(tokens[i]);
                i += 1;
                if val != "on" && val != "off" {
                    parse_error = "参数 `--image-screen` 的值无效：`" + val + "`（仅允许 `on` 或 `off`）。";
                    break;
                }
                image_screen = val;
                continue;
            }
            if t.starts_with("--image-screen=") {
                let val = t.sub_string(15);
                if val != "on" && val != "off" {
                    parse_error = "参数 `--image-screen` 的值无效：`" + val + "`（仅允许 `on` 或 `off`）。";
                    break;
                }
                image_screen = val;
                continue;
            }
            if t == "--image-budget-secs" {
                if i >= tokens.len() {
                    parse_error = "参数 `--image-budget-secs` 缺少非负整数秒数。";
                    break;
                }
                let val = trimmed(tokens[i]);
                i += 1;
                if !is_ascii_digits(val) {
                    parse_error = "参数 `--image-budget-secs` 的值无效：`" + val + "`（必须是 0 或正整数）。";
                    break;
                }
                image_budget_secs = val;
                continue;
            }
            if t.starts_with("--image-budget-secs=") {
                let val = t.sub_string(20);
                if !is_ascii_digits(val) {
                    parse_error = "参数 `--image-budget-secs` 的值无效：`" + val + "`（必须是 0 或正整数）。";
                    break;
                }
                image_budget_secs = val;
                continue;
            }
            if t == "--max-pages" {
                if i >= tokens.len() {
                    parse_error = "参数 `--max-pages` 缺少非负整数值（示例：`--max-pages 0` 或 `--max-pages 60`）。";
                    break;
                }
                let val = trimmed(tokens[i]);
                i += 1;
                if !is_ascii_digits(val) {
                    parse_error = "参数 `--max-pages` 的值无效：`" + val + "`（必须是 0 或正整数）。";
                    break;
                }
                if max_pages != "" && max_pages != val {
                    parse_error = "参数 `--max-pages` 存在冲突的重复取值：`" + max_pages + "` 与 `" + val + "`。";
                    break;
                }
                max_pages = val;
                continue;
            }
            if t.starts_with("--max-pages=") {
                let val = t.sub_string(12);
                if !is_ascii_digits(val) {
                    parse_error = "参数 `--max-pages` 的值无效：`" + val + "`（必须是 0 或正整数）。";
                    break;
                }
                if max_pages != "" && max_pages != val {
                    parse_error = "参数 `--max-pages` 存在冲突的重复取值：`" + max_pages + "` 与 `" + val + "`。";
                    break;
                }
                max_pages = val;
                continue;
            }
            // First non-flag token starts the target path / notes; do NOT treat flags inside notes as CLI flags!
            parsing_flags = false;
        }
        remaining.push(t);
    }
    let clean_target = "";
    for r in remaining {
        if clean_target != "" { clean_target += " "; }
        clean_target += r;
    }
    #{
        interactive: interactive,
        recheck: recheck,
        show_help: show_help,
        max_pages: max_pages,
        image_screen: image_screen,
        image_budget_secs: image_budget_secs,
        online_verify: online_verify,
        parse_error: parse_error,
        clean_target: clean_target,
    }
}

if args == () {
    complete(#{
        status: "usage",
        report: usage_help,
    });
}

let raw_input = "";
if args.query != () {
    raw_input = trimmed(args.query);
} else if args.objective != () {
    raw_input = trimmed(args.objective);
} else if args.path != () {
    raw_input = trimmed(args.path);
} else if args.target != () {
    raw_input = trimmed(args.target);
}

if raw_input == "" {
    complete(#{
        status: "usage",
        report: usage_help,
    });
}

let parsed_flags = parse_audit_flags(raw_input);
if parsed_flags.parse_error != "" {
    complete(#{
        status: "usage",
        report: "参数解析失败：" + parsed_flags.parse_error + "\n\n" + usage_help,
    });
}
if parsed_flags.show_help || parsed_flags.clean_target == "" {
    complete(#{
        status: "usage",
        report: usage_help,
    });
}

// Discoverable CLI flags: support `--review`, `--interactive`, OR `args.interactive == true`!
let interactive_rebuttal = parsed_flags.interactive;
if args.interactive != () && args.interactive == true {
    interactive_rebuttal = true;
}
let is_recheck_mode = parsed_flags.recheck;
let max_pages_arg = if parsed_flags.max_pages != "" { " --max-pages " + parsed_flags.max_pages } else { "" };
let image_screen_arg = if parsed_flags.image_screen != "" { " --image-screen " + parsed_flags.image_screen } else { "" };
let image_budget_arg = if parsed_flags.image_budget_secs != "" { " --image-budget-secs " + parsed_flags.image_budget_secs } else { "" };
let online_verify_arg = if parsed_flags.online_verify { " --online-verify" } else { "" };
let preflight_extra_args = max_pages_arg + image_screen_arg + image_budget_arg + online_verify_arg;

let tool_script = "${SISU_HOME:-${SISU_CLI_HOME:-$HOME/.sisu}}/tools/paper_audit/paper_audit.py";

// =========================================================================
// Phase 1: Preflight Env, Run-Scoped Lock, Manifest & Deterministic Scans
// =========================================================================
phase("Inventory");

let inventory_schema = #{
    "type": "object",
    "properties": #{
        "ok": #{ "type": "boolean" },
        "error": #{ "type": "string" },
        "run_id": #{ "type": "string" },
        "lock_token": #{ "type": "string" },
        "run_dir": #{ "type": "string" },
        "root_dir": #{ "type": "string" },
        "readonly_mirror_dir": #{ "type": "string" },
        "out_dir": #{ "type": "string" },
        "manifest_path": #{ "type": "string" },
        "scan_summary_path": #{ "type": "string" },
        "extracted_text_path": #{ "type": "string" },
        "lineage_report_path": #{ "type": "string" },
        "figures_index_path": #{ "type": "string" },
        "image_screening_path": #{ "type": "string" },
        "recheck_context_path": #{ "type": "string" },
        "recheck_warning": #{ "type": "string" },
        "python_bin": #{ "type": "string" },
        "paper_title": #{ "type": "string" },
        "user_notes": #{ "type": "string" },
        "file_count": #{ "type": "integer" },
        "coverage_incomplete": #{ "type": "boolean" },
        "active_lanes": #{
            "type": "array",
            "items": #{ "type": "string" },
        },
        "scan_highlights": #{ "type": "string" },
    },
    "required": [
        "run_id",
        "lock_token",
        "run_dir",
        "root_dir",
        "readonly_mirror_dir",
        "out_dir",
        "manifest_path",
        "scan_summary_path",
        "python_bin",
        "paper_title",
        "user_notes",
        "file_count",
        "coverage_incomplete",
        "active_lanes",
        "scan_highlights",
    ],
};

// NOTE: Host engine `xai-grok-tools` grants `ToolKind::Execute` ONLY under `capability_mode: "execute"` (no file-edit tools)!
let inv_prompt = "You are Phase 1 (Preflight, Inventory & Deterministic Scan) of the SiSu /audit workflow.\n"
    + (if is_recheck_mode { "MODE: RECHECK (`--recheck`). Prioritize checking `recheck_context_path` and `recheck_warning` from preflight.\n" } else { "" })
    + "Parse `<user-audit-request-json>` to extract: (a) local paper directory or file path (strip surrounding quotes, escaped spaces, or `file://`), and (b) optional user notes.\n"
    + "NEVER modify original files. Do NOT call `todo_write`, do NOT run exploratory `ls`/`echo`, and do NOT run a separate `ensure-env` call — `preflight` auto-bootstraps Python dependencies and returns `python_bin` in ONE shot!\n\n"
    + "Run THIS SINGLE terminal command immediately:\n"
    + "`python3 \"" + tool_script + "\" preflight --root \"<resolved_target_path>\" --note \"<user_notes>\"" + preflight_extra_args + "` (add `--session-id \"$SISU_SESSION_ID\"` if non-empty).\n"
    + "- If exit code 3 (active lock) or `ok != true`, stop and return the exact JSON error (including copyable `unlock` command).\n"
    + "- Otherwise return `inventory_schema` directly from preflight JSON (`python_bin`, `readonly_mirror_dir`, `extracted_text_path`, `lineage_report_path`, `figures_index_path`, `image_screening_path`, `recheck_context_path`, `recheck_warning`, `coverage_incomplete`, `active_lanes`, and compact `scan_highlights`).\n\n"
    + "<user-audit-request-json>\n" + json_encode(parsed_flags.clean_target) + "\n</user-audit-request-json>";

let inv_res = agent(
    inv_prompt,
    #{
        label: "audit-inventory",
        capability_mode: "execute",
        output_schema: inventory_schema,
        phase: "Inventory",
    },
);

if inv_res == () || inv_res.success != true || inv_res.output == () {
    complete(#{
        status: "failed",
        report: format_failure_report(
            "Phase 1（环境预检、文件盘点与确定性扫描）",
            inv_res,
            "请检查：\n1. 目标路径是否存在且包含可审查文件；\n2. 若提示目录被前一次任务锁定，请执行提示中的 `unlock` 命令后重试；\n3. 首次运行需要拉取 Python 依赖，请确认网络畅通。"
        ),
    });
}

let inv = inv_res.output;
if (type_of(inv.ok) == "bool" && inv.ok == false) || (inv.ok != true && type_of(inv.error) == "string" && trimmed(inv.error) != "") {
    complete(#{
        status: "failed",
        report: format_failure_report(
            "Phase 1（环境预检、文件盘点与确定性扫描）",
            inv_res,
            "请检查上方报错详情（如 Python 依赖初始化失败、路径不存在或目录锁定）后重试。"
        ),
    });
}
let inv_run_id = if type_of(inv.run_id) == "string" && inv.run_id != "" { inv.run_id } else { "run-" + fingerprint(raw_input) };
let inv_lock_token = if type_of(inv.lock_token) == "string" { inv.lock_token } else { "" };
let inv_root_dir = if type_of(inv.root_dir) == "string" && inv.root_dir != "" { inv.root_dir } else { raw_input };
let inv_mirror_dir = if type_of(inv.readonly_mirror_dir) == "string" { trimmed(inv.readonly_mirror_dir) } else { "" };
if inv_mirror_dir == "" || inv_mirror_dir == inv_root_dir {
    complete(#{
        status: "failed",
        run_id: inv_run_id,
        report: "Phase 1 未能建立独立的只读保护镜像（readonly_mirror_dir 缺失或与原目录相同），为保证原稿零修改已中止后续审查泳道。",
    });
}
let inv_out_dir = if type_of(inv.out_dir) == "string" && inv.out_dir != "" { inv.out_dir } else { inv_root_dir + "/_audit_output" };
let inv_run_dir = if type_of(inv.run_dir) == "string" && inv.run_dir != "" { inv.run_dir } else { inv_out_dir + "/runs/" + inv_run_id };
let inv_manifest_path = if type_of(inv.manifest_path) == "string" && inv.manifest_path != "" { inv.manifest_path } else { inv_run_dir + "/manifest.json" };
let inv_scan_path = if type_of(inv.scan_summary_path) == "string" && inv.scan_summary_path != "" { inv.scan_summary_path } else { inv_run_dir + "/scan_summary.json" };
let inv_extracted_text_path = if type_of(inv.extracted_text_path) == "string" { inv.extracted_text_path } else { "" };
let inv_lineage_path = if type_of(inv.lineage_report_path) == "string" { inv.lineage_report_path } else { "" };
let inv_figures_path = if type_of(inv.figures_index_path) == "string" { inv.figures_index_path } else { "" };
let inv_image_screen_path = if type_of(inv.image_screening_path) == "string" { inv.image_screening_path } else { "" };
let inv_recheck_path = if type_of(inv.recheck_context_path) == "string" { inv.recheck_context_path } else { "" };
let inv_recheck_warning = if type_of(inv.recheck_warning) == "string" { inv.recheck_warning } else { "" };
let inv_python_bin = if type_of(inv.python_bin) == "string" && inv.python_bin != "" { inv.python_bin } else { "python3" };
let inv_paper_title = if type_of(inv.paper_title) == "string" && inv.paper_title != "" { inv.paper_title } else { "论文数据固化与内部一致性审查报告" };
let inv_user_notes = if type_of(inv.user_notes) == "string" { inv.user_notes } else { "" };
let inv_file_count = if type_of(inv.file_count) == "i64" { inv.file_count } else { 0 };
let scan_incomplete = if type_of(inv.coverage_incomplete) == "bool" { inv.coverage_incomplete } else { false };
let active_lanes = ["lane_numeric_stats"];
if type_of(inv.active_lanes) == "array" && inv.active_lanes.len() > 0 {
    active_lanes = inv.active_lanes;
}
log("inventory complete: run=" + inv_run_id + " files=" + inv_file_count.to_string() + " lanes=" + json_encode(active_lanes) + " review=" + interactive_rebuttal.to_string());

// =========================================================================
// Phase 2: Dynamic Parallel Audit Lanes (Execute-Only Read-Only + Skills)
// =========================================================================
phase("Parallel Audit");

let finding_item_schema = #{
    "type": "object",
    "properties": #{
        "id": #{ "type": "string" },
        "severity": #{ "type": "string", "enum": ["高", "中", "低"] },
        "verdict": #{
            "type": "string",
            "enum": ["确认错误", "确认不一致", "需原始数据核实", "无法核实"],
        },
        "verification_status": #{
            "type": "string",
            "enum": ["verified", "unverified"],
        },
        "category": #{ "type": "string" },
        "location": #{ "type": "string" },
        "original_value": #{ "type": "string" },
        "description": #{ "type": "string" },
        "evidence": #{ "type": "string" },
        "suggestion": #{ "type": "string" },
    },
    "required": [
        "severity",
        "verdict",
        "category",
        "location",
        "original_value",
        "description",
        "evidence",
        "suggestion",
    ],
};

let coverage_item_schema = #{
    "type": "object",
    "properties": #{
        "item": #{ "type": "string" },
        "source_files": #{ "type": "string" },
        "status": #{
            "type": "string",
            "enum": [
                "已核查，未发现明确错误",
                "已核查，发现明确错误或不一致",
                "部分核查",
                "无法核查",
            ],
        },
        "note": #{ "type": "string" },
    },
    "required": ["item", "source_files", "status", "note"],
};

let lane_schema = #{
    "type": "object",
    "properties": #{
        "lane": #{ "type": "string" },
        "loaded_skills": #{
            "type": "array",
            "items": #{ "type": "string" },
        },
        "findings": #{
            "type": "array",
            "maxItems": 40,
            "items": finding_item_schema,
        },
        "coverage": #{
            "type": "array",
            "maxItems": 60,
            "items": coverage_item_schema,
        },
        "passed_controls": #{
            "type": "array",
            "maxItems": 30,
            "items": #{ "type": "string" },
        },
        "limitations": #{
            "type": "array",
            "maxItems": 20,
            "items": #{ "type": "string" },
        },
    },
    "required": ["lane", "loaded_skills", "findings", "coverage", "passed_controls", "limitations"],
};

let skills_root = "${SISU_HOME:-${SISU_CLI_HOME:-$HOME/.sisu}}/engine/skills";
let common_rules = "Strict rules:\n"
    + "- Read-only inspection ONLY. Inspect paper files EXCLUSIVELY from the OS-enforced read-only mirror (`chmod a-w`): `" + inv_mirror_dir + "` (cite relative paths matching `manifest.json`). NEVER access or modify the original directory directly.\n"
    + "- Efficiency: Do NOT call `todo_write` (automated workflow subagents do not need task-list updates). Batch independent file reads in ONE parallel turn, batch all Python calculations into ONE script call, and finish in 3-4 turns.\n"
    + "- FIRST read the required Skill file(s) listed above and record their names in `loaded_skills`.\n"
    + "- Use quoted Python (`\"" + inv_python_bin + "\" -c ...` read-only) or `\"" + inv_python_bin + "\" \"" + tool_script + "\" calc ...` for all arithmetic, mean/SD/SEM, ratio, t-test/ANOVA, and FDR recomputations; NEVER mentally estimate numbers.\n"
    + "- Start from the deterministic findings already computed in `scan_summary.json` (including `statcheck_inconsistencies`, `grim_inconsistencies`, `grimmer_inconsistencies`, `sprite_inconsistencies`, `logrank_p_mismatches`, `summary_recompute_mismatches`, `sd_sem_errors`, `survival_domain_errors`, `percent_closure_errors`, `qpcr_ddct_errors`, `wb_ratio_errors`, `fdr_lt_p_violations`, `factor100_suspects`, `accession_format_errors`, `primer_iupac_errors`, `cell_line_watchlist_hits`, `prefilter_before_fdr`, `syntax_errors`, `overwrite_suspects`) — confirm or explain each one with domain context instead of repeating raw work.\n"
    + "- Every finding MUST cite exact file, page/figure/panel, sheet, cell coordinates or code line numbers, raw values (verbatim), and recomputed result.\n"
    + "- Strictly classify verdicts into: 确认错误 / 确认不一致 / 需原始数据核实 / 无法核实. Never accuse fraud; never fabricate missing data; verify preconditions (same denominator, multiple-testing family, rounding precision) before marking 确认错误.\n"
    + "- Do NOT emit findings whose sole complaint is that an optional/unrelated file format (e.g., PPTX, DOCX, Western blot raw films, or Excel tables) is absent from a standalone document — put package-scope boundaries in `limitations`, NOT in `findings`. Only emit `无法核实` for specific quantitative claims, trees, or measurements ACTUALLY present in the manuscript whose backing raw data is missing.\n"
    + "- Record verified-clean items in `passed_controls` and explicitly list uninspectable/truncated/uncached materials in `limitations`.\n"
    + "- Respect user notes/rebuttal context if provided: " + json_encode(inv_user_notes) + "\n"
    + "- OS-enforced read-only mirror directory: " + inv_mirror_dir + "\n"
    + "- Manifest: " + inv_manifest_path + "\n"
    + "- Deterministic scan summary: " + inv_scan_path + "\n"
    + (if inv_extracted_text_path != "" { "- Extracted plain text of PDF/DOCX/PPTX documents (FAST text-only cache — prefer this over reading raw binary PDFs): " + inv_extracted_text_path + "\n" } else { "" })
    + (if inv_lineage_path != "" { "- 3-tier lineage report: " + inv_lineage_path + "\n" } else { "" })
    + (if inv_figures_path != "" { "- Figures/WB deterministic index & PNG renders: " + inv_figures_path + "\n" } else { "" })
    + (if inv_image_screen_path != "" { "- Intra-package image reuse pre-screening report (advisory only): " + inv_image_screen_path + "\n" } else { "" })
    + (if inv_recheck_path != "" { "- Prior run & live SHA-256 recheck context: " + inv_recheck_path + (if is_recheck_mode { " (RECHECK MODE: prioritize changed files & author responses!)" } else { "" }) + "\n" } else { "" })
    + (if inv_recheck_warning != "" { "- Recheck tracking sheet warning: " + inv_recheck_warning + "\n" } else { "" });

let jobs = [];
for lane_name in active_lanes {
    let focus_prompt = "";
    if lane_name == "lane_numeric_stats" {
        focus_prompt = "You are Lane A (Numeric & Statistical Recomputation).\n"
            + "Required Skills to read first: `" + skills_root + "/paper-audit-core/SKILL.md` and `" + skills_root + "/audit-bioinfo-stats/SKILL.md`.\n"
            + "Inspect `scan_summary.json` and the Source Data / Supplementary Excel/CSV/PZFX workbooks.\n"
            + "Focus on: (1) formula absence / hardcoded derived columns & `summary_recompute_mismatches`; (2) ratio, normalization, mean/SD/SEM, percentage-sum constraints (confirm identical denominator first); "
            + "(3) `statcheck_inconsistencies`, `grim_inconsistencies` (integer scores/counts ONLY), and `fdr_lt_p_violations`; (4) exact cross-sheet duplicates (excluding expected lineage pass-through), consecutive repeated numbers, constant-ratio pairs, and ×100 transcription errors; "
            + "(5) survival table 0/1 logic, euthanasia limits, and sample size n vs legends.\n";
    } else if lane_name == "lane_wetlab_lineage" {
        focus_prompt = "You are Lane B (Wet-Lab 3-Tier Data Lineage).\n"
            + "Required Skills to read first: `" + skills_root + "/paper-audit-core/SKILL.md` and `" + skills_root + "/audit-wetlab/SKILL.md`.\n"
            + "Inspect `lineage_report.json` (including `detected_swaps`, `factor100_mismatches`, `value_mismatches`, and `alignment_mode`) and trace raw instrument exports -> processed intermediate Excel -> Source Data Excel.\n"
            + "Distinguish `keyed_sample_metric_1to1` from `duplicate_key_fallback_multiset` and `unkeyed_multiset_candidate_only`. Summarize symmetric sample swaps cleanly (e.g., M07 <-> M09) instead of listing 6 fragmented cell mismatches.\n";
    } else if lane_name == "lane_code_logic" {
        focus_prompt = "You are Lane C (Code & Methods Reproducibility).\n"
            + "Required Skills to read first: `" + skills_root + "/paper-audit-core/SKILL.md` and `" + skills_root + "/audit-bioinfo-stats/SKILL.md`.\n"
            + "Inspect all `.R`, `.py`, `.ipynb`, `.sh` files, `figure_code说明`, and repository URLs.\n"
            + "Focus on: `syntax_errors`, `overwrite_suspects`, `prefilter_before_fdr` (filtering P<0.05 before `p.adjust`), Methods-to-code coverage gaps, inconsistent thresholding rules across scripts, positional indexing traps, and malformed accession IDs (GEO/PRJNA/RRID).\n";
    } else if lane_name == "lane_figures_wb" {
        focus_prompt = "You are Lane D (Figures & Unprocessed Western Blots).\n"
            + "Required Skills to read first: `" + skills_root + "/paper-audit-core/SKILL.md` and `" + skills_root + "/audit-wetlab/SKILL.md`.\n"
            + "Inspect `figures_index.json` (including `vector_dot_count_advisory`, `pptx_pdf_n_mismatches`, `docx_pdf_n_mismatches`), `image_screening.json` (if present, including every `IMG-xx` candidate and its evidence PNG crop), rendered PNGs under `figure_renders/`, and unprocessed WB PDFs.\n"
            + "Focus on: printed P values and axis labels/units vs Source Data, visible scatter point counts vs n (advisory clue, never declare error without checking overlap), panel-level legend mismatches across PDF/PPTX/DOCX (only when multiple formats exist), WB blot coverage & loading controls (only when WB figures exist), visual inspection of every `IMG-xx` reuse candidate (MUST keep verdict as `需原始数据核实` unless corroborated by independent raw-blot proof; NEVER accuse fraud), and flagging Prism OLE / unrendered pages as 无法核实.\n"
            + "Context hygiene: Read `extracted_text.json` for manuscript prose/captions and inspect `figure_renders/*.png` (plus any `IMG-xx` crops) — do NOT ALSO call `read_file` on the raw `.pdf` binary when `figure_renders/*.png` and `extracted_text.json` already cover all figure pages and text.\n";
    } else {
        focus_prompt = "You are Lane E (Claims, Sample Flow & Compliance Cross-Check).\n"
            + "Required Skills to read first: `" + skills_root + "/paper-audit-core/SKILL.md` and `" + skills_root + "/audit-compliance/SKILL.md`.\n"
            + "Cross-check manuscript text, abstract, Methods, figure legends, Supplementary Information, and Reporting Summary.\n"
            + "Focus on: sample size n consistency, in-text arithmetic sums/percentages/sequence-window lengths, reported P-values and mean/SD/SEM consistency, cross-page numeric consistency (especially on standalone PDF/DOCX reports without spreadsheets), biological vs technical replicates, animal age/euthanasia compliance, gene/protein alias swaps, antibody RRID/species, accession/PDB ID format validity, privacy/ethics identifiers, CONSORT/STROBE/ARRIVE/STARD items, and ligature drops.\n"
            + "Context hygiene: Read `extracted_text.json` (plain UTF-8 text) first instead of loading raw `.pdf` binaries or `figure_renders/*.png`. EXCEPTION: if `extracted_text.json` marks `truncated: true` or `scan_summary.json` flags `is_image_only: true` for a document, inspect the truncated tail or scanned pages from `" + inv_mirror_dir + "` / `figure_renders/` so no content is silently left unaudited.\n";
    }

    jobs.push(#{
        prompt: focus_prompt + "\n" + common_rules,
        label: lane_name,
        capability_mode: "execute",
        output_schema: lane_schema,
        phase: "Parallel Audit",
    });
}

let lane_results = parallel(jobs);

let all_findings = [];
let all_coverage = [];
let all_passed = [];
let all_limitations = [];
let loaded_skills_all = [];
let lane_failed = false;
let verifier_failed = false;
let ckpt_failed = false;
let partial_run = scan_incomplete;

if inv_recheck_warning != "" {
    all_limitations.push("作者追踪表读取告警：" + inv_recheck_warning);
} else if is_recheck_mode && inv_recheck_path == "" {
    all_limitations.push("用户以 `--recheck` 模式发起复查，但输出目录中未发现可比对的上一轮基线或追踪表，本次已按全量基线执行核查。");
}
if scan_incomplete {
    all_limitations.push("Phase 1 确定性扫描存在文件截断、无缓存公式或读取失败（详见 scan_summary.json 的 coverage_warnings / read_errors），本次结果按部分覆盖标注。");
}

let idx = 0;
if type_of(lane_results) == "array" {
    for res in lane_results {
        let lname = if idx < active_lanes.len() { active_lanes[idx] } else { "lane-" + idx.to_string() };
        if res == () || res.success != true || res.output == () {
            lane_failed = true;
            partial_run = true;
            let lane_err = extract_agent_error(res);
            all_limitations.push("泳道 " + lname + " 未能返回完整结构化结果，相关范围标记为部分核查" + (if lane_err != "" { "（原因：" + lane_err + "）" } else { "" }) + "。");
            idx += 1;
            continue;
        }
        let out = res.output;
        if type_of(out.loaded_skills) == "array" {
            for sk in out.loaded_skills {
                loaded_skills_all.push(sk);
            }
        }
        if type_of(out.findings) == "array" {
            for f in out.findings {
                if type_of(f) == "map" {
                    f.lane = lname;
                    f.verification_status = "unverified";
                    all_findings.push(f);
                }
            }
        }
        if type_of(out.coverage) == "array" {
            for c in out.coverage {
                all_coverage.push(c);
            }
        }
        if type_of(out.passed_controls) == "array" {
            for p in out.passed_controls {
                all_passed.push(p);
            }
        }
        if type_of(out.limitations) == "array" {
            for l in out.limitations {
                all_limitations.push(l);
            }
        }
        idx += 1;
    }
}

let phase2_payload = #{
    run_id: inv_run_id,
    title: inv_paper_title,
    partial: true,
    unverified_fallback: true,
    audit_completed: false,
    loaded_skills: loaded_skills_all,
    findings: all_findings,
    coverage: all_coverage,
    passed_controls: all_passed,
    limitations: all_limitations,
};
let p2_nonce = fingerprint(inv_run_id + ":p2:" + json_encode(phase2_payload));
phase2_payload.checkpoint_nonce = p2_nonce;
let phase2_json = json_encode(phase2_payload);
let phase2_scratch_path = write_scratch_file("phase2_checkpoint.json", phase2_json);

// Persist Phase 2 checkpoint into run_dir/checkpoint.json immediately so StopCancelled recovers candidate findings
// AND Phase 3 reads a real absolute path inside run_dir (not workflow-private relative `scratch/...`)!
let ckpt_schema = #{
    "type": "object",
    "properties": #{
        "ok": #{ "type": "boolean" },
        "checkpoint_path": #{ "type": "string" },
    },
    "required": ["ok", "checkpoint_path"],
};
let p2_ckpt_prompt = "Persist the Phase 2 candidate findings checkpoint immediately for interrupt resilience (DO NOT modify original files; do NOT call `todo_write`):\n"
    + "Run THIS SINGLE command:\n"
    + "`\"" + inv_python_bin + "\" \"" + tool_script + "\" save-checkpoint --run-dir \"" + inv_run_dir + "\" --run-id \"" + inv_run_id + "\" --phase \"Parallel Audit\" --input \"" + phase2_scratch_path + "\" --nonce \"" + p2_nonce + "\"`\n"
    + "Return `ok` and `checkpoint_path` from the JSON stdout.";
let p2_ckpt_res = agent(
    p2_ckpt_prompt,
    #{
        label: "audit-p2-checkpoint",
        capability_mode: "execute",
        output_schema: ckpt_schema,
        phase: "Parallel Audit",
    },
);
let p2_ckpt_path = inv_run_dir + "/checkpoint.json";
let p2_ckpt_ok = p2_ckpt_res != () && p2_ckpt_res.success == true && p2_ckpt_res.output != () && p2_ckpt_res.output.ok == true;
if !p2_ckpt_ok {
    ckpt_failed = true;
    partial_run = true;
    all_limitations.push("Phase 2 候选发现检查点落盘失败，已跳过 Phase 3 交叉复核并保留候选发现为阶段性草稿。");
    log("warning: Phase 2 checkpoint persistence failed; downgrading to partial and skipping Phase 3");
}
log("parallel audit complete: " + all_findings.len().to_string() + " candidate finding(s); checkpoint=" + p2_ckpt_path + " ok=" + p2_ckpt_ok.to_string());

// =========================================================================
// Phase 3: Adversarial Cross-Verification (High Caps >= 5 Lanes Combined)
// =========================================================================
phase("Cross-Verify");

let verified_schema = #{
    "type": "object",
    "properties": #{
        "title": #{ "type": "string" },
        "overall_conclusion": #{ "type": "string" },
        "audit_completed": #{ "type": "boolean" },
        "document_backbone": #{
            "type": "object",
            "properties": #{
                "core_thesis": #{ "type": "string" },
                "key_architecture": #{
                    "type": "array",
                    "maxItems": 12,
                    "items": #{
                        "type": "object",
                        "properties": #{
                            "label": #{ "type": "string" },
                            "value": #{ "type": "string" },
                            "status": #{ "type": "string", "enum": ["ok", "warn", "issue"] },
                            "page_ref": #{ "type": "string" },
                            "linked_finding_ids": #{ "type": "array", "items": #{ "type": "string" } },
                        },
                        "required": ["label", "value", "status"],
                    },
                },
                "key_chains": #{
                    "type": "array",
                    "maxItems": 8,
                    "items": #{
                        "type": "object",
                        "properties": #{
                            "title": #{ "type": "string" },
                            "steps": #{ "type": "array", "items": #{ "type": "string" } },
                            "verdict_note": #{ "type": "string" },
                            "linked_finding_ids": #{ "type": "array", "items": #{ "type": "string" } },
                        },
                        "required": ["title", "steps"],
                    },
                },
                "sections": #{
                    "type": "array",
                    "maxItems": 16,
                    "items": #{
                        "type": "object",
                        "properties": #{
                            "page_or_section": #{ "type": "string" },
                            "summary": #{ "type": "string" },
                            "linked_finding_ids": #{ "type": "array", "items": #{ "type": "string" } },
                        },
                        "required": ["page_or_section", "summary"],
                    },
                },
            },
            "required": ["core_thesis", "key_architecture", "key_chains", "sections"],
        },
        "retracted_notes": #{
            "type": "array",
            "maxItems": 150,
            "items": #{ "type": "string" },
        },
        "findings": #{
            "type": "array",
            "maxItems": 250,
            "items": finding_item_schema,
        },
        "coverage": #{
            "type": "array",
            "maxItems": 360,
            "items": coverage_item_schema,
        },
        "passed_controls": #{
            "type": "array",
            "maxItems": 180,
            "items": #{ "type": "string" },
        },
        "limitations": #{
            "type": "array",
            "maxItems": 120,
            "items": #{ "type": "string" },
        },
    },
    "required": [
        "title",
        "overall_conclusion",
        "audit_completed",
        "retracted_notes",
        "findings",
        "coverage",
        "passed_controls",
        "limitations",
    ],
};

// Pass candidate bundle by REAL absolute path inside run_dir (persisted by audit-p2-checkpoint)
let verify_prompt = "You are Phase 3 (Adversarial Verifier) of the SiSu /audit paper solidification workflow.\n"
    + "Efficiency: Do NOT call `todo_write`. Prefer reading `extracted_text.json` (plain UTF-8 text) over raw `.pdf` binaries unless visually verifying a specific figure PNG under `figure_renders/` — EXCEPTION: if `extracted_text.json` marks `truncated: true` or `scan_summary.json` flags `is_image_only: true`, inspect the remaining pages/renders from `" + inv_mirror_dir + "` / `figure_renders/` before retracting any finding. Batch reads and run ONE Python verification script, aiming to finish in 3-4 turns.\n"
    + "Read the candidate bundle file at `" + p2_ckpt_path + "` (contains " + all_findings.len().to_string() + " candidate finding(s), " + all_coverage.len().to_string() + " coverage item(s), " + all_passed.len().to_string() + " passed control(s)) and independently verify EVERY candidate finding EXCLUSIVELY against the OS-enforced read-only mirror (`chmod a-w`) at `" + inv_mirror_dir + "` using `\"" + inv_python_bin + "\"` read-only. NEVER access or modify files inside the original directory `" + inv_root_dir + "` directly.\n\n"
    + "Verification protocol:\n"
    + "1. Account for EVERY candidate finding AND every deterministic hit in `scan_summary.json` / `lineage_report.json` / `figures_index.json` / `image_screening.json` (keep, merge duplicate, or retract with explicit filename + hit ID/type + concrete non-negated rationale in `retracted_notes`). Retract noisy findings whose sole complaint is that an optional/unrelated file format (e.g., PPTX/DOCX/WB/Excel) is absent from a standalone document (move that scope note to `limitations` instead). NEVER silently drop valid findings, coverage items, or passed controls. For `IMG-xx` image-screening candidates, keep verdict as `需原始数据核实` unless independently confirmed against raw uncropped films (NEVER accuse fraud).\n"
    + "2. Assign clean sequential IDs (A-01.. for verified 确认错误/确认不一致; P-01.. for verified 需原始数据核实/无法核实) and set `verification_status: \"verified\"` on every verified item.\n"
    + "3. Re-check high-risk findings directly against raw Excel cell ranges, headers, Methods formulas, and PDF text/legends (`extracted_text.json` / `" + inv_mirror_dir + "`). RETRACT false positives caused by header shifts, legitimate shared controls, rounding, or valid alternative method formulas.\n"
    + "4. Preserve exact mathematical formulas and raw values verbatim in `original_value` and `evidence`.\n"
    + "5. Set `audit_completed: true` when verification finishes, and write a concise objective Chinese `overall_conclusion` (no diff prose against prior versions).\n"
    + "6. Populate `document_backbone` concisely in Chinese strictly grounded in the audited materials (`core_thesis` summarizing what the paper/design proposes, `key_architecture` cards for key modules/domains/parameters with `status` ok|warn|issue and `page_ref` + `linked_finding_ids`, `key_chains` for key numeric/evidence flows, and `sections` per page/file) so readers grasp the core backbone and linked findings in one screen.\n\n"
    + "OS-enforced read-only mirror directory: " + inv_mirror_dir + "\n"
    + "Manifest: " + inv_manifest_path + "\n"
    + (if inv_extracted_text_path != "" { "Extracted plain text cache: " + inv_extracted_text_path + "\n" } else { "" })
    + "User notes: " + json_encode(inv_user_notes) + "\n"
    + "Candidate bundle path: " + p2_ckpt_path;

let verified_res = ();
if p2_ckpt_ok {
    verified_res = agent(
        verify_prompt,
        #{
            label: "audit-verifier",
            capability_mode: "execute",
            output_schema: verified_schema,
            phase: "Cross-Verify",
        },
    );
}

let final_bundle = #{
    run_id: inv_run_id,
    title: inv_paper_title,
    partial: true,
    unverified_fallback: true,
    audit_completed: false,
    overall_conclusion: "",
    retracted_notes: [],
    findings: all_findings,
    coverage: all_coverage,
    passed_controls: all_passed,
    limitations: all_limitations,
};

if p2_ckpt_ok && verified_res != () && verified_res.success == true && verified_res.output != () && type_of(verified_res.output.findings) == "array" {
    final_bundle = verified_res.output;
    final_bundle.run_id = inv_run_id;
    final_bundle.partial = partial_run;
    final_bundle.unverified_fallback = false;
} else {
    verifier_failed = true;
    partial_run = true;
    final_bundle.partial = true;
    final_bundle.unverified_fallback = true;
    final_bundle.audit_completed = false;
    let ver_err = if p2_ckpt_ok { extract_agent_error(verified_res) } else { "Phase 2 检查点未落盘" };
    final_bundle.limitations.push("交叉复核阶段未完整返回，所有初筛发现保留在“待交叉复核候选项”中，不计入正式确认错误" + (if ver_err != "" { "（原因：" + ver_err + "）" } else { "" }) + "。");
}

let p3_nonce = fingerprint(inv_run_id + ":p3:" + json_encode(final_bundle));
final_bundle.checkpoint_nonce = p3_nonce;
let final_findings_json = json_encode(final_bundle);
let verified_scratch_path = write_scratch_file("verified_findings.json", final_findings_json);

// Always persist Phase 3 verified checkpoint immediately so interrupts after Cross-Verify recover verified findings!
let p3_ckpt_prompt = "Persist the Phase 3 verified checkpoint immediately for interrupt resilience (DO NOT modify original files; do NOT call `todo_write`):\n"
    + "Run THIS SINGLE command:\n"
    + "`\"" + inv_python_bin + "\" \"" + tool_script + "\" save-checkpoint --run-dir \"" + inv_run_dir + "\" --run-id \"" + inv_run_id + "\" --phase Cross-Verify --input \"" + verified_scratch_path + "\" --nonce \"" + p3_nonce + "\"`\n"
    + "Return `ok` and `checkpoint_path` from the JSON stdout.";
let p3_ckpt_res = agent(
    p3_ckpt_prompt,
    #{
        label: "audit-p3-checkpoint",
        capability_mode: "execute",
        output_schema: ckpt_schema,
        phase: "Cross-Verify",
    },
);
let p3_ckpt_path = inv_run_dir + "/checkpoint.json";
let p3_ckpt_ok = p3_ckpt_res != () && p3_ckpt_res.success == true && p3_ckpt_res.output != () && p3_ckpt_res.output.ok == true;
if !p3_ckpt_ok {
    ckpt_failed = true;
    partial_run = true;
    final_bundle.partial = true;
    final_bundle.audit_completed = false;
    final_bundle.limitations.push("Phase 3 复核检查点落盘失败，已降级为阶段性草稿" + (if interactive_rebuttal { "并跳过交互复核以避免带入未核实候选" } else { "" }) + "。");
    p3_nonce = fingerprint(inv_run_id + ":p3err:" + json_encode(final_bundle));
    final_bundle.checkpoint_nonce = p3_nonce;
    final_findings_json = json_encode(final_bundle);
    verified_scratch_path = write_scratch_file("verified_findings.json", final_findings_json);
}

// Interactive rebuttal flow (`--review` or `interactive: true`):
// ONLY run when Phase 3 succeeded AND its verified checkpoint persisted cleanly (`p3_ckpt_ok && !unverified_fallback`),
// preventing stale or unverified Phase 2 candidates from leaking into Phase 3b!
if interactive_rebuttal && p3_ckpt_ok && final_bundle.unverified_fallback != true {
    let draft_prep_schema = #{
        "type": "object",
        "properties": #{
            "ok": #{ "type": "boolean" },
            "draft_xlsx_path": #{ "type": "string" },
            "draft_csv_path": #{ "type": "string" },
            "draft_bundle_path": #{ "type": "string" },
        },
        "required": ["ok", "draft_csv_path", "draft_bundle_path"],
    };
    let draft_prompt = "Export a draft tracking sheet (.xlsx & .csv) for author review from the saved Phase 3 checkpoint (DO NOT overwrite official bundle):\n"
        + "1. Run `\"" + inv_python_bin + "\" \"" + tool_script + "\" export-report --findings \"" + inv_run_dir + "/checkpoint.json\" --manifest \"" + inv_manifest_path + "\" --out-dir \"" + inv_out_dir + "\" --partial --clean`\n"
        + "2. Return `ok`, `draft_xlsx_path` (`xlsx_path`), `draft_csv_path` (`csv_path`), and `draft_bundle_path` (`bundle_path`).";
    let draft_res = agent(
        draft_prompt,
        #{
            label: "audit-draft-prep",
            capability_mode: "execute",
            output_schema: draft_prep_schema,
            phase: "Cross-Verify",
        },
    );
    let draft_ok = draft_res != () && draft_res.success == true && draft_res.output != () && draft_res.output.ok == true;
    if !draft_ok {
        partial_run = true;
        final_bundle.partial = true;
        final_bundle.audit_completed = false;
        final_bundle.limitations.push("交互复核草稿导出失败，已停止正式发布并保留阶段性草稿。");
        p3_nonce = fingerprint(inv_run_id + ":p3draft:" + json_encode(final_bundle));
        final_bundle.checkpoint_nonce = p3_nonce;
        final_findings_json = json_encode(final_bundle);
        verified_scratch_path = write_scratch_file("verified_findings.json", final_findings_json);
    } else {
        let draft_xlsx = if type_of(draft_res.output.draft_xlsx_path) == "string" && draft_res.output.draft_xlsx_path != "" {
            draft_res.output.draft_xlsx_path
        } else {
            inv_out_dir + "/核查追踪表_阶段性草稿.xlsx"
        };
        let draft_csv = if type_of(draft_res.output.draft_csv_path) == "string" && draft_res.output.draft_csv_path != "" {
            draft_res.output.draft_csv_path
        } else {
            inv_out_dir + "/核查发现清单_阶段性草稿.csv"
        };
        let draft_bundle = if type_of(draft_res.output.draft_bundle_path) == "string" && draft_res.output.draft_bundle_path != "" {
            draft_res.output.draft_bundle_path
        } else {
            inv_out_dir + "/solidification_bundle.partial.json"
        };

        let finding_count = if type_of(final_bundle.findings) == "array" { final_bundle.findings.len() } else { 0 };
        await_user(
            "verification",
            "初版交叉复核草稿已导出（共 " + finding_count.to_string() + " 条记录）。\n"
                + "• 推荐在 Excel 中填写追踪表：`" + draft_xlsx + "`（或编辑 `" + draft_csv + "`）\n"
                + "• 也可直接修正原目录中的数据/脚本文件。\n"
                + "• 完成后请运行 `/workflow resume audit` 恢复本工作流，系统将自动重算 SHA-256、刷新审查基线并发布干净终稿。"
        );

        // Step 3b-1: live SHA-256 re-hash, author response extraction (.xlsx or .csv), manifest refresh, and re-scan
        let rehash_schema = #{
            "type": "object",
            "properties": #{
                "ok": #{ "type": "boolean" },
                "recheck_context_path": #{ "type": "string" },
                "modified_count": #{ "type": "integer" },
                "author_response_count": #{ "type": "integer" },
                "manifest_refreshed": #{ "type": "boolean" },
                "refreshed_coverage_incomplete": #{ "type": "boolean" },
            },
            "required": ["ok", "recheck_context_path", "modified_count", "author_response_count", "manifest_refreshed", "refreshed_coverage_incomplete"],
        };
        let rehash_prompt = "Run live recheck-diff after author review, refresh the manifest baseline if files changed, and re-run deterministic scans:\n"
            + "1. Run `\"" + inv_python_bin + "\" \"" + tool_script + "\" recheck-diff --manifest \"" + inv_manifest_path + "\" --prev-bundle \"" + draft_bundle + "\" --csv \"" + draft_xlsx + "\" --csv2 \"" + draft_csv + "\" --out \"" + inv_run_dir + "\"`.\n"
            + "2. If `modified_count > 0` (or added/removed files exist), run `\"" + inv_python_bin + "\" \"" + tool_script + "\" refresh-manifest --manifest \"" + inv_manifest_path + "\"` (which preserves `manifest_initial.json`, updates `manifest.json`, and recomputes `active_lanes`), then re-run `scan" + online_verify_arg + "`, plus `lineage` / `figures" + max_pages_arg + image_screen_arg + "` for every lane in the refreshed `active_lanes`.\n"
            + "3. Set `refreshed_coverage_incomplete` to true ONLY if any active deterministic artifact (`scan_summary.json`, `lineage_report.json`, `figures_index.json`) currently reports `coverage_incomplete == true`.\n"
            + "4. Return `ok`, `recheck_context_path`, `modified_count`, `author_response_count`, `manifest_refreshed`, `refreshed_coverage_incomplete`.";
        let rehash_res = agent(
            rehash_prompt,
            #{
                label: "audit-rebuttal-rehash",
                capability_mode: "execute",
                output_schema: rehash_schema,
                phase: "Cross-Verify",
            },
        );
        let rehash_ok = rehash_res != () && rehash_res.success == true && rehash_res.output != () && rehash_res.output.ok == true;
        if !rehash_ok {
            partial_run = true;
            final_bundle.partial = true;
            final_bundle.audit_completed = false;
            final_bundle.limitations.push("交互复核实时重算 SHA-256 或刷新基线失败，已阻止发布正式版。");
            p3_nonce = fingerprint(inv_run_id + ":p3rehash:" + json_encode(final_bundle));
            final_bundle.checkpoint_nonce = p3_nonce;
            final_findings_json = json_encode(final_bundle);
            verified_scratch_path = write_scratch_file("verified_findings.json", final_findings_json);
        } else {
            // Recompute partial_run preserving lane_failed / verifier_failed / ckpt_failed (fixes P0-5 & N-P0-4!)
            if type_of(rehash_res.output.refreshed_coverage_incomplete) == "bool" {
                scan_incomplete = rehash_res.output.refreshed_coverage_incomplete;
            }
            partial_run = scan_incomplete || lane_failed || verifier_failed || ckpt_failed;
            let reb_ctx = if type_of(rehash_res.output.recheck_context_path) == "string" && rehash_res.output.recheck_context_path != "" {
                rehash_res.output.recheck_context_path
            } else {
                inv_run_dir + "/recheck_context.json"
            };

            // Step 3b-2: targeted rebuttal re-verification against refreshed OS-enforced read-only mirror
            let rebuttal_prompt = "You are Phase 3b (Post-Rebuttal Verifier) of the SiSu /audit workflow.\n"
                + "Do NOT call `todo_write`.\n"
                + "Inspect `" + reb_ctx + "` (live SHA-256 file diff + author tracking annotations) and re-verify affected findings EXCLUSIVELY against the refreshed OS-enforced read-only mirror (`chmod a-w`) at `" + inv_mirror_dir + "` using `\"" + inv_python_bin + "\"` read-only. NEVER access or modify files inside the original directory `" + inv_root_dir + "` directly.\n"
                + "IMPORTANT: Carry forward ALL unaffected findings from `" + p3_ckpt_path + "` verbatim — NEVER silently drop unaffected findings!\n"
                + "If an author claimed a file was updated but `file_diff.unchanged` proves it is still byte-identical, state that explicitly.\n"
                + "Retract disproven findings cleanly into `retracted_notes` (citing exact filename + hit type), promote verified-clean items to `passed_controls`, set `audit_completed: true`, and return a CLEAN standalone `verified_schema` JSON.\n\n"
                + "OS-enforced read-only mirror directory (refreshed): " + inv_mirror_dir + "\n"
                + "Prior verified checkpoint path: " + p3_ckpt_path + "\n"
                + "Manifest (author-refreshed if files changed): " + inv_manifest_path;

            let rebuttal_res = agent(
                rebuttal_prompt,
                #{
                    label: "audit-rebuttal-verifier",
                    capability_mode: "execute",
                    output_schema: verified_schema,
                    phase: "Cross-Verify",
                },
            );
            if rebuttal_res != () && rebuttal_res.success == true && rebuttal_res.output != () && type_of(rebuttal_res.output.findings) == "array" {
                final_bundle = rebuttal_res.output;
                final_bundle.run_id = inv_run_id;
                final_bundle.partial = partial_run;
                if partial_run {
                    final_bundle.audit_completed = false;
                }
                final_bundle.unverified_fallback = false;
                p3_nonce = fingerprint(inv_run_id + ":p3b:" + json_encode(final_bundle));
                final_bundle.checkpoint_nonce = p3_nonce;
                final_findings_json = json_encode(final_bundle);
                verified_scratch_path = write_scratch_file("verified_findings.json", final_findings_json);
                let p3b_ckpt_prompt = "Persist the Post-Rebuttal verified checkpoint bound to the refreshed manifest (do NOT call `todo_write`):\n"
                    + "Run `\"" + inv_python_bin + "\" \"" + tool_script + "\" save-checkpoint --run-dir \"" + inv_run_dir + "\" --run-id \"" + inv_run_id + "\" --phase Post-Rebuttal --input \"" + verified_scratch_path + "\" --nonce \"" + p3_nonce + "\"`\n"
                    + "Return `ok` and `checkpoint_path`.";
                let p3b_ckpt_res = agent(
                    p3b_ckpt_prompt,
                    #{
                        label: "audit-p3b-checkpoint",
                        capability_mode: "execute",
                        output_schema: ckpt_schema,
                        phase: "Cross-Verify",
                    },
                );
                if p3b_ckpt_res == () || p3b_ckpt_res.success != true || p3b_ckpt_res.output == () || p3b_ckpt_res.output.ok != true {
                    partial_run = true;
                    final_bundle.partial = true;
                    final_bundle.audit_completed = false;
                    final_bundle.limitations.push("作者回填复核检查点落盘失败，已阻止正式发布。");
                    p3_nonce = fingerprint(inv_run_id + ":p3berr:" + json_encode(final_bundle));
                    final_bundle.checkpoint_nonce = p3_nonce;
                    final_findings_json = json_encode(final_bundle);
                    verified_scratch_path = write_scratch_file("verified_findings.json", final_findings_json);
                }
            } else {
                partial_run = true;
                final_bundle.partial = true;
                final_bundle.audit_completed = false;
                final_bundle.limitations.push("作者回填后的定向复核阶段未完整返回，已阻止发布正式版。");
                p3_nonce = fingerprint(inv_run_id + ":p3bfail:" + json_encode(final_bundle));
                final_bundle.checkpoint_nonce = p3_nonce;
                final_findings_json = json_encode(final_bundle);
                verified_scratch_path = write_scratch_file("verified_findings.json", final_findings_json);
            }
        }
    }
}

// =========================================================================
// Phase 4: Transactional Deterministic Export & Run-Owned Integrity Unlock
// =========================================================================
phase("Export");

let export_schema = #{
    "type": "object",
    "properties": #{
        "published": #{ "type": "boolean" },
        "decision": #{ "type": "string" },
        "html_path": #{ "type": "string" },
        "docx_path": #{ "type": "string" },
        "xlsx_path": #{ "type": "string" },
        "csv_path": #{ "type": "string" },
        "bundle_path": #{ "type": "string" },
        "integrity_ok": #{ "type": "boolean" },
        "unlock_ok": #{ "type": "boolean" },
        "confirmed_count": #{ "type": "integer" },
        "unverified_count": #{ "type": "integer" },
        "need_raw_count": #{ "type": "integer" },
        "unverifiable_count": #{ "type": "integer" },
        "summary_markdown": #{ "type": "string" },
    },
    "required": [
        "published",
        "decision",
        "docx_path",
        "xlsx_path",
        "csv_path",
        "bundle_path",
        "integrity_ok",
        "unlock_ok",
        "confirmed_count",
        "unverified_count",
        "need_raw_count",
        "unverifiable_count",
        "summary_markdown",
    ],
};

let partial_flag = if final_bundle.partial { " --partial" } else { "" };
let lock_token_flag = if inv_lock_token != "" { " --lock-token \"" + inv_lock_token + "\"" } else { "" };
let export_prompt = "You are Phase 4 (Transactional Export & Integrity Unlock) of the SiSu /audit workflow.\n"
    + "NEVER modify any original file in `" + inv_root_dir + "`. NEVER hand-rewrite the findings JSON. Do NOT call `todo_write`.\n\n"
    + "Run ALL 3 deterministic commands in ONE SINGLE shell call (ALWAYS run `unlock` even if `export-report` fails!):\n"
    + "```bash\n"
    + "\"" + inv_python_bin + "\" \"" + tool_script + "\" save-checkpoint --run-dir \"" + inv_run_dir + "\" --run-id \"" + inv_run_id + "\" --phase Export --input \"" + verified_scratch_path + "\" --nonce \"" + p3_nonce + "\" && \\\n"
    + "\"" + inv_python_bin + "\" \"" + tool_script + "\" export-report --findings \"" + inv_run_dir + "/checkpoint.json\" --manifest \"" + inv_manifest_path + "\" --out-dir \"" + inv_out_dir + "\" --clean" + partial_flag + "; EXP_RC=$?\n"
    + "\"" + inv_python_bin + "\" \"" + tool_script + "\" unlock --run-id \"" + inv_run_id + "\" --manifest \"" + inv_manifest_path + "\"" + lock_token_flag + "; UNL_RC=$?\n"
    + "echo \"EXP_RC=$EXP_RC UNL_RC=$UNL_RC\"\n"
    + "```\n"
    + "Read exact fields (`published`, `decision`, `integrity_ok`, `unlock_ok` = UNL_RC==0 & unlock `ok==true`, `html_path`, `docx_path`, `xlsx_path`, `csv_path`, `bundle_path`, `counts`, and verbatim `summary_markdown`) from the JSON outputs and return `export_schema`.\n";

let export_res = agent(
    export_prompt,
    #{
        label: "audit-exporter",
        capability_mode: "execute",
        output_schema: export_schema,
        phase: "Export",
    },
);

if export_res == () || export_res.success != true || export_res.output == () {
    let unlock_cmd_str = "\"" + inv_python_bin + "\" \"" + tool_script + "\" unlock --run-id \"" + inv_run_id + "\" --manifest \"" + inv_manifest_path + "\"" + lock_token_flag;
    let emergency_unlock_schema = #{
        "type": "object",
        "properties": #{ "unlock_ok": #{ "type": "boolean" } },
        "required": ["unlock_ok"],
    };
    let eu_res = agent(
        "Emergency unlock after exporter failure. Run ONLY this exact command and return `unlock_ok`: `" + unlock_cmd_str + "`",
        #{
            label: "audit-emergency-unlock",
            capability_mode: "execute",
            output_schema: emergency_unlock_schema,
            phase: "Export",
        },
    );
    let eu_ok = eu_res != () && eu_res.success == true && eu_res.output != () && eu_res.output.unlock_ok == true;
    complete(#{
        status: "failed",
        run_id: inv_run_id,
        manifest_path: inv_manifest_path,
        out_dir: inv_out_dir,
        scratch_findings: verified_scratch_path,
        unlock_ok: eu_ok,
        report: format_failure_report(
            "Phase 4（确定性报告导出与完整性解锁）",
            export_res,
            "请检查下方报错详情后重试。"
        ) + (if eu_ok {
            "\n\n目录只读锁已自动安全释放。"
        } else {
            "\n\n目录可能仍处于锁定状态，重试前请先运行：\n`" + unlock_cmd_str + "`"
        }),
    });
}

let exp = export_res.output;
let exp_integrity = if type_of(exp.integrity_ok) == "bool" { exp.integrity_ok } else { false };
let exp_published = if type_of(exp.published) == "bool" { exp.published } else { false };
let exp_unlock = if type_of(exp.unlock_ok) == "bool" { exp.unlock_ok } else { false };

let final_status = if !exp_integrity || !exp_unlock {
    "integrity_failed"
} else if !exp_published {
    "failed"
} else if final_bundle.partial {
    "partial"
} else {
    "completed"
};

complete(#{
    status: final_status,
    decision: exp.decision,
    run_id: inv_run_id,
    published: exp_published,
    integrity_ok: exp_integrity,
    unlock_ok: exp_unlock,
    html_path: if type_of(exp.html_path) == "string" { exp.html_path } else { "" },
    docx_path: exp.docx_path,
    xlsx_path: exp.xlsx_path,
    csv_path: exp.csv_path,
    bundle_path: exp.bundle_path,
    confirmed_count: exp.confirmed_count,
    unverified_count: exp.unverified_count,
    need_raw_count: exp.need_raw_count,
    unverifiable_count: exp.unverifiable_count,
    report: exp.summary_markdown,
});
