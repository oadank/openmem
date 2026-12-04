#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
G0 目标闸（2026-11-26 老大令，排第一）：没落合格目标 + 简短汇报，不许动手。

老大原话：
  「没理解我的话，没有目标，你就给我死，别进行任何操作」
  「要做总目标，分级目标，分级目标，是为总目标服务的」
  「还有临时目标……做完就划掉」
  「理解不了，就用提问的方式问啊。问的时候用大白话」
  「先理解了这次的目标，简单明了汇报，敢乱汇报一坨大屎，骂死你」

三类目标：
  总目标：这一轮老大真正要的唯一结果，用他原话。
  分级目标：为总目标拆出的子目标，每条必须写清「怎么服务总目标」，说不出不许落。
  临时目标：一次性零碎指令，做完 --done 划掉，不累积、不写服务说明。

🔴 简短汇报闸（2026-11-26 新加，治「一坨大屎」）：
  --brief "<大白话汇报>" 必填，MAX_BRIEF 字以内，超过直接拒。
  代码卡的是「汇报字数」这个硬指标——写多长是量化事实，超了就是超了，
  不像「提取对不对」那种语义判断能糊弄。汇报只准大白话三五句说清要什么。
  理解不了就提问（AskUserQuestion），不许自己臆测着往下干。

🔴 2026-11-26 老大令「所有章一轮一次，插话不用重新获取章」：
  UserPromptSubmit 不再 _clear() 目标章。目标一旦 set 就留到下次手动 set；
  老大中途插话（确认/追问/骂人）不重设、不重读。
