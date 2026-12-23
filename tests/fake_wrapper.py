#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试用的假封装脚本（只通过 PERSISTENT_AGENTS_TEST_WRAPPER 注入，生产工具不暴露）。

模拟随包 vendor 封装脚本的 CLI 与最终 JSON 形状：
    new [选项] / resume <id> [选项] / list
行为由环境变量 FAKE_WRAPPER_BEHAVIOR 控制：
    ok       睡 FAKE_WRAPPER_SLEEP 秒后输出成功 JSON（默认）
    fail     输出 ok:false 的 JSON 并以 1 退出
    crash    不输出 JSON，只往 stderr 写一段错误并以 3 退出
    exit1ok  以退出码 1 退出但最终 JSON 是 ok:true（Codex 常见）
"""
import json
import os
import signal
import sys
import time


def emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


def main(argv):
    if not argv:
        emit({"ok": False, "error": "no command"})
        return 1
    command = argv[0]
    if command == "list":
        emit({"ok": True, "count": 1, "items": [{
            "session_id": "fake-session-0001", "title": "假会话", "turns": 2,
            "created_at": "2026-12-01T10:00:00+08:00",
            "updated_at": "2026-12-02T10:00:00+08:00", "last_ok": True,
            "last_exit_code": 0, "locked": False}]})
        return 0
    mode = command
    session_id = None
    if mode == "resume":
        if len(argv) < 2:
            emit({"ok": False, "session_id": None, "exit_code": 2, "result": None,
                  "is_error": True, "duration_seconds": 0, "error": "缺少 session_id"})
            return 2
        session_id = argv[1]
    else:
        for i, part in enumerate(argv):
            if part == "--session-id" and i + 1 < len(argv):
                session_id = argv[i + 1]
    if mode == "new" and not session_id:
        session_id = "fake-new-0001"
    behavior = os.environ.get("FAKE_WRAPPER_BEHAVIOR", "ok")
    sleep = float(os.environ.get("FAKE_WRAPPER_SLEEP", "1"))
    # 忽略终止信号，模拟“停不下来的进程”（只用于测试清理失败路径）。
    if os.environ.get("FAKE_WRAPPER_IGNORE_KILL") == "1":
        try:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        except (AttributeError, ValueError, OSError):
            pass
    time.sleep(sleep)
    if behavior == "crash":
        sys.stderr.write("fake wrapper crashed: boom\n")
        return 3
    if behavior == "fail":
        emit({"ok": False, "session_id": session_id, "exit_code": 1, "result": None,
              "is_error": True, "duration_seconds": sleep,
              "error": "假封装脚本报告失败（测试）"})
        return 1
    if behavior == "exit1ok":
        emit({"ok": True, "session_id": session_id, "exit_code": 1,
              "result": "PONG", "is_error": False, "duration_seconds": sleep,
              "error": None, "warnings": []})
        return 1
    warnings = []
    if os.environ.get("FAKE_WRAPPER_ECHO_ARGV") == "1":
        warnings.append("argv: " + " ".join(argv))     # 测试用：回显引擎传给封装脚本的参数
    emit({"ok": True, "session_id": session_id, "exit_code": 0,
          "result": "PONG（假封装结果）", "is_error": False,
          "duration_seconds": sleep, "error": None, "warnings": warnings,
          "tool_call_count": 2, "budget_exceeded": None})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
