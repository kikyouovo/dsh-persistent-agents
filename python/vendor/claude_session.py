#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Claude Code 原生持久会话的薄封装（供 DSH 等自动化调用）。

与 DSH 自带的一次性 subagent_claude_code 不同：这里用 Claude Code 自己的
``--session-id`` / ``--resume`` 让同一会话跨进程保留上下文。

子命令：
    new [--session-id UUID] [--title 标题] [--prompt/--prompt-file ...]
    resume <session_id> [--prompt/--prompt-file ...]
    list [--limit N]
    show <session_id>
    status <session_id>

要点：
- 运行目录固定为项目根，不依赖调用者的 cwd：
  优先环境变量 ``PERSISTENT_AGENT_PROJECT_ROOT``（dsh-persistent-agents 作业引擎总会设置），
  没有时退回本文件上一级（原项目 tools/ 布局）。
- 用 ``--output-format stream-json --verbose`` 逐行读事件；原始 JSONL 存日志目录，
  运行中按 ``--check-interval`` 把精简体检摘要写到 progress/（不刷屏）。
- 权限只允许 ``--permission-mode dontAsk``：不传 bypass / 跳过权限 / 关闭会话持久化，
  也不限制 setting-sources，项目 .claude/settings.local.json 与用户认证照常生效。
- 元数据、进度与会话日志放 ``<项目根>/.team/claude_sessions/``（.gitignore 已忽略 .team/）。
- 同一 session_id 用原子文件锁串行；超时终止整个子进程树。
- 输出永远是 UTF-8 JSON（stdout），Claude 的原始流写日志，便于排查。

本文件作为 dsh-persistent-agents 的可移植包装器随包分发：项目根可由环境变量指定，
也可独立作为 CLI 使用；CLI、输出格式、锁、超时与权限模式保持通用。
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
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
SESSION_DIR = ROOT / ".team" / "claude_sessions"
LOG_DIR = SESSION_DIR / "logs"
PROGRESS_DIR = SESSION_DIR / "progress"

DEFAULT_TIMEOUT = 1800.0
MAX_PROMPT_FILE_BYTES = 2 * 1024 * 1024
HISTORY_LIMIT = 50
LOCK_STALE_AFTER_DEAD_PID = 60.0       # 死进程的锁至少放 60 秒再清理，避开启动瞬间
LOCK_STALE_UNREADABLE = 3600.0         # 锁内容读不出来时，超过 1 小时才敢清

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_CANNOT_START = 2


class WrapperError(Exception):
    """可直接转成 JSON 错误的失败。"""

    def __init__(self, message: str, *, code: str = "error",
                 exit_code: int = EXIT_CANNOT_START, session_id: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code
        self.session_id = session_id


# ---------------------------------------------------------------- 输出 / 时间

def emit(payload: dict) -> None:
    """把 UTF-8 JSON 写到 stdout（Windows 控制台代码页不影响管道内容）。"""
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:                                          # 极端情况下退回文本输出
        print(text)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _duration(started: float) -> float:
    return round(time.monotonic() - started, 3)


# ---------------------------------------------------------------- 路径 / 会话

def normalize_session_id(raw: str) -> str:
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, AttributeError, TypeError):
        raise WrapperError(f"session_id 不是合法 UUID：{raw!r}；请用 new 返回的 id",
                           code="invalid_session_id")


def metadata_path(session_id: str) -> Path:
    return SESSION_DIR / f"{session_id}.json"


def lock_path(session_id: str) -> Path:
    return SESSION_DIR / f"{session_id}.lock"


def rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except (ValueError, OSError):
        return str(path)


def load_meta(session_id: str) -> dict:
    path = metadata_path(session_id)
    if not path.is_file():
        raise WrapperError(
            f"会话不存在：{session_id}；请先 new，或检查 .team/claude_sessions 下的 id",
            code="session_not_found", session_id=session_id)
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WrapperError(f"会话元数据损坏：{rel(path)}（{exc}）；请修复或删除该文件后重新 new",
                           code="metadata_corrupt", session_id=session_id)
    if meta.get("session_id") != session_id:
        raise WrapperError(f"会话元数据与文件名不一致：{rel(path)}；请修复或删除该文件",
                           code="metadata_corrupt", session_id=session_id)
    return meta


