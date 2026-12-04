#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
闸门 R10（2026-11-26 老大令，P0）：禁云端 ASR，只走本地。

背景：本机有本地 ASR（C:/D/opt/asr-service/vad-transcribe.mjs，sherpa-onnx）。
此前多次误用云端 AudioTranscribe（按次计费花积分 + 次次弹窗问老大），老大暴怒。

拦截范围（PreToolUse，matcher=*）：
  - 直接调用工具 AudioTranscribe / 任何名字含 transcribe/speech-to-text/asr 的云端工具
  - DeferExecuteTool 里 toolName = AudioTranscribe（或同类云端转写）
放行：
  - 本地 vad-transcribe.mjs / asr-polish.mjs / nssm asr 服务
  - 纯文本里提到 asr 字样（不拦）
"""
import json
import sys

# 云端转写工具名（精确 + 模式）
CLOUD_ASR_EXACT = {
    "AudioTranscribe",
    "audio_transcribe",
    "whisper",
    "openai_whisper",
    "speech_to_text",
    "speech-to-text",
}
# 这些工具名里出现即视为云端转写（大小写不敏感）
CLOUD_ASR_PAT = ("transcribe", "speech_to_text", "speech-to-text", "asr_cloud", "cloud_asr")
# 本地实现的合法工具/脚本（放行白名单）
LOCAL_OK = ("vad-transcribe", "asr-polish", "asr-service", "sherpa-onnx", "sherpa_onnx")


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


def _is_cloud_asr_tool(name: str) -> bool:
    if not name:
        return False
    n = str(name).strip()
    if n in CLOUD_ASR_EXACT:
        return True
    low = n.lower()
    return any(p in low for p in CLOUD_ASR_PAT)


def main() -> None:
    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except Exception:
        sys.exit(0)

    event = str(payload.get("hook_event_name") or payload.get("event") or "")
    if event not in ("PreToolUse", "pre_tool_use"):
        sys.exit(0)

    tool = str(payload.get("tool_name") or payload.get("tool") or "")
    inp = payload.get("tool_input") or {}

    # 1) 直接调用云端 ASR 工具
    if _is_cloud_asr_tool(tool):
        _deny(
            "【闸门R10·P0】禁云端 ASR。本机有本地转写 "
            "C:/D/opt/asr-service/vad-transcribe.mjs（sherpa-onnx），一律用本地。\n"
            "云端 AudioTranscribe 按次计费花积分 + 次次弹窗问老大，2026-11-26 已明令禁止。"
        )

    # 2) DeferExecuteTool 间接调用：toolName / tool_names 里带云端 ASR
    if tool in ("DeferExecuteTool", "deferred_tool", "DeferExecute"):
        names = []
        for key in ("toolName", "toolname", "tool_name", "toolNames", "tool_names"):
            v = inp.get(key)
            if isinstance(v, str):
                names.append(v)
            elif isinstance(v, list):
                names += [str(x) for x in v]
        for nm in names:
            if _is_cloud_asr_tool(nm):
                _deny(
                    "【闸门R10·P0】DeferExecuteTool 不许调云端 ASR（%s）。本地转写用 "
                    "C:/D/opt/asr-service/vad-transcribe.mjs。" % nm
                )

    sys.exit(0)


if __name__ == "__main__":
    main()
