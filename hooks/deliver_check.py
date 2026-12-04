#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
PreToolUse 闸门：交付图片前必须先亲眼看一遍。
2026-11-25 老大骂：「生成的是啥玩意」「和草图不一样的角度」—— 出了废图直接交付。
规矩：present_files 里有图片，但本会话没 ViewImage 过它 → deny。

记账方式：任何 ViewImage 调用都把 image_path 写进状态文件（24h 有效）。
fail-open：状态文件读写失败一律放行，绝不卡正常交付。
"""
import sys
import os
import json
import time

STATE = os.path.join(os.environ.get("TEMP", "/tmp"), "wb_guard_state", "seen_images.json")
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
TTL = 86400

MSG = (
    "【闸门·交付前必须核图】{n} 张图本会话没看过：{names}。"
    "先 ViewImage 一张张看过（角度、构图、有没有崩坏、有没有多余的东西），看过了再交。"
    "老大原话：「生成的是啥玩意」「和草图不一样的角度」—— 出废图直接交付算这轮交付 0。"
)


def _load():
    try:
        with open(STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(d):
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def _norm(p):
    return os.path.normcase(os.path.abspath(p)).replace("\\", "/")


def _deny(msg):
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
    sys.exit(2)


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    data = json.loads(raw)
    tool = data.get("tool_name") or data.get("toolName") or ""
    ti = data.get("tool_input") or data.get("toolInput") or {}
    if not isinstance(ti, dict):
        return
    now = time.time()

    if tool == "ViewImage":
        p = ti.get("image_path") or ti.get("path") or ""
        if p:
            d = _load()
            d[_norm(p)] = now
            d = {k: v for k, v in d.items() if now - v < TTL}
            _save(d)
        return

    if tool != "present_files":
        return

    files = ti.get("files") or []
    if not isinstance(files, list):
        return
    imgs = [f for f in files if isinstance(f, str) and f.lower().endswith(IMG_EXT)]
    if not imgs:
        return

    seen = _load()
    missing = [f for f in imgs if _norm(f) not in seen]
    if missing:
        _deny(MSG.format(n=len(missing), names="、".join(os.path.basename(m) for m in missing)))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)
