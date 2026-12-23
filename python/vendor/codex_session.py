#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenAI Codex CLI 原生持久会话的薄封装（与 claude_session.py 同类，最小完整版）。

子命令：
    new [--cwd DIR] [--title 标题] [--prompt/--prompt-file ...] [--deadline-seconds N]
    resume <thread_id> [--cwd DIR] [--prompt/--prompt-file ...] [--deadline-seconds N]
    list [--limit N]
    show <thread_id>
    status <thread_id>

要点：
- 首轮：codex -C <cwd> -a never -s workspace-write -c approval_policy="never" exec
         --skip-git-repo-check --json -o <last_message.txt> "<prompt>"
- 续聊：codex -C <cwd> -a never -s workspace-write -c approval_policy="never"
         exec resume --skip-git-repo-check --json -o <last_message.txt> <thread_id> "<prompt>"
- --skip-git-repo-check：项目目录不是 Git 仓库时 Codex 默认拒绝运行，这里显式允许；
  沙箱与审批策略不变。
- thread id 只能从首轮的 thread.started 事件捕获；resume 沿用同一个 id。
- 最终回复以 -o 文件为准；stdout JSONL 原文存日志。
- 会话数据在 <项目根>/.team/codex_sessions/；同一会话运行中用文件锁串行。
- 超时/超工具数：杀掉整个进程树（Windows taskkill /T /F）。
- 项目根优先环境变量 ``PERSISTENT_AGENT_PROJECT_ROOT``（dsh-persistent-agents 作业引擎总会设置），
  没有时退回本文件上一级（原项目 tools/ 布局）。
- 可执行文件查找：PERSISTENT_CODEX_BIN / SMP_CODEX_BIN → PATH →
  %LOCALAPPDATA%\\OpenAI\\Codex\\bin\\*\\codex.exe（取最新）；不写死用户名/盘符。

本文件作为 dsh-persistent-agents 的可移植包装器随包分发：项目根可由环境变量指定，
可执行文件自动发现，也可独立作为 CLI 使用；CLI、输出格式、锁与超时保持通用。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path


def _project_root() -> Path:
    """项目根：环境变量优先；没有时退回原 tools/ 布局的上一级。"""
    raw = os.environ.get("PERSISTENT_AGENT_PROJECT_ROOT", "").strip().strip('"')
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parents[2]      # vendor/ layout: two levels up is the project root


ROOT = _project_root()
SESSION_DIR = ROOT / ".team" / "codex_sessions"
LOG_DIR = SESSION_DIR / "logs"
PROGRESS_DIR = SESSION_DIR / "progress"

HISTORY_LIMIT = 50
LOCK_STALE_AFTER_DEAD_PID = 60.0
CHECK_INTERVAL = 1.0

# item.completed 里 item.type 属于「执行了一个工具」的类型
TOOL_ITEM_TYPES = {
    "command_execution", "mcp_tool_call", "file_change", "web_search",
    "patch_apply", "shell", "tool_call",
}

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_CANNOT_START = 2


class WrapperError(Exception):
    def __init__(self, message, *, code="error", exit_code=EXIT_CANNOT_START):
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code


# ---------------------------------------------------------------- 输出 / 时间

def emit(payload):
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        print(text)


def now_iso():
    return dt.datetime.now().replace(microsecond=0).isoformat()


def _duration(started):
    return round(time.monotonic() - started, 3)


def normalize_session_id(raw):
    text = str(raw or "").strip()
    if not text:
        raise WrapperError("session id 不能为空")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,}$", text):
        raise WrapperError("session id 不合法：" + text[:80])
    return text


def session_paths(session_id):
    base = SESSION_DIR / session_id
    return {
        "base": base,
        "meta": base / "meta.json",
        "lock": base / "session.lock",
        "progress_md": PROGRESS_DIR / (session_id + ".md"),
        "progress_json": PROGRESS_DIR / (session_id + ".json"),
    }


def rel(path):
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def load_meta(session_id):
    path = session_paths(session_id)["meta"]
    if not path.exists():
        raise WrapperError("会话不存在：" + session_id, code="not_found", exit_code=EXIT_RUN_FAILED)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WrapperError("会话元数据读不出来：" + str(exc), code="bad_meta",
                           exit_code=EXIT_RUN_FAILED)


