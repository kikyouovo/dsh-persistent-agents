#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent_jobs.py 作业引擎测试：用假封装脚本（PERSISTENT_AGENTS_TEST_WRAPPER）跑通全流程。

运行：python -m unittest discover -s tests -v
不触碰真实项目 .team，也不调用真实 Claude/Codex。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
JOBS = PLUGIN / "python" / "agent_jobs.py"
FAKE = HERE / "fake_wrapper.py"


def run(args, env_extra=None, timeout=120):
    env = dict(os.environ)
    env["PERSISTENT_AGENTS_TEST_WRAPPER"] = str(FAKE)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.update(env_extra or {})
    done = subprocess.run([sys.executable, str(JOBS), *args], capture_output=True,
                          timeout=timeout, env=env)
    out = (done.stdout or b"").decode("utf-8", errors="replace")
    err = (done.stderr or b"").decode("utf-8", errors="replace")
    try:
        payload = json.loads(out)
    except ValueError:
        raise AssertionError(f"输出不是 JSON：{out[:500]}；stderr：{err[:500]}")
    return done.returncode, payload


class AgentJobsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dpa-test-"))
        self.prompt = self.root / "prompt.txt"
        self.prompt.write_text("只回复：PONG", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def start(self, provider="claude", env_extra=None):
        started = time.monotonic()
        code, payload = run(["start", "--provider", provider,
                             "--project-root", str(self.root),
                             "--prompt-file", str(self.prompt)], env_extra)
        elapsed = time.monotonic() - started
        self.assertEqual(code, 0, payload)
        return payload, elapsed

    def wait_final(self, job_id, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code, payload = run(["status", "--project-root", str(self.root), "--job-id", job_id])
            if payload.get("status") not in ("running", "starting"):
                return payload
            time.sleep(0.3)
        self.fail(f"作业 {job_id} 在 {timeout}s 内没有结束")

    # ---- 主流程
    def test_start_returns_fast_then_completes(self):
        payload, elapsed = self.start()
        self.assertLess(elapsed, 10, "start 不应等待任务完成")
        self.assertEqual(payload["status"], "running")
        self.assertTrue(payload["job_id"])
        final = self.wait_final(payload["job_id"])
        self.assertEqual(final["status"], "completed", final)
        self.assertEqual(final["session_id"], "fake-new-0001")
        code, result = run(["result", "--project-root", str(self.root),
                            "--job-id", payload["job_id"]])
        self.assertEqual(code, 0, result)
        self.assertIn("PONG", result.get("result") or "")
        self.assertFalse(result.get("truncated"))
        job_dir = self.root / ".team" / "persistent_agent_jobs" / payload["job_id"]
        for name in ("job.json", "prompt.txt", "stdout.txt", "stderr.txt", "result.txt"):
            self.assertTrue((job_dir / name).is_file(), name)

    def test_failed_wrapper_reports_readable_error(self):
        payload, _ = self.start(env_extra={"FAKE_WRAPPER_BEHAVIOR": "fail"})
        final = self.wait_final(payload["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertIn("假封装脚本报告失败", final.get("error") or "")

    def test_crash_without_json_is_failed_with_logs(self):
        payload, _ = self.start(env_extra={"FAKE_WRAPPER_BEHAVIOR": "crash"})
        final = self.wait_final(payload["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertTrue(final.get("error"))
        self.assertIn("boom", final.get("stderr_tail") or "")

    def test_exit_code_1_but_valid_ok_json_counts_as_success(self):
        payload, _ = self.start(env_extra={"FAKE_WRAPPER_BEHAVIOR": "exit1ok"})
        final = self.wait_final(payload["job_id"])
        self.assertEqual(final["status"], "completed", final)
        self.assertEqual(final["exit_code"], 1)

    def test_resume_keeps_session_id(self):
        code, payload = run(["resume", "--provider", "claude",
                             "--project-root", str(self.root),
                             "--session-id", "fake-resume-0002",
                             "--prompt-file", str(self.prompt)])
        self.assertEqual(code, 0, payload)
        final = self.wait_final(payload["job_id"])
        self.assertEqual(final["status"], "completed", final)
        self.assertEqual(final["session_id"], "fake-resume-0002")

    def test_result_while_running(self):
        payload, _ = self.start(env_extra={"FAKE_WRAPPER_SLEEP": "8"})
        code, result = run(["result", "--project-root", str(self.root),
                            "--job-id", payload["job_id"]])
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "running")
        self.assertIn("仍在运行", result.get("message") or "")
        run(["stop", "--project-root", str(self.root), "--job-id", payload["job_id"]])

    def test_stop_kills_running_job(self):
        payload, _ = self.start(env_extra={"FAKE_WRAPPER_SLEEP": "60"})
        pid = payload["pid"]
        self.assertTrue(pid)
        code, stopped = run(["stop", "--project-root", str(self.root),
                             "--job-id", payload["job_id"]])
        self.assertEqual(code, 0, stopped)
        self.assertEqual(stopped["status"], "stopped")
        self.assertTrue(stopped["ok"], stopped)
        time.sleep(0.5)
        code, again = run(["status", "--project-root", str(self.root),
                           "--job-id", payload["job_id"]])
        self.assertEqual(again["status"], "stopped", "停止后不能被刷新成 completed")
        code, repeat = run(["stop", "--project-root", str(self.root),
                            "--job-id", payload["job_id"]])
        self.assertEqual(repeat["status"], "stopped")
        self.assertIn("无需停止", repeat.get("message") or "")

    def test_list_merges_providers(self):
        code, payload = run(["list", "--project-root", str(self.root)])
        self.assertEqual(code, 0, payload)
        providers = {item.get("provider") for item in payload["items"]}
        self.assertEqual(providers, {"claude", "codex"})
        self.assertTrue(all(item.get("session_id") for item in payload["items"]))

    def test_illegal_job_id_is_rejected(self):
        for bad in ("../../evil", "..", "a/b", "", "x" * 100):
            code, payload = run(["status", "--project-root", str(self.root), "--job-id", bad])
            self.assertNotEqual(code, 0, bad)
            self.assertFalse(payload["ok"], bad)
        self.assertFalse((self.root / ".." / "evil").exists())

    def test_project_root_must_be_absolute_existing_dir(self):
        code, payload = run(["status", "--project-root", "relative/dir", "--job-id", "abc"])
        self.assertNotEqual(code, 0)
        self.assertIn("绝对路径", payload["error"])
        code, payload = run(["status", "--project-root", str(self.root / "missing"), "--job-id", "abc"])
        self.assertNotEqual(code, 0)
        self.assertIn("不存在", payload["error"])

    def test_unknown_job(self):
        code, payload = run(["status", "--project-root", str(self.root), "--job-id", "nope-123"])
        self.assertNotEqual(code, 0)
        self.assertIn("作业不存在", payload["error"])

    def test_jobs_are_isolated_in_target_project(self):
        payload, _ = self.start()
        self.wait_final(payload["job_id"])
        self.assertTrue((self.root / ".team" / "persistent_agent_jobs").is_dir())


if __name__ == "__main__":
    unittest.main()
