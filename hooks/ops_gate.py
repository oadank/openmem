#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""乱跑闸门（2026-11-25 老大令：「今天骂过的问题，没做成闸门的全部做成闸门」）

PreToolUse(Bash/PowerShell) 文本级硬拦，覆盖今天实际被骂、但还没进闸门的错：
R1 修复/放大必须带时间范围          ← 全片 396 帧乱修、只修点名段
R2 远程批处理必须走统一 driver      ← 漏抽帧 frames:0 白等
R3 出片/放大提交前必须先 validate   ← 词打架、LoadImage 没写回连败 3 次
R4 全片无差别修复脚本名直接禁        ← 同上
R5 同一命令失败重试 ≥3 次直接禁      ← 不修根因、反复空手重试
R6 长视频（>12s）提交必须显式 --long ← 跑 15.3s 长片浪费老大时间
R7 素材引用必须带时长/尺寸探针      ← 拿射箭片去放大（素材拿错）
R10 手工拼 prompt 提交必须过字段校验 ← SaveVideo 少 format 白等 11 分钟（2026-11-27）
R11 参考图出片必须显式写模型名      ← 2026-12-02 老大改回默认 pika，要修脸才手动 director-f
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

HOOKDIR = os.path.dirname(os.path.abspath(__file__))
LOGF = os.path.join(HOOKDIR, "hook_runs.log")
TMP = r"C:/Users/oadan/AppData/Local/Temp"


def _sid(p: dict) -> str:
    raw = str(p.get("session_id") or p.get("sessionId") or "-")
    return "".join(c for c in raw if c.isalnum() or c in "-_")[:64] or "-"


