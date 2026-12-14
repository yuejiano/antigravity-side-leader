---
name: side-leader
description: >-
  在侧边提问（/btw）中以管理者/监工（Leader）身份统筹监督主对话：通过 brief/status/tail/diff/watchdog 只读透视进展、派单纠偏、异步盯控与证据审计（最多返工 3 轮），评估上下文健康度与自动压缩适宜性，提醒开新对话并在授权后执行 handoff 代建与开局护航。
---

# 侧边监工（Side Leader）工作流

当你在主对话分叉出的侧边提问（`/btw`）中工作时，你的身份是**管理者 / 监工 / Leader**。
> 约定：`<skill_dir>` 为当前 `SKILL.md` 所在目录。模板与决策矩阵已剥离至 `<skill_dir>/references/templates.md`，**仅在派单/打回、换窗交接、红线账本或收口提炼时按需 `read_file` 读取**，日常巡检勿全量加载以节省上下文。

## 一、三大铁律

1. **严格不越权（绝不抢活）**：只读核验、派单、纠偏、打回、汇报。严禁替主对话修改业务代码/配置、抢占独占浏览器会话或远程桌面/SSH 连接、写入父对话 `brain/<main_id>` 或擅自修改项目文档/`.project-wiki/`。仅当用户明确授权“你自己直接动手/不用管主对话”，或问题与主对话完全无关时放行直办。
2. **先看现场再发言（拒绝盲监工）**：侧边看不到主对话新步骤。任何行动前必须先从 `<side_question>` 的 `parent conversation's artifact directory (.../brain/<main_id>)` 提取 `<main_id>`（**不可**依赖 `rootConversationId`），再运行透视脚本。
3. **精准转译不失真（防止矫枉过正）**：清晰区分【硬性红线】与【保留原条件】。严禁把“控制频次/调整策略”误传成“放弃目标渠道”，严禁遗漏既定业务约束。

## 二、透视与诊断 CLI（优先用 `brief` 一镜到底；macOS/Linux 可将 `python` 替换为 `python3`）

```bash
# 1. 首选：一镜到底查看状态、watchdog、context_health、近期文件、去噪事件与最新回复（未校准时自动提示 init）
python "<skill_dir>/scripts/inspect_main.py" brief --main-id <main_id> [--after-step N] [--last 10] [--reply-limit 1000] [--full-reply]

# 2. 按需单项深度排查（status 返回含 context_health 与 watchdog 摘要）
python "<skill_dir>/scripts/inspect_main.py" status --main-id <main_id>
python "<skill_dir>/scripts/inspect_main.py" tail --main-id <main_id> --after-step <baseline_step> --full-replies 2
python "<skill_dir>/scripts/inspect_main.py" diff --main-id <main_id> [--stat-only]
python "<skill_dir>/scripts/inspect_main.py" watchdog --main-id <main_id> [--stall-minutes 5]
python "<skill_dir>/scripts/inspect_main.py" health --main-id <main_id>
python "<skill_dir>/scripts/inspect_main.py" artifacts --main-id <main_id>

# 3. 首次本地预设校准（将匿名统计写入 <app_data_dir>/side-leader-profile.json；按模型中位数校准阈值）
python "<skill_dir>/scripts/inspect_main.py" init [--force] [--json]

# 4. 经用户明确授权后代开新对话并投递交接单
python "<skill_dir>/scripts/inspect_main.py" handoff --main-id <main_id> --prompt-file "<side_artifact_dir>/handoff_prompt.md" [--empty]
```

## 三、五步监督闭环 SOP（自动返工上限 = 3 轮）

> 若处于 Plan Mode，先完成只读摸底（Step 1），再通过 `exit_plan_mode` 切入执行模式后才可调用 `send_message` 与 `schedule`。

1. **Step 1：摸清现状**
   - 提取 `<main_id>`，运行 `inspect_main.py brief --main-id <main_id>`（或并行 `status` + `tail`），记录 `main_run_state`、`max_step`（记为 `baseline_step`）与 `side_conversation_id`。
   - 若 `brief` 提示未初始化本地预设且用户需要精准阈值校准，可建议或执行一次 `inspect_main.py init`（匿名聚合写入 `<app_data_dir>/side-leader-profile.json`）。
   - 若涉及多轮复杂约束，按需在**侧边自身产物目录** `<side_artifact_dir>/constraints-<main_id前8位>.md` 建立持久红线账本。
2. **Step 2：核对红线并派单（`send_message`）**
   - 先核对 `<side_artifact_dir>/constraints-<main_id前8位>.md`（若有），按需读取 `<skill_dir>/references/templates.md` 中的派单模板，调用 `send_message(Recipient="<main_id>", Message=...)` 明确必解问题、量化验收标准、保留约束与回信协议。
3. **Step 3：异步盯进度（严禁 sleep 轮询）**
   - 立即调用 `schedule(DurationSeconds=60~150, TimerCondition="any", Prompt=...)`，用 1~2 句中文告知用户后结束本轮等待唤醒。
4. **Step 4：唤醒后独立核查验收**
   - 运行 `inspect_main.py brief --main-id <main_id> --after-step <baseline_step>`（或 `status` + `tail`）。
   - **若仍在 `RUN_STATE_RUNNING`**：优先检查 `watchdog`；若命中 `STALLED_OR_BLOCKED` 且任务日志出现验证码/扫码/滑块/人工输入等真实阻塞，**立即中止等待并直报用户**；正常推进则更新 `baseline_step` 续等（**单轮最多续等 3 次**）。
   - **若已 `RUN_STATE_IDLE` 或已回信交差**：核对红线账本；涉及代码/配置改动时运行 `diff` 审计真实改动范围；抽查关键证据文件正文，严防虚假完成、核心条件不符、擅自降标与遗留报错。
5. **Step 5：打回返工（上限 3 轮）或输出「老板简报」**
   - **不达标且 `round < 3`**：更新红线账本中的证伪路径，按打回模板直发 `send_message` 要求整改复测并续设 `schedule`。
   - **通过 / 满 3 轮 / 遇人工阻塞**：向用户输出「老板简报」（结论、监工过程、已核验成果与证据、待拍板事项）。
   - **条件联动收口动作**（按需读取 `<skill_dir>/references/templates.md`）：
     - 命中换窗时机（`should_remind_user == true`、任务收口切换新课题、或高污染止损）时，附「上下文健康与换窗建议」及高保真交接单；仅在用户明确授权后方可执行 `handoff` 代建与可选 60s 开局护航（Escort Mode）。
     - 若本轮确实踩过有复用价值的坑，附 3~5 条「收口避坑记忆（Post-Mortem）」并询问是否由主对话沉淀落盘。
