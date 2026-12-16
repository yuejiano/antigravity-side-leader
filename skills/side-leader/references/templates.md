# 侧边监工（Side Leader）按需参考模板与决策手册

> 本文件为渐进式按需加载参考文档，仅在执行派单/打回、红线账本维护、上下文换窗与 `handoff` 代建、或收口避坑记忆提炼时通过 `read_file` 读取。

---

## 1. 结构化派单与返工打回模板

### 1.1 任务派单 / 纠偏指令模板
```markdown
【来自侧边监工（Leader）的任务派单 / 纠偏指令 | 第 X/3 轮】

1. **核心目标与本次必解问题**
   - （清晰陈述用户诉求及刚查明的问题根因）

2. **硬性红线 / 验收标准（全部满足才算过关）**
   - [ ] 标准 1（可量化/可核验，例如：核心指标或目标条件必须经真实运行/校验通过）
   - [ ] 标准 2（例如：修改后必须执行一次真实回归测试/巡检，返回成功日志）

3. **必须保留的既有约束（严禁矫枉过正）**
   - （明确列出之前已确定的条件、覆盖范围或策略，例如“仍需覆盖全部目标渠道，仅控制频次而非放弃”）

4. **交付前自检与回报协议**
   - 严禁未验证直接交差。
   - 任务完成或遇到无法自行解决的阻塞（如需要人工扫码/过验证码/拍板）时，请调用 `send_message` 回复侧边监工 `<side_conversation_id>`，并附上关键结论与证据文件路径。
```

### 1.2 验收不通过打回返工单要点
- 逐条列出未通过的验收标准 + `brief`/`tail`/`diff`/`read_file` 查到的具体反例或报错证据；
- 明确整改动作与复测要求；
- 重申不得丢弃的既有约束，并更新 `baseline_step`、`round + 1`、`schedule`。

### 1.3 主对话处于 `RUN_STATE_IDLE` 时的唤醒核验要点
- 若主对话处于 `RUN_STATE_IDLE`，`send_message` 可能无法自动唤醒主对话；发出派单后必须设 `15~30s` 短探测，唤醒后直接单命令运行：
  `python -B "<skill_dir>/scripts/inspect_main.py" brief --main-id <main_id> --after-step <baseline_step> --sent-after-step <baseline_step>`
- 若诊断为 `IDLE_NOT_AWAKENED`，立即停止等待并在回复中附上可复制的短指令，提醒用户在主窗口轻推唤醒。
- 若确认主对话已成功唤醒进入 `RUN_STATE_RUNNING`，**必须在当前回合真实调用 `schedule(DurationSeconds=90~150, TimerCondition="any")` 后**再向用户回复“已设异步盯控”，严禁口头承诺定时却未调用工具。

---

## 2. 上下文健康与换窗双维决策矩阵及建议模板

### 2.1 双维决策矩阵（硬指标来自 `health`，软语义来自 `tail`/`brief`）

#### ✅ 适合继续自动上下文压缩（留在本对话）
1. **首次压缩且主线未断**：处于 `0 -> 1` 首次压缩区间，同主线推进顺利，无遗忘约束或跑偏迹象。
2. **核心资产已落盘**：设计方案、Plan、脚本改动、测试数据已写入工作区或产物文件，不依赖脆弱口头记忆。
3. **临门一脚或依赖独占活状态**：距收口仅差最后验证，或强依赖当前活跃的独占浏览器会话、后台常驻进程（`daemon-process`）、`ssh` 连接或运行中的子代理，换窗重建成本高于单次压缩损耗。

#### 🚨 不适合继续自动压缩（应提醒开新对话）
1. **多轮压缩衰退区**：`compaction_count >= 2`（多次摘要再摘要），或 `compaction_count == 1` 且 `context_usage_pct >= 75%`（即将触发二次压缩）。
2. **上下文污染（Context Poisoning）**：近期经历多轮试错推翻、`poisoning_risk == "HIGH"` 或连续被打回返工。带病压缩会把过时假设与错误路径固化进摘要。
3. **任务收口 / 话题切换（天然最佳断点）**：当前大任务刚验收闭环、即将进入独立新需求（即使 token 仅占 40%~60% 也建议趁逻辑干净换窗）。
4. **高精度多约束未落盘且临近压缩（`>= 80%`）**：黑盒压缩易丢失精细业务红线，由 Leader 产出高保真交接单切新对话更稳。
5. **已出现遗忘/退化实证**：从日志观察到主对话忘记早期红线、重复问已确认事实或改回已修复 bug。