def save_meta(meta):
    paths = session_paths(meta["session_id"])
    paths["meta"].parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(paths["meta"], json.dumps(meta, ensure_ascii=False, indent=2))


def _atomic_write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex[:8])
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 锁

def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", "PID eq " + str(pid), "/NH"],
                             capture_output=True, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return str(pid) in (out.stdout or "")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SessionLock:
    """O_EXCL 文件锁：同一会话同一时刻只允许一个运行。"""

    def __init__(self, session_id):
        self.session_id = session_id
        self.path = session_paths(session_id)["lock"]
        self.info = {"pid": os.getpid(), "created_at": now_iso(), "host": os.uname().nodename
                     if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", "")}
        self.acquired = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(self.info, handle)
                self.acquired = True
                return self
            except FileExistsError:
                if self._clear_stale():
                    continue
                raise WrapperError("该会话正在运行（锁已被占用）：" + str(self.path),
                                   code="locked", exit_code=EXIT_RUN_FAILED)
        raise WrapperError("拿不到会话锁：" + str(self.path), code="locked",
                           exit_code=EXIT_RUN_FAILED)

    def _clear_stale(self):
        try:
            info = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        pid = info.get("pid")
        if _pid_alive(pid):
            return False
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return False
        if age < LOCK_STALE_AFTER_DEAD_PID:
            return False
        try:
            self.path.unlink()
            return True
        except OSError:
            return False

    def __exit__(self, exc_type, exc, tb):
        if self.acquired:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.acquired = False
        return False


def lock_info(session_id):
    path = session_paths(session_id)["lock"]
    if not path.exists():
        return None
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}
    info["alive"] = _pid_alive(info.get("pid"))
    return info


# ---------------------------------------------------------------- 可执行文件

def _env_codex_bin():
    for key in ("PERSISTENT_CODEX_BIN", "SMP_CODEX_BIN"):
        raw = os.environ.get(key, "").strip().strip('"')
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            return candidate
        found = shutil.which(raw)
        if found:
            return Path(found)
        raise WrapperError(key + " 指向的 codex 可执行文件不存在：" + raw, code="codex_bin_missing")
    return None


def _localappdata_candidates():
    base = os.environ.get("LOCALAPPDATA", "").strip()
    if not base:
        return []
    root = Path(base) / "OpenAI" / "Codex" / "bin"
    if not root.is_dir():
        return []
    found = [p for p in root.glob("*/codex.exe") if p.is_file()]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def find_codex_bin():
    """环境变量 → PATH → %LOCALAPPDATA%\\OpenAI\\Codex\\bin\\*\\codex.exe（最新）。"""
    candidate = _env_codex_bin()
    if candidate is not None:
        return candidate
    found = shutil.which("codex")
    if found:
        return Path(found)
    for path in _localappdata_candidates():
        return path
    raise WrapperError(
        "找不到 codex 可执行文件；请设置 PERSISTENT_CODEX_BIN（或 SMP_CODEX_BIN）指向 codex.exe，"
        "或把 codex 放进 PATH", code="codex_bin_missing")


# ---------------------------------------------------------------- 提示词

MAX_PROMPT_FILE_BYTES = 2 * 1024 * 1024


def read_prompt(args):
    if getattr(args, "prompt_file", None):
        path = Path(args.prompt_file)
        if not path.is_file():
            raise WrapperError("提示词文件不存在：" + str(path))
        if path.stat().st_size > MAX_PROMPT_FILE_BYTES:
            raise WrapperError("提示词文件过大（上限 2MB）")
        text = path.read_text(encoding="utf-8")
    else:
        text = getattr(args, "prompt", None) or ""
    text = text.strip()
    if not text:
        raise WrapperError("需要提示词：用位置参数 prompt 或 --prompt-file")
    return text


# ---------------------------------------------------------------- 进程执行

