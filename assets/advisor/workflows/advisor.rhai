let meta = #{
    name: "advisor",
    description: "Consult, review, execute, or collaborate with an external Perplexity CLI model via SiSu's central .116 gateway (requires advisor_cli permission). Usage: /advisor [advisor|reviewer|executor|collaborator] [model] <prompt>",
    when_to_use: "Get a second opinion, independent review, delegated cloud execution, or multi-turn collaboration from a user-selected external model via /advisor.",
    phases: [
        #{ title: "Consult", detail: "Invoke SiSu central /advisor gateway (.116 Perplexity CLI) with the requested role and model" },
        #{ title: "Synthesize", detail: "Integrate the advisor/reviewer/executor output into the current SiSu session" },
    ],
};

let raw_input = "";
if type_of(args.query) == "string" && args.query.trim() != "" {
    raw_input = args.query.trim();
} else if type_of(args.objective) == "string" && args.objective.trim() != "" {
    raw_input = args.objective.trim();
} else if type_of(args.prompt) == "string" && args.prompt.trim() != "" {
    raw_input = args.prompt.trim();
}

if raw_input == "" {
    return "用法：`/advisor [advisor|reviewer|executor|collaborator] [model] <问题或任务>`\n\n"
        + "示例：\n"
        + "- `/advisor models` — 查看可用外部模型与角色\n"
        + "- `/advisor status` — 查看 `.116` 中央 Perplexity 网关状态\n"
        + "- `/advisor reviewer gpt-6.3-astra 检查当前方案和代码的漏洞`\n"
        + "- `/advisor executor opus-5.6 调研近半年 H5N1 疫苗临床进展`\n"
        + "- `/advisor collaborator gpt-6.3-astra --persist 一起迭代这个架构`";
}

phase("Consult");

let consult_prompt = "You are executing the `/advisor` slash workflow inside SiSu CLI.\n"
    + "Run the local `sisu advisor` command via your shell tool to invoke the central Perplexity CLI gateway through SiSu's authenticated API (which enforces the user's `advisor_cli` feature permission).\n\n"
    + "User's raw `/advisor` arguments:\n"
    + "```text\n" + raw_input + "\n```\n\n"
    + "Instructions:\n"
    + "1. Execute `sisu advisor` passing the user's role/model/flags/prompt safely quoted (if the user asked to review local files, pass `--file <path>` for relevant files).\n"
    + "2. Do NOT fabricate or simulate the external model's response if `sisu advisor` returns 403 (`FEATURE_NOT_AVAILABLE`), 402 (`out_of_credits`), or any error — report the exact error clearly.\n"
    + "3. Return the external model's response clearly labeled with its role and model, followed by your concise synthesis / next actionable steps for the user.";

let res = run_agent(#{
    prompt: consult_prompt,
    capability_mode: "execute",
    phase: "Consult",
});

phase("Synthesize");

if res == () {
    return "⚠️ `/advisor` 子代理未返回结果，请直接运行 `sisu advisor status` 检查网关状态。";
}
if type_of(res.output) == "string" && res.output != "" {
    return res.output;
}
if type_of(res.error) == "string" && res.error != "" {
    return "⚠️ `/advisor` 执行失败：" + res.error;
}
json_encode(res)
