#!/usr/bin/env python3
"""side-leader inspect_main.py 纯标准库回归单元测试套件。"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.dont_write_bytecode = True

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(PLUGIN_ROOT, "skills", "side-leader", "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import inspect_main as im  # noqa: E402


def write_jsonl(path: str, items: list) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for obj in items:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def run_git(repo_dir: str, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", repo_dir, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    _ = proc


class TestNoiseAndPoisoningFilters(unittest.TestCase):
    """P0-2：验证去噪与污染评分防误报、防双倍计分。"""

    def test_high_signal_generic_ignores_normal_verify_and_false_flags(self) -> None:
        self.assertFalse(im.is_high_signal_generic("Created At: x\n验证通过，所有用例绿灯"))
        self.assertFalse(im.is_high_signal_generic('{"blocked": false, "status": "ok"}'))
        self.assertFalse(im.is_high_signal_generic("巡检结果：未触发风控，无验证码，无需登录"))
        self.assertFalse(im.is_high_signal_generic("Command exited with code 0\n验证完成"))

        self.assertTrue(im.is_high_signal_generic("接口校验出现验证失败"))
        self.assertTrue(im.is_high_signal_generic("Command exited with code 1\nboom"))
        self.assertTrue(
            im.is_high_signal_generic("Command exited with code 0\nTraceback (most recent call last):\nValueError: bad")
        )

    def test_generic_error_signal_cleans_false_and_negations(self) -> None:
        self.assertFalse(im.is_generic_error_signal({"type": "GENERIC", "content": '{"blocked": false, "ok": true}'}))
        self.assertFalse(im.is_generic_error_signal({"type": "GENERIC", "content": "blockedAny=false\n未触发风控"}))
        self.assertFalse(im.is_generic_error_signal({"type": "GENERIC", "content": "Showing lines 1-10\nerror_count = 0"}))

        self.assertTrue(im.is_generic_error_signal({"type": "GENERIC", "content": '{"blocked": true}'}))
        self.assertTrue(im.is_generic_error_signal({"type": "GENERIC", "content": "Error: connection reset"}))
        self.assertTrue(im.is_generic_error_signal({"type": "GENERIC", "content": "Command exited with code 2\nfail"}))

    def test_context_health_no_double_counting_for_nonzero_exit(self) -> None:
        events = [
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 0,
                "model": "gemini-4-neon-high",
                "input_tokens": 10000,
                "cache_read_tokens": 5000,
                "tool_calls": [],
            },
            {
                "type": "GENERIC",
                "step_index": 1,
                "content": "Command exited with code 1\nAssertionError",
            },
            {
                "type": "GENERIC",
                "step_index": 2,
                "content": '{"blocked": false, "msg": "未触发风控"}',
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            health = im.analyze_context_health(events, tmp)
        self.assertEqual(health["nonzero_exit_count_recent"], 1)
        self.assertEqual(health["high_signal_error_count_recent"], 0)
        self.assertEqual(health["error_message_count_recent"], 0)
        self.assertEqual(health["poisoning_risk"], "LOW")


class TestWatchdogPrecision(unittest.TestCase):
    """P0-1 + IDLE 未被唤醒检测。"""

    def test_active_background_task_not_misdiagnosed_as_stalled(self) -> None:
        now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
        eight_min_ago = (now - timedelta(minutes=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": eight_min_ago, "tool_calls": []}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tasks_dir = os.path.join(tmp, ".system_generated", "tasks")
            os.makedirs(tasks_dir, exist_ok=True)
            log_path = os.path.join(tasks_dir, "task-101.log")
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("compiling module 88%...\n")
            log_mtime = now.timestamp() - 10
            os.utime(log_path, (log_mtime, log_mtime))

            wd = im.analyze_watchdog(
                events,
                tmp,
                "RUN_STATE_RUNNING",
                stall_minutes=5,
                now_ts=now.timestamp(),
            )
        self.assertEqual(wd["diagnosis"], "ACTIVE_BACKGROUND_TASK")
        self.assertEqual(wd["idle_seconds"], 480)
        self.assertEqual(wd["active_task_log_idle_seconds"], 10)
        self.assertEqual(wd["effective_idle_seconds"], 10)

    def test_unfinished_stale_task_preserves_blocking_signal(self) -> None:
        now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
        last_ev = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": last_ev, "tool_calls": []}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tasks_dir = os.path.join(tmp, ".system_generated", "tasks")
            os.makedirs(tasks_dir, exist_ok=True)
            log_path = os.path.join(tasks_dir, "task-202.log")
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("请扫码登录或输入验证码以继续\n")
            # 比 last_dt 早 400s，触发 is_stale=True，但任务未完成不得吞掉阻塞信号
            stale_mtime = (now - timedelta(minutes=1, seconds=400)).timestamp()
            os.utime(log_path, (stale_mtime, stale_mtime))

            wd = im.analyze_watchdog(
                events,
                tmp,
                "RUN_STATE_RUNNING",
                stall_minutes=5,
                now_ts=now.timestamp(),
            )
            self.assertEqual(wd["diagnosis"], "STALLED_OR_BLOCKED")
            self.assertIn("验证码/captcha", wd["blocking_signals"])
            self.assertTrue(wd["latest_task_logs"][0]["is_stale"])

            # 若任务已明确完成，则不再作为当前阻塞告警
            events_finished = events + [
                {
                    "type": "SYSTEM_MESSAGE",
                    "step_index": 2,
                    "created_at": last_ev,
                    "content": 'Task id "abc/task-202" finished with status completed',
                }
            ]
            wd_done = im.analyze_watchdog(
                events_finished,
                tmp,
                "RUN_STATE_RUNNING",
                stall_minutes=5,
                now_ts=now.timestamp(),
            )
            self.assertEqual(wd_done["diagnosis"], "ACTIVE_RUNNING")
            self.assertEqual(wd_done["blocking_signals"], [])

    def test_pending_ask_question_and_request_feedback_detected_immediately(self) -> None:
        now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
        just_now = (now - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events_ask = [
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 5,
                "created_at": just_now,
                "tool_calls": [
                    {"name": "update_focus", "args": {"focus": "confirm"}},
                    {"name": "ask_question", "args": {"questions": []}},
                ],
            },
            {"type": "GENERIC", "step_index": 6, "created_at": just_now, "content": "OK"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            wd_ask = im.analyze_watchdog(events_ask, tmp, "RUN_STATE_RUNNING", now_ts=now.timestamp())
        self.assertEqual(wd_ask["diagnosis"], "STALLED_OR_BLOCKED")
        self.assertIn("等待用户回答 ask_question", wd_ask["blocking_signals"])

        events_fb = [
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 7,
                "created_at": just_now,
                "tool_calls": [
                    {
                        "name": "write_file",
                        "args": {"Path": "/tmp/plan.md", "ArtifactMetadata": {"RequestFeedback": True}},
                    }
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            wd_fb = im.analyze_watchdog(events_fb, tmp, "RUN_STATE_RUNNING", now_ts=now.timestamp())
        self.assertEqual(wd_fb["diagnosis"], "STALLED_OR_BLOCKED")
        self.assertIn("等待用户审阅计划/产物 (RequestFeedback)", wd_fb["blocking_signals"])

    def test_waiting_subagent_diagnosis(self) -> None:
        now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
        eight_min_ago = (now - timedelta(minutes=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events = [{"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": eight_min_ago, "tool_calls": []}]
        active_children = [{"id": "sub-12345678", "title": "Researcher", "run_state": "RUN_STATE_RUNNING"}]
        with tempfile.TemporaryDirectory() as tmp:
            wd = im.analyze_watchdog(
                events,
                tmp,
                "RUN_STATE_RUNNING",
                stall_minutes=5,
                active_children=active_children,
                now_ts=now.timestamp(),
            )
        self.assertEqual(wd["diagnosis"], "WAITING_SUBAGENT")
        self.assertEqual(len(wd["active_children"]), 1)

    def test_idle_not_awakened_detection(self) -> None:
        events_normal = [
            {"type": "USER_INPUT", "step_index": 0, "content": "hi"},
            {"type": "PLANNER_RESPONSE", "step_index": 1, "content": "done"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            wd_normal = im.analyze_watchdog(events_normal, tmp, "RUN_STATE_IDLE")
            self.assertEqual(wd_normal["diagnosis"], "IDLE")
            self.assertTrue(wd_normal["idle_wakeup_warning"])

            # 情况 A：sent_after_step 未推进
            wd_unmoved = im.analyze_watchdog(events_normal, tmp, "RUN_STATE_IDLE", sent_after_step=1)
            self.assertEqual(wd_unmoved["diagnosis"], "IDLE_NOT_AWAKENED")
            self.assertTrue(any("未被send_message自动唤醒" in s for s in wd_unmoved["blocking_signals"]))

            # 情况 B：末尾 PLANNER_RESPONSE 之后存在未消费的 [Message]
            events_unconsumed = events_normal + [
                {"type": "SYSTEM_MESSAGE", "step_index": 2, "content": "[Message] sender=side-1 content=please fix"}
            ]
            wd_unconsumed = im.analyze_watchdog(events_unconsumed, tmp, "RUN_STATE_IDLE")
            self.assertEqual(wd_unconsumed["diagnosis"], "IDLE_NOT_AWAKENED")


class TestHandoffDiffInitAndStatus(unittest.TestCase):
    """P0/P1-3：handoff 标题与模型继承、diff 多仓库与 --after-step、init 上限、status/brief 联动。"""

    def test_handoff_dry_run_title_fallback_and_model_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = os.path.join(tmp, "appdata")
            main_id = "11111111-1111-1111-1111-111111111111"
            t_path = os.path.join(app_data, "brain", main_id, ".system_generated", "logs", "transcript_full.jsonl")
            write_jsonl(
                t_path,
                [
                    {"type": "USER_INPUT", "step_index": 0, "content": "task"},
                    {"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-4-neon-high", "content": "ok"},
                ],
            )
            profile_path = im.get_profile_path(app_data)
            with open(profile_path, "w", encoding="utf-8") as fh:
                json.dump({"preferred_handoff_model": "flash"}, fh)

            mock_rpc = {
                "conversation": {
                    "id": main_id,
                    "metadata": {"projectId": "proj-1", "environmentId": "env-1"},
                    "annotations": {"title": ""},
                    "state": {"summary": "自动生成的摘要标题\n第二行", "runState": "RUN_STATE_IDLE"},
                }
            }

            def _run_handoff(model_arg):
                args = Namespace(
                    main_id=main_id,
                    title=None,
                    model=model_arg,
                    tags=None,
                    prompt=None,
                    prompt_file=None,
                    empty=True,
                    dry_run=True,
                )
                buf = io.StringIO()
                with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                     mock.patch.object(im, "fetch_conversation_state", return_value=mock_rpc), \
                     mock.patch.object(im, "call_language_server_service", return_value={"error": "not found"}), \
                     contextlib.redirect_stdout(buf):
                    rc = im.cmd_handoff(args)
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            # 1) 继承主对话 latest_model 优先于 profile，且标题兜底 state.summary
            out_inherited = _run_handoff(None)
            self.assertEqual(out_inherited["payload"]["model"], "gemini-4-neon-high")
            self.assertEqual(out_inherited["model_source"], "main_conversation.latest_model")
            self.assertEqual(out_inherited["payload"]["title"], "[续] 自动生成的摘要标题 第二行")

            # 2) 显式 --model 优先于一切
            out_arg = _run_handoff("flash_lite")
            self.assertEqual(out_arg["payload"]["model"], "flash_lite")
            self.assertEqual(out_arg["model_source"], "arg")

            # 3) 主对话无 model 时回退到 profile.preferred_handoff_model
            write_jsonl(t_path, [{"type": "USER_INPUT", "step_index": 0, "content": "task"}])
            out_prof = _run_handoff(None)
            self.assertEqual(out_prof["payload"]["model"], "flash")
            self.assertEqual(out_prof["model_source"], "profile.preferred_handoff_model")

    def test_diff_multi_repo_after_step_and_dirty_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = os.path.join(tmp, "appdata")
            main_id = "22222222-2222-2222-2222-222222222222"
            repo_a = os.path.join(tmp, "repo_a")
            repo_b = os.path.join(tmp, "repo_b")
            outside_file = os.path.join(tmp, "outside.txt")
            for repo, fname in ((repo_a, "a.py"), (repo_b, "b.py")):
                os.makedirs(repo, exist_ok=True)
                run_git(repo, "init")
                run_git(repo, "config", "user.email", "test@example.com")
                run_git(repo, "config", "user.name", "Tester")
                with open(os.path.join(repo, fname), "w", encoding="utf-8") as fh:
                    fh.write("v1\n")
                run_git(repo, "add", ".")
                run_git(repo, "commit", "-m", "init")

            # 主对话分别在 step 1 和 step 5 修改两个仓库及非 Git 文件
            a_file = os.path.join(repo_a, "a.py")
            new_a_file = os.path.join(repo_a, "sub", "new_a.py")
            dirty_unrelated = os.path.join(repo_a, "dirty_unrelated.txt")
            b_file = os.path.join(repo_b, "b.py")
            os.makedirs(os.path.dirname(new_a_file), exist_ok=True)
            with open(a_file, "w", encoding="utf-8") as fh:
                fh.write("v2\n")
            with open(new_a_file, "w", encoding="utf-8") as fh:
                fh.write("print('new')\n")
            with open(dirty_unrelated, "w", encoding="utf-8") as fh:
                fh.write("pre-existing dirty file\n")
            with open(b_file, "w", encoding="utf-8") as fh:
                fh.write("v2\n")
            with open(outside_file, "w", encoding="utf-8") as fh:
                fh.write("outside\n")

            t_path = os.path.join(app_data, "brain", main_id, ".system_generated", "logs", "transcript_full.jsonl")
            write_jsonl(
                t_path,
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "tool_calls": [
                            {"name": "edit_file", "args": {"Path": a_file}},
                            {"name": "write_file", "args": {"Path": new_a_file}},
                        ],
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 5,
                        "tool_calls": [
                            {"name": "edit_file", "args": {"Path": b_file}},
                            {"name": "write_file", "args": {"Path": outside_file}},
                        ],
                    },
                ],
            )

            # 全量 diff：命中 2 个 Git 仓库 + 1 个非 Git 文件 + Untracked 标注 + 脏工作区提示
            args_all = Namespace(main_id=main_id, repo=None, after_step=None, stat_only=True, max_lines=50)
            buf_all = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value={}), \
                 contextlib.redirect_stdout(buf_all):
                rc = im.cmd_diff(args_all)
            self.assertEqual(rc, 0)
            out_all = buf_all.getvalue()
            self.assertIn("DETECTED_GIT_REPOS=2", out_all)
            self.assertIn("a.py | edit_file x1 | git=M", out_all)
            self.assertIn("sub/new_a.py | write_file x1 | git=?? [Untracked新建]", out_all)
            self.assertIn("工作区另有 1 个非本次主对话日志直接编辑的变更路径", out_all)
            self.assertIn("非 Git 仓库触碰文件清单", out_all)
            self.assertIn("outside.txt", out_all)

            # --after-step 3：仅保留 repo_b 与 outside.txt
            args_after = Namespace(main_id=main_id, repo=None, after_step=3, stat_only=True, max_lines=50)
            buf_after = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value={}), \
                 contextlib.redirect_stdout(buf_after):
                rc2 = im.cmd_diff(args_after)
            self.assertEqual(rc2, 0)
            out_after = buf_after.getvalue()
            self.assertNotIn("DETECTED_GIT_REPOS=2", out_after)
            self.assertIn("b.py", out_after)
            self.assertNotIn("new_a.py", out_after)

    def test_init_max_conversations_skips_side_and_caps_by_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = os.path.join(tmp, "appdata")
            brain_root = os.path.join(app_data, "brain")
            base_ts = 1_700_000_000.0

            # 创建 5 个主对话（step_index=0）与 2 个侧边对话（step_index=10）
            for i in range(5):
                cid = f"main-{i}"
                tp = os.path.join(brain_root, cid, ".system_generated", "logs", "transcript_full.jsonl")
                write_jsonl(
                    tp,
                    [
                        {"type": "USER_INPUT", "step_index": 0, "content": "中文测试"},
                        {"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-4-neon-high", "input_tokens": 1000},
                    ],
                )
                os.utime(tp, (base_ts + i * 100, base_ts + i * 100))

            for j in range(2):
                sid = f"side-{j}"
                tp = os.path.join(brain_root, sid, ".system_generated", "logs", "transcript_full.jsonl")
                write_jsonl(
                    tp,
                    [
                        {"type": "USER_INPUT", "step_index": 10, "content": "side question"},
                        {"type": "PLANNER_RESPONSE", "step_index": 11, "model": "flash", "input_tokens": 500},
                    ],
                )
                os.utime(tp, (base_ts + 9999 + j, base_ts + 9999 + j))

            args = Namespace(force=True, max_conversations=2, json=True)
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 contextlib.redirect_stdout(buf):
                rc = im.cmd_init(args)
            self.assertEqual(rc, 0)
            res = json.loads(buf.getvalue())
            self.assertTrue(res["ok"])
            self.assertEqual(res["profile"]["scanned_conversations"], 2)
            self.assertEqual(res["profile"]["detected_primary_model"], "gemini-4-neon-high")

    def test_status_and_brief_idle_warning_and_summary_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = os.path.join(tmp, "appdata")
            main_id = "33333333-3333-3333-3333-333333333333"
            t_path = os.path.join(app_data, "brain", main_id, ".system_generated", "logs", "transcript_full.jsonl")
            write_jsonl(
                t_path,
                [
                    {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-15T03:00:00Z", "content": "go"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "created_at": "2026-12-15T03:01:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 2000,
                        "content": "finished",
                    },
                ],
            )
            mock_rpc = {
                "conversation": {
                    "id": main_id,
                    "annotations": {"title": ""},
                    "state": {"summary": "兜底摘要标题", "runState": "RUN_STATE_IDLE"},
                }
            }
            ctx = im.resolve_context(main_id)
            events, max_step = im.load_transcript(t_path)
            payload = im.build_status_payload(
                ctx,
                mock_rpc,
                t_path,
                events,
                max_step,
                conv_dir=os.path.dirname(os.path.dirname(os.path.dirname(t_path))),
            )
            self.assertEqual(payload["main_title"], "兜底摘要标题")
            self.assertFalse(payload["dispatch_readiness"]["accepts_live_message"])
            self.assertIn("RUN_STATE_IDLE", payload["dispatch_readiness"]["warning"])

            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_rpc), \
                 mock.patch.object(im, "fetch_child_conversations", return_value={"children": [], "active_children": []}), \
                 contextlib.redirect_stdout(buf):
                rc = im.cmd_brief(Namespace(main_id=main_id, after_step=None, last=10, reply_limit=500, full_reply=False))
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("TITLE=兜底摘要标题", out)
            self.assertIn("[WARN]", out)

    def test_brief_sent_after_step_detects_idle_not_awakened(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = os.path.join(tmp, "appdata")
            main_id = "44444444-4444-4444-4444-444444444444"
            t_path = os.path.join(app_data, "brain", main_id, ".system_generated", "logs", "transcript_full.jsonl")
            write_jsonl(
                t_path,
                [
                    {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-16T03:00:00Z", "content": "hi"},
                    {"type": "PLANNER_RESPONSE", "step_index": 5, "created_at": "2026-12-16T03:01:00Z", "model": "gemini-4-neon-high", "input_tokens": 3000, "content": "done"},
                ],
            )
            mock_rpc = {
                "conversation": {
                    "id": main_id,
                    "annotations": {"title": "测试任务"},
                    "state": {"summary": "", "runState": "RUN_STATE_IDLE"},
                }
            }
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_rpc), \
                 mock.patch.object(im, "fetch_child_conversations", return_value={"children": [], "active_children": []}), \
                 contextlib.redirect_stdout(buf):
                rc = im.cmd_brief(Namespace(main_id=main_id, after_step=5, sent_after_step=5, last=10, reply_limit=500, full_reply=False))
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("WATCHDOG: IDLE_NOT_AWAKENED", out)
            self.assertIn("[WARN]", out)

    def test_transient_api_errors_excluded_from_poisoning_risk(self) -> None:
        events_transient_only = [
            {"type": "PLANNER_RESPONSE", "step_index": 0, "model": "gemini-4-neon-high", "input_tokens": 20000, "tool_calls": []},
            {"type": "ERROR_MESSAGE", "step_index": 1, "error": "API error (attempt 1): transport error (Unavailable, HTTP 503): No capacity available"},
            {"type": "ERROR_MESSAGE", "step_index": 2, "content": "HTTP 429 rate limit exceeded, RESOURCE_EXHAUSTED"},
            {"type": "ERROR_MESSAGE", "step_index": 3, "error": "Service Unavailable (code 503)"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            health_clean = im.analyze_context_health(events_transient_only, tmp)
        self.assertEqual(health_clean["transient_api_error_count_recent"], 3)
        self.assertEqual(health_clean["error_message_count_recent"], 0)
        self.assertEqual(health_clean["poisoning_risk"], "LOW")

        # 真实非瞬态 ERROR_MESSAGE 仍正常计入并拉高污染风险
        events_with_real = events_transient_only + [
            {"type": "ERROR_MESSAGE", "step_index": 4, "error": "Invalid JSON schema in tool arguments"},
            {"type": "ERROR_MESSAGE", "step_index": 5, "error": "Tool execution failed: permission denied"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            health_real = im.analyze_context_health(events_with_real, tmp)
        self.assertEqual(health_real["transient_api_error_count_recent"], 3)
        self.assertEqual(health_real["error_message_count_recent"], 2)
        self.assertEqual(health_real["poisoning_risk"], "HIGH")

    def test_handoff_with_side_dry_run_success_and_graceful_degrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = os.path.join(tmp, "appdata")
            main_id = "55555555-5555-5555-5555-555555555555"
            new_main_id = "66666666-6666-6666-6666-666666666666"
            new_side_id = "77777777-7777-7777-7777-777777777777"
            t_path = os.path.join(app_data, "brain", main_id, ".system_generated", "logs", "transcript_full.jsonl")
            write_jsonl(
                t_path,
                [
                    {"type": "USER_INPUT", "step_index": 0, "content": "task"},
                    {"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-4-neon-high", "content": "ok"},
                ],
            )
            constraints_src = os.path.join(tmp, "constraints-55555555.md")
            with open(constraints_src, "w", encoding="utf-8") as fh:
                fh.write("# 红线\n- [ ] 不可删除主表\n")

            mock_main_rpc = {
                "conversation": {
                    "id": main_id,
                    "metadata": {"projectId": "proj-1", "environmentId": "env-1"},
                    "annotations": {"title": "原任务"},
                    "state": {"runState": "RUN_STATE_IDLE"},
                }
            }
            mock_create_resp = {
                "conversation": {
                    "id": new_main_id,
                    "metadata": {"projectId": "proj-1", "environmentId": "env-1", "tags": ["handoff"]},
                    "annotations": {"title": "[续] 原任务"},
                    "state": {"runState": "RUN_STATE_IDLE"},
                }
            }

            def _make_args(
                dry_run: bool,
                side_prompt: str = None,
                empty: bool = True,
                prompt: str = None,
                no_side_prompt: bool = False,
            ):
                return Namespace(
                    main_id=main_id,
                    title=None,
                    model=None,
                    tags=None,
                    prompt=prompt,
                    prompt_file=None,
                    empty=empty,
                    with_side=True,
                    side_title="测试督导侧栏",
                    side_prompt=side_prompt,
                    side_prompt_file=None,
                    no_side_prompt=no_side_prompt,
                    constraints_file=constraints_src,
                    dry_run=dry_run,
                )

            # 1) --empty + --with-side 的 --dry-run 预览 side_plan（不自动发接班消息）
            buf_dry = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_language_server_service", return_value={"error": "not found"}), \
                 contextlib.redirect_stdout(buf_dry):
                rc_dry = im.cmd_handoff(_make_args(dry_run=True))
            self.assertEqual(rc_dry, 0)
            out_dry = json.loads(buf_dry.getvalue())
            self.assertTrue(out_dry["side_plan"]["with_side"])
            self.assertFalse(out_dry["side_plan"]["has_side_prompt"])
            self.assertEqual(out_dry["side_plan"]["side_prompt_source"], "none")
            self.assertEqual(out_dry["side_plan"]["side_title"], "测试督导侧栏")
            self.assertEqual(out_dry["side_plan"]["rpc_methods"], ["GetConversationMetadata", "StartCascade", "UpdateConversationAnnotations"])

            # 2) 成功挂载侧栏并复制红线账本到新侧栏目录（绝不写入新主对话目录）
            ls_calls = []

            def _mock_ls_ok(method, body, timeout=10):
                ls_calls.append((method, body))
                if method == "GetConversationMetadata":
                    return {"metadata": {"workspaceUris": ["file:///d%3A/repo"]}}
                if method == "StartCascade":
                    return {"cascadeId": new_side_id, "workspaceUris": ["file:///d%3A/repo"]}
                if method == "UpdateConversationAnnotations":
                    return {}
                if method == "SendUserCascadeMessage":
                    return {"cascadeId": new_side_id}
                return {"error": f"unexpected {method}"}

            buf_ok = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_conversation_service", return_value=mock_create_resp), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_ls_ok), \
                 contextlib.redirect_stdout(buf_ok):
                rc_ok = im.cmd_handoff(_make_args(dry_run=False, side_prompt="准备就绪"))
            self.assertEqual(rc_ok, 0)
            out_ok = json.loads(buf_ok.getvalue())
            self.assertTrue(out_ok["ok"])
            self.assertTrue(out_ok["side_attached"])
            self.assertEqual(out_ok["new_side_conversation_id"], new_side_id)
            self.assertTrue(out_ok["side_prompt_sent"])
            self.assertEqual(out_ok["side_prompt_source"], "custom")
            expected_dest = os.path.join(app_data, "brain", new_side_id, f"constraints-{new_main_id[:8]}.md")
            self.assertEqual(out_ok["constraints_copied_to"], expected_dest)
            self.assertTrue(os.path.isfile(expected_dest))
            self.assertFalse(os.path.exists(os.path.join(app_data, "brain", new_main_id)))
            start_payload = next(b for m, b in ls_calls if m == "StartCascade")
            self.assertEqual(start_payload["trajectoryType"], "CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION")
            self.assertEqual(start_payload["source"], "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE")

            # 3) 内部 RPC 失败时优雅降级保留新主对话
            def _mock_ls_fail(method, body, timeout=10):
                if method == "GetConversationMetadata":
                    return {"metadata": {"workspaceUris": ["file:///d%3A/repo"]}}
                if method == "StartCascade":
                    return {"error": "HTTP 400: Bad Request", "detail": "simulated failure"}
                return {}

            buf_deg = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_conversation_service", return_value=mock_create_resp), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_ls_fail), \
                 contextlib.redirect_stdout(buf_deg):
                rc_deg = im.cmd_handoff(_make_args(dry_run=False))
            self.assertEqual(rc_deg, 0)
            out_deg = json.loads(buf_deg.getvalue())
            self.assertTrue(out_deg["ok"])
            self.assertEqual(out_deg["new_conversation_id"], new_main_id)
            self.assertTrue(out_deg["side_requested"])
            self.assertFalse(out_deg["side_attached"])
            self.assertEqual(out_deg["side_prompt_source"], "none")
            self.assertIn("StartCascade", out_deg["side_error"])

            # 4) 非 --empty + --with-side 的 --dry-run 自动规划接班消息
            handoff_text = "【任务交接单】修复登录刷新异常并保持既有重试策略。"
            buf_auto_dry = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_language_server_service", return_value={"error": "not found"}), \
                 contextlib.redirect_stdout(buf_auto_dry):
                rc_auto_dry = im.cmd_handoff(_make_args(dry_run=True, empty=False, prompt=handoff_text))
            self.assertEqual(rc_auto_dry, 0)
            out_auto_dry = json.loads(buf_auto_dry.getvalue())
            self.assertTrue(out_auto_dry["side_plan"]["has_side_prompt"])
            self.assertEqual(out_auto_dry["side_plan"]["side_prompt_source"], "auto")
            self.assertIn("SendUserCascadeMessage", out_auto_dry["side_plan"]["rpc_methods"])

            # 5) 非 --empty + --with-side 真实流程自动发送接班指令并包含关键上下文
            ls_calls_auto = []

            def _mock_ls_auto(method, body, timeout=10):
                ls_calls_auto.append((method, body))
                return _mock_ls_ok(method, body, timeout=timeout)

            buf_auto = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_conversation_service", return_value=mock_create_resp), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_ls_auto), \
                 contextlib.redirect_stdout(buf_auto):
                rc_auto = im.cmd_handoff(_make_args(dry_run=False, empty=False, prompt=handoff_text))
            self.assertEqual(rc_auto, 0)
            out_auto = json.loads(buf_auto.getvalue())
            self.assertTrue(out_auto["side_attached"])
            self.assertTrue(out_auto["side_prompt_sent"])
            self.assertEqual(out_auto["side_prompt_source"], "auto")
            self.assertIn("自动接班盯控", out_auto["notice"])
            msg_payload = next(b for m, b in ls_calls_auto if m == "SendUserCascadeMessage")
            self.assertEqual(msg_payload["cascadeId"], new_side_id)
            sent_text = msg_payload["items"][0]["text"]
            self.assertIn(new_main_id, sent_text)
            self.assertIn(handoff_text, sent_text)
            self.assertIn(expected_dest, sent_text)
            self.assertIn("全自动托管接续", sent_text)
            self.assertIn("schedule", sent_text)

            # 6) 非 --empty + --with-side + --no-side-prompt 跳过自动发送
            ls_calls_no = []

            def _mock_ls_no(method, body, timeout=10):
                ls_calls_no.append((method, body))
                return _mock_ls_ok(method, body, timeout=timeout)

            buf_no = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_conversation_service", return_value=mock_create_resp), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_ls_no), \
                 contextlib.redirect_stdout(buf_no):
                rc_no = im.cmd_handoff(
                    _make_args(dry_run=False, empty=False, prompt=handoff_text, no_side_prompt=True)
                )
            self.assertEqual(rc_no, 0)
            out_no = json.loads(buf_no.getvalue())
            self.assertTrue(out_no["side_attached"])
            self.assertFalse(out_no["side_prompt_sent"])
            self.assertEqual(out_no["side_prompt_source"], "none")
            self.assertFalse(any(m == "SendUserCascadeMessage" for m, _ in ls_calls_no))

            # 7) --no-side-prompt 与 --side-prompt 互斥报错
            buf_conflict = io.StringIO()
            with contextlib.redirect_stdout(buf_conflict):
                rc_conflict = im.cmd_handoff(
                    _make_args(dry_run=True, empty=False, prompt=handoff_text, side_prompt="自定义", no_side_prompt=True)
                )
            self.assertEqual(rc_conflict, 1)
            out_conflict = json.loads(buf_conflict.getvalue())
            self.assertFalse(out_conflict["ok"])
            self.assertIn("--no-side-prompt", out_conflict["error"])

    def test_orchestrator_detection_and_cascade_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_data = os.path.join(tmp, "appdata")
            main_id = "88888888-8888-8888-8888-888888888888"
            new_main_id = "99999999-9999-9999-9999-999999999999"
            new_side_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            t_path = os.path.join(app_data, "brain", main_id, ".system_generated", "logs", "transcript_full.jsonl")
            events = [
                {"type": "USER_INPUT", "step_index": 0, "content": "first task"},
                {"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-4-neon-high", "content": ""},
                {"type": "PLANNER_RESPONSE", "step_index": 3, "model": "gemini-helium-high", "content": "done"},
                {"type": "USER_INPUT", "step_index": 4, "content": "handoff"},
                {"type": "PLANNER_RESPONSE", "step_index": 5, "model": "gemini-4-neon-high", "content": ""},
                {"type": "PLANNER_RESPONSE", "step_index": 7, "model": "gemini-helium-high", "content": "executing"},
            ]
            write_jsonl(t_path, events)

            mock_agent_spec = {
                "builtinAgent": {
                    "defaultAgent": {
                        "isGoogle": False,
                        "isInteractive": True,
                        "surface": "AGENT_SURFACE_HUB",
                        "planExecute": True,
                    }
                }
            }
            mock_user_config = {
                "plannerConfig": {
                    "declarativeMixinConfig": {"tools": [{"name": "read_file"}]},
                    "customizationDiscoveryConfig": {"skills": {}},
                    "toolConfig": {"runCommand": {"autoCommandConfig": {"autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_EAGER"}}},
                    "planModel": "MODEL_PLACEHOLDER_M532",
                    "useAiCredits": False,
                    "supportsLatexRendering": True,
                    "planExecuteConfig": {"executionModel": "MODEL_PLACEHOLDER_M556"},
                },
                "executorConfig": {"useCoreDirect": True},
            }
            mock_steps = {
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_USER_INPUT",
                        "userInput": {
                            "userAgentSpec": mock_agent_spec,
                            "userConfig": mock_user_config,
                        },
                    }
                ]
            }
            mock_meta = {
                "metadata": {
                    "workspaceUris": ["file:///d%3A/Gemini/demo"],
                    "staticConfig": None,
                }
            }
            mock_main_rpc = {
                "conversation": {
                    "id": main_id,
                    "metadata": {"projectId": "proj-orch", "environmentId": "env-orch"},
                    "annotations": {"title": "原Orchestrator任务"},
                    "state": {"runState": "RUN_STATE_IDLE"},
                }
            }

            mock_model_cfg = {
                "clientModelConfigs": [
                    {"label": "Gemini Neon (High)", "modelId": "gemini-4-neon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M532"}},
                    {"label": "Gemini Carbon (High)", "modelId": "gemini-4-carbon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M427"}},
                    {"label": "Gemini Hydrogen (High)", "modelId": "gemini-4-hydrogen-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M525"}},
                    {"label": "Orchestrator (Neon)", "modelId": "gemini-pro-orchestrator-neon", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M537"}},
                    {"label": "Orchestrator (Carbon)", "modelId": "gemini-pro-orchestrator", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M667"}},
                ]
            }

            # 1) 探测函数必须识别 Orchestrator 且 fallback_model_name 取规划模型而非末尾执行模型
            def _mock_probe(method, body, timeout=10):
                if method == "GetCascadeTrajectorySteps":
                    return mock_steps
                if method == "GetConversationMetadata":
                    return mock_meta
                if method == "GetCascadeModelConfigData":
                    return mock_model_cfg
                return {"error": f"unexpected {method}"}

            with mock.patch.object(im, "call_language_server_service", side_effect=_mock_probe):
                cfg = im.extract_source_execution_config(main_id, events)
                self.assertEqual(im.resolve_orchestrator_model_enum("MODEL_PLACEHOLDER_M532"), "MODEL_PLACEHOLDER_M537")
                self.assertEqual(im.resolve_orchestrator_model_enum("MODEL_PLACEHOLDER_M427"), "MODEL_PLACEHOLDER_M667")
                self.assertEqual(im.resolve_orchestrator_model_enum("MODEL_PLACEHOLDER_M537"), "MODEL_PLACEHOLDER_M537")
                self.assertEqual(im.resolve_orchestrator_model_enum("MODEL_PLACEHOLDER_M525"), "MODEL_PLACEHOLDER_M525")
            with mock.patch.object(im, "call_language_server_service", return_value={"error": "offline"}):
                self.assertEqual(im.resolve_orchestrator_model_enum("MODEL_PLACEHOLDER_M532"), "MODEL_PLACEHOLDER_M532")
            self.assertTrue(cfg["plan_execute"])
            self.assertEqual(cfg["plan_model"], "MODEL_PLACEHOLDER_M532")
            self.assertEqual(cfg["execution_model"], "MODEL_PLACEHOLDER_M556")
            self.assertEqual(cfg["fallback_model_name"], "gemini-4-neon-high")
            agent_spec, compact_cc = im.build_cascade_message_config(cfg)
            self.assertEqual(agent_spec, mock_agent_spec)
            self.assertNotIn("declarativeMixinConfig", compact_cc["plannerConfig"])
            self.assertNotIn("customizationDiscoveryConfig", compact_cc["plannerConfig"])
            self.assertEqual(compact_cc["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
            self.assertEqual(compact_cc["plannerConfig"]["planExecuteConfig"]["executionModel"], "MODEL_PLACEHOLDER_M556")

            def _make_args(dry_run: bool, empty: bool = False, prompt: str = "交接内容", model=None, with_side: bool = True):
                return Namespace(
                    main_id=main_id,
                    title=None,
                    model=model,
                    tags=None,
                    prompt=None if empty else prompt,
                    prompt_file=None,
                    empty=empty,
                    with_side=with_side,
                    side_title="侧边督导 (Leader)" if with_side else None,
                    side_prompt=None,
                    side_prompt_file=None,
                    no_side_prompt=False,
                    constraints_file="",
                    dry_run=dry_run,
                )

            # 2) --dry-run 预览走 language_server_cascade 通道且 side_plan_execute=True
            buf_dry = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_probe), \
                 contextlib.redirect_stdout(buf_dry):
                rc_dry = im.cmd_handoff(_make_args(dry_run=True))
            self.assertEqual(rc_dry, 0)
            out_dry = json.loads(buf_dry.getvalue())
            self.assertEqual(out_dry["handoff_channel"], "language_server_cascade")
            self.assertTrue(out_dry["plan_execute"])
            self.assertEqual(out_dry["plan_model"], "MODEL_PLACEHOLDER_M532")
            self.assertEqual(out_dry["execution_model"], "MODEL_PLACEHOLDER_M556")
            self.assertTrue(out_dry["side_plan"]["side_plan_execute"])
            self.assertEqual(out_dry["side_plan"]["side_plan_model"], "MODEL_PLACEHOLDER_M537")
            self.assertIn("StartCascade", out_dry["rpc_methods"])
            self.assertIn("SendUserCascadeMessage", out_dry["rpc_methods"])

            # 3) 真实 Orchestrator handoff --with-side 主/侧均透传 customAgentSpec、cascadeConfig 和 planExecute=True，
            #    且侧边动态映射为 Orchestrator 枚举 M537（不影响主会话 M532）
            ls_calls = []

            def _mock_ls_full(method, body, timeout=10):
                ls_calls.append((method, body))
                if method == "GetCascadeTrajectorySteps":
                    return mock_steps
                if method == "GetConversationMetadata":
                    return mock_meta
                if method == "GetCascadeModelConfigData":
                    return mock_model_cfg
                if method == "StartCascade":
                    if body.get("trajectoryType") == "CORTEX_TRAJECTORY_TYPE_SIDE_QUESTION":
                        return {"cascadeId": new_side_id}
                    return {"cascadeId": new_main_id}
                if method == "UpdateConversationAnnotations":
                    return {}
                if method == "SendUserCascadeMessage":
                    return {}
                return {"error": f"unexpected {method}"}

            buf_ok = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_ls_full), \
                 mock.patch.object(im, "call_conversation_service") as mock_conv_svc, \
                 contextlib.redirect_stdout(buf_ok):
                rc_ok = im.cmd_handoff(_make_args(dry_run=False))
            self.assertEqual(rc_ok, 0)
            mock_conv_svc.assert_not_called()
            out_ok = json.loads(buf_ok.getvalue())
            self.assertTrue(out_ok["ok"])
            self.assertEqual(out_ok["handoff_channel"], "language_server_cascade")
            self.assertTrue(out_ok["plan_execute"])
            self.assertEqual(out_ok["new_conversation_id"], new_main_id)
            self.assertEqual(out_ok["new_side_conversation_id"], new_side_id)
            self.assertTrue(out_ok["side_prompt_sent"])

            main_start = next(b for m, b in ls_calls if m == "StartCascade" and b.get("trajectoryType") == "CORTEX_TRAJECTORY_TYPE_CASCADE")
            self.assertEqual(main_start["projectEnvConfig"], {"projectId": "proj-orch", "environmentId": "env-orch"})
            self.assertNotIn("requestedModel", main_start)

            main_ann = next(b for m, b in ls_calls if m == "UpdateConversationAnnotations" and b.get("cascadeId") == new_main_id and "title" in (b.get("annotations") or {}))
            self.assertTrue(main_ann["mergeAnnotations"])
            self.assertTrue(main_ann["annotations"]["planExecute"])

            side_ann = next(b for m, b in ls_calls if m == "UpdateConversationAnnotations" and b.get("cascadeId") == new_side_id)
            self.assertTrue(side_ann["annotations"]["planExecute"])

            main_msg = next(b for m, b in ls_calls if m == "SendUserCascadeMessage" and b.get("cascadeId") == new_main_id)
            side_msg = next(b for m, b in ls_calls if m == "SendUserCascadeMessage" and b.get("cascadeId") == new_side_id)
            self.assertEqual(main_msg["customAgentSpec"], mock_agent_spec)
            self.assertEqual(main_msg["cascadeConfig"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M532")
            self.assertEqual(main_msg["cascadeConfig"]["plannerConfig"]["planExecuteConfig"]["executionModel"], "MODEL_PLACEHOLDER_M556")
            self.assertEqual(side_msg["customAgentSpec"], mock_agent_spec)
            self.assertEqual(side_msg["cascadeConfig"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M537")
            self.assertEqual(side_msg["cascadeConfig"]["plannerConfig"]["planExecuteConfig"]["executionModel"], "MODEL_PLACEHOLDER_M556")

            # 4) --empty + Orchestrator 只建空会话并打 planExecute 注解，不调用 SendUserCascadeMessage
            ls_calls_empty = []

            def _mock_ls_empty(method, body, timeout=10):
                ls_calls_empty.append((method, body))
                return _mock_ls_full(method, body, timeout=timeout)

            buf_empty = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_ls_empty), \
                 contextlib.redirect_stdout(buf_empty):
                rc_empty = im.cmd_handoff(_make_args(dry_run=False, empty=True, with_side=False))
            self.assertEqual(rc_empty, 0)
            out_empty = json.loads(buf_empty.getvalue())
            self.assertTrue(out_empty["plan_execute"])
            self.assertFalse(out_empty["prompt_sent"])
            self.assertFalse(any(m == "SendUserCascadeMessage" for m, _ in ls_calls_empty))

            # 5) 显式 --model 覆盖 Orchestrator 继承，走 CreateConversation
            buf_override = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_probe), \
                 contextlib.redirect_stdout(buf_override):
                rc_override = im.cmd_handoff(_make_args(dry_run=True, model="flash", with_side=False))
            self.assertEqual(rc_override, 0)
            out_override = json.loads(buf_override.getvalue())
            self.assertEqual(out_override["handoff_channel"], "conversation_service")
            self.assertFalse(out_override["plan_execute"])
            self.assertEqual(out_override["payload"]["model"], "flash")

            # 6) StartCascade 失败时优雅降级回 CreateConversation，且模型用规划强模型而非末尾执行模型
            def _mock_ls_fail_start(method, body, timeout=10):
                if method == "GetCascadeTrajectorySteps":
                    return mock_steps
                if method == "GetConversationMetadata":
                    return mock_meta
                if method == "StartCascade":
                    return {"error": "HTTP 500: boom"}
                return {}

            fb_resp = {
                "conversation": {
                    "id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                    "metadata": {"projectId": "proj-orch", "environmentId": "env-orch", "tags": ["handoff"]},
                    "annotations": {"title": "[续] 原Orchestrator任务"},
                    "state": {"runState": "RUN_STATE_RUNNING"},
                }
            }
            buf_fb = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": app_data}, clear=False), \
                 mock.patch.object(im, "fetch_conversation_state", return_value=mock_main_rpc), \
                 mock.patch.object(im, "call_language_server_service", side_effect=_mock_ls_fail_start), \
                 mock.patch.object(im, "call_conversation_service", return_value=fb_resp) as mock_fb_svc, \
                 contextlib.redirect_stdout(buf_fb):
                rc_fb = im.cmd_handoff(_make_args(dry_run=False, with_side=True))
            self.assertEqual(rc_fb, 0)
            out_fb = json.loads(buf_fb.getvalue())
            self.assertTrue(out_fb["ok"])
            self.assertEqual(out_fb["handoff_channel"], "conversation_service_fallback")
            self.assertFalse(out_fb["plan_execute"])
            self.assertEqual(out_fb["model"], "gemini-4-neon-high")
            self.assertEqual(mock_fb_svc.call_args[0][1]["model"], "gemini-4-neon-high")
            self.assertTrue(out_fb.get("warnings"))


if __name__ == "__main__":
    unittest.main()
