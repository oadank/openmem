# -*- coding: utf-8 -*-
"""测试素材必须来自画布资产与 build-ep 提示词。"""
import sys, os, json, re, glob

ROOT = os.environ.get("CANVAS_ASSET_ROOT") or ("C:" + os.sep + "D" + os.sep + "\u6f2b\u5267")
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
GEN_HINT = re.compile(r"/prompt\b|KSampler|MiniMaxH3|MiniMax-H3|/v1/images|/v1/videos", re.I)
IMG_REF = re.compile(r"[\"']([^\"'\n]*?\.(?:png|jpg|jpeg|webp|bmp))[\"']", re.I)
PROMPT_REF = re.compile(r"[\"']prompt[\"']\s*:\s*[\"']((?:[^\"'\\]|\\.){10,4000})[\"']", re.I)

MSG = ("【闸门·测试素材必须来自画布】{what}。老大原话：「不能用自己的写的狗屎垃圾，必须用画布里存在的」。"
       "资产图从项目画布已挂的图 / _公共素材里挑，提示词从 build-ep/第N集/<段>.txt 正文取。")


def _deny(msg):
    print(json.dumps({"decision": "block", "reason": msg}, ensure_ascii=False))
    sys.exit(2)


def _canvas_assets():
    """白名单 = 画布 json 引用 ∪ 项目 assets 目录（实时） ∪ _公共素材。每次现扫，不缓存。"""
    names = set()
    for pat in ("*/画布*.json", "*/*/画布*.json"):
        for f in glob.glob(os.path.join(ROOT, pat)):
            try:
                txt = open(f, "r", encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            for m in IMG_REF.finditer(txt):
                names.add(os.path.basename(m.group(1).replace("\\\\", "/")))
    # 画布出图/导入的图都落在 <项目>/assets/<nodeId>/ 下，这是实时真源
    for f in glob.glob(os.path.join(ROOT, "*", "assets", "**", "*"), recursive=True):
        if f.lower().endswith(IMG_EXT):
            names.add(os.path.basename(f))
    pub = os.path.join(ROOT, "_公共素材")
    if os.path.isdir(pub):
        for f in glob.glob(os.path.join(pub, "**", "*"), recursive=True):
            if f.lower().endswith(IMG_EXT):
                names.add(os.path.basename(f))
    return names


def _canvas_prompts():
    buf = []
    for f in glob.glob(os.path.join(ROOT, "*", "build-ep", "**", "*.txt"), recursive=True):
        try:
            buf.append(re.sub(r"\s+", "", open(f, "r", encoding="utf-8", errors="replace").read()))
        except Exception:
            continue
    return buf


def _covered(prompt, corpus, need=20):
    p = re.sub(r"\s+", "", prompt)
    if len(p) < need:
        return False
    for txt in corpus:
        for i in range(0, max(1, len(p) - need + 1), 10):
            chunk = p[i:i + need]
            if len(re.findall(r"[\u4e00-\u9fff]", chunk)) >= need - 4 and chunk in txt:
                return True
    return False


def check(blob):
    """返回问题列表（空 = 通过）。"""
    if not GEN_HINT.search(blob):
        return []
    problems = []
    imgs = [os.path.basename(m.group(1).replace("\\\\", "/")) for m in IMG_REF.finditer(blob)]
    if imgs:
        allowed = _canvas_assets()
        bad = sorted({i for i in imgs if i not in allowed})
        if bad and allowed:
            problems.append("图片不在画布资产里：%s" % "、".join(bad[:5]))
    corpus = _canvas_prompts()
    prompts = [m.group(1) for m in PROMPT_REF.finditer(blob)]
    if prompts and corpus:
        badp = [p for p in prompts if not _covered(p, corpus)]
        if badp:
            problems.append("提示词不是画布里的词：" + re.sub(r"\s+", "", badp[0])[:40] + "…")
    return problems


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    d = json.loads(raw)
    tool = d.get("tool_name") or ""
    if tool not in ("Bash", "PowerShell"):
        return
    cmd = (d.get("tool_input") or {}).get("command") or ""
    if not isinstance(cmd, str):
        return
    blob = cmd
    for p in re.findall(r"python3?\S*\s+([^\s|;&]+\.py)", cmd, re.I):
        cand = p if os.path.isabs(p) else os.path.join(os.getcwd(), p)
        if not os.path.isfile(cand):
            alt = os.path.join(os.environ.get("TEMP", "/tmp"), os.path.basename(p))
            cand = alt if os.path.isfile(alt) else cand
        try:
            if os.path.isfile(cand):
                blob += "\n" + open(cand, "r", encoding="utf-8", errors="replace").read()
        except Exception:
            pass
    probs = check(blob)
    if probs:
        _deny(MSG.format(what="；".join(probs)))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)
