#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
PreToolUse 闸门：编辑类生图脚本，提示词必须锁构图。
2026-11-25 事故：老大给专业草图要上色，我写的 prompt 只说「保持不变」没说画的是什么
（出一群老男人），另一版又只说画面内容不说锁构图（角度跑偏）。
规矩：脚本里同时对 /v1/images 和图（编辑）发请求时，提示词必须含「保持/构图/机位/不变/严格」之一，
且正文不少于 20 个中文字符。不满足直接 deny。

fail-open：读不到脚本、解析失败，一律放行。
"""
import sys
import os
import json
import re

CONSTRAINT = re.compile(r"保持|不变|构图|机位|角度|焦距|严格|原图")
EDIT_HINT = re.compile(r"/v1/images|images/generations", re.I)
IMG_HINT = re.compile(r"[\"']image[\"']\s*:", re.I)
PY_RUN = re.compile(r"python3?\S*\s+(?:[^\s|;&]*[\\/])?([\w\-\.]+\.py)", re.I)

MSG = (
    "【闸门·编辑提示词必须锁构图】脚本 {name} 里对编辑接口发的提示词不合格：{why}。"
    "必须同时写清 ①画面里画的是什么（谁、在哪、什么动作）②严格保持原图构图/机位/角度/朝向不变 "
    "③不要添加原图没有的元素。2026-11-25 就是漏了这几句，草图被跑成一群老男人、角度还跑了。"
)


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


def _candidates(name, cmd):
    out = []
    if os.path.isabs(name):
        out.append(name)
    base = os.environ.get("TEMP", "/tmp")
    for d in (os.getcwd(), base, "/tmp", os.path.join(base, os.pardir)):
        out.append(os.path.join(d, name))
    # 兼容 cd /tmp && python x.py
    for m in re.finditer(r"cd\s+([^\s&;|]+)", cmd):
        out.append(os.path.join(m.group(1), name))
    return out


def _extract_prompts(text):
    """粗抽脚本里的中文字符串常量，当作提示词候选。"""
    chunks = []
    for m in re.finditer(r"[\"']([^\"'\n]{6,1200})[\"']", text):
        s = m.group(1)
        if re.search(r"[\u4e00-\u9fff]", s):
            chunks.append(s)
    # 多段拼接的提示词：把相邻的中文片段合起来看总字数
    return chunks


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    data = json.loads(raw)
    tool = data.get("tool_name") or data.get("toolName") or ""
    if tool not in ("Bash", "PowerShell"):
        return
    ti = data.get("tool_input") or data.get("toolInput") or {}
    cmd = ti.get("command") or ""
    if not isinstance(cmd, str) or ".py" not in cmd:
        return

    m = PY_RUN.search(cmd)
    if not m:
        return
    name = m.group(1)

    path = next((p for p in _candidates(name, cmd) if os.path.isfile(p)), None)
    if not path:
        return
    try:
        text = open(path, "r", encoding="utf-8", errors="replace").read()
    except Exception:
        return

    if not (EDIT_HINT.search(text) and IMG_HINT.search(text)):
        return  # 文生图或不生图，放行

    prompts = _extract_prompts(text)
    if not prompts:
        return
    joined = "".join(prompts)
    han = len(re.findall(r"[\u4e00-\u9fff]", joined))

    if han < 20:
        _deny(MSG.format(name=name, why="提示词太短（中文不足 20 字），做不到描述+约束"))
    if not CONSTRAINT.search(joined):
        _deny(MSG.format(name=name, why="没写「保持原图构图/机位/角度不变」这类约束"))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)
