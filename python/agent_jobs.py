#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dsh-persistent-agents 的持久会话作业管理脚本（Python 3 标准库）。

DSH 插件的 lib/index.js 通过本脚本调用随包的 Claude/Codex 会话封装：

    start   --provider claude|codex --project-root DIR --prompt-file F [选项]
    resume  --provider ... --session-id ID --prompt-file F [选项]
    status  --project-root DIR --job-id JOB
    result  --project-root DIR --job-id JOB
    list    --project-root DIR [--provider ...] [--limit N]
    stop    --project-root DIR --job-id JOB

start/resume 在后台（独立进程组/会话）启动封装脚本，立即返回 job_id 与 running 状态；
status/result/list 读取作业状态，进程已退出时解析封装脚本的最终 JSON 并落盘。
封装的会话数据仍在目标项目自己的 .team/claude_sessions / .team/codex_sessions。

作业目录：<project_root>/.team/persistent_agent_jobs/<job_id>/
    job.json  prompt.txt  stdout.txt  stderr.txt  meta.json  result.txt(可选)

安全边界：只启动随包的两个封装脚本（固定命令），不接受任意命令/可执行路径；
job_id 只允许字母数字与 . _ -，解析后必须仍在本项目作业目录内。

stdout 永远是一份 UTF-8 JSON：
    {"ok": bool, "status": "running|completed|failed|stopped|interrupted",
     "provider": ..., "job_id": ..., "session_id": ..., "pid": ...,
     "result": ..., "error": ..., "warnings": [...], "budget": {...}, ...}
退出码：0 成功；1 作业失败/无效参数；2 环境问题（找不到 python/CLI 等）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import shutil
import string
import subprocess
import sys
import time
import uuid
from pathlib import Path

PLUGIN_VERSION = "0.3.2"
PROVIDERS = ("claude", "codex")
JOB_DIR_NAME = ".team/persistent_agent_jobs"
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
ACTIVE_STATUSES = {"running"}
REFRESHABLE_STATUSES = {"running", "starting"}
FINAL_STATUSES = {"completed", "failed", "stopped", "interrupted"}
MAX_PROMPT_BYTES = 2 * 1024 * 1024
DEFAULT_RESULT_CAP = 200_000          # 结果全文另存 result.txt，超出即截断并注明
STDERR_TAIL_CHARS = 2000
STOP_WAIT_SECONDS = 15.0
DEFAULT_TIMEOUT_SECONDS = 1800.0      # 未指定时给所有 provider 一个总超时（30 分钟）
START_GRACE_SECONDS = 60.0            # starting 且没有 PID 时，超过它才判定为启动中断

EXIT_OK = 0
EXIT_JOB_FAILED = 1
EXIT_ENV = 2


class JobError(Exception):
    def __init__(self, message: str, *, code: str = "error", exit_code: int = EXIT_JOB_FAILED):
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code


# ---------------------------------------------------------------- 输出 / 时间

