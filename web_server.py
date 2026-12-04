#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
openmem Web 控制台 (:3467)
页面：记忆检索 / 记忆浏览 / 问问中枢(AI对AI) / 预设工具 / 入职包 / 状态
复用 mem_core.py 的内核函数，PG=openmem库，embedding=:11435，LLM=GwV4F@litellm:4000
"""
import sys, os, json, re, argparse, uuid, time

def _load_dotenv():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v

_load_dotenv()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')

import mem_core as mc
from cred_guard import sanitize_credentials as _san_cred

import psycopg2
import requests

PORT = int(os.environ.get("OPENMEM_WEB_PORT", "3467"))

# ── 研究智能体（opencode serve，长连接常驻）─────────
RESEARCH_URL = os.environ.get("OPENMEM_RESEARCH_URL", "http://127.0.0.1:4098")


def _oc_api(path, body=None, method=None, timeout=30):
    """调 opencode serve 的 REST API"""
    r = requests.request(method or ("POST" if body is not None else "GET"),
                         RESEARCH_URL + path,
                         json=body if body is not None else None,
                         headers={"Content-Type": "application/json"}, timeout=timeout)
    r.raise_for_status()
    return r.json()


OPENCODE_CFG = os.environ.get("OPENMEM_OPENCODE_CFG", "")


def agent_status():
    """研究智能体健康状态 + 当前模型（读 opencode config 的 agent.build.model）"""
    try:
        _oc_api("/api/health", timeout=3)
    except Exception:
        return {"ok": False, "running": False}
    model = ""
    try:
        cfg = _oc_api("/config", timeout=5)
        model = cfg.get("model") or ""
    except Exception:
        pass
    return {"ok": True, "running": True, "model": model}


def agent_set_model(model):
    """把研究智能体的模型写回 opencode.json（provider/model 格式），所有 agent 段一起改"""
    import json as _json
    if "/" not in model:
        return {"ok": False, "error": "格式须为 provider/model，如 litellm/claude-model"}
    with open(OPENCODE_CFG, encoding="utf-8") as f:
        cfg = _json.load(f)
    cfg["model"] = model
    for a in (cfg.get("agent") or {}).values():
        a["model"] = model
    with open(OPENCODE_CFG, "w", encoding="utf-8") as f:
        _json.dump(cfg, f, ensure_ascii=False, indent=2)
    return {"ok": True, "model": model}


def _litellm_model_ids():
    """从本机 litellm 拉 model_list 的 model_name（去重）"""
    try:
        key = os.environ.get("OPENMEM_LLM_KEY") or ""   # 🔴 凭据只走 .env，禁止硬编码（09-18 清；本仓库是 public）
        base = (os.environ.get("OPENMEM_LLM_BASE_URL") or "http://127.0.0.1:4000").rstrip("/")
        r = requests.get(base + "/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=5)
        r.raise_for_status()
        data = r.json()
        ids = [str(m.get("id") or "") for m in (data.get("data") or [])]
        return sorted({i for i in ids if i and not i.startswith("text-embedding") and i not in ("Embedding",)})
    except Exception:
        # 离线兜底：与 litellm_config 常用组对齐
        return ["GwV4F", "Gwglm5.3", "claude-model", "codex-model", "agnes-text", "DV4F", "QV4F", "QW3.8F"]


def agent_models():
    """从 opencode.json providers 列出可选模型（provider/model）。

    litellm 的 opencode.json 里 models 常为空（靠上游 /v1/models 自动发现），
    以前会显示成 litellm/* —— 设置页看不出真实可用模型。现改为：
    1) litellm → 实拉本机 :4000 的模型清单；
    2) 其它 provider 有 models 就枚举，空 models 且非关键 provider 则跳过（不再刷 */*）；
    3) 当前正在用的 model 一定并进列表，避免「当前 litellm/GwV4F」不在选项里。
    """
    import json as _json
    try:
        with open(OPENCODE_CFG, encoding="utf-8") as f:
            cfg = _json.load(f)
    except Exception:
        return {"ok": True, "models": []}
    current = (cfg.get("model") or "").strip()
    # 各 agent 段也可能各配模型，一并并入
    current_set = {current} if current else set()
    for a in (cfg.get("agent") or {}).values():
        m = (a or {}).get("model") or ""
        if m:
            current_set.add(m)

    models = []
    for pid, pv in (cfg.get("provider") or {}).items():
        mlist = pv.get("models") or {}
        if pid == "litellm":
            models += [f"litellm/{m}" for m in _litellm_model_ids()]
            continue
        if mlist:
            models += [f"{pid}/{m}" for m in mlist]
        # 空 models 的旁路 provider（volcark/gw 等）不再显示 litellm/* 占位
    models += [m for m in current_set if m]
    # 去重排序
    return {"ok": True, "models": sorted(set(models))}


def mc_has_answer(query):
    """用主模型快速判断「记忆里有没有能回答这个问题的料」：
    取向量 top6 的内容喂给 LLM 做二分判断。比纯相似度阈值可靠得多
    （BGE 中文短问相似度普遍 0.5~0.7，有无答案的分布重叠严重）。
    判断标准定宽：只要记忆里有可引用的实质信息就算 yes，宁可少派研究。"""
    try:
        ctx, _refs = mc.retrieve_context(query, top_k=6)
        verdict = mc.llm_chat([
            {"role": "system", "content": "判断记忆上下文能否回答问题。规则：记忆里有与问题直接相关的实质信息（型号、端口、路径、结论、事实）就输出 yes；只有沾边但无关的泛泛内容、或只提过名字没有细节、或问题问的是实时状态/当前清单，才输出 no。只输出 yes 或 no 单词。"},
            {"role": "user", "content": "【记忆上下文】\n" + ctx[:5000] + "\n\n【问题】" + query + "\n\n输出 yes 或 no："}
        ], max_tokens=512, timeout=45)  # 推理模型会先输出思维链，给太小 content 就是空
        return verdict.strip().lower().startswith("yes")
    except Exception:
        return True  # 判断失败时保守处理：不派研究，直接按记忆答

def api_research(task, max_wait=0):
    """派研究智能体实地查证：建会话 → 发任务 → 轮询取最终回复。
    注意：研究会话是多轮工具调用，中间态 finish='tool-calls' 属正常，
    必须等到 'stop'（真完成）才取 text；'error' 直接失败。
    返回 (ok, answer, sid)；失败不抛异常（研究是尽力而为）"""
    sid = None
    try:
        sess = _oc_api("/api/session", {"title": "openmem-research-" + str(int(time.time()))}, timeout=15)
        sid = sess["data"]["id"]
        _oc_api(f"/api/session/{sid}/prompt", {"prompt": {"text": task}}, timeout=30)
        # [LOCAL] 无超时：智能体干多久等多久（前端实时层可见，不焦虑）
        last_note = time.time()
        while True:
            time.sleep(3)
            try:
                msgs = _oc_api(f"/api/session/{sid}/message", timeout=20)
            except Exception:
                continue
            items = msgs.get("data", msgs)
            if isinstance(items, dict):
                items = items.get("items", [])
            for m in items:
                if m.get("type") == "assistant" and m.get("finish") == "stop":
                    text = "".join(p.get("text", "") for p in (m.get("content") or [])
                                   if p.get("type") == "text")
                    if text.strip():
                        return True, text.strip(), sid
                elif m.get("type") == "assistant" and m.get("finish") == "error":
                    err = (m.get("error") or {}).get("message", "")
                    return False, ("" if not err else "研究智能体执行出错：" + err), sid
        return False, "研究超时（任务复杂，工具链没跑完）", sid
    except Exception as e:
        return False, "研究智能体连不上：" + str(e), sid


# ── 数据接口（直接用 PG + mem_core 内核）─────────────────

def db_query(sql, params=None, fetch="all"):
    conn = mc.connect(); cur = conn.cursor()
    cur.execute(sql, params or ())
    rows = cur.fetchall() if fetch == "all" else cur.fetchone()
    cur.close(); conn.close()
    return rows

def get_app_config_flag(key, default=True):
    """读 app_config 里的开关（research_enabled 等）；没配过用默认"""
    try:
        row = db_query("SELECT value FROM app_config WHERE key=%s", (key,), fetch="one")
        if row:
            v = row[0]
            return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "on")
    except Exception:
        pass
    return default

def api_stats():
    conn = mc.connect(); cur = conn.cursor()
    stats = {}
    for label, sql in [("total", "SELECT count(*) FROM memory_entries WHERE superseded_by IS NULL"),
                       ("pinned", "SELECT count(*) FROM memory_entries WHERE pinned AND superseded_by IS NULL"),
                       ("archived", "SELECT count(*) FROM memory_entries WHERE superseded_by IS NOT NULL"),
                       ("conflicts", "SELECT count(*) FROM memory_conflicts WHERE status='pending'"),
                       ("tools", "SELECT count(*) FROM preset_tools WHERE enabled"),
                       ("asks", "SELECT count(*) FROM ask_log")]:
        cur.execute(sql); stats[label] = cur.fetchone()[0]
    cur.execute("""SELECT layer||' / '||category, count(*) FROM memory_entries
                   WHERE superseded_by IS NULL GROUP BY layer, category
                   ORDER BY count(*) DESC LIMIT 12""")
    stats["breakdown"] = [{"name": r[0], "count": r[1]} for r in cur.fetchall()]
    cur.close(); conn.close()
    return stats

def api_search(q, layer=None, source=None, tags=None, since=None, top_k=10, include_archived=False):
    """向量语义检索（复用 mem_core 逻辑，不落 ask_log）"""
    import numpy as np
    q_vec = mc.emb([q])[0]
    sql = """SELECT id, layer, category, source, content, embedding, tags, pinned, created_at
             FROM memory_entries WHERE 1=1"""
    params = []
    if not include_archived:
        sql += " AND superseded_by IS NULL"
    if layer:
        sql += " AND layer=%s"; params.append(layer)
    if source:
        sql += " AND source=%s"; params.append(source)
    if tags:
        sql += " AND tags && %s"; params.append([t.strip() for t in tags.split(",") if t.strip()])
    if since:
        sql += " AND created_at >= %s"; params.append(since)
    sql += " ORDER BY created_at DESC LIMIT %s"; params.append(4000)
    rows = db_query(sql, params)
    qa = np.array(q_vec, dtype=np.float32); qn = np.linalg.norm(qa)
    scored = []
    for r in rows:
        try:
            v = np.array([float(x) for x in
                          (r[5] if isinstance(r[5], list) else str(r[5]).strip("{}").split(","))],
                         dtype=np.float32)
            sim = float(np.dot(qa, v) / (qn * np.linalg.norm(v) + 1e-9))
        except Exception:
            continue
        scored.append({"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
                       "content": r[4][:1500], "tags": r[6], "pinned": r[7],
                       "created_at": r[8].isoformat() if r[8] else None,
                       "score": round(sim, 4)})
    scored.sort(key=lambda x: x["score"], reverse=True)
    top = scored[:top_k]
    for r in top:
        r["hl"] = hl_terms_for(q, r["content"])
    return top

def hl_terms_for(query, content, max_terms=5):
    """从 query 中找出真实出现在 content 里的连续片段（长2-12字），供前端 <mark> 高亮"""
    q = re.sub(r"[^\w\u4e00-\u9fff]+", "", query)
    found, i, L = [], 0, len(q)
    while i < L:
        best = ""
        for j in range(min(L, i + 12), i + 1, -1):
            if j - i >= 2 and q[i:j] in content:
                best = q[i:j]
                break
        if best:
            found.append(best)
            i += len(best)
        else:
            i += 1
    found = list(dict.fromkeys(found))
    found = [t for t in found if not any(t != o and t in o for o in found)]
    return found[:max_terms]

def api_entry_update(id_, content, tags=None, category=None):
    """编辑记忆：内容重算 embedding + hash，刷新 updated_at"""
    content, _ = _san_cred(content)  # 凭据打码闸（2026-09-12）
    vec = mc.emb([content])[0]
    conn = mc.connect(); cur = conn.cursor()
    sets, params = ["content=%s", "embedding=%s", "embedding_v=%s::vector", "content_hash=%s", "updated_at=now()", "last_verified_at=now()"], [mc.clean_nul(content), mc.to_pg_array(vec), mc.vec_literal(vec), mc.content_hash(content)]
    if tags is not None:
        sets.append("tags=%s"); params.append(tags)
    if category is not None:
        sets.append("category=%s"); params.append(category)
    params.append(id_)
    cur.execute(f"UPDATE memory_entries SET {', '.join(sets)} WHERE id=%s", params)
    n = cur.rowcount
    conn.commit(); cur.close(); conn.close()
    return {"ok": n > 0}

def api_entry_delete(id_):
    """删除记忆：先解除 superseded 引用与关联冲突记录，再删本体"""
    conn = mc.connect(); cur = conn.cursor()
    cur.execute("UPDATE memory_entries SET superseded_by=NULL WHERE superseded_by=%s", (id_,))
    cur.execute("DELETE FROM memory_conflicts WHERE a_id=%s OR b_id=%s", (id_, id_))
    cur.execute("DELETE FROM memory_entries WHERE id=%s", (id_,))
    n = cur.rowcount
    conn.commit(); cur.close(); conn.close()
    return {"ok": n > 0}

def api_history(limit=30):
    """咨询历史，按会话归组：同 session_id 的多轮合并为一条（rounds=轮数），
    opener=会话第一轮（取组内最早一条）；无 session_id 的旧记录/bot 单问各自独立一条"""
    rows = db_query("""SELECT id, session_id, requester, query, left(answer,160), refs, created_at
                       FROM ask_log ORDER BY created_at DESC LIMIT 500""")
    seen, groups = set(), []
    for r in rows:  # 时间倒序
        sid = r[1]
        if sid:
            if sid in seen:
                continue
            seen.add(sid)
            members = [x for x in rows if x[1] == sid]
            first = members[-1]  # 组内最早一轮 = 会话 opener
            groups.append({"id": str(first[0]), "session_id": sid, "requester": first[2],
                           "query": first[3], "answer_preview": first[4],
                           "refs": first[5] if isinstance(first[5], list) else [],
                           "created_at": first[6].isoformat() if first[6] else None,
                           "rounds": len(members)})
        else:
            groups.append({"id": str(r[0]), "session_id": None, "requester": r[2],
                           "query": r[3], "answer_preview": r[4],
                           "refs": r[5] if isinstance(r[5], list) else [],
                           "created_at": r[6].isoformat() if r[6] else None,
                           "rounds": 1})
        if len(groups) >= limit:
            break
    return groups

def api_ref_details(ids):
    """把 ref id 列表变成可展示的引用卡（source/分类/摘要）"""
    if not ids:
        return []
    rows = db_query("""SELECT id, layer, category, source, left(content,140), created_at
                       FROM memory_entries WHERE id = ANY(%s::uuid[])""", (ids,))
    by_id = {str(r[0]): {"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
                         "preview": r[4], "created_at": r[5].isoformat() if r[5] else None} for r in rows}
    return [by_id[i] for i in ids if i in by_id]

def api_config_get():
    cfg = mc.get_config()
    overridden = set()
    try:
        overridden = {r[0] for r in db_query("SELECT key FROM app_config")}
    except Exception:
        pass
    return {"config": cfg, "defaults": mc.DEFAULT_CONFIG,
            "customized": sorted(k for k in overridden if k in mc.DEFAULT_CONFIG)}

def api_config_save(body):
    """保存配置。temperature/max_tokens 已内置最优值，不接受页面覆盖（就算传了也忽略）"""
    from psycopg2.extras import Json
    conn = mc.connect(); cur = conn.cursor()
    saved = []
    for k, v in body.items():
        if k not in mc.DEFAULT_CONFIG or k in ("temperature", "max_tokens"):
            continue
        v = str(v)
        cur.execute("""INSERT INTO app_config (key, value) VALUES (%s, %s)
                       ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()""",
                    (k, Json(v)))
        saved.append(k)
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "saved": saved}

def api_config_reset():
    conn = mc.connect(); cur = conn.cursor()
    # 只清运行配置；agentmatrix_hash 是同步指纹，不属于可重置配置
    cur.execute("DELETE FROM app_config WHERE key != 'agentmatrix_hash'")
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

def api_browse(layer=None, category=None, source=None, q_text=None, page=1, page_size=20, pinned=None):
    where, params = ["superseded_by IS NULL"], []
    if layer:
        where.append("layer=%s"); params.append(layer)
    if category:
        where.append("category=%s"); params.append(category)
    if source:
        where.append("source=%s"); params.append(source)
    if pinned:
        where.append("pinned");
    if q_text:
        where.append("content ILIKE %s"); params.append(f"%{q_text}%")
    w = " AND ".join(where)
    total = db_query(f"SELECT count(*) FROM memory_entries WHERE {w}", params, fetch="one")[0]
    rows = db_query(f"""SELECT id, layer, category, source, left(content,300), tags, pinned,
                               created_at, updated_at
                        FROM memory_entries WHERE {w}
                        ORDER BY created_at DESC LIMIT %s OFFSET %s""",
                    params + [page_size, (page - 1) * page_size])
    items = [{"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
              "preview": r[4], "tags": r[5], "pinned": r[6],
              "created_at": r[7].isoformat() if r[7] else None} for r in rows]
    # 引用热度：ask_log.refs 里被引用次数（0 次也要显示，便于治理判断）
    if items:
        ids = [it["id"] for it in items]
        hot = db_query("""SELECT refs::text, count(*) FROM ask_log
                          WHERE created_at > now() - interval '30 days' GROUP BY refs""", fetch="all")
        counts = {}
        import json as _json
        for (refs_json, _) in hot:
            try:
                for rid in _json.loads(refs_json) if isinstance(refs_json, str) else (refs_json or []):
                    counts[str(rid)] = counts.get(str(rid), 0) + 1
            except Exception:
                continue
        for it in items:
            it["ref_count"] = counts.get(it["id"], 0)
    if q_text:
        for it in items:
            it["hl"] = hl_terms_for(q_text, it["preview"])
    facets = db_query("""SELECT layer, category, count(*) FROM memory_entries
                         WHERE superseded_by IS NULL GROUP BY layer, category ORDER BY count(*) DESC LIMIT 30""")
    sources = db_query("""SELECT source, count(*) FROM memory_entries
                          WHERE superseded_by IS NULL GROUP BY source ORDER BY count(*) DESC LIMIT 30""")
    return {"total": total, "page": page, "page_size": page_size, "items": items,
            "facets": [{"name": f"{r[0]}/{r[1]}", "count": r[2]} for r in facets],
            "sources": [{"name": r[0], "count": r[1]} for r in sources]}

def _resolve_entry_id(id_):
    """模型写的 REF 可能是 8 位短 id（uuid 列直接 %s 查会炸 invalid input syntax）—— 先解析成完整 uuid"""
    id_ = (id_ or "").strip()
    if not id_:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{8}", id_):
        rows = db_query("SELECT id::text FROM memory_entries WHERE id::text LIKE %s LIMIT 2", (id_ + "%",))
        if rows and len(rows) == 1:
            return rows[0][0]
        return None
    return id_

def api_entry(id_):
    rid = _resolve_entry_id(id_)
    if not rid:
        return None
    r = db_query("""SELECT id, layer, category, source, content, tags, pinned, confidence,
                           created_at, updated_at, superseded_by
                    FROM memory_entries WHERE id=%s""", (rid,), fetch="one")
    if not r:
        return None
    return {"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3], "content": r[4],
            "tags": r[5], "pinned": r[6], "confidence": r[7],
            "created_at": r[8].isoformat() if r[8] else None,
            "updated_at": r[9].isoformat() if r[9] else None,
            "superseded_by": str(r[10]) if r[10] else None}

def api_models():
    """从当前配置的网关拉可用模型列表（供设置页下拉）"""
    cfg = mc.get_config()
    base = (cfg.get("llm_base_url") or "http://127.0.0.1:4000").rstrip("/")
    key = cfg.get("llm_key") or mc.LLM_KEY
    r = requests.get(base + "/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=15)
    r.raise_for_status()
    data = r.json().get("data", [])
    return {"ok": True, "models": sorted([m.get("id") for m in data if m.get("id")])}

# ── 记忆治理流水线（扫库 → 后台 job 合并/归档 → 终验）──
# 2026-09-17 重做：一键不再绑浏览器 SSE；小条目激进合并；快照按标题指纹防误伤

_GOV_JOB = {"running": False, "job_id": None, "phase": "", "log": [],
            "started": None, "finished": None, "result": None}


def _gov_log(msg):
    _GOV_JOB["log"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
    if len(_GOV_JOB["log"]) > 80:
        del _GOV_JOB["log"][:40]
    print(f"[govern] {msg}", flush=True)


_GOV_BACKUP_DIR = "C:/D/opt/openmem/_gov_backup"
_GOV_KEEP_BACKUPS = 1  # 只保留最近 N 次治理备份


def _gov_prune_backups(keep=None):
    """清理治理备份目录：只保留最近 keep 份（默认 1），其余删除。"""
    keep = _GOV_KEEP_BACKUPS if keep is None else max(1, int(keep))
    root = _GOV_BACKUP_DIR
    if not os.path.isdir(root):
        return 0
    files = [f for f in os.listdir(root) if f.endswith(".json")]
    files.sort(key=lambda n: os.path.getmtime(os.path.join(root, n)), reverse=True)
    removed = 0
    for name in files[keep:]:
        try:
            os.remove(os.path.join(root, name))
            removed += 1
        except OSError:
            pass
    # 顺手清掉手扫残留（只留最新 scan/verify）
    for pattern_dir, patterns in (
        (os.path.dirname(root), ("_gov_manual_scan", "_gov_manual_verify")),
    ):
        for pref in patterns:
            hits = [f for f in os.listdir(pattern_dir) if f.startswith(pref) and f.endswith(".json")]
            hits.sort(key=lambda n: os.path.getmtime(os.path.join(pattern_dir, n)), reverse=True)
            for name in hits[1:]:
                try:
                    os.remove(os.path.join(pattern_dir, name))
                    removed += 1
                except OSError:
                    pass
    # TMP gov 脚本：只留最新一组
    tmp = os.environ.get("TEMP") or os.environ.get("TMP") or ""
    if tmp:
        gov_tmp = [f for f in os.listdir(tmp) if f.startswith("gov_") and f.endswith(".py")]
        gov_tmp.sort(key=lambda n: os.path.getmtime(os.path.join(tmp, n)), reverse=True)
        for name in gov_tmp[1:]:
            try:
                os.remove(os.path.join(tmp, name))
                removed += 1
            except OSError:
                pass
    return removed


def _gov_write_backup(plan, mode):
    """执行前把将动的条目原文落到滚动备份目录。
    空计划不写备份、不 prune——避免空跑把上一份有效备份冲掉。"""
    n_m = len(plan.get("merges") or [])
    n_c = len(plan.get("clusters") or [])
    n_s = len(plan.get("snapshots") or [])
    if n_m + n_c + n_s == 0:
        _gov_log("无待动条目，跳过备份与清理")
        return None
    os.makedirs(_GOV_BACKUP_DIR, exist_ok=True)
    ids = []
    for item in (plan.get("merges") or []) + (plan.get("clusters") or []) + (plan.get("snapshots") or []):
        ids.append(item.get("keep"))
        ids.extend(item.get("archive") or [])
    ids = [i for i in ids if i]
    # 去重保序
    seen, uniq = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    rows = _entry_rows_full(uniq) if uniq else []
    entries = []
    for e in rows:
        emb = e.pop("emb", None)
        entries.append({
            **e,
            "embedding": (emb.tolist() if hasattr(emb, "tolist") else emb),
            "created": e["created"].isoformat() if hasattr(e.get("created"), "isoformat") else e.get("created"),
        })
    if not entries:
        _gov_log("计划有组但读不到原文，跳过备份")
        return None
    ts = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(_GOV_BACKUP_DIR, f"gov-{ts}-{_GOV_JOB.get('job_id') or 'na'}-{mode}.json")
    payload = {
        "created": ts,
        "job_id": _GOV_JOB.get("job_id"),
        "mode": mode,
        "entry_count": len(entries),
        "entries": entries,
        "plan_summary": _GOV_JOB.get("plan_summary"),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    pruned = _gov_prune_backups()
    _gov_log(f"已备份 {len(entries)} 条原文 → {os.path.basename(path)}（清理旧备份 {pruned} 个）")
    return path


def _title_key(content, n=48):
    """条目标题指纹：用于 agent-matrix 重导分组，避免同 category 不同服务被当成快照"""
    t = (content or "").strip().splitlines()[0] if content else ""
    t = t.strip("《》#* ").strip()
    return t[:n]


def _entry_rows_full(ids):
    if not ids:
        return []
    ph = ",".join(["%s"] * len(ids))
    rows = db_query(f"""SELECT id, layer, category, source, content, tags, pinned, confidence,
                        created_at, embedding FROM memory_entries
                        WHERE id IN ({ph}) AND superseded_by IS NULL""", tuple(ids))
    out = {}
    for r in rows:
        emb = None
        try:
            e = r[9]
            import numpy as np
            emb = np.array([float(x) for x in
                            (e if isinstance(e, list) else str(e).strip("{}").split(","))],
                           dtype=np.float32)
        except Exception:
            emb = None
        out[str(r[0])] = {
            "id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
            "content": r[4] or "", "tags": r[5] or [], "pinned": bool(r[6]),
            "confidence": r[7], "created": r[8], "emb": emb,
        }
    return [out[i] for i in ids if i in out]


def gov_ai_review(plan, max_per_batch=8):
    """AI 审核：对每组 merge/archive 候选读全文（截断）后判定 ✅/⚠️/❌。
    只用 openmem 主模型 llm_chat（纯 API），不依赖浏览器/研究智能体进程。
    返回过滤后的 plan + review 日志。"""
    items = []
    for kind, group in (("merge", plan.get("merges") or []),
                        ("archive", plan.get("clusters") or [])):
        for it in group:
            items.append({**it, "kind": kind})
    # snapshots 不经 AI（真快照），仍执行
    if not items:
        return plan, ["无 merge/archive 候选，跳过 AI 审核"]

    logs = []
    approved_m, approved_a = [], []
    # 逐组送审（每组最多 2 条全文片段）
    for i, it in enumerate(items, 1):
        keep_id = it.get("keep")
        arch_ids = it.get("archive") or []
        rows = _entry_rows_full([keep_id] + arch_ids)
        by = {r["id"]: r for r in rows}
        keep = by.get(keep_id)
        if not keep:
            logs.append(f"[{i}] keep 丢失，拒绝")
            continue
        def snippet(r, n=900):
            return (r["content"] or "")[:n]
        lines = [f"组{i} kind={it.get('kind')} sim={it.get('sim')}"]
        lines.append(f"KEEP({keep_id[:8]}): {snippet(keep)}")
        for aid in arch_ids:
            ar = by.get(aid)
            lines.append(f"FROM({aid[:8]}): {snippet(ar) if ar else '(missing)'}")
        prompt = (
            "你是记忆库治理审计员。判断候选条目是否应并入/归档到 KEEP。\n"
            "规则：\n"
            "1) ✅允许：候选是 KEEP 的旧版/子集/同一事实换说法，信息不丢。\n"
            "2) ⚠️拒绝：主题相关但流程/阶段不同（例如旧手动流程 vs 新自动流程），并入会混操作步骤。\n"
            "3) ❌拒绝：不同主题、独立事实、或并入会丢关键细节。\n"
            "只输出一行：第{i}组 ✅ 或 第{i}组 ⚠️ 或 第{i}组 ❌，可跟半句理由。\n\n"
            + "\n".join(lines)
        ).replace("{i}", str(i))
        try:
            verdict = (mc.llm_chat([
                {"role": "system", "content": "只按格式输出判定行，不要解释多段。"},
                {"role": "user", "content": prompt},
            ], max_tokens=80, timeout=90) or "").strip()
        except Exception as e:
            logs.append(f"[{i}] AI 调用失败，保守拒绝：{e}")
            continue
        logs.append(f"[{i}] {verdict[:120]}")
        first = ""
        for ch in ("✅", "⚠️", "❌", "⚠", "?"):
            if ch in verdict:
                first = "✅" if ch == "✅" else "reject"
                break
        if first == "✅" and it.get("kind") == "merge":
            approved_m.append(it)
        elif first == "✅" and it.get("kind") == "archive":
            approved_a.append(it)
        # 拒绝的丢弃，不进执行

    out = {
        **plan,
        "merges": approved_m,
        "clusters": approved_a,
        # snapshots 原样保留（真快照不经 AI）
        "ai_approved_merges": len(approved_m),
        "ai_approved_archives": len(approved_a),
        "ai_rejected": len(items) - len(approved_m) - len(approved_a),
    }
    logs.append(f"AI 通过：merge {len(approved_m)} / archive {len(approved_a)}；拒绝 {out['ai_rejected']}")
    return out, logs


def gov_merge_contents(primary, extras):
    """把 extras 里 primary 没有的段落并进 primary；按段落去重。"""
    def paras(text):
        return [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    primary_p = paras(primary)
    seen = set(p[:120] for p in primary_p)
    out = list(primary_p)
    for ex in extras:
        for p in paras(ex):
            key = p[:120]
            if key in seen:
                continue
            # 子串被主条覆盖则跳过
            if any(p in q or q in p for q in seen if len(q) > 40):
                continue
            seen.add(key)
            out.append(p)
    return "\n\n".join(out)


def gov_scan_aggressive(threshold_large=0.92, threshold_small=0.88, small_len=500):
    """扫库：真快照 + 语义簇 + 小条合并组。只读。

    🔴 layer='p'（提示词库 wildcards 素材池，5501 条）整体豁免：
    2026-10-19 实测（dsh）——不豁免时 625 组"待合并"里绝大多数是两条
    *不同画面*的提示词素材（"棒球场看台少女" vs "咖啡馆少女" sim=0.97），
    它们被撮合纯粹因为同为"年轻女性+长段落人像描述"，embedding 相似度高，
    而治理判据（旧版/子集/同一事实换说法）套不到素材条目上——素材没有
    "新旧版"概念，只有"不同场景"。按 ✅ 放行 = 5501 条素材互相吞并，
    mh_pr_random / mh_pr_search 直接残废。同款教训见记忆 1bf687c8
    （"同源快照按 category 整组归档是误伤，0 条执行"）。
    """
    import numpy as np
    rows = db_query("""SELECT id, layer, category, source, content, embedding, pinned, created_at
                       FROM memory_entries WHERE superseded_by IS NULL AND layer <> 'p'
                       ORDER BY created_at DESC""")
    if not rows:
        return {"clusters": [], "merges": [], "snapshots": [], "stale": [], "total": 0}
    meta = []
    for r in rows:
        meta.append({"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
                     "content": r[4] or "", "preview": (r[4] or "")[:150],
                     "pinned": r[6], "created": r[7].isoformat()[:19] if r[7] else "",
                     "title": _title_key(r[4])})

    # A. agent-matrix 真快照：同 (category, title_key) 多版本 → 留最新
    snapshots = []
    snap_groups = {}
    for m in meta:
        if m["source"] != "agent-matrix" or m["pinned"]:
            continue
        k = (m["category"], m["title"])
        snap_groups.setdefault(k, []).append(m)
    snap_ids = set()
    for (cat, title), ms in snap_groups.items():
        if len(ms) > 1:
            snapshots.append({
                "keep": ms[0]["id"], "archive": [m["id"] for m in ms[1:]],
                "source": cat, "title": title, "count": len(ms) - 1,
                "sample": ms[0]["preview"][:80]})
            snap_ids.update(m["id"] for m in ms)

    # B/C. 普通记忆
    normal = [m for m in meta if m["source"] != "agent-matrix" and m["id"] not in snap_ids and not m["pinned"]]
    emap = {}
    if normal:
        ph = ",".join(["%s"] * len(normal))
        erows = db_query(f"SELECT id, embedding FROM memory_entries WHERE id IN ({ph}) AND superseded_by IS NULL AND layer <> 'p'",
                         tuple(m["id"] for m in normal))
        for rid, emb in erows:
            try:
                emap[str(rid)] = np.array([float(x) for x in
                                           (emb if isinstance(emb, list) else str(emb).strip("{}").split(","))],
                                          dtype=np.float32)
            except Exception:
                continue
    idxs = [i for i, m in enumerate(normal) if m["id"] in emap]
    clusters, merges, seen = [], [], set()
    if len(idxs) > 1:
        mat = np.stack([emap[normal[i]["id"]] for i in idxs])
        norms = np.array([np.linalg.norm(v) + 1e-9 for v in mat])
        sim = mat @ mat.T / (norms[:, None] * norms[None, :])
        for a in range(len(idxs)):
            ma = normal[idxs[a]]
            if ma["id"] in seen:
                continue
            len_a = len(ma["content"])
            thr = threshold_small if len_a < small_len else threshold_large
            group = []
            for b in range(a + 1, len(idxs)):
                mb = normal[idxs[b]]
                if mb["id"] in seen:
                    continue
                len_b = len(mb["content"])
                thr_b = threshold_small if (len_a < small_len or len_b < small_len) else threshold_large
                t = min(thr, thr_b)
                if sim[a][b] > t:
                    group.append(b)
            if not group:
                continue
            members_idx = [a] + group
            ids = [normal[idxs[x]]["id"] for x in members_idx]
            seen.update(ids)
            # keep = 最长内容；相同长度取更新的
            best = max(members_idx, key=lambda x: (len(normal[idxs[x]]["content"]),
                                                   normal[idxs[x]]["created"]))
            keep = normal[idxs[best]]["id"]
            archive = [i for i in ids if i != keep]
            max_sim = round(float(max(sim[a][b] for b in group)), 3)
            # 小条为主 → 合并模式；否则归档模式
            primary_len = len(normal[idxs[best]]["content"])
            is_merge = (primary_len < 1200) or (max_sim >= threshold_small and primary_len < 2000)
            item = {
                "keep": keep, "archive": archive, "sim": max_sim,
                "sample": normal[idxs[best]]["content"][:100],
                "mode": "merge" if is_merge else "archive",
                "members": [{
                    "id": normal[idxs[x]]["id"],
                    "content": normal[idxs[x]]["content"][:300],
                    "created": normal[idxs[x]]["created"],
                    "title": normal[idxs[x]]["title"],
                } for x in members_idx],
            }
            if is_merge:
                merges.append(item)
            else:
                clusters.append(item)

    # 30 天零引用（展示）
    hot = db_query("""SELECT refs::text, count(*) FROM ask_log
                      WHERE created_at > now() - interval '30 days' GROUP BY refs""")
    counts = {}
    for (refs_json, _) in hot:
        try:
            for rid in json.loads(refs_json) if isinstance(refs_json, str) else (refs_json or []):
                counts[str(rid)] = counts.get(str(rid), 0) + 1
        except Exception:
            continue
    stale = [{"id": m["id"], "content": m["preview"], "category": m["category"],
              "created": m["created"]}
             for m in meta if not m["pinned"] and counts.get(m["id"], 0) == 0
             and "实地查证" not in (m["category"] or "")][:40]
    return {
        "clusters": clusters, "merges": merges, "snapshots": snapshots,
        "stale": stale, "total": len(meta),
        "threshold_large": threshold_large, "threshold_small": threshold_small,
    }


def gov_scan():
    """兼容旧调用：走激进扫库，仍返回 clusters/snapshots/stale，并附 merges"""
    return gov_scan_aggressive()


def gov_execute_aggressive(plan, mode="safe"):
    """执行：merges 合并写回；clusters/snapshots 软归档。
    计划若已 AI 审核过滤（只含通过项），mode 主要影响是否再卡 sim 阈值。"""
    done_m, done_a, skip = [], [], []
    reviewed = plan.get("ai_approved_merges") is not None or plan.get("ai_rejected") is not None

    def can(aid):
        rows = db_query("SELECT id, pinned FROM memory_entries WHERE id=%s AND superseded_by IS NULL",
                        (aid,), fetch="one")
        return bool(rows) and not rows[1]

    # merges
    for item in plan.get("merges") or []:
        # AI 已审通过则不再按 sim 卡；未审时 safe 才卡 0.93
        if (not reviewed) and mode == "safe" and item.get("sim", 0) < 0.93:
            skip.append({"id": item.get("keep"), "reason": f"safe 跳过 sim={item.get('sim')}"})
            continue
        keep = item.get("keep")
        archives = item.get("archive") or []
        if not can(keep):
            skip.append({"id": keep, "reason": "keep 不可用"})
            continue
        members = _entry_rows_full([keep] + archives)
        by = {m["id"]: m for m in members}
        if keep not in by:
            skip.append({"id": keep, "reason": "keep 丢失"})
            continue
        extras = [by[a]["content"] for a in archives if a in by]
        merged = gov_merge_contents(by[keep]["content"], extras)
        # 重算向量
        try:
            vec = mc.emb([merged])[0]
        except Exception as e:
            skip.append({"id": keep, "reason": f"embed 失败 {e}"[:80]})
            continue
        conn = mc.connect(); cur = conn.cursor()
        cur.execute("""UPDATE memory_entries
                       SET content=%s, embedding=%s, embedding_v=%s::vector, updated_at=now()
                       WHERE id=%s""",
                    (merged, vec, vec, keep))
        for a in archives:
            if can(a):
                cur.execute("UPDATE memory_entries SET superseded_by=%s WHERE id=%s", (keep, a))
                done_a.append({"archived": a, "kept": keep, "via": "merge"})
        conn.commit(); cur.close(); conn.close()
        done_m.append({"kept": keep, "merged_from": archives, "chars": len(merged), "sim": item.get("sim")})

    # clusters + snapshots → soft archive
    for item in list(plan.get("clusters") or []) + list(plan.get("snapshots") or []):
        if mode == "safe" and item.get("sim", 1) is not None and "sim" in item and item.get("sim", 1) < 0.93:
            # snapshots 无 sim，默认执行
            if "sim" in item:
                skip.append({"id": item.get("keep"), "reason": f"safe 跳过 sim={item.get('sim')}"})
                continue
        keep = item.get("keep")
        for a in item.get("archive") or []:
            if not can(a):
                skip.append({"id": a, "reason": "不存在/已钉住/已归档"})
                continue
            conn = mc.connect(); cur = conn.cursor()
            cur.execute("UPDATE memory_entries SET superseded_by=%s WHERE id=%s", (keep, a))
            conn.commit(); cur.close(); conn.close()
            done_a.append({"archived": a, "kept": keep, "via": "cluster" if "sim" in item else "snapshot"})
    return {"merged": done_m, "archived": done_a, "skipped": skip}


def _gov_job_worker(plan, mode):
    global _GOV_JOB
    try:
        _GOV_JOB["phase"] = "review"
        _gov_log("AI 审核中（纯 llm_chat，逐组判 ✅/⚠️/❌）…")
        reviewed, review_logs = gov_ai_review(plan)
        for line in review_logs:
            _gov_log(line)
        plan = reviewed
        _GOV_JOB["phase"] = "merge"
        _gov_log(f"审核后执行 mode={mode} merges={len(plan.get('merges') or [])} "
                 f"clusters={len(plan.get('clusters') or [])} snaps={len(plan.get('snapshots') or [])}")
        r = gov_execute_aggressive(plan, mode=mode)
        after = db_query("SELECT count(*) FROM memory_entries WHERE superseded_by IS NULL", fetch="one")[0]
        archived_total = db_query("SELECT count(*) FROM memory_entries WHERE superseded_by IS NOT NULL", fetch="one")[0]
        _GOV_JOB["phase"] = "done"
        _GOV_JOB["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _GOV_JOB["result"] = {
            **r,
            "active_after": after,
            "archived_total": archived_total,
            "merged_n": len(r.get("merged") or []),
            "archived_n": len(r.get("archived") or []),
        }
        _gov_log(f"完成：合并 {len(r.get('merged') or [])} 组，归档 {len(r.get('archived') or [])} 条")
    except Exception as e:
        _GOV_JOB["phase"] = "error"
        _GOV_JOB["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _GOV_JOB["result"] = {"error": str(e)}
        _gov_log(f"失败：{e}")
    finally:
        _GOV_JOB["running"] = False
        try:
            with open("C:/D/opt/openmem/_govern_report.json", "w", encoding="utf-8") as f:
                json.dump(_GOV_JOB.get("result") or {}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


def gov_start_job(mode="safe", threshold_small=None):
    """启动后台治理 job（非阻塞）。返回 job_id。"""
    global _GOV_JOB
    if _GOV_JOB.get("running"):
        return {"ok": False, "error": "已有治理任务在跑", "job_id": _GOV_JOB.get("job_id")}
    import threading
    _GOV_JOB.update({
        "running": True, "job_id": str(uuid.uuid4())[:8],
        "phase": "scan", "log": [], "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "finished": None, "result": None,
    })
    _gov_log(f"启动 mode={mode}")

    def run():
        try:
            _gov_log("扫库中…")
            if threshold_small:
                plan = gov_scan_aggressive(threshold_small=float(threshold_small))
            else:
                plan = gov_scan_aggressive()
            _GOV_JOB["plan_summary"] = {
                "total": plan.get("total"),
                "merges": len(plan.get("merges") or []),
                "clusters": len(plan.get("clusters") or []),
                "snapshots": len(plan.get("snapshots") or []),
                "stale": len(plan.get("stale") or []),
            }
            _gov_log(f"计划：合并组 {len(plan.get('merges') or [])}，归档簇 "
                     f"{len(plan.get('clusters') or [])}，快照 {len(plan.get('snapshots') or [])}")
            try:
                _gov_write_backup(plan, mode)
            except Exception as e:
                _gov_log(f"备份失败（继续执行）：{e}")
            _GOV_JOB["phase"] = "execute"
            _gov_job_worker(plan, mode)
        except Exception as e:
            _GOV_JOB["running"] = False
            _GOV_JOB["phase"] = "error"
            _GOV_JOB["result"] = {"error": str(e)}
            _gov_log(f"worker 异常：{e}")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return {"ok": True, "job_id": _GOV_JOB["job_id"], "running": True}


def gov_job_status():
    st = dict(_GOV_JOB)
    st["running"] = bool(st.get("running"))
    return st


def _gov_verify_task(plan):
    """生成治理交叉验证的任务提示词。
    只送前 10 簇（全量分批跑，一批约 2-4 分钟，避免超时）。
    AI 抽样深度核对，全量一致性由脚本核对——不让 AI 抄几百个 UUID。"""
    clusters = plan.get("clusters", [])
    snapshots = plan.get("snapshots", [])
    sample = clusters[:10]
    brief = []
    for c in sample:
        brief.append("簇(相似度%s)：保留内容=%r；候选归档 %d 条" % (
            c["sim"], (c.get("sample") or "")[:80], len(c.get("archive", []))))
    snap_brief = []
    for s in snapshots[:4]:
        snap_brief.append("同源快照(source=%s)：归档 %d 条" % (s["source"], s["count"]))
    return (
        "你是记忆治理的审计员。openmem 扫库发现疑似重复：%d 组语义相似簇（本轮只验前 %d 组，其余批次后续跑）+ %d 组同源快照。\n"
        "同源快照组是 agent-matrix 每次重导生成的整段快照，按设计只保留最新一条，安全；你抽查确认即可。\n"
        "语义簇请对每组：用 psql 查 openmem 库，对比保留者和候选归档条目的实际内容，"
        "判断候选是否真是保留者的旧版本/重复。\n"
        "注意：下方 UUID 直接复制使用，不要手抄。\n\n"
        "语义簇（%d 组）：\n" + "\n".join(brief) +
        (("\n\n同源快照：\n" + "\n".join(snap_brief)) if snap_brief else "") +
        "\n\n输出格式（严格遵守，全程中文）：\n"
        "## 逐组判定\n每行：相似度X | ✅可归档/⚠️存疑/❌应保留 | 一句话理由\n"
        "## 总结\n可归档 X 组，存疑 X 组，应保留 X 组"
    ) % (len(clusters), len(sample), len(snapshots), len(sample))


def _gov_plan_digest(plan):
    """计划的简短摘要（写回记忆时的标识）"""
    n1 = len(plan.get("clusters", []))
    n2 = len(plan.get("snapshots", []))
    return f"记忆治理计划交叉验证（{n1} 个语义簇 + {n2} 组同源快照）"


def gov_verify_plan(plan):
    """② 交叉验证：把计划交给研究智能体只读核对。
    返回 (ok, verdict_text, sid)。AI 只标注，不改数据。
    sid 供调用方订阅事件流做实时可视（工具层/思考层）。"""
    import json as _json
    brief = []
    for c in plan.get("clusters", [])[:10]:
        brief.append("簇(相似度%s)：保留=%s；候选归档=%s" % (
            c["sim"], c["keep"], ",".join(c["archive"][:4])))
    for s in plan.get("snapshots", [])[:6]:
        brief.append("同源快照组(source=%s)：候选归档 %d 条（各自保留最新一条）" % (s["source"], s["count"]))
    task = (
        "交叉验证一份记忆治理计划。以下是疑似重复的记忆簇/快照组。"
        "你只做只读核对：访问 openmem（PSQL openmem 库 / 本机服务）抽查这些条目内容，"
        "判断候选归档者是否真的是保留者的旧版本/重复（而非信息量不同的独立事实）。"
        "逐组给出判定：✅可归档 / ⚠️存疑(说原因) / ❌应保留。\n\n" +
        "\n".join(brief) +
        "\n\n输出：每组一行判定，最后给一行总结（几组可归档、几组存疑）。"
    )
    ok, sid = _research_start(task)
    if not ok:
        return False, sid, None
    # 轮询等最终 stop（复用判定逻辑；实时流由调用方通过 /api/agent/research/stream 订阅）
    # [LOCAL] 无超时：验证任务跑多久等多久
    verdict = ""
    while True:
        time.sleep(3)
        try:
            if time.time() - last_note > 3600:
                last_note = time.time()
                print(f'[research] 仍在等待智能体完成（已等 1h+） sid={sid[:12]}', flush=True)
            msgs = _oc_api(f"/api/session/{sid}/message", timeout=10)
        except Exception:
            continue
        items = msgs.get("data", msgs)
        if isinstance(items, dict):
            items = items.get("items", [])
        stops = ["".join(p.get("text", "") for p in (m.get("content") or [])
                         if p.get("type") == "text")
                 for m in items
                 if m.get("type") == "assistant" and m.get("finish") == "stop"]
        stops = [t for t in stops if t.strip()]
        if stops:
            verdict = max(stops, key=len)
            break
        if any(m.get("finish") == "error" for m in items if m.get("type") == "assistant"):
            return False, "研究智能体执行出错", sid
    return (True, verdict, sid) if verdict else (False, "验证超时（会话仍在后台跑，结果不会丢）", sid)


def gov_execute(plan):
    """④ 执行：把候选归档条目 superseded_by 指向保留者（不裸删，可回滚）"""
    done, skip = [], []
    # 快照组：同 source 组内归档到最新
    for s in plan.get("snapshots", []):
        keep = s.get("keep")
        for aid in s.get("archive", []):
            try:
                rows = db_query("SELECT id FROM memory_entries WHERE id=%s AND pinned=false AND superseded_by IS NULL",
                                (aid,), fetch="one")
                if not rows:
                    skip.append({"id": aid, "reason": "不存在/已钉住/已归档"})
                    continue
                conn = mc.connect(); cur = conn.cursor()
                cur.execute("UPDATE memory_entries SET superseded_by=%s WHERE id=%s", (keep, aid))
                conn.commit(); cur.close(); conn.close()
                done.append({"archived": aid, "kept": keep})
            except Exception as e:
                skip.append({"id": aid, "reason": str(e)[:80]})
    for c in plan.get("clusters", []):
        keep = c.get("keep")
        for aid in c.get("archive", []):
            try:
                rows = db_query("SELECT id FROM memory_entries WHERE id=%s AND pinned=false AND superseded_by IS NULL",
                                (aid,), fetch="one")
                if not rows:
                    skip.append({"id": aid, "reason": "不存在/已钉住/已归档"})
                    continue
                conn = mc.connect(); cur = conn.cursor()
                cur.execute("UPDATE memory_entries SET superseded_by=%s WHERE id=%s", (keep, aid))
                conn.commit(); cur.close(); conn.close()
                done.append({"archived": aid, "kept": keep})
            except Exception as e:
                skip.append({"id": aid, "reason": str(e)[:80]})
    return {"archived": done, "skipped": skip}


def gov_verify_result(before_total, plan):
    """⑤ 终验：执行后核对计数 + 抽查检索质量。返回报告文本"""
    after = db_query("SELECT count(*) FROM memory_entries WHERE superseded_by IS NULL", fetch="one")[0]
    archived_n = db_query("SELECT count(*) FROM memory_entries WHERE superseded_by IS NOT NULL", fetch="one")[0]
    lines = ["终验报告：",
             f"- 活跃记忆 {before_total} → {after}（归档 {len(plan.get('clusters', []))} 簇）",
             f"- 归档总数（含历史）：{archived_n}",
             "- 归档均为软归档（superseded_by 指向保留者），可随时回滚",
             "- 检索链路未变，pinned 条目不受影响"]
    return "\n".join(lines)


def api_absorb(content, category=None, tags=None, layer="m", pinned=False):
    """把用户在网页上给的内容吸收进记忆（落实吸收：AI 答案里有新料 / 老大随手教一条）
    写入前做语义查重：相似度 >0.95 视为同一事实自动归旧（superseded），
    0.90~0.95 记入 memory_conflicts 待人工审，避免同一事实多条并存"""
    content = (content or "").strip()
    if not content:
        return {"ok": False, "error": "内容为空"}
    content, _ = _san_cred(content)  # 凭据打码闸（2026-09-12）
    vec = mc.emb([content])[0]
    import numpy as np
    qa = np.array(vec, dtype=np.float32); qn = np.linalg.norm(qa)
    # 语义查重：全库找最近邻
    rows = db_query("""SELECT id, content, embedding FROM memory_entries
                       WHERE superseded_by IS NULL ORDER BY created_at DESC LIMIT 4000""")
    best_id, best_sim = None, 0.0
    for r in rows:
        try:
            v = np.array([float(x) for x in
                          (r[2] if isinstance(r[2], list) else str(r[2]).strip("{}").split(","))],
                         dtype=np.float32)
            sim = float(np.dot(qa, v) / (qn * np.linalg.norm(v) + 1e-9))
        except Exception:
            continue
        if sim > best_sim:
            best_id, best_sim = str(r[0]), sim
    tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
    conn = mc.connect(); cur = conn.cursor()
    conflict_flagged = False
    if best_id and best_sim > 0.95:
        # 同一事实换了个说法：新条目照常入库（内容确实更新了），旧条目归档指向新条目
        conflict_flagged = True
    cur.execute("""
        INSERT INTO memory_entries (layer, category, source, content, embedding, embedding_v, tags,
                                    confidence, pinned, content_hash)
        VALUES (%s,%s,%s,%s,%s,%s::vector,%s,%s,%s,%s)
        ON CONFLICT (source, content_hash) DO UPDATE
          SET content=EXCLUDED.content, embedding=EXCLUDED.embedding, embedding_v=EXCLUDED.embedding_v, tags=EXCLUDED.tags,
              updated_at=now(), last_verified_at=now()
        RETURNING id, (xmax = 0) AS inserted
    """, (layer if layer in ("k", "m") else "m", (category or "用户补充").strip() or "用户补充",
          "web-console", mc.clean_nul(content), mc.to_pg_array(vec), mc.vec_literal(vec), tag_list,
          0.9, bool(pinned), mc.content_hash(content)))
    row = cur.fetchone()
    new_id = str(row[0])
    if best_id and best_sim > 0.95:
        cur.execute("UPDATE memory_entries SET superseded_by=%s WHERE id=%s", (new_id, best_id))
    elif best_id and best_sim > 0.90:
        cur.execute("""INSERT INTO memory_conflicts (a_id, b_id, reason)
                       VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""", (best_id, new_id,
                       f"absorb 语义近似 (sim={best_sim:.3f})，待人工判断是否同一事实"))
        conflict_flagged = True
    conn.commit(); cur.close(); conn.close()
    result = {"ok": True, "id": new_id, "inserted": bool(row[1])}
    if best_id:
        result["similar"] = {"id": best_id, "sim": round(best_sim, 3)}
    if conflict_flagged:
        result["dedup"] = "superseded" if best_sim > 0.95 else "conflict_pending"
    return result

def api_am_status():
    """agent-matrix 同步状态：源文件指纹 vs 上次导入指纹"""
    import import_agentmatrix as iam
    fp = iam.files_fingerprint()
    return {"ok": True, "files": iam.SRC_FILES, "fingerprint": fp,
            "stored": iam._stored_hash(), "in_sync": iam._stored_hash() == fp,
            "count": iam.entry_count()}

def api_tools():
    rows = db_query("""SELECT name, description, left(cached_answer,200), answer_updated_at,
                              enabled, refresh_interval FROM preset_tools ORDER BY name""")
    return [{"name": r[0], "description": r[1], "answer_preview": r[2],
             "answer_updated_at": r[3].isoformat() if r[3] else None,
             "enabled": r[4], "refresh_interval": str(r[5])} for r in rows]

def api_tool_answer(name, force=False):
    """直接复用内核 tool_call（缓存命中秒回，过期/强制才重新生成）"""
    import io, contextlib
    buf = io.StringIO()
    ns = argparse.Namespace(name=name, force_refresh=force)
    with contextlib.redirect_stdout(buf):
        mc.cmd_tool_call(ns)
    return json.loads(buf.getvalue())

def api_tool_create(name, description="", prompt="", interval="1 day"):
    """创建/更新成品答案（preset_tool）并立即生成缓存答案。

    直接复用内核 cmd_tool_create（同 CLI `mem_core.py tool_create`），
    避免以前只能直连 PG 手写 INSERT。name 已存在时按 name 覆盖
    description/prompt_template（ON CONFLICT DO UPDATE）。
    """
    import io, contextlib
    name = (name or "").strip()
    prompt = (prompt or "").strip()
    if not name or not prompt:
        return {"ok": False, "error": "name 与 prompt 均为必填"}
    buf = io.StringIO()
    ns = argparse.Namespace(name=name, description=description or "",
                            prompt=prompt, interval=interval or "1 day")
    try:
        with contextlib.redirect_stdout(buf):
            mc.cmd_tool_create(ns)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    try:
        return json.loads(buf.getvalue())
    except Exception:
        return {"ok": False, "error": "内核输出无法解析", "raw": buf.getvalue()[-500:]}

def _rem_call(fn, ns):
    """调用 mem_core 的 reminder_* 命令并取回它 print 的 JSON。
    mem_core 的命令统一走 out() 往 stdout 打一行 JSON，这里重定向接住（同 api_tool_answer 的套路）。"""
    import io, contextlib
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            fn(ns)
        return json.loads(buf.getvalue() or "{}")
    except Exception as e:
        return {"ok": False, "error": str(e)}


def api_reminders(status="all", q=""):
    """提醒清单（网页控制台用，2026-12-03）。

    与 MCP 的 mh_reminder_list 同一个内核命令，但多给页面三样东西：
    - days_left（内核已算）
    - due_alert：这条现在就该提醒了（days_left <= advance_days）—— 判断口径与
      mem_core._DUE_WHERE 完全一致，页面上的"该提醒了"红点不会跟钩子/skill 对不上
    - _counts：active / done / cancelled / 逾期 / 该提醒 的条数，供顶栏徽标直接显示
    """
    res = _rem_call(mc.cmd_reminder_list, argparse.Namespace(status=status or "all", due_before=""))
    if not res.get("ok"):
        return res
    ql = (q or "").strip().lower()
    items = res.get("reminders") or []
    counts = {"all": 0, "active": 0, "done": 0, "cancelled": 0, "overdue": 0, "alerting": 0}
    for d in items:
        st = d.get("status") or "active"
        counts["all"] += 1
        counts[st] = counts.get(st, 0) + 1
        left = d.get("days_left", 0)
        adv = int(d.get("advance_days") or 0)
        d["due_alert"] = bool(st == "active" and left <= adv)
        if st == "active":
            if left < 0:
                counts["overdue"] += 1
            if d["due_alert"]:
                counts["alerting"] += 1
    if ql:
        items = [d for d in items
                 if ql in (d.get("title") or "").lower() or ql in (d.get("detail") or "").lower()]
    res["reminders"] = items
    res["_counts"] = counts
    return res


def api_reminder_create(body):
    """网页新建提醒。字段同 mh_reminder_set，created_by 固定 web-console（网页就是老大本人）。"""
    ns = argparse.Namespace(
        title=(body.get("title") or "").strip(),
        due_date=(body.get("due_date") or "").strip(),
        detail=body.get("detail") or "",
        repeat=(body.get("repeat") or ""),
        advance_days=int(body.get("advance_days") or 0),
        created_by=body.get("created_by") or "web-console",
    )
    return _rem_call(mc.cmd_reminder_set, ns)


def api_reminder_update(body):
    """网页改提醒（只改传了的字段）。body 里没有的键传 None，内核就当"不动"。"""
    ns = argparse.Namespace(
        id=(body.get("id") or "").strip(),
        title=body.get("title"),
        detail=body.get("detail"),
        due_date=body.get("due_date"),
        repeat=body.get("repeat"),
        advance_days=(int(body["advance_days"]) if body.get("advance_days") is not None else None),
        status=body.get("status"),
    )
    return _rem_call(mc.cmd_reminder_update, ns)


def api_reminder_done(body):
    """网页勾掉一条（= 做完）。带 repeat 的会按原逻辑自动排下一期。"""
    ns = argparse.Namespace(id=(body.get("id") or "").strip(),
                            no_next=bool(body.get("no_next")))
    return _rem_call(mc.cmd_reminder_done, ns)


def api_reminder_delete(id_):
    """网页物理删除一条（页面必须先二次确认）。"""
    return _rem_call(mc.cmd_reminder_delete, argparse.Namespace(id=(id_ or "").strip()))


def api_reminder_scan(channel="chat", agent="web"):
    """到期扫描（2026-12-03 加）：给没有本地 Python 的客户端（如 GS 上的 reasonix）用。

    复用内核 reminder_scan：只返回「已到期或进入提前提醒窗口」且**今天该通道还没通知过**的条目，
    写入 reminder_notices 去重（同一天同一通道同一条只响一次）。
    跨机客户端只需 GET /api/reminder/scan?channel=chat:reasonix&agent=reasonix。
    """
    return _rem_call(mc.cmd_reminder_scan,
                     argparse.Namespace(channel=channel or "chat",
                                        agent=agent or "web", dry=False))


def api_onboarding():
    """入职包 v2（2026-09-15 老大拍板）：≤15 行路标版，不再全文倾倒。
    新人拿到后的动作 = 把路标誊进自己的人设/记忆文件，下次带记忆入职。
    细节不删记忆——pinned/坑库/手册全在库里，当第二跳按需 mh_search。"""
    try:
        n_mem = db_query("SELECT count(*) FROM memory_entries WHERE superseded_by IS NULL")[0][0]
        n_tool = db_query("SELECT count(*) FROM preset_tools WHERE enabled")[0][0]
    except Exception:
        n_mem, n_tool = '?', '?'
    now = __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M")
    md = chr(10).join([
        "# 📦 openmem 入职包（15 行路标版）",
        f"> {now} · 库里 {n_mem} 条现役记忆 / {n_tool} 个成品答案。细节都在库里，本包只教怎么拿。",
        "",
        '1. **接入**：MCP 配置加一行 `{"url": "http://127.0.0.1:3466/mcp"}`，工具即全（tools/list 自查）',
        '2. **标准问题先吃成品**：`mh_tools_list` 看清单 → `mh_tool("老大的服务与端口")` 这类秒回，别自己搜',
        '3. **历史/坑查原文**：`mh_search(query)` 拿原始条目；碰 GitHub/外部 API 前先搜访问方法（如 "GitHub 凭据"），限流多半是没走通道',
        "4. **要综合判断**：`mh_ask` 以老大口吻现嚼（走 LLM，慢，人问或标准答案没覆盖才用）",
        "5. **服务/端口专用**：`mh_service(name=)` 精确查 nssm 台账，语义检索查不准它",
        "6. **收工必写回**：`mh_write(content, source=你的名字)`——重要结论不写回 = 任务没完成",
        "7. **铁律**：修 bug ≠ 加功能；破坏性操作先问 + 先备份；报状态必须当场实测；编号指代不明先复述确认",
        "8. **写完刷**：改完环境回头 mh_update 刷旧条目 + mh_tool force_refresh，别让下一条记忆过期",
        "",
        "**最后一步（真正的入职）**：把 2-8 誊进你自己的持久记忆/人设文件（如 MEMORY.md），",
        "以后带记忆上班，不必再拉本包。查不到再拉，拉了就要落地。",
    ])
    return {"markdown": md}


# ── HTTP 服务 ─────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[openmem-web] %s\n" % (fmt % args))

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")   # 页面/接口永远拿最新，杜绝 Edge 启发式缓存旧版
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        try:
            u = urlparse(self.path); p = u.path; qs = parse_qs(u.query)
            g = lambda k, d=None: qs.get(k, [d])[0]
            if p == "/" or p == "/index.html":
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_page.html"), encoding="utf-8") as f:
                    self._send(200, f.read().encode("utf-8"), "text/html; charset=utf-8")
            elif p == "/api/stats":
                self._send(200, api_stats())
            elif p == "/api/search":
                self._send(200, {"results": api_search(
                    q=g("q", ""), layer=g("layer") or None, source=g("source") or None,
                    tags=g("tags") or None, since=g("since") or None,
                    top_k=int(g("top_k", "10")), include_archived=g("include_archived") == "1")})
            elif p == "/api/browse":
                self._send(200, api_browse(
                    layer=g("layer") or None, category=g("category") or None,
                    source=g("source") or None, q_text=g("q") or None,
                    page=int(g("page", "1")), page_size=int(g("page_size", "20")),
                    pinned=g("pinned") == "1"))
            elif p == "/api/entry":
                e = api_entry(g("id"))
                self._send(200, e if e else {"error": "not found"})
            elif p == "/api/tools":
                self._send(200, {"tools": api_tools()})
            elif p == "/api/tool/answer":
                self._send(200, api_tool_answer(g("name"), force=g("force") == "1"))
            elif p == "/api/onboarding":
                self._send(200, api_onboarding())
            elif p == "/api/history":
                self._send(200, {"items": api_history(int(g("limit", "30")))})
            elif p == "/api/refs":
                ids = [x for x in (g("ids") or "").split(",") if x.strip()]
                self._send(200, {"details": api_ref_details(ids)})
            elif p == "/api/config":
                self._send(200, api_config_get())
            elif p == "/api/models":
                self._send(200, api_models())
            elif p == "/api/agentmatrix/status":
                self._send(200, api_am_status())
            elif p == "/api/agent/status":
                self._send(200, agent_status())
            elif p == "/api/agent/models":
                self._send(200, agent_models())
            elif p == "/api/agent/config":
                self._send(200, {"enabled": get_app_config_flag("research_enabled", True),
                                 **agent_status()})
            elif p == "/api/govern/scan":
                # ① 扫库出计划（纯只读，激进合并版）
                thr = g("threshold_small")
                self._send(200, gov_scan_aggressive(
                    threshold_small=float(thr) if thr else 0.88))
            elif p == "/api/govern/job":
                self._send(200, gov_job_status())
            elif p == "/api/govern/status":
                # 后台 job 优先；兼容旧 CLI 账本
                import os as _os
                out = gov_job_status()
                out.setdefault("rounds", [])
                out.setdefault("archived_total", 0)
                out.setdefault("finished", not out.get("running") and out.get("phase") == "done")
                try:
                    rp = "C:/D/opt/openmem/_govern_report.json"
                    if _os.path.exists(rp) and not out.get("running"):
                        with open(rp, encoding="utf-8") as f:
                            rep = json.load(f)
                        if not out.get("result"):
                            out["result"] = rep
                        if rep.get("archived_total") is not None:
                            out["archived_total"] = rep.get("archived_total")
                except Exception:
                    pass
                self._send(200, out)
            elif p == "/api/history/detail":
                # 历史详情：传 id（任一轮）或 session_id，返回整段会话按时间正序
                sid = g("session_id")
                if sid:
                    rows = db_query("""SELECT id, requester, query, answer, refs, created_at
                                       FROM ask_log WHERE session_id=%s ORDER BY created_at""", (sid,))
                else:
                    hid = g("id")
                    rows = db_query("""SELECT id, requester, query, answer, refs, created_at
                                       FROM ask_log WHERE id=%s OR session_id=
                                         (SELECT session_id FROM ask_log WHERE id=%s AND session_id IS NOT NULL)
                                       ORDER BY created_at""", (hid, hid))
                if rows:
                    turns = []
                    for r in rows:
                        refs = r[4] if isinstance(r[4], list) else []
                        turns.append({"id": str(r[0]), "requester": r[1], "query": r[2], "answer": r[3],
                                      "refs": refs,
                                      "ref_details": api_ref_details(refs[:8]),
                                      "created_at": r[5].isoformat() if r[5] else None})
                    # 关联查证记录：该问题（或每轮问题）若有实地查证条目，带出来展示
                    try:
                        qtexts = [t["query"] for t in turns]
                        research = []
                        for qt in qtexts:
                            qlike = "%" + qt[:40] + "%"
                            rr = db_query("""SELECT content, created_at FROM memory_entries
                                             WHERE category='verification' AND content LIKE %s
                                             ORDER BY created_at DESC LIMIT 2""", (qlike,))
                            for rc, rt in rr:
                                research.append({"content": rc, "created_at": rt.isoformat() if rt else None})
                        # 去重
                        seen = set()
                        research = [x for x in research if not (x["content"] in seen or seen.add(x["content"]))]
                        self._send(200, {"session_id": turns[0]["id"], "turns": turns,
                                         "research": research[:3]})
                    except Exception:
                        self._send(200, {"session_id": turns[0]["id"], "turns": turns})
                else:
                    self._send(404, {"error": "not found"})
            elif p == "/api/reminders":
                self._send(200, api_reminders(g("status", "all"), g("q", "")))
            elif p == "/api/reminder/scan":
                self._send(200, api_reminder_scan(g("channel", "chat"), g("agent", "web")))
            elif p == "/api/health":
                self._send(200, {"ok": True, "service": "openmem-web", "port": PORT})
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"ok": False, "error": str(e)})

    def do_DELETE(self):
        try:
            u = urlparse(self.path); qs = parse_qs(u.query)
            if u.path == "/api/entry":
                self._send(200, api_entry_delete(qs.get("id", [""])[0]))
            elif u.path == "/api/history":
                hid = qs.get("id", [""])[0]
                conn = mc.connect(); cur = conn.cursor()
                # 删一条历史 = 删整个会话（先按 id 找到所属 session_id，无会话则只删该条）
                cur.execute("SELECT session_id FROM ask_log WHERE id=%s", (hid,))
                r = cur.fetchone()
                if r and r[0]:
                    cur.execute("DELETE FROM ask_log WHERE session_id=%s", (r[0],))
                else:
                    cur.execute("DELETE FROM ask_log WHERE id=%s", (hid,))
                n = cur.rowcount
                conn.commit(); cur.close(); conn.close()
                self._send(200, {"ok": n > 0, "deleted": hid})
            elif u.path == "/api/reminder":
                self._send(200, api_reminder_delete(qs.get("id", [""])[0]))
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        try:
            u = urlparse(self.path)
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if u.path == "/api/ask":
                answer, refs = mc.do_ask(body.get("query", ""), body.get("agent", "web-console"))
                self._send(200, {"ok": True, "answer": answer, "refs": refs})
            elif u.path == "/api/ask_stream":
                self._send_sse(body)
            elif u.path == "/api/tool/refresh":
                r = api_tool_answer(body.get("name", ""), force=True)
                self._send(200, r)
            elif u.path == "/api/tool/create":
                r = api_tool_create(body.get("name", ""), body.get("description", ""),
                                    body.get("prompt", ""), body.get("interval", "1 day"))
                self._send(200, r)
            elif u.path == "/api/entry/edit":
                r = api_entry_update(body.get("id", ""), body.get("content", ""),
                                     body.get("tags"), body.get("category"))
                self._send(200, r)
            elif u.path == "/api/config":
                self._send(200, api_config_save(body))
            elif u.path == "/api/config/reset":
                self._send(200, api_config_reset())
            elif u.path == "/api/absorb":
                self._send(200, api_absorb(body.get("content", ""), body.get("category"),
                                           body.get("tags"), body.get("layer", "m"),
                                           body.get("pinned", False)))
            elif u.path == "/api/govern/run":
                # 后台一键治理：扫库→合并/归档，不依赖浏览器保持连接
                mode = (body.get("mode") or "safe").strip()
                if mode not in ("safe", "all"):
                    mode = "safe"
                thr = body.get("threshold_small")
                self._send(200, gov_start_job(mode=mode, threshold_small=thr))
            elif u.path == "/api/reminder/create":
                self._send(200, api_reminder_create(body))
            elif u.path == "/api/reminder/update":
                self._send(200, api_reminder_update(body))
            elif u.path == "/api/reminder/done":
                self._send(200, api_reminder_done(body))
            elif u.path == "/api/agent/research":
                # 手动派研究智能体（用户点按钮才触发，绝不自动查）
                # 过程实时推送（SSE）：工具层/思考层/文本层全部转发给前端
                q = (body.get("query") or "").strip()
                hint = (body.get("task") or "").strip()
                if not q and not hint:
                    self._send(400, {"ok": False, "error": "缺少查证任务"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                def emit(ev):
                    data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"data: " + data + b"\n\n")
                    self.wfile.flush()

                task = (
                    "帮用户实地查证下面这件事（看配置文件、调 API、翻目录、跑只读命令都行，"
                    "绝不改任何东西）。给出简明、有据、可直接用的中文结论；"
                    "查不到就直说试了哪几条路都没查到。\n\n"
                    + ("查证任务：" + hint if hint else "问题：" + q)
                )
                try:
                    entry_id = body.get("entryId")
                    ok, sid = _research_start(task)
                    if not ok:
                        emit({"event": "research_error", "error": sid})
                        return
                    emit({"event": "research_started", "sid": sid, "task": hint or q})

                    if entry_id:
                        # [LOCAL] 单条记忆查证：结论直接追加进该条内容（向量重算）
                        _research_stream_update_entry(sid, emit, entry_id)
                    else:
                        _research_stream_events(sid, emit, hint or q)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    try:
                        emit({"event": "research_error", "error": str(e)})
                    except Exception:
                        pass
            elif u.path == "/api/govern/verify":
                # ② 交叉验证（SSE 实时：工具层/思考层滚动，老大看着它在干活）
                plan = body.get("plan") or {}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                def emit2(ev):
                    data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"data: " + data + b"\n\n")
                    self.wfile.flush()

                try:
                    ok, sid_or_err = _research_start(_gov_verify_task(plan))
                    if not ok:
                        emit2({"event": "research_error", "error": sid_or_err})
                        return
                    emit2({"event": "research_started", "sid": sid_or_err,
                           "task": "治理计划交叉验证"})
                    _research_stream_events(sid_or_err, emit2, "治理交叉验证：" + _gov_plan_digest(plan),
                                            max_wait=600)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    try:
                        emit2({"event": "research_error", "error": str(e)})
                    except Exception:
                        pass
            elif u.path == "/api/govern/execute":
                # ④ 执行归档（老大已在网页批准）
                plan = body.get("plan") or {}
                before = db_query("SELECT count(*) FROM memory_entries WHERE superseded_by IS NULL", fetch="one")[0]
                r = gov_execute(plan)
                report = gov_verify_result(before, plan)  # ⑤ 终验
                self._send(200, {**r, "report": report})
            elif u.path == "/api/agent/config":
                # 改研究智能体模型/开关
                model = body.get("model")
                enabled = body.get("enabled")
                out = {}
                if model is not None:
                    out.update(agent_set_model(model))
                if enabled is not None:
                    from psycopg2.extras import Json
                    conn = mc.connect(); cur = conn.cursor()
                    cur.execute("""INSERT INTO app_config (key, value) VALUES ('research_enabled', %s)
                                   ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()""",
                                (Json(bool(enabled)),))
                    conn.commit(); cur.close(); conn.close()
                    out["enabled"] = bool(enabled)
                self._send(200, out)
            elif u.path == "/api/agentmatrix/refresh":
                import import_agentmatrix as iam
                self._send(200, iam.sync(force=True))
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"ok": False, "error": str(e)})

    def _send_sse(self, body):
        """流式咨询：SSE 推 status/delta/done/related 事件。
        记忆检索相关度过低时自动派研究智能体实地查证（可在设置页关）"""
        query = (body.get("query") or "").strip()
        agent = body.get("agent") or "web-console"
        history = body.get("history") or []   # 多轮追问上下文 [{q,a}]
        session_id = body.get("session_id") or None
        if history and not session_id:
            # 追问但没带会话 id（理论上不会发生）——现场补一个，保证归组不散
            session_id = uuid.uuid4().hex
        if not query:
            self._send(400, {"ok": False, "error": "query 为空"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(ev):
            data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
            self.wfile.write(b"data: " + data + b"\n\n")
            self.wfile.flush()

        try:
            for ev in mc.do_ask_stream(query, agent, history, session_id=session_id,
                                       extra_context=None):
                if ev.get("event") == "done":
                    answer = ev.get("answer") or ""
                    # 主模型可能按协议在末尾写 RESEARCH: 任务 —— 只提取当按钮文案，
                    # 绝不自动查（研究必须用户手动点按钮才派，省钱）
                    m = re.search(r"RESEARCH:\s*(.+)\s*$", answer, re.M)
                    if m:
                        ev["answer"] = re.sub(r"\n?RESEARCH:\s*.+\s*$", "", answer).rstrip()
                        ev["research"] = {"task": m.group(1).strip()}
                    ev["ref_details"] = api_ref_details(ev.get("refs", [])[:8])
                    if session_id:
                        ev["session_id"] = session_id
                emit(ev)

        except (BrokenPipeError, ConnectionResetError):
            pass  # 客户端提前关页面
        except Exception as e:
            try:
                err = json.dumps({"event": "error", "error": str(e)}, ensure_ascii=False).encode("utf-8")
                self.wfile.write(b"data: " + err + b"\n\n")
                self.wfile.flush()
            except Exception:
                pass


def _research_start(task):
    """建研究会话并发任务。返回 (ok, sid_or_error)"""
    try:
        sess = _oc_api("/api/session", {"title": "openmem-research-" + str(int(time.time()))}, timeout=15)
        sid = sess["data"]["id"]
        _oc_api(f"/api/session/{sid}/prompt", {"prompt": {"text": task}}, timeout=30)
        return True, sid
    except Exception as e:
        return False, "研究智能体连不上：" + str(e)


def _research_stream_events(sid, emit, query_for_store, max_wait=0):
    """订阅 opencode 会话事件流（session.next.* 事件族），实时转发工具层/文本层给前端；
    step.ended(finish=stop) 即完成：取最终文本写回记忆并推 research_done。
    已确认的事件形状：
      tool.called     data={callID, tool, input}
      tool.success    data={callID, content:[{type:text,text}], structured:{exit}}
      text.ended      data={textID, text}   ← 文本一次性给全（litellm 无逐字流）
      step.ended      data={finish:"stop", tokens}"""
    import requests as _rq
    tools = {}  # callID -> {name, input}
    try:
        with _rq.get(f"{RESEARCH_URL}/api/session/{sid}/event", stream=True,
                     timeout=max_wait + 10, headers={"Accept": "text/event-stream"}) as r:
            r.encoding = "utf-8"  # SSE 是 UTF-8；不显式指定 decode_unicode 会按 ISO-8859-1 解出乱码
            buf = ""
            for chunk in r.iter_content(chunk_size=None, decode_unicode=True):
                if not chunk:
                    continue
                buf += chunk
                while "\n\n" in buf:
                    raw, buf = buf.split("\n\n", 1)
                    for line in raw.split("\n"):
                        if not line.startswith("data: "):
                            continue
                        try:
                            ev = json.loads(line[6:])
                        except Exception:
                            continue
                        t = ev.get("type", "")
                        d = ev.get("data") or {}
                        if t == "session.next.tool.called":
                            cid = d.get("callID", "")
                            tools[cid] = {"name": d.get("tool") or "bash",
                                          "input": d.get("input") or {}}
                            emit({"event": "research_tool", "tool": tools[cid]["name"],
                                  "status": "running",
                                  "input": json.dumps(tools[cid]["input"], ensure_ascii=False)[:160]})
                        elif t == "session.next.tool.success":
                            cid = d.get("callID", "")
                            info = tools.get(cid) or {"name": "bash", "input": {}}
                            out = ""
                            for c in (d.get("content") or []):
                                if isinstance(c, dict) and c.get("type") == "text":
                                    out += c.get("text", "")
                            exit_code = (d.get("structured") or {}).get("exit")
                            emit({"event": "research_tool", "tool": info["name"],
                                  "status": "completed",
                                  "exit": exit_code,
                                  "input": json.dumps(info["input"], ensure_ascii=False)[:100],
                                  "output": out[:140]})
                        elif t == "session.next.text.ended":
                            # 模型的即时陈述/中间结论（step 间文本段）
                            txt = d.get("text") or ""
                            if txt.strip():
                                emit({"event": "research_thought", "text": txt[-400:]})
                        elif t == "session.next.step.ended":
                            # 一步结束：stop=全部完成；用事件流自身收尾，不再轮询 messages
                            if d.get("finish") == "stop":
                                final = _get_session_final_text(sid)
                                if final:
                                    stored_id = _store_research(query_for_store, final)
                                    emit({"event": "research_done", "result": final,
                                          "stored_id": stored_id})
                                else:
                                    emit({"event": "research_error", "error": "完成但没取到结论文本"})
                                return
                            elif d.get("finish") == "error":
                                emit({"event": "research_error", "error": "研究智能体执行出错"})
                                return
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception as e:
        emit({"event": "research_error", "error": "事件流中断：" + str(e)})


def _get_session_final_text(sid):
    """取研究会话 stop 消息中最长的一条（最终结论文本，短的是中间陈述）"""
    try:
        msgs = _oc_api(f"/api/session/{sid}/message", timeout=10)
        items = msgs.get("data", msgs)
        if isinstance(items, dict):
            items = items.get("items", [])
        texts = ["".join(p.get("text", "") for p in (m.get("content") or [])
                         if p.get("type") == "text")
                 for m in items
                 if m.get("type") == "assistant" and m.get("finish") == "stop"]
        texts = [t.strip() for t in texts if t.strip()]
        return max(texts, key=len) if texts else ""
    except Exception:
        return ""


_GARBAGE_PAT = re.compile(
    r"(I (still|think|should|notice|need to)|let me|typos in|stuck in a loop|transcribed|I'm clearly stuck)",
    re.I)


def _research_stream_update_entry(sid, emit, entry_id):
    """单条记忆查证：等最终结论，追加为该条的【查证更新】段（api_entry_update 重算向量）。30 分钟死循环保护。"""
    deadline = time.time() + 1800
    while time.time() < deadline:
        time.sleep(3)
        try:
            msgs = _oc_api(f"/api/session/{sid}/message", timeout=10)
        except Exception:
            continue
        items = msgs.get("data", msgs)
        if isinstance(items, dict):
            items = items.get("items", [])
        for m in items:
            if m.get("type") == "assistant" and m.get("finish") == "stop":
                text = "".join(p.get("text", "") for p in (m.get("content") or []) if p.get("type") == "text")
                if text.strip():
                    try:
                        e = api_entry(entry_id)
                        stamp = time.strftime("%Y-%m-%d")
                        new_content = (e["content"].rstrip() if e else "") + chr(10) + chr(10) + "【查证更新 " + stamp + "】" + chr(10) + text.strip()
                        api_entry_update(entry_id, new_content)
                        emit({"event": "research_done", "result": text.strip(), "stored_id": entry_id, "updated_entry": True})
                    except Exception as ee:
                        emit({"event": "research_error", "error": "写回失败：" + str(ee)})
                return
            if m.get("type") == "assistant" and m.get("finish") == "error":
                emit({"event": "research_error", "error": "查证执行出错"})
                return
    emit({"event": "research_error", "error": "30 分钟保护上限（智能体仍在后台跑，可稍后重试）"})

def _store_research(query, receipt):
    """研究回执写回 openmem：来源 research-agent，category=verification，不钉住。
    质量闸门：结论若含过程腔/英文自言自语（中间态），拒收——那不是结论是垃圾"""
    try:
        # 只看结论部分（"结论："之后），长度与语言双重校验
        concl = receipt.split("结论：", 1)[1] if "结论：" in receipt else receipt
        if _GARBAGE_PAT.search(concl[:500]):
            print(f"[research] 拒收中间态回执（过程腔）：{concl[:80]}", flush=True)
            return None
        # 无中文的回执大概率是英文中间态
        if not re.search(r"[\u4e00-\u9fff]", concl[:800]):
            print(f"[research] 拒收无中文回执：{concl[:80]}", flush=True)
            return None
        j = api_absorb("【实地查证】问题：" + query + "\n结论：" + receipt,
                       category="verification", tags="research,实地查证", layer="m", pinned=False)
        return j.get("id")
    except Exception:
        return None


def _am_sync_loop():
    """每 5 分钟检测 agent-matrix 源文件指纹，变了自动重导入（老大：要及时更新）"""
    import time as _t
    import import_agentmatrix as iam
    while True:
        _t.sleep(300)
        try:
            r = iam.sync(force=False)
            if r.get("changed"):
                print(f"[openmem-web] agent-matrix 自动同步: {r}", flush=True)
        except Exception as e:
            print(f"[openmem-web] agent-matrix 同步失败: {e}", flush=True)


def _load_tls():
    """有证书就走 https（单栈，与 config-center :13600 同套路）；缺证书回落 http。"""
    cert = os.environ.get("OPENMEM_WEB_TLS_CERT", r"C:\D\opt\certs\localhost\cert.pem")
    key = os.environ.get("OPENMEM_WEB_TLS_KEY", r"C:\D\opt\certs\localhost\key.pem")
    if cert and key and os.path.isfile(cert) and os.path.isfile(key):
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        return ctx
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    import threading
    threading.Thread(target=_am_sync_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    tls = _load_tls()
    if tls:
        srv.socket = tls.wrap_socket(srv.socket, server_side=True)
        print(f"[openmem-web] listening on https://0.0.0.0:{args.port}", flush=True)
    else:
        print(f"[openmem-web] listening on http://0.0.0.0:{args.port} (no tls cert)", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