def save_meta(meta: dict) -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    path = metadata_path(meta["session_id"])
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 进程 / 锁

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    import ctypes

    kernel32 = ctypes.windll.kernel32
    open_process = kernel32.OpenProcess
    open_process.restype = ctypes.c_void_p
    open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    get_exit_code = kernel32.GetExitCodeProcess
    get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    handle = open_process(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # 5 = 拒绝访问（进程可能活着）；87 = PID 不存在
        return kernel32.GetLastError() == 5
    try:
        code = ctypes.c_ulong()
        if not get_exit_code(handle, ctypes.byref(code)):
            return True
        return code.value == 259                            # STILL_ACTIVE
    finally:
        close_handle(handle)


class SessionLock:
    """同一 session_id 的原子排他锁（O_CREAT|O_EXCL）；不排队等待。"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.path = lock_path(session_id)
        self.token: str | None = None

    def __enter__(self) -> "SessionLock":
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        payload = json.dumps({
            "session_id": self.session_id,
            "pid": os.getpid(),
            "token": token,
            "created_at": now_iso(),
        }, ensure_ascii=False)
        for attempt in (0, 1):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    before = self.path.stat()
                except OSError:
                    continue                       # 锁刚被释放，直接重试
                info = self._read()
                age = self._age(info)
                if attempt == 0 and self._stale(info, age):
                    if self._unlink_if_unchanged(info, before):
                        continue
                pid = info.get("pid") if isinstance(info, dict) else None
                who = f"PID {pid}" if isinstance(pid, int) else "未知进程"
                raise WrapperError(
                    f"会话 {self.session_id} 正在被另一个进程使用（{who}，已锁定 {age:.0f} 秒）；"
                    "请等它结束后重试，不要并发驱动同一会话",
                    code="session_locked", session_id=self.session_id)
            else:
                try:
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                self.token = token
                return self
        raise WrapperError(f"无法获取会话锁：{rel(self.path)}", code="lock_failed",
                           session_id=self.session_id)

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.token:
            return
        try:
            info = json.loads(self.path.read_text(encoding="utf-8"))
            if info.get("token") == self.token:
                self.path.unlink(missing_ok=True)
        except (OSError, ValueError):
            # 锁文件已被清理或损坏：不要误删别人的锁，留给陈旧锁策略处理
            pass

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _age(self, info: dict) -> float:
        raw = info.get("created_at") if isinstance(info, dict) else None
        if raw:
            try:
                created = dt.datetime.fromisoformat(str(raw))
                return max(0.0, (dt.datetime.now().astimezone() - created).total_seconds())
            except ValueError:
                pass
        try:
            return max(0.0, time.time() - self.path.stat().st_mtime)
        except OSError:
            return 0.0

    def _stale(self, info: dict, age: float) -> bool:
        if not info:
            return age > LOCK_STALE_UNREADABLE
        pid = info.get("pid")
        if not isinstance(pid, int):
            return age > LOCK_STALE_UNREADABLE
        if _pid_alive(pid):
            return False                           # 活着就绝不抢锁
        return age > LOCK_STALE_AFTER_DEAD_PID

    def _unlink_if_unchanged(self, info: dict, before: os.stat_result) -> bool:
        """清陈旧锁前再核对一次文件状态/内容，降低与其它进程的竞争窗口。"""
        try:
            after = self.path.stat()
        except OSError:
            return False
        if (after.st_mtime_ns, after.st_size) != (before.st_mtime_ns, before.st_size):
            return False
        if info:
            try:
                current = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if current.get("token") != info.get("token"):
                return False
        try:
            self.path.unlink()
            return True
        except OSError:
            return False


def lock_info(session_id: str) -> dict | None:
    path = lock_path(session_id)
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = info.get("pid")
    if isinstance(pid, int):
        info["pid_alive"] = _pid_alive(pid)
    return info


def _kill_tree(proc: subprocess.Popen) -> None:
    """超时/取消时终止整个子进程树，避免留下报复活的孙进程。"""
    if os.name == "nt":
        try:
            done = subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                  capture_output=True, timeout=20)
            if done.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        proc.kill()
    else:
        try:
            os.killpg(os.getpgid(proc.pid), 9)
        except OSError:
            proc.kill()


# ---------------------------------------------------------------- Claude CLI

def _env_bin() -> Path | None:
    for key in ("PERSISTENT_CLAUDE_BIN", "CLAUDE_CODE_BIN", "CLAUDE_CODE_EXE"):
        raw = os.environ.get(key, "").strip().strip('"')
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            return candidate
        found = shutil.which(raw)
        if found:
            return Path(found)
        raise WrapperError(f"{key} 指向的 Claude Code 不存在：{raw}；"
                           "请改成 claude.exe 的完整路径，或从 PATH 安装",
                           code="claude_bin_missing")
    return None


def _profile_bins() -> list[Path]:
    base = Path.home() / ".dsh" / "profiles"
    if not base.is_dir():
        return []
    found = list(base.glob("*/node_modules/@anthropic-ai/claude-agent-sdk-*/claude.exe"))
    return sorted((p for p in found if p.is_file()),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def _path_bin() -> Path | None:
    for name in ("claude", "claude.exe", "claude.cmd"):
        found = shutil.which(name)
        if not found:
            continue
        path = Path(found)
        if path.suffix.lower() == ".ps1":          # PowerShell 脚本不能直接 CreateProcess
            for alt in ("claude.cmd", "claude.exe"):
                sibling = path.with_name(alt)
                if sibling.is_file():
                    return sibling
            continue
        return path
    return None


def find_claude_bin() -> Path:
    """环境变量 → ~/.dsh/profiles/*/…/claude.exe → PATH；不写死用户名/盘符。"""
    candidate = _env_bin()
    if candidate is not None:
        return candidate
    for path in _profile_bins():
        return path
    candidate = _path_bin()
    if candidate is not None:
        return candidate
    raise WrapperError(
        "找不到 Claude Code CLI：请设置 CLAUDE_CODE_BIN 指向 claude.exe，"
        "或确认 ~/.dsh/profiles/*/node_modules/@anthropic-ai/claude-agent-sdk-*/claude.exe 存在",
        code="claude_bin_missing")


# ---------------------------------------------------------------- 输入

