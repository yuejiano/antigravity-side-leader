#!/usr/bin/env python3
"""只读透视主对话状态、增量日志、最新回复与产物清单的 CLI 工具。"""

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple


def configure_utf8_stdio() -> None:
    """在 Windows 下强制以 UTF-8 输出，避免中文乱码。"""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def truncate_text(text: str, limit: int, compact: bool = False) -> str:
    """按字符数安全截断文本。"""
    if len(text) <= limit:
        return text
    if compact:
        return text[: max(0, limit - 3)] + "..."
    return text[:limit] + f"... [truncated {len(text) - limit} chars]"


def parse_source_metadata(raw: str) -> Dict[str, Any]:
    """安全解析 ANTIGRAVITY_SOURCE_METADATA 环境变量。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


SIDE_QUESTION_HINT = (
    "检测到当前查询目标为侧边提问轨迹（CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION）。"
    "真实 /btw 环境中 ANTIGRAVITY_SOURCE_METADATA.rootConversationId 指向侧边自身，"
    "请从系统注入的 <side_question> 上下文中的 parent conversation's artifact directory "
    "(.../brain/<main_id>) 提取父对话 ID，并在命令中显式传入 --main-id <main_id>。"
)


def is_side_trajectory_error(rpc_data: Dict[str, Any]) -> bool:
    """判断 GetConversation 返回是否命中侧边提问轨迹错误。"""
    if not isinstance(rpc_data, dict):
        return False
    combined = f"{rpc_data.get('error', '')} {rpc_data.get('detail', '')}".upper()
    return "CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION" in combined


def resolve_context(main_id_arg: Optional[str]) -> Dict[str, Any]:
    """解析当前侧边会话、主会话 ID 与 brain 根目录。"""
    side_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    meta = parse_source_metadata(os.environ.get("ANTIGRAVITY_SOURCE_METADATA", ""))
    root_id = str(meta.get("rootConversationId") or "").strip()
    meta_conv_id = str(meta.get("conversationId") or "").strip()

    main_id = (main_id_arg or root_id or side_id or meta_conv_id).strip()
    is_side_chat = bool(
        (main_id and side_id and main_id != side_id)
        or (root_id and side_id and root_id != side_id)
    )

    default_app_data = os.path.expanduser("~/.gemini/antigravity")
    app_data_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip() or default_app_data
    app_data_dir = os.path.normpath(app_data_dir)
    brain_root = os.path.join(app_data_dir, "brain")

    return {
        "side_conversation_id": side_id,
        "root_conversation_id": root_id,
        "main_conversation_id": main_id,
        "is_side_chat": is_side_chat,
        "app_data_dir": app_data_dir,
        "brain_root": brain_root,
    }


def _post_rpc_json(service_name: str, method: str, body: Dict[str, Any], timeout: int = 10) -> Dict[str, Any]:
    """调用本地 Antigravity Connect HTTP+JSON 服务接口。"""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        return {"error": "missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN"}

    url = f"http://{addr}/{service_name}/{method}"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": token,
    }
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"error": "unexpected RPC response"}
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return {"error": f"HTTP {exc.code}: {exc.reason}", "detail": body_text}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def call_conversation_service(method: str, body: Dict[str, Any], timeout: int = 10) -> Dict[str, Any]:
    """调用本地 Antigravity ConversationService HTTP+JSON 接口。"""
    return _post_rpc_json("product.v1.ConversationService", method, body, timeout=timeout)


def call_language_server_service(method: str, body: Dict[str, Any], timeout: int = 10) -> Dict[str, Any]:
    """调用本地 Antigravity LanguageServerService HTTP+JSON 接口。"""
    return _post_rpc_json("exa.language_server_pb.LanguageServerService", method, body, timeout=timeout)


def fetch_conversation_state(conv_id: str) -> Dict[str, Any]:
    """调用 ConversationService/GetConversation 获取主对话实时状态。"""
    if not conv_id:
        return {"error": "empty conversation_id"}
    return call_conversation_service("GetConversation", {"conversationId": conv_id}, timeout=8)


def find_transcript_path(brain_root: str, main_id: str) -> Optional[str]:
    """优先定位 transcript_full.jsonl，缺失时回退到 transcript.jsonl。"""
    if not main_id:
        return None
    logs_dir = os.path.join(brain_root, main_id, ".system_generated", "logs")
    for filename in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = os.path.join(logs_dir, filename)
        if os.path.isfile(candidate):
            return candidate
    return None


def load_transcript(transcript_path: Optional[str]) -> Tuple[List[Dict[str, Any]], int]:
    """逐行安全解析 transcript JSONL，返回事件列表与最大 step_index。"""
    if not transcript_path or not os.path.isfile(transcript_path):
        return [], -1

    events: List[Dict[str, Any]] = []
    max_step = -1
    with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            step_idx = obj.get("step_index")
            if isinstance(step_idx, int) and step_idx > max_step:
                max_step = step_idx
            events.append(obj)
    return events, max_step


def extract_reply_text(obj: Dict[str, Any]) -> str:
    """兼容提取助手回复正文（content / text / response）。"""
    for key in ("content", "text", "response"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


DEFAULT_COMPACTION_THRESHOLD = 500_000
PROFILE_FILENAME = "side-leader-profile.json"


def get_profile_path(app_data_dir: str) -> str:
    """返回本地历史校准预设文件路径（严格位于 app_data_dir 根目录，绝不写入插件源码目录）。"""
    return os.path.join(os.path.normpath(app_data_dir), PROFILE_FILENAME)


def load_profile(app_data_dir: str) -> Optional[Dict[str, Any]]:
    """静默读取本地校准预设；缺失或损坏时返回 None。"""
    fp = get_profile_path(app_data_dir)
    if not os.path.isfile(fp):
        return None
    try:
        with open(fp, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def resolve_model_threshold(
    profile: Optional[Dict[str, Any]],
    model_name: str,
    explicit_threshold: Optional[int],
) -> int:
    """按显式参数 -> 模型校准中位数 -> 默认校准值 -> 500000 顺序确定压缩阈值。"""
    if isinstance(explicit_threshold, int) and explicit_threshold > 0:
        return explicit_threshold
    if isinstance(profile, dict):
        model_map = profile.get("model_compaction_thresholds")
        if isinstance(model_map, dict) and model_name:
            entry = model_map.get(model_name)
            if isinstance(entry, dict):
                t_val = entry.get("threshold")
                if isinstance(t_val, int) and t_val > 0:
                    return t_val
            elif isinstance(entry, int) and entry > 0:
                return entry
        default_t = profile.get("default_compaction_threshold")
        if isinstance(default_t, int) and default_t > 0:
            return default_t
    return DEFAULT_COMPACTION_THRESHOLD


def parse_tool_args(raw_args: Any) -> Dict[str, Any]:
    """安全解析 tool_call 的 args 字段为字典。"""
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def get_event_context_tokens(obj: Dict[str, Any]) -> int:
    """安全计算事件对应的上下文 token 占用（input_tokens + cache_read_tokens）。"""
    total = 0
    for key in ("input_tokens", "cache_read_tokens"):
        val = obj.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            total += int(val)
        except (TypeError, ValueError):
            continue
    return max(0, total)


def summarize_tool_call(tc: Dict[str, Any]) -> Tuple[str, List[str]]:
    """格式化单个 tool_call 摘要，并提取涉及的文件路径。"""
    name = str(tc.get("name") or "unknown_tool")
    args_dict = parse_tool_args(tc.get("args"))

    touched_files: List[str] = []
    if name in ("write_file", "edit_file", "read_file"):
        for key in ("Path", "path", "TargetFile"):
            p = args_dict.get(key)
            if isinstance(p, str) and p.strip():
                touched_files.append(p.strip().strip('"'))

    key_parts: List[str] = []
    for k in ("Path", "path", "CommandLine", "Recipient", "DurationSeconds", "TimerCondition", "Title", "query"):
        if k in args_dict:
            v = str(args_dict[k]).strip().replace("\r", " ").replace("\n", " ")
            key_parts.append(f"{k}={truncate_text(v, 90)}")
    if not key_parts and args_dict:
        for k, v in list(args_dict.items())[:2]:
            s = str(v).strip().replace("\r", " ").replace("\n", " ")
            key_parts.append(f"{k}={truncate_text(s, 60)}")

    summary = f"{name}({', '.join(key_parts)})" if key_parts else f"{name}()"
    return truncate_text(summary, 180), touched_files


def strip_generic_header(content: str) -> str:
    """剥离 GENERIC 事件中的 Created At / Completed At 头行，提取工具正文。"""
    lines = content.splitlines()
    body_lines = [ln for ln in lines if not ln.startswith(("Created At:", "Completed At:"))]
    return "\n".join(body_lines).strip()


def clean_false_positive_text(text: str) -> str:
    """剥离布尔 false 字段与中文否定短语，避免去噪、污染评分与阻塞检测误报。"""
    if not text:
        return ""
    cleaned = re.sub(
        r'"[A-Za-z0-9_]*blocked[A-Za-z0-9_]*"\s*:\s*false\b',
        "",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'\b[A-Za-z0-9_]*blocked[A-Za-z0-9_]*\s*[:=]\s*false\b',
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'"[A-Za-z0-9_]*captcha[A-Za-z0-9_]*"\s*:\s*false\b',
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r'\b[A-Za-z0-9_]*captcha[A-Za-z0-9_]*\s*[:=]\s*false\b',
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(?:未|无|没有|无需|免|非|不|零)(?:触发|检测到|出现|遇到|存在|需要|命中)?(?:任何)?(?:风控|验证码|滑块|扫码|登录|阻塞|拦截)",
        "",
        cleaned,
    )
    return cleaned


def is_high_signal_generic(content: str, exclude_receipts: bool = False) -> bool:
    """判断 GENERIC 条目是否为需要督导关注的高信号输出（自动过滤纯文件读写回执噪音）。"""
    if not content:
        return False
    body = strip_generic_header(content)
    if not body:
        return False

    # 过滤纯 read_file / edit_file / write_file 正常回执，防止将整段源码或补丁打印进 tail/brief
    if body.startswith(("Showing lines ", "Applied ", "Made ", "Successfully wrote")):
        return False

    raw_low = body.lower()
    if "command exited with code 0" in raw_low:
        # 正常退出码 0 绝不穿透到下方 error_keywords，也不误吞含 command exited with code 0 的拼接文本
        strong_signals = (
            "traceback (most recent call last)",
            "syntaxerror:",
            "typeerror:",
            "valueerror:",
            "exception:",
            "\"blocked\": true",
            "\"status\": \"blocked\"",
        )
        return any(s in raw_low for s in strong_signals)
    if "command exited with code" in raw_low:
        return True

    low = clean_false_positive_text(body).lower()
    error_keywords = (
        "error",
        "traceback",
        "exception",
        "failed",
        "blocked",
        "失败",
        "验证码",
        "验证失败",
        "校验失败",
        "风控",
        "超时",
        "拒绝",
        "未成功",
    )
    if any(k in low for k in error_keywords):
        return True
    if not exclude_receipts:
        receipt_keywords = ("message sent to", "task id")
        if any(k in raw_low for k in receipt_keywords):
            return True
    return False


def is_generic_error_signal(obj: Dict[str, Any]) -> bool:
    """严格判断 GENERIC 事件是否代表真实的报错/失败/阻塞污染（排除 read_file 与普通成功输出）。"""
    if obj.get("error"):
        return True
    content = str(obj.get("content") or "").strip()
    if not content:
        return False

    body = strip_generic_header(content)
    if not body:
        return False

    # 排除单纯的 read_file / edit_file 成功返回，防止源码中出现 error 字样引起误报
    if body.startswith(("Showing lines ", "Applied ", "Made ", "Successfully wrote")):
        return False

    raw_low = body.lower()
    if "command exited with code" in raw_low and "command exited with code 0" not in raw_low:
        return True

    if "command exited with code 0" in raw_low:
        strong_runtime_errors = (
            "traceback (most recent call last)",
            "syntaxerror:",
            "typeerror:",
            "valueerror:",
            "filenotfounderror:",
            "modulenotfounderror:",
            "timeoutexpired",
            "connection refused",
            "\"blocked\": true",
            "\"status\": \"blocked\"",
        )
        return any(k in raw_low for k in strong_runtime_errors)

    # 其他非命令类的工具报错文本（先剥离 false 布尔与中文否定短语再匹配）
    low = clean_false_positive_text(body).lower()
    direct_error_markers = (
        "traceback (most recent call last)",
        "error:",
        "exception:",
        "failed to ",
        "tool call failed",
        "blocked",
        "风控",
        "超时",
        "被拒绝",
    )
    return any(k in low for k in direct_error_markers)


TRANSIENT_API_ERROR_MARKERS: Tuple[str, ...] = (
    "api error (attempt",
    "http 503",
    "code 503",
    "http 429",
    "code 429",
    "no capacity available",
    "resource_exhausted",
    "transport error",
    "service unavailable",
    "temporarily unavailable",
    "overloaded",
    "rate limit exceeded",
)


def is_transient_api_error(obj: Dict[str, Any]) -> bool:
    """识别模型网关/限流瞬态重试错误，避免将其误判为上下文污染。"""
    if not isinstance(obj, dict):
        return False
    combined = f"{obj.get('error') or ''} {obj.get('content') or ''}".lower()
    if not combined.strip():
        return False
    return any(marker in combined for marker in TRANSIENT_API_ERROR_MARKERS)


def format_event(
    obj: Dict[str, Any],
    compact: bool = False,
    side_id: str = "",
) -> Tuple[Optional[str], List[str]]:
    """把单条 transcript 事件格式化为高信噪比摘要行。"""
    ev_type = str(obj.get("type") or "")
    step = obj.get("step_index", "?")
    raw_ts = str(obj.get("created_at") or "")
    ts = raw_ts[5:19] if compact and len(raw_ts) >= 19 else raw_ts[:19]
    touched: List[str] = []

    if ev_type == "USER_INPUT":
        content = str(obj.get("content") or "").strip()
        if compact:
            return f"[{step}] USER ({ts}): {truncate_text(content.replace(chr(10), ' '), 180, compact=True)}", touched
        return f"[{step}] USER_INPUT ({ts}):\n  {truncate_text(content, 500)}", touched

    if ev_type == "CHECKPOINT":
        ctx_tokens = get_event_context_tokens(obj)
        out_tokens = obj.get("output_tokens") or 0
        return (
            f"[{step}] CHECKPOINT (自动上下文压缩) ({ts}): "
            f"pre_or_input={ctx_tokens} tokens | summary_output={out_tokens} tokens"
        ), touched

    if ev_type == "ERROR_MESSAGE":
        err_text = str(obj.get("content") or obj.get("error") or "").strip()
        if compact:
            return f"[{step}] ERROR ({ts}): {truncate_text(err_text.replace(chr(10), ' '), 180, compact=True)}", touched
        return f"[{step}] ERROR_MESSAGE ({ts}):\n  {truncate_text(err_text, 350)}", touched

    if ev_type == "SYSTEM_MESSAGE":
        content = str(obj.get("content") or "").strip()
        # 过滤框架内部 Plan 切换与评审消息，仅保留跨会话消息与后台任务完成通知
        if "[plan review due]" in content or "[plan review]" in content:
            return None, touched
        if "Plan mode is off" in content and "[Message]" not in content:
            return None, touched
        important_markers = ("[Message]", "sender=", "Task id")
        if any(m in content for m in important_markers):
            if compact and side_id and "[Message]" in content and f"sender={side_id}" in content:
                return f"[{step}] SYSTEM_MESSAGE ({ts}): [侧边派单已送达，略]", touched
            if compact:
                cleaned = content.replace(
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system as important information to pay attention to.",
                    "",
                )
                cleaned = cleaned.replace("<SYSTEM_MESSAGE>", "").replace("</SYSTEM_MESSAGE>", "")
                cleaned = re.sub(r"\s+", " ", cleaned).strip()
                return f"[{step}] SYS ({ts}): {truncate_text(cleaned, 220, compact=True)}", touched
            return f"[{step}] SYSTEM_MESSAGE ({ts}):\n  {truncate_text(content, 600)}", touched
        return None, touched

    if ev_type == "PLANNER_RESPONSE":
        parts: List[str] = []
        tcs = obj.get("tool_calls") or []
        if isinstance(tcs, list) and tcs:
            tc_summaries: List[str] = []
            for tc in tcs:
                if isinstance(tc, dict):
                    s, files = summarize_tool_call(tc)
                    tc_summaries.append(s)
                    touched.extend(files)
            if tc_summaries:
                joined_tools = " | ".join(tc_summaries)
                if compact:
                    joined_tools = truncate_text(joined_tools, 120, compact=True)
                parts.append("TOOLS: " + joined_tools)
        reply = extract_reply_text(obj)
        if reply:
            reply_limit = 140 if compact else 300
            parts.append("REPLY_PREVIEW: " + truncate_text(reply.replace("\n", " "), reply_limit, compact=compact))
        if not parts:
            return None, touched
        if compact:
            return f"[{step}] PLANNER ({ts}): " + " ; ".join(parts), touched
        return f"[{step}] PLANNER_RESPONSE ({ts}):\n  " + "\n  ".join(parts), touched

    if ev_type == "GENERIC":
        content = str(obj.get("content") or "").strip()
        if is_high_signal_generic(content):
            if compact:
                body = strip_generic_header(content).replace("\n", " ")
                return f"[{step}] GEN ({ts}): {truncate_text(body, 140, compact=True)}", touched
            return f"[{step}] GENERIC ({ts}):\n  {truncate_text(content, 350)}", touched
        return None, touched

    return None, touched


def count_artifact_files(conv_dir: str) -> int:
    """统计主对话目录下非 .system_generated 的产物文件数量。"""
    if not conv_dir or not os.path.isdir(conv_dir):
        return 0
    count = 0
    try:
        for root, dirs, files in os.walk(conv_dir):
            dirs[:] = [d for d in dirs if d != ".system_generated"]
            count += len(files)
    except OSError:
        return count
    return count


BUILTIN_STATEFUL_TOOLS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("ego-browser", ("ego-browser",)),
    ("playwright", ("playwright",)),
    ("chrome-devtools", ("chrome-devtools", "puppeteer")),
    ("ssh", ("ssh ", "paramiko")),
    ("docker", ("docker ", "docker-compose")),
)


def detect_stateful_tools_in_calls(
    tool_calls: List[Dict[str, Any]],
    extra_tools: Optional[List[str]] = None,
) -> List[str]:
    """扫描 tool_calls，识别独占外部工具或后台常驻进程标签。"""
    tags: List[str] = []
    seen = set()

    def _add(tag: str) -> None:
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)

    builtin_handled = {
        "ego-browser",
        "playwright",
        "chrome-devtools",
        "ssh",
        "docker",
        "browser",
        "daemon-process",
    }
    custom_extras = [
        str(t).strip().lower()
        for t in (extra_tools or [])
        if str(t).strip() and str(t).strip().lower() not in builtin_handled
    ]

    for tc in tool_calls:
        name_low = str(tc.get("name") or "").lower()
        args_dict = parse_tool_args(tc.get("args"))
        cmd_low = str(args_dict.get("CommandLine") or "").lower()

        if name_low == "browser":
            _add("browser")
        for label, needles in BUILTIN_STATEFUL_TOOLS:
            if any(nd in name_low or nd in cmd_low for nd in needles) or (
                label == "ssh" and cmd_low.startswith("ssh")
            ) or (label == "docker" and cmd_low.startswith("docker")):
                _add(label)
        if args_dict.get("IsDaemon") is True:
            _add("daemon-process")

        for ext in custom_extras:
            pat = rf"(?<![a-z0-9_-]){re.escape(ext)}(?![a-z0-9_-])"
            if re.search(pat, name_low) or re.search(pat, cmd_low):
                _add(ext)
    return tags


def analyze_context_health(
    events: List[Dict[str, Any]],
    conv_dir: str,
    threshold: Optional[int] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """评估主对话上下文健康度、自动压缩逼近度、污染风险与换窗建议。"""
    # 1. 扫描所有 CHECKPOINT 与有效 PLANNER_RESPONSE
    checkpoint_indices: List[int] = []
    valid_planner_indices: List[Tuple[int, Dict[str, Any], int]] = []
    max_step = -1
    user_turns_total = 0

    for idx, obj in enumerate(events):
        step_idx = obj.get("step_index")
        if isinstance(step_idx, int) and step_idx > max_step:
            max_step = step_idx
        ev_type = obj.get("type")
        if ev_type == "USER_INPUT":
            user_turns_total += 1
        elif ev_type == "CHECKPOINT":
            checkpoint_indices.append(idx)
        elif ev_type == "PLANNER_RESPONSE":
            ctx_tok = get_event_context_tokens(obj)
            if ctx_tok > 0:
                valid_planner_indices.append((idx, obj, ctx_tok))

    checkpoints: List[Dict[str, Any]] = []
    for cp_idx in checkpoint_indices:
        cp_obj = events[cp_idx]
        pre_tok = 0
        for p_idx, _, p_tok in reversed(valid_planner_indices):
            if p_idx < cp_idx:
                pre_tok = p_tok
                break
        if pre_tok <= 0:
            pre_tok = get_event_context_tokens(cp_obj)

        post_tok: Optional[int] = None
        for p_idx, _, p_tok in valid_planner_indices:
            if p_idx > cp_idx:
                post_tok = p_tok
                break

        out_tok_raw = cp_obj.get("output_tokens")
        try:
            summary_out = int(out_tok_raw) if out_tok_raw is not None else 0
        except (TypeError, ValueError):
            summary_out = 0

        checkpoints.append({
            "step_index": cp_obj.get("step_index"),
            "created_at": str(cp_obj.get("created_at") or ""),
            "pre_compact_tokens": pre_tok,
            "post_compact_tokens": post_tok,
            "summary_output_tokens": summary_out,
        })

    compaction_count = len(checkpoints)
    if checkpoint_indices:
        last_cp_idx = checkpoint_indices[-1]
        cycle_start_idx = last_cp_idx + 1
        cp_step = events[last_cp_idx].get("step_index")
        cycle_start_step = cp_step if isinstance(cp_step, int) else 0
    else:
        cycle_start_idx = 0
        cycle_start_step = 0

    steps_since_last_compaction = max(0, max_step - cycle_start_step) if max_step >= 0 else 0
    cycle_events = events[cycle_start_idx:]
    user_turns_since_compaction = sum(1 for e in cycle_events if e.get("type") == "USER_INPUT")

    # 2. 实时容量与压缩逼近度（严格限定在当前压缩周期，刚压缩完绝不回退旧周期）
    cycle_calls = [(idx, obj, tok) for idx, obj, tok in valid_planner_indices if idx >= cycle_start_idx]

    if cycle_calls:
        _, latest_obj, current_context_tokens = cycle_calls[-1]
        latest_model = str(latest_obj.get("model") or "")
        peak_context_tokens = max(tok for _, _, tok in cycle_calls)
    elif compaction_count >= 1:
        current_context_tokens = checkpoints[-1]["summary_output_tokens"] or 0
        peak_context_tokens = current_context_tokens
        latest_model = str(valid_planner_indices[-1][1].get("model") or "") if valid_planner_indices else ""
    else:
        latest_model = ""
        current_context_tokens = 0
        peak_context_tokens = 0

    eff_threshold = resolve_model_threshold(profile, latest_model, threshold)
    context_usage_pct = round(current_context_tokens / eff_threshold * 100.0, 1)
    tokens_to_compaction = max(0, eff_threshold - current_context_tokens)

    # 增速与剩余调用估算（仅在当前周期内计算，绝不跨 CHECKPOINT）
    recent_calls = cycle_calls[-10:]
    avg_tokens_per_call_recent: Optional[int] = None
    est_calls_to_compaction: Optional[int] = None
    if len(recent_calls) >= 2:
        delta = recent_calls[-1][2] - recent_calls[0][2]
        if delta > 0:
            avg_tokens_per_call_recent = round(delta / (len(recent_calls) - 1))
            if avg_tokens_per_call_recent > 0:
                est_calls_to_compaction = max(0, round(tokens_to_compaction / avg_tokens_per_call_recent))

    # 3. 上下文污染与打转信号（聚焦当前周期最近 60 条事件 & 最近 40 次工具调用）
    recent_window = cycle_events[-60:]
    error_message_count_recent = 0
    transient_api_error_count_recent = 0
    nonzero_exit_count_recent = 0
    high_signal_error_count_recent = 0

    for obj in recent_window:
        ev_type = obj.get("type")
        if ev_type == "ERROR_MESSAGE":
            if is_transient_api_error(obj):
                transient_api_error_count_recent += 1
            else:
                error_message_count_recent += 1
        elif ev_type == "GENERIC":
            content = str(obj.get("content") or "")
            low = content.lower()
            is_nonzero = "command exited with code" in low and "command exited with code 0" not in low
            if is_nonzero:
                nonzero_exit_count_recent += 1
            elif is_generic_error_signal(obj):
                high_signal_error_count_recent += 1

    cycle_tool_calls: List[Dict[str, Any]] = []
    for obj in cycle_events:
        if obj.get("type") == "PLANNER_RESPONSE":
            tcs = obj.get("tool_calls") or []
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, dict):
                        cycle_tool_calls.append(tc)

    edit_counts: Dict[str, int] = {}
    display_paths: Dict[str, str] = {}
    for tc in cycle_tool_calls[-40:]:
        name = str(tc.get("name") or "")
        if name not in ("edit_file", "write_file"):
            continue
        args_dict = parse_tool_args(tc.get("args"))
        for key in ("Path", "path", "TargetFile"):
            raw_p = args_dict.get(key)
            if isinstance(raw_p, str) and raw_p.strip():
                clean_p = raw_p.strip().strip('"')
                norm_k = os.path.normcase(clean_p)
                display_paths.setdefault(norm_k, clean_p)
                edit_counts[norm_k] = edit_counts.get(norm_k, 0) + 1
                break

    repeated_edit_files_recent = [
        {"path": display_paths[k], "count": c}
        for k, c in sorted(edit_counts.items(), key=lambda x: (-x[1], display_paths[x[0]]))
        if c >= 3
    ][:5]
    max_file_churn = repeated_edit_files_recent[0]["count"] if repeated_edit_files_recent else 0

    profile_churn_raw = profile.get("normal_edit_churn_p90") if isinstance(profile, dict) else None
    profile_churn_baseline = int(profile_churn_raw) if isinstance(profile_churn_raw, int) and profile_churn_raw > 0 else 5
    churn_high_threshold = max(5, profile_churn_baseline)
    total_recent_errors = (
        error_message_count_recent + nonzero_exit_count_recent + high_signal_error_count_recent
    )

    if (
        error_message_count_recent >= 2
        or nonzero_exit_count_recent >= 5
        or (high_signal_error_count_recent >= 8 and max_file_churn >= 4)
    ):
        poisoning_risk = "HIGH"
    elif (
        error_message_count_recent >= 1
        or nonzero_exit_count_recent >= 3
        or high_signal_error_count_recent >= 5
        or max_file_churn >= churn_high_threshold
        or (max_file_churn >= 3 and total_recent_errors >= 1)
    ):
        poisoning_risk = "MEDIUM"
    else:
        poisoning_risk = "LOW"

    # 4. 产物落盘与外部活状态
    artifact_files_count = count_artifact_files(conv_dir)
    extra_stateful = profile.get("stateful_tools") if isinstance(profile, dict) else None
    stateful_tags = detect_stateful_tools_in_calls(
        cycle_tool_calls,
        extra_tools=extra_stateful if isinstance(extra_stateful, list) else None,
    )

    # 5. 健康水位与压缩适宜性研判
    reasons: List[str] = []
    if compaction_count >= 2:
        reasons.append(f"主对话已自动压缩 {compaction_count} 次，进入多轮压缩衰退区，关键早期约束易失真")
    elif compaction_count == 1:
        reasons.append("主对话已自动压缩过 1 次，需关注早期约束保真度")

    if compaction_count == 1 and context_usage_pct >= 75.0:
        reasons.append(
            f"当前上下文已达 {current_context_tokens:,} / {eff_threshold:,} ({context_usage_pct}%)，"
            "已压缩 1 次后再次逼近二次压缩阈值"
        )
    elif context_usage_pct >= 80.0:
        reasons.append(
            f"当前上下文占用 {current_context_tokens:,} / {eff_threshold:,} ({context_usage_pct}%)，"
            f"距离预计自动压缩仅剩约 {tokens_to_compaction:,} tokens"
        )
    elif context_usage_pct >= 70.0:
        reasons.append(
            f"当前上下文占用 {current_context_tokens:,} / {eff_threshold:,} ({context_usage_pct}%)，"
            "已进入自动压缩预警区间"
        )

    if poisoning_risk == "HIGH":
        reasons.append(
            f"近期污染风险高（ERROR_MESSAGE={error_message_count_recent}，非0退出码={nonzero_exit_count_recent}，"
            f"报错事件={high_signal_error_count_recent}，最高单文件重复修改={max_file_churn}次），"
            "继续压缩易将错误假设带入摘要"
        )
    elif poisoning_risk == "MEDIUM":
        reasons.append(
            f"近期存在中等试错/污染信号（ERROR_MESSAGE={error_message_count_recent}，非0退出码={nonzero_exit_count_recent}，"
            f"报错事件={high_signal_error_count_recent}，最高单文件重复修改={max_file_churn}次）"
        )

    if (
        compaction_count >= 2
        or (compaction_count == 1 and context_usage_pct >= 75.0)
        or (context_usage_pct >= 80.0 and poisoning_risk == "HIGH")
        or (poisoning_risk == "HIGH" and compaction_count >= 1)
    ):
        health_level = "RECOMMEND_NEW_CHAT"
        compaction_suitability = "UNSUITABLE"
    elif (
        context_usage_pct >= 70.0
        or compaction_count == 1
        or poisoning_risk in ("MEDIUM", "HIGH")
    ):
        health_level = "WATCH"
        compaction_suitability = "CAUTION"
    else:
        health_level = "HEALTHY"
        compaction_suitability = "SUITABLE"

    if not reasons:
        reasons.append(
            f"当前上下文 {current_context_tokens:,} / {eff_threshold:,} ({context_usage_pct}%)，"
            f"历史压缩 {compaction_count} 次，近期污染风险 LOW，可放心继续"
        )

    return {
        "health_level": health_level,
        "compaction_suitability": compaction_suitability,
        "should_remind_user": health_level != "HEALTHY",
        "latest_model": latest_model,
        "current_context_tokens": current_context_tokens,
        "peak_context_tokens": peak_context_tokens,
        "est_compaction_threshold": eff_threshold,
        "context_usage_pct": context_usage_pct,
        "tokens_to_compaction": tokens_to_compaction,
        "avg_tokens_per_call_recent": avg_tokens_per_call_recent,
        "est_calls_to_compaction": est_calls_to_compaction,
        "compaction_count": compaction_count,
        "checkpoints": checkpoints,
        "cycle_start_step": cycle_start_step,
        "steps_since_last_compaction": steps_since_last_compaction,
        "user_turns_total": user_turns_total,
        "user_turns_since_compaction": user_turns_since_compaction,
        "error_message_count_recent": error_message_count_recent,
        "transient_api_error_count_recent": transient_api_error_count_recent,
        "nonzero_exit_count_recent": nonzero_exit_count_recent,
        "high_signal_error_count_recent": high_signal_error_count_recent,
        "repeated_edit_files_recent": repeated_edit_files_recent,
        "poisoning_risk": poisoning_risk,
        "artifact_files_count": artifact_files_count,
        "recent_stateful_tools": stateful_tags,
        "reasons": reasons,
    }


def extract_conversation_obj(rpc_data: Dict[str, Any]) -> Dict[str, Any]:
    """兼容从 GetConversation / CreateConversation 返回中提取 Conversation 对象。"""
    if not isinstance(rpc_data, dict):
        return {}
    conv = rpc_data.get("conversation")
    if isinstance(conv, dict):
        return conv
    if "id" in rpc_data:
        return rpc_data
    return {}


def extract_conv_title(conv: Dict[str, Any], max_len: int = 80) -> str:
    """提取对话标题：优先 annotations.title，缺失时兜底 state.summary。"""
    if not isinstance(conv, dict):
        return ""
    ann = conv.get("annotations")
    if isinstance(ann, dict):
        title = str(ann.get("title") or "").strip()
        if title:
            return title
    state = conv.get("state")
    if isinstance(state, dict):
        summary = re.sub(r"\s+", " ", str(state.get("summary") or "")).strip()
        if summary:
            return truncate_text(summary, max_len, compact=True)
    return ""


def fetch_child_conversations(main_id: str, side_id: str = "") -> Dict[str, Any]:
    """查询主对话名下直属子会话，识别运行中的子代理（排除主对话自身与当前侧边会话）。"""
    if not main_id:
        return {"children": [], "active_children": []}
    resp = call_conversation_service(
        "ListConversations",
        {"parentConversationId": main_id, "pageSize": 20},
        timeout=6,
    )
    if not isinstance(resp, dict):
        return {"children": [], "active_children": []}
    if "error" in resp:
        return {"children": [], "active_children": [], "error": resp["error"]}

    raw_list = resp.get("conversations")
    if not isinstance(raw_list, list):
        return {"children": [], "active_children": []}

    children: List[Dict[str, str]] = []
    active_children: List[Dict[str, str]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        if not cid or cid == main_id or (side_id and cid == side_id):
            continue
        state = item.get("state") if isinstance(item.get("state"), dict) else {}
        run_state = str(state.get("runState") or "")
        entry = {
            "id": cid,
            "title": extract_conv_title(item, max_len=60),
            "run_state": run_state,
            "update_time": str(state.get("updateTime") or ""),
        }
        children.append(entry)
        if run_state == "RUN_STATE_RUNNING":
            active_children.append(entry)
    return {"children": children, "active_children": active_children}


def build_status_payload(
    ctx: Dict[str, Any],
    rpc_data: Dict[str, Any],
    transcript_path: Optional[str],
    events: List[Dict[str, Any]],
    max_step: int,
    conv_dir: str = "",
    profile: Optional[Dict[str, Any]] = None,
    active_children: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """组装 status 子命令的输出结构。"""
    conv = extract_conversation_obj(rpc_data)
    state = conv.get("state", {}) if isinstance(conv, dict) else {}

    last_reply_step = None
    last_reply_time = None
    for obj in reversed(events):
        if obj.get("type") == "PLANNER_RESPONSE" and extract_reply_text(obj):
            last_reply_step = obj.get("step_index")
            last_reply_time = obj.get("created_at")
            break

    full_health = analyze_context_health(events, conv_dir, profile=profile)
    compact_health = {
        "health_level": full_health["health_level"],
        "compaction_suitability": full_health["compaction_suitability"],
        "should_remind_user": full_health["should_remind_user"],
        "latest_model": full_health["latest_model"],
        "current_context_tokens": full_health["current_context_tokens"],
        "est_compaction_threshold": full_health["est_compaction_threshold"],
        "context_usage_pct": full_health["context_usage_pct"],
        "tokens_to_compaction": full_health["tokens_to_compaction"],
        "est_calls_to_compaction": full_health["est_calls_to_compaction"],
        "compaction_count": full_health["compaction_count"],
        "poisoning_risk": full_health["poisoning_risk"],
        "reasons": full_health["reasons"],
    }

    run_state_val = state.get("runState", "")
    full_watchdog = analyze_watchdog(
        events,
        conv_dir,
        run_state_val,
        active_children=active_children,
    )
    latest_log_brief = None
    if full_watchdog["latest_task_logs"]:
        top_log = full_watchdog["latest_task_logs"][0]
        latest_log_brief = {
            "file": top_log["file"],
            "size_bytes": top_log["size_bytes"],
            "mtime": top_log["mtime"],
        }
    compact_watchdog = {
        "diagnosis": full_watchdog["diagnosis"],
        "last_event_at": full_watchdog["last_event_at"],
        "idle_seconds": full_watchdog["idle_seconds"],
        "effective_idle_seconds": full_watchdog["effective_idle_seconds"],
        "active_children_count": len(full_watchdog["active_children"]),
        "latest_task_log": latest_log_brief,
        "blocking_signals": full_watchdog["blocking_signals"],
    }

    dispatch_readiness = {
        "accepts_live_message": run_state_val == "RUN_STATE_RUNNING",
        "warning": full_watchdog["idle_wakeup_warning"],
    }

    side_traj = is_side_trajectory_error(rpc_data)
    payload: Dict[str, Any] = {
        "side_conversation_id": ctx["side_conversation_id"],
        "main_conversation_id": ctx["main_conversation_id"],
        "is_side_chat": bool(ctx["is_side_chat"] or side_traj),
        "main_run_state": run_state_val,
        "main_update_time": state.get("updateTime", ""),
        "main_title": extract_conv_title(conv),
        "main_summary": state.get("summary", ""),
        "transcript_path": transcript_path or "",
        "transcript_lines": len(events),
        "max_step": max_step,
        "last_reply_step": last_reply_step,
        "last_reply_time": last_reply_time,
        "dispatch_readiness": dispatch_readiness,
        "context_health": compact_health,
        "watchdog": compact_watchdog,
        "workflow_hints": (
            profile.get("workflow_hints")
            if isinstance(profile, dict) and isinstance(profile.get("workflow_hints"), dict)
            else None
        ),
    }
    if "error" in rpc_data:
        payload["rpc_error"] = rpc_data["error"]
        if rpc_data.get("detail"):
            payload["rpc_error_detail"] = rpc_data["detail"]
    if side_traj:
        payload["hint"] = SIDE_QUESTION_HINT
    return payload


def cmd_status(args: argparse.Namespace) -> int:
    ctx = resolve_context(args.main_id)
    main_id = ctx["main_conversation_id"]
    profile = load_profile(ctx["app_data_dir"])
    rpc_data = fetch_conversation_state(main_id)
    child_info = fetch_child_conversations(main_id, ctx["side_conversation_id"])
    t_path = find_transcript_path(ctx["brain_root"], main_id)
    events, max_step = load_transcript(t_path)
    conv_dir = os.path.join(ctx["brain_root"], main_id) if main_id else ""
    payload = build_status_payload(
        ctx,
        rpc_data,
        t_path,
        events,
        max_step,
        conv_dir=conv_dir,
        profile=profile,
        active_children=child_info.get("active_children"),
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def extract_basic_conv_info(rpc_data: Dict[str, Any]) -> Tuple[str, str, bool]:
    """轻量提取 runState、main_title 与 side_trajectory 标记（不触发健康/看门狗全量计算）。"""
    conv = extract_conversation_obj(rpc_data)
    state = conv.get("state", {}) if isinstance(conv, dict) else {}
    run_state = str(state.get("runState") or rpc_data.get("error") or "UNKNOWN")
    main_title = extract_conv_title(conv)
    side_traj = is_side_trajectory_error(rpc_data)
    return run_state, main_title, side_traj


def collect_timeline_and_replies(
    events: List[Dict[str, Any]],
    after_step: Optional[int],
    last: int,
    cap_with_after_step: bool = False,
    compact: bool = False,
    side_id: str = "",
) -> Dict[str, Any]:
    """统一提取指定范围内的去噪事件、涉及文件及正文回复列表。"""
    if after_step is not None:
        scoped = [e for e in events if isinstance(e.get("step_index"), int) and e["step_index"] > after_step]
    else:
        scoped = events

    formatted_items: List[str] = []
    touched_files: List[str] = []
    seen_files = set()

    for obj in scoped:
        line, files = format_event(obj, compact=compact, side_id=side_id)
        for fp in files:
            if fp not in seen_files:
                seen_files.add(fp)
                touched_files.append(fp)
        if line:
            formatted_items.append(line)

    omitted_count = 0
    if last > 0 and len(formatted_items) > last and (after_step is None or cap_with_after_step):
        omitted_count = len(formatted_items) - last
        formatted_items = formatted_items[-last:]

    replies: List[Tuple[Any, str, str]] = []
    for obj in scoped:
        if obj.get("type") == "PLANNER_RESPONSE":
            txt = extract_reply_text(obj)
            if txt:
                replies.append((obj.get("step_index", "?"), str(obj.get("created_at") or "")[:19], txt))

    fallback_used = False
    if not replies and after_step is not None:
        for obj in reversed(events):
            if obj.get("type") == "PLANNER_RESPONSE":
                txt = extract_reply_text(obj)
                if txt:
                    replies.append((obj.get("step_index", "?"), str(obj.get("created_at") or "")[:19], txt))
                    fallback_used = True
                    break

    return {
        "scoped_count": len(scoped),
        "formatted_items": formatted_items,
        "omitted_count": omitted_count,
        "touched_files": touched_files,
        "replies": replies,
        "fallback_used": fallback_used,
    }


def cmd_tail(args: argparse.Namespace) -> int:
    ctx = resolve_context(args.main_id)
    main_id = ctx["main_conversation_id"]
    rpc_data = fetch_conversation_state(main_id)
    t_path = find_transcript_path(ctx["brain_root"], main_id)
    events, max_step = load_transcript(t_path)

    run_state, main_title, side_traj = extract_basic_conv_info(rpc_data)
    collected = collect_timeline_and_replies(events, args.after_step, args.last)
    formatted_items = collected["formatted_items"]
    touched_files = collected["touched_files"]
    replies = collected["replies"]
    fallback_used = collected["fallback_used"]

    print(
        f"MAIN={main_id} | RUN_STATE={run_state} | MAX_STEP={max_step} | "
        f"SCOPE_EVENTS={collected['scoped_count']} | SHOWN_EVENTS={len(formatted_items)}"
    )
    if main_title:
        print(f"TITLE={main_title}")
    if side_traj:
        print(f"[HINT] {SIDE_QUESTION_HINT}")
    print()

    print("=== TIMELINE EVENTS ===")
    if formatted_items:
        for item in formatted_items:
            print(item)
    else:
        print("(当前筛选范围内无高信号事件)")
    print()

    print("=== TOUCHED / REFERENCED FILES ===")
    if touched_files:
        for fp in touched_files[-20:]:
            print(f"- {fp}")
    else:
        print("(无文件读写记录)")
    print()

    selected_replies = replies[-args.full_replies:] if args.full_replies > 0 else []
    header = f"=== LATEST ASSISTANT REPLIES (last {len(selected_replies)}) ==="
    if fallback_used:
        header += " [注: --after-step 范围内无正文回复，已从全量日志尾部兜底提取最新 1 条]"
    print(header)
    reply_limit = args.reply_limit if args.reply_limit > 0 else 1500
    if selected_replies:
        for step, ts, txt in selected_replies:
            print(f"--- [step {step}] ({ts}) ---")
            print(truncate_text(txt, reply_limit))
            print()
    else:
        print("(未找到助手正文回复)")

    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    ctx = resolve_context(args.main_id)
    main_id = ctx["main_conversation_id"]
    profile = load_profile(ctx["app_data_dir"])
    rpc_data = fetch_conversation_state(main_id)
    child_info = fetch_child_conversations(main_id, ctx["side_conversation_id"])
    t_path = find_transcript_path(ctx["brain_root"], main_id)
    events, max_step = load_transcript(t_path)
    conv_dir = os.path.join(ctx["brain_root"], main_id) if main_id else ""

    run_state, main_title, side_traj = extract_basic_conv_info(rpc_data)
    conv = extract_conversation_obj(rpc_data)
    raw_run_state = str(conv.get("state", {}).get("runState", "")) if isinstance(conv, dict) else ""

    health = analyze_context_health(events, conv_dir, profile=profile)
    wd = analyze_watchdog(
        events,
        conv_dir,
        raw_run_state,
        active_children=child_info.get("active_children"),
        sent_after_step=getattr(args, "sent_after_step", None),
    )
    collected = collect_timeline_and_replies(
        events,
        args.after_step,
        args.last,
        cap_with_after_step=True,
        compact=True,
        side_id=ctx["side_conversation_id"],
    )

    model_label = health["latest_model"] or "UNKNOWN"
    print(f"MAIN={main_id} | RUN_STATE={run_state} | MAX_STEP={max_step} | MODEL={model_label}")
    if main_title:
        print(f"TITLE={main_title}")
    if side_traj:
        print(f"[HINT] {SIDE_QUESTION_HINT}")
    if profile is None:
        print("[TIP] 尚未发现本地预设配置，可运行 inspect_main.py init 基于历史对话自动校准阈值与偏好。")
    elif isinstance(profile.get("workflow_hints"), dict):
        wh = profile["workflow_hints"]
        lang = wh.get("primary_language") or "unknown"
        git_flag = "Y" if wh.get("uses_git") else "N"
        wiki_flag = "Y" if wh.get("uses_project_wiki") else "N"
        print(f"PROFILE: lang={lang} | git={git_flag} | wiki={wiki_flag}")

    eff_idle = wd.get("effective_idle_seconds")
    idle_str = f"{eff_idle}s" if eff_idle is not None else "未知"
    sig_str = ", ".join(wd["blocking_signals"]) if wd["blocking_signals"] else "无"
    top_log = wd["latest_task_logs"][0]["file"] if wd["latest_task_logs"] else "无"
    active_sub_cnt = len(wd.get("active_children") or [])
    sub_part = f" | subagents={active_sub_cnt}" if active_sub_cnt > 0 else ""
    print(f"WATCHDOG: {wd['diagnosis']} | idle={idle_str}{sub_part} | signals={sig_str} | latest_log={top_log}")
    if wd.get("idle_wakeup_warning"):
        print(f"[WARN] {wd['idle_wakeup_warning']}")

    reason_brief = health["reasons"][0] if health["reasons"] else ""
    print(
        f"HEALTH: {health['health_level']} ({health['compaction_suitability']}) | "
        f"{health['current_context_tokens']:,}/{health['est_compaction_threshold']:,} ({health['context_usage_pct']}%) | "
        f"compactions={health['compaction_count']} | poisoning={health['poisoning_risk']} | {reason_brief}"
    )
    print()

    touched_files = collected["touched_files"]
    print("=== RECENT TOUCHED FILES (max 10) ===")
    if touched_files:
        for fp in touched_files[-10:]:
            print(f"- {fp}")
    else:
        print("(无文件读写记录)")
    print()

    formatted_items = collected["formatted_items"]
    omitted_count = collected.get("omitted_count", 0)
    if omitted_count > 0:
        print(f"=== TIMELINE EVENTS (shown {len(formatted_items)}, omitted {omitted_count} earlier) ===")
    else:
        print(f"=== TIMELINE EVENTS (shown {len(formatted_items)}) ===")
    if formatted_items:
        for item in formatted_items:
            print(item)
    else:
        print("(当前筛选范围内无高信号事件)")
    print()

    replies = collected["replies"]
    header = "=== LATEST ASSISTANT REPLY ==="
    if collected["fallback_used"]:
        header += " [注: --after-step 范围内无正文回复，已从全量日志尾部兜底提取最新 1 条]"
    print(header)
    if replies:
        step, ts, txt = replies[-1]
        print(f"--- [step {step}] ({ts}) ---")
        if args.full_reply:
            print(txt)
        else:
            limit = args.reply_limit if args.reply_limit > 0 else 1000
            print(truncate_text(txt, limit, compact=True))
    else:
        print("(未找到助手正文回复)")

    return 0


def cmd_artifacts(args: argparse.Namespace) -> int:
    ctx = resolve_context(args.main_id)
    main_id = ctx["main_conversation_id"]
    conv_dir = os.path.join(ctx["brain_root"], main_id)

    print(f"MAIN={main_id} | BRAIN_DIR={conv_dir}")
    rpc_data = fetch_conversation_state(main_id)
    if is_side_trajectory_error(rpc_data):
        print(f"[HINT] {SIDE_QUESTION_HINT}")
    if not os.path.isdir(conv_dir):
        print("(主对话 brain 目录不存在)")
        return 0

    non_sys_files: List[Tuple[str, int, float]] = []
    for root, dirs, files in os.walk(conv_dir):
        dirs[:] = [d for d in dirs if d != ".system_generated"]
        for fn in files:
            full_path = os.path.join(root, fn)
            rel_path = os.path.relpath(full_path, conv_dir)
            try:
                st = os.stat(full_path)
                non_sys_files.append((rel_path, st.st_size, st.st_mtime))
            except OSError:
                pass

    print("\n=== USER / ARTIFACT FILES ===")
    if non_sys_files:
        for rel_path, size, _ in sorted(non_sys_files, key=lambda x: x[2], reverse=True):
            print(f"- {rel_path} ({size} bytes)")
    else:
        print("(无非系统产物文件)")

    tasks_dir = os.path.join(conv_dir, ".system_generated", "tasks")
    task_files: List[Tuple[str, int, float]] = []
    if os.path.isdir(tasks_dir):
        for fn in os.listdir(tasks_dir):
            fp = os.path.join(tasks_dir, fn)
            if os.path.isfile(fp):
                try:
                    st = os.stat(fp)
                    task_files.append((fn, st.st_size, st.st_mtime))
                except OSError:
                    pass

    print("\n=== RECENT TASK LOGS (latest 8) ===")
    if task_files:
        for fn, size, _ in sorted(task_files, key=lambda x: x[2], reverse=True)[:8]:
            print(f"- {fn} ({size} bytes)")
    else:
        print("(无后台任务日志)")

    return 0


def cmd_health(args: argparse.Namespace) -> int:
    ctx = resolve_context(args.main_id)
    main_id = ctx["main_conversation_id"]
    profile = load_profile(ctx["app_data_dir"])
    rpc_data = fetch_conversation_state(main_id)
    t_path = find_transcript_path(ctx["brain_root"], main_id)
    events, max_step = load_transcript(t_path)
    conv_dir = os.path.join(ctx["brain_root"], main_id) if main_id else ""

    health = analyze_context_health(events, conv_dir, threshold=args.threshold, profile=profile)
    conv = extract_conversation_obj(rpc_data)
    state = conv.get("state", {}) if isinstance(conv, dict) else {}
    side_traj = is_side_trajectory_error(rpc_data)
    run_state = state.get("runState") or rpc_data.get("error") or "UNKNOWN"
    main_title = extract_conv_title(conv)

    if args.json:
        out: Dict[str, Any] = {
            "side_conversation_id": ctx["side_conversation_id"],
            "main_conversation_id": main_id,
            "is_side_chat": bool(ctx["is_side_chat"] or side_traj),
            "main_run_state": state.get("runState", ""),
            "main_title": main_title,
            "max_step": max_step,
            "transcript_path": t_path or "",
            **health,
        }
        if "error" in rpc_data:
            out["rpc_error"] = rpc_data["error"]
            if rpc_data.get("detail"):
                out["rpc_error_detail"] = rpc_data["detail"]
        if side_traj:
            out["hint"] = SIDE_QUESTION_HINT
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    model_label = health["latest_model"] or "UNKNOWN"
    print(
        f"MAIN={main_id} | RUN_STATE={run_state} | MODEL={model_label} | "
        f"HEALTH_LEVEL={health['health_level']} | COMPACTION_SUITABILITY={health['compaction_suitability']}"
    )
    if main_title:
        print(f"TITLE={main_title}")
    if side_traj:
        print(f"[HINT] {SIDE_QUESTION_HINT}")
    print()

    print("=== 主对话上下文健康体检报告 ===")
    print()
    print("1. 容量与压缩倒计时")
    print(
        f"- 当前上下文占用: {health['current_context_tokens']:,} / {health['est_compaction_threshold']:,} tokens "
        f"({health['context_usage_pct']}%) | 周期峰值: {health['peak_context_tokens']:,} tokens"
    )
    print(f"- 距预计自动压缩剩余: {health['tokens_to_compaction']:,} tokens")
    if health["avg_tokens_per_call_recent"] is not None:
        print(
            f"- 近期增速(当前周期最近<=10次调用): +{health['avg_tokens_per_call_recent']:,} tokens/call | "
            f"预计还剩约 {health['est_calls_to_compaction']} 次模型调用触发压缩"
        )
    else:
        print("- 近期增速: (当前周期有效增幅样本不足，暂无法估算剩余调用数)")
    print(
        f"- 当前周期进度: 步数增量 {health['steps_since_last_compaction']} (max_step={max_step}, cycle_start={health['cycle_start_step']}) | "
        f"用户输入轮次 {health['user_turns_since_compaction']} / 总计 {health['user_turns_total']}"
    )
    print()

    print("2. 压缩历史")
    print(f"- 累计自动压缩次数: {health['compaction_count']}")
    if health["checkpoints"]:
        for idx, cp in enumerate(health["checkpoints"], 1):
            post_str = f"{cp['post_compact_tokens']:,}" if cp["post_compact_tokens"] is not None else "N/A"
            print(
                f"  #{idx} [step {cp['step_index']}] ({str(cp['created_at'])[:19]}): "
                f"{cp['pre_compact_tokens']:,} -> {post_str} tokens (summary_out={cp['summary_output_tokens']:,})"
            )
    else:
        print("  (尚无自动压缩记录)")
    print()

    print("3. 上下文污染与外部状态")
    transient_note = (
        f"（另跳过瞬态API重试 {health['transient_api_error_count_recent']} 次，不计入污染）"
        if health.get("transient_api_error_count_recent", 0) > 0
        else ""
    )
    print(
        f"- 污染风险等级: {health['poisoning_risk']} "
        f"(ERROR_MESSAGE={health['error_message_count_recent']}, "
        f"非0退出码={health['nonzero_exit_count_recent']}, "
        f"高信号报错={health['high_signal_error_count_recent']}){transient_note}"
    )
    if health["repeated_edit_files_recent"]:
        print("- 最近高频重复修改文件 (>=3次):")
        for item in health["repeated_edit_files_recent"]:
            print(f"  - {item['path']} ({item['count']} 次)")
    else:
        print("- 最近高频重复修改文件: 无")
    tools_str = ", ".join(health["recent_stateful_tools"]) if health["recent_stateful_tools"] else "无"
    print(f"- 产物落盘文件数: {health['artifact_files_count']} | 当前周期外部活状态工具: {tools_str}")
    print()

    print("4. 客观研判与依据")
    for r in health["reasons"]:
        print(f"- {r}")

    return 0


def get_latest_planner_model(events: List[Dict[str, Any]]) -> str:
    """从 transcript 中提取最近一条有效 PLANNER_RESPONSE 的模型 ID。"""
    for obj in reversed(events):
        if obj.get("type") == "PLANNER_RESPONSE":
            m = str(obj.get("model") or "").strip()
            if m:
                return m
    return ""


def extract_planner_fallback_model(
    events: List[Dict[str, Any]],
    plan_execute: bool = False,
) -> str:
    """提取安全的回退单模型名；Orchestrator 模式下优先取每轮 USER_INPUT 后的规划模型。"""
    if not events:
        return ""
    if plan_execute:
        last_round_planner = ""
        expecting_planner = False
        first_planner_any = ""
        for obj in events:
            ev_type = obj.get("type")
            if ev_type == "USER_INPUT":
                expecting_planner = True
            elif ev_type == "PLANNER_RESPONSE":
                m = str(obj.get("model") or "").strip()
                if not m:
                    continue
                if not first_planner_any:
                    first_planner_any = m
                if expecting_planner:
                    last_round_planner = m
                    expecting_planner = False
        if last_round_planner:
            return last_round_planner
        if first_planner_any:
            return first_planner_any
    return get_latest_planner_model(events)


def _has_effective_execution_config(cfg: Optional[Dict[str, Any]]) -> bool:
    """判断提取到的会话执行配置是否包含可用的 agentSpec 或 plannerConfig。"""
    if not isinstance(cfg, dict):
        return False
    if cfg.get("plan_execute"):
        return True
    if isinstance(cfg.get("user_agent_spec"), dict) and cfg["user_agent_spec"]:
        return True
    planner_cfg = ((cfg.get("user_config") or {}).get("plannerConfig")) if isinstance(cfg.get("user_config"), dict) else None
    if isinstance(planner_cfg, dict) and any(
        k in planner_cfg for k in ("planModel", "planExecuteConfig", "requestedModel")
    ):
        return True
    return False


def extract_source_execution_config(
    conv_id: str,
    events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """探测原会话的 Orchestrator / 模型配置（失败时静默降级）。"""
    user_agent_spec: Optional[Dict[str, Any]] = None
    user_config: Optional[Dict[str, Any]] = None
    plan_execute = False
    plan_model = ""
    execution_model = ""
    requested_model: Any = None
    workspace_uris: List[str] = []
    static_config: Any = None

    if conv_id:
        steps_resp = call_language_server_service(
            "GetCascadeTrajectorySteps",
            {"cascadeId": conv_id},
            timeout=8,
        )
        if isinstance(steps_resp, dict) and "error" not in steps_resp:
            steps = steps_resp.get("steps")
            if isinstance(steps, list):
                for step in reversed(steps):
                    if not isinstance(step, dict):
                        continue
                    if step.get("type") != "CORTEX_STEP_TYPE_USER_INPUT":
                        continue
                    ui = step.get("userInput")
                    if not isinstance(ui, dict):
                        continue
                    raw_spec = ui.get("userAgentSpec")
                    if isinstance(raw_spec, dict) and raw_spec:
                        user_agent_spec = raw_spec
                    raw_cfg = ui.get("userConfig")
                    if isinstance(raw_cfg, dict) and raw_cfg:
                        user_config = raw_cfg
                    break

        if isinstance(user_agent_spec, dict):
            builtin = user_agent_spec.get("builtinAgent")
            default_agent = builtin.get("defaultAgent") if isinstance(builtin, dict) else None
            if isinstance(default_agent, dict) and default_agent.get("planExecute") is True:
                plan_execute = True

        planner_cfg = user_config.get("plannerConfig") if isinstance(user_config, dict) else None
        if isinstance(planner_cfg, dict):
            plan_model = str(planner_cfg.get("planModel") or "").strip()
            pe_cfg = planner_cfg.get("planExecuteConfig")
            if isinstance(pe_cfg, dict):
                execution_model = str(pe_cfg.get("executionModel") or "").strip()
            requested_model = planner_cfg.get("requestedModel")

        meta_resp = call_language_server_service(
            "GetConversationMetadata",
            {"conversationId": conv_id},
            timeout=8,
        )
        if isinstance(meta_resp, dict) and "error" not in meta_resp:
            workspace_uris = _extract_workspace_uris(meta_resp)
            meta = meta_resp.get("metadata")
            if isinstance(meta, dict):
                static_config = meta.get("staticConfig")

    fallback_model_name = extract_planner_fallback_model(events or [], plan_execute=plan_execute)
    return {
        "user_agent_spec": user_agent_spec,
        "user_config": user_config,
        "plan_execute": plan_execute,
        "plan_model": plan_model,
        "execution_model": execution_model,
        "requested_model": requested_model,
        "workspace_uris": workspace_uris,
        "static_config": static_config,
        "fallback_model_name": fallback_model_name,
    }


def resolve_orchestrator_model_enum(plan_model_enum: str) -> str:
    """通过 GetCascadeModelConfigData 动态将规划模型枚举映射为对应 Orchestrator 枚举（失败回退原值）。"""
    base_enum = str(plan_model_enum or "").strip()
    if not base_enum:
        return ""
    resp = call_language_server_service("GetCascadeModelConfigData", {}, timeout=8)
    if not isinstance(resp, dict) or "error" in resp:
        return base_enum
    configs = resp.get("clientModelConfigs")
    if not isinstance(configs, list) or not configs:
        return base_enum

    def _entry_enum(entry: Dict[str, Any]) -> str:
        moa = entry.get("modelOrAlias")
        if isinstance(moa, dict):
            return str(moa.get("model") or "").strip()
        return ""

    src_entry: Optional[Dict[str, Any]] = None
    orch_entries: List[Dict[str, Any]] = []
    for entry in configs:
        if not isinstance(entry, dict):
            continue
        enum_val = _entry_enum(entry)
        label_low = str(entry.get("label") or "").lower()
        model_id_low = str(entry.get("modelId") or "").lower()
        if enum_val == base_enum:
            src_entry = entry
        if entry.get("disabled"):
            continue
        if "orchestrator" in label_low or "orchestrator" in model_id_low:
            if enum_val:
                orch_entries.append(entry)

    if src_entry is None:
        return base_enum

    src_label_low = str(src_entry.get("label") or "").lower()
    src_model_id_low = str(src_entry.get("modelId") or "").lower()
    if "orchestrator" in src_label_low or "orchestrator" in src_model_id_low:
        return base_enum

    # 从源模型 label / modelId 提取家族词（如 gemini-4-neon-high / Gemini Neon (High) -> neon）
    family = ""
    m_lbl = re.match(r"^\s*gemini\s+([a-z0-9]+)\b", src_label_low)
    if m_lbl:
        family = m_lbl.group(1)
    else:
        m_id = re.match(r"^gemini-(?:[0-9.]+-)?([a-z0-9]+)-", src_model_id_low)
        if m_id:
            family = m_id.group(1)
    if not family:
        return base_enum

    fam_pat = rf"(?<![a-z0-9]){re.escape(family)}(?![a-z0-9])"
    for entry in orch_entries:
        lbl = str(entry.get("label") or "").lower()
        mid = str(entry.get("modelId") or "").lower()
        if re.search(fam_pat, lbl) or re.search(fam_pat, mid):
            return _entry_enum(entry) or base_enum
    return base_enum


def build_cascade_message_config(
    source_cfg: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """从原会话执行配置构造精简的 (customAgentSpec, cascadeConfig)。"""
    if not _has_effective_execution_config(source_cfg):
        return None, None
    assert isinstance(source_cfg, dict)

    raw_spec = source_cfg.get("user_agent_spec")
    custom_agent_spec: Optional[Dict[str, Any]] = (
        dict(raw_spec) if isinstance(raw_spec, dict) and raw_spec else None
    )

    user_config = source_cfg.get("user_config")
    cascade_config: Optional[Dict[str, Any]] = None
    if isinstance(user_config, dict):
        compact_cc: Dict[str, Any] = {}
        raw_pc = user_config.get("plannerConfig")
        if isinstance(raw_pc, dict):
            compact_pc: Dict[str, Any] = {}
            for key in (
                "planModel",
                "planExecuteConfig",
                "requestedModel",
                "toolConfig",
                "useAiCredits",
                "supportsLatexRendering",
            ):
                if key in raw_pc and raw_pc[key] is not None:
                    compact_pc[key] = raw_pc[key]
            if compact_pc:
                compact_cc["plannerConfig"] = compact_pc
        if "executorConfig" in user_config and isinstance(user_config["executorConfig"], dict):
            compact_cc["executorConfig"] = user_config["executorConfig"]
        if compact_cc:
            cascade_config = compact_cc

    return custom_agent_spec, cascade_config


def create_main_conversation_via_cascade(
    workspace_uris: List[str],
    project_id: str,
    environment_id: str,
    title: str,
    tags: List[str],
    prompt_text: str,
    empty: bool,
    plan_execute: bool,
    custom_agent_spec: Optional[Dict[str, Any]] = None,
    cascade_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """通过 LanguageServerService 组合建窗，完整保留 Orchestrator 双模型配置。"""
    start_body: Dict[str, Any] = {
        "source": "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE",
        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
    }
    if workspace_uris:
        start_body["workspaceUris"] = workspace_uris
    if project_id:
        proj_env: Dict[str, Any] = {"projectId": project_id}
        if environment_id:
            proj_env["environmentId"] = environment_id
        start_body["projectEnvConfig"] = proj_env
    if tags:
        start_body["tags"] = tags

    start_resp = call_language_server_service("StartCascade", start_body, timeout=15)
    if "error" in start_resp:
        return {
            "ok": False,
            "fallback_recommended": True,
            "step": "StartCascade",
            "error": start_resp["error"],
            "detail": start_resp.get("detail", ""),
        }

    new_main_id = str(start_resp.get("cascadeId") or "").strip()
    if not new_main_id:
        return {
            "ok": False,
            "fallback_recommended": True,
            "step": "StartCascade",
            "error": "missing cascadeId in StartCascade response",
            "detail": "",
        }

    warnings: List[str] = []
    annotations: Dict[str, Any] = {}
    if title:
        annotations["title"] = title
    if tags:
        annotations["tags"] = tags
    if plan_execute:
        annotations["planExecute"] = True
    if annotations:
        ann_resp = call_language_server_service(
            "UpdateConversationAnnotations",
            {
                "cascadeId": new_main_id,
                "mergeAnnotations": True,
                "annotations": annotations,
            },
            timeout=10,
        )
        if "error" in ann_resp:
            detail = f" ({ann_resp['detail']})" if ann_resp.get("detail") else ""
            warnings.append(f"UpdateConversationAnnotations 失败: {ann_resp['error']}{detail}")

    prompt_sent = False
    run_state = "RUN_STATE_IDLE"
    if not empty and prompt_text:
        msg_body: Dict[str, Any] = {
            "cascadeId": new_main_id,
            "items": [{"text": prompt_text}],
        }
        if custom_agent_spec:
            msg_body["customAgentSpec"] = custom_agent_spec
        if cascade_config:
            msg_body["cascadeConfig"] = cascade_config
        msg_resp = call_language_server_service("SendUserCascadeMessage", msg_body, timeout=15)
        if "error" in msg_resp:
            return {
                "ok": False,
                "fallback_recommended": False,
                "new_conversation_id": new_main_id,
                "step": "SendUserCascadeMessage",
                "error": msg_resp["error"],
                "detail": msg_resp.get("detail", ""),
                "warnings": warnings,
            }
        prompt_sent = True
        run_state = "RUN_STATE_RUNNING"

    out: Dict[str, Any] = {
        "ok": True,
        "new_conversation_id": new_main_id,
        "title": title,
        "project_id": project_id,
        "environment_id": environment_id,
        "tags": tags,
        "prompt_sent": prompt_sent,
        "run_state": run_state,
    }
    if warnings:
        out["warnings"] = warnings
    return out


def _extract_workspace_uris(meta_resp: Dict[str, Any]) -> List[str]:
    """从 GetConversationMetadata 响应中提取 workspaceUris 列表。"""
    if not isinstance(meta_resp, dict):
        return []
    meta = meta_resp.get("metadata")
    if isinstance(meta, dict) and isinstance(meta.get("workspaceUris"), list):
        return [str(u).strip() for u in meta["workspaceUris"] if str(u).strip()]
    return []


def build_auto_side_prompt(
    new_main_id: str,
    new_main_title: str,
    handoff_prompt: str,
    constraints_copied_to: str = "",
    source_main_id: str = "",
) -> str:
    """生成附带侧边督导的自动接班指令，使其全自动接续托管督导闭环。"""
    max_len = 3500
    body = (handoff_prompt or "").strip()
    if len(body) > max_len:
        body = (
            body[:max_len]
            + "\n...（交接单较长已截断，完整内容请通过 brief/tail 查看新主对话首条消息）"
        )

    title_line = new_main_title.strip() or "(未命名)"
    source_line = f"\n- **交接来源主对话**：`{source_main_id}`" if source_main_id else ""
    if constraints_copied_to:
        ledger_line = (
            f"- **已继承红线账本**：`{constraints_copied_to}`"
            "（请优先用 `read_file` 读取核对全部红线、保留约束与证伪路径）"
        )
    else:
        ledger_line = (
            "- **红线账本**：未自动复制旧账本，请根据下方交接单中的硬性红线与保留约束，"
            "按需在你的侧边产物目录建档跟踪。"
        )

    return (
        "【侧边督导自动接班 | 全自动托管接续】\n\n"
        f"- **目标新主对话 ID**：`{new_main_id}`\n"
        f"- **新主对话标题**：{title_line}"
        f"{source_line}\n"
        f"{ledger_line}\n\n"
        "### 已派发给新主对话的交接单摘要\n"
        f"{body}\n\n"
        "### 接班执行要求\n"
        f"1. **立即进入托管督导闭环**：请先运行 `brief --main-id {new_main_id}` 摸清开局基线（如有已继承红线账本先读取核对）。\n"
        "2. **开局勿打扰**：新主对话刚拿到交接单正在推进，只要正常运行且未跑偏，切勿发 `send_message` 中途插话。\n"
        '3. **真实设异步定时持续盯控**：调用 `schedule(DurationSeconds=60~90, TimerCondition="any")` 设自动复查，再用 1～2 句大白话向用户告知“已接班就位，正在盯着新对话起步，稍后自动复查”后结束本轮。\n'
        "4. **独立核验与闭环收口**：复查新主对话是否读对交接文件、守住红线、避开证伪路径；跑偏或漏项按规范派单纠偏（上限 3 轮）；验收通过或遇人工阻塞/未唤醒时，在本侧边栏直接向用户输出精简说人话的「任务汇报」。"
    )


def attach_side_conversation(
    new_main_id: str,
    brain_root: str,
    side_title: str = "侧边督导 (Leader)",
    side_prompt: str = "",
    constraints_file: str = "",
    fallback_main_id: str = "",
    auto_side_prompt_context: Optional[Dict[str, str]] = None,
    side_agent_spec: Optional[Dict[str, Any]] = None,
    side_cascade_config: Optional[Dict[str, Any]] = None,
    side_plan_execute: bool = False,
) -> Dict[str, Any]:
    """为新建主对话创建并挂载附带侧栏督导会话（失败时优雅降级返回错误信息）。"""
    eff_title = (side_title or "").strip() or "侧边督导 (Leader)"
    if not new_main_id:
        return {
            "attached": False,
            "step": "validate",
            "error": "empty new_main_id",
            "side_title": eff_title,
            "new_side_conversation_id": "",
            "constraints_copied_to": "",
            "side_prompt_sent": False,
            "side_prompt_source": "none",
        }

    meta_resp = call_language_server_service("GetConversationMetadata", {"conversationId": new_main_id}, timeout=8)
    ws_uris = _extract_workspace_uris(meta_resp)
    if not ws_uris and fallback_main_id:
        fb_resp = call_language_server_service("GetConversationMetadata", {"conversationId": fallback_main_id}, timeout=8)
        ws_uris = _extract_workspace_uris(fb_resp)

    start_body: Dict[str, Any] = {
        "source": "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE",
        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION",
        "baseTrajectoryIdentifier": {"cascadeId": new_main_id},
    }
    if ws_uris:
        start_body["workspaceUris"] = ws_uris

    start_resp = call_language_server_service("StartCascade", start_body, timeout=10)
    if "error" in start_resp:
        detail = f" ({start_resp['detail']})" if start_resp.get("detail") else ""
        return {
            "attached": False,
            "step": "StartCascade",
            "error": f"{start_resp['error']}{detail}",
            "side_title": eff_title,
            "new_side_conversation_id": "",
            "constraints_copied_to": "",
            "side_prompt_sent": False,
            "side_prompt_source": "none",
        }

    new_side_id = str(start_resp.get("cascadeId") or "").strip()
    if not new_side_id:
        return {
            "attached": False,
            "step": "StartCascade",
            "error": "missing cascadeId in StartCascade response",
            "side_title": eff_title,
            "new_side_conversation_id": "",
            "constraints_copied_to": "",
            "side_prompt_sent": False,
            "side_prompt_source": "none",
        }

    ann_body: Dict[str, Any] = {
        "cascadeId": new_main_id,
        "mergeAnnotations": True,
        "annotations": {
            "sideQuestionCascadeIds": [new_side_id],
            "sideQuestionTitles": {new_side_id: eff_title},
        },
    }
    ann_resp = call_language_server_service("UpdateConversationAnnotations", ann_body, timeout=10)
    if "error" in ann_resp:
        detail = f" ({ann_resp['detail']})" if ann_resp.get("detail") else ""
        return {
            "attached": False,
            "step": "UpdateConversationAnnotations",
            "error": f"{ann_resp['error']}{detail}",
            "side_title": eff_title,
            "new_side_conversation_id": new_side_id,
            "constraints_copied_to": "",
            "side_prompt_sent": False,
            "side_prompt_source": "none",
        }

    constraints_copied_to = ""
    warnings: List[str] = []
    if side_plan_execute:
        side_ann_resp = call_language_server_service(
            "UpdateConversationAnnotations",
            {
                "cascadeId": new_side_id,
                "mergeAnnotations": True,
                "annotations": {"planExecute": True},
            },
            timeout=10,
        )
        if "error" in side_ann_resp:
            detail = f" ({side_ann_resp['detail']})" if side_ann_resp.get("detail") else ""
            warnings.append(f"设置侧边 planExecute 失败: {side_ann_resp['error']}{detail}")

    if constraints_file:
        if os.path.isfile(constraints_file):
            dest_dir = os.path.join(brain_root, new_side_id)
            dest_path = os.path.join(dest_dir, f"constraints-{new_main_id[:8]}.md")
            try:
                os.makedirs(dest_dir, exist_ok=True)
                with open(constraints_file, "r", encoding="utf-8-sig") as src_fh:
                    raw_constraints = src_fh.read()
                with open(dest_path, "w", encoding="utf-8") as dst_fh:
                    dst_fh.write(raw_constraints)
                constraints_copied_to = dest_path
            except Exception as exc:
                warnings.append(f"复制红线账本失败: {exc}")
        else:
            warnings.append(f"指定的红线账本不存在: {constraints_file}")

    eff_side_prompt = ""
    side_prompt_source = "none"
    if side_prompt:
        eff_side_prompt = side_prompt
        side_prompt_source = "custom"
    elif isinstance(auto_side_prompt_context, dict) and auto_side_prompt_context:
        eff_side_prompt = build_auto_side_prompt(
            new_main_id=new_main_id,
            new_main_title=str(auto_side_prompt_context.get("new_main_title") or ""),
            handoff_prompt=str(auto_side_prompt_context.get("handoff_prompt") or ""),
            constraints_copied_to=constraints_copied_to,
            source_main_id=str(auto_side_prompt_context.get("source_main_id") or ""),
        )
        side_prompt_source = "auto"

    side_prompt_sent = False
    if eff_side_prompt:
        side_msg_body: Dict[str, Any] = {
            "cascadeId": new_side_id,
            "items": [{"text": eff_side_prompt}],
        }
        if side_agent_spec:
            side_msg_body["customAgentSpec"] = side_agent_spec
        if side_cascade_config:
            side_msg_body["cascadeConfig"] = side_cascade_config
        msg_resp = call_language_server_service(
            "SendUserCascadeMessage",
            side_msg_body,
            timeout=10,
        )
        if "error" in msg_resp:
            detail = f" ({msg_resp['detail']})" if msg_resp.get("detail") else ""
            warnings.append(f"SendUserCascadeMessage 失败: {msg_resp['error']}{detail}")
        else:
            side_prompt_sent = True

    out: Dict[str, Any] = {
        "attached": True,
        "step": "done",
        "side_title": eff_title,
        "new_side_conversation_id": new_side_id,
        "constraints_copied_to": constraints_copied_to,
        "side_prompt_sent": side_prompt_sent,
        "side_prompt_source": side_prompt_source,
    }
    if warnings:
        out["warnings"] = warnings
    return out


def cmd_handoff(args: argparse.Namespace) -> int:
    # 1. 校验交接单与附带侧栏输入来源
    if args.empty and (args.prompt is not None or args.prompt_file is not None):
        print(json.dumps({"ok": False, "error": "--empty 不能与 --prompt 或 --prompt-file 同时使用"}, ensure_ascii=False, indent=2))
        return 1
    if args.prompt is not None and args.prompt_file is not None:
        print(json.dumps({"ok": False, "error": "--prompt 与 --prompt-file 请二选一"}, ensure_ascii=False, indent=2))
        return 1

    with_side = bool(getattr(args, "with_side", False))
    side_title_arg = getattr(args, "side_title", None)
    side_prompt_arg = getattr(args, "side_prompt", None)
    side_prompt_file = getattr(args, "side_prompt_file", None)
    no_side_prompt = bool(getattr(args, "no_side_prompt", False))
    constraints_file = (getattr(args, "constraints_file", None) or "").strip()

    if side_prompt_arg is not None and side_prompt_file is not None:
        print(json.dumps({"ok": False, "error": "--side-prompt 与 --side-prompt-file 请二选一"}, ensure_ascii=False, indent=2))
        return 1
    if no_side_prompt and (side_prompt_arg is not None or side_prompt_file is not None):
        print(json.dumps({"ok": False, "error": "--no-side-prompt 不能与 --side-prompt 或 --side-prompt-file 同时使用"}, ensure_ascii=False, indent=2))
        return 1
    if not with_side and (
        side_title_arg is not None
        or side_prompt_arg is not None
        or side_prompt_file is not None
        or no_side_prompt
        or constraints_file
    ):
        print(json.dumps({"ok": False, "error": "使用 --side-title / --side-prompt / --side-prompt-file / --no-side-prompt / --constraints-file 时请同时开启 --with-side"}, ensure_ascii=False, indent=2))
        return 1

    side_prompt_text = ""
    if with_side:
        if side_prompt_file is not None:
            try:
                with open(side_prompt_file, "r", encoding="utf-8-sig") as fh:
                    side_prompt_text = fh.read().strip()
            except Exception as exc:
                print(json.dumps({"ok": False, "error": f"读取 --side-prompt-file 失败: {exc}"}, ensure_ascii=False, indent=2))
                return 1
        elif side_prompt_arg is not None:
            side_prompt_text = side_prompt_arg.strip()

    eff_side_title = (side_title_arg or "").strip() or "侧边督导 (Leader)"

    prompt_text = ""
    if not args.empty:
        if args.prompt_file is not None:
            try:
                with open(args.prompt_file, "r", encoding="utf-8-sig") as fh:
                    prompt_text = fh.read().strip()
            except Exception as exc:
                print(json.dumps({"ok": False, "error": f"读取 --prompt-file 失败: {exc}"}, ensure_ascii=False, indent=2))
                return 1
        elif args.prompt is not None:
            prompt_text = args.prompt.strip()

        if not prompt_text:
            print(json.dumps({"ok": False, "error": "未提供非空交接单内容，请传 --prompt / --prompt-file，或显式使用 --empty"}, ensure_ascii=False, indent=2))
            return 1

    will_auto_side_prompt = bool(with_side and (not args.empty) and (not side_prompt_text) and (not no_side_prompt))

    # 2. 解析主对话并继承 projectId / environmentId / 标题 / 活跃模型
    ctx = resolve_context(args.main_id)
    profile = load_profile(ctx["app_data_dir"])
    main_id = ctx["main_conversation_id"]
    rpc_data = fetch_conversation_state(main_id) if main_id else {}
    side_traj = is_side_trajectory_error(rpc_data)
    conv = extract_conversation_obj(rpc_data)
    meta = conv.get("metadata", {}) if isinstance(conv, dict) else {}

    meta_project_id = str(meta.get("projectId") or "").strip() if isinstance(meta, dict) else ""
    meta_env_id = str(meta.get("environmentId") or "").strip() if isinstance(meta, dict) else ""
    env_project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    if meta_project_id:
        project_id = meta_project_id
        project_source = "main_conversation.metadata.projectId"
        environment_id = meta_env_id
    elif env_project_id:
        project_id = env_project_id
        project_source = "env.ANTIGRAVITY_PROJECT_ID"
        environment_id = ""
    else:
        project_id = ""
        project_source = "none"
        environment_id = ""

    main_title = extract_conv_title(conv, max_len=80)
    custom_title = (args.title or "").strip()
    if custom_title:
        final_title = custom_title
    elif main_title:
        final_title = main_title if main_title.startswith("[续]") else f"[续] {main_title}"
    else:
        final_title = ""

    if args.tags is None:
        tags = ["handoff"]
    else:
        tags = [t.strip() for t in args.tags.split(",") if t.strip()]

    main_events: List[Dict[str, Any]] = []
    if main_id:
        t_path = find_transcript_path(ctx["brain_root"], main_id)
        main_events, _ = load_transcript(t_path)

    explicit_model = (args.model or "").strip()
    main_exec_cfg: Dict[str, Any] = {
        "user_agent_spec": None,
        "user_config": None,
        "plan_execute": False,
        "plan_model": "",
        "execution_model": "",
        "requested_model": None,
        "workspace_uris": [],
        "static_config": None,
        "fallback_model_name": get_latest_planner_model(main_events),
    }
    side_exec_cfg: Optional[Dict[str, Any]] = None
    if not explicit_model and main_id:
        main_exec_cfg = extract_source_execution_config(main_id, main_events)
        if with_side and ctx.get("is_side_chat") and ctx.get("side_conversation_id"):
            old_side_cfg = extract_source_execution_config(str(ctx["side_conversation_id"]), None)
            if _has_effective_execution_config(old_side_cfg):
                side_exec_cfg = old_side_cfg
        if with_side and side_exec_cfg is None:
            side_exec_cfg = main_exec_cfg

    main_plan_execute = bool((not explicit_model) and main_exec_cfg.get("plan_execute"))
    main_agent_spec, main_cascade_config = (
        build_cascade_message_config(main_exec_cfg) if main_plan_execute else (None, None)
    )
    side_plan_execute = bool((not explicit_model) and side_exec_cfg and side_exec_cfg.get("plan_execute"))
    side_agent_spec, side_cascade_config = (
        build_cascade_message_config(side_exec_cfg) if (with_side and not explicit_model and side_exec_cfg) else (None, None)
    )
    side_plan_model = ""
    if side_plan_execute and isinstance(side_cascade_config, dict):
        raw_side_pc = side_cascade_config.get("plannerConfig")
        if isinstance(raw_side_pc, dict) and raw_side_pc.get("planModel"):
            raw_side_plan_model = str(raw_side_pc["planModel"]).strip()
            mapped_side_plan_model = resolve_orchestrator_model_enum(raw_side_plan_model)
            side_plan_model = mapped_side_plan_model
            if mapped_side_plan_model and mapped_side_plan_model != raw_side_plan_model:
                new_side_pc = dict(raw_side_pc)
                new_side_pc["planModel"] = mapped_side_plan_model
                new_side_cc = dict(side_cascade_config)
                new_side_cc["plannerConfig"] = new_side_pc
                side_cascade_config = new_side_cc

    main_latest_model = str(main_exec_cfg.get("fallback_model_name") or "").strip()

    prof_model = ""
    if isinstance(profile, dict):
        prof_model = str(profile.get("preferred_handoff_model") or "").strip()

    if explicit_model:
        model_val = explicit_model
        model_source = "arg"
    elif main_plan_execute:
        model_val = str(main_exec_cfg.get("plan_model") or main_latest_model or "pro")
        model_source = "main_conversation.plan_execute"
    elif main_latest_model:
        model_val = main_latest_model
        model_source = "main_conversation.latest_model"
    elif prof_model:
        model_val = prof_model
        model_source = "profile.preferred_handoff_model"
    else:
        model_val = "pro"
        model_source = "default"

    fallback_create_model = (
        explicit_model
        or main_latest_model
        or prof_model
        or "pro"
    )
    fallback_create_model_source = (
        "arg"
        if explicit_model
        else (
            "main_conversation.plan_model_fallback"
            if main_plan_execute and main_latest_model
            else (
                "main_conversation.latest_model"
                if main_latest_model
                else ("profile.preferred_handoff_model" if prof_model else "default")
            )
        )
    )

    handoff_channel = "language_server_cascade" if main_plan_execute else "conversation_service"

    if main_plan_execute:
        ws_uris = list(main_exec_cfg.get("workspace_uris") or [])
        start_payload: Dict[str, Any] = {
            "source": "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE",
            "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
        }
        if ws_uris:
            start_payload["workspaceUris"] = ws_uris
        if project_id:
            proj_env: Dict[str, Any] = {"projectId": project_id}
            if environment_id:
                proj_env["environmentId"] = environment_id
            start_payload["projectEnvConfig"] = proj_env
        if tags:
            start_payload["tags"] = tags

        ann_payload: Dict[str, Any] = {"planExecute": True}
        if final_title:
            ann_payload["title"] = final_title
        if tags:
            ann_payload["tags"] = tags

        msg_preview: Dict[str, Any] = {}
        if not args.empty and prompt_text:
            msg_preview = {"items": [{"text": prompt_text}]}
            if main_agent_spec:
                msg_preview["customAgentSpec"] = main_agent_spec
            if main_cascade_config:
                msg_preview["cascadeConfig"] = main_cascade_config

        payload: Dict[str, Any] = {
            "startCascade": start_payload,
            "annotations": ann_payload,
        }
        if msg_preview:
            payload["sendMessage"] = msg_preview
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() or "<ANTIGRAVITY_LS_ADDRESS>"
        url = f"http://{addr}/exa.language_server_pb.LanguageServerService/StartCascade"
    else:
        payload = {
            "model": model_val,
        }
        if project_id:
            payload["projectId"] = project_id
        if project_id and environment_id:
            payload["environmentId"] = environment_id
        if final_title:
            payload["title"] = final_title
        if tags:
            payload["tags"] = tags
        if not args.empty and prompt_text:
            payload["prompt"] = [{"text": prompt_text}]
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() or "<ANTIGRAVITY_LS_ADDRESS>"
        url = f"http://{addr}/product.v1.ConversationService/CreateConversation"

    if args.dry_run:
        dry_out: Dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "url": url,
            "handoff_channel": handoff_channel,
            "plan_execute": main_plan_execute,
            "main_conversation_id": main_id,
            "model_source": model_source,
            "inherited": {
                "project_id": project_id,
                "project_source": project_source,
                "environment_id": environment_id,
                "main_title": main_title,
                "main_latest_model": main_latest_model,
            },
            "payload": payload,
        }
        if main_plan_execute:
            dry_out["plan_model"] = str(main_exec_cfg.get("plan_model") or "")
            dry_out["execution_model"] = str(main_exec_cfg.get("execution_model") or "")
            main_rpc_methods = ["StartCascade", "UpdateConversationAnnotations"]
            if not args.empty and prompt_text:
                main_rpc_methods.append("SendUserCascadeMessage")
            dry_out["rpc_methods"] = main_rpc_methods
        if side_traj:
            dry_out["hint"] = SIDE_QUESTION_HINT
        elif isinstance(rpc_data, dict) and "error" in rpc_data:
            dry_out["main_lookup_error"] = rpc_data["error"]
        if with_side:
            planned_side_prompt_source = (
                "custom" if side_prompt_text else ("auto" if will_auto_side_prompt else "none")
            )
            has_side_prompt = planned_side_prompt_source != "none"
            rpc_methods = ["GetConversationMetadata", "StartCascade", "UpdateConversationAnnotations"]
            if has_side_prompt:
                rpc_methods.append("SendUserCascadeMessage")
            side_plan_dict: Dict[str, Any] = {
                "with_side": True,
                "side_title": eff_side_title,
                "side_plan_execute": side_plan_execute,
                "constraints_file": constraints_file,
                "has_side_prompt": has_side_prompt,
                "side_prompt_source": planned_side_prompt_source,
                "rpc_methods": rpc_methods,
            }
            if side_plan_model:
                side_plan_dict["side_plan_model"] = side_plan_model
            dry_out["side_plan"] = side_plan_dict
        print(json.dumps(dry_out, ensure_ascii=False, indent=2))
        return 0

    # 3. 真实创建新主对话（Orchestrator 走 StartCascade 组合，失败优雅降级 CreateConversation）
    cascade_warnings: List[str] = []
    if main_plan_execute:
        casc_res = create_main_conversation_via_cascade(
            workspace_uris=list(main_exec_cfg.get("workspace_uris") or []),
            project_id=project_id,
            environment_id=environment_id,
            title=final_title,
            tags=tags,
            prompt_text=prompt_text,
            empty=bool(args.empty),
            plan_execute=True,
            custom_agent_spec=main_agent_spec,
            cascade_config=main_cascade_config,
        )
        if casc_res.get("ok"):
            new_main_id = str(casc_res.get("new_conversation_id") or "")
            new_title = str(casc_res.get("title") or final_title or "")
            new_project_id = str(casc_res.get("project_id") or project_id)
            new_env_id = str(casc_res.get("environment_id") or environment_id)
            new_tags = list(casc_res.get("tags") or tags)
            new_prompt_sent = bool(casc_res.get("prompt_sent"))
            new_run_state = str(casc_res.get("run_state") or "")
            cascade_warnings = list(casc_res.get("warnings") or [])
        elif casc_res.get("fallback_recommended"):
            handoff_channel = "conversation_service_fallback"
            main_plan_execute = False
            detail_note = f" ({casc_res['detail']})" if casc_res.get("detail") else ""
            cascade_warnings.append(
                f"StartCascade 建窗失败已降级 CreateConversation: {casc_res.get('error', '')}{detail_note}"
            )
            model_val = fallback_create_model
            model_source = fallback_create_model_source
            fb_payload: Dict[str, Any] = {"model": model_val}
            if project_id:
                fb_payload["projectId"] = project_id
            if project_id and environment_id:
                fb_payload["environmentId"] = environment_id
            if final_title:
                fb_payload["title"] = final_title
            if tags:
                fb_payload["tags"] = tags
            if not args.empty and prompt_text:
                fb_payload["prompt"] = [{"text": prompt_text}]
            resp_data = call_conversation_service("CreateConversation", fb_payload, timeout=15)
            if "error" in resp_data:
                err_out: Dict[str, Any] = {
                    "ok": False,
                    "error": resp_data["error"],
                    "main_conversation_id": main_id,
                    "warnings": cascade_warnings,
                }
                if resp_data.get("detail"):
                    err_out["detail"] = resp_data["detail"]
                if side_traj:
                    err_out["hint"] = SIDE_QUESTION_HINT
                print(json.dumps(err_out, ensure_ascii=False, indent=2))
                return 1
            new_conv = extract_conversation_obj(resp_data)
            new_meta = new_conv.get("metadata", {}) if isinstance(new_conv, dict) else {}
            new_state = new_conv.get("state", {}) if isinstance(new_conv, dict) else {}
            new_main_id = str(new_conv.get("id") or "")
            new_title = extract_conv_title(new_conv) or fb_payload.get("title") or ""
            new_project_id = new_meta.get("projectId") or fb_payload.get("projectId", "")
            new_env_id = new_meta.get("environmentId") or fb_payload.get("environmentId", "")
            new_tags = new_meta.get("tags") or fb_payload.get("tags", [])
            new_prompt_sent = bool(not args.empty and prompt_text)
            new_run_state = new_state.get("runState", "")
            # 主对话已降级为单模型，侧栏勿再强制开启 planExecute（避免和降级后主对话脱节）
            side_plan_execute = False
            side_agent_spec = None
            side_cascade_config = None
        else:
            err_out = {
                "ok": False,
                "step": casc_res.get("step", ""),
                "error": casc_res.get("error", "cascade handoff failed"),
                "main_conversation_id": main_id,
            }
            if casc_res.get("new_conversation_id"):
                err_out["new_conversation_id"] = casc_res["new_conversation_id"]
            if casc_res.get("detail"):
                err_out["detail"] = casc_res["detail"]
            if casc_res.get("warnings"):
                err_out["warnings"] = casc_res["warnings"]
            if side_traj:
                err_out["hint"] = SIDE_QUESTION_HINT
            print(json.dumps(err_out, ensure_ascii=False, indent=2))
            return 1
    else:
        resp_data = call_conversation_service("CreateConversation", payload, timeout=15)
        if "error" in resp_data:
            err_out = {
                "ok": False,
                "error": resp_data["error"],
                "main_conversation_id": main_id,
            }
            if resp_data.get("detail"):
                err_out["detail"] = resp_data["detail"]
            if side_traj:
                err_out["hint"] = SIDE_QUESTION_HINT
            print(json.dumps(err_out, ensure_ascii=False, indent=2))
            return 1

        new_conv = extract_conversation_obj(resp_data)
        new_meta = new_conv.get("metadata", {}) if isinstance(new_conv, dict) else {}
        new_state = new_conv.get("state", {}) if isinstance(new_conv, dict) else {}
        new_main_id = str(new_conv.get("id") or "")
        new_title = extract_conv_title(new_conv) or payload.get("title") or ""
        new_project_id = new_meta.get("projectId") or payload.get("projectId", "")
        new_env_id = new_meta.get("environmentId") or payload.get("environmentId", "")
        new_tags = new_meta.get("tags") or payload.get("tags", [])
        new_prompt_sent = bool(not args.empty and prompt_text)
        new_run_state = new_state.get("runState", "")

    notice_text = "新对话已创建，不会自动切换当前界面窗口，请从左侧会话列表点入新会话。"
    result: Dict[str, Any] = {
        "ok": True,
        "new_conversation_id": new_main_id,
        "title": new_title,
        "model": model_val,
        "model_source": model_source,
        "handoff_channel": handoff_channel,
        "plan_execute": main_plan_execute,
        "project_id": new_project_id,
        "environment_id": new_env_id,
        "tags": new_tags,
        "prompt_sent": new_prompt_sent,
        "run_state": new_run_state,
        "notice": notice_text,
    }
    if main_plan_execute:
        result["plan_model"] = str(main_exec_cfg.get("plan_model") or "")
        result["execution_model"] = str(main_exec_cfg.get("execution_model") or "")
    if cascade_warnings:
        result["warnings"] = cascade_warnings
    if with_side:
        auto_ctx = (
            {
                "new_main_title": result["title"],
                "handoff_prompt": prompt_text,
                "source_main_id": main_id,
            }
            if will_auto_side_prompt
            else None
        )
        side_res = attach_side_conversation(
            new_main_id=new_main_id,
            brain_root=ctx["brain_root"],
            side_title=eff_side_title,
            side_prompt=side_prompt_text,
            constraints_file=constraints_file,
            fallback_main_id=main_id,
            auto_side_prompt_context=auto_ctx,
            side_agent_spec=side_agent_spec,
            side_cascade_config=side_cascade_config,
            side_plan_execute=side_plan_execute,
        )
        result["side_requested"] = True
        result["side_attached"] = bool(side_res.get("attached"))
        result["new_side_conversation_id"] = side_res.get("new_side_conversation_id", "")
        result["side_title"] = side_res.get("side_title", eff_side_title)
        result["constraints_copied_to"] = side_res.get("constraints_copied_to", "")
        result["side_prompt_sent"] = bool(side_res.get("side_prompt_sent"))
        result["side_prompt_source"] = side_res.get("side_prompt_source", "none")
        if side_res.get("attached"):
            if side_res.get("side_prompt_sent"):
                result["notice"] = "新对话及附带侧边督导均已创建并自动接班盯控，不会自动切换当前界面窗口，请从左侧会话列表点入新会话并在侧边栏查看督导进展。"
            else:
                result["notice"] = "新对话及附带侧栏均已创建，不会自动切换当前界面窗口，请从左侧会话列表点入新会话并在侧边栏打开督导会话。"
        else:
            step_lbl = str(side_res.get("step") or "").strip()
            err_lbl = str(side_res.get("error") or "").strip()
            result["side_error"] = f"{step_lbl}: {err_lbl}".strip(": ")
            result["notice"] = "新对话已创建（附带侧栏挂载失败已降级保留新对话），不会自动切换当前界面窗口，请从左侧会话列表点入新会话。"
        if side_res.get("warnings"):
            result["side_warnings"] = side_res["warnings"]
    if side_traj:
        result["hint"] = SIDE_QUESTION_HINT
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def parse_iso_datetime(ts: str) -> Optional[datetime]:
    """解析 Z 或带偏移量的 ISO-8601 时间戳为 UTC aware datetime。"""
    raw = (ts or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def detect_blocking_signals(text: str) -> List[str]:
    """从任务日志尾部文本中精准识别人工介入/阻塞信号（严格排除 false 布尔字段误报）。"""
    if not text:
        return []

    cleaned = clean_false_positive_text(text)
    low = cleaned.lower()
    patterns: List[Tuple[str, str]] = [
        ("验证码/captcha", r"(验证码|captcha)"),
        ("扫码登录", r"(扫码|请登录|login required|need login|未登录)"),
        ("滑块/风控", r"(滑块|风控|rate limit|too many requests|http\s*429)"),
        ("等待人工输入", r"(等待输入|waiting for input|press any key|enter password|请输入密码)"),
        ("明确阻塞标记(blocked:true)", r'"[A-Za-z0-9_]*blocked[A-Za-z0-9_]*"\s*:\s*true\b'),
        ("执行超时(timeout)", r"(timed out|timeoutexpired|request timeout|等待超时|操作超时|运行超时|执行超时)"),
    ]

    found: List[str] = []
    for label, pat in patterns:
        if re.search(pat, low, flags=re.IGNORECASE):
            found.append(label)
    return found


def detect_pending_user_interaction(events: List[Dict[str, Any]]) -> List[str]:
    """识别 transcript 末尾尚未返回结果的阻塞式人工交互工具调用（ask_question / RequestFeedback）。"""
    if not events:
        return []
    last_p_idx = -1
    for idx in range(len(events) - 1, -1, -1):
        if events[idx].get("type") == "PLANNER_RESPONSE":
            last_p_idx = idx
            break
    if last_p_idx < 0:
        return []

    tail_after = events[last_p_idx + 1:]
    if any(ev.get("type") == "USER_INPUT" for ev in tail_after):
        return []

    tcs = events[last_p_idx].get("tool_calls") or []
    if not isinstance(tcs, list) or not tcs:
        return []

    post_results = sum(1 for ev in tail_after if ev.get("type") in ("GENERIC", "ERROR_MESSAGE"))
    if post_results >= len(tcs):
        return []

    signals: List[str] = []
    for tc in tcs:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("name") or "").strip()
        if name == "ask_question" and "等待用户回答 ask_question" not in signals:
            signals.append("等待用户回答 ask_question")
        elif name in ("write_file", "edit_file"):
            args_dict = parse_tool_args(tc.get("args"))
            art_meta = args_dict.get("ArtifactMetadata")
            if isinstance(art_meta, dict) and art_meta.get("RequestFeedback") is True:
                sig = "等待用户审阅计划/产物 (RequestFeedback)"
                if sig not in signals:
                    signals.append(sig)
    return signals


def detect_unconsumed_message_while_idle(
    events: List[Dict[str, Any]],
    run_state: str,
    max_step: int,
    sent_after_step: Optional[int] = None,
) -> bool:
    """在主对话处于 RUN_STATE_IDLE 时，快速检测 send_message 派单是否未被自动唤醒消费。"""
    if run_state != "RUN_STATE_IDLE":
        return False
    if sent_after_step is not None and max_step <= sent_after_step:
        return True

    last_p_idx = -1
    for idx in range(len(events) - 1, -1, -1):
        if events[idx].get("type") == "PLANNER_RESPONSE":
            last_p_idx = idx
            break
    for ev in events[last_p_idx + 1:]:
        if ev.get("type") == "SYSTEM_MESSAGE":
            content = str(ev.get("content") or "")
            if "[Message]" in content:
                return True
    return False


def read_file_tail(filepath: str, max_bytes: int = 32768, tail_lines: int = 20) -> str:
    """仅读取文件尾部最多 max_bytes 字节并提取末尾 tail_lines 行，防止大日志 OOM。"""
    if not filepath or not os.path.isfile(filepath):
        return ""
    eff_bytes = max_bytes if isinstance(max_bytes, int) and max_bytes > 0 else 32768
    eff_lines = tail_lines if isinstance(tail_lines, int) and tail_lines > 0 else 20
    try:
        with open(filepath, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            offset = max(0, size - eff_bytes)
            fh.seek(offset)
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if offset > 0 and len(lines) > 1:
            # 截断读取时第一行可能是从半截开始，丢弃以保证行完整性
            lines = lines[1:]
        return "\n".join(lines[-eff_lines:]).strip()
    except Exception:
        return ""


def analyze_watchdog(
    events: List[Dict[str, Any]],
    conv_dir: str,
    run_state: str,
    stall_minutes: int = 5,
    tail_lines: int = 20,
    active_children: Optional[List[Dict[str, str]]] = None,
    sent_after_step: Optional[int] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """分析主对话停滞时间、后台任务活跃度、子代理状态、人工交互阻塞与 IDLE 未唤醒问题。"""
    eff_stall_min = stall_minutes if isinstance(stall_minutes, int) and stall_minutes > 0 else 5
    eff_tail_lines = tail_lines if isinstance(tail_lines, int) and tail_lines > 0 else 20
    now_epoch = float(now_ts) if now_ts is not None else datetime.now(timezone.utc).timestamp()
    active_children_list = list(active_children) if active_children else []

    max_step = -1
    last_event_at = ""
    last_dt: Optional[datetime] = None
    for obj in events:
        step_idx = obj.get("step_index")
        if isinstance(step_idx, int) and step_idx > max_step:
            max_step = step_idx
    for obj in reversed(events):
        ts = str(obj.get("created_at") or "").strip()
        if ts:
            parsed = parse_iso_datetime(ts)
            if parsed is not None:
                last_event_at = ts
                last_dt = parsed
                break

    idle_seconds: Optional[int] = None
    if last_dt is not None:
        diff_sec = int(now_epoch - last_dt.timestamp())
        idle_seconds = max(0, diff_sec)

    tasks_dir = os.path.join(conv_dir, ".system_generated", "tasks") if conv_dir else ""
    non_empty_logs: List[Tuple[float, str, int, str]] = []
    if tasks_dir and os.path.isdir(tasks_dir):
        try:
            for fn in os.listdir(tasks_dir):
                fp = os.path.join(tasks_dir, fn)
                if not os.path.isfile(fp):
                    continue
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if st.st_size > 0:
                    non_empty_logs.append((st.st_mtime, fn, st.st_size, fp))
        except OSError:
            pass

    finished_tasks = set()
    for obj in events:
        if obj.get("type") in ("SYSTEM_MESSAGE", "GENERIC"):
            ev_txt = str(obj.get("content") or "")
            for m in re.finditer(r'Task id "[^"]*/([^/"]+)" finished', ev_txt):
                finished_tasks.add(m.group(1))
            for m in re.finditer(r'(task-\d+)[^\n]*finished with result', ev_txt):
                finished_tasks.add(m.group(1))

    non_empty_logs.sort(key=lambda x: x[0], reverse=True)
    unfinished_logs = [item for item in non_empty_logs if os.path.splitext(item[1])[0] not in finished_tasks]
    finished_logs = [item for item in non_empty_logs if os.path.splitext(item[1])[0] in finished_tasks]

    all_signals: List[str] = []
    seen_signals = set()

    def _add_signal(sig: str) -> None:
        if sig and sig not in seen_signals:
            seen_signals.add(sig)
            all_signals.append(sig)

    active_task_log_idle_seconds: Optional[int] = None
    unfinished_records: List[Dict[str, Any]] = []
    for mtime, fn, size_bytes, fp in unfinished_logs[:5]:
        tail_text = read_file_tail(fp, tail_lines=eff_tail_lines)
        is_stale = bool(last_dt is not None and mtime < last_dt.timestamp() - 300)
        log_idle = max(0, int(now_epoch - mtime))
        if active_task_log_idle_seconds is None or log_idle < active_task_log_idle_seconds:
            active_task_log_idle_seconds = log_idle

        signals = detect_blocking_signals(tail_text)
        # 未完成任务即使久未刷新，也必须保留其阻塞信号，不得因 is_stale 吞掉真实卡死信息
        for sig in signals:
            _add_signal(sig)

        mtime_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        unfinished_records.append({
            "file": fn,
            "size_bytes": size_bytes,
            "mtime": mtime_str,
            "is_finished": False,
            "is_stale": is_stale,
            "blocking_signals": signals,
            "tail_preview": truncate_text(tail_text, 1200),
        })

    latest_task_logs: List[Dict[str, Any]] = unfinished_records[:4]
    if len(latest_task_logs) < 4:
        need = 4 - len(latest_task_logs)
        for mtime, fn, size_bytes, fp in finished_logs[:need]:
            tail_text = read_file_tail(fp, tail_lines=eff_tail_lines)
            is_stale = bool(last_dt is not None and mtime < last_dt.timestamp() - 300)
            signals = detect_blocking_signals(tail_text)
            mtime_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
            latest_task_logs.append({
                "file": fn,
                "size_bytes": size_bytes,
                "mtime": mtime_str,
                "is_finished": True,
                "is_stale": is_stale,
                "blocking_signals": signals,
                "tail_preview": truncate_text(tail_text, 1200),
            })

    pending_interaction_signals = detect_pending_user_interaction(events)
    for sig in pending_interaction_signals:
        _add_signal(sig)

    idle_candidates = [x for x in (idle_seconds, active_task_log_idle_seconds) if x is not None]
    effective_idle_seconds: Optional[int] = min(idle_candidates) if idle_candidates else None

    stall_sec = eff_stall_min * 60
    idle_wakeup_warning = ""
    if run_state == "RUN_STATE_RUNNING":
        if all_signals:
            diagnosis = "STALLED_OR_BLOCKED"
        elif (
            active_task_log_idle_seconds is not None
            and active_task_log_idle_seconds < stall_sec
            and idle_seconds is not None
            and idle_seconds >= stall_sec
        ):
            diagnosis = "ACTIVE_BACKGROUND_TASK"
        elif active_children_list and idle_seconds is not None and idle_seconds >= stall_sec:
            diagnosis = "WAITING_SUBAGENT"
        elif effective_idle_seconds is not None and effective_idle_seconds >= stall_sec:
            diagnosis = "STALLED_OR_BLOCKED"
        else:
            diagnosis = "ACTIVE_RUNNING"
    elif run_state == "RUN_STATE_CANCELLING":
        diagnosis = "CANCELLING"
    elif run_state == "RUN_STATE_IDLE":
        if detect_unconsumed_message_while_idle(events, run_state, max_step, sent_after_step):
            diagnosis = "IDLE_NOT_AWAKENED"
            _add_signal("IDLE主对话未被send_message自动唤醒（需用户主窗口轻推唤醒）")
            idle_wakeup_warning = (
                "检测到主对话处于 RUN_STATE_IDLE 且存在未被唤醒消费的派单/消息，"
                "请立即请用户在主窗口轻推唤醒，勿继续空等。"
            )
        else:
            diagnosis = "IDLE"
            idle_wakeup_warning = (
                "主对话当前处于 RUN_STATE_IDLE：Antigravity 中 send_message 可能无法自动唤醒 IDLE 主对话，"
                "派单后请设 15~30s 短探测并用 watchdog --sent-after-step 核查。"
            )
    else:
        diagnosis = "UNKNOWN"

    return {
        "diagnosis": diagnosis,
        "stall_threshold_minutes": eff_stall_min,
        "last_event_at": last_event_at,
        "idle_seconds": idle_seconds,
        "effective_idle_seconds": effective_idle_seconds,
        "active_task_log_idle_seconds": active_task_log_idle_seconds,
        "active_children": active_children_list,
        "pending_interaction_signals": pending_interaction_signals,
        "idle_wakeup_warning": idle_wakeup_warning,
        "blocking_signals": all_signals,
        "latest_task_logs": latest_task_logs,
    }


def cmd_watchdog(args: argparse.Namespace) -> int:
    ctx = resolve_context(args.main_id)
    main_id = ctx["main_conversation_id"]
    rpc_data = fetch_conversation_state(main_id)
    child_info = fetch_child_conversations(main_id, ctx["side_conversation_id"])
    t_path = find_transcript_path(ctx["brain_root"], main_id)
    events, max_step = load_transcript(t_path)
    conv_dir = os.path.join(ctx["brain_root"], main_id) if main_id else ""

    conv = extract_conversation_obj(rpc_data)
    state = conv.get("state", {}) if isinstance(conv, dict) else {}
    run_state = state.get("runState", "")
    main_title = extract_conv_title(conv)
    side_traj = is_side_trajectory_error(rpc_data)

    wd = analyze_watchdog(
        events,
        conv_dir,
        run_state,
        stall_minutes=args.stall_minutes,
        tail_lines=args.tail_lines,
        active_children=child_info.get("active_children"),
        sent_after_step=args.sent_after_step,
    )

    if args.json:
        out: Dict[str, Any] = {
            "side_conversation_id": ctx["side_conversation_id"],
            "main_conversation_id": main_id,
            "is_side_chat": bool(ctx["is_side_chat"] or side_traj),
            "main_run_state": run_state,
            "main_title": main_title,
            "max_step": max_step,
            **wd,
        }
        if "error" in rpc_data:
            out["rpc_error"] = rpc_data["error"]
            if rpc_data.get("detail"):
                out["rpc_error_detail"] = rpc_data["detail"]
        if child_info.get("error"):
            out["child_lookup_error"] = child_info["error"]
        if side_traj:
            out["hint"] = SIDE_QUESTION_HINT
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    run_label = run_state or rpc_data.get("error") or "UNKNOWN"
    print(f"MAIN={main_id} | RUN_STATE={run_label} | DIAGNOSIS={wd['diagnosis']} | MAX_STEP={max_step}")
    if main_title:
        print(f"TITLE={main_title}")
    if side_traj:
        print(f"[HINT] {SIDE_QUESTION_HINT}")
    if wd.get("idle_wakeup_warning"):
        print(f"[WARN] {wd['idle_wakeup_warning']}")
    print()

    print("=== 主对话停滞 / 卡死诊断 (Watchdog) ===")
    idle_str = f"{wd['idle_seconds']}s" if wd["idle_seconds"] is not None else "未知"
    eff_str = f"{wd['effective_idle_seconds']}s" if wd["effective_idle_seconds"] is not None else "未知"
    print(
        f"- 最新事件时间: {wd['last_event_at'] or '无'} | transcript静默: {idle_str} | "
        f"综合静默(含后台日志): {eff_str} (停滞阈值: {wd['stall_threshold_minutes']} 分钟)"
    )
    if wd["active_task_log_idle_seconds"] is not None:
        print(f"- 未完成后台任务日志最新刷新距今: {wd['active_task_log_idle_seconds']}s")
    if wd["active_children"]:
        sub_labels = [f"{c['id'][:8]}({c['title'] or c['run_state']})" for c in wd["active_children"]]
        print(f"- 运行中子代理 ({len(wd['active_children'])}): {', '.join(sub_labels)}")
    sig_str = ", ".join(wd["blocking_signals"]) if wd["blocking_signals"] else "无"
    print(f"- 阻塞/人工介入信号: {sig_str}")
    print()

    print("=== 最近后台任务日志 (未完成优先, latest <= 4) ===")
    if wd["latest_task_logs"]:
        for item in wd["latest_task_logs"]:
            item_sig = ", ".join(item["blocking_signals"]) if item["blocking_signals"] else "无"
            state_lbl = "已完成" if item["is_finished"] else "运行中/未闭合"
            print(
                f"- {item['file']} [{state_lbl}] ({item['size_bytes']} bytes, mtime={item['mtime']}) | "
                f"命中信号: {item_sig}"
            )
            if item["tail_preview"]:
                for line in item["tail_preview"].splitlines():
                    print(f"    {line}")
            else:
                print("    (日志内容为空)")
    else:
        print("(无非空后台任务日志)")

    return 0


def find_git_root(start_path: str) -> Optional[str]:
    """从文件或目录路径向上探测最近的 .git 根目录。"""
    if not start_path:
        return None
    cur = os.path.abspath(start_path)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    if not os.path.isdir(cur):
        # 路径尚不存在或已移动时，向上回溯到第一个存在的父目录
        parent = os.path.dirname(cur)
        while parent and parent != cur and not os.path.isdir(cur):
            cur = parent
            parent = os.path.dirname(cur)
        if not os.path.isdir(cur):
            return None

    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            return None
        cur = parent


def extract_modified_files_from_events(
    events: List[Dict[str, Any]],
    after_step: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """从 transcript 中提取 edit_file / write_file 涉及的文件清单（去重保序，支持 --after-step 过滤）。"""
    records: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for obj in events:
        if after_step is not None:
            step_idx = obj.get("step_index")
            if not isinstance(step_idx, int) or step_idx <= after_step:
                continue
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        tcs = obj.get("tool_calls") or []
        if not isinstance(tcs, list):
            continue
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("name") or "")
            if name not in ("edit_file", "write_file"):
                continue
            args_dict = parse_tool_args(tc.get("args"))
            for key in ("Path", "path", "TargetFile"):
                raw_p = args_dict.get(key)
                if isinstance(raw_p, str) and raw_p.strip():
                    clean_p = raw_p.strip().strip('"')
                    norm_k = os.path.normcase(clean_p)
                    if norm_k not in records:
                        records[norm_k] = {
                            "path": clean_p,
                            "count": 0,
                            "tools": [],
                        }
                        order.append(norm_k)
                    rec = records[norm_k]
                    rec["count"] += 1
                    if name not in rec["tools"]:
                        rec["tools"].append(name)
                    break

    result: List[Dict[str, Any]] = []
    for k in order:
        rec = records[k]
        p = rec["path"]
        exists = os.path.isfile(p)
        size_bytes: Optional[int] = None
        mtime_str = ""
        if exists:
            try:
                st = os.stat(p)
                size_bytes = st.st_size
                mtime_str = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            except OSError:
                pass
        result.append({
            "path": p,
            "count": rec["count"],
            "tools": rec["tools"],
            "exists": exists,
            "size_bytes": size_bytes,
            "mtime": mtime_str,
        })
    return result


def run_git_readonly(repo_root: str, git_args: List[str]) -> Tuple[int, str, str]:
    """只读执行 git 命令，确保 UTF-8 解码与 10 秒超时保护（保留首行前导空格）。"""
    try:
        proc = subprocess.run(
            ["git", "-C", repo_root, *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        return proc.returncode, proc.stdout.rstrip("\r\n"), proc.stderr.strip()
    except Exception as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"


def parse_git_status_map(status_stdout: str) -> Dict[str, Tuple[str, str]]:
    """解析 git status --short 输出为 {normcase_slash_path: (status_code, display_rel_path)}。"""
    mapping: Dict[str, Tuple[str, str]] = {}
    if not status_stdout:
        return mapping
    for raw_line in status_stdout.splitlines():
        if len(raw_line) < 4:
            continue
        code = raw_line[:2]
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ")[-1].strip()
        path_part = path_part.strip('"').replace("\\", "/").lstrip("./")
        if path_part:
            mapping[os.path.normcase(path_part)] = (code.strip() or code, path_part)
    return mapping


def to_repo_rel_norm(file_path: str, repo_root: str) -> Tuple[str, str]:
    """将文件路径转换为相对于 repo_root 的标准化斜杠路径，返回 (normcase_key, display_rel)。"""
    abs_repo = os.path.abspath(repo_root)
    if os.path.isabs(file_path):
        try:
            rel = os.path.relpath(os.path.abspath(file_path), abs_repo)
        except ValueError:
            rel = file_path
    else:
        rel = file_path
    rel_slash = rel.replace("\\", "/")
    if rel_slash.startswith("./"):
        rel_slash = rel_slash[2:]
    return os.path.normcase(rel_slash), rel_slash


def print_single_git_repo_diff(
    repo_root: str,
    repo_source: str,
    touched_items: List[Dict[str, Any]],
    stat_only: bool,
    max_lines: int,
) -> None:
    """输出单个 Git 仓库的触碰对照、状态与统计/补丁。"""
    print(f"GIT_REPO={repo_root} | DETECTED_FROM={repo_source}")
    print()

    rc_st, out_st, err_st = run_git_readonly(
        repo_root, ["-c", "core.quotepath=false", "status", "--short", "-uall"]
    )
    status_map = parse_git_status_map(out_st) if rc_st == 0 else {}

    touched_rel_keys = set()
    print("=== MAIN CONVERSATION TOUCHED FILES IN REPO ===")
    if touched_items:
        for item in touched_items:
            rel_key, rel_disp = to_repo_rel_norm(item["path"], repo_root)
            touched_rel_keys.add(rel_key)
            tools_label = ",".join(item["tools"])
            st_info = status_map.get(rel_key)
            if st_info:
                st_code = st_info[0]
                st_note = f"git={st_code} [Untracked新建]" if st_code == "??" else f"git={st_code}"
            else:
                st_note = "git=clean(已提交或未产生工作区差异)" if item["exists"] else "文件不存在/已删除"
            print(f"- {rel_disp} | {tools_label} x{item['count']} | {st_note}")
    else:
        print("(主对话当前筛选范围内未直接通过 edit_file/write_file 触碰该仓库文件)")
    print()

    print("=== git status --short ===")
    if rc_st == 0:
        print(out_st or "(工作区干净)")
        if touched_rel_keys and status_map:
            unrelated = [k for k in status_map if k not in touched_rel_keys]
            if unrelated:
                print(
                    f"[提示] 工作区另有 {len(unrelated)} 个非本次主对话日志直接编辑的变更路径，"
                    "审计时请与主对话触碰清单隔离区分。"
                )
    else:
        print(f"(git status 执行失败: {err_st})")
    print()

    rc_ds, out_ds, err_ds = run_git_readonly(repo_root, ["diff", "--stat"])
    print("=== git diff --stat (未暂存) ===")
    if rc_ds == 0:
        print(out_ds or "(无未暂存变更)")
    else:
        print(f"(git diff --stat 执行失败: {err_ds})")
    print()

    rc_cs, out_cs, err_cs = run_git_readonly(repo_root, ["diff", "--cached", "--stat"])
    print("=== git diff --cached --stat (已暂存) ===")
    if rc_cs == 0:
        print(out_cs or "(无已暂存变更)")
    else:
        print(f"(git diff --cached --stat 执行失败: {err_cs})")

    if not stat_only:
        rc_df, out_df, err_df = run_git_readonly(repo_root, ["diff"])
        if rc_df == 0 and not out_df:
            rc_df, out_df, err_df = run_git_readonly(repo_root, ["diff", "--cached"])
            diff_title = f"=== git diff --cached (最多 {max_lines} 行) ==="
        else:
            diff_title = f"=== git diff (最多 {max_lines} 行) ==="
        print()
        print(diff_title)
        if rc_df == 0:
            if out_df:
                lines = out_df.splitlines()
                for ln in lines[:max_lines]:
                    print(ln)
                if len(lines) > max_lines:
                    print(f"... [truncated {len(lines) - max_lines} more lines]")
            else:
                print("(无 diff 文本)")
        else:
            print(f"(git diff 执行失败: {err_df})")


def cmd_diff(args: argparse.Namespace) -> int:
    ctx = resolve_context(args.main_id)
    main_id = ctx["main_conversation_id"]
    rpc_data = fetch_conversation_state(main_id)
    t_path = find_transcript_path(ctx["brain_root"], main_id)
    events, max_step = load_transcript(t_path)
    side_traj = is_side_trajectory_error(rpc_data)

    modified_files = extract_modified_files_from_events(events, after_step=args.after_step)
    max_lines = args.max_lines if args.max_lines > 0 else 120

    print(f"MAIN={main_id} | MAX_STEP={max_step}")
    if args.after_step is not None:
        print(f"AFTER_STEP={args.after_step}")
    if side_traj:
        print(f"[HINT] {SIDE_QUESTION_HINT}")

    if args.repo:
        git_root = find_git_root(args.repo)
        if not git_root:
            print(f"GIT_REPO=未检测到（指定目录 {args.repo} 不在 Git 仓库中或不存在）")
            print()
            print("=== 非 Git 目录文件变更清单 ===")
            if modified_files:
                for item in modified_files:
                    tools_label = ",".join(item["tools"])
                    if item["exists"]:
                        print(
                            f"- {item['path']} | 存在 | {item['size_bytes']} bytes | "
                            f"mtime={item['mtime']} | {tools_label} x{item['count']}"
                        )
                    else:
                        print(f"- {item['path']} | 不存在/已删除 | {tools_label} x{item['count']}")
            else:
                print("(主对话日志中无 edit_file / write_file 文件变更记录)")
            return 0

        abs_repo_norm = os.path.normcase(os.path.abspath(git_root))
        repo_touched = [
            item
            for item in modified_files
            if (find_git_root(item["path"]) and os.path.normcase(os.path.abspath(find_git_root(item["path"]) or "")) == abs_repo_norm)
        ]
        print_single_git_repo_diff(
            git_root,
            f"--repo ({args.repo})",
            repo_touched,
            stat_only=args.stat_only,
            max_lines=max_lines,
        )
        return 0

    # 自动按多 Git 仓库分组，并将不在任何 Git 仓库中的文件单独保留
    repo_order: List[str] = []
    repo_roots: Dict[str, str] = {}
    repo_sources: Dict[str, str] = {}
    repo_touched_map: Dict[str, List[Dict[str, Any]]] = {}
    non_git_files: List[Dict[str, Any]] = []

    for item in modified_files:
        found = find_git_root(item["path"])
        if found:
            rk = os.path.normcase(os.path.abspath(found))
            if rk not in repo_roots:
                repo_order.append(rk)
                repo_roots[rk] = found
                repo_sources[rk] = f"touched_file ({item['path']})"
                repo_touched_map[rk] = []
            repo_touched_map[rk].append(item)
        else:
            non_git_files.append(item)

    if not repo_order and not non_git_files:
        found_cwd = find_git_root(os.getcwd())
        if found_cwd:
            rk = os.path.normcase(os.path.abspath(found_cwd))
            repo_order.append(rk)
            repo_roots[rk] = found_cwd
            repo_sources[rk] = f"cwd ({os.getcwd()})"
            repo_touched_map[rk] = []

    if repo_order:
        if len(repo_order) > 1:
            print(f"DETECTED_GIT_REPOS={len(repo_order)}")
        for idx, rk in enumerate(repo_order, 1):
            if len(repo_order) > 1:
                print()
                print(f"================ [Repo {idx}/{len(repo_order)}] ================")
            print_single_git_repo_diff(
                repo_roots[rk],
                repo_sources[rk],
                repo_touched_map[rk],
                stat_only=args.stat_only,
                max_lines=max_lines,
            )

        if non_git_files:
            print()
            print("=== 非 Git 仓库触碰文件清单 ===")
            for item in non_git_files:
                tools_label = ",".join(item["tools"])
                if item["exists"]:
                    print(
                        f"- {item['path']} | 存在 | {item['size_bytes']} bytes | "
                        f"mtime={item['mtime']} | {tools_label} x{item['count']}"
                    )
                else:
                    print(f"- {item['path']} | 不存在/已删除 | {tools_label} x{item['count']}")
        return 0

    # 全部触碰文件与当前目录均非 Git 仓库时的优雅降级
    print("GIT_REPO=未检测到（自动探测改动文件及当前目录均不在 Git 仓库中）")
    print()
    print("=== 非 Git 目录文件变更清单 ===")
    if non_git_files:
        for item in non_git_files:
            tools_label = ",".join(item["tools"])
            if item["exists"]:
                print(
                    f"- {item['path']} | 存在 | {item['size_bytes']} bytes | "
                    f"mtime={item['mtime']} | {tools_label} x{item['count']}"
                )
            else:
                print(f"- {item['path']} | 不存在/已删除 | {tools_label} x{item['count']}")
    else:
        print("(主对话日志中无 edit_file / write_file 文件变更记录)")
    return 0


def derive_preferred_tier(model_counts: Dict[str, int]) -> Tuple[str, str]:
    """根据历史对话高频模型推导推荐的 CreateConversation 模型档位。"""
    if not model_counts:
        return "pro", ""
    primary_model = max(model_counts.items(), key=lambda x: x[1])[0]
    low = primary_model.lower()
    if "flash_lite" in low or "flash-lite" in low:
        return "flash_lite", primary_model
    if "flash" in low:
        return "flash", primary_model
    return "pro", primary_model


def cmd_init(args: argparse.Namespace) -> int:
    ctx = resolve_context(None)
    app_data_dir = ctx["app_data_dir"]
    brain_root = ctx["brain_root"]
    profile_path = get_profile_path(app_data_dir)

    existing = load_profile(app_data_dir)
    if existing is not None and not args.force:
        if args.json:
            print(json.dumps({"ok": True, "reused_existing": True, "profile_path": profile_path, "profile": existing}, ensure_ascii=False, indent=2))
            return 0
        print(f"已存在本地预设文件: {profile_path}（如需重新扫描校准，请加 --force）")
        print(json.dumps(existing, ensure_ascii=False, indent=2))
        return 0

    compaction_samples: Dict[str, List[int]] = {}
    planner_model_counts: Dict[str, int] = {}
    stateful_tool_counts: Dict[str, int] = {}
    conv_max_churns: List[int] = []
    zh_chars = 0
    en_chars = 0
    git_cmd_hits = 0
    wiki_hits = 0
    scanned_conversations = 0

    max_convs = args.max_conversations if isinstance(args.max_conversations, int) and args.max_conversations >= 0 else 100

    if os.path.isdir(brain_root):
        try:
            conv_ids = os.listdir(brain_root)
        except OSError:
            conv_ids = []

        candidates: List[Tuple[float, str, str]] = []
        for conv_id in conv_ids:
            conv_dir = os.path.join(brain_root, conv_id)
            if not os.path.isdir(conv_dir):
                continue
            t_path = find_transcript_path(brain_root, conv_id)
            if not t_path:
                continue
            try:
                mtime = os.path.getmtime(t_path)
            except OSError:
                mtime = 0.0
            candidates.append((mtime, conv_id, t_path))

        # 按最近修改时间倒序，优先校准最近活跃主对话，防止超大规模历史扫描超时
        candidates.sort(key=lambda x: x[0], reverse=True)

        for _, conv_id, t_path in candidates:
            if max_convs > 0 and scanned_conversations >= max_convs:
                break

            # 仅通过首条有效事件的 step_index 判断：主对话首条均为 0，侧边 /btw 分叉均 > 0
            first_step: Optional[int] = None
            has_first_obj = False
            try:
                with open(t_path, "r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        s_line = raw_line.strip()
                        if not s_line:
                            continue
                        try:
                            first_obj = json.loads(s_line)
                        except Exception:
                            continue
                        if isinstance(first_obj, dict):
                            has_first_obj = True
                            step_val = first_obj.get("step_index")
                            if isinstance(step_val, int):
                                first_step = step_val
                            break
            except Exception:
                continue

            if not has_first_obj:
                continue
            if isinstance(first_step, int) and first_step > 0:
                continue

            events, _ = load_transcript(t_path)
            if not events:
                continue
            scanned_conversations += 1

            # 1) 压缩阈值样本（严格按 CHECKPOINT 前紧邻有效 PLANNER_RESPONSE 统计）
            last_valid_model = ""
            last_valid_ctx = 0
            first_model_recorded = False
            conv_tool_calls: List[Dict[str, Any]] = []

            for idx, obj in enumerate(events):
                ev_type = obj.get("type")
                if ev_type == "USER_INPUT":
                    content = str(obj.get("content") or "")
                    for ch in content:
                        if "\u4e00" <= ch <= "\u9fff":
                            zh_chars += 1
                        elif ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
                            en_chars += 1
                elif ev_type == "PLANNER_RESPONSE":
                    m = str(obj.get("model") or "").strip()
                    ctx_tok = get_event_context_tokens(obj)
                    if m and not first_model_recorded:
                        planner_model_counts[m] = planner_model_counts.get(m, 0) + 1
                        first_model_recorded = True
                    if ctx_tok > 0:
                        last_valid_ctx = ctx_tok
                        if m:
                            last_valid_model = m
                    tcs = obj.get("tool_calls") or []
                    if isinstance(tcs, list):
                        for tc in tcs:
                            if isinstance(tc, dict):
                                conv_tool_calls.append(tc)
                elif ev_type == "CHECKPOINT":
                    pre_tok = last_valid_ctx if last_valid_ctx > 0 else get_event_context_tokens(obj)
                    model_key = last_valid_model
                    if not model_key:
                        for nxt in events[idx + 1:]:
                            if nxt.get("type") == "PLANNER_RESPONSE":
                                nm = str(nxt.get("model") or "").strip()
                                if nm:
                                    model_key = nm
                                    break
                    if model_key and pre_tok > 0:
                        compaction_samples.setdefault(model_key, []).append(pre_tok)

            # 2) 工具生态、40步滑动窗口编辑 churn、Git 与 Wiki 习惯聚合（不保存任何文件路径原文）
            call_edit_targets: List[Optional[str]] = []
            for tc in conv_tool_calls:
                name = str(tc.get("name") or "")
                args_dict = parse_tool_args(tc.get("args"))
                cmd_low = str(args_dict.get("CommandLine") or "").lower()

                if "git " in cmd_low or cmd_low.startswith("git"):
                    git_cmd_hits += 1
                if ".project-wiki" in cmd_low:
                    wiki_hits += 1

                edit_target: Optional[str] = None
                if name in ("edit_file", "write_file", "read_file"):
                    for key in ("Path", "path", "TargetFile"):
                        raw_p = args_dict.get(key)
                        if isinstance(raw_p, str) and raw_p.strip():
                            p_low = raw_p.lower()
                            if ".project-wiki" in p_low:
                                wiki_hits += 1
                            if name in ("edit_file", "write_file"):
                                edit_target = os.path.normcase(raw_p.strip().strip('"'))
                            break
                call_edit_targets.append(edit_target)

            # 以 40 次工具调用为滑动窗口计算单文件最大修改次数峰值（先移除过期左端，确保窗口长度严格 <= 40）
            window_size = 40
            win_counts: Dict[str, int] = {}
            peak_window_churn = 0
            for idx_t, target_k in enumerate(call_edit_targets):
                if idx_t >= window_size:
                    old_k = call_edit_targets[idx_t - window_size]
                    if old_k is not None:
                        rem = win_counts.get(old_k, 0) - 1
                        if rem <= 0:
                            win_counts.pop(old_k, None)
                        else:
                            win_counts[old_k] = rem
                if target_k is not None:
                    win_counts[target_k] = win_counts.get(target_k, 0) + 1
                    if win_counts[target_k] > peak_window_churn:
                        peak_window_churn = win_counts[target_k]
            if peak_window_churn > 0:
                conv_max_churns.append(peak_window_churn)

            for tag in detect_stateful_tools_in_calls(conv_tool_calls):
                stateful_tool_counts[tag] = stateful_tool_counts.get(tag, 0) + 1

    model_thresholds: Dict[str, Dict[str, int]] = {}
    for m, vals in sorted(compaction_samples.items()):
        med = int(round(statistics.median(vals)))
        model_thresholds[m] = {
            "threshold": med,
            "samples": len(vals),
        }

    preferred_tier, primary_model = derive_preferred_tier(planner_model_counts)
    sorted_stateful = [
        tag for tag, _ in sorted(stateful_tool_counts.items(), key=lambda x: (-x[1], x[0]))
    ]

    if conv_max_churns:
        sorted_churns = sorted(conv_max_churns)
        p90_idx = int(0.9 * (len(sorted_churns) - 1))
        p90_val = sorted_churns[p90_idx]
        normal_churn_p90 = max(5, min(8, p90_val))
    else:
        normal_churn_p90 = 5

    primary_language = "zh" if zh_chars >= en_chars * 0.25 else "en"
    profile: Dict[str, Any] = {
        "version": 1,
        "calibrated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scanned_conversations": scanned_conversations,
        "default_compaction_threshold": DEFAULT_COMPACTION_THRESHOLD,
        "model_compaction_thresholds": model_thresholds,
        "preferred_handoff_model": preferred_tier,
        "detected_primary_model": primary_model,
        "stateful_tools": sorted_stateful,
        "normal_edit_churn_p90": normal_churn_p90,
        "workflow_hints": {
            "primary_language": primary_language,
            "uses_git": git_cmd_hits >= 2,
            "uses_project_wiki": wiki_hits >= 1,
        },
    }

    try:
        os.makedirs(os.path.dirname(profile_path), exist_ok=True)
        with open(profile_path, "w", encoding="utf-8") as fh:
            json.dump(profile, fh, ensure_ascii=False, indent=2)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"写入本地预设失败: {exc}"}, ensure_ascii=False, indent=2))
        return 1

    if args.json:
        print(json.dumps({"ok": True, "reused_existing": False, "profile_path": profile_path, "profile": profile}, ensure_ascii=False, indent=2))
        return 0

    print("=== side-leader 本地历史预设校准完成 ===")
    print(f"- 预设文件: {profile_path}")
    limit_note = f" (上限 {max_convs})" if max_convs > 0 else " (不限上限)"
    print(f"- 已扫描本地历史对话数: {scanned_conversations}{limit_note}")
    print(f"- 推荐 handoff 模型档位: {preferred_tier} (主力模型: {primary_model or '未检测到'})")
    print(f"- 单文件正常编辑 P90 基线: {normal_churn_p90}")
    print(f"- 识别常用外部活状态工具: {', '.join(sorted_stateful) if sorted_stateful else '无'}")
    print(
        f"- 工作流特征: language={primary_language} | "
        f"uses_git={profile['workflow_hints']['uses_git']} | "
        f"uses_project_wiki={profile['workflow_hints']['uses_project_wiki']}"
    )
    if model_thresholds:
        print("- 按模型校准的自动压缩阈值 (中位数):")
        for m, info in model_thresholds.items():
            print(f"  - {m}: {info['threshold']:,} tokens (样本数={info['samples']})")
    else:
        print(f"- 模型压缩阈值: 暂未检测到历史 CHECKPOINT，默认使用 {DEFAULT_COMPACTION_THRESHOLD:,} tokens")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="只读透视 Antigravity 主对话状态、日志与产物")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="扫描本地历史对话，一键生成匿名校准预设配置文件")
    p_init.add_argument("--force", action="store_true", help="强制重新扫描并覆盖已有预设")
    p_init.add_argument("--max-conversations", type=int, default=100, help="按最近修改倒序最多扫描主对话数（默认 100，0 表示不限）")
    p_init.add_argument("--json", action="store_true", help="以完整 JSON 格式输出")
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="查看主对话实时状态与步数概览")
    p_status.add_argument("--main-id", default=None, help="可选：显式指定主对话 ID")
    p_status.set_defaults(func=cmd_status)

    p_brief = sub.add_parser("brief", help="一镜到底紧凑查看进度、健康度、看门狗、事件与最新回复")
    p_brief.add_argument("--main-id", default=None, help="可选：显式指定主对话 ID")
    p_brief.add_argument("--after-step", type=int, default=None, help="只看 step_index 大于此值的事件")
    p_brief.add_argument("--sent-after-step", type=int, default=None, help="可选：派单前基线步数，用于在一镜到底中直接识别 IDLE 主对话未唤醒")
    p_brief.add_argument("--last", type=int, default=10, help="未指定 --after-step 时最多显示最近多少条事件（默认 10）")
    p_brief.add_argument("--reply-limit", type=int, default=1000, help="最新助手回复最大预览字符数（默认 1000）")
    p_brief.add_argument("--full-reply", action="store_true", help="输出完整最新助手回复，不截断")
    p_brief.set_defaults(func=cmd_brief)

    p_tail = sub.add_parser("tail", help="增量读取主对话事件摘要与最新回复")
    p_tail.add_argument("--main-id", default=None, help="可选：显式指定主对话 ID")
    p_tail.add_argument("--after-step", type=int, default=None, help="只看 step_index 大于此值的事件")
    p_tail.add_argument("--last", type=int, default=20, help="未指定 --after-step 时最多显示最近多少条事件")
    p_tail.add_argument("--full-replies", type=int, default=2, help="输出最近几条助手回复")
    p_tail.add_argument("--reply-limit", type=int, default=1500, help="每条回复最大预览字符数（默认 1500）")
    p_tail.set_defaults(func=cmd_tail)

    p_art = sub.add_parser("artifacts", help="列出主对话生成的产物与最新任务日志")
    p_art.add_argument("--main-id", default=None, help="可选：显式指定主对话 ID")
    p_art.set_defaults(func=cmd_artifacts)

    p_health = sub.add_parser("health", help="评估主对话上下文健康度与自动压缩适宜性")
    p_health.add_argument("--main-id", default=None, help="可选：显式指定主对话 ID")
    p_health.add_argument("--threshold", type=int, default=None, help="可选：显式覆盖自动压缩阈值（默认读取本地校准或 500000）")
    p_health.add_argument("--json", action="store_true", help="以完整 JSON 格式输出")
    p_health.set_defaults(func=cmd_health)

    p_handoff = sub.add_parser("handoff", help="经用户授权后代开新对话并投递交接单")
    p_handoff.add_argument("--main-id", default=None, help="可选：显式指定原主对话 ID（用于继承项目与标题）")
    p_handoff.add_argument("--title", default=None, help="可选：新对话标题（默认继承并加 [续] 前缀）")
    p_handoff.add_argument("--model", default=None, help="可选：模型档位或 ID（默认读取本地校准或 pro）")
    p_handoff.add_argument("--tags", default=None, help="可选：逗号分隔标签（默认 handoff）")
    p_handoff.add_argument("--prompt", default=None, help="可选：直接传入交接单文本")
    p_handoff.add_argument("--prompt-file", default=None, help="可选：从 UTF-8 文件读取交接单内容")
    p_handoff.add_argument("--empty", action="store_true", help="创建空闲新对话，不发送首条消息")
    p_handoff.add_argument("--with-side", action="store_true", help="同步为新主对话创建并挂载附带侧栏督导会话；派发交接单（非 --empty）时默认自动发送接班指令并接续托管督导（失败时优雅降级保留新主对话）")
    p_handoff.add_argument("--side-title", default=None, help="可选：附带侧栏标题（默认「侧边督导 (Leader)」）")
    p_handoff.add_argument("--side-prompt", default=None, help="可选：自定义向附带侧栏发送的首条接班消息（覆盖默认自动接班指令）")
    p_handoff.add_argument("--side-prompt-file", default=None, help="可选：从 UTF-8 文件读取自定义附带侧栏首条接班消息")
    p_handoff.add_argument("--no-side-prompt", action="store_true", help="与 --with-side 配合：禁用自动发送侧边督导接班消息，仅挂载空侧栏")
    p_handoff.add_argument("--constraints-file", default=None, help="可选：将旧红线账本自动复制到新侧栏产物目录")
    p_handoff.add_argument("--dry-run", action="store_true", help="仅预览请求 URL 与 JSON payload，不实际创建对话")
    p_handoff.set_defaults(func=cmd_handoff)

    p_diff = sub.add_parser("diff", help="只读审计主对话工作区 Git 变更或非 Git 文件变更清单")
    p_diff.add_argument("--main-id", default=None, help="可选：显式指定主对话 ID")
    p_diff.add_argument("--repo", default=None, help="可选：显式指定仓库或工作目录")
    p_diff.add_argument("--after-step", type=int, default=None, help="仅审计 step_index 大于此值的修改文件")
    p_diff.add_argument("--stat-only", action="store_true", help="仅查看汇总统计，不输出 patch 片段")
    p_diff.add_argument("--max-lines", type=int, default=120, help="patch 预览最大输出行数（默认 120）")
    p_diff.set_defaults(func=cmd_diff)

    p_wd = sub.add_parser("watchdog", help="诊断主对话是否停滞、卡死或等待人工介入")
    p_wd.add_argument("--main-id", default=None, help="可选：显式指定主对话 ID")
    p_wd.add_argument("--stall-minutes", type=int, default=5, help="停滞判定阈值分钟数（默认 5）")
    p_wd.add_argument("--tail-lines", type=int, default=20, help="扫描后台任务日志末尾行数（默认 20）")
    p_wd.add_argument("--sent-after-step", type=int, default=None, help="可选：派单前基线步数，用于快速识别 IDLE 主对话未唤醒")
    p_wd.add_argument("--json", action="store_true", help="以完整 JSON 格式输出")
    p_wd.set_defaults(func=cmd_watchdog)

    return parser


def main() -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