def _log(msg: str) -> None:
    try:
        with open(LOGF, "a", encoding="utf-8") as f:
            f.write("%s OPS %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _deny(msg: str) -> None:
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


def _retry_count(sid: str, cmd: str) -> int:
    """同一会话里同一条命令出现过几次（判 R5 反复空手重试）。"""
    p = os.path.join(TMP, "ops_cmd.%s.json" % sid)
    key = re.sub(r"\s+", " ", cmd.strip())[:300]
    try:
        d = json.load(open(p, encoding="utf-8")) if os.path.isfile(p) else {}
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    n = int(d.get(key, 0)) + 1
    d[key] = n
    # 只留最近 60 条，防膨胀
    if len(d) > 60:
        for k in list(d)[:-60]:
            d.pop(k, None)
    try:
        json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    return n


def main() -> None:
    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except Exception:
        sys.exit(0)

    sid = _sid(payload)
    event = str(payload.get("hook_event_name") or payload.get("event") or "")
    if event == "UserPromptSubmit" or event == "user_prompt_submit":
        try:
            os.remove(os.path.join(TMP, "ops_cmd.%s.json" % sid))
        except OSError:
            pass
        sys.exit(0)

    tool = str(payload.get("tool_name") or payload.get("tool") or "")
    if tool not in ("Bash", "PowerShell"):
        sys.exit(0)
    inp = payload.get("tool_input") or {}
    cmd = str(inp.get("command") or "")
    if not cmd:
        sys.exit(0)

    # ---------- R4 全片无差别修复 ----------
    if re.search(r"\b(fix_all|fix_full|fixfull|full_fix|fix_everything)\b", cmd):
        _log("DENY R4 full-media fix")
        _deny(
            "【乱跑闸门R4】全片无差别修复被禁。要修哪一段必须显式给时间范围"
            "（-ss 2.81 -t 7.5 或 --range 2.81-10.32）。老大 2026-11-25 定：只修他点名的段。"
        )

    # ---------- R7 🔴 只修脸：禁止跑"连背景一起重画"的修脸脚本（2026-11-25 P0） ----------
    if re.search(r"python[0-9.]*\s+\S*(wb_cf\w*|face_fix(?!_only)|facefix|codeformer)\w*\.py", cmd, re.I):
        _log("DENY R7 whole-image fix script")
        _deny(
            "【乱跑闸门R7·P0】只准修脸，禁止跑会把背景一起重画的修脸脚本。\n"
            "老大 2026-11-25 原话：「本来就是只修复脸部，你给我整个图片全部修复？」\n"
            "必须用 face_only_fix.py（background_enhance=False，只裁脸框修脸、背景零改动），"
            "要自己写就必须显式带 --face-only。"
        )
    if re.search(r"(inference_app|codeformer)", cmd, re.I) and "background_enhance" in cmd:
        if not re.search(r"background_enhance\s*=\s*False", cmd):
            _log("DENY R7 background_enhance True")
            _deny(
                "【乱跑闸门R7·P0】background_enhance 必须为 False —— 只修脸，背景一个像素都不许动。"
            )

    # ---------- R1 修复/放大必须带时间范围（只看"真起跑"：启动修复脚本 or 提交放大接口） ----------
    r1_launch = bool(re.search(
        r"(python[0-9.]*\s+\S*(fix|codeformer|upscale|refine|restore)\w*\.py|/v1/upscale)", cmd, re.I))
    # ---------- R8 起跑修复/放大前必须先 ffprobe 探针（防拿错素材） ----------
    if r1_launch and "ffprobe" not in cmd:
        _log("DENY R8 no probe")
        _deny(
            "【乱跑闸门R8·P0】起跑修复/放大前必须先 ffprobe 探一眼素材（时长+尺寸），"
            "并把探针放在同一条命令里。\n"
            "老大 2026-11-25 事故：拿射箭片去放大、拿上楼梯片当下楼梯片 —— 都是没对素材就开跑。"
            "注意：只准修脸，背景零改动（R7）。"
        )
    # face_only_fix 从已切好的 frames 目录读，范围在上游 ffmpeg 已定，R1 豁免
    if r1_launch and not re.search(r"face_only_fix", cmd, re.I):
        if not re.search(r"(--range|--seg|-ss\s+\d|\s-t\s+\d|--start|--end)", cmd):
            _log("DENY R1 no range")
            _deny(
                "【乱跑闸门R1】修复/放大必须指定时间范围（-ss/-t 或 --range），禁止全片无范围跑。"
                "先确认老大点名要修的段落再跑。"
            )

    # ---------- R9 🔴 先出样张对比再全量跑（2026-11-25 20:25 老大令） ----------
    if r1_launch and "sample" not in cmd and not re.search(r"sample", cmd, re.I):
        _log("DENY R9 no sample-first")
        _deny(
            "【乱跑闸门R9·P0】修复/放大先跑几张样张对比给老大看，确认有效果再全量。"
            "没效果立即停。起跑全量前必须在命令里声明 --sample-first。"
        )

    # ---------- R2 远程批处理必须走统一 driver ----------
    if "nohup" in cmd and ".py" in cmd:
        if not re.search(r"(driver|run_remote|validate_and_run)", cmd):
            _log("DENY R2 raw nohup")
            _deny(
                "【乱跑闸门R2】远程批处理必须走统一 driver（起跑前校验：输入帧数>0、进程存活、产物递增）。"
                "今天漏抽帧导致 frames:0 白等一轮——校验不许省。"
            )

    # ---------- R3 提交前必须 validate（只针对生视频提交；放大归 R1 管） ----------
    if re.search(r"(:8000/prompt|:8090/video)", cmd):
        if "validate" not in cmd:
            _log("DENY R3 no validate")
            _deny(
                "【乱跑闸门R3】提交前必须先跑 validate_payload.py（查词一致性 / 参考图参数 / 时长区间），"
                "并把校验结果带进同一条命令。今天词打架 + LoadImage 没写回连败 3 次就是这么来的。"
            )
        # ---------- R10 手工拼的 prompt.json 必须过 schema 必填校验（2026-11-27） ----------
        # 事故：SaveVideo 少传 format（新版 io.Schema 必填），Director 白跑 11 分钟到存盘才炸。
        # 只查业务字段的 validate_payload 抓不住 → 必须再过 validate_prompt.py。
        if re.search(r"--data-binary\s+@\S+\.json|fr_r2v_prompt\.json", cmd):
            if not re.search(r"validate_prompt\.py", cmd):
                _log("DENY R10 no schema validate")
                _deny(
                    "【乱跑闸门R10·P0】手工拼的 prompt.json 直连 :8000/prompt 前，"
                    "必须先跑 C:/D/opt/comfyui/validate_prompt.py <prompt.json> 查节点 schema 必填参数，"
                    "并把结果带进同一条命令。\n"
                    "2026-11-27 事故：SaveVideo 缺 format（新版必填），Director 跑满 11 分钟到存盘才报错，"
                    "白烧一轮。只查业务字段的 validate_payload 抓不住这个。"
                )

    # ---------- R11 参考图/锁人物出片必须显式写模型名（2026-12-02 老大改口径） ----------
    # 老口径（2026-11-29）：默认 director-f，强制显式写名防误用 960×544 小脸片。
    # 新口径（2026-12-02）：两条路已统一 1728×960、可混剪；默认改回 pika（h3-ref-video），
    #   只在需要高清修脸时手动转 director-f。闸门只要求「显式写模型名」留痕，两条路都放行。
    video_submit = bool(re.search(r"(/v1/videos|/video\b|gen_video_ref2v)", cmd))
    ref_intent = bool(re.search(
        r"(ref_images|refs\b|mode\s*[:=]\s*['\"]?ref|<Picture\s*\d|gen_video_ref2v|h3-ref-video)",
        cmd, re.I))
    model_named = bool(re.search(r"(director-f|导演台精修|导演台|h3-ref-video|pika)", cmd, re.I))
    if video_submit and ref_intent and not model_named:
        # 视频放大 / 图放大走同一个 /v1/videos 端点，但不是出片，放行
        if not re.search(r"(relayvsr|/v1/upscale)", cmd, re.I):
            _log("DENY R11 ref video no explicit model")
            _deny(
                "【乱跑闸门R11】参考图出片必须显式写模型名（2026-12-02 老大改口径）。\n"
                "默认走 pika：model='h3-ref-video'（两条路已统一 1728×960，快 311s）；"
                "需要高清修脸时才手动转 model='director-f'（导演台精修，328s）。\n"
                "改法：请求体写明 model + ref_images(1~4张) + prompt 分镜词 + duration。"
                "文生/首尾帧仍用 h3-video。"
            )

    # ---------- R12 作者工作流/模型复制必须先预检（2026-12-02 老大定） ----------
    author_submit = bool(re.search(
        r"(submit_author_workflow\.py|/prompt\b.*author|author.*(/prompt|submit_author))",
        cmd, re.I))
    if author_submit and "workflow_preflight.py" not in cmd:
        _log("DENY R12 author workflow without preflight")
        _deny(
            "【乱跑闸门R12·P0】作者工作流提交前必须先跑 workflow_preflight.py。\n"
            "要查：模型精确枚举名 / 参考图是否存在 / refs-manifest / 同名模型歧义 / 是否要求二采。\n"
            "预检不过不许提交；预检通过后把结果和提交放在同一条命令里。"
        )
    model_copy = bool(re.search(
        r"(?i)\b(copy|xcopy|cp|move|mv|robocopy)\b.*(diffusion_models|latent_upscale_models|text_encoders|(^|[\\/])vae([\\/]|$)|models[\\/]loras)",
        cmd))
    if model_copy and "model_inventory.py" not in cmd and "--approved-copy" not in cmd:
        _log("DENY R12 model copy without inventory")
        _deny(
            "【乱跑闸门R12·P0】往 models 复制/移动模型前必须先跑 model_inventory.py 查全盘同名文件。\n"
            "不能看到顶层没有就重下或复制；同名同大小已在别处就直接用现成路径。"
            "确认要复制时显式带 --approved-copy。"
        )

    # ---------- R6 长视频必须显式声明 ----------
    m = re.search(r"duration[\"']?\s*[:=]\s*(\d+(?:\.\d+)?)", cmd)
    if m and float(m.group(1)) > 12 and "--long" not in cmd:
        _log("DENY R6 long clip %.1f" % float(m.group(1)))
        _deny(
            "【乱跑闸门R6】要生成 %.1f 秒长片必须先报方案并显式带 --long（老大时间成本由他定）。"
            "今天跑 15.3 秒长片浪费一轮就是他拍桌的原因。" % float(m.group(1))
        )

    # ---------- R5 同一命令反复重试（只拦"有动作"的命令；纯查询/轮询豁免） ----------
    aggressive = bool(re.search(r"(nohup|curl\s+-X\s+POST|ffmpeg\s+-y|\brm\s|\bmv\s|/prompt|/video|/upload|>\s*\S+\.(mp4|png|json|log))", cmd))
    if aggressive:
        n = _retry_count(sid, cmd)
        if n >= 3:
            _log("DENY R5 retry x%d" % n)
            _deny(
                "【乱跑闸门R5】同一条命令已执行 %d 次，被禁。失败两次就该停手找根因（读日志 / 核对参数 / 写回文件），"
                "不许第三次接着原样重试。" % n
            )

    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        sys.stderr.write("ops_gate error: %s\n" % e)
        sys.exit(0)