def emit(payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        print(text)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_iso(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _elapsed(start, end) -> float | None:
    a, b = _parse_iso(start), _parse_iso(end)
    if a is None:
        return None
    b = b or dt.datetime.now().astimezone()
    return round(max(0.0, (b - a).total_seconds()), 3)


# ---------------------------------------------------------------- 路径

def resolve_project_root(raw, *, must_exist: bool = True) -> Path:
    if raw is None or not str(raw).strip():
        raise JobError("缺少 project_root", code="bad_project_root")
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        raise JobError(f"project_root 必须是绝对路径：{raw}", code="bad_project_root")
    try:
        path = path.resolve()
    except OSError as exc:
        raise JobError(f"project_root 解析失败：{raw}（{exc}）", code="bad_project_root")
    if must_exist and not path.is_dir():
        raise JobError(f"project_root 不存在或不是目录：{path}", code="bad_project_root")
    return path


def jobs_root(project_root: Path) -> Path:
    return project_root / ".team" / "persistent_agent_jobs"


def rel_to(project_root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(project_root.resolve()).as_posix()
    except (ValueError, OSError):
        return str(path)


def validate_job_id(raw) -> str:
    text = str(raw or "").strip()
    if not JOB_ID_RE.match(text) or ".." in text:
        raise JobError(f"非法 job_id：{raw!r}", code="bad_job_id")
    return text


def job_dir(project_root: Path, job_id: str) -> Path:
    """校验后的作业目录；解析后必须仍在 jobs_root 内（防目录穿越）。"""
    jid = validate_job_id(job_id)
    root = jobs_root(project_root).resolve()
    target = (root / jid).resolve()
    if target.parent != root:
        raise JobError(f"job_id 越出作业目录：{job_id}", code="bad_job_id")
    if not target.is_dir():
        raise JobError(f"作业不存在：{job_id}", code="job_not_found")
    return target


def new_job_id() -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = "".join(random.choice(string.hexdigits.lower()[:16]) for _ in range(6))
    return f"{stamp}-{suffix}"


# ---------------------------------------------------------------- 原子写 / 锁

def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_json(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


class JobLock:
    """原子文件锁：同一作业的读改写串行。

    获取：先把完整锁信息写进唯一临时文件，再用不覆盖的原子链接（hardlink）建成 job.lock，
    所以任何时刻别人看到的 job.lock 要么不存在、要么是完整 JSON，不会是半截。
    清理：持有者进程已死（或 PID 已复用）→ 立即回收；无法验证/损坏的锁要等足够年龄才回收；
    活着的持有者绝不抢占。释放只删除自己 token 的锁。
    并发等待有短暂退避重试，不会因为一次正常竞争就报 job_locked。
    """

    STALE_BROKEN_AFTER = 5.0        # 损坏/空/无法验证的锁：超过这个年龄才可回收
    WAIT_SECONDS = 2.0              # 正常的短操作竞争：最多退避等待这么久
    RETRY_DELAY = 0.05

    def __init__(self, directory: Path):
        self.path = directory / "job.lock"
        self.token = uuid.uuid4().hex
        self.acquired = False

    # -- 获取
    def __enter__(self) -> "JobLock":
        deadline = time.monotonic() + self.WAIT_SECONDS
        while True:
            if self._try_create():
                self.acquired = True
                return self
            if self._clear_stale():
                continue
            if time.monotonic() >= deadline:
                raise JobError("作业状态正被其它进程更新，请稍后重试", code="job_locked")
            time.sleep(self.RETRY_DELAY)

    def _lock_payload(self) -> dict:
        host = os.environ.get("COMPUTERNAME") or (os.uname().nodename if hasattr(os, "uname") else None)
        return {"pid": os.getpid(), "created_at": now_iso(), "token": self.token,
                "start_token": process_start_token(os.getpid()), "host": host}

    def _try_create(self) -> bool:
        tmp = self.path.with_name(f".{self.path.name}.{self.token}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._lock_payload(), ensure_ascii=False), encoding="utf-8")
            try:
                os.link(str(tmp), str(self.path))     # 不覆盖：已有锁时抛 FileExistsError
                return True
            except FileExistsError:
                return False
            except OSError:
                # 文件系统不支持 hardlink 时的退路：再次用 O_EXCL 建锁（半截窗口极小，损坏锁可回收）。
                try:
                    fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    return False
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(self._lock_payload(), handle, ensure_ascii=False)
                return True
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    # -- 清理
    def _read_info(self) -> tuple[dict | None, float]:
        """返回（解析出的锁信息或 None, 锁文件年龄秒数）。"""
        try:
            stat = self.path.stat()
        except OSError:
            return {}, 0.0
        age = max(0.0, time.time() - stat.st_mtime)
        try:
            info = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, age
        if not isinstance(info, dict) or not info.get("pid") or not info.get("token"):
            return None, age
        return info, age

    def _holder_state(self, info: dict) -> str:
        """alive / dead / unknown（无法验证时不杀）。"""
        pid = info.get("pid")
        if not pid_alive(pid):
            return "dead"
        token = info.get("start_token")
        if token:
            current = process_start_token(int(pid))
            if current:
                return "alive" if str(current) == str(token) else "dead"   # PID 被复用
        return "alive"        # 活着但无法进一步验证：保守视为持有者

    def _clear_stale(self) -> bool:
        info, age = self._read_info()
        if info is not None and info:
            state = self._holder_state(info)
            if state == "alive":
                return False
            if state == "dead":
                return self._unlink_if_same(info.get("token"))
            # unknown：只有够旧才回收
            if age < self.STALE_BROKEN_AFTER:
                return False
            return self._unlink_if_same(info.get("token"))
        # 损坏 / 空 / 半截 / 无法解析：按年龄阈值回收，绝不永久锁死。
        if age < self.STALE_BROKEN_AFTER:
            return False
        try:
            self.path.unlink()
            return True
        except OSError:
            return False

    def _unlink_if_same(self, token) -> bool:
        """只删除仍是这个 token 的锁，防止误删刚抢到锁的新持有者。"""
        try:
            current = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if str(current.get("token")) != str(token):
            return False
        try:
            self.path.unlink()
            return True
        except OSError:
            return False

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.acquired:
            self._unlink_if_same(self.token)
            self.acquired = False


# ---------------------------------------------------------------- 进程

def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    import ctypes

    kernel32 = ctypes.windll.kernel32
    open_process = kernel32.OpenProcess
    open_process.restype = ctypes.c_void_p
    open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    get_exit_code = kernel32.GetExitCodeProcess
    get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    handle = open_process(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return kernel32.GetLastError() == 5             # 5=拒绝访问（活着）；87=PID 不存在
    try:
        code = ctypes.c_ulong()
        if not get_exit_code(handle, ctypes.byref(code)):
            return True
        return code.value == 259                        # STILL_ACTIVE
    finally:
        close_handle(handle)


def _process_cmdline(pid: int) -> str:
    """尽力读取某 PID 的命令行（只用于确认是自家封装进程，绝不杀无关进程）。"""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        process_query_limited_information = 0x1000
        process_vm_read = 0x0010
        open_process = kernel32.OpenProcess
        open_process.restype = wintypes.HANDLE
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        nt_query_information_process = ntdll.NtQueryInformationProcess
        nt_query_information_process.restype = ctypes.c_long
        nt_query_information_process.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
            ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
        read_process_memory = kernel32.ReadProcessMemory
        read_process_memory.restype = wintypes.BOOL   # 不声明 restype 时返回地址会被截成 32 位
        read_process_memory.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        handle = open_process(
            process_query_limited_information | process_vm_read, False, pid)
        if not handle:
            return ""
        try:
            class ProcessBasicInformation(ctypes.Structure):
                _fields_ = [("Reserved1", ctypes.c_void_p),
                            ("PebBaseAddress", ctypes.c_void_p),
                            ("Reserved2", ctypes.c_void_p * 2),
                            ("UniqueProcessId", ctypes.c_void_p),
                            ("Reserved3", ctypes.c_void_p)]

            info = ProcessBasicInformation()
            needed = ctypes.c_ulong()
            nt_query_information_process(handle, 0, ctypes.byref(info),
                                         ctypes.sizeof(info), ctypes.byref(needed))
            if not info.PebBaseAddress:
                return ""
            pointer_size = ctypes.sizeof(ctypes.c_void_p)

            def read_mem(address, size):
                # 缓冲必须按指针对齐：x64 上地址会被截断成 32 位，导致读错位置。
                buf = (ctypes.c_char * size)()
                got = ctypes.c_size_t()
                if not read_process_memory(handle, ctypes.c_void_p(address), buf,
                                           size, ctypes.byref(got)) or got.value != size:
                    return None
                return bytes(buf)

            # 必须读到 0x20 之后的指针：x64 上 ProcessParameters 在 PEB+0x20。
            peb = read_mem(info.PebBaseAddress, 0x20 + pointer_size)
            if peb is None:
                return ""
            process_parameters = int.from_bytes(peb[0x20:0x20 + pointer_size], "little")
            # UNICODE_STRING CommandLine：x64 在 RTL_USER_PROCESS_PARAMETERS 的 0x70，
            # x86 在 0x40（x64 布局里 0x40 是 CurrentDirectory，误用会把路径当命令行）。
            offset = 0x70 if pointer_size == 8 else 0x40
            params = read_mem(process_parameters, offset + pointer_size * 8)
            if params is None:
                return ""
            cmdline = params[offset:offset + pointer_size * 8]
            length = int.from_bytes(cmdline[0:2], "little")
            buffer_ptr = int.from_bytes(cmdline[pointer_size:pointer_size * 2], "little")
            if not length or not buffer_ptr:
                return ""
            raw = read_mem(buffer_ptr, min(length, 32768))
            return raw.decode("utf-16-le", errors="replace") if raw else ""
        except (OSError, ValueError):
            return ""
        finally:
            close_handle(handle)
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        try:
            done = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                                  capture_output=True, text=True, timeout=10)
            return done.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()


def process_start_token(pid) -> str | None:
    """进程创建时间令牌（近似唯一）：用来区分 PID 复用。读不到返回 None，绝不猜。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.restype = wintypes.HANDLE
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        get_times = kernel32.GetProcessTimes
        get_times.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                              ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
                              ctypes.POINTER(wintypes.FILETIME)]
        handle = open_process(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not get_times(handle, ctypes.byref(created), ctypes.byref(exited),
                             ctypes.byref(kernel), ctypes.byref(user)):
                return None
            value = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return f"win:{value}" if value else None
        finally:
            close_handle(handle)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # 第 22 个字段是 starttime；comm 可能含空格，所以从最后一个 ')' 之后开始数。
        rest = stat[stat.rfind(")") + 1:].split()
        starttime = rest[19]                            # 字段 3 在 rest[0]，字段 22 → rest[19]
        return f"proc:{starttime}"
    except (OSError, IndexError):
        pass
    try:
        done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=10)
        text = (done.stdout or "").strip()
        if done.returncode == 0 and text:
            return f"ps:{text}"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def process_identity(job: dict) -> str:
    """alive / gone / unknown。

    alive   确认是本作业的 worker（PID 活着，命令行含封装脚本名+job_id，token 相符）；
    gone    PID 已死，或 PID 活着但命令行/token 明确不匹配（PID 被复用）；
    unknown PID 活着但暂时读不到命令行/token，无法验证（保守：不杀、不判终态）。
    """
    pid = job.get("pid")
    if not pid_alive(pid):
        return "gone"
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return "gone"
    recorded = job.get("pid_start_token")
    if recorded:
        current = process_start_token(pid)
        if current and str(current) != str(recorded):
            return "gone"                               # PID 被复用
    cmdline = _process_cmdline(pid)
    if not cmdline:
        return "unknown"                                # 读不到：不可验证，fail closed
    name = Path(job.get("wrapper") or "").name
    expected = [part for part in (name, job.get("job_id")) if part]
    if expected and not all(part in cmdline for part in expected):
        return "gone"                                   # 命令行不匹配：不是本 worker
    return "alive"


def _identity_ok(job: dict) -> tuple[bool, str]:
    """确认记录的 PID 还真是这次启动的封装进程（防 PID 复用误杀）；不可验证时不放行。"""
    state = process_identity(job)
    if state == "alive":
        return True, ""
    if state == "gone":
        return False, "进程已不在运行或 PID 已被其它进程复用"
    return False, "暂时读不到进程命令行/创建时间，无法确认身份（可稍后重试）"


def kill_process_tree(pid: int) -> bool:
    if os.name == "nt":
        try:
            # taskkill 在中文 Windows 上用 GBK 输出：按字节收，避免 text=True 解码崩溃。
            done = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                                  capture_output=True, timeout=30,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.killpg(os.getpgid(pid), 15)
        time.sleep(1.0)
        if pid_alive(pid):
            os.killpg(os.getpgid(pid), 9)
        return True
    except OSError:
        try:
            os.kill(pid, 9)
            return True
        except OSError:
            return False


# ---------------------------------------------------------------- Python / 封装脚本

def find_python() -> str:
    env = os.environ.get("PERSISTENT_AGENTS_PYTHON", "").strip().strip('"')
    if env:
        candidate = Path(env).expanduser()
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(env)
        if found:
            return found
        raise JobError(f"PERSISTENT_AGENTS_PYTHON 指向的 Python 不存在：{env}",
                       code="python_missing", exit_code=EXIT_ENV)
    if sys.executable:
        return sys.executable                     # 本脚本就是 Python 起的，最可靠
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    raise JobError("找不到 Python：请把 python3/python 放进 PATH，或设置 PERSISTENT_AGENTS_PYTHON",
                   code="python_missing", exit_code=EXIT_ENV)


WRAPPER_FILES = {
    "claude": Path(__file__).resolve().parent / "vendor" / "claude_session.py",
    "codex": Path(__file__).resolve().parent / "vendor" / "codex_session.py",
}


def wrapper_path(provider: str) -> Path:
    path = WRAPPER_FILES.get(provider)
    if path is None or not path.is_file():
        raise JobError(f"随包封装脚本缺失：{provider}（{path}）", code="wrapper_missing",
                       exit_code=EXIT_ENV)
    return path


def _test_wrapper_override() -> Path | None:
    """仅供自动化测试：环境变量指定一个假封装脚本。生产工具永远不暴露此参数。"""
    raw = os.environ.get("PERSISTENT_AGENTS_TEST_WRAPPER", "").strip().strip('"')
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_file():
        raise JobError(f"测试用假封装脚本不存在：{raw}", code="wrapper_missing", exit_code=EXIT_ENV)
    return path


def read_prompt_file(raw) -> tuple[str, int]:
    if not raw:
        raise JobError("缺少 prompt（prompt_file）", code="prompt_missing")
    path = Path(str(raw)).expanduser()
    if not path.is_file():
        raise JobError(f"prompt 文件不存在：{path}", code="prompt_missing")
    size = path.stat().st_size
    if size > MAX_PROMPT_BYTES:
        raise JobError(f"prompt 超过 2MB 上限（{size} 字节）", code="prompt_too_large")
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        raise JobError("prompt 为空", code="prompt_empty")
    return text, size


# ---------------------------------------------------------------- 作业状态

def job_json_path(directory: Path) -> Path:
    return directory / "job.json"


def load_job(directory: Path) -> dict:
    path = job_json_path(directory)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobError(f"作业状态损坏：{path}（{exc}）", code="job_corrupt")
    if not isinstance(data, dict) or data.get("job_id") != directory.name:
        raise JobError(f"作业状态与目录不一致：{path}", code="job_corrupt")
    return data


def save_job(directory: Path, job: dict) -> None:
    job["updated_at"] = now_iso()
    atomic_write_json(job_json_path(directory), job)


def _tail(path: Path, limit: int = STDERR_TAIL_CHARS) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace").strip()
    return text[-limit:]


def _read_final_json(stdout_path: Path) -> tuple[dict | None, str | None]:
    """解析封装脚本 stdout 里的最终 JSON（整份或最后一个 JSON 对象）。"""
    try:
        text = stdout_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        return None, f"读不到作业输出：{exc}"
    if not text:
        return None, "作业没有任何输出"
    candidates = [text]
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            candidates.append(line)
    if "{" in text and "}" in text:
        candidates.append(text[text.find("{"): text.rfind("}") + 1])
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict) and ("ok" in obj or "session_id" in obj):
            return obj, None
    return None, "无法解析封装脚本输出中的最终 JSON"


def _result_text(wrapper: dict) -> str:
    result = wrapper.get("result")
    if isinstance(result, str):
        return result
    if result is None:
        return ""
    return json.dumps(result, ensure_ascii=False)


def _budget(wrapper: dict, job: dict) -> dict:
    budget = {
        "timeout_seconds": job.get("timeout_seconds"),
        "max_tool_calls": job.get("max_tool_calls"),
        "tool_call_count": wrapper.get("tool_call_count"),
        "budget_exceeded": wrapper.get("budget_exceeded"),
    }
    return {k: v for k, v in budget.items() if v is not None}


def _settle_from_stdout(directory: Path, job: dict) -> dict:
    """worker 确认已结束时，按封装脚本最终 JSON 收尾（不轻易判成功）。调用方负责持锁/保存。"""
    stdout_path = directory / (job.get("stdout_file") or "stdout.txt")
    stderr_path = directory / (job.get("stderr_file") or "stderr.txt")
    wrapper, parse_error = _read_final_json(stdout_path)
    finished_at = now_iso()
    job["finished_at"] = job.get("finished_at") or finished_at
    job["duration_seconds"] = _elapsed(job.get("started_at"), job["finished_at"])
    if wrapper is not None:
        job["exit_code"] = wrapper.get("exit_code", job.get("exit_code"))
        job["session_id"] = wrapper.get("session_id") or job.get("session_id")
        job["wrapper_ok"] = bool(wrapper.get("ok"))
        job["budget"] = _budget(wrapper, job) or None
        job["warnings"] = [str(w) for w in (wrapper.get("warnings") or [])]
        result = _result_text(wrapper)
        if result:
            result_path = directory / "result.txt"
            atomic_write_text(result_path, result)
            job["result_file"] = result_path.name
            job["result"] = result
            job["result_chars"] = len(result)
    else:
        job["wrapper_ok"] = False
        job["warnings"] = [parse_error] if parse_error else []

    if wrapper is not None and wrapper.get("ok") is True:
        job["status"] = "completed"
        job["error"] = None
    else:
        job["status"] = "failed"
        if wrapper is not None:
            job["error"] = str(wrapper.get("error") or "封装脚本报告失败")
        else:
            job["error"] = parse_error or "封装脚本异常退出"
        stderr_tail = _tail(stderr_path)
        if stderr_tail:
            job["stderr_tail"] = stderr_tail
    return job


def refresh_job(directory: Path, job: dict | None = None) -> dict:
    """读 job.json；运行中时检查进程身份；确认已结束才解析最终 JSON 收尾。

    纯查询不写盘：运行中（alive 或 unknown）直接返回，不写 last_checked_at。
    """
    with JobLock(directory):
        job = job if job is not None else load_job(directory)
        status = job.get("status")
        if status not in REFRESHABLE_STATUSES:
            return job
        if status == "starting" and not job.get("pid"):
            # 还没记录 PID：启动脚本仍在跑，或启动中途被打断（超过宽限期才判失败）。
            if _elapsed(job.get("created_at"), now_iso()) is not None and \
                    _elapsed(job.get("created_at"), now_iso()) < START_GRACE_SECONDS:
                return job
            job["status"] = "failed"
            job["error"] = "启动未完成（没有记录到进程 PID）"
            save_job(directory, job)
            return job
        state = process_identity(job)
        if state in ("alive", "unknown"):
            # 活着或暂时无法验证：保持运行，绝不误判 failed/终态。不写盘。
            job["process_alive"] = state == "alive"
            return job
        # gone：进程确实已退出（或 PID 被复用）：以封装脚本最终 JSON 为准。
        job["process_alive"] = False
        _settle_from_stdout(directory, job)
        save_job(directory, job)
        return job


# ---------------------------------------------------------------- 启动

def _launch(directory: Path, job: dict, command: list[str], env: dict,
            project_root: Path) -> None:
    stdout_path = directory / "stdout.txt"
    stderr_path = directory / "stderr.txt"
    popen_kwargs: dict = dict(cwd=str(project_root), stdin=subprocess.DEVNULL,
                             stdout=open(stdout_path, "wb"),
                             stderr=open(stderr_path, "wb"),
                             env=env)
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= 0x00000008                              # DETACHED_PROCESS
        flags |= 0x00000200                              # CREATE_NEW_PROCESS_GROUP
        popen_kwargs["creationflags"] = flags
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(command, **popen_kwargs)
    finally:
        for stream in (popen_kwargs["stdout"], popen_kwargs["stderr"]):
            try:
                stream.close()
            except OSError:
                pass
    job["pid"] = proc.pid
    job["pid_start_token"] = process_start_token(proc.pid)
    job["status"] = "running"
    job["started_at"] = now_iso()
    save_job(directory, job)


def _origin_session(raw) -> str | None:
    """发起作业的 DSH 会话 id（完成回执投递目标）；只做长度/字符白名单检查。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > 200 or not re.match(r"^[A-Za-z0-9._:-]+$", text):
        raise JobError(f"非法 origin_session：{text[:80]!r}", code="bad_origin_session")
    return text


def _choose_job_id(raw) -> str:
    """调用方可预留 job id（插件在启动 worker 前就知道它，失败时可据此兜底停止）。

    省略时沿用原 new_job_id()；给了则必须是合法 id 且目录尚不存在，绝不静默覆盖。
    """
    if raw is None or not str(raw).strip():
        return new_job_id()
    return validate_job_id(raw)


def _common_job(project_root: Path, provider: str, prompt: str, prompt_bytes: int,
                args) -> tuple[Path, dict, list[str], dict]:
    if provider not in PROVIDERS:
        raise JobError(f"provider 只能是 {', '.join(PROVIDERS)}：{provider}", code="bad_provider")
    jid = _choose_job_id(getattr(args, "job_id", None))
    directory = jobs_root(project_root) / jid
    try:
        directory.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise JobError(f"作业 id 已存在：{jid}", code="job_exists")
    atomic_write_text(directory / "prompt.txt", prompt)

    python = find_python()
    wrapper = _test_wrapper_override() or wrapper_path(provider)
    if args.timeout_seconds:
        timeout, timeout_source = args.timeout_seconds, "explicit"
    else:
        timeout, timeout_source = DEFAULT_TIMEOUT_SECONDS, "default"
    max_tool_calls = args.max_tool_calls
    job = {
        "job_id": jid,
        "provider": provider,
        "status": "starting",
        "session_id": None,
        "pid": None,
        "started_at": None,
        "finished_at": None,
        "exit_code": None,
        "error": None,
        "title": args.title or None,
        "timeout_seconds": timeout,
        "timeout_source": timeout_source,
        "max_tool_calls": max_tool_calls,
        "scope_paths": list(args.scope_paths or []),
        "prompt_file": "prompt.txt",
        "prompt_chars": len(prompt),
        "prompt_bytes": prompt_bytes,
        "stdout_file": "stdout.txt",
        "stderr_file": "stderr.txt",
        "python": python,
        "wrapper": str(wrapper),
        "origin_session_id": _origin_session(getattr(args, "origin_session", None)),
        "plugin_version": PLUGIN_VERSION,
        "created_at": now_iso(),
    }
    command = [python, str(wrapper)]
    env = dict(os.environ)
    env["PERSISTENT_AGENT_PROJECT_ROOT"] = str(project_root)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return directory, job, command, env


def _claude_run_args(job: dict, directory: Path) -> list[str]:
    out = ["--prompt-file", str(directory / "prompt.txt")]
    if job.get("timeout_seconds"):
        out += ["--timeout", str(job["timeout_seconds"])]
    if job.get("max_tool_calls"):
        out += ["--max-tool-calls", str(job["max_tool_calls"])]
    for scope in job.get("scope_paths") or []:
        out += ["--scope-paths", scope]
    return out


def _codex_run_args(job: dict, directory: Path, project_root: Path) -> list[str]:
    out = ["--cwd", str(project_root),
           "--prompt-file", str(directory / "prompt.txt")]
    if job.get("timeout_seconds"):
        out += ["--deadline-seconds", str(job["timeout_seconds"])]
    if job.get("max_tool_calls"):
        out += ["--max-tool-calls", str(job["max_tool_calls"])]
    return out


def cmd_start(args) -> dict:
    project_root = resolve_project_root(args.project_root)
    prompt, prompt_bytes = read_prompt_file(args.prompt_file)
    directory, job, command, env = _common_job(
        project_root, args.provider, prompt, prompt_bytes, args)
    if job["provider"] == "claude":
        command += ["new"] + _claude_run_args(job, directory)
        if job.get("title"):
            command += ["--title", job["title"]]
    else:
        command += ["new"] + _codex_run_args(job, directory, project_root)
        if job.get("title"):
            command += ["--title", job["title"]]
    try:
        _launch(directory, job, command, env, project_root)
    except OSError as exc:
        job["status"] = "failed"
        job["error"] = f"启动失败：{exc}"
        save_job(directory, job)
        raise JobError(job["error"], code="launch_failed", exit_code=EXIT_ENV)
    return job_payload(project_root, job)


def cmd_resume(args) -> dict:
    project_root = resolve_project_root(args.project_root)
    session_id = str(args.session_id or "").strip()
    if not session_id or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,}$", session_id):
        raise JobError(f"非法 session_id：{session_id!r}", code="bad_session_id")
    prompt, prompt_bytes = read_prompt_file(args.prompt_file)
    directory, job, command, env = _common_job(
        project_root, args.provider, prompt, prompt_bytes, args)
    job["session_id"] = session_id
    job["mode"] = "resume"
    if job["provider"] == "claude":
        command += ["resume", session_id] + _claude_run_args(job, directory)
    else:
        command += ["resume", session_id] + _codex_run_args(job, directory, project_root)
    try:
        _launch(directory, job, command, env, project_root)
    except OSError as exc:
        job["status"] = "failed"
        job["error"] = f"启动失败：{exc}"
        save_job(directory, job)
        raise JobError(job["error"], code="launch_failed", exit_code=EXIT_ENV)
    return job_payload(project_root, job)


# ---------------------------------------------------------------- 状态 / 结果 / 列表 / 停止

def job_payload(project_root: Path, job: dict, *, include_result: bool = False,
                result_cap: int = DEFAULT_RESULT_CAP) -> dict:
    directory = jobs_root(project_root) / job["job_id"]
    payload = {
        "ok": job.get("status") in ACTIVE_STATUSES | {"completed"},
        "job_id": job.get("job_id"),
        "provider": job.get("provider"),
        "status": job.get("status"),
        "session_id": job.get("session_id"),
        "origin_session_id": job.get("origin_session_id"),
        "pid": job.get("pid"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "duration_seconds": job.get("duration_seconds"),
        "exit_code": job.get("exit_code"),
        "error": job.get("error"),
        "warnings": job.get("warnings") or [],
        "stderr_tail": job.get("stderr_tail"),
        "budget": job.get("budget"),
        "timeout_seconds": job.get("timeout_seconds"),
        "timeout_source": job.get("timeout_source"),
        "stop_attempts": job.get("stop_attempts"),
        "last_stop_error": job.get("last_stop_error"),
        "job_dir": rel_to(project_root, directory),
        "log_paths": {
            "stdout": rel_to(project_root, directory / (job.get("stdout_file") or "stdout.txt")),
            "stderr": rel_to(project_root, directory / (job.get("stderr_file") or "stderr.txt")),
            "job": rel_to(project_root, job_json_path(directory)),
        },
        "progress_path": None,
    }
    if "process_alive" in job:
        payload["process_alive"] = job["process_alive"]
    if include_result:
        result = job.get("result")
        if result is not None and len(result) > result_cap:
            payload["result"] = result[:result_cap] + (
                f"\n…（已截断，共 {len(result)} 字符；全文见 "
                f"{payload['log_paths']['job'].rsplit('/', 1)[0]}/result.txt）")
            payload["truncated"] = True
            payload["result_chars"] = len(result)
        else:
            payload["result"] = result
            payload["truncated"] = False
        payload["result_file"] = job.get("result_file")
    return payload


def _with_progress(project_root: Path, job: dict, payload: dict) -> dict:
    provider = job.get("provider")
    sid = job.get("session_id")
    if provider and sid:
        name = "claude_sessions" if provider == "claude" else "codex_sessions"
        progress = project_root / ".team" / name / "progress"
        json_path = progress / f"{sid}.json"
        md_path = progress / f"{sid}.md"
        if json_path.is_file() or md_path.is_file():
            payload["progress_path"] = rel_to(project_root, md_path if md_path.is_file() else json_path)
    return payload


def cmd_status(args) -> dict:
    project_root = resolve_project_root(args.project_root)
    directory = job_dir(project_root, args.job_id)
    if getattr(args, "no_refresh", False):
        # 只读轻量检查（插件 watcher 每秒轮询用）：不写 job.json，不解析结果。
        # 进程已退出但 job.json 还是 running 时标记 process_alive=False，交给调用方决定是否完整刷新。
        job = load_job(directory)
        if job.get("status") in REFRESHABLE_STATUSES and job.get("pid"):
            job["process_alive"] = process_identity(job) == "alive"
    else:
        job = refresh_job(directory)
    payload = job_payload(project_root, job)
    payload["ok"] = job.get("status") in ACTIVE_STATUSES | {"completed"}
    return _with_progress(project_root, job, payload)


def cmd_result(args) -> dict:
    project_root = resolve_project_root(args.project_root)
    directory = job_dir(project_root, args.job_id)
    job = refresh_job(directory)
    payload = job_payload(project_root, job, include_result=True,
                          result_cap=int(args.max_chars or DEFAULT_RESULT_CAP))
    status = job.get("status")
    if status in ACTIVE_STATUSES:
        payload["message"] = "作业仍在运行；请稍后再取结果（或先看 progress 摘要）"
        payload["ok"] = True
    elif status == "completed":
        payload["ok"] = True
    else:
        payload["ok"] = False
        payload["message"] = f"作业{status}：{job.get('error') or '无详细错误'}"
    return _with_progress(project_root, job, payload)


def _wrapper_list(project_root: Path, provider: str) -> list[dict]:
    """复用封装脚本的 list 子命令（只读，不启动任务）。"""
    python = find_python()
    wrapper = _test_wrapper_override() or wrapper_path(provider)
    command = [python, str(wrapper), "list"]
    if provider == "codex":
        command += ["--limit", "0"]
    env = dict(os.environ)
    env["PERSISTENT_AGENT_PROJECT_ROOT"] = str(project_root)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    try:
        done = subprocess.run(command, cwd=str(project_root), capture_output=True,
                              timeout=60, env=env,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        return [{"provider": provider, "error": f"读取会话列表失败：{exc}"}]
    try:
        payload = json.loads((done.stdout or b"").decode("utf-8", errors="replace"))
    except ValueError:
        tail = (done.stderr or b"").decode("utf-8", errors="replace").strip()[-500:]
        return [{"provider": provider, "error": "会话列表输出无法解析",
                 "stderr_tail": tail or None}]
    items = payload.get("items") if isinstance(payload, dict) else None
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        entry["provider"] = provider
        out.append(entry)
    return out


def _latest_jobs(project_root: Path) -> dict[tuple[str, str], dict]:
    """(provider, session_id) → 最新作业摘要；运行中的最新作业先安全刷新。"""
    latest: dict[tuple[str, str], dict] = {}
    root = jobs_root(project_root)
    if not root.is_dir():
        return latest
    for directory in root.iterdir():
        if not directory.is_dir() or not JOB_ID_RE.match(directory.name):
            continue
        try:
            job = load_job(directory)
            # 进程已退出但没人查询过：刷新后列表也能显示 completed/failed；
            # 单个作业损坏或刷新出错不能拖垮整个列表。
            if job.get("status") in REFRESHABLE_STATUSES:
                job = refresh_job(directory, job)
        except (JobError, OSError):
            continue
        provider = job.get("provider")
        if provider not in PROVIDERS:
            continue
        # 作业可能还没解析出 session_id（start 返回时不带）：按作业 id 归组，
        # 由 cmd_list 用 provider + 作业 id 回填，避免过期状态被漏掉。
        sid = job.get("session_id") or f"job:{job.get('job_id')}"
        key = (provider, str(sid))
        current = latest.get(key)
        if current is None or str(job.get("started_at") or "") >= str(current.get("started_at") or ""):
            latest[key] = job
    return latest


def cmd_list(args) -> dict:
    project_root = resolve_project_root(args.project_root)
    providers = [args.provider] if args.provider else list(PROVIDERS)
    entries: list[dict] = []
    errors: list[str] = []
    for provider in providers:
        for item in _wrapper_list(project_root, provider):
            if item.get("error"):
                errors.append(f"{provider}: {item['error']}")
            entries.append(item)
    latest = _latest_jobs(project_root)
    # 先按 session_id 关联；同一 provider 还有作业没解析出 session_id 时，回退到该 provider
    # 最新的一条，保证列表里的作业状态是刷新过的（而不是永远停在 running）。
    newest_by_provider: dict[str, dict] = {}
    for (provider, _sid), job in latest.items():
        current = newest_by_provider.get(provider)
        if current is None or str(job.get("started_at") or "") >= str(current.get("started_at") or ""):
            newest_by_provider[provider] = job
    for item in entries:
        provider = item.get("provider")
        job = latest.get((provider, str(item.get("session_id") or ""))) or newest_by_provider.get(provider)
        if job:
            item["job_id"] = job.get("job_id")
            item["job_status"] = job.get("status")
            item["job_started_at"] = job.get("started_at")
    entries.sort(key=lambda x: str(x.get("updated_at") or x.get("job_started_at") or ""),
                 reverse=True)
    limit = max(1, int(args.limit or 20))
    return {"ok": True, "items": entries[:limit], "count": len(entries[:limit]),
            "total": len(entries), "errors": errors}


def _stop_failed_payload(project_root: Path, job: dict, reason: str) -> dict:
    """停止未成功：作业保持 running（可重试），返回 ok:false 的可读错误。"""
    payload = job_payload(project_root, job)
    payload["ok"] = False
    payload["retryable"] = True
    payload["message"] = f"{reason}；作业仍标记为 running，可稍后重试 stop"
    return payload


def cmd_stop(args) -> dict:
    project_root = resolve_project_root(args.project_root)
    directory = job_dir(project_root, args.job_id)
    with JobLock(directory):
        job = load_job(directory)
        status = job.get("status")
        if status in FINAL_STATUSES:
            payload = job_payload(project_root, job)
            payload["message"] = f"作业已结束（{status}），无需停止"
            return payload
        if status not in REFRESHABLE_STATUSES:
            payload = job_payload(project_root, job)
            payload["message"] = f"作业当前状态 {status}，无需停止"
            return payload
        if not job.get("pid"):
            # 还没记录 PID（启动脚本仍在起进程）：不改状态、不杀，让它先落盘 PID。
            return _stop_failed_payload(project_root, job, "作业仍在启动（未记录 PID），稍后重试 stop")
        identity = process_identity(job)
        if identity == "gone":
            # 进程已退出 / PID 被复用：按最终 JSON 如实收尾（可能 completed，也可能 failed）。
            _settle_from_stdout(directory, job)
            save_job(directory, job)
            return job_payload(project_root, job)
        if identity == "unknown":
            # 无法确认身份：不杀进程、不改状态，稍后可重试（fail closed）。
            job["last_stop_error"] = "无法确认进程身份（读不到命令行/创建时间）"
            job["stop_error_at"] = now_iso()
            save_job(directory, job)
            return _stop_failed_payload(project_root, job, "未终止：无法确认进程身份")

        pid = int(job["pid"])
        job["stop_attempts"] = int(job.get("stop_attempts") or 0) + 1
        killed = kill_process_tree(pid)
        deadline = time.monotonic() + STOP_WAIT_SECONDS
        while time.monotonic() < deadline and pid_alive(pid):
            time.sleep(0.2)
        still_alive = pid_alive(pid)
        if still_alive:
            # 只有确认进程真的退出才写终态；否则保持 running，允许再次 stop。
            reason = (f"停止失败：{'kill 进程树失败' if not killed else '等待超时'}，"
                      f"PID {pid} 仍在运行")
            job["last_stop_error"] = reason
            job["stop_error_at"] = now_iso()
            save_job(directory, job)
            return _stop_failed_payload(project_root, job, reason)

        job["status"] = "stopped"
        job["stopped_at"] = now_iso()
        job["finished_at"] = job.get("finished_at") or job["stopped_at"]
        job["duration_seconds"] = _elapsed(job.get("started_at"), job["finished_at"])
        job["error"] = None
        job["stop_requested"] = True
        job["last_stop_error"] = None
        save_job(directory, job)
        payload = job_payload(project_root, job)
        payload["ok"] = True
        payload["killed"] = killed
        payload["message"] = "已终止作业进程树"
        return payload


# ---------------------------------------------------------------- 保留 / 清理

def _job_age_days(job: dict, fallback_mtime: float) -> float:
    stamp = job.get("finished_at") or job.get("updated_at") or job.get("created_at")
    moment = _parse_iso(stamp)
    seconds = (dt.datetime.now().astimezone() - moment).total_seconds() if moment else \
        max(0.0, time.time() - fallback_mtime)
    return max(0.0, seconds) / 86400.0


def cmd_prune(args) -> dict:
    """安全清理：只删已终态且够旧的作业目录；绝不删运行中/无法验证的作业，也不碰会话目录。"""
    project_root = resolve_project_root(args.project_root)
    root = jobs_root(project_root)
    older = float(args.older_than_days or 30.0)
    only = set(args.job_id or [])
    candidates: list[dict] = []
    kept: list[dict] = []
    if not root.is_dir():
        return {"ok": True, "dry_run": not args.yes, "older_than_days": older,
                "candidates": [], "kept": [], "deleted": [], "errors": []}
    for directory in sorted(root.iterdir()):
        if not directory.is_dir() or not JOB_ID_RE.match(directory.name):
            continue
        jid = directory.name
        if only and jid not in only:
            continue
        try:
            stat = directory.stat()
            job = load_job(directory)
        except (JobError, OSError) as exc:
            kept.append({"job_id": jid, "reason": f"无法读取状态，保留：{exc}"})
            continue
        status = job.get("status")
        if status in REFRESHABLE_STATUSES:
            kept.append({"job_id": jid, "reason": f"运行中（{status}），永不自动删除"})
            continue
        if status not in FINAL_STATUSES:
            kept.append({"job_id": jid, "reason": f"状态不可验证（{status}），保留"})
            continue
        age = _job_age_days(job, stat.st_mtime)
        if age < older:
            kept.append({"job_id": jid, "reason": f"仅 {age:.1f} 天，未超过 {older:g} 天"})
            continue
        candidates.append({"job_id": jid, "status": status, "age_days": round(age, 2),
                           "path": rel_to(project_root, directory)})
    deleted: list[str] = []
    errors: list[str] = []
    if args.yes:
        for item in candidates:
            try:
                shutil.rmtree(root / item["job_id"])
                deleted.append(item["job_id"])
            except OSError as exc:
                errors.append(f"{item['job_id']}: {exc}")
    return {"ok": not errors, "dry_run": not args.yes, "older_than_days": older,
            "candidates": candidates, "kept": kept, "deleted": deleted, "errors": errors}


# ---------------------------------------------------------------- 参数

def _positive_float(value):
    if value is None:
        return None
    value = float(value)
    if value <= 0:
        raise argparse.ArgumentTypeError("必须是大于 0 的秒数")
    return value


def _positive_int(value):
    if value is None:
        return None
    value = int(value)
    if value <= 0:
        raise argparse.ArgumentTypeError("必须是大于 0 的整数")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent_jobs.py",
        description="dsh-persistent-agents 作业管理（start/resume/status/result/list/stop）")
    sub = parser.add_subparsers(dest="command", required=True)

    def launch_args(p):
        p.add_argument("--provider", required=True, choices=list(PROVIDERS))
        p.add_argument("--project-root", required=True)
        p.add_argument("--prompt-file", required=True)
        p.add_argument("--title")
        p.add_argument("--timeout-seconds", type=_positive_float)
        p.add_argument("--max-tool-calls", type=_positive_int)
        p.add_argument("--scope-paths", action="append", default=[])
        p.add_argument("--job-id", default=None,
                       help="可选：调用方预留的作业 id（插件用它保证启动失败时可兜底停止）")
        p.add_argument("--origin-session",
                       help="发起作业的 DSH 会话 id；完成时插件据此投递回执")

    p_start = sub.add_parser("start", help="后台启动新会话作业")
    launch_args(p_start)
    p_start.set_defaults(func=cmd_start)

    p_resume = sub.add_parser("resume", help="后台恢复已有会话作业")
    p_resume.add_argument("--session-id", required=True)
    launch_args(p_resume)
    p_resume.set_defaults(func=cmd_resume)

    p_status = sub.add_parser("status", help="查询作业状态")
    p_status.add_argument("--project-root", required=True)
    p_status.add_argument("--job-id", required=True)
    p_status.add_argument("--no-refresh", action="store_true",
                          help="只读：不写 job.json、不解析结果（插件后台监视用）")
    p_status.set_defaults(func=cmd_status)

    p_result = sub.add_parser("result", help="取作业结果")
    p_result.add_argument("--project-root", required=True)
    p_result.add_argument("--job-id", required=True)
    p_result.add_argument("--max-chars", type=_positive_int)
    p_result.set_defaults(func=cmd_result)

    p_list = sub.add_parser("list", help="列出项目里的持久会话")
    p_list.add_argument("--project-root", required=True)
    p_list.add_argument("--provider", choices=list(PROVIDERS))
    p_list.add_argument("--limit", type=_positive_int)
    p_list.set_defaults(func=cmd_list)

    p_stop = sub.add_parser("stop", help="停止运行中的作业")
    p_stop.add_argument("--project-root", required=True)
    p_stop.add_argument("--job-id", required=True)
    p_stop.set_defaults(func=cmd_stop)

    p_prune = sub.add_parser("prune",
                            help="清理旧的已结束作业目录（默认只列出候选；--yes 才删除）")
    p_prune.add_argument("--project-root", required=True)
    p_prune.add_argument("--older-than-days", type=_positive_float, default=30.0)
    p_prune.add_argument("--yes", action="store_true", help="真正删除；不加只做 dry-run")
    p_prune.add_argument("--job-id", action="append", default=[],
                         help="可选：只清理指定作业（可重复；仍要求已终态且够旧）")
    p_prune.set_defaults(func=cmd_prune)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        emit({"ok": False, "status": "failed", "error": "参数不正确；详见 stderr 或 --help"})
        return EXIT_JOB_FAILED
    try:
        payload = args.func(args)
    except JobError as exc:
        emit({"ok": False, "status": "failed", "error": exc.message, "code": exc.code})
        return exc.exit_code
    except KeyboardInterrupt:
        emit({"ok": False, "status": "failed", "error": "已中断"})
        return EXIT_JOB_FAILED
    except Exception as exc:                          # 兜底：任何异常也要给 JSON
        import traceback

        traceback.print_exc(file=sys.stderr)
        emit({"ok": False, "status": "failed",
              "error": f"内部错误：{type(exc).__name__}: {exc}"})
        return EXIT_JOB_FAILED
    emit(payload)
    return EXIT_OK if payload.get("ok") else EXIT_JOB_FAILED


if __name__ == "__main__":
    sys.exit(main())
