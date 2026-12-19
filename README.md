# 侧边督导 (Side Leader)

将 Antigravity 的**侧边提问（`/btw`）**默认变成你的**管理者 / 督导 / Leader**：只读透视主对话状态与日志、变更审计、停滞阻塞主动诊断、向主对话下达结构化派单与纠偏指令、异步定时盯进度、独立核验证据，并在不达标时自动打回主对话返工（最多 3 轮）。

---

## 🤖 丢给 Antigravity 一键安装（零手动配置）

新建一个 Antigravity 对话，直接把下面这句话发给它即可全自动完成安装与本地校准：

```text
请帮我安装并初始化这个 Antigravity 插件：https://github.com/yuejiano/antigravity-side-leader
```

<details>
<summary>📋 给 AI Agent / 手动用户的 3 步安装指引（Windows PowerShell & macOS / Linux）</summary>

### 1. 克隆或更新仓库到本地插件目录

**Windows (PowerShell):**
```powershell
$target = "$env:USERPROFILE\.gemini\config\plugins\side-leader"
if (Test-Path "$target\.git") { git -C $target pull } else { git clone https://github.com/yuejiano/antigravity-side-leader.git $target }
```

**macOS / Linux (Bash / Zsh):**
```bash
target="$HOME/.gemini/config/plugins/side-leader"
if [ -d "$target/.git" ]; then git -C "$target" pull; else git clone https://github.com/yuejiano/antigravity-side-leader.git "$target"; fi
```

### 2. 在 IDE 中启用插件

打开 Antigravity IDE 的 **Plugins Manager**，确认启用 **`side-leader`（侧边督导）**。

### 3. 运行本地历史只读校准（生成匿名预设）

**Windows (PowerShell):**
```powershell
python -B "$env:USERPROFILE\.gemini\config\plugins\side-leader\skills\side-leader\scripts\inspect_main.py" init
```

**macOS / Linux (Bash / Zsh):**
```bash
python3 -B "$HOME/.gemini/config/plugins/side-leader/skills/side-leader/scripts/inspect_main.py" init
```

</details>

---

## 核心特性

- **通俗「任务汇报」与去术语表达**：面向用户的所有回复（日常巡检、中途播报、换窗建议与最终收口）统一使用「任务汇报」，固定聚焦**结果、上下文、建议做法**三大重心，默认屏蔽内部状态词、工程术语与督导流水账；技术细节与避坑经验仅在用户追问或确认沉淀时按需展开。
- **双车道分流与渐进式披露**：`rules/AGENTS.md`（≤12 行）常驻极简；`SKILL.md` 明确区分**轻量只读巡检车道**（只看现场答复，严禁打扰主对话）与**托管纠偏督导车道**（Step 1→5 闭环，正常运行中不盲目插话）；大段模板与决策矩阵抽离至 `references/templates.md` 按需加载。
- **一镜到底 `brief` 命令**：单次调用紧凑汇总 `MAIN/RUN_STATE/MAX_STEP`、`watchdog`、`context_health`、近期涉及文件（最多 10 个）、去噪高信号事件与最新助手回复预览（`annotations.title` 为空时自动兜底 `state.summary`）；支持 `--sent-after-step` 单命令直接快检 IDLE 主对话是否未被唤醒。
- **本地历史首次校准 `init`**：纯本地只读扫描历史日志（支持 `--max-conversations` 默认按最近修改扫前 100 个主对话，`0` 不限），将匿名聚合统计（按模型校准自动压缩阈值中位数、推荐 `handoff` 模型档位、常用外部活状态工具、正常编辑频次基线、工作流语言/Git/Wiki 特征）写入 `<app_data_dir>/side-leader-profile.json`，绝不污染插件源码或泄露对话隐私。
- **多仓库变更审计（`diff`）与精准看门狗（`watchdog`）**：`diff` 支持多 Git 仓库聚合、`--after-step` 过滤、主对话触碰清单与脏工作区隔离（含 Untracked 新建文件标注，非 Git 目录优雅降级）；`watchdog` 综合后台未完成任务日志活跃度（`ACTIVE_BACKGROUND_TASK`）、子代理运行态（`WAITING_SUBAGENT`）、末尾 `ask_question`/`RequestFeedback` 人工阻塞、IDLE 主对话 `send_message` 未唤醒快检（`IDLE_NOT_AWAKENED`），并严格排除布尔 `false` 与中文否定短语误报。
- **上下文健康评估、带侧栏换窗代建与自动接班托管**：结合模型阈值与无双倍计分、免疫云端瞬态 503/429 API 重试的污染风险研判继续自动压缩或开新对话；经用户授权后通过 `handoff` 一键代建新会话并投递交接单（原会话为 Orchestrator 双模型时自动走 `StartCascade` 通道并向主/侧同步透传 `planExecute` 与规划/执行模型配置，单模型或显式 `--model` 时走 `CreateConversation`，失败自动优雅降级至规划强模型），支持 `--with-side` 同步挂载侧栏督导会话、`--constraints-file` 自动传承红线账本；派发交接单（非 `--empty`）时默认自动向新侧边投递接班指令，无缝接续全自动托管督导（支持 `--no-side-prompt` 仅挂空侧栏，失败时自动优雅降级），并兼容旧侧边 60 秒开局护航（Escort Mode）。
- **真定时防幻觉、持久红线账本与零依赖回归单测**：按主对话在侧边产物目录隔离维护 `constraints-<main_id前8位>.md`；20s 唤醒探测后强制真调用 `schedule` 才能声明已设定时（活跃推进单轮最多续等 5 次）；大任务收口时条件式提炼避坑记忆；内置纯标准库 `tests/test_inspect_main.py` 回归单测套件。
- **严守边界不抢活**：绝不替主对话修改业务代码/配置、抢占独占浏览器或远程桌面/SSH 连接、写入父对话目录或擅自修改项目文档。

## 常用 `/btw` 话术示例

- *“用 `brief` 帮我看看主对话现在的进度和输出，有没有漏项？”*
- *“用 `diff` 和 `watchdog` 审计一下主对话到底改了哪些文件、有没有卡死？”*
- *“评估主对话现在的上下文健康度，适不适合继续自动压缩，还是该开新对话了？”*
- *“帮我监督主对话把这个问题彻底解决，验收通过再向我汇报。”*

## 放行口令（跳过督导直接动手）

虽然侧边提问默认启用督导模式，但在以下情况会自动放行由侧边直接处理：
- 你在侧边明确说：**“你自己直接动手”**、**“你来改”**、**“顺手帮我做了”**、**“不用管主对话”**。
- 你问的是与主对话当前任务完全无关的独立小事或纯知识问题。

## 插件结构

```text
side-leader/
├── .gitignore
├── LICENSE                                # MIT License
├── plugin.json
├── README.md
├── rules/
│   └── AGENTS.md                          # 极简常驻规则（仅在侧边提问生效）
└── skills/
    └── side-leader/
        ├── SKILL.md                       # 核心督导 SOP、双车道分流与命令速查
        ├── references/
        │   └── templates.md               # 按需加载：任务汇报/派单/换窗/账本/避坑模板
        └── scripts/
            └── inspect_main.py            # 主对话透视/校准/审计/诊断/代建 CLI
└── tests/
    └── test_inspect_main.py               # 纯标准库回归单元测试套件
```