def _kill_tree(proc):
    """杀掉整个进程树（Windows taskkill /T /F；POSIX 杀进程组）。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.killpg(os.getpgid(proc.pid), 9)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


class StreamState:
    def __init__(self):
        self.events = 0
        self.tool_calls = 0
        self.last_assistant = ""
        self.last_command = ""
        self.thread_id = None
        self.turn_failed = None
        self.error_event = None
        self.stderr_lines = []
        self.raw_lines = []

    def on_line(self, line):
        if line.strip():
            self.raw_lines.append(line.rstrip("\r\n"))
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        self.events += 1
        etype = str(event.get("type") or "")
        if etype == "thread.started":
            self.thread_id = event.get("thread_id") or self.thread_id
        elif etype == "turn.failed":
            err = event.get("error") or {}
            self.turn_failed = str(err.get("message") if isinstance(err, dict) else err) or "turn failed"
        elif etype == "error":
            msg = event.get("message") or (event.get("error") or {}).get("message")
            self.error_event = str(msg or "error")
        elif etype in ("item.completed", "item.updated", "item.started"):
            item = event.get("item") or {}
            itype = str(item.get("type") or "")
            if etype == "item.completed" and itype in TOOL_ITEM_TYPES:
                self.tool_calls += 1
            if itype == "command_execution":
                cmd = item.get("command")
                if isinstance(cmd, list):
                    cmd = " ".join(str(x) for x in cmd)
                if cmd:
                    self.last_command = str(cmd)[:200]
            text = item.get("text") or item.get("content")
            if etype == "item.completed" and itype in ("agent_message", "message") and isinstance(text, str):
                self.last_assistant = text.strip()[:2000]

    def add_stderr(self, text):
        for line in text.splitlines():
            if line.strip():
                self.stderr_lines.append(line.rstrip())
        del self.stderr_lines[:-50]

    def snapshot(self, final_state, final_error=None, result=""):
        return {
            "session_id": self.thread_id,
            "state": final_state,
            "events": self.events,
            "tool_calls": self.tool_calls,
            "last_assistant_text": self.last_assistant,
            "last_command": self.last_command,
            "result": (result or "")[:4000],
            "error": final_error,
            "stderr": "\n".join(self.stderr_lines[-20:]),
            "updated_at": now_iso(),
        }


def write_progress(session_id, snapshot):
    paths = session_paths(session_id)
    _atomic_write_text(paths["progress_json"], json.dumps(snapshot, ensure_ascii=False, indent=2))
    md = [
        "# Codex 会话 " + session_id,
        "",
        "- 状态：" + str(snapshot.get("state") or "running"),
        "- 更新：" + str(snapshot.get("updated_at") or ""),
        "- 事件数：" + str(snapshot.get("events") or 0),
        "- 工具/命令数：" + str(snapshot.get("tool_calls") or 0),
    ]
    if snapshot.get("last_command"):
        md.append("- 最近命令：`" + str(snapshot["last_command"])[:200] + "`")
    if snapshot.get("last_assistant_text"):
        md += ["", "## 最近助手文本", "", str(snapshot["last_assistant_text"])[:2000]]
    if snapshot.get("error"):
        md += ["", "## 错误", "", str(snapshot["error"])[:1000]]
    if snapshot.get("stderr"):
        md += ["", "## stderr 摘要", "", "```", str(snapshot["stderr"])[-1500:], "```"]
    _atomic_write_text(paths["progress_md"], "\n".join(md) + "\n")


class Reader(threading.Thread):
    def __init__(self, handle, sink, name):
        super().__init__(daemon=True, name=name)
        self.handle = handle
        self.sink = sink

    def run(self):
        try:
            for line in iter(self.handle.readline, ""):
                self.sink(line)
        except Exception:
            pass
        finally:
            try:
                self.handle.close()
            except Exception:
                pass


def run_process(command, cwd, deadline, max_tool_calls, state):
    """起子进程、读 JSONL、执行硬上限；返回 (exit_code, budget_exceeded, timed_out)。"""
    started = time.monotonic()
    popen_kwargs = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        command, cwd=str(cwd), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        **popen_kwargs,
    )
    q = queue.Queue()

    def out_sink(line):
        q.put(("out", line))

    def err_sink(line):
        q.put(("err", line))

    readers = [Reader(proc.stdout, out_sink, "codex-stdout"),
               Reader(proc.stderr, err_sink, "codex-stderr")]
    for thread in readers:
        thread.start()

    budget = None
    last_check = 0.0
    try:
        while True:
            if deadline is not None and time.monotonic() - started >= deadline:
                budget = "deadline"
                break
            if max_tool_calls is not None and state.tool_calls >= max_tool_calls:
                budget = "tool_calls"
                break
            if proc.poll() is not None and q.empty():
                break
            try:
                kind, line = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if kind == "out":
                state.on_line(line)
            else:
                state.add_stderr(line)
            if time.monotonic() - last_check >= CHECK_INTERVAL:
                last_check = time.monotonic()
                write_progress(state.thread_id or "pending",
                               state.snapshot("running"))
        exited = proc.poll() is not None
        exit_code = proc.wait(timeout=5) if exited else None
    finally:
        if budget is not None:
            _kill_tree(proc)
            exit_code = proc.poll() if proc.poll() is not None else -1
        else:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
            exit_code = proc.returncode
        for thread in readers:
            thread.join(timeout=5)
        # 清空队列里剩余的事件，保证日志完整
        while True:
            try:
                kind, line = q.get_nowait()
            except queue.Empty:
                break
            if kind == "out":
                state.on_line(line)
            else:
                state.add_stderr(line)
    timed_out = budget == "deadline"
    return (exit_code if exit_code is not None else -1), budget, timed_out


# ---------------------------------------------------------------- 运行一次

def build_exec_command(codex, cwd, mode, session_id, prompt, last_message):
    """构造 codex exec 命令。

    --skip-git-repo-check 让 Codex 在非 Git 项目目录也能运行；沙箱
    （workspace-write）与审批策略（never）保持不变。
    """
    command = [str(codex), "-C", str(cwd), "-a", "never", "-s", "workspace-write",
               "-c", 'approval_policy="never"', "exec"]
    if mode == "resume":
        command.append("resume")
    command += ["--skip-git-repo-check", "--json", "-o", str(last_message)]
    if mode == "resume":
        command.append(session_id)
    command.append(prompt)
    return command


def run_session(mode, session_id, prompt, cwd, deadline, max_tool_calls):
    started = time.monotonic()
    paths = session_paths(session_id)
    meta = None
    if mode == "resume":
        meta = load_meta(session_id)
        session_id = meta["session_id"]            # 永远是原 thread id
        cwd = Path(cwd or meta.get("cwd") or ROOT).resolve()
    else:
        cwd = Path(cwd or Path.cwd()).resolve()
    if not cwd.is_dir():
        raise WrapperError("工作目录不存在：" + str(cwd))

    with SessionLock(session_id):
        codex = find_codex_bin()
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = LOG_DIR / session_id
        run_dir.mkdir(parents=True, exist_ok=True)
        raw_path = run_dir / f"{stamp}-{uuid.uuid4().hex[:6]}.jsonl"
        stderr_path = run_dir / f"{stamp}-{uuid.uuid4().hex[:6]}.stderr.log"
        last_message = run_dir / f"{stamp}-{uuid.uuid4().hex[:6]}.last_message.txt"

        command = build_exec_command(codex, cwd, mode, session_id, prompt, last_message)

        state = StreamState()
        if mode == "resume":
            state.thread_id = session_id
        write_progress(session_id, state.snapshot("running"))
        exit_code, budget, timed_out = run_process(command, cwd, deadline, max_tool_calls, state)

        # 原始日志：stdout JSONL 原文逐行保存（读到什么存什么），stderr 另存
        raw_path.write_text("\n".join(state.raw_lines) + ("\n" if state.raw_lines else ""),
                            encoding="utf-8")
        stderr_text = "\n".join(state.stderr_lines)
        stderr_path.write_text(stderr_text, encoding="utf-8")
        result = ""
        if last_message.is_file():
            result = last_message.read_text(encoding="utf-8", errors="replace").strip("\n")
            result = re.sub(r"\n{3,}", "\n\n", result)
        if mode == "new":
            if not state.thread_id:
                raise WrapperError("Codex 没有返回 thread id；输出见 " + rel(raw_path),
                                   code="no_thread_id", exit_code=EXIT_RUN_FAILED)
            session_id = normalize_session_id(state.thread_id)
            # 首轮跑之前还不知道 thread id，日志先落在 pending- 目录；拿到后搬到真实 id 目录
            if run_dir.name != session_id:
                real_dir = LOG_DIR / session_id
                real_dir.mkdir(parents=True, exist_ok=True)
                moved = {}
                for path in (raw_path, stderr_path, last_message):
                    target = real_dir / path.name
                    if path.exists():
                        os.replace(path, target)
                    moved[path] = target
                raw_path, stderr_path, last_message = (moved[raw_path], moved[stderr_path],
                                                      moved[last_message])
                try:
                    run_dir.rmdir()
                except OSError:
                    pass
                pending_md = PROGRESS_DIR / (run_dir.name + ".md")
                pending_json = PROGRESS_DIR / (run_dir.name + ".json")
                for leftover in (pending_md, pending_json):
                    try:
                        leftover.unlink()
                    except OSError:
                        pass
                paths = session_paths(session_id)

        error = None
        if budget:
            error = "超过预算（" + budget + "），已终止 Codex 进程树"
        elif exit_code != 0:
            error = (state.turn_failed or state.error_event or
                     "codex 退出码 " + str(exit_code))
            if stderr_text.strip():
                error += "；stderr：" + stderr_text.strip().splitlines()[-1][:300]
        elif state.turn_failed:
            exit_code = 1
            error = state.turn_failed
        elif state.error_event:
            exit_code = 1
            error = state.error_event

        ok = exit_code == 0 and not budget and not error
        elapsed = _duration(started)
        progress_snapshot = state.snapshot(
            "budget_exceeded" if budget else ("finished" if ok else "failed"),
            error, result)
        write_progress(session_id, progress_snapshot)

        meta = load_meta(session_id) if mode == "resume" else None
        if meta is None:
            meta = {"session_id": session_id, "cwd": str(cwd), "title": None,
                    "created_at": now_iso(), "turns": 0, "history": []}
        meta.update({
            "cwd": str(cwd),
            "updated_at": now_iso(),
            "turns": int(meta.get("turns") or 0) + 1,
            "last_exit_code": exit_code,
            "last_ok": bool(ok),
            "last_duration_seconds": elapsed,
            "last_log": rel(raw_path),
            "last_raw_output": rel(raw_path),
            "last_stderr": rel(stderr_path),
            "last_result": result[:4000],
            "last_error": error,
            "last_budget_exceeded": budget,
        })
        history = meta.get("history") or []
        history.append({"at": now_iso(), "mode": mode, "prompt": prompt[:200],
                        "exit_code": exit_code, "ok": bool(ok), "duration_seconds": elapsed,
                        "budget_exceeded": budget,
                        "log": rel(raw_path), "result": result[:500]})
        meta["history"] = history[-HISTORY_LIMIT:]
        save_meta(meta)

    return {
        "ok": bool(ok),
        "session_id": session_id,
        "mode": mode,
        "exit_code": exit_code,
        "result": result,
        "error": error,
        "duration_seconds": elapsed,
        "log": rel(raw_path),
        "raw_output": rel(raw_path),
        "stderr_output": rel(stderr_path),
        "progress_path": rel(paths["progress_md"]),
        "budget_exceeded": budget,
        "tool_calls": state.tool_calls,
        "events": state.events,
    }


# ---------------------------------------------------------------- 子命令

def cmd_new(args):
    deadline = _check_deadline(args.deadline_seconds)
    max_tool_calls = _check_max_tool_calls(args.max_tool_calls)
    prompt = read_prompt(args)
    return run_session("new", "pending-" + uuid.uuid4().hex[:12], prompt,
                       args.cwd, deadline, max_tool_calls)


def cmd_resume(args):
    deadline = _check_deadline(args.deadline_seconds)
    max_tool_calls = _check_max_tool_calls(args.max_tool_calls)
    session_id = normalize_session_id(args.session_id)
    prompt = read_prompt(args)
    return run_session("resume", session_id, prompt, args.cwd, deadline, max_tool_calls)


def cmd_list(args):
    items = []
    if SESSION_DIR.is_dir():
        for meta_path in sorted(SESSION_DIR.glob("*/meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            sid = meta.get("session_id") or meta_path.parent.name
            items.append({
                "session_id": sid,
                "cwd": meta.get("cwd"),
                "title": meta.get("title"),
                "status": "running" if lock_info(sid) else ("ok" if meta.get("last_ok") else "failed"),
                "turns": int(meta.get("turns") or 0),
                "updated_at": meta.get("updated_at"),
            })
    items.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    limit = int(args.limit or 0)
    if limit > 0:
        items = items[:limit]
    return {"ok": True, "items": items, "total": len(items)}


def cmd_show(args):
    session_id = normalize_session_id(args.session_id)
    meta = load_meta(session_id)
    return {"ok": True, "session_id": session_id, "meta": meta,
            "lock": lock_info(session_id)}


def cmd_status(args):
    session_id = normalize_session_id(args.session_id)
    meta = load_meta(session_id)
    lock = lock_info(session_id)
    progress = None
    pj = session_paths(session_id)["progress_json"]
    if pj.is_file():
        try:
            progress = json.loads(pj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            progress = None
    return {"ok": True, "session_id": session_id, "running": bool(lock),
            "lock": lock, "turns": meta.get("turns"),
            "last_ok": meta.get("last_ok"),
            "last_exit_code": meta.get("last_exit_code"),
            "last_duration_seconds": meta.get("last_duration_seconds"),
            "last_budget_exceeded": meta.get("last_budget_exceeded"),
            "last_result": meta.get("last_result"),
            "progress": progress}


# ---------------------------------------------------------------- 参数

def _check_deadline(value):
    if value is None:
        return None
    value = float(value)
    if value <= 0:
        raise WrapperError("--deadline-seconds 必须大于 0")
    return value


def _check_max_tool_calls(value):
    if value is None:
        return None
    value = int(value)
    if value <= 0:
        raise WrapperError("--max-tool-calls 必须大于 0")
    return value


def build_parser():
    parser = argparse.ArgumentParser(
        prog="codex_session.py",
        description="OpenAI Codex CLI 持久会话封装（new/resume/list/show/status）。")
    sub = parser.add_subparsers(dest="command", required=True)

    def run_args(p):
        p.add_argument("--cwd", help="工作目录（默认当前目录；resume 默认沿用会话元数据）")
        p.add_argument("--title", help="会话标题（仅记录）")
        p.add_argument("--prompt", help="提示词")
        p.add_argument("--prompt-file", help="从 UTF-8 文件读提示词")
        p.add_argument("--deadline-seconds", type=float, help="硬超时（秒）")
        p.add_argument("--max-tool-calls", type=int, help="工具调用数上限")

    p_new = sub.add_parser("new", help="新建 Codex 会话并执行首个任务")
    run_args(p_new)
    p_new.set_defaults(func=cmd_new)

    p_resume = sub.add_parser("resume", help="恢复同一 thread 并执行新任务")
    p_resume.add_argument("session_id")
    run_args(p_resume)
    p_resume.set_defaults(func=cmd_resume)

    p_list = sub.add_parser("list", help="列出本机封装过的 Codex 会话")
    p_list.add_argument("--limit", type=int, default=0)
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="查看会话元数据与锁状态")
    p_show.add_argument("session_id")
    p_show.set_defaults(func=cmd_show)

    p_status = sub.add_parser("status", help="查看会话是否在运行/最近结果")
    p_status.add_argument("session_id")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        payload = args.func(args)
    except WrapperError as exc:
        emit({"ok": False, "session_id": getattr(args, "session_id", None), "mode": args.command,
              "exit_code": exc.exit_code, "result": "", "error": exc.message,
              "duration_seconds": 0, "log": None, "raw_output": None,
              "stderr_output": None, "progress_path": None,
              "budget_exceeded": None})
        return exc.exit_code
    except KeyboardInterrupt:
        emit({"ok": False, "error": "已中断", "exit_code": 130})
        return 130
    emit(payload)
    return EXIT_OK if payload.get("ok") else EXIT_RUN_FAILED


if __name__ == "__main__":
    sys.exit(main())
