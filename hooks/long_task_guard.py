#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
PreToolUse 闸门：长任务必须后台 + 重启前必须查队列 + 禁止同步等后台任务。
2026-11-25 18:09 老大点头立规（P0 事故后）：
  「统计你所有犯过的错误，需要严格要求你，给你设置闸门让你从头到尾全部走闸门」→「点头」

拦四类（全部机器强制，不靠自觉）：
1. Bash/PowerShell 里 pip/npm/apt/git clone/ffmpeg/wget/出图出片 等长任务，未带
   run_in_background=true → deny（2026-11-25 就是前台 pip 被 interrupt 反复掐死）。
2. 重启 comfyui / toonflow 的命令，且现场队列非空 → deny（2026-11-25 差点打断在跑的 H3 任务）。
3. TaskOutput 未显式 block=false → deny（同步等后台任务 = 卡死主对话）。
4. 同一长任务命令 120 秒内第二次执行 → deny，要求先交实测探针（防「换源乱试」）。

正确姿势：后台跑 + 立刻回老大「在跑、预计多久」；之后 block=false 非阻塞查。
任何异常一律 fail-open，绝不拦正常操作。
"""
import sys
import os
import json
import re
import time
import hashlib
import urllib.request

STATE_DIR = os.path.join(os.environ.get("TEMP", "/tmp"), "wb_long_task_guard")
STATE_FILE = os.path.join(STATE_DIR, "recent.json")
RETRY_WINDOW = 120  # 秒

MSG_BG = (
    "【P0 闸门·长任务必须后台】这条命令里有「{what}」，预计超过 60 秒。"
    "不许前台跑：加 run_in_background=true，然后立刻回老大一句「在跑、预计多久」，"
    "之后用 block=false 或直接查状态看进度，中间不许在对话里干等。"
)

MSG_QUEUE = (
    "【闸门·重启前必须查队列】{what} 的队列还有 {n} 个任务（running+pending）。"
    "先等它跑完再重启，别打断别人的片。查法：GET http://127.0.0.1:8090/queue"
)

MSG_SYNC = (
    "【P0 闸门·禁止同步等后台任务】TaskOutput 必须显式带 block=false。"
    "同步等（block=true / 省略）就是 2026-11-25 卡死主对话的元凶。"
)

MSG_RETRY = (
    "【闸门·不许乱试】同一命令 {sec} 秒前刚跑过（{what}），又被拦下来了。"
    "先交一条实测探针（网速 / 临时文件大小 / 进程是否还活着），"
    "指出卡在哪一段再改；不许换源、换参数原地重试第三次。"
)

LONG_RULES = (
    (r"\bpip3?\s+(install|download)\b", "pip 安装/下载"),
    (r"\bnpm\s+(i|install|ci)\b", "npm 安装"),
    (r"\b(apt|apt-get|dnf|yum)\s+(-y\s+)?install\b", "系统包安装"),
    (r"\bgit\s+clone\b", "git clone"),
    (r"\bdocker\s+build\b", "docker build"),
    (r"\bffmpeg\b", "ffmpeg 转码"),
    (r"\bwget\b", "wget 下载"),
    (r"/v1/images", "出图"),
    (r"/v1/videos", "出片"),
    (r"python3?\s+\S*(wb_moss_|_gen\.py)", "出图脚本"),
)

RESTART_RULES = (
    (r"systemctl\s+restart\s+comfyui", "comfyui"),
    (r"nssm\s+restart\s+comfyui", "comfyui"),
    (r"restart_comfyui", "comfyui"),
    (r"nssm\s+restart\s+toonflow", "toonflow"),
)


def _emit_deny(msg):
    out = {
        "decision": "block",
        "reason": msg,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": msg,
        },
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stderr.write(msg + "\n")
    sys.exit(2)


def _match(rules, cmd):
    for pat, name in rules:
        if re.search(pat, cmd, re.I):
            return name
    return None


def _queue_load():
    """读本地 8090 队列（它代理到 XDB/XDN 真引擎）。失败返回 None = 放行。"""
    fake = os.environ.get("WB_GUARD_FAKE_QUEUE")
    if fake is not None:
        return int(fake)  # 仅供负样本测试，生产不设这个变量
    try:
        with urllib.request.urlopen("http://127.0.0.1:8090/queue", timeout=2) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        q = d.get("queue") or {}
        return len(q.get("running") or []) + len(q.get("pending") or [])
    except Exception:
        return None


def _fp(s):
    return hashlib.md5(s.encode("utf-8", "replace")).hexdigest()[:16]


def _recent_load():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _recent_save(d):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        now = time.time()
        d = {k: v for k, v in d.items() if now - v.get("ts", 0) < 600}
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    try:
        data = json.loads(raw)
    except Exception:
        return

    tool = data.get("tool_name") or data.get("toolName") or ""
    ti = data.get("tool_input") or data.get("toolInput") or {}
    if not isinstance(ti, dict):
        return

    # 3. 禁止同步等后台任务
    if tool == "TaskOutput":
        if ti.get("block") is not False:
            _emit_deny(MSG_SYNC)
        return

    if tool not in ("Bash", "PowerShell"):
        return

    cmd = ti.get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return
    bg = bool(ti.get("run_in_background"))

    # 2. 重启前查队列（无论前台后台都查）
    rs = _match(RESTART_RULES, cmd)
    if rs:
        if "/queue" not in cmd:
            n = _queue_load()
            if n:
                _emit_deny(MSG_QUEUE.format(what=rs, n=n))
        return

    # 1. 长任务必须后台
    what = _match(LONG_RULES, cmd)
    if what and not bg:
        _emit_deny(MSG_BG.format(what=what))

    # 4. 长任务不许原地重试
    if what and bg:
        key = _fp(cmd)
        now = time.time()
        rec = _recent_load()
        prev = rec.get(key)
        if prev and now - prev.get("ts", 0) < RETRY_WINDOW:
            _emit_deny(MSG_RETRY.format(sec=int(now - prev["ts"]), what=what))
        rec[key] = {"ts": now, "what": what}
        _recent_save(rec)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)