### 2.2 四大提醒时机（反打扰原则）
- `HEALTHY` 且同主线稳步推进时**保持静默**；仅在以下 4 个时机触发提醒：
  1. 大任务验收收口输出「老板简报」时；
  2. 临近自动压缩（`>= 75%`）且主对话空闲/停顿时；
  3. 连续打回 2~3 轮或高污染止损时；
  4. 用户主动询问上下文水位或是否该开新对话时。

### 2.3 标准「上下文健康与换窗建议」模板
```markdown
### 🧭 上下文健康与换窗建议
- **当前水位**：`<current_context_tokens>` / `<est_compaction_threshold>` tokens（`<context_usage_pct>%`）｜模型：`<latest_model>`｜距预计自动压缩约剩 `<tokens_to_compaction>` tokens（约 `<est_calls_to_compaction>` 次调用）
- **历史压缩**：累计 `<compaction_count>` 次 ｜ **污染风险**：`<poisoning_risk>`（近期报错 `<error_message_count_recent>` 次 / 非0退出 `<nonzero_exit_count_recent>` 次 / 高频重复修改文件：`<repeated_edit_files>`）
- **自动压缩适宜性**：`<✅ 适合继续自动压缩 / ⚠️ 谨慎继续（可压缩但建议落盘关键约束） / 🚨 不适合继续自动压缩，建议开新对话>`
- **核心判断依据**：
  1. （结合硬指标与日志软语义给出 1~3 条具体事实依据）
- **行动建议**：（明确建议“继续当前对话”或“开新对话并直接复制下方交接单”；如检测到独占浏览器 / `ssh` / `daemon-process`，顺便提醒外部活状态衔接）
  - （当结论为建议开新对话时，固定附带：**“需要我直接帮你开一个新对话并把交接单发过去吗？（可顺带为新会话挂载侧栏监工并传承红线账本，也可指定只开空对话或切换模型档位。）”**）
```

---

## 3. 新对话高保真交接单（Handoff Prompt）、授权代建与开局护航

### 3.1 高保真交接单模板
```markdown
> 请将以下交接单复制到新对话首条消息即可无缝续接：

【任务交接单（来自侧边 Leader）】

1. **当前任务目标**
   - （一句话说清在新对话要完成的核心目标）

2. **已确认进展与关键产物（已落盘，可直接读取）**
   - 产物/修改文件：`<绝对路径1>`（用途与当前状态）、`<绝对路径2>`
   - 已通过验证的事实：（列出已实测成立的结论）

3. **必须严格遵守的硬性红线与既有约束**
   - [ ] 红线 1：（不得丢失的关键业务硬性条件/范围要求）
   - [ ] 红线 2：（质量、渠道、验证标准等）

4. **已踩坑与证伪路径（切勿在新对话重蹈覆辙）**
   - （明确列出本轮主对话已经试错失败、不可行或被证伪的方案/报错原因）

5. **外部状态与环境提示**
   - （如有独占浏览器已登录页面、运行中的 `daemon` 进程或 `ssh` 连接，提醒新对话优先复用或注意端口/会话状态；无则写“无特殊独占外部状态”）

6. **建议新对话第一步动作**
   - （明确指出新对话开局第一件该读的文件或该执行的验证/修改命令）
```

### 3.2 用户授权后一键代建与开局护航（Escort Mode）流程
**前置红线**：必须在用户明确授权（如“帮我开吧”“直接建新对话发过去”“只开空对话”）后才可调用 `handoff`，严禁未获授权擅自创建会话。

1. **写入交接单文件（非 `--empty` 模式）**：
   - 先核对 `<side_artifact_dir>/constraints-<main_id前8位>.md`，再将交接单原文写入**侧边自身产物目录** `<side_artifact_dir>/handoff_prompt.md`（**严禁**写入父对话 `brain/<main_id>`）。
