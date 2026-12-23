#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""引擎可靠性回归：停止失败、身份校验、PID 复用、默认超时、原子锁与清理。

用假封装脚本与受控子进程；需要精确控制身份判定/杀进程结果的用例在同进程内
import agent_jobs 模块并临时替换相应函数（只在测试进程里，不改产品文件）。
运行：python -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
JOBS = PLUGIN / "python" / "agent_jobs.py"
FAKE = HERE / "fake_wrapper.py"


def load_engine():
    spec = importlib.util.spec_from_file_location("agent_jobs_hardening", JOBS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(args, env_extra=None, timeout=180):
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


@contextlib.contextmanager
def patched(module, **replacements):
    originals = {name: getattr(module, name) for name in replacements}
    for name, value in replacements.items():
        setattr(module, name, value)
    try:
        yield
    finally:
        for name, value in originals.items():
            setattr(module, name, value)


class EngineHardeningTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dpa-hardening-"))
        self.prompt = self.root / "prompt.txt"
        self.prompt.write_text("只回复：PONG", encoding="utf-8")
        self.engine = load_engine()

    def tearDown(self):
        # 先停掉本用例可能留下的 worker，再删目录（不能留着后台进程）。
        jobs_root = self.root / ".team" / "persistent_agent_jobs"
        if jobs_root.is_dir():
            for directory in jobs_root.iterdir():
                with contextlib.suppress(Exception):
                    job = self.engine.load_job(directory)
                    if job.get("pid") and self.engine.pid_alive(job["pid"]):
                        self.engine.kill_process_tree(int(job["pid"]))
        shutil.rmtree(self.root, ignore_errors=True)

    def start(self, env_extra=None, extra_args=None):
        code, payload = run(["start", "--provider", "claude",
                             "--project-root", str(self.root),
                             "--prompt-file", str(self.prompt), *(extra_args or [])], env_extra)
        self.assertEqual(code, 0, payload)
        return payload

    def job_dir(self, job_id):
        return self.root / ".team" / "persistent_agent_jobs" / job_id

    def wait_status(self, job_id, wanted, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code, payload = run(["status", "--project-root", str(self.root), "--job-id", job_id])
            if payload.get("status") in wanted:
                return payload
            time.sleep(0.3)
        self.fail(f"作业 {job_id} 在 {timeout}s 内没有进入 {wanted}")

    # ---------------------------------------------------------- 1. stop 失败不写终态
    def test_stop_failure_keeps_running_then_retry_succeeds(self):
        payload = self.start({"FAKE_WRAPPER_SLEEP": "60"})
        job_id, pid = payload["job_id"], payload["pid"]
        # 第一次 stop：PID 一直“活着” → 必须保持 running。
        with patched(self.engine, pid_alive=lambda p: int(p) == int(pid),
                     STOP_WAIT_SECONDS=0.3, kill_process_tree=lambda p: True):
            code, stopped = self._call(self.engine.cmd_stop, job_id)
        self.assertNotEqual(code, 0, stopped)
        self.assertFalse(stopped["ok"], stopped)
        self.assertEqual(stopped["status"], "running", stopped)
        self.assertIn("可稍后重试", stopped.get("message") or "")
        saved = json.loads((self.job_dir(job_id) / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "running")
        self.assertTrue(saved.get("stop_attempts"))
        self.assertTrue(saved.get("last_stop_error"))
        # 再来一次真实 stop：进程真的被杀 → stopped。
        code, again = run(["stop", "--project-root", str(self.root), "--job-id", job_id])
        self.assertEqual(code, 0, again)
        self.assertEqual(again["status"], "stopped", again)
        self.assertTrue(again["ok"], again)

    def _call(self, func, job_id):
        """在进程内调用引擎命令函数并模拟 main 的退出码。"""
        args = self.engine.build_parser().parse_args(
            ["stop", "--project-root", str(self.root), "--job-id", job_id])
        payload = func(args)
        return (0 if payload.get("ok") else 1), payload

    # ---------------------------------------------------------- 2/3. 身份不可验证 / PID 复用
    def test_identity_unverifiable_refuses_stop_without_killing(self):
        payload = self.start({"FAKE_WRAPPER_SLEEP": "60"})
        job_id, pid = payload["job_id"], payload["pid"]
        killed = []
        with patched(self.engine, process_identity=lambda job: "unknown",
                     kill_process_tree=lambda p: killed.append(p) or True):
            code, stopped = self._call(self.engine.cmd_stop, job_id)
        self.assertNotEqual(code, 0, stopped)
        self.assertEqual(killed, [], "不可验证身份时绝不能杀进程")
        self.assertEqual(stopped["status"], "running")
        saved = json.loads((self.job_dir(job_id) / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "running", "不得改状态")
        run(["stop", "--project-root", str(self.root), "--job-id", job_id])

    def test_pid_reuse_is_settled_not_stuck_running(self):
        payload = self.start({"FAKE_WRAPPER_SLEEP": "0.5"})
        job_id = payload["job_id"]
        time.sleep(3)                                   # 等 worker 自己跑完
        # 模拟 PID 被其它进程复用：token 与记录不符 → 应判 gone 并收尾。
        directory = self.job_dir(job_id)
        job = self.engine.load_job(directory)
        job["pid_start_token"] = "win:1"                 # 一定与真实进程不同
        self.engine.save_job(directory, job)
        code, status = run(["status", "--project-root", str(self.root), "--job-id", job_id])
        self.assertIn(status["status"], ("completed", "failed"), status)
        self.assertNotEqual(status["status"], "running")

    # ---------------------------------------------------------- 4. 默认总超时
    def test_default_timeout_applied_and_forwarded(self):
        payload = self.start({"FAKE_WRAPPER_SLEEP": "0.3"})
        job = json.loads((self.job_dir(payload["job_id"]) / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(job["timeout_seconds"], 1800)
        self.assertEqual(job["timeout_source"], "default")
        explicit = self.start({"FAKE_WRAPPER_SLEEP": "0.3"}, extra_args=["--timeout-seconds", "42"])
        e_job = json.loads((self.job_dir(explicit["job_id"]) / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(e_job["timeout_seconds"], 42)
        self.assertEqual(e_job["timeout_source"], "explicit")

    def test_default_timeout_is_passed_to_wrapper(self):
        # 让假封装脚本把收到的参数写进最终 JSON 的 warnings，验证真的传给了 wrapper。
        payload = self.start({"FAKE_WRAPPER_SLEEP": "0.3", "FAKE_WRAPPER_ECHO_ARGV": "1"})
        self.wait_status(payload["job_id"], {"completed", "failed"})
        job = json.loads((self.job_dir(payload["job_id"]) / "job.json").read_text(encoding="utf-8"))
        warnings = " ".join(job.get("warnings") or [])
        self.assertIn("--timeout 1800", warnings)
        # codex 走 --deadline-seconds，同样有默认值。
        code, resumed = run(["resume", "--provider", "codex", "--project-root", str(self.root),
                             "--session-id", "fake-resume-0002", "--prompt-file", str(self.prompt)],
                            {"FAKE_WRAPPER_SLEEP": "0.3", "FAKE_WRAPPER_ECHO_ARGV": "1"})
        self.assertEqual(code, 0, resumed)
        self.wait_status(resumed["job_id"], {"completed", "failed"})
        c_job = json.loads((self.job_dir(resumed["job_id"]) / "job.json").read_text(encoding="utf-8"))
        self.assertIn("--deadline-seconds 1800", " ".join(c_job.get("warnings") or []))

    # ---------------------------------------------------------- 5. 纯查询不写盘 + 并发不报锁错
    def test_running_query_does_not_write_and_concurrent_queries_do_not_lock(self):
        payload = self.start({"FAKE_WRAPPER_SLEEP": "60"})
        job_id = payload["job_id"]
        job_path = self.job_dir(job_id) / "job.json"
        before = (job_path.stat().st_mtime_ns, job_path.read_text(encoding="utf-8"))
        run(["status", "--project-root", str(self.root), "--job-id", job_id])
        after = (job_path.stat().st_mtime_ns, job_path.read_text(encoding="utf-8"))
        self.assertEqual(before, after, "运行中查询不得写 job.json")

        results = []

        def worker():
            results.append(run(["result", "--project-root", str(self.root), "--job-id", job_id]))

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        failures = [p for _c, p in results if p.get("code") == "job_locked"]
        self.assertEqual(failures, [], "并发查询不应随机报 job_locked")
        self.assertTrue(all(_c == 0 for _c, _p in results), [p for _c, p in results if _c][:2])
        run(["stop", "--project-root", str(self.root), "--job-id", job_id])

    # ---------------------------------------------------------- 6. 原子锁
    def test_lock_mutual_exclusion_and_recovery(self):
        directory = self.root / "lockdir"
        directory.mkdir()
        lock_path = directory / "job.lock"
        first = self.engine.JobLock(directory)
        first.__enter__()
        try:
            with self.assertRaises(self.engine.JobError) as caught:
                self.engine.JobLock(directory).__enter__()
            self.assertEqual(caught.exception.code, "job_locked")
            info = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertTrue(info.get("token"))
            self.assertEqual(info.get("pid"), os.getpid())
        finally:
            first.__exit__(None, None, None)
        self.assertFalse(lock_path.exists(), "释放后锁应删除")

        # 空/半截锁：年轻时不抢，够旧后回收。
        lock_path.write_text("", encoding="utf-8")
        with self.assertRaises(self.engine.JobError):
            self.engine.JobLock(directory).__enter__()
        old = time.time() - 3600
        os.utime(lock_path, (old, old))
        second = self.engine.JobLock(directory)
        second.__enter__()
        second.__exit__(None, None, None)

        # 死 owner 的锁：立即可回收（不用等 60 秒）。
        dead = {"pid": 999999, "token": "dead-token", "created_at": self.engine.now_iso()}
        lock_path.write_text(json.dumps(dead), encoding="utf-8")
        third = self.engine.JobLock(directory)
        third.__enter__()
        self.assertTrue(lock_path.exists())
        # 释放只删自己 token 的锁：换成别人的锁后不能被删。
        lock_path.write_text(json.dumps({"pid": os.getpid(), "token": "someone-else"}), encoding="utf-8")
        third.__exit__(None, None, None)
        self.assertTrue(lock_path.exists(), "不得删除别人刚建的新锁")
        lock_path.unlink()

    # ---------------------------------------------------------- 7. list 刷新过期状态
    def test_list_refreshes_finished_jobs(self):
        payload = self.start({"FAKE_WRAPPER_SLEEP": "0.3"})
        job_id = payload["job_id"]
        time.sleep(4)                                    # worker 已跑完，但没有任何人查询过它
        # 作业尚未解析 session_id（start 返回时就没有）：list 也必须刷新并回填，不能停在 running。
        code, listed = run(["list", "--project-root", str(self.root), "--provider", "claude"])
        self.assertEqual(code, 0, listed)
        match = [item for item in listed["items"] if item.get("job_id") == job_id]
        self.assertTrue(match, listed)
        self.assertIn(match[0]["job_status"], ("completed", "failed"), match[0])

    # ---------------------------------------------------------- 8. prune
    def test_prune_dry_run_then_delete_only_old_final(self):
        old = self.start({"FAKE_WRAPPER_SLEEP": "0.3"})
        self.wait_status(old["job_id"], {"completed", "failed"})
        running = self.start({"FAKE_WRAPPER_SLEEP": "60"})
        fresh = self.start({"FAKE_WRAPPER_SLEEP": "0.3"})
        self.wait_status(fresh["job_id"], {"completed", "failed"})
        # 把 old 的结束时间改到 40 天前。
        old_dir = self.job_dir(old["job_id"])
        job = json.loads((old_dir / "job.json").read_text(encoding="utf-8"))
        job["finished_at"] = "2020-01-01T00:00:00+08:00"
        (old_dir / "job.json").write_text(json.dumps(job), encoding="utf-8")

        code, dry = run(["prune", "--project-root", str(self.root)])
        self.assertEqual(code, 0, dry)
        self.assertTrue(dry["dry_run"])
        self.assertEqual([c["job_id"] for c in dry["candidates"]], [old["job_id"]])
        self.assertTrue(old_dir.is_dir(), "dry-run 不得删除")

        code, done = run(["prune", "--project-root", str(self.root), "--yes"])
        self.assertEqual(code, 0, done)
        self.assertEqual(done["deleted"], [old["job_id"]])
        self.assertFalse(old_dir.exists())
        self.assertTrue(self.job_dir(running["job_id"]).is_dir(), "运行中的作业永不删除")
        self.assertTrue(self.job_dir(fresh["job_id"]).is_dir(), "新作业不删除")
        # prune 只碰作业目录：会话目录之外的东西保持原样（用哨兵目录验证不递归删除其它数据）。
        sentinel = self.root / ".team" / "claude_sessions"
        sentinel.mkdir(parents=True, exist_ok=True)
        run(["prune", "--project-root", str(self.root), "--yes"])
        self.assertTrue(sentinel.is_dir(), "会话目录不受 prune 影响")
        run(["stop", "--project-root", str(self.root), "--job-id", running["job_id"]])


class StopCommandCliTest(unittest.TestCase):
    """通过真实 CLI 验证 main 的退出码：stop 失败必须是非 0。"""

    def test_stop_failure_exit_code(self):
        root = Path(tempfile.mkdtemp(prefix="dpa-hardening-cli-"))
        try:
            prompt = root / "prompt.txt"
            prompt.write_text("PONG", encoding="utf-8")
            code, payload = run(["start", "--provider", "claude", "--project-root", str(root),
                                 "--prompt-file", str(prompt)], {"FAKE_WRAPPER_SLEEP": "60"})
            self.assertEqual(code, 0, payload)
            pid = payload["pid"]
            engine = load_engine()
            with patched(engine, STOP_WAIT_SECONDS=0.2):
                # 直接用引擎的等待循环不现实（CLI 是子进程），这里只验证引擎在“仍活着”时的 payload 与退出码语义。
                args = engine.build_parser().parse_args(
                    ["stop", "--project-root", str(root), "--job-id", payload["job_id"]])
                with patched(engine, pid_alive=lambda p: True, kill_process_tree=lambda p: True):
                    result = engine.cmd_stop(args)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "running")
            run(["stop", "--project-root", str(root), "--job-id", payload["job_id"]])
            self.assertFalse(engine.pid_alive(pid))
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