设计边界：代码只卡「目标结构齐 + 汇报字数不超」，卡不了「理解对不对」——语义那步老大扫一眼。
"""
import json
import os
import sys
import time

STATE = os.path.join(os.environ.get("TEMP", "/tmp"), "wb_goal_guard", "goal.json")
MAX_BRIEF = 200  # 简短汇报字数上限：三五句大白话，超了就是一坨大屎

DENY_MSG = (
    "【G0 目标闸·第一闸】本轮没落合格目标/汇报，不许动手。\n"
    "老大令：没理解我的话、没有目标，就给我死，别进行任何操作；"
    "理解不了就用提问的方式问；先理解目标、简单明了汇报，敢倒一坨大屎就骂死你。\n"
    "要落两样：\n"
    "① 目标章：总目标（他原话）+ 分级目标（每条写清「怎么服务总目标」，说不出的不许落）；\n"
    "② 简短汇报 --brief：大白话三五句，%d 字以内，说清你要什么，超长一律拒。\n"
    "做法：python C:/D/opt/openmem/hooks/goal_gate.py --set --goal \"<总目标原话>\" "
    "--sub \"<子目标>|怎么服务总目标\" [--sub ...] [--temp \"<零碎指令>\"] "
    "--brief \"<大白话三五句汇报>\"。\n"
    "目标一轮落一次，插话不用重提。"
) % MAX_BRIEF

# 只读 / 非动手：放行
READ_ONLY = {
    "Read", "Glob", "Grep", "ToolSearch", "WebFetch", "WebSearch",
    "ViewImage", "TaskList", "TaskGet", "AskUserQuestion",
    "TaskOutput",  # 非阻塞查进度由 long_task_guard 管
}


def _load():
    try:
        with open(STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def _clear():
    try:
        _save({"goal": None, "subs": [], "temps": [], "brief": None,
               "cleared_at": time.time()})
    except Exception:
        pass


def _parse_subs(raw_subs):
    """每条 --sub 形如 '子目标|怎么服务总目标'，竖线后必须有内容"""
    subs = []
    for item in (raw_subs or []):
        item = str(item).strip()
        if not item:
            continue
        parts = item.split("|", 1)
        text = parts[0].strip()
        serves = parts[1].strip() if len(parts) > 1 else ""
        subs.append({"text": text, "serves": serves})
    return subs


def _parse_temps(raw_temps):
    return [{"text": str(t).strip(), "done": False}
            for t in (raw_temps or []) if str(t).strip()]


def _valid(st):
    """放行条件：总目标 + 分级目标合格 + 简短汇报非空且不超字数"""
    if not st:
        return False
    if not str(st.get("goal") or "").strip():
        return False
    subs = st.get("subs") or []
    if not isinstance(subs, list) or not subs:
        return False
    for s in subs:
        if not isinstance(s, dict):
            return False
        if not str(s.get("text") or "").strip():
            return False
        if not str(s.get("serves") or "").strip():
            return False
    brief = str(st.get("brief") or "").strip()
    if not brief or len(brief) > MAX_BRIEF:
        return False
    return True


def _set(goal, raw_subs, raw_temps, brief):
    goal = (goal or "").strip()
    if not goal:
        sys.stderr.write("总目标不能为空\n")
        sys.exit(1)
    brief = (brief or "").strip()
    if not brief:
        sys.stderr.write(
            "缺简短汇报 --brief：动手前先用大白话三五句说清你要什么，%d 字以内\n" % MAX_BRIEF
        )
        sys.exit(1)
    if len(brief) > MAX_BRIEF:
        sys.stderr.write(
            "汇报超长：%d 字 > %d 字上限。这是一坨大屎，压到三五句大白话再落章\n"
            % (len(brief), MAX_BRIEF)
        )
        sys.exit(1)
    subs = _parse_subs(raw_subs)
    if not subs:
        sys.stderr.write("至少要一条分级目标（--sub \"子目标|怎么服务总目标\"）\n")
        sys.exit(1)
    bad = [s for s in subs if not s["serves"]]
    if bad:
        sys.stderr.write(
            "分级目标缺「怎么服务总目标」的说明，不许落章：%s\n"
            % " ; ".join(s["text"] for s in bad)
        )
        sys.exit(1)
    temps = _parse_temps(raw_temps)
    st = {"goal": goal, "subs": subs, "temps": temps, "brief": brief,
          "set_at": time.time()}
    _save(st)
    sys.stdout.write(
        "GOAL_SET %s | 分级 %d 条（均有服务说明）| 汇报 %d 字 | 临时 %d 条\n"
        % (goal, len(subs), len(brief), len(temps))
    )


def _add_temp(text):
    st = _load() or {"goal": None, "subs": [], "temps": [], "brief": None,
                     "set_at": time.time()}
    text = (text or "").strip()
    if not text:
        sys.stderr.write("临时目标不能为空\n")
        sys.exit(1)
    st.setdefault("temps", []).append({"text": text, "done": False})
    _save(st)
    sys.stdout.write("TEMP_ADD " + text + "\n")


def _done_temp(key):
    st = _load()
    temps = (st or {}).get("temps") or []
    key = (key or "").strip()
    if not temps:
        sys.stderr.write("当前没有临时目标\n")
        sys.exit(1)
    hit = next((t for t in temps if not t.get("done") and t["text"] == key), None)
    if hit is None:
        hit = next((t for t in temps if not t.get("done") and key in t["text"]), None)
    if hit is None:
        sys.stderr.write("没找到未划掉的临时目标：%s\n" % key)
        sys.exit(1)
    hit["done"] = True
    _save(st)
    sys.stdout.write("TEMP_DONE " + hit["text"] + "\n")


def _deny():
    out = {
        "decision": "block",
        "reason": DENY_MSG,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": DENY_MSG,
        },
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stderr.write(DENY_MSG + "\n")
    sys.exit(2)


def _is_goal_cmd(cmd):
    return "goal_gate.py" in str(cmd or "")


def _is_mem_read(tool, inp):
    if tool in ("DeferExecuteTool", "deferred_tool", "DeferExecute"):
        for key in ("toolName", "toolname", "tool_name", "toolNames", "tool_names"):
            v = inp.get(key)
            if isinstance(v, str) and v.startswith("mcp__openmem__mh_"):
                return True
            if isinstance(v, list) and any(str(x).startswith("mcp__openmem__mh_") for x in v):
                return True
    return False


def hook_mode(payload):
    ev = str(payload.get("hook_event_name") or payload.get("event") or "")

    if ev in ("UserPromptSubmit", "user_prompt_submit"):
        # 🔴 2026-11-26 老大令「所有章一轮一次，插话不用重新获取章」：
        # 只有本会话还没落过合格目标章时才注入提示；已有章（插话/追问/确认）直接放行，
        # 绝不清章。清章只发生在新会话第一次见到用户消息（无任何章）时。
        if _valid(_load()):
            sys.exit(0)
        ctx = (
            "【G0 目标闸】本会话还没落目标。动手前办三件："
            "① 总目标——从老大这一轮的话里提取唯一真正要的结果（原话，不写死、不累积、"
            "不把每句话都当目标）；"
            "② 分级目标——为总目标拆子目标，每条写清「怎么服务总目标」，说不出的不许落；"
            "③ 简短汇报 --brief——大白话三五句、%d 字以内说清你要什么，超长按一坨大屎拒。"
            "理解不了就用提问的方式问（AskUserQuestion），别自己臆测着干。"
            "跑 python C:/D/opt/openmem/hooks/goal_gate.py --set --goal \"<总目标原话>\" "
            "--sub \"<子目标>|怎么服务总目标\" [--sub ...] [--temp \"<零碎指令>\"] "
            "--brief \"<大白话三五句>\" 落章。"
            "每个动手动作都要能答出「这步为了哪条分级目标、那条怎么服务总目标」，答不出就别做。"
            "老大扫一眼理解对不对。"
        ) % MAX_BRIEF
        sys.stdout.write(json.dumps({
            "decision": "allow",
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": ctx,
            },
        }, ensure_ascii=False))
        sys.exit(0)

    if ev not in ("PreToolUse", "pre_tool_use"):
        sys.exit(0)

    tool = str(payload.get("tool_name") or payload.get("tool") or "")
    inp = payload.get("tool_input") or {}

    if tool in READ_ONLY or _is_mem_read(tool, inp):
        sys.exit(0)
    if _is_goal_cmd(inp.get("command") or inp.get("cmd") or inp.get("script") or ""):
        sys.exit(0)

    if _valid(_load()):
        sys.exit(0)

    _deny()


def main():
    args = sys.argv[1:]
    if args and args[0] in ("--set", "-s"):
        def vals(flag):
            out = []
            i = 0
            while i < len(args):
                if args[i] == flag and i + 1 < len(args):
                    out.append(args[i + 1])
                    i += 2
                else:
                    i += 1
            return out
        goal = ""
        if "--goal" in args:
            i = args.index("--goal")
            if i + 1 < len(args):
                goal = args[i + 1]
        brief = ""
        if "--brief" in args:
            i = args.index("--brief")
            if i + 1 < len(args):
                brief = args[i + 1]
        _set(goal, vals("--sub"), vals("--temp"), brief)
        return
    if args and args[0] in ("--add-temp", "-t"):
        _add_temp(args[1] if len(args) > 1 else "")
        return
    if args and args[0] in ("--done", "-d"):
        _done_temp(args[1] if len(args) > 1 else "")
        return

    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except Exception:
        payload = {}
    hook_mode(payload)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