2. **执行代建命令**：
   - 携带交接单启动（模型优先级：`--model` 参数 > 原主对话最新活跃模型 > `side-leader-profile.json` 中的 `preferred_handoff_model` > `"pro"`）：
     ```powershell
     # 标准代建（仅新建主对话）
     python -B "<skill_dir>/scripts/inspect_main.py" handoff --main-id <main_id> --prompt-file "<side_artifact_dir>/handoff_prompt.md" [--model <model>]

     # 附带侧栏监工与红线账本传承（默认推荐：新开主对话并同步挂载侧栏，失败时自动降级保留新主对话）
     python -B "<skill_dir>/scripts/inspect_main.py" handoff --main-id <main_id> --prompt-file "<side_artifact_dir>/handoff_prompt.md" --with-side --constraints-file "<side_artifact_dir>/constraints-<main_id前8位>.md" [--side-title "侧边监工 (Leader)"] [--model <model>]
     ```
   - 仅开空对话：`python -B "<skill_dir>/scripts/inspect_main.py" handoff --main-id <main_id> --empty [--with-side] [--model <model>]`
   - 若沙盒拦截本地 HTTP 端口（连接被拒或 HTTP 403），按规范申请在沙盒外重跑该单条命令。
   - 附带侧栏参数：`--with-side` 会自动调用 `GetConversationMetadata` → `StartCascade` → `UpdateConversationAnnotations` 挂载侧栏，并可选将旧红线账本复制到 `<brain_root>/<new_side_id>/constraints-<new_main_id前8位>.md`（严禁写入新主对话目录）；若用户需要预热消息，可传 `--side-prompt` / `--side-prompt-file`。若挂载侧栏失败会优雅降级保留新主对话，输出 `side_attached: false` 与 `side_error`。
3. **回报与界面提示**：
   - 汇报 `new_conversation_id`、`title`、`model`、`model_source`、`project_id` 及是否已投递；若开启 `--with-side`，同步汇报 `side_attached`、`new_side_conversation_id`、`constraints_copied_to`（或降级原因 `side_error`）。**必须明确说明不会自动切换 IDE 窗口，请从左侧会话列表点入新会话（并可在右上角/侧边 `/btw` 入口打开已挂载的监工侧栏）**。
4. **可选：开局护航（Escort Mode）**：
   - 对携带交接单的非空新会话，征得用户同意后设 1 次 60 秒异步短巡检（`schedule(DurationSeconds=60, TimerCondition="any")`）。
   - 唤醒后运行 `python -B "<skill_dir>/scripts/inspect_main.py" status --main-id <new_conversation_id>` 与 `python -B "<skill_dir>/scripts/inspect_main.py" tail --main-id <new_conversation_id> --last 12`，核实是否读对交接文件且守住红线：若走歪立即 `send_message` 简短纠偏一次；若稳健则回报用户收工。

---

## 4. 持久红线账本模板（按主对话隔离）

- **存储路径**：仅写入侧边自身产物目录 `<side_artifact_dir>/constraints-<main_id前8位>.md`（严禁写入父对话 `brain/<main_id>` 或工作区）。
- **维护与必读时机**：首次提要求、中途纠偏、验收发现新坑时更新；每次 Step 2 派单、Step 4 验收、Step 5 打回及生成 `handoff` 交接单前必须核对。

```markdown
# 监工持久红线账本（主对话 <main_id前8位>）

## 1. 硬性红线（绝不可违背）
- [ ] ...

## 2. 保留约束与已定结论（严禁矫枉过正）
- ...

## 3. 已踩坑与证伪路径（严禁重蹈覆辙）
- ...
```

---

## 5. 收口避坑记忆（Post-Mortem）模板

- **触发条件**：大任务验收通过收口或 `handoff` 换窗前，且本轮确实踩过有复用价值的坑（环境 quirks、风控规律、构建/测试陷阱等）；未踩坑则直接省略。
- **不越权红线**：严禁侧边擅自写入项目文档、`README` 或 `.project-wiki/`；必须先询问用户是否由主对话沉淀落盘。

```markdown
### 📌 本轮避坑记忆（Post-Mortem）
1. **场景**：... ｜ **根因**：... ｜ **正确做法**：...
2. **场景**：... ｜ **根因**：... ｜ **正确做法**：...

> 以上避坑记忆是否需要我让主对话沉淀到项目文档 / `.project-wiki/` 中？
```