def _read_prompt_file(path: Path) -> str:
    if not path.is_file():
        raise WrapperError(f"prompt 文件不存在：{path}", code="prompt_file_missing")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise WrapperError(f"读不了 prompt 文件：{path}（{exc}）", code="prompt_file_error")
    if size > MAX_PROMPT_FILE_BYTES:
        raise WrapperError(f"prompt 文件超过 {MAX_PROMPT_FILE_BYTES // 1024 // 1024}MB 上限：{path}",
                           code="prompt_too_large")
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):       # Windows 中文文本常见两种编码
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise WrapperError(f"prompt 文件不是 UTF-8 或 GB18030 文本：{path}", code="prompt_encoding")


def read_prompt(args) -> str:
    if args.prompt is not None and args.prompt_file is not None:
        raise WrapperError("--prompt 与 --prompt-file 只能给一个", code="bad_args")
    if args.prompt is not None:
        text = args.prompt
    elif args.prompt_file is not None:
        text = _read_prompt_file(Path(args.prompt_file).expanduser())
    elif not sys.stdin.isatty():
        text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    else:
        raise WrapperError("缺少任务内容：用 --prompt、--prompt-file，或从 stdin 传入",
                           code="prompt_missing")
    if not text.strip():
        raise WrapperError("任务内容为空；请写清楚要 Claude 做什么", code="prompt_empty")
    return text


# ---------------------------------------------------------------- 执行 / 解析

def build_command(claude_bin: Path, mode: str, session_id: str, permission_mode: str) -> list[str]:
    command = [str(claude_bin), "-p", "--output-format", "stream-json", "--verbose",
               "--permission-mode", permission_mode]
    if mode == "new":
        command += ["--session-id", session_id]
    elif mode == "resume":
        command += ["--resume", session_id]
    else:
        raise WrapperError(f"未知运行模式：{mode}", code="bad_args")
    return command


def parse_result(stdout: str) -> tuple[dict | None, str | None]:
    """从可能混入日志的 stdout 里找 result 事件。返回 (对象, 解析失败原因)。"""
    text = (stdout or "").strip()
    if not text:
        return None, "Claude 没有输出任何内容"
    candidates = [text]
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            candidates.append(line)
    if "{" in text and "}" in text:
        candidates.append(text[text.find("{"): text.rfind("}") + 1])
    fallback = None
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "result":
            return obj, None                       # 只认真正的最终结果事件
        if "result" in obj and "session_id" in obj:
            fallback = obj
    if fallback is not None:
        return fallback, None
    return None, "无法从 Claude 输出中解析 JSON（原始输出已写日志，见 raw_output）"


# ---------------------------------------------------------------- 流式监控

WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "str_replace_editor"}
REPEAT_THRESHOLD = 3
REPEAT_WINDOW = 20                                  # 只在最近 N 次工具调用内判断重复
RECENT_TOOLS_LIMIT = 8


def _short_text(text, limit: int = 120) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    return value if len(value) <= limit else value[: max(0, limit - 1)] + "…"


def _summarize_text(text, limit: int = 300) -> str:
    return _short_text(text, limit)


def normalize_project_path(raw) -> str:
    text = str(raw or "").strip().strip('"')
    if not text:
        return ""
    path = Path(text)
    if path.is_absolute():
        try:
            return path.resolve().relative_to(ROOT).as_posix()
        except (ValueError, OSError):
            return path.as_posix()
    return path.as_posix().lstrip("./")


def _in_scope(path: str, scopes) -> bool:
    target = str(path).replace("\\", "/").strip("/").lower()
    for scope in scopes:
        allowed = str(scope).replace("\\", "/").strip("/").lower()
        if allowed and (target == allowed or target.startswith(allowed + "/")):
            return True
    return False


def tool_target(name: str, tool_input) -> str:
    """工具调用的一句话目标：命令 / 搜索条件 / 文件路径等（同类工具目标要能区分）。"""
    data = tool_input if isinstance(tool_input, dict) else {}
    if data.get("command"):
        return _short_text(data["command"])
    if name in ("Grep", "Glob") and data.get("pattern"):
        pattern = _short_text(data["pattern"], 80)
        path = data.get("path")
        return _short_text(f"{pattern} @ {path}") if path else pattern
    for key in ("file_path", "notebook_path", "path"):
        if data.get(key):
            return _short_text(normalize_project_path(data[key]))
    for key in ("pattern", "url", "query", "description", "prompt", "subagent_type"):
        if data.get(key):
            return _short_text(data[key])
    for value in data.values():
        if isinstance(value, str) and value.strip():
            return _short_text(value)
    return ""


def _tool_result_text(block) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return str(content or "")


