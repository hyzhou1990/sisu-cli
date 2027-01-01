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

fn answer_body(s) {
    let text = trimmed(s);
    if text.starts_with("[advisor ·") {
        let nl = text.index_of("\n");
        text = if nl < 0 { "" } else { trimmed(text.sub_string(nl + 1)) };
    }
    text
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
    + "Do not call `todo_write` or exploratory commands. Safely shell-quote all user arguments.\n\n"
    + "User's raw `/advisor` arguments (JSON string):\n"
    + "<user-advisor-args-json>\n" + json_encode(raw_input) + "\n</user-advisor-args-json>\n\n"
    + "Instructions:\n"
    + "1. Attach every `@path` with `--file`, even without a review request. Stop at the real filename: `3_Generate.ipynb的做法` becomes `3_Generate.ipynb`. Use \"$HOME/...\" rather than a quoted `~`.\n"
    + "2. Pass any model named in natural language with `--model`: `gemini 4Neon` means `gemini-neon`. If unclear, you may call `sisu advisor models` once first. Never silently use the default.\n"
    + "3. Keep the user's request verbatim in the prompt.\n"
    + "4. Run `sisu advisor` once and wait for it to finish. Never retry: retries can bill twice.\n"
    + "5. A non-zero exit, or exit 0 with an empty response or only a header or footer, means `ok: false`. Put the exact output in `error` and leave `answer` empty. Never fabricate a response.\n"
    + "6. On success set `ok: true` and copy the full answer into `answer` without summarizing it. Put commentary only in `synthesis`.";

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

let failure_prefix = "/advisor failed: ";
if res == () || res.success != true {
    complete(#{
        status: "failed",
        report: failure_prefix + extract_agent_error(res) + "\n\n可直接运行 `sisu advisor status` 检查中央 `.116` Perplexity 网关状态。",
    });
}

let out = res.output;
let empty_answer = "外部模型未返回正文（仅有标头或空响应），本次未生成可用结果。";
if type_of(out) == "string" {
    if answer_body(out) != "" {
        complete(#{
            status: "completed",
            report: trimmed(out),
        });
    }
}

if type_of(out) == "map" {
    if type_of(out.ok) == "bool" && out.ok == true && answer_body(out.answer) != "" {
        let report = trimmed(out.answer);
        let synthesis = trimmed(out.synthesis);
        if synthesis != "" {
            report += "\n\n---\n\n" + synthesis;
        }
        complete(#{
            status: "completed",
            role: trimmed(out.role),
            model: trimmed(out.model),
            report: report,
        });
    }
    let detail = if trimmed(out.error) != "" { out.error } else { empty_answer };
    complete(#{
        status: "failed",
        role: trimmed(out.role),
        model: trimmed(out.model),
        report: failure_prefix + detail,
    });
}

complete(#{
    status: "failed",
    report: failure_prefix + empty_answer,
});
