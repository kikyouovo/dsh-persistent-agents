#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""随包 vendor 封装脚本的可移植性检查：ROOT 环境变量覆盖、CLI 保持、无个人路径。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENDOR = HERE.parent / "python" / "vendor"


def run_vendor(script: Path, args, env_extra=None):
    env = dict(os.environ)
    env.update(env_extra or {})
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return subprocess.run([sys.executable, str(script), *args], capture_output=True,
                          timeout=120, env=env)


class VendorPortabilityTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dpa-vendor-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_root_env_override_claude(self):
        script = VENDOR / "claude_session.py"
        done = run_vendor(script, ["list"], {"PERSISTENT_AGENT_PROJECT_ROOT": str(self.root)})
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertTrue((self.root / ".team" / "claude_sessions").is_dir(),
                        "会话目录必须落在目标项目 .team 下")

    def test_root_env_override_codex(self):
        script = VENDOR / "codex_session.py"
        done = run_vendor(script, ["list"], {"PERSISTENT_AGENT_PROJECT_ROOT": str(self.root)})
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout.decode("utf-8"))
        self.assertTrue(payload["ok"])
        # codex 的 list 只读、不建目录：直接加载模块确认 SESSION_DIR 指向目标项目，且不存在全局家目录状态。
        code = ("import importlib.util; "
                f"spec = importlib.util.spec_from_file_location('cx', r'{script}'); "
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                "print(m.SESSION_DIR)")
        env = dict(os.environ, PERSISTENT_AGENT_PROJECT_ROOT=str(self.root))
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(done.stdout.strip()),
                         (self.root / ".team" / "codex_sessions").resolve())

    def test_codex_exec_allows_non_git_directories(self):
        # Codex 默认要求工作目录在 Git 仓库里；两种模式都必须显式跳过该检查。
        script = VENDOR / "codex_session.py"
        code = (
            "import importlib.util; "
            f"spec = importlib.util.spec_from_file_location('cx', r'{script}'); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "new = m.build_exec_command('codex', 'workdir', 'new', None, 'hi', 'last.txt'); "
            "resume = m.build_exec_command('codex', 'workdir', 'resume', 'thread-1234', 'hi', 'last.txt'); "
            "assert '--skip-git-repo-check' in new, new; "
            "assert '--skip-git-repo-check' in resume, resume; "
            "assert 'resume' in resume and 'thread-1234' in resume, resume; "
            "assert new[-1] == 'hi' and resume[-1] == 'hi'; "
            "print('OK')"
        )
        env = dict(os.environ, PERSISTENT_AGENT_PROJECT_ROOT=str(self.root))
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("OK", done.stdout)

    def test_help_keeps_original_cli(self):
        claude = run_vendor(VENDOR / "claude_session.py", ["new", "--help"]).stdout.decode("utf-8")
        for token in ("--prompt-file", "--scope-paths", "--permission-mode",
                      "--deadline-seconds", "--max-tool-calls", "--check-interval"):
            self.assertIn(token, claude)
        top = run_vendor(VENDOR / "claude_session.py", ["--help"]).stdout.decode("utf-8")
        for token in ("new", "resume", "list", "show", "status"):
            self.assertIn(token, top)
        codex = run_vendor(VENDOR / "codex_session.py", ["new", "--help"]).stdout.decode("utf-8")
        for token in ("--deadline-seconds", "--max-tool-calls", "--cwd", "--prompt-file"):
            self.assertIn(token, codex)

    def test_no_hardcoded_personal_paths(self):
        for script in ("claude_session.py", "codex_session.py"):
            text = (VENDOR / script).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"[A-Za-z]:\\+Users\\+", script)
            self.assertNotIn(str(Path.home()), text, script)

    def test_codex_bin_discovery_without_personal_path(self):
        # 用临时 LOCALAPPDATA 伪造最新候选；不依赖本机真实 Codex 安装。
        local = self.root / "local"
        old = local / "OpenAI" / "Codex" / "bin" / "old" / "codex.exe"
        new = local / "OpenAI" / "Codex" / "bin" / "new" / "codex.exe"
        for path, mtime in ((old, 1000), (new, 2000)):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"")
            os.utime(path, (mtime, mtime))
        script = VENDOR / "codex_session.py"
        code = ("import importlib.util, sys; "
                f"spec = importlib.util.spec_from_file_location('cx', r'{script}'); "
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                "print(m.find_codex_bin())")
        env = dict(os.environ, LOCALAPPDATA=str(local))
        env.pop("PERSISTENT_CODEX_BIN", None)
        env.pop("SMP_CODEX_BIN", None)
        done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(done.stdout.strip()), new, "应选最新的 codex.exe 候选")

    def test_claude_bin_env(self):
        fake = self.root / "claude.exe"
        fake.write_bytes(b"")
        script = VENDOR / "claude_session.py"
        code = ("import importlib.util; "
                f"spec = importlib.util.spec_from_file_location('cl', r'{script}'); "
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                "print(m.find_claude_bin())")
        env = dict(os.environ, PERSISTENT_CLAUDE_BIN=str(fake))
        done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(done.stdout.strip()), fake)


if __name__ == "__main__":
    unittest.main()
