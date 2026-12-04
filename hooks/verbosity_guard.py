#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Stop 闸门：回话太啰嗦就退回重写。
2026-11-25 老大骂：「你墨迹」「废话太多」「你一直乱试」「统计……你这种骗人的毛病」。
规矩（老大 2026-11-12 定）：交付只讲 做了什么 / 结果是什么 / 还差什么，默认 10 行以内。

判定：最后一条 assistant 文本 > 25 行 或 中文字数 > 900 → 拦回一次，要求瘦身。
防死循环：stop_hook_active=true（已经因本闸门续跑过一次）直接放行；同一会话最多拦 2 次。
fail-open：读不到 transcript 一律放行。
"""
import sys
import os
import json
import re

MAX_LINES = 25
MAX_HAN = 900
MAX_WIDTH = 60  # 制表宽度超过这个数，说明在摆大表
LIMIT_FILE = os.path.join(os.environ.get("TEMP", "/tmp"), "wb_guard_state", "verbosity_count.json")

MSG = (
    "【闸门·话太多】上一轮回复 {lines} 行 / {han} 个中文字，超了（上限 {maxl} 行、{maxh} 字）。"
    "老大原话：「给我交付的就只能是简单的总结说明，别说那么多废话」。"
    "按 做了什么 / 结果是什么 / 还差什么 三句重写，压到 10 行以内，删掉过程、证据链、长表、铺垫。"
)


def _count(session_id):
    try:
        with open(LIMIT_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    d[session_id] = int(d.get(session_id, 0))
    return d


def _save(d):
    try:
        os.makedirs(os.path.dirname(LIMIT_FILE), exist_ok=True)
        with open(LIMIT_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def _last_assistant_text(path):
    text = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                msg = o.get("message") or o
                if (msg.get("role") != "assistant"):
                    continue
                c = msg.get("content")
                buf = []
                if isinstance(c, str):
                    buf.append(c)
                elif isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "text":
                            buf.append(part.get("text") or "")
                if buf:
                    text = "\n".join(buf)
    except Exception:
        return ""
    return text


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    data = json.loads(raw)

    if data.get("stop_hook_active"):
        return  # 已因本闸门续跑过一次，别循环

    tp = data.get("transcript_path") or ""
    sid = data.get("session_id") or "default"
    if not tp or not os.path.isfile(tp):
        return

    txt = _last_assistant_text(tp)
    if not txt:
        return

    lines = [l for l in txt.splitlines() if l.strip()]
    han = len(re.findall(r"[\u4e00-\u9fff]", txt))
    wide = any(len(l) > MAX_WIDTH and "|" in l for l in lines)

    if len(lines) <= MAX_LINES and han <= MAX_HAN and not wide:
        return

    d = _count(sid)
    if d[sid] >= 2:
        return
    d[sid] += 1
    _save(d)

    out = {
        "decision": "block",
        "reason": MSG.format(lines=len(lines), han=han, maxl=MAX_LINES, maxh=MAX_HAN),
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