class StreamState:
    """公开流事件的精简状态：只记文本/工具元数据，不存推理或完整输出。"""

    def __init__(self, session_id: str, mode: str, check_interval: float,
                 stall_after: float, scope_paths):
        self.lock = threading.Lock()
        self.session_id = session_id
        self.mode = mode
        self.check_interval = check_interval
        self.stall_after = stall_after
        self.scope_paths = list(scope_paths or [])
        self.started_monotonic = time.monotonic()
        self.started_at = now_iso()
        self.last_event_monotonic = self.started_monotonic
        self.last_event_type = None
        self.assistant_summary = None
        self.recent_tools = collections.deque(maxlen=RECENT_TOOLS_LIMIT)
        self.tool_by_id: dict[str, dict] = {}
        self.repeat_window = collections.deque(maxlen=REPEAT_WINDOW)
        self.files_written: set[str] = set()
        self.out_of_scope_files: set[str] = set()
        self.tool_call_count = 0
        self.permission_denials = 0
        self.last_error = None
        self.result_event = None
        self.event_count = 0
        self.invalid_lines = 0
        self.stderr_tail = ""

    # ---- 事件
    def on_line(self, line: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            with self.lock:
                self.invalid_lines += 1
            return
        if not isinstance(event, dict):
            return
        with self.lock:
            self.event_count += 1
            self.last_event_monotonic = time.monotonic()
            self.last_event_type = str(event.get("type") or "")
            kind = event.get("type")
            if kind == "assistant":
                self._on_assistant(event)
            elif kind == "user":
                self._on_user(event)
            elif kind == "result":
                self._on_result(event)

    def _on_assistant(self, event: dict) -> None:
        message = event.get("message") or {}
        content = message.get("content")
        blocks = content if isinstance(content, list) else [
            {"type": "text", "text": str(content or "")}]
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = _summarize_text(block.get("text"))
                if text:
                    self.assistant_summary = text          # 只取公开文本，不碰 thinking
            elif block.get("type") == "tool_use":
                self._on_tool_use(block)

    def _on_tool_use(self, block: dict) -> None:
        name = str(block.get("name") or "")
        data = block.get("input") if isinstance(block.get("input"), dict) else {}
        target = tool_target(name, data)
        entry = {"tool": name, "target": target, "status": "running", "at": now_iso()}
        self.recent_tools.append(entry)
        tool_id = str(block.get("id") or "")
        if tool_id:
            self.tool_by_id[tool_id] = entry
        self.tool_call_count += 1
        self.repeat_window.append((name, target))       # 窗口内同工具+同目标才可能算重复
        if name in WRITE_TOOLS:
            path = normalize_project_path(data.get("file_path") or data.get("notebook_path")
                                          or data.get("path"))
            if path:
                self.files_written.add(path)
                if self.scope_paths and not _in_scope(path, self.scope_paths):
                    self.out_of_scope_files.add(path)

    def _on_user(self, event: dict) -> None:
        message = event.get("message") or {}
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            entry = self.tool_by_id.pop(str(block.get("tool_use_id") or ""), None)
            if entry is None:
                continue
            entry["status"] = "error" if block.get("is_error") else "ok"
            entry["at"] = now_iso()
            if block.get("is_error"):
                self.last_error = f"{entry['tool']}: {_short_text(_tool_result_text(block), 200)}"

    def _on_result(self, event: dict) -> None:
        self.result_event = event
        self.permission_denials = len(event.get("permission_denials") or [])
        if event.get("is_error"):
            self.last_error = _short_text(
                event.get("result") or event.get("subtype") or "is_error", 240)

    def add_stderr(self, text: str) -> None:
        with self.lock:
            self.stderr_tail = (self.stderr_tail + text)[-4000:]

    def tool_calls(self) -> int:
        with self.lock:
            return self.tool_call_count

    # ---- 快照
    def snapshot(self, final_state: str | None = None, final_error: str | None = None,
                 budget_exceeded: str | None = None) -> dict:
        with self.lock:
            now = time.monotonic()
            age = max(0.0, now - self.last_event_monotonic)
            state = final_state or ("stalled" if age >= self.stall_after else "running")
            repeated = []
            window_counts = collections.Counter(
                (tool.lower(), target.strip().lower())
                for tool, target in self.repeat_window)
            seen_repeats = set()
            for tool, target in self.repeat_window:
                key = (tool.lower(), target.strip().lower())
                if window_counts[key] >= REPEAT_THRESHOLD and key not in seen_repeats:
                    seen_repeats.add(key)
                    repeated.append({"tool": tool, "target": target,
                                     "count": window_counts[key]})
            flags = []
            if state == "stalled":
                flags.append("stalled")
            if repeated:
                flags.append("repeated")
            if self.out_of_scope_files:
                flags.append("out_of_scope")
            if state == "timeout":
                flags.append("timeout")
            if state == "failed" or (self.result_event and self.result_event.get("is_error")):
                flags.append("error")
            if self.permission_denials:
                flags.append("permission_denied")
            if budget_exceeded:
                flags.extend(["budget_exceeded", budget_exceeded])
            return {
                "session_id": self.session_id,
                "mode": self.mode,
                "started_at": self.started_at,
                "updated_at": now_iso(),
                "elapsed_seconds": round(now - self.started_monotonic, 3),
                "state": state,
                "last_event_age_seconds": round(age, 3),
                "last_event_type": self.last_event_type,
                "assistant_summary": self.assistant_summary,
                "recent_tool_calls": [dict(item) for item in self.recent_tools],
                "repeated_calls": repeated,
                "files_touched": sorted(self.files_written),
                "out_of_scope_files": sorted(self.out_of_scope_files),
                "tool_call_count": self.tool_call_count,
                "permission_denials": self.permission_denials,
                "last_error": final_error or self.last_error,
                "budget_exceeded": budget_exceeded,
                "flags": flags,
                "event_count": self.event_count,
                "invalid_lines": self.invalid_lines,
                "check_interval_seconds": self.check_interval,
                "stall_after_seconds": self.stall_after,
                "scope_paths": self.scope_paths,
            }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def progress_paths(session_id: str) -> tuple[Path, Path]:
    return PROGRESS_DIR / f"{session_id}.json", PROGRESS_DIR / f"{session_id}.md"


def _progress_markdown(snapshot: dict) -> str:
    tools = snapshot.get("recent_tool_calls") or []
    lines = [
        f"# Claude 会话进度 {snapshot['session_id']}",
        "",
        f"- 状态：{snapshot['state']} · 已运行 {snapshot['elapsed_seconds']}s · "
        f"最后事件 {snapshot['last_event_age_seconds']}s 前"
        f"（{snapshot.get('last_event_type') or '无'}）",
        f"- 工具调用：{snapshot['tool_call_count']} · 权限拒绝：{snapshot['permission_denials']}"
        f" · 事件：{snapshot['event_count']}",
        f"- 标记：{', '.join(snapshot['flags']) or '无'}",
    ]
    if snapshot.get("assistant_summary"):
        lines.append(f"- 最近助手文本：{snapshot['assistant_summary']}")
    if tools:
        lines.append("- 最近工具：")
        for item in tools[-5:]:
            lines.append(f"  - {item.get('tool')} · {item.get('target') or '（无目标）'} · "
                         f"{item.get('status')} · {item.get('at')}")
    if snapshot.get("files_touched"):
        lines.append(f"- 写入文件：{', '.join(snapshot['files_touched'])}")
    if snapshot.get("out_of_scope_files"):
        lines.append(f"- 越界文件：{', '.join(snapshot['out_of_scope_files'])}")
    if snapshot.get("last_error"):
        lines.append(f"- 最后错误：{snapshot['last_error']}")
    return "\n".join(lines) + "\n"


def write_progress(state: StreamState, final_state: str | None = None,
                   final_error: str | None = None,
                   budget_exceeded: str | None = None) -> dict:
    """原子写 progress JSON + MD，返回快照；写失败不中断任务，只记在快照里。"""
    snapshot = state.snapshot(final_state, final_error, budget_exceeded)
    json_path, md_path = progress_paths(state.session_id)
    try:
        _atomic_write_text(json_path, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
        _atomic_write_text(md_path, _progress_markdown(snapshot))
    except OSError as exc:
        snapshot["progress_write_error"] = f"{type(exc).__name__}: {exc}"
    return snapshot


def _read_stream(proc, state: StreamState, handle) -> None:
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line.strip():
                continue
            handle.write(line + "\n")
            handle.flush()
            state.on_line(line)
    finally:
        try:
            handle.flush()
        except OSError:
            pass


def _read_stderr(proc, state: StreamState, handle) -> None:
    try:
        for raw in proc.stderr:
            text = raw.decode("utf-8", errors="replace")
            handle.write(text)
            handle.flush()
            state.add_stderr(text)
    finally:
        try:
            handle.flush()
        except OSError:
            pass


def _run_process(command: list[str], prompt: str, timeout: float, state: StreamState,
                 raw_path: Path, stderr_path: Path, check_interval: float,
                 max_tool_calls: int | None = None,
                 deadline_seconds: float | None = None) -> tuple[int, bool, str | None]:
    """逐行读流式输出，按时写 progress；超时杀子进程树。返回 (exit_code, timed_out)。"""
    popen_kwargs: dict = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_handle = open(raw_path, "w", encoding="utf-8", newline="\n")
    stderr_handle = open(stderr_path, "w", encoding="utf-8", newline="\n")
    try:
        try:
            proc = subprocess.Popen(command, cwd=str(ROOT), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   **popen_kwargs)
        except OSError as exc:
            raise WrapperError(
                f"无法启动 Claude Code（{exc}）；请检查 CLAUDE_CODE_BIN 指向的可执行文件",
                code="claude_start_failed") from exc
        reader = threading.Thread(target=_read_stream, args=(proc, state, raw_handle),
                                  daemon=True)
        err_reader = threading.Thread(target=_read_stderr, args=(proc, state, stderr_handle),
                                      daemon=True)
        reader.start()
        err_reader.start()
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.close()
        except (OSError, ValueError):                 # Claude 先退出时写管道会失败
            pass

        deadline = time.monotonic() + timeout
        wall_deadline = (time.monotonic() + deadline_seconds) if deadline_seconds else None
        next_check = time.monotonic() + check_interval
        timed_out = False
        budget_exceeded = None
        try:
            while proc.poll() is None:
                now = time.monotonic()
                if max_tool_calls is not None and state.tool_calls() >= max_tool_calls:
                    budget_exceeded = "tool_calls"
                    _kill_tree(proc)
                    break
                if wall_deadline is not None and now >= wall_deadline:
                    budget_exceeded = "time"
                    _kill_tree(proc)
                    break
                if now >= deadline:
                    timed_out = True
                    _kill_tree(proc)
                    break
                if now >= next_check:
                    write_progress(state)             # 没有新事件也按时写（stalled 由快照判断）
                    next_check = now + check_interval
                time.sleep(0.1)
        except KeyboardInterrupt:                      # 取消：先清子进程树再退出
            _kill_tree(proc)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
            reader.join(timeout=10)
            err_reader.join(timeout=10)
            raise
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        reader.join(timeout=20)
        if reader.is_alive():
            try:
                proc.stdout.close()
            except OSError:
                pass
            reader.join(timeout=5)
        err_reader.join(timeout=20)
        if err_reader.is_alive():
            try:
                proc.stderr.close()
            except OSError:
                pass
            err_reader.join(timeout=5)
        return (proc.returncode if proc.returncode is not None else -1,
                timed_out, budget_exceeded)
    finally:
        raw_handle.close()
        stderr_handle.close()


def write_logs(log_path: Path, raw_path: Path, stderr_path: Path,
               session_id: str, mode: str, prompt: str, command: list[str],
               exit_code: int, timed_out: bool, duration: float,
               parsed: dict | None, result_text: str | None, error: str | None,
               snapshot: dict) -> tuple[str, str, str]:
    """写结构化日志（不复制全量流）；原始 JSONL / stderr 已由运行线程落盘。"""
    progress = rel(progress_paths(session_id)[0])
    record = {
        "session_id": session_id,
        "mode": mode,
        "at": now_iso(),
        "cwd": str(ROOT),
        "command": [Path(command[0]).name, *command[1:]],
        "prompt": prompt,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_seconds": duration,
        "is_error": bool(parsed.get("is_error")) if parsed else True,
        "subtype": parsed.get("subtype") if parsed else None,
        "result": result_text,
        "error": error,
        "num_turns": parsed.get("num_turns") if parsed else None,
        "permission_denials": parsed.get("permission_denials") if parsed else None,
        "progress": progress,
        "raw_stream": rel(raw_path),
        "stderr_output": rel(stderr_path),
        "events": snapshot.get("event_count"),
        "tool_call_count": snapshot.get("tool_call_count"),
        "assistant_summary": snapshot.get("assistant_summary"),
        "recent_tool_calls": snapshot.get("recent_tool_calls"),
        "repeated_calls": snapshot.get("repeated_calls"),
        "files_touched": snapshot.get("files_touched"),
        "out_of_scope_files": snapshot.get("out_of_scope_files"),
        "flags": snapshot.get("flags"),
    }
    log_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rel(log_path), rel(raw_path), rel(stderr_path)


def run_session(mode: str, session_id: str, prompt: str, timeout: float,
                permission_mode: str, title: str | None = None,
                check_interval: float = 300.0, stall_after: float = 300.0,
                scope_paths=(), max_tool_calls: int | None = None,
                deadline_seconds: float | None = None) -> dict:
    """执行一轮 Claude（调用方必须已持有 SessionLock）。返回并保存结果。"""
    started = time.monotonic()
    claude_bin = find_claude_bin()
    command = build_command(claude_bin, mode, session_id, permission_mode)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    base = f"{session_id}-{stamp}-{mode}"
    log_path = LOG_DIR / f"{base}.json"
    raw_path = LOG_DIR / f"{base}.raw.jsonl"
    stderr_path = LOG_DIR / f"{base}.stderr.txt"

    state = StreamState(session_id, mode, check_interval, stall_after, scope_paths)
    write_progress(state)                              # 一开始就有一份 running 摘要
    try:
        exit_code, timed_out, budget_exceeded = _run_process(
            command, prompt, timeout, state, raw_path, stderr_path, check_interval,
            max_tool_calls=max_tool_calls, deadline_seconds=deadline_seconds)
    except WrapperError as exc:
        write_progress(state, "failed", exc.message)
        raise
    except KeyboardInterrupt:
        write_progress(state, "failed", "已取消")
        raise
    duration = _duration(started)

    parsed = state.result_event
    parse_error = None
    if parsed is None:                                 # 没读到 result 事件时再从原始流兜底
        try:
            raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_text = ""
        parsed, parse_error = parse_result(raw_text)
    actual_id = str(parsed.get("session_id") or "") if parsed else ""
    if actual_id:
        try:
            actual_id = normalize_session_id(actual_id)
        except WrapperError:
            actual_id = str(parsed.get("session_id"))
    is_error = bool(parsed.get("is_error")) if parsed else True
    subtype = str(parsed.get("subtype") or "") if parsed else ""
    result_text = parsed.get("result") if parsed else None

    problems: list[str] = []
    warnings: list[str] = []
    if timed_out:
        problems.append(f"执行超时（超过 {timeout:g} 秒），已终止 Claude 进程树")
    if budget_exceeded == "tool_calls":
        problems.append(f"达到工具调用上限（{max_tool_calls} 次），已终止 Claude 进程树")
    elif budget_exceeded == "time":
        problems.append(f"达到墙钟上限（{deadline_seconds:g} 秒），已终止 Claude 进程树")
    if exit_code != 0:
        problems.append(f"Claude 退出码 {exit_code}")
    if parse_error and not timed_out and not budget_exceeded:
        problems.append(parse_error)
    if parsed is not None and is_error:
        problems.append("Claude 返回 is_error=true")
    if subtype and subtype != "success":
        problems.append(f"Claude 结果类型为 {subtype}")
    if actual_id and actual_id != session_id:
        problems.append(f"会话 id 不一致：期望 {session_id}，Claude 返回 {actual_id}")
    elif not actual_id and parsed:
        warnings.append("Claude 输出没有 session_id，已按请求的 id 记录")
    if state.stderr_tail.strip() and not problems:
        warnings.append("Claude 有 stderr 输出（不影响成功判定，详见日志）")
    ok = not problems
    error = "；".join(problems) if problems else None

    final_state = "timeout" if timed_out else ("finished" if ok else "failed")
    snapshot = write_progress(state, final_state, error, budget_exceeded)
    if snapshot.get("progress_write_error"):
        warnings.append(f"进度摘要写入失败：{snapshot['progress_write_error']}")
    log_rel, raw_rel, stderr_rel = write_logs(
        log_path, raw_path, stderr_path, session_id, mode, prompt, command,
        exit_code, timed_out, duration, parsed, result_text, error, snapshot)

    progress_rel = rel(progress_paths(session_id)[0])
    meta = load_meta(session_id)
    meta["updated_at"] = now_iso()
    meta["turns"] = int(meta.get("turns") or 0) + 1
    meta["last_exit_code"] = exit_code
    meta["last_ok"] = ok
    meta["last_duration_seconds"] = duration
    meta["last_log"] = log_rel
    meta["last_progress"] = progress_rel
    meta["last_raw_output"] = raw_rel
    if title:
        meta["title"] = title
    history = list(meta.get("history") or [])
    history.append({
        "at": meta["updated_at"], "mode": mode, "ok": ok, "exit_code": exit_code,
        "timed_out": timed_out, "duration_seconds": duration, "log": log_rel,
        "progress": progress_rel,
    })
    meta["history"] = history[-HISTORY_LIMIT:]
    save_meta(meta)

    return {
        "ok": ok,
        "session_id": session_id,
        "claude_session_id": actual_id or None,
        "mode": mode,
        "exit_code": exit_code,
        "result": result_text,
        "is_error": is_error,
        "duration_seconds": duration,
        "error": error,
        "warnings": warnings,
        "subtype": subtype or None,
        "num_turns": parsed.get("num_turns") if parsed else None,
        "permission_denials": parsed.get("permission_denials") if parsed else None,
        "log": log_rel,
        "raw_output": raw_rel,
        "stderr_output": stderr_rel,
        "progress_path": progress_rel,
        "progress_md_path": rel(progress_paths(session_id)[1]),
        "events_count": snapshot.get("event_count"),
        "tool_call_count": snapshot.get("tool_call_count"),
        "budget_exceeded": budget_exceeded,
        "last_assistant_text": snapshot.get("assistant_summary"),
        "flags": snapshot.get("flags"),
    }


# ---------------------------------------------------------------- 子命令

def _check_permission_mode(value: str) -> str:
    if value != "dontAsk":
        raise WrapperError("只允许 --permission-mode dontAsk（默认）；"
                           "不接受 bypassPermissions 或跳过权限检查",
                           code="permission_mode_forbidden")
    return value


def _check_positive(value: float, name: str) -> float:
    if value is None or value <= 0:
        raise WrapperError(f"{name} 必须是大于 0 的秒数", code="bad_args")
    return float(value)


def _check_max_tool_calls(value: int | None) -> int | None:
    if value is None:
        return None
    if value <= 0:
        raise WrapperError("--max-tool-calls 必须是大于 0 的整数", code="bad_args")
    return int(value)


def _check_deadline(value: float | None) -> float | None:
    return None if value is None else _check_positive(value, "--deadline-seconds")


def _scope_paths(values) -> list[str]:
    out = []
    for value in values or []:
        for part in str(value).split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def cmd_new(args) -> dict:
    session_id = normalize_session_id(args.session_id or str(uuid.uuid4()))
    permission_mode = _check_permission_mode(args.permission_mode)
    timeout = _check_positive(args.timeout, "--timeout")
    check_interval = _check_positive(args.check_interval, "--check-interval")
    stall_after = _check_positive(args.stall_after, "--stall-after")
    max_tool_calls = _check_max_tool_calls(args.max_tool_calls)
    deadline_seconds = _check_deadline(args.deadline_seconds)
    scope_paths = _scope_paths(args.scope_paths)
    prompt = read_prompt(args)
    with SessionLock(session_id):
        if metadata_path(session_id).exists():
            raise WrapperError(f"会话已存在：{session_id}；请用 resume，或换一个 --session-id",
                               code="session_exists", session_id=session_id)
        meta = {
            "session_id": session_id,
            "cwd": str(ROOT),
            "title": (args.title or "").strip() or None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "turns": 0,
            "last_exit_code": None,
            "last_ok": None,
            "last_duration_seconds": None,
            "last_log": None,
            "history": [],
        }
        save_meta(meta)
        try:
            return run_session("new", session_id, prompt, timeout, permission_mode, args.title,
                               check_interval=check_interval, stall_after=stall_after,
                               scope_paths=scope_paths, max_tool_calls=max_tool_calls,
                               deadline_seconds=deadline_seconds)
        except WrapperError as exc:
            if not exc.session_id:
                exc.session_id = session_id
            raise


def cmd_resume(args) -> dict:
    session_id = normalize_session_id(args.session_id)
    permission_mode = _check_permission_mode(args.permission_mode)
    timeout = _check_positive(args.timeout, "--timeout")
    check_interval = _check_positive(args.check_interval, "--check-interval")
    stall_after = _check_positive(args.stall_after, "--stall-after")
    max_tool_calls = _check_max_tool_calls(args.max_tool_calls)
    deadline_seconds = _check_deadline(args.deadline_seconds)
    scope_paths = _scope_paths(args.scope_paths)
    prompt = read_prompt(args)
    load_meta(session_id)                          # 先给「不存在」的明确错误，不新建替代
    with SessionLock(session_id):
        load_meta(session_id)                      # 拿到锁后再确认一次
        try:
            return run_session("resume", session_id, prompt, timeout, permission_mode, args.title,
                               check_interval=check_interval, stall_after=stall_after,
                               scope_paths=scope_paths, max_tool_calls=max_tool_calls,
                               deadline_seconds=deadline_seconds)
        except WrapperError as exc:
            if not exc.session_id:
                exc.session_id = session_id
            raise


def cmd_list(args) -> dict:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for path in SESSION_DIR.glob("*.json"):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            items.append({"session_id": path.stem, "error": "元数据损坏"})
            continue
        info = lock_info(str(meta.get("session_id") or path.stem))
        items.append({
            "session_id": meta.get("session_id"),
            "title": meta.get("title"),
            "cwd": meta.get("cwd"),
            "turns": meta.get("turns", 0),
            "created_at": meta.get("created_at"),
            "updated_at": meta.get("updated_at"),
            "last_ok": meta.get("last_ok"),
            "last_exit_code": meta.get("last_exit_code"),
            "locked": bool(info and info.get("pid_alive")),
        })
    items.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    limit = max(1, int(args.limit))
    return {"ok": True, "count": len(items), "items": items[:limit]}


def cmd_show(args) -> dict:
    session_id = normalize_session_id(args.session_id)
    meta = load_meta(session_id)
    return {"ok": True, "session": meta, "lock": lock_info(session_id),
            "metadata_path": rel(metadata_path(session_id))}


def cmd_status(args) -> dict:
    session_id = normalize_session_id(args.session_id)
    meta = load_meta(session_id)
    info = lock_info(session_id)
    return {
        "ok": True,
        "session_id": session_id,
        "locked": bool(info and info.get("pid_alive")),
        "lock": info,
        "turns": meta.get("turns", 0),
        "last_ok": meta.get("last_ok"),
        "last_exit_code": meta.get("last_exit_code"),
        "updated_at": meta.get("updated_at"),
        "last_log": meta.get("last_log"),
    }


# ---------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude_session.py",
        description="Claude Code 原生持久会话薄封装（new/resume/list/show/status）")
    sub = parser.add_subparsers(dest="command", required=True)

    def run_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--prompt", help="任务文本（长中文/多行建议用 --prompt-file 或 stdin）")
        p.add_argument("--prompt-file", help="从 UTF-8/GB18030 文件读取任务")
        p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                       help=f"超时秒数（默认 {DEFAULT_TIMEOUT:g}）")
        p.add_argument("--check-interval", type=float, default=300.0,
                       help="运行中写 progress 摘要的间隔秒数（默认 300；测试可用 0.5）")
        p.add_argument("--stall-after", type=float, default=300.0,
                       help="多久没有新事件标记 stalled（默认 300 秒）")
        p.add_argument("--max-tool-calls", type=int, default=None,
                       help="工具调用达到该数就终止 Claude 进程树（budget_exceeded=tool_calls）")
        p.add_argument("--deadline-seconds", type=float, default=None,
                       help="墙钟硬上限：到点无论有无输出都终止（budget_exceeded=time）")
        p.add_argument("--scope-paths", "--allow-write", action="append", default=[],
                       metavar="PATH",
                       help="允许写入的项目相对路径/前缀，可重复或逗号分隔；用于 out_of_scope 体检")
        p.add_argument("--permission-mode", default="dontAsk",
                       help="只允许 dontAsk（默认）")
        p.add_argument("--title", help="会话标题（可选）")

    p_new = sub.add_parser("new", help="新建会话并执行首个任务")
    p_new.add_argument("--session-id", help="指定 UUID（默认随机生成）")
    run_args(p_new)
    p_new.set_defaults(func=cmd_new)

    p_resume = sub.add_parser("resume", help="恢复同一会话并执行新任务")
    p_resume.add_argument("session_id")
    run_args(p_resume)
    p_resume.set_defaults(func=cmd_resume)

    p_list = sub.add_parser("list", help="列出本机封装过的会话")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="查看会话元数据与锁状态")
    p_show.add_argument("session_id")
    p_show.set_defaults(func=cmd_show)

    p_status = sub.add_parser("status", help="查看会话是否在运行/最近结果")
    p_status.add_argument("session_id")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:                       # argparse 的 --help / 参数错误
        if exc.code == 0:
            return 0
        emit({"ok": False, "session_id": None, "exit_code": EXIT_CANNOT_START,
              "result": None, "is_error": True, "duration_seconds": 0,
              "error": "参数不正确；详见 stderr 的用法说明或 --help"})
        return EXIT_CANNOT_START
    try:
        payload = args.func(args)
    except WrapperError as exc:
        emit({"ok": False, "session_id": exc.session_id, "exit_code": exc.exit_code,
              "result": None, "is_error": True, "duration_seconds": 0,
              "error": exc.message, "code": exc.code})
        return exc.exit_code
    except KeyboardInterrupt:
        emit({"ok": False, "session_id": None, "exit_code": 130, "result": None,
              "is_error": True, "duration_seconds": 0, "error": "已取消"})
        return 130
    except Exception as exc:                       # 兜底：任何异常也要给 JSON，不裸崩
        import traceback

        traceback.print_exc(file=sys.stderr)
        emit({"ok": False, "session_id": None, "exit_code": EXIT_RUN_FAILED,
              "result": None, "is_error": True, "duration_seconds": 0,
              "error": f"内部错误：{type(exc).__name__}: {exc}"})
        return EXIT_RUN_FAILED
    emit(payload)
    return EXIT_OK if payload.get("ok") else EXIT_RUN_FAILED


if __name__ == "__main__":
    sys.exit(main())
