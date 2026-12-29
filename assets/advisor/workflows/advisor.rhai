let meta = #{
    name: "advisor",
    description: "Consult, review, execute, or collaborate with an external Perplexity CLI model via SiSu's central .116 gateway (requires advisor_cli permission). Usage: /advisor [advisor|reviewer|executor|collaborator] [model] <prompt>",
    when_to_use: "Get a second opinion, independent review, delegated cloud execution, or multi-turn collaboration from a user-selected external model via /advisor.",
    phases: [
        #{ title: "Consult", detail: "Invoke SiSu central /advisor gateway (.116 Perplexity CLI) with the requested role and model" },
        #{ title: "Synthesize", detail: "Integrate the advisor/reviewer/executor output into the current SiSu session" },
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
    } else if type_of(res.output) == "string" && trimmed(res.output) != "" {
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

let usage_help = "用法：`/advisor [advisor|reviewer|executor|collaborator] [model] <问题或任务>`\n\n"
    + "示例：\n"
    + "- `/advisor models` — 查看可用外部模型与角色\n"
    + "- `/advisor status` — 查看 `.116` 中央 Perplexity 网关状态\n"
    + "- `/advisor reviewer gpt-6.3-astra 检查当前方案和代码的漏洞`\n"
    + "- `/advisor executor opus-5.6 调研近半年 H5N1 疫苗临床进展`\n"
    + "- `/advisor collaborator gpt-6.3-astra --persist 一起迭代这个架构`";

if args == () {
    complete(#{
        status: "usage",
        report: usage_help,
    });
}

let raw_input = "";
if type_of(args) == "string" {
    raw_input = trimmed(args);
} else if type_of(args) == "map" {
    if args.query != () && trimmed(args.query) != "" {
        raw_input = trimmed(args.query);
    } else if args.objective != () && trimmed(args.objective) != "" {
        raw_input = trimmed(args.objective);
    } else if args.prompt != () && trimmed(args.prompt) != "" {
        raw_input = trimmed(args.prompt);
    } else if args.target != () && trimmed(args.target) != "" {
        raw_input = trimmed(args.target);
    } else if args.path != () && trimmed(args.path) != "" {
        raw_input = trimmed(args.path);
    }
}

if raw_input == "" {
    complete(#{
        status: "usage",
        report: usage_help,
    });
}

phase("Consult");

let consult_schema = #{
    "type": "object",
    "properties": #{
        "ok": #{ "type": "boolean" },
        "role": #{ "type": "string" },
        "model": #{ "type": "string" },
        "answer": #{ "type": "string" },
        "synthesis": #{ "type": "string" },
        "error": #{ "type": "string" },
    },
    "required": ["ok", "answer"],
};

let consult_prompt = "You are executing the `/advisor` slash workflow inside SiSu CLI.\n"
    + "Run the local `sisu advisor` command via your shell tool to invoke the central Perplexity CLI gateway through SiSu's authenticated API (which enforces the user's `advisor_cli` feature permission).\n"
    + "Do NOT call `todo_write` or exploratory commands; execute `sisu advisor` directly in one shell call.\n\n"
    + "User's raw `/advisor` arguments (JSON string):\n"
    + "<user-advisor-args-json>\n" + json_encode(raw_input) + "\n</user-advisor-args-json>\n\n"
    + "Instructions:\n"
    + "1. Parse `<user-advisor-args-json>` and run `sisu advisor ...` with safely shell-quoted arguments (if the user asked to review local files, pass `--file <path>` for relevant files).\n"
    + "2. Do NOT fabricate or simulate the external model's response if `sisu advisor` returns 403 (`FEATURE_NOT_AVAILABLE`), 402 (`out_of_credits`), 503 (`PERPLEXITY_GATEWAY_TOKEN` missing), or any non-zero exit — set `ok: false` and return the exact verbatim error in `error`.\n"
    + "3. On success (`ok: true`), put the external model's response (clearly labeled with role and model) into `answer`, and optional concise synthesis / next actionable steps into `synthesis`.";

let res = agent(
    consult_prompt,
    #{
        label: "advisor-consult",
        capability_mode: "execute",
        output_schema: consult_schema,
        phase: "Consult",
    },
);

phase("Synthesize");

if res == () || res.success != true || res.output == () {
    complete(#{
        status: "failed",
        report: "⚠️ `/advisor` 执行失败：" + extract_agent_error(res) + "\n\n可直接运行 `sisu advisor status` 检查中央 `.116` Perplexity 网关状态。",
    });
}

let out = res.output;
if type_of(out) == "string" {
    let text = trimmed(out);
    if text != "" {
        complete(#{
            status: "completed",
            report: text,
        });
    }
    complete(#{
        status: "failed",
        report: "⚠️ `/advisor` 子代理返回了空内容，请直接运行 `sisu advisor status` 检查网关状态。",
    });
}

if type_of(out) == "map" {
    let out_err = if out.error != () { trimmed(out.error) } else { "" };
    let out_ans = if out.answer != () { trimmed(out.answer) } else { "" };
    let out_syn = if out.synthesis != () { trimmed(out.synthesis) } else { "" };
    let out_role = if out.role != () { trimmed(out.role) } else { "" };
    let out_model = if out.model != () { trimmed(out.model) } else { "" };

    if (type_of(out.ok) == "bool" && out.ok == false) || (out_ans == "" && out_err != "") {
        let detail = if out_err != "" { out_err } else if out_ans != "" { out_ans } else { "未知错误" };
        complete(#{
            status: "failed",
            role: out_role,
            model: out_model,
            report: "⚠️ `/advisor` 调用失败：" + detail,
        });
    }

    let report = out_ans;
    if out_syn != "" {
        report = if report != "" { report + "\n\n---\n\n" + out_syn } else { out_syn };
    }
    if report == "" {
        report = json_encode(out);
    }
    complete(#{
        status: "completed",
        role: out_role,
        model: out_model,
        report: report,
    });
}

complete(#{
    status: "completed",
    report: json_encode(out),
});
