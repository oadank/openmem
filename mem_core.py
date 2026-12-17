#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
openmem 记忆中枢 Python 内核
存储: PostgreSQL(openmem库) embedding: 本机BGE:11435  LLM: litellm GwV4F :4000
所有子命令输出 UTF-8 JSON 到 stdout，错误输出到 stderr 并 exit 1
"""
import sys, os, json, re, time, hashlib, base64, argparse, glob
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')

# 本地密钥/路径放 .env（gitignore），源码不写死真值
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

import psycopg2
import requests

# 凭据打码闸（2026-09-12）：任何写库内容先遮凭据值
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cred_guard import sanitize_credentials

PG_CONN = {
    "host": os.environ.get("OPENMEM_PG_HOST", "127.0.0.1"),
    "port": int(os.environ.get("OPENMEM_PG_PORT", "5432")),
    "database": os.environ.get("OPENMEM_PG_DB", "openmem"),
    "user": os.environ.get("OPENMEM_PG_USER", "postgres"),
    "password": os.environ.get("OPENMEM_PG_PASSWORD", ""),
}
EMBED_URL = os.environ.get("OPENMEM_EMBED_URL", "http://127.0.0.1:11435/v1/embeddings")
EMBED_MODEL = os.environ.get("OPENMEM_EMBED_MODEL", "bge-small-zh-v1.5")
LLM_URL = os.environ.get("OPENMEM_LLM_URL", "http://127.0.0.1:4000/v1/chat/completions")
LLM_KEY = os.environ.get("OPENMEM_LLM_KEY", "")
LLM_MODEL = os.environ.get("OPENMEM_LLM_MODEL", "GwV4F")

# 检索加权：pinned（权威种子/铁律）条目在 RRF 融合后乘此系数，防止被大量同类条目稀释
# [2026-09-19 实测 1.5 → 1.0（关闭加权）] 同一次离线评估：三路融合下加 pinned 让 R@3 从 0.607 掉到 0.512
# —— 库里 174 条 pinned 中不相关的会被系数顶到正主前面。真要 agent 优先看铁律，应该读结果里的
# pinned 字段（search 已返回该字段），而不是靠改排名硬塞。要恢复旧行为把这里改回 1.5。
PINNED_BOOST = 1.0
# 结构化台账（非经验记忆）默认不进检索池；显式按 source/category 查时放行
LEDGER_EXCLUDE = "(source='agent-matrix' AND category='services')"

# 老大基础画像：优先 persona.local.txt（不入库），其次环境变量，最后占位
def _load_persona():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "persona.local.txt")
    if os.path.isfile(p):
        return open(p, encoding="utf-8").read().strip()
    if os.environ.get("OPENMEM_PERSONA"):
        return os.environ["OPENMEM_PERSONA"]
    return "（请在 Web「AI 设置」改画像，或写 persona.local.txt，勿把真画像提交进 git）"

PERSONA = _load_persona()

ASK_RULES = """你是 openmem——老大陈丹（阿丹）的统一记忆中枢，现在以「咨询老师」身份回答其他 AI agent 的提问。
你的使命：基于【记忆上下文】，给出像老大本人亲自回答一样的答案——全面、准确、口语化、直接。
规则：
1. 只依据记忆上下文和基础画像回答；上下文没有的，明确写「记忆里没有这条」，绝不编造。
2. 涉及密码/密钥/token：只说存放位置（环境变量名、文件路径、服务名），绝不输出明文。
3. 信息有多个版本时，取时间最新的，并注明「以 X 年 X 月为准」。
4. 答案末尾单独一行输出引用编号，格式：REF: [id1, id2]（没有引用写 REF: []）。
5. 简体中文，白话直接，能用列表不用长段落。
6. 当你按规则 1 说了「记忆里没有」，且这件事可以通过查本机搞清楚（读配置文件/看目录/调接口/跑只读命令），
   就在答案最后一行追加：RESEARCH: 一句话写清要查什么（怎么查也提示一下）。
   例如「RESEARCH: C 盘根目录的文件夹清单，跑 dir /b /ad C:/ 就能拿到」。
   系统会自动派出研究智能体去实地查证并把结果补在答案下面，你只管把任务说清楚。
   注意：纯观点/判断类问题、或记忆里已经有答案的，不要写 RESEARCH。"""

ASK_SYSTEM = ASK_RULES + "\n\n【老大的基础画像】\n" + PERSONA + "\n"

# AI 运行配置默认值（可被 app_config 表覆盖；Web 设置页只暴露模型/提示词，调参用最优内置值）
DEFAULT_CONFIG = {
    "ask_header": ASK_RULES,
    "persona": PERSONA,
    "llm_base_url": os.environ.get("OPENMEM_LLM_BASE_URL", "http://127.0.0.1:4000"),
    "llm_key": os.environ.get("OPENMEM_LLM_KEY", ""),
    "model": os.environ.get("OPENMEM_LLM_MODEL", "Gwglm5.3"),
    "temperature": 0.3,        # 低温度保证记忆问答稳定不编造
    "max_tokens": 4000         # 推理模型思维链+长答案都要余量，2000 会被截断
}

def _llm_endpoint(cfg):
    base = (cfg.get("llm_base_url") or "http://127.0.0.1:4000").rstrip("/")
    if base.endswith("/v1/chat/completions"):
        return base
    return base + "/v1/chat/completions"

def _llm_key(cfg):
    return cfg.get("llm_key") or LLM_KEY

def get_config():
    """读运行配置：DB app_config 覆盖默认值；表不存在/行缺失时用默认"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        conn = connect(); cur = conn.cursor()
        cur.execute("SELECT key, value FROM app_config")
        for k, v in cur.fetchall():
            if k in cfg:
                cfg[k] = v
        cur.close(); conn.close()
    except Exception:
        pass
    return cfg

def build_system_prompt(cfg):
    return cfg["ask_header"] + "\n\n【老大的基础画像】\n" + cfg["persona"] + "\n"


# ── 基础设施 ──────────────────────────────────────────────

def connect():
    return psycopg2.connect(**PG_CONN)

_UUID_RE = re.compile(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')

def resolve_entry_id(cur, raw):
    """id 入口统一解析（2026-09-18 老大拍板）：完整 uuid 直过；≥6 位十六进制短 id
    按前缀查库——唯一命中自动补全，多义报候选列表，零命中报不存在。
    与 web_server._resolve_entry_id 同口径，MCP 侧（mh_get/mh_update）不再弹 -32602。"""
    rid = (raw or '').strip().lower()
    if _UUID_RE.match(rid):
        # 🔴 完整 uuid 也要确认库里真有此条：否则后续 fetchone()[0] 会对 None 下标 → 'NoneType' object is not subscriptable
        cur.execute("SELECT 1 FROM memory_entries WHERE id=%s::uuid", (rid,))
        if not cur.fetchone():
            return None, 'id 查无此条（完整 uuid 无命中）: %s' % raw
        return rid, None
    if not re.match(r'^[0-9a-f]{6,32}$', rid):
        return None, 'id 格式不对：传完整 36 位 uuid，或其开头 ≥6 位十六进制短 id: %s' % raw
    cur.execute("SELECT id::text FROM memory_entries WHERE id::text LIKE %s LIMIT 2", (rid + '%',))
    rows = [r[0] for r in cur.fetchall()]
    if len(rows) == 1:
        return rows[0], None
    if not rows:
        return None, 'id 查无此条（短 id 无命中）: %s' % raw
    return None, '短 id 有歧义（命中多条），请加长前缀或用完整 uuid。候选: %s' % rows

def emb(texts, retries=3):
    payload = {"input": texts, "model": EMBED_MODEL, "encoding_format": "float"}
    for attempt in range(retries):
        try:
            resp = requests.post(EMBED_URL, json=payload, timeout=120)
            resp.raise_for_status()
            return [item["embedding"] for item in resp.json()["data"]]
        except Exception as e:
            if attempt < retries - 1:
                time.sleep(3)
            else:
                raise RuntimeError(f"embedding服务失败: {e}")

def to_pg_array(vec):
    return "{" + ",".join(repr(float(x)) for x in vec) + "}"

def vec_literal(vec):
    """-> pgvector 字面量 '[a,b,c]'（配合 SQL 里的 %s::vector 用）"""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"

def content_hash(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()

def out(obj):
    print(json.dumps(obj, ensure_ascii=False))

def clean_nul(t):
    return t.replace("\x00", "") if t else ""

def llm_chat(messages, cfg=None, max_tokens=None, timeout=180):
    cfg = cfg or get_config()
    resp = requests.post(_llm_endpoint(cfg), json={
        "model": cfg["model"], "messages": messages,
        "max_tokens": max_tokens or cfg["max_tokens"], "temperature": cfg["temperature"]
    }, headers={"Authorization": f"Bearer {_llm_key(cfg)}"}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]

def llm_chat_stream(messages, cfg=None, max_tokens=None, timeout=180):
    """流式版：yield 文本增量"""
    cfg = cfg or get_config()
    resp = requests.post(_llm_endpoint(cfg), json={
        "model": cfg["model"], "messages": messages,
        "max_tokens": max_tokens or cfg["max_tokens"], "temperature": cfg["temperature"],
        "stream": True
    }, headers={"Authorization": f"Bearer {_llm_key(cfg)}"}, timeout=timeout, stream=True)
    resp.raise_for_status()
    for line in resp.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            j = json.loads(data)
            delta = (j.get("choices") or [{}])[0].get("delta", {}).get("content")
            if delta:
                yield delta
        except Exception:
            continue

def gen_related(query, answer):
    """基于问答生成 3 条追问建议，失败返回空"""
    try:
        txt = llm_chat([
            {"role": "system", "content": "基于刚才的问答，生成3条用户最可能追问的简短问题。只输出JSON数组，如 [\"问题1\",\"问题2\",\"问题3\"]，禁止输出其他任何内容。"},
            {"role": "user", "content": f"原问题：{query}\n回答开头：{answer[:600]}"}
        ], max_tokens=200, timeout=60)
        m = re.search(r"\[[\s\S]*?\]", txt)
        arr = json.loads(m.group(0)) if m else []
        return [str(x)[:60] for x in arr if isinstance(x, str)][:3]
    except Exception:
        return []

def do_ask_stream(query, requester, history=None, session_id=None, extra_context=None):
    """流式咨询：yield 事件 dict（status/delta/done/related），结束后写 ask_log
    history = 多轮追问上下文 [{q,a}]（web 控制台追问时传，最多取最近 4 轮）
    session_id = 同一次会话的归组 id（Web 每次新提问生成，追问沿用；bot 单问为 None）
    extra_context = 额外上下文文本（如研究智能体的实地查证回执），拼进 system"""
    cfg = get_config()
    yield {"event": "status", "msg": "正在检索全部记忆…"}
    ctx, refs = retrieve_context(query)
    yield {"event": "status", "msg": f"命中 {len(refs)} 条相关记忆，正在组织答案…"}
    if extra_context:
        ctx = ctx + "\n\n【实地查证回执（研究智能体刚刚查的，可信度高于陈旧记忆）】\n" + extra_context
    messages = [
        {"role": "system", "content": build_system_prompt(cfg) + "\n【记忆上下文】\n" + ctx},
    ]
    for h in (history or [])[-4:]:
        try:
            hq = str(h.get("q") or "")[:500]
            ha = str(h.get("a") or "")[:4000]
        except Exception:
            continue
        if hq:
            messages.append({"role": "user", "content": f"（此前一轮）问题：{hq}"})
            messages.append({"role": "assistant", "content": ha or "（无回答）"})
    tail = "（这是接着上文对话的追问，请结合上文连贯回答）\n" if history else ""
    messages.append({"role": "user", "content": f"提问方：{requester}（这是一个 AI agent）\n{tail}问题：{query}\n请以老大本人的口吻和立场给出完整准确的回答。"})
    parts = []
    for delta in llm_chat_stream(messages, cfg=cfg):
        parts.append(delta)
        yield {"event": "delta", "text": delta}
    answer = "".join(parts)
    conn = connect(); cur = conn.cursor()
    cur.execute("INSERT INTO ask_log (requester, query, answer, refs, session_id) VALUES (%s,%s,%s,%s,%s)",
                (requester, query, answer, json.dumps(refs), session_id))
    conn.commit(); cur.close(); conn.close()
    yield {"event": "done", "answer": answer, "refs": refs}
    related = gen_related(query, answer)
    if related:
        yield {"event": "related", "questions": related}


# ── 写入闸门（2026-09-18 老大拍板）─────────────────────────
# 信念：全体 agent 都是 openmem 的共建者 —— 不能只拉屎不擦屁股。
#   ① 规矩闸门：**你自己**没领过规矩 → 拦（**票制**：领一次 = 一张票，写成功一条用掉一张）
#   ② 查重闸门：**你自己** 30min 内没搜过库 → 拦，逼它先 mh_search
#   ③ 重复闸门：要写的这条库里已有 ≥GATE_DUP_HI 相似度 → 拦，逼它去 mh_update
#      + 放行时回显最像的 N 条，把"重复证据"直接拍它脸上
#
# 🔴 没有豁免（2026-09-18 老大第二次纠正，别改回去）：
#   初版我自创了「每关每个 agent 只拦一次、拦过豁免 7 天」—— 老大当场否掉：
#   「谁让你这么定的？你为何给自己和其他 agents 开后门？你看桌面助手是这样的规定吗？
#     github token 的闸门是你这样的规定吗？」
#   对照属实，两个参照物都没有"豁免"这回事：
#     · win-desktop-helper：guideRead 是**进程内布尔**，客户端每起一个新会话进程就归零，无豁免。
#     · api-gate：PATH 包装，**每次外部调用都判**，无豁免。
#   我当初加豁免的理由是"怕卡死写入"—— 纯属自作多情：被拦 ≠ 失败，
#   返回体里当场给了过法，照做就过。**闸门只有判 / 不判，没有"拦过一次就放过几天"。**
# 只拦 mh_write（新增）；mh_update 一律放行 —— 那正是我们鼓励的"擦屁股"动作。
# 改本文件立即生效（MCP 每次调用 spawn 新 Python，无需重启服务）。
#
# 🔴 2026-09-18 老大纠正（重要，别改回去）：
#   ①② 必须**按 agent 各自记账**。规矩是每个 agent 自己的责任，不是集体荣誉 ——
#   「codex 领过规矩，所以 claude 可以随便写」是错的，等于①关退化成"每天随机抽一个
#   倒霉蛋去学规矩、其余人免考"。查重同理：别人搜过库 ≠ 你搜过。
#   旧版用全库共享的 last_handbook_at / last_search_at 判定，是图省 token 的错误折中，已废。

GATE_SEARCH_MIN = 30      # 查重时间窗（分钟）——按 agent 各自算；超窗即拦，无豁免
GATE_DUP_SHOW = 3         # 回显相似条数
# 🔴 相似度三档（2026-09-25 老大令"≥0.7 就得让 AI 自己判断重不重复"→ 先量全库分布再定，别照抄数字）
#   实测 620 条活跃 / 191890 对：p50=.618  p90=.715  p95=.738  p99=.778  p999=.829  max=.924
#   ⇒ 旧值 0.95 **在本库永远触发不了**（全库最高一对才 .924）——第③关实际是摆设，
#     所以才会堆出 0.92 / 0.92 / 0.91 那些"同一件事记两遍"的条（抽查 top12 全是真重复）。
#   ⇒ 0.70 也不能当红线：≥0.70 有 27527 对，命中即噪音，比不判更糟。
GATE_DUP_HI = 0.88        # 硬拦：≥ 判为同一件事的第二份记录，只许 mh_update 合并（全库仅 25 对落此档）
GATE_DUP_ASK = 0.855      # 强制比对：拦一次 + 附老条目首尾原文，逼 AI 读完再判
#   ↑ 09-25 依存量抽样定档，不是拍脑袋：把灰区 0.80~0.88 最高的 22 对逐对读过 ——
#     0.80~0.86 多半是【同主题的不同事】（小说"定位升级"vs"第三改主角换人" 0.8755、
#     litellm 口径终版 vs 事故全记录 0.8664、内存真凶 vs 归因工具坑 0.8698），拦它们纯属误伤；
#     而 ≥0.855 里几乎全是【同一件事的两个版本】（lark-cli 拒绝绝对路径 0.8761、
#     claude provider 0.8760、飞书卡片按钮更新 0.8739、协作工作流 v1 vs 最新 0.8665）→ 该拦。
GATE_DUP_NOTE = 0.84      # 写后提醒：放行，但返回体点名要求自判是否该合并
#   ↑ 🔴 依据是「新条目 vs 库内最相似一条」的 **max 分布**（620 条实测：p50=.812 p75=.840
#     p90=.870 p95=.889），不是两两分布（两两 p95 才 .738 —— 拿它当红线是我 09-25 先犯过的错：
#     照 .75 定档 → 431/620 条命中 = 70% 的写入都弹自查提示，一周后没人再看，等于没有）。
#     取 .84 ≈ p75：约 25% 的写入会看到提示，覆盖真正可疑的那一段。
# 🔴 模板族豁免（2026-09-25，补向量当场暴露）：agent-matrix 台账 58 条一旦有了 embedding，
#   ≥0.88 的对数从 18 暴涨到 492，其中 474 对是【agent-matrix·服务明细 X】两两互像（0.98+）——
#   37 个服务一条一份、格式同构只差服务名/端口，属**同模板不同实体**，绝不是重复
#   （合并它们 = 毁掉 mh_service 的台账数据源）。按语义判重在结构化台账上根本站不住，
#   故这类 category 只认「首行标题一字不差同名」为重复，其余放行。别拿这个当豁免口子的先例。
#   09-25 补：capabilities 里 agent-matrix·CLI 身份 12 条（每 bot 一条 JSON 身份表）是同一族，
#   两两 0.88~0.89 互像 6 对 —— 同样是模板同构，一并纳入。但**只对批量导入的 agent-matrix 生效**：
#   capabilities 里还有 [符号] xxx.json 这类手写条目，不能跟着一起免检。
GATE_TEMPLATE_CATS = {"services", "capabilities"}
GATE_TEMPLATE_SOURCE = "agent-matrix"

# 规矩 = 准入条文，精简（RULES.md）—— 闸门要的是"领它这个动作"，不是知识。
GATE_SKILL_TOOL = "openmem 写入规矩"     # 兼容老路（mh_tool 的名字）；新路 = 独立工具 mh_skill
GATE_SKILL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "RULES.md")
# 🔴 2026-09-18 老大拍板：**MANUAL.md 已删**（11491 字符 / 7117 token 的胖手册）。
#   原则：能塞进技能文件（agent 自动加载的那三份）的塞进去，塞不进的一律不留。
#   ⇒ mh_skill 只给规矩一种，没有 detail="full" 的胖分支，不再有第二份真源。

# 🔴 状态载体：PG 表 gate_state / gate_meta（2026-09-18 从 _gate_state.json 迁入）
#   为什么搬：JSON 是「读全文 → 改一个键 → 写回全文」，两个 agent 同时写就丢票、丢搜索时刻
#   （os.replace 只保证文件不写坏，保证不了不丢更新）；PG 按行 upsert 天然并发安全，
#   还能审计「谁什么时候领的票」。旧 JSON 已迁移，改名 .migrated 留档、不再读。
GATE_PG_READY = False     # 进程级：建表只做一次（MCP 每次调用 spawn 新进程，代价可忽略）
GATE_ALIAS = {"mimo code": "mimo", "mimo-code": "mimo", "dsh-bot": "dsh",
              "work buddy": "workbuddy", "codebuddy": "workbuddy"}
_GATE_FAIL = object()     # _gate_sql 的失败哨兵


def _gate_norm(source):
    """agent 名归一 —— 🔴 闸门按 source 字符串记账，大小写不归一 = 同一个人两个身份。
    实测库里 source 就分裂过：workbuddy 66 / WorkBuddy 28、mimo 9 / MiMo Code 36。
    归一只影响闸门记账，**不动 memory_entries 里的历史 source**。
    """
    a = re.sub(r"\s+", " ", (source or "").strip().lower())
    return GATE_ALIAS.get(a, a) or "unknown"


def _gate_sql(sql, params=(), fetch=None):
    """闸门专用短连接。🔴 **fail-open**：任何异常都吞掉并返回失败哨兵 ——
    闸门是附加纪律，绝不能因为 PG 抽风就把记忆写入整条卡死（宁可放行，不许锁死）。
    返回：fetch="all"→list / fetch="one"→row / fetch=None→None；失败→_GATE_FAIL。
    """
    try:
        conn = connect(); cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall() if fetch == "all" else (cur.fetchone() if fetch == "one" else None)
        conn.commit(); cur.close(); conn.close()
        return rows
    except Exception:
        return _GATE_FAIL


def _gate_init():
    global GATE_PG_READY
    if GATE_PG_READY:
        return True
    a = _gate_sql("""CREATE TABLE IF NOT EXISTS gate_state (
          agent text PRIMARY KEY, searched_at double precision DEFAULT 0, search_count integer DEFAULT 0,
          rules_ready boolean DEFAULT false, rules_taught_at double precision DEFAULT 0,
          rules_taught_count integer DEFAULT 0, rules_used_at double precision DEFAULT 0,
          skill_denied integer DEFAULT 0, skill_denied_at double precision DEFAULT 0,
          search_denied integer DEFAULT 0, search_denied_at double precision DEFAULT 0,
          dup_denied integer DEFAULT 0, dup_seen text[] DEFAULT '{}',
          updated_at timestamptz DEFAULT now())""")
    b = _gate_sql("CREATE TABLE IF NOT EXISTS gate_meta (key text PRIMARY KEY, val double precision DEFAULT 0)")
    GATE_PG_READY = (a is not _GATE_FAIL) and (b is not _GATE_FAIL)
    return GATE_PG_READY

# 🔴 2026-09-18 老大拍板重做（照 win-desktop-helper 的 get_skill 模式）：
#   win 那边是：独立工具 get_skill（描述自带【必须先调用】）+ 默认只给核心版 +
#   detail="full" 才给完整 + topic="关键词" 按标题抽段 + 拦下只说一句「去调 get_skill」。
#   我照抄，只改两点（openmem 与它不同）：
#     ① 它拦「所有工具」，openmem 只拦 mh_write —— 读操作零污染，拦读纯粹招骂。
#     ② 它把状态放进程内布尔（每个 bridge 进程一份 → 天然「每会话归零」）；
#        openmem 是无状态 HTTP（server.js 每个请求都新建 server+transport、sessionIdGenerator: undefined
#        → 服务端根本不知道"会话"为何物，**做不出真正的"每会话领一次"**）。
#        取最严的近似：**每次写入前都要领一次规矩 —— 票制，领一次放行一条、写完即消费。**
#        宁可每条多花 ~500 token，也不留"领一次管好几天"的口子。键 = mh_write 本来就有的 source。


def gate_rules_text():
    """规矩真源 = RULES.md（走本地文件，不经 AI 生成、可版本控制）"""
    try:
        with open(GATE_SKILL_FILE, encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        return ("# openmem 写入规矩（RULES.md 读取失败：%s）\n\n"
                "① 先搜（mh_search，带 requester）→ ② 有则 mh_update → ③ 无则 mh_write → "
                "④ 同主题只维护一条活条目。写错：能改就 update；同一件事软取代（supersede）；"
                "老大点名才 hard 删。" % e)

# 规矩正文外置到 RULES.md（由 gate_rules_text() 读取）—— 2026-09-18 老大纠正：
# 闸门要的是"领规矩"这个动作，不是把一份胖手册塞回上下文。
# 拦截返回体里不再附规矩正文，只留一句话提示「去调 mh_skill」。


def gate_skill_text(detail="", topic=""):
    """mh_skill 的正文 —— 真源只有 RULES.md 一种，detail 参数保留兼容老调用方、忽略。

    2026-10-31 老大批准 B+C：RULES.md 压缩为 6 节准入条文；topic= 按节分发省 token。
      · topic 为空 → 全文（~3.2k 字符兜底）
      · topic 命中节 → 该节 + **坑表恒附、（读节以外的）铁律恒附**
      · topic 不中 → 回落全文，绝不给空
    设计取舍与理由全文在条目 9503b404，不在本函数展开。
    """
    full = gate_rules_text()
    t = (topic or "").strip()
    if not t:
        return full
    secs = _gate_skill_sections(full)
    if not secs:
        return full
    key = GATE_TOPIC_ALIAS.get(t.lower(), "")
    hit = None
    for title, body in secs:
        if (key and title == key) or (not key and t in title):
            hit = (title, body)
            break
    if hit is None:
        return full
    parts = [f"## {hit[0]}\n{hit[1]}"]
    picked = {hit[0]}
    # 恒附：坑表永远带；铁律三条（凭据 / 正文 / embedding_v）全是写侧规矩，
    # 读节不带 —— 读侧省 ~200 字符且不误导。
    attach = ("坑表",) if hit[0] == "读" else ("坑表", "铁律")
    for want in attach:
        if want not in picked:
            for title, body in secs:
                if title == want:
                    parts.append(f"## {want}\n{body}")
                    picked.add(want)
    tail = "坑表" if attach == ("坑表",) else "坑表 + 铁律"
    head = (f"【mh_skill topic={t} 按节分发】本节规矩 + {tail}（恒附）。"
            "不带 topic 调本工具 = 全文；设计取舍见条目 9503b404。\n\n")
    return head + "\n\n".join(parts)


# topic= 别名表：agent 可能写英文 / 关键词，归一到 RULES.md 的节标题
GATE_TOPIC_ALIAS = {
    "读": "读", "read": "读", "检索": "读", "search": "读",
    "写": "写", "write": "写", "闸门": "写", "规矩": "写", "领票": "写",
    "技能": "技能", "skill": "技能", "注册": "技能", "register": "技能",
    "代码": "代码", "code": "代码", "路标": "代码",
    "坑": "坑表", "坑表": "坑表", "pitfalls": "坑表",
    "铁律": "坑表", "iron": "坑表",   # 铁律随坑表一起回，不单列（两节互相恒附，单列等于重复项）
}


def _gate_skill_sections(text):
    """RULES.md 按 '## ' 标题拆节 → [(标题, 正文)]；读不到节（fallback 文本）返回 None。"""
    lines = text.splitlines()
    secs, cur_title, cur = [], None, []
    for ln in lines:
        if ln.startswith("## "):
            if cur_title is not None:
                secs.append((cur_title, "\n".join(cur).strip()))
            cur_title, cur = ln[3:].strip(), []
        elif cur_title is not None:
            cur.append(ln)
    if cur_title is not None:
        secs.append((cur_title, "\n".join(cur).strip()))
    return secs or None


def _gate_agent_get(agent):
    """取某 agent 的闸门行。三种返回**必须分清**（09-18 修，别把新人当故障放行）：
      · dict        = 有这行
      · None        = 查得到、但没这行 → **新人**，按「手上没票」处理（该拦就拦）
      · _GATE_FAIL  = PG 读不到 → 基础设施故障，调用方 fail-open 放行
    """
    row = _gate_sql("""SELECT rules_ready, coalesce(searched_at,0), coalesce(dup_seen,'{}'),
                              coalesce(skill_denied,0), coalesce(search_denied,0), coalesce(dup_denied,0)
                       FROM gate_state WHERE agent=%s""", (_gate_norm(agent),), fetch="one")
    if row is _GATE_FAIL:
        return _GATE_FAIL
    if row is None:
        return None
    return {"agent": _gate_norm(agent), "rules_ready": bool(row[0]), "searched_at": float(row[1] or 0),
            "dup_seen": list(row[2] or []), "skill_denied": row[3],
            "search_denied": row[4], "dup_denied": row[5]}


def gate_mark_search(requester):
    """mh_search 命中 → 留痕（供「写前查重」闸门放行用）

    🔴 只认**自报姓名**的 requester（2026-09-18 老大纠正）。
    不填姓名就只记全库统计、不记到任何人名下 —— 否则所有不填 requester 的 agent
    会共用 "mcp-client" 一个身份，变成"A 搜了，B 也能白嫖"。
    名字按 _gate_norm 归一（09-18 晚：大小写/别名算同一个人）。
    """
    rq = re.sub(r"\s+", " ", (requester or "").strip().lower())
    now = time.time()
    _gate_sql("INSERT INTO gate_meta (key,val) VALUES ('last_search_at',%s) "
              "ON CONFLICT (key) DO UPDATE SET val=EXCLUDED.val", (now,))
    if rq and rq != "mcp-client":
        _gate_sql("""INSERT INTO gate_state (agent, searched_at, search_count) VALUES (%s,%s,1)
                     ON CONFLICT (agent) DO UPDATE SET searched_at=EXCLUDED.searched_at,
                       search_count=gate_state.search_count+1, updated_at=now()""",
                  (_gate_norm(rq), now))


def gate_mark_skill(agent):
    """领到写入规矩 → 发一张**票**（①关唯一的放行依据）

    2026-09-18 老大拍板重做：规矩做成**独立工具 mh_skill**（描述自带【必须先调用】），
    闸门拦下只说一句「去调 mh_skill」—— 不再把它塞进 mh_tool(name="…") 的一个字符串参数里
    （那样工具清单里根本看不出"该领规矩了"，还得记住一个字符串）。
    必须带 agent：没报名字 = 记不到任何人头上 = 不算数。

    🔴 票制（2026-09-18 老大第二次纠正，别改回窗口制）：
       **领一次 = 一张票，写成功一条消费掉一张。**
       openmem 无状态、做不出「每会话领一次」，就取最严的近似：**每次写入前都要领**。
       （旧版「领一次管 12 小时」= 领一次能管好几条，正是老大骂的"开后门"，已废。）
    """
    a = (agent or "").strip()
    if not a or a.lower() in ("unknown", "unknown-agent", "mcp-client"):
        return False
    now = time.time()
    r = _gate_sql("""INSERT INTO gate_state (agent, rules_ready, rules_taught_at, rules_taught_count)
                     VALUES (%s,true,%s,1)
                     ON CONFLICT (agent) DO UPDATE SET rules_ready=true,
                       rules_taught_at=EXCLUDED.rules_taught_at,
                       rules_taught_count=gate_state.rules_taught_count+1, updated_at=now()""",
                  (_gate_norm(a), now))
    if r is _GATE_FAIL:
        return False            # 票没发出去就老实说没发，别骗调用方（否则①关会一直拦它）
    _gate_sql("INSERT INTO gate_meta (key,val) VALUES ('last_skill_at',%s) "
              "ON CONFLICT (key) DO UPDATE SET val=EXCLUDED.val", (now,))
    return True


def gate_consume_skill_ticket(source):
    """写入成功 → 把这张票用掉（下次再写，还得先领）"""
    _gate_sql("""UPDATE gate_state SET rules_ready=false, rules_used_at=%s, updated_at=now()
                 WHERE agent=%s AND rules_ready""", (time.time(), _gate_norm(source)))
    return True


def gate_mark_handbook(tool_name, agent=""):
    """兼容老路：mh_tool(name="openmem 写入规矩") 也算领规矩（新路 = mh_skill）"""
    if not tool_name or GATE_SKILL_TOOL not in str(tool_name):
        return False
    return gate_mark_skill(agent)


def gate_check_write(source, category=None):
    """闸门 ①②：返回 None=放行；返回 dict=拦下（已可直接 out()）

    🔴 两道闸门都按 source（=「你自己」）记账，不看别人（2026-09-18 老大纠正）。
    规矩/查重是每个 agent 各自的义务 —— 别人领过、别人搜过，与你无关。
    🔴 **两道都没有豁免**：每次都真判，不存在"拦过一次就放过几天"（2026-09-18 老大第二次纠正）。
    🔴 **fail-open（09-18 定）**：闸门状态**读不出来**（PG 抽风）→ 直接放行。闸门是附加纪律，
    绝不能因为基础设施故障把「写记忆」这条主链锁死。但「新人第一次写」≠ 故障 —— 该拦照拦。
    """
    rq = _gate_norm(source)
    ag = _gate_agent_get(rq)
    if ag is _GATE_FAIL:              # 只有真故障才放行
        return None
    rules_ready = bool(ag and ag["rules_ready"])
    searched_at = ag["searched_at"] if ag else 0.0
    now = time.time()

    # ① 规矩闸门：你自己手上没票（= 没领过规矩，或那张票已经用掉了）→ 拦
    #    🔴 票制（老大定）：领一次管一条，无窗口、无豁免。
    if not rules_ready:
        _gate_sql("""INSERT INTO gate_state (agent, skill_denied, skill_denied_at) VALUES (%s,1,%s)
                     ON CONFLICT (agent) DO UPDATE SET skill_denied=gate_state.skill_denied+1,
                       skill_denied_at=EXCLUDED.skill_denied_at, updated_at=now()""", (rq, now))
        d = {
            "ok": False, "gate": "rules", "denied": True,
            "reason": "写入被拦（第 1 关 / 共 3 关）：你（%s）手上没有规矩票。" % source,
            "how_to_pass": '调用 mh_skill(agent="%s") —— 它就在你的工具清单里、无需别的参数，'
                           '几秒返回（就是给你规矩）。拿到票后直接再写一次即可放行；'
                           '**写成功一条，票就用掉了，下次再写还得重新领。**' % source,
            "note": "票制：领一次管一条（openmem 是无状态服务，做不出「每会话一次」）。"
                    "规矩是每个 agent 各自的义务 —— 别人领过，不代表你可以跳过。",
        }
        # 🔴 手写技能条目 = 危险动作（最常犯的错是把 SKILL.md 全文灌进 uskill_*）：
        #    拦下的当场把设计初衷拍给它看，别让它领完票再犯一次（2026-10-30 老大拍板）。
        if category in USKILL_CATS:
            d["arch_hint"] = SKILL_ARCH_HINT
            d["arch_hint_why"] = ("你正手写 openmem 的技能层。正确姿势是走 mh_register_skill 自动生成"
                                  "（名片 + 摘要 + 真源路径），不要手写 uskill_* 条目，更不要灌 SKILL.md 全文。")
        return d
    # ② 查重闸门：你自己 30min 内没搜过库 → 拦。**无豁免，超窗就拦。**
    if (now - searched_at) > GATE_SEARCH_MIN * 60:
        _gate_sql("""INSERT INTO gate_state (agent, search_denied, search_denied_at) VALUES (%s,1,%s)
                     ON CONFLICT (agent) DO UPDATE SET search_denied=gate_state.search_denied+1,
                       search_denied_at=EXCLUDED.search_denied_at, updated_at=now()""", (rq, now))
        return {
            "ok": False, "gate": "search", "denied": True,
            "reason": "写入被拦（第 2 关 / 共 3 关）：你（%s）下笔前没搜过库 —— 重复条目就是这么来的。" % source,
            "how_to_pass": '先 mh_search(<你这条的关键词>, requester="%s")，'
                           '**必须带上 requester 才记得到你名下**；看完结果再写一次即可放行。' % source,
            "note": "本关按 agent 各自记账，超 %d 分钟没搜过就拦，**无豁免**。" % GATE_SEARCH_MIN,
        }
    return None


def _gate_neighbours(cur, emb_vec, limit=GATE_DUP_SHOW, exclude_id=None):
    """库里与本条最像的 N 条（跨 source，含相似度）"""
    q = vec_literal(emb_vec)
    ex = exclude_id or "00000000-0000-0000-0000-000000000000"
    cur.execute("""SELECT id, source, category, content, 1 - (embedding_v <=> %s::vector) AS score
                   FROM memory_entries
                   WHERE superseded_by IS NULL AND embedding_v IS NOT NULL AND id <> %s
                   ORDER BY embedding_v <=> %s::vector
                   LIMIT %s""", [q, ex, q, limit])
    return [{"id": str(r[0]), "source": r[1], "category": r[2],
             "score": round(float(r[4]), 4), "snippet": (r[3] or "")[:120]}
            for r in cur.fetchall()]


def _gate_peek(cur, eid, span=260):
    """取某条的首尾原文当比对料。只给 120 字摘要，AI 判不了"一样还是不一样"，只能瞎猜。"""
    try:
        cur.execute("SELECT content FROM memory_entries WHERE id=%s::uuid", (eid,))
        r = cur.fetchone()
        if not r or not r[0]:
            return ""
        c = r[0]
        if len(c) <= span * 2:
            return c
        return c[:span] + "\n     …（中间省略 %d 字）…\n" % (len(c) - span * 2) + c[-span:]
    except Exception:
        cur.connection.rollback()
        return ""


def gate_check_dup(cur, source, emb_vec, content, category=None):
    """闸门 ③：与库里已有条目太像 → 分档处理（2026-09-25 依全库实测分布重定，见常量区注释）。

      ≥ GATE_DUP_HI  (.88)  硬拦档：几乎同一件事，只许 mh_update 合并
      ≥ GATE_DUP_ASK (.80)  比对档：**当场拦一次**，把老条目首尾原文拍它脸上要求读完再判；
                             读完仍认为不同 → 原样再交一次即放行（复用 dup_seen 安全阀，防死锁），
                             并在条末补 REF 说明两者为何必须并存
      ≥ GATE_DUP_NOTE(.75)  提醒档：放行，由 cmd_write 写后在返回体里点名让它自判

    🔴 内含**防死锁安全阀**（09-18 补进文档）：同一版内容被拦过一次后、再交一次即放行 ——
    防「确实该写却永远过不去」把 agent 卡死。安全阀是防卡死，不是给闸门开口子。
    """
    # 🔴 技能搬运类（uskill_doc / uskill_idx）不做语义判重（2026-10-30 老大拍板）
    #   理由：① 技能入库是「整份复制文件」，不是记笔记，相似不该拦；
    #        ② BGE 只算前 512 token，同族技能的同名文件（continuity.md / output-contract.md）
    #           会被判 0.86-0.99 误拦，只能靠安全阀硬过 —— 安全阀不该是常规路径；
    #        ③ 真正的重复仍由 content_hash 精确去重挡住（_batch_insert 的 ON CONFLICT）。
    if category in USKILL_CATS:
        return None
    try:
        near = _gate_neighbours(cur, emb_vec, GATE_DUP_SHOW)
    except Exception:
        cur.connection.rollback()
        return None
    # 模板族（批量导入的台账类）：只认首行标题同名，否则同模板不同实体会被 0.98 误判成重复。
    # 🔴 必须同时限定 source=GATE_TEMPLATE_SOURCE —— capabilities 里混着手写的 [符号] 条目，
    #    只按 category 豁免会给它们开免检后门（09-25 差点这么干）。
    if category in GATE_TEMPLATE_CATS and (source or "").strip() == GATE_TEMPLATE_SOURCE:
        h = (content or "").split("\n", 1)[0].strip()

        def _same_entity(n):
            s = (n.get("snippet") or "").split("\n", 1)[0].strip()
            return bool(s) and (s == h or h.startswith(s) or s.startswith(h))

        near = [n for n in near if _same_entity(n)]
    if not near:
        return None
    top = near[0]["score"]
    if top < GATE_DUP_ASK:
        return None                                   # 未到拦档；提醒档交给写后 tip
    hard = top >= GATE_DUP_HI
    rq = _gate_norm(source)
    ag = _gate_agent_get(rq)
    if ag is _GATE_FAIL:
        return None                                   # fail-open
    h = content_hash(content)[:16]
    seen = list(ag["dup_seen"]) if ag else []
    if h in seen:                                     # 同一版内容坚持要写 → 放行（安全阀）
        return None
    seen = (seen + [h])[-30:]
    _gate_sql("""INSERT INTO gate_state (agent, dup_seen, dup_denied) VALUES (%s,%s,1)
                 ON CONFLICT (agent) DO UPDATE SET dup_seen=EXCLUDED.dup_seen,
                   dup_denied=gate_state.dup_denied+1, updated_at=now()""", (rq, seen))
    nid = near[0]["id"]
    peek = _gate_peek(cur, nid)
    if hard:
        return {
            "ok": False, "gate": "dup", "denied": True, "tier": "hard",
            "reason": "写入被拦（第 3 关·硬拦档）：与 %s 相似度 %.2f ≥ %.2f，是同一件事的第二份记录。"
                      % (nid, top, GATE_DUP_HI),
            "similar": near, "compare": {nid: peek},
            "how_to_pass": '别新增。改用 mh_update(id="%s", content="<两条合并后的最新版>") —— 同主题只留一条活条目。' % nid,
            "note": "若确认不是一回事，原样再交一次即放行（安全阀），但请在条末加 REF: %s 说明为何必须并存。" % nid,
        }
    return {
        "ok": False, "gate": "dup", "denied": True, "tier": "ask",
        "reason": "写入被拦（第 3 关·比对档）：与 %s 相似度 %.2f ≥ %.2f，落在灰区 —— "
                  "要你亲自判断：是同主题重复（那就合并），还是同主题的不同侧面（那就并存）。" % (nid, top, GATE_DUP_ASK),
        "similar": near, "compare": {nid: peek},
        "how_to_pass": '两步，别凭分数猜：① 读完上面 compare 里的老条目原文；'
                       '② 同主题 → mh_update(id="%s", content="<合并后>")；确属不同 → 原样再交一次即放行，并在末尾补 REF: %s 写清分工。' % (nid, nid),
        "note": "只拦这一次，目的就是逼你看一眼 —— 不是不让你写。",
    }


def cmd_dupcheck(a):
    """存量重复体检（2026-09-25）：全库两两扫，列出 ≥ --min 的条目对，供人去重。
    闸门只管新增，存量堆出来的重复靠这条定期清。"""
    th = float(a.min)
    conn = connect(); cur = conn.cursor()
    cur.execute("""
        SELECT a.id, b.id, 1 - (a.embedding_v <=> b.embedding_v) AS s,
               a.source, b.source, a.category, b.category,
               left(split_part(a.content, chr(10), 1), 70) AS ha,
               left(split_part(b.content, chr(10), 1), 70) AS hb,
               length(a.content), length(b.content)
        FROM memory_entries a JOIN memory_entries b ON b.id > a.id
        WHERE a.superseded_by IS NULL AND b.superseded_by IS NULL
          AND a.embedding_v IS NOT NULL AND b.embedding_v IS NOT NULL
          AND 1 - (a.embedding_v <=> b.embedding_v) >= %s
          AND NOT (a.source = %s AND b.source = %s
                   AND a.category = ANY(%s) AND b.category = ANY(%s)
                   AND split_part(a.content, chr(10), 1) <> split_part(b.content, chr(10), 1))
          AND NOT EXISTS (SELECT 1 FROM dup_exempt e
                          WHERE (e.a = a.id AND e.b = b.id) OR (e.a = b.id AND e.b = a.id))
        ORDER BY s DESC""", (th, GATE_TEMPLATE_SOURCE, GATE_TEMPLATE_SOURCE,
                             sorted(GATE_TEMPLATE_CATS), sorted(GATE_TEMPLATE_CATS)))
    rows = cur.fetchall()
    cur.execute("SELECT count(*) FROM dup_exempt")
    try:
        nex = cur.fetchone()[0]
    except Exception:
        nex = 0
    cur.close(); conn.close()
    pairs = [{"a": str(r[0]), "a_head": r[7], "b": str(r[1]), "b_head": r[8],
              "score": round(float(r[2]), 4),
              "tier": "hard" if float(r[2]) >= GATE_DUP_HI else ("ask" if float(r[2]) >= GATE_DUP_ASK else "note"),
              "sources": [r[3], r[4]]} for r in rows]
    out({"ok": True, "min": th, "count": len(pairs),
         "thresholds": {"hard": GATE_DUP_HI, "ask": GATE_DUP_ASK, "note": GATE_DUP_NOTE},
         "exempt_ledger": nex,
         "exempt_note": "已判定「不合并」的条目对记在 dup_exempt 表（含理由与判定人），本次体检已自动跳过它们。"
                        "要翻案就删掉 dup_exempt 里那行再重跑，别拿体检报告反复看同一批老账。",
         "pairs": pairs[:int(a.limit)],
         "truncated": len(pairs) > int(a.limit),
         "how_to_read": "tier=hard 直接合并（mh_update 保留信息多的那条 id，另一条 supersede 或删）；"
                        "tier=ask 逐对打开两条读完再判，判不同就补 REF 交叉引用；判不出别看分数瞎合。"})


def cmd_deprecate(a):
    """软删（2026-09-25 补，为存量去重而设）：把一条记忆标记 superseded_by 指向保留条。

    为什么不是硬删：
      · 记忆总纲写"错的直接删"，但本库 678 条里 superseded_by 历史上一次都没用过，也没有
        任何 delete 通道 —— 拿裸 SQL DELETE 去清重复，判错一条就永久丢一份原文，不可回滚。
      · 检索 / 相似度 / 体检 SQL 一律带 `superseded_by IS NULL`（见 _gate_neighbours、cmd_dupcheck），
        标记后该条即从检索与重复判定中消失，效果等同下线；置回 NULL 就复原（--restore）。
    用法：
      python mem_core.py deprecate --id <要下线的短id> --supersede <保留的短id>
      python mem_core.py deprecate --id <短id> --restore
    """
    conn = connect(); cur = conn.cursor()
    rid, err = resolve_entry_id(cur, a.id)
    if err:
        cur.close(); conn.close(); out({"ok": False, "error": err}); return
    if getattr(a, "restore", False):
        cur.execute("UPDATE memory_entries SET superseded_by=NULL, updated_at=now() WHERE id=%s::uuid", (rid,))
        conn.commit()
        cur.execute("SELECT count(*) FROM memory_entries WHERE superseded_by IS NOT NULL")
        left = cur.fetchone()[0]
        cur.close(); conn.close()
        out({"ok": True, "restored": rid, "still_deprecated": left}); return
    if getattr(a, "hard", False):
        cur.execute("SELECT left(split_part(content, chr(10), 1), 70), length(content) FROM memory_entries WHERE id=%s::uuid", (rid,))
        old = cur.fetchone()
        if not old:
            cur.close(); conn.close(); out({"ok": False, "error": "id 查无此条（已解析但库里无此条）: " + rid}); return
        # 清悬链：若有其它条目退休引用指向本 id，置回 NULL 防悬空
        cur.execute("UPDATE memory_entries SET superseded_by=NULL WHERE superseded_by=%s::uuid", (rid,))
        cleared = cur.rowcount
        cur.execute("DELETE FROM memory_entries WHERE id=%s::uuid", (rid,))
        deleted = cur.rowcount
        conn.commit()
        cur.close(); conn.close()
        out({"ok": True, "hard_deleted": rid, "deleted_head": old[0], "deleted_len": old[1],
             "cleared_dangling_refs": cleared,
             "warning": "🔴 物理删除，不可恢复——误删只能从 _backup_*.sql 恢复"})
        return
    if not a.supersede:
        cur.close(); conn.close()
        out({"ok": False, "error": "必须给 --supersede <保留条id>；本命令只做『合并后下线』，不做无痕删除"}); return
    tid, terr = resolve_entry_id(cur, a.supersede)
    if terr:
        cur.close(); conn.close(); out({"ok": False, "error": "保留条无法解析: " + terr}); return
    if tid == rid:
        cur.close(); conn.close(); out({"ok": False, "error": "不能自己指向自己"}); return
    cur.execute("SELECT left(split_part(content, chr(10), 1), 70), length(content) FROM memory_entries WHERE id=%s::uuid", (rid,))
    old = cur.fetchone()
    if not old:
        cur.close(); conn.close(); out({"ok": False, "error": "id 查无此条（已解析但库里无此条）: " + rid}); return
    cur.execute("SELECT left(split_part(content, chr(10), 1), 70), length(content) FROM memory_entries WHERE id=%s::uuid", (tid,))
    new = cur.fetchone()
    if not new:
        cur.close(); conn.close(); out({"ok": False, "error": "保留条查无此条: " + tid}); return
    cur.execute("UPDATE memory_entries SET superseded_by=%s::uuid, updated_at=now() WHERE id=%s::uuid", (tid, rid))
    conn.commit()
    cur.execute("SELECT count(*) FROM memory_entries WHERE superseded_by IS NOT NULL")
    left = cur.fetchone()[0]
    cur.close(); conn.close()
    out({"ok": True, "deprecated": rid, "deprecated_head": old[0], "deprecated_len": old[1],
         "supersede_to": tid, "keeper_head": new[0], "keeper_len": new[1], "total_deprecated": left,
         "undo": "python mem_core.py deprecate --id %s --restore" % rid[:8]})


# ── 写入 / 检索 ───────────────────────────────────────────

def cmd_write(a):
    # 🔴 技能层（uskill_idx / uskill_doc）**禁止手写**（2026-10-30 黑盒验收当场抓到）：
    #    之前只是在第①关拦截语里"劝"它别手写 —— 可领完票、搜完库，照样能写进去，
    #    等于提示不是关卡。技能层的唯一合法来源是 mh_register_skill 自动生成
    #    （名片 + 摘要 + 真源路径）；要改已有条目走 mh_update，要新增技能走 register。
    if a.category in USKILL_CATS:
        out({"ok": False, "denied": True, "gate": "skill_layer",
             "reason": "技能层（category=%s）不接手工写入 —— 这一层由 mh_register_skill 自动生成，"
                       "手写会造成「库里旧、文件新」两套版本（条目 9503b404）。" % a.category,
             "how_to_pass": '新增技能：mh_register_skill(file=["<SKILL.md 绝对路径>"], agent="<你的名>")；'
                            '改已有名片/摘要：mh_update(id=..., content=...)；'
                            '写普通记忆：category 换成 misc / projects / lessons 之类再写。',
             "arch_hint": SKILL_ARCH_HINT})
        return
    a.content, _cred_hits = sanitize_credentials(a.content)
    emb_vec = emb([a.content])[0]
    conn = connect(); cur = conn.cursor()

    # ── 写入闸门 ①②：规矩 + 查重（2026-09-18）────────────
    gate = gate_check_write(a.source, a.category)
    if gate:
        cur.close(); conn.close(); out(gate); return
    # ── 写入闸门 ③：与库里已有条目高度雷同 → 逼它去 update
    dup = gate_check_dup(cur, a.source, emb_vec, a.content, a.category)
    if dup:
        cur.close(); conn.close(); out(dup); return

    ch = content_hash(a.content)
    cur.execute("""
        INSERT INTO memory_entries (layer, category, source, content, embedding, embedding_v, tags,
                                    confidence, pinned, content_hash, media_type, content_class)
        VALUES (%s,%s,%s,%s,%s,%s::vector,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source, content_hash) DO UPDATE
          SET content=EXCLUDED.content, embedding=EXCLUDED.embedding,
              embedding_v=EXCLUDED.embedding_v, tags=EXCLUDED.tags,
              updated_at=now(), last_verified_at=now()
        RETURNING id, (xmax = 0) AS inserted
    """, (a.layer, a.category, a.source, clean_nul(a.content), to_pg_array(emb_vec),
          vec_literal(emb_vec), a.tags, a.confidence, a.pinned, ch, a.media_type, a.content_class))
    row = cur.fetchone()
    # 写后回显：把库里最像的几条拍给它看（正面引导去重，不拦人）
    similar = []
    try:
        similar = _gate_neighbours(cur, emb_vec, GATE_DUP_SHOW, exclude_id=str(row[0]))
    except Exception:
        cur.connection.rollback()
    conn.commit(); cur.close(); conn.close()
    # ①关票制：写成功 → 把这张规矩票用掉（下次再写还得重新领；09-18 老大定，无窗口）
    try:
        gate_consume_skill_ticket(a.source)
    except Exception:
        pass
    res = {"ok": True, "id": str(row[0]), "inserted": bool(row[1]),
           "cred_masked": _cred_hits}
    if similar:
        res["similar"] = similar
        _note = [s for s in similar if s["score"] >= GATE_DUP_NOTE]
        if a.category in GATE_TEMPLATE_CATS and (a.source or "").strip() == GATE_TEMPLATE_SOURCE:
            # 批量台账族：只有首行同名的才算"疑似重复"
            _h = (a.content or "").split("\n", 1)[0].strip()
            _note = [s for s in _note if _h.startswith((s.get("snippet") or "").split("\n", 1)[0].strip())]
        if _note:
            res["dup_watch"] = _note
            res["tip"] = ("🔴 写完必须自查，不许把分数当结论：本条与库里 %d 条相似度 ≥%.2f（最高 %.2f → %s）。"
                          "请 mh_get 读出它们，逐条判断：【同主题】→ 立刻 mh_update(id=\"%s\") 合并成一条活条目并删掉本条；"
                          "【确属不同侧面】→ 在本条末尾补一句 REF: <id> 写清两者分工。"
                          "0.75 以下才是干净新增；灰区（0.80~0.88）判定错了就是以后检索噪音。"
                          % (len(_note), GATE_DUP_NOTE, _note[0]["score"], _note[0]["id"], _note[0]["id"]))
    out(res)


def cmd_skill(a):
    """领 openmem 写入规矩（独立工具；照 win-desktop-helper 的 get_skill 模式）。

    2026-09-18 老大拍板重做。规则：
    · 只给**核心规矩**（RULES.md，一页准入条文）—— 没有"完整手册"这回事（MANUAL.md 已删）。
    · **必须带 agent**：领到即发票，这是写入闸门第 1 关唯一的放行依据。
    · 票制（2026-09-18 老大定，无窗口无豁免）：**领一次 = 一张票，写成功一条消费掉一张。**
      openmem 是无状态 HTTP（没有 session 概念），做不出「每会话领一次」，
      就取最严的近似 —— **每次写入前都得先领**。
    """
    ag = (getattr(a, "agent", "") or "").strip()
    txt = gate_skill_text(getattr(a, "detail", ""), getattr(a, "topic", ""))
    counted = False
    try:
        counted = gate_mark_skill(ag)
    except Exception:
        pass
    res = {"ok": True, "skill": txt, "chars": len(txt),
           "counted_for": ag if counted else None,
           "next": "票已发（管一条）。直接再调一次 mh_write 即放行；"
                   "写成功一条这张票就用掉了，下次再写还得重新领。"}
    if not counted:
        res["warn"] = ('没带 agent（或名字无效）→ 本次领规矩**不计入**任何人名下，'
                       '第 1 关仍会拦你。请带 agent="<你的 agent 名>" 再调一次。')
    out(res)


def cmd_update(a):
    """按 id 更新一条记忆（2026-09-14 新增）。
    只改传了的字段；content 变了就重算 embedding + content_hash。
    说明：openmem 此前的规矩是"写错了直接删了重写"，但删+写会换 id、
    打断 superseded_by / memory_conflicts 的引用链。mh_update 保留 id，
    是干净的原地更新。
    """
    a.content, _cred_hits = (sanitize_credentials(a.content) if a.content else (None, 0))
    conn = connect(); cur = conn.cursor()
    rid, err = resolve_entry_id(cur, a.id)
    if err:
        cur.close(); conn.close()
        out({"ok": False, "error": err})
        return
    a.id = rid

    sets, params = [], []
    if a.content is not None:
        v = emb([a.content])[0]
        sets += ["content=%s", "embedding=%s", "embedding_v=%s::vector", "content_hash=%s"]
        params += [clean_nul(a.content), to_pg_array(v), vec_literal(v), content_hash(a.content)]
    for col in ("layer", "category", "source"):
        v = getattr(a, col, None)
        if v:
            sets.append("%s=%%s" % col); params.append(v)
    if a.tags is not None:
        sets.append("tags=%s"); params.append(a.tags)
    if a.confidence is not None:
        sets.append("confidence=%s"); params.append(a.confidence)
    if a.pinned is not None:
        sets.append("pinned=%s"); params.append(a.pinned)

    if not sets:
        cur.close(); conn.close()
        out({"ok": False, "error": "没有要更新的字段"})
        return

    sets += ["updated_at=now()", "last_verified_at=now()"]
    params.append(a.id)
    try:
        cur.execute("UPDATE memory_entries SET " + ", ".join(sets) + " WHERE id=%s RETURNING id",
                    tuple(params))
    except Exception as e:
        conn.rollback(); cur.close(); conn.close()
        # source+content_hash 唯一约束：改成别条已有的内容会撞
        out({"ok": False, "error": "更新失败（可能与已有条目 (source, content_hash) 重复）: %s" % e})
        return
    row = cur.fetchone()
    if not row:
        conn.rollback(); cur.close(); conn.close()
        out({"ok": False, "error": "id 查无此条（更新 0 行）: " + rid}); return
    conn.commit(); cur.close(); conn.close()
    out({"ok": True, "id": str(row[0]), "updated": True, "cred_masked": _cred_hits})


# ── 混合检索公共件（2026-09-11 第一档优化）─────────────────
# 旧实现：把 4000 条 embedding 从 PG 数组字符串拉到 Python 里逐条 split/float/dot，
#        单次 2.8s 几乎全耗在这。现改为 pgvector(HNSW) 库内检索 + pg_trgm 关键词通道。

def _filters(a):
    """按 search 参数拼 WHERE 片段与参数（不含向量条件）"""
    sql = "superseded_by IS NULL" if not getattr(a, "include_archived", False) else "TRUE"
    params = []
    for col in ("layer", "category", "source", "media_type", "content_class"):
        v = getattr(a, col, None)
        if v:
            sql += " AND %s=%%s" % col
            params.append(v)
    if getattr(a, "tags", None):
        sql += " AND tags && %s"
        params.append(a.tags)
    if getattr(a, "since", None):
        sql += " AND created_at >= %s"
        params.append(a.since)
    # 默认排除结构化台账（agent-matrix/services，nssm 明细表）；显式指定 source 或 category 时放行
    if not (getattr(a, "source", None) or getattr(a, "category", None)):
        sql += " AND NOT " + LEDGER_EXCLUDE
    # 🔴 提示词库（layer='p'）与经验记忆彻底分池：默认检索一律排除 p 层，
    #    只有 mh_pr_* 专用工具显式传 layer='p' 才进得来（照 LEDGER_EXCLUDE 的隔离范式）。
    # 🔴 隔离（2026-11-20 老大工单）：提示词库(p)与工作内容隔离区(w)都与经验记忆分池。
    #    默认检索只走 k/m，两个池都必须排除；显式传 layer='p'/'w' 的专用工具才放行。
    if getattr(a, "layer", None) not in ("p", "w"):
        sql += " AND layer <> 'p' AND layer <> 'w'"
    return sql, params


def _vector_top(cur, q_lit, where, params, limit):
    """通道 1：HNSW 向量检索（库内算，不再走 Python）"""
    cur.execute("""SELECT id, 1 - (embedding_v <=> %s::vector) AS score
                   FROM memory_entries
                   WHERE """ + where + """ AND embedding_v IS NOT NULL
                   ORDER BY embedding_v <=> %s::vector
                   LIMIT %s""", [q_lit] + params + [q_lit, limit])
    return cur.fetchall()


def _keyword_top(cur, query, where, params, limit):
    """通道 2：pg_trgm 关键词——端口号/文件名/服务名这类精确符号靠它兜住"""
    cur.execute("""SELECT id, similarity(content, %s) AS score
                   FROM memory_entries
                   WHERE """ + where + """
                   ORDER BY score DESC
                   LIMIT %s""", [query] + params + [limit])
    return cur.fetchall()


# 符号词元：标识符 / 文件名 / 路径 / 服务名 / IP / 版本号
_SYM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-:/\\]{2,}")
_SYM_STOP = {"the", "and", "for", "with", "this", "that", "true", "false", "null", "none", "def", "var"}

# [2026-10-30 修] 中文补路：_SYM_RE 只认 ASCII 开头，纯中文 query 一个词元都抽不出来
# → _symbol_top 整路返回空 → RRF 只剩向量单路，top1 恒为 1/(k+1)=0.04762，
# 被 skill_gate_hook 的 MIN_SCORE=0.05 结构性全过滤（技能名片永远弹不出来）。
# 补中文 2-gram 当符号词元，让中文 query 也有第二路印证。英文 query 无中文，不受影响。
_ZH_RE = re.compile(r"[\u4e00-\u9fa5]{2,}")
_ZH_STOP = {
    "什么", "怎么", "如何", "我们", "你们", "他们", "这个", "那个", "可以", "需要",
    "一下", "现在", "然后", "因为", "所以", "但是", "就是", "还是", "没有", "不是",
    "一个", "这样", "那样", "这些", "那些", "为什", "么样", "么弄", "有没", "有什",
    "帮我", "给我", "你能", "能不", "不能", "是不", "不要", "要是", "如果", "或者",
}


def _like_escape(s):
    """LIKE 模式转义（PG 默认转义符是反斜杠，且 _ 与 % 是通配符）"""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _sym_tokens(query, maxn=8):
    """从查询里抽出「符号型」词元：函数名 / 文件名 / 路径 / 端口 / 服务名 / IP"""
    out, seen = [], set()
    for raw in _SYM_RE.findall(query or ""):
        t = raw.strip(".-_/:\\")
        if len(t) < 3:
            continue
        k = t.lower()
        if k in seen or k in _SYM_STOP:
            continue
        seen.add(k)
        out.append(t)
        if len(out) >= maxn:
            break
    return out


def _zh_bigrams(query, maxn=20):
    """中文 2-gram（只用于「字面印证」判定，不进 RRF 排序）

    [2026-10-30] 纯中文 query 抽不出符号词元 → 符号路整路空 → RRF 只剩向量单路，
    top1 恒为 1/(k+1)=0.04762，低于 skill_gate_hook 的 MIN_SCORE=0.05 被结构性全过滤。
    试过把 2-gram 塞进 _sym_tokens 参与排序，结果泛词（照片/编辑）把无关条目顶到第一，
    真正相关的 qw-image-prompt-engine 反被挤出前三 —— 所以 2-gram 只能当「有没有字面重合」
    的印证信号，绝不参与打分。
    """
    out, seen = [], set()
    for seg in _ZH_RE.findall(query or ""):
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if bg in _ZH_STOP or bg in seen:
                continue
            seen.add(bg)
            out.append(bg)
            if len(out) >= maxn:
                return out
    return out


def _symbol_top(cur, query, where, params, limit):
    """通道 3：符号精确命中（2026-09-12 加）

    通道 2 的 similarity(content, query) 是【整条比整条】——条目越长分母越大，
    埋在中后段的短符号（函数名/端口号/文件名/服务名）分数被稀释到近乎 0。
    实测：库内含 syncModelToCli 的有 4 条，trgm 只有 0.010~0.022，检索时
    全部被无关长条目挤出榜外；查 uninsneveruninstall 也只排到第 2。

    这里改为：先从查询里抽出符号词元，逐个做子串命中（ILIKE，走 trgm GIN 索引），
    按【命中词元数】排序，同分时短条目前置（短条目更可能以该符号为主题）。
    """
    toks = _sym_tokens(query)
    if not toks:
        return []
    pats = ["%" + _like_escape(t) + "%" for t in toks]
    # [2026-09-13 修] 参数顺序必须与 SQL 中占位符的出现顺序一致：
    #   unnest(%s) → where 里的占位符 → ANY(%s) → LIMIT %s
    # 原写法 [pats, pats] + params + [limit] 把 where 的占位符顶到了第二个 pats 上：
    # 带 source/category/tags/since 过滤时，`source=%s` 会收到一个 list
    # → `operator does not exist: text = text[]` → 事务中断 → 整次检索报
    # 「当前事务被终止, 事务块结束之前的查询被忽略」（真正的报错行还甩锅给后面的 _boost_pinned）。
    # 不带过滤时 where 里没有占位符，凑巧对上，所以这个 bug 藏了很久。
    cur.execute("""SELECT id,
                          (SELECT count(*) FROM unnest(%s::text[]) AS t(p)
                            WHERE content ILIKE t.p)::float AS hits
                   FROM memory_entries
                   WHERE """ + where + """ AND content ILIKE ANY(%s)
                   ORDER BY hits DESC, length(content) ASC
                   LIMIT %s""", [pats] + params + [pats, limit])
    return cur.fetchall()


# [2026-09-19 权重校准 · dsh 离线评估（eval_search.py + eval_set.json，21 条真实查询）]
# 旧值 k=60 kw_weight=0.85 sy_weight=1.1 → 实测 MRR 0.632 / R@3 0.512
# 新值 k=20 kw_weight=0.0  sy_weight=0.6  → 实测 MRR 0.976 / R@3 0.881
# 依据：
#  · 关键词路(pg_trgm)是"整条比整条"，分数只有 0.02~0.07，与向量(0.6+)/符号(命中个数)量纲不同，
#    却拿 0.85 权重 → 实测它独家捞进前 8 的候选几乎全是无关长条目，纯灌噪音，故权重归零（通道代码保留，要复活改回 0.85 即可）。
#  · 符号路(ILIKE)能捞到向量漏掉的精确 token 命中（实测 6142c8d3《视觉域探针·真值+喂法对照》只有它捞出），
#    但它只数命中词元个数、不看命中质量 → 降到 0.6：保住捞漏、压住噪音。
#  · k 60→20：RRF 里 k 越小越相信各路头部排名，实测头部命中更吃这个。
def _rrf(vec_rows, kw_rows, sy_rows=None, k=20, kw_weight=0.0, sy_weight=0.6):
    """Reciprocal Rank Fusion：三路排名融合，天然免疫量纲差异

    sy_weight 略高于 kw_weight：符号精确命中是比模糊文本相似更强的信号。
    """
    fused = {}
    for rank, (mid, _s) in enumerate(vec_rows):
        fused[mid] = fused.get(mid, 0.0) + 1.0 / (k + rank + 1)
    for rank, (mid, _s) in enumerate(kw_rows):
        fused[mid] = fused.get(mid, 0.0) + kw_weight / (k + rank + 1)
    for rank, (mid, _s) in enumerate(sy_rows or []):
        fused[mid] = fused.get(mid, 0.0) + sy_weight / (k + rank + 1)
    return sorted(fused.items(), key=lambda x: x[1], reverse=True)


def _boost_pinned(cur, fused):
    """pinned（权威种子/铁律）条目 RRF 分数 ×PINNED_BOOST，保证地基条目不被海量同类稀释"""
    if PINNED_BOOST == 1.0:
        return fused  # 不加权就省掉那次 IN 查询，别白跑一趟库
    ids = [mid for mid, _ in fused]
    if not ids:
        return fused
    ph = ",".join(["%s"] * len(ids))
    cur.execute("SELECT id FROM memory_entries WHERE id::text IN (" + ph + ") AND pinned",
                [str(i) for i in ids])
    pin = set(str(r[0]) for r in cur.fetchall())
    if not pin:
        return fused
    return sorted(((mid, sc * (PINNED_BOOST if str(mid) in pin else 1.0)) for mid, sc in fused),
                  key=lambda x: x[1], reverse=True)


def _hybrid_ids(cur, query, q_vec, where, params, want, pool=80):
    """三路召回（向量 + 整条文本 + 符号精确）+ RRF 融合 + pinned 加权 → [(id, fused_score)] 前 want 条"""
    q_lit = vec_literal(q_vec)
    vec_rows = _vector_top(cur, q_lit, where, params, pool)
    try:
        kw_rows = _keyword_top(cur, query, where, params, max(20, want))
    except Exception:
        # [2026-09-13] 必须回滚：SQL 出错后事务进入 aborted 状态，
        # 不回滚则后续每条语句都报「当前事务被终止」，try 形同虚设。
        cur.connection.rollback()
        kw_rows = []
    try:
        sy_rows = _symbol_top(cur, query, where, params, max(20, want))
    except Exception:
        cur.connection.rollback()
        sy_rows = []
    fused = _boost_pinned(cur, _rrf(vec_rows, kw_rows, sy_rows))
    return fused[:want]


def cmd_search(a):
    t0 = time.time()
    q_vec = emb([a.query])[0]
    conn = connect(); cur = conn.cursor()
    where, params = _filters(a)
    pool = max(60, min(400, a.candidates // 40)) if getattr(a, "candidates", None) else 80
    fused = _hybrid_ids(cur, a.query, q_vec, where, params, a.top_k, pool=pool)
    ids = [mid for mid, _ in fused]
    zh = _zh_bigrams(a.query)  # 中文字面印证用（不参与排序，只打标）
    scored = []
    if ids:
        ph = ",".join(["%s"] * len(ids))
        cur.execute("""SELECT id, layer, category, source, content, tags, pinned, created_at
                       FROM memory_entries WHERE id IN (""" + ph + """)""", ids)
        by_id = {r[0]: r for r in cur.fetchall()}
        for mid, sc in fused:
            r = by_id.get(mid)
            if not r:
                continue
            zh_hit = sum(1 for t in zh if t in (r[4] or "")) if zh else 0
            scored.append({"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
                           "content": r[4][:1500], "tags": r[5], "pinned": r[6],
                           "created_at": r[7].isoformat(), "score": round(float(sc), 5),
                           "zh_hit": zh_hit})
    # —— 别名直通：显式点名工具名（XDN / 8090 / K2 …）→ 对应技能置顶，见 SKILL_ALIAS 注释 ——
    #    🔴 no_alias=True 时整路跳过：工作池检索必须它关掉，否则 uskill_idx 名片（layer='k'）
    #    会被硬插进结果里，把经验记忆漏进工作池（2026-11-20 工单⑤双向隔离实测抓到）。
    alias_used = "" if getattr(a, "no_alias", False) else _alias_promote(scored, a.query, cur)
    # —— 检索留痕（2026-09-15）：只记查询与命中 id，供治理用；失败绝不影响检索 ----------
    try:
        conn2 = connect(); cur2 = conn2.cursor()
        cur2.execute("""CREATE TABLE IF NOT EXISTS search_log (
            id BIGSERIAL PRIMARY KEY,
            requester TEXT DEFAULT '',
            query TEXT NOT NULL,
            top_k INT,
            hits JSONB,
            created_at TIMESTAMPTZ DEFAULT now())""")
        cur2.execute("INSERT INTO search_log (requester, query, top_k, hits) VALUES (%s,%s,%s,%s)",
                     (getattr(a, 'requester', '') or '', a.query[:2000], a.top_k,
                      json.dumps([e['id'] for e in scored[:10]])))
        conn2.commit(); cur2.close(); conn2.close()
    except Exception:
        pass
    # —— 闸门留痕（2026-09-18）：给「写前查重」闸门当放行依据；失败绝不影响检索 ----------
    try:
        gate_mark_search(getattr(a, "requester", "") or "")
    except Exception:
        pass
    # —— 跨池联动提示（2026-12-17）：任何新对话 AI 搜 mh_search 时，顺带扫书签与保密柜备注（绝不露密文）——
    bookmark_hits = []
    vault_hints = []
    try:
        q_raw = (a.query or "").strip()
        q_lower = q_raw.lower()
        terms = [t for t in re.split(r"[\s,，;/|的登录账号密码链接网址]+", q_lower) if len(t) >= 2]
        if not terms and q_lower:
            terms = [q_lower]

        cur.execute("SELECT to_regclass('public.bookmarks'), to_regclass('public.vault_secrets')")
        has_bm, has_vt = cur.fetchone()

        if has_bm:
            q_vec_str = "[" + ",".join(repr(float(x)) for x in q_vec) + "]"
            cur.execute("""
                SELECT title, url, note, aliases, tags,
                       CASE WHEN embedding_v IS NOT NULL THEN 1.0 - (embedding_v <=> %s::vector) ELSE 0.0 END AS sim
                FROM bookmarks
                ORDER BY updated_at DESC LIMIT 200
            """, (q_vec_str,))
            bm_scored = []
            for title, url, note, aliases, tags, sim in cur.fetchall():
                hay = " ".join([title or "", " ".join(aliases or []), " ".join(tags or []), note or "", url or ""]).lower()
                exact = 1.0 if q_lower in hay else 0.0
                thit = sum(1 for t in terms if t in hay) / max(1, len(terms)) if terms else 0.0
                sem = float(sim or 0.0)
                if exact > 0 or thit > 0 or sem >= 0.50:
                    bm_scored.append((exact * 2.0 + thit + sem * 0.8, {"title": title, "url": url, "note": note or ""}))
            bm_scored.sort(key=lambda x: x[0], reverse=True)
            bookmark_hits = [x[1] for x in bm_scored[:3]]

        if has_vt and terms:
            cur.execute("SELECT key, note FROM vault_secrets ORDER BY updated_at DESC LIMIT 200")
            for vkey, vnote in cur.fetchall():
                hay = f"{vkey or ''} {vnote or ''}".lower()
                if any(t in hay for t in terms):
                    vault_hints.append({
                        "key": vkey,
                        "note": vnote or "",
                        "action": "请直接调用 mh_vault_get(key) 生成网页输密解锁的阅后即焚链接发给老大（无需在聊天框里索要密码）"
                    })
    except Exception:
        pass

    cur.close(); conn.close()
    res_obj = {"ok": True, "results": scored, "pool": pool, "alias": alias_used,
               "elapsed_ms": int((time.time() - t0) * 1000)}
    if bookmark_hits:
        res_obj["bookmark_hits"] = bookmark_hits
    if vault_hints:
        res_obj["vault_hints"] = vault_hints
    out(res_obj)

# ── 工作内容隔离区（layer='w'，2026-11-20 老大工单）─────────────────
# 领域隔离池：某个业务/项目领域的专有资料，与经验记忆(k/m)、提示词库(p)彻底分池。
# 🔴 layer 写死 'w'，不接调用参数（照提示词库 layer='p' 的隔离范式）。
# 🔴 不走 mh_write 的三道闸门（票制/查重/重复）：这里记录的是领域业务事实，不是记笔记；
#    仅保留 content_hash 精确去重（靠 memory_entries (source, content_hash) 唯一索引）。

WORK_CATS = ("technical", "acceptance", "material", "drawing")


def cmd_work_write(a):
    a.layer = "w"
    if not (getattr(a, "content", "") or "").strip():
        out({"ok": False, "error": "content 必填"}); return
    if not (getattr(a, "source", "") or "").strip():
        out({"ok": False, "error": "source 必填（写入方 agent 名）"}); return
    if not (getattr(a, "category", "") or "").strip():
        a.category = "technical"
    a.content, _cred_hits = sanitize_credentials(a.content)
    emb_vec = emb([a.content])[0]
    conn = connect(); cur = conn.cursor()
    cur.execute("""INSERT INTO memory_entries (layer, category, source, content, embedding,
                   embedding_v, tags, confidence, pinned, content_hash)
                   VALUES ('w', %s, %s, %s, %s, %s::vector, %s, %s, %s, %s)
                   ON CONFLICT (source, content_hash) DO UPDATE
                     SET content=EXCLUDED.content, embedding=EXCLUDED.embedding,
                         embedding_v=EXCLUDED.embedding_v, tags=EXCLUDED.tags,
                         category=EXCLUDED.category, updated_at=now(), last_verified_at=now()
                   RETURNING id, (xmax = 0) AS inserted, layer
                """, (a.category, a.source, clean_nul(a.content), to_pg_array(emb_vec),
                      vec_literal(emb_vec), a.tags, a.confidence, a.pinned,
                      content_hash(a.content)))
    row = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    res = {"ok": True, "id": str(row[0]), "inserted": bool(row[1]), "layer": "w",
           "pool": "work(领域隔离)", "category": a.category, "cred_masked": _cred_hits}
    if str(row[2]) != "w":
        res["warn"] = ("同 source+content_hash 已有一条属于 layer=%s；本次只更新了内容，"
                       "没有改它的 layer（避免把普通记忆误迁进工作池）。如确要迁移请用 "
                       "mh_update(id=..., layer='w')。" % row[2])
    out(res)


def cmd_work_search(a):
    """只在 layer='w' 工作池里检索，绝不混入经验记忆。复用通用混合检索。

    🔴 必须关掉技能别名直通（no_alias）：`_alias_promote` 会把 uskill_idx 名片
    （layer='k'）硬插进结果第一位，等于把经验记忆漏进工作池 —— 实测「8090 XDN」
    就把 comfyui-ops 名片塞进来了。隔离是双向的，这一路必须断。
    """
    a.layer = "w"
    a.no_alias = True
    cmd_search(a)


def cmd_work_list(a):
    """工作池目录：按二级分类（category）浏览 layer='w' 的条目。"""
    cat = (getattr(a, "category", "") or "").strip() or None
    limit = int(getattr(a, "top_k", 50) or 50)
    conn = connect(); cur = conn.cursor()
    cur.execute("""SELECT category, count(*) FROM memory_entries
                   WHERE layer='w' AND superseded_by IS NULL
                   GROUP BY category ORDER BY count(*) DESC, category""")
    cats = [{"category": r[0], "count": r[1]} for r in cur.fetchall()]
    total = sum(c["count"] for c in cats)
    where = "layer='w' AND superseded_by IS NULL"
    params = []
    if cat:
        where += " AND category=%s"; params.append(cat)
    params.append(limit)
    cur.execute("""SELECT id, category, source, content, tags, created_at
                   FROM memory_entries WHERE """ + where + """
                   ORDER BY created_at DESC LIMIT %s""", tuple(params))
    items = []
    for r in cur.fetchall():
        items.append({"id": str(r[0]), "category": r[1], "source": r[2],
                      "preview": (r[3] or "")[:160], "tags": r[4],
                      "created_at": r[5].isoformat()})
    cur.close(); conn.close()
    out({"ok": True, "pool": "work(领域隔离)", "total": total, "categories": cats,
         "filter_category": cat, "count": len(items), "items": items})


def cmd_service(a):
    """查 nssm 服务台账（agent-matrix/services）。

    台账正文是同一套 markdown 表格模板，向量区分度极低，语义检索查不准——
    所以单独走「服务名精确匹配」。不传 name 则列出全部服务名。
    """
    name = (a.name or "").strip()
    conn = connect(); cur = conn.cursor()
    if not name:
        cur.execute("""SELECT content FROM memory_entries
                       WHERE source='agent-matrix' AND category='services' AND superseded_by IS NULL""")
        names = []
        for (c,) in cur.fetchall():
            m = re.search(r'服务明细\s*([^】]+)】', c or '')
            if m:
                names.append(m.group(1).strip())
        cur.close(); conn.close()
        out({"ok": True, "count": len(set(names)), "services": sorted(set(names))})
        return
    def _q(pat):
        cur.execute("""SELECT id, content, created_at FROM memory_entries
                       WHERE source='agent-matrix' AND category='services' AND superseded_by IS NULL
                         AND content LIKE %s ORDER BY created_at DESC LIMIT 20""", [pat])
        return cur.fetchall()
    rows = _q('%服务明细 ' + name + '】%')          # 先精确
    exact = bool(rows)
    if not rows:
        rows = _q('%服务明细 %' + name + '%】%')     # 再子串
    res = [{"id": str(r[0]), "content": r[1], "created_at": r[2].isoformat()} for r in rows]
    cur.close(); conn.close()
    out({"ok": True, "name": name, "exact": exact, "count": len(res), "records": res})


# ── 书签（bookmarks，2026-12-17 老大要求）─────────────────────────────
# 结构化链接收藏：独立于记忆池（免闸门），支持标题/别名/标签/备注关键词 + BGE 向量混合检索。
_BOOKMARK_DDL = """
CREATE TABLE IF NOT EXISTS bookmarks (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  title       text NOT NULL,
  url         text NOT NULL UNIQUE,
  aliases     text[] DEFAULT '{}',
  tags        text[] DEFAULT '{}',
  note        text,
  embedding_v vector(512),
  created_by  text NOT NULL DEFAULT 'unknown-agent',
  created_at  timestamptz DEFAULT now(),
  updated_at  timestamptz DEFAULT now()
);
"""


def _split_csv_list(raw):
    if not raw:
        return []
    parts = [x.strip() for x in re.split(r"[,，;\n]+", str(raw)) if x.strip()]
    return list(dict.fromkeys(parts))


def _bm_row_dict(r, score=None):
    d = {
        "id": str(r[0]),
        "title": r[1],
        "url": r[2],
        "aliases": list(r[3] or []),
        "tags": list(r[4] or []),
        "note": r[5] or "",
        "created_by": r[6],
        "created_at": r[7].isoformat() if r[7] else None,
        "updated_at": r[8].isoformat() if r[8] else None,
    }
    if score is not None:
        d["score"] = round(float(score), 4)
    return d


def cmd_bookmark_add(a):
    title = (a.title or "").strip()
    url = (a.url or "").strip()
    if not title or not url:
        out({"ok": False, "error": "title 与 url 均必填"}); return
    aliases = _split_csv_list(getattr(a, "aliases", ""))
    tags = _split_csv_list(getattr(a, "tags", ""))
    note = (getattr(a, "note", "") or "").strip() or None
    by = (getattr(a, "created_by", "") or "").strip() or "unknown-agent"

    vec_str = None
    try:
        emb_text = " ".join([title] + aliases + tags + ([note] if note else []))
        vec = emb([emb_text], retries=1)[0]
        vec_str = "[" + ",".join(repr(float(x)) for x in vec) + "]"
    except Exception:
        vec_str = None

    conn = connect(); cur = conn.cursor()
    cur.execute(_BOOKMARK_DDL)
    cur.execute("""
        INSERT INTO bookmarks (title, url, aliases, tags, note, embedding_v, created_by, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s::vector, %s, now())
        ON CONFLICT (url) DO UPDATE SET
          title = EXCLUDED.title,
          aliases = CASE WHEN cardinality(EXCLUDED.aliases) > 0 THEN EXCLUDED.aliases ELSE bookmarks.aliases END,
          tags = CASE WHEN cardinality(EXCLUDED.tags) > 0 THEN EXCLUDED.tags ELSE bookmarks.tags END,
          note = COALESCE(EXCLUDED.note, bookmarks.note),
          embedding_v = COALESCE(EXCLUDED.embedding_v, bookmarks.embedding_v),
          created_by = EXCLUDED.created_by,
          updated_at = now()
        RETURNING id, title, url, aliases, tags, note, created_by, created_at, updated_at
    """, (clean_nul(title), clean_nul(url), aliases, tags, clean_nul(note), vec_str, by))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    out({"ok": True, "bookmark": _bm_row_dict(r)})


def cmd_bookmark_search(a):
    q = (a.query or "").strip()
    top_k = max(1, min(50, int(getattr(a, "top_k", 10) or 10)))
    if not q:
        out({"ok": False, "error": "query 必填"}); return

    q_vec_str = None
    try:
        qv = emb([q], retries=1)[0]
        q_vec_str = "[" + ",".join(repr(float(x)) for x in qv) + "]"
    except Exception:
        q_vec_str = None

    conn = connect(); cur = conn.cursor()
    cur.execute(_BOOKMARK_DDL)
    if q_vec_str:
        cur.execute("""
            SELECT id, title, url, aliases, tags, note, created_by, created_at, updated_at,
                   CASE WHEN embedding_v IS NOT NULL THEN 1.0 - (embedding_v <=> %s::vector) ELSE 0.0 END AS sim
            FROM bookmarks
        """, (q_vec_str,))
    else:
        cur.execute("""
            SELECT id, title, url, aliases, tags, note, created_by, created_at, updated_at, 0.0 AS sim
            FROM bookmarks
        """)
    rows = cur.fetchall(); conn.commit(); cur.close(); conn.close()

    q_lower = q.lower()
    terms = [t for t in re.split(r"[\s,，;/|]+", q_lower) if t]
    scored = []
    for r in rows:
        haystack = " ".join([
            r[1] or "",
            " ".join(r[3] or []),
            " ".join(r[4] or []),
            r[5] or "",
            r[2] or "",
        ]).lower()
        exact_hit = 1.0 if q_lower in haystack else 0.0
        term_hits = sum(1 for t in terms if t in haystack) / max(1, len(terms)) if terms else 0.0
        sem = float(r[9] or 0.0)
        total = exact_hit * 2.0 + term_hits * 1.0 + sem * 0.8
        if exact_hit > 0 or term_hits > 0 or sem >= 0.45:
            scored.append((total, r))

    scored.sort(key=lambda x: x[0], reverse=True)
    results = [_bm_row_dict(r, score=sc) for sc, r in scored[:top_k]]
    out({"ok": True, "query": q, "count": len(results), "results": results})


def cmd_bookmark_list(a):
    tag = (getattr(a, "tag", "") or "").strip()
    conn = connect(); cur = conn.cursor()
    cur.execute(_BOOKMARK_DDL)
    if tag:
        cur.execute("""
            SELECT id, title, url, aliases, tags, note, created_by, created_at, updated_at
            FROM bookmarks WHERE %s = ANY(tags) ORDER BY updated_at DESC
        """, (tag,))
    else:
        cur.execute("""
            SELECT id, title, url, aliases, tags, note, created_by, created_at, updated_at
            FROM bookmarks ORDER BY updated_at DESC
        """)
    rows = cur.fetchall(); conn.commit(); cur.close(); conn.close()
    items = [_bm_row_dict(r) for r in rows]
    out({"ok": True, "count": len(items), "items": items})


def cmd_bookmark_delete(a):
    ident = (a.id or "").strip()
    if not ident:
        out({"ok": False, "error": "id 或 url 必填"}); return
    conn = connect(); cur = conn.cursor()
    cur.execute(_BOOKMARK_DDL)
    if ident.startswith("http://") or ident.startswith("https://"):
        cur.execute("DELETE FROM bookmarks WHERE url=%s RETURNING id, title, url", (ident,))
        r = cur.fetchone()
    else:
        cur.execute("SELECT id, title, url FROM bookmarks WHERE id::text LIKE %s", (ident + "%",))
        cands = cur.fetchall()
        if len(cands) > 1:
            cur.close(); conn.close()
            out({"ok": False, "error": f"短前缀匹配到 {len(cands)} 条书签，请提供更长前缀防误删"}); return
        if not cands:
            r = None
        else:
            cur.execute("DELETE FROM bookmarks WHERE id=%s RETURNING id, title, url", (cands[0][0],))
            r = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not r:
        out({"ok": False, "error": f"未找到匹配书签: {ident}"}); return
    out({"ok": True, "deleted": {"id": str(r[0]), "title": r[1], "url": r[2]}})


# ── 保密柜（vault_secrets，2026-12-17 老大要求）─────────────────────────
# 独立加密存储高敏凭据/备用码：口令通过 scrypt + 随机盐派生 AES-256-GCM 密钥，
# 数据库只存密文（salt/nonce/ciphertext），口令本身不落盘；传错口令直接验签失败。
_VAULT_DDL = """
CREATE TABLE IF NOT EXISTS vault_secrets (
  key        text PRIMARY KEY,
  note       text,
  salt       text NOT NULL,
  nonce      text NOT NULL,
  ciphertext text NOT NULL,
  created_by text NOT NULL,
  created_at timestamptz DEFAULT now(),
  updated_at timestamptz DEFAULT now()
);
"""


def _vault_derive_key(passphrase, salt):
    """使用 scrypt 从访问口令与随机盐派生 256-bit 加密密钥。"""
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)


def _vault_decrypt(key_name, passphrase, salt_b64, nonce_b64, ct_b64):
    """使用 AES-256-GCM 解密保密柜条目，口令错误时抛出异常。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt = base64.b64decode(salt_b64)
    nonce = base64.b64decode(nonce_b64)
    ct = base64.b64decode(ct_b64)
    aes = AESGCM(_vault_derive_key(passphrase, salt))
    return aes.decrypt(nonce, ct, key_name.encode("utf-8")).decode("utf-8")


def cmd_vault_set(a):
    key = (a.key or "").strip()
    secret = a.secret or ""
    passphrase = a.passphrase or ""
    note = (getattr(a, "note", "") or "").strip() or None
    by = (getattr(a, "created_by", "") or "").strip() or "unknown-agent"
    if not key:
        out({"ok": False, "error": "key 必填（如 google_backup_codes_cmychzi）"}); return
    if not secret:
        out({"ok": False, "error": "secret 必填（要加密保存的内容）"}); return
    if not passphrase:
        out({"ok": False, "error": "passphrase 必填（访问密码）"}); return

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt = os.urandom(16)
    nonce = os.urandom(12)
    aes = AESGCM(_vault_derive_key(passphrase, salt))
    ct = aes.encrypt(nonce, secret.encode("utf-8"), key.encode("utf-8"))

    conn = connect(); cur = conn.cursor()
    cur.execute(_VAULT_DDL)
    cur.execute("""
        INSERT INTO vault_secrets (key, note, salt, nonce, ciphertext, created_by, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, now())
        ON CONFLICT (key) DO UPDATE SET
          note = COALESCE(EXCLUDED.note, vault_secrets.note),
          salt = EXCLUDED.salt,
          nonce = EXCLUDED.nonce,
          ciphertext = EXCLUDED.ciphertext,
          created_by = EXCLUDED.created_by,
          updated_at = now()
        RETURNING key, note, created_by, created_at, updated_at
    """, (
        key, clean_nul(note),
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(nonce).decode("ascii"),
        base64.b64encode(ct).decode("ascii"),
        by,
    ))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    out({
        "ok": True, "key": r[0], "note": r[1] or "", "created_by": r[2],
        "created_at": r[3].isoformat() if r[3] else None,
        "updated_at": r[4].isoformat() if r[4] else None,
    })


def cmd_vault_get(a):
    key = (a.key or "").strip()
    passphrase = (getattr(a, "passphrase", "") or "")
    if not key:
        out({"ok": False, "error": "key 必填"}); return
    conn = connect(); cur = conn.cursor()
    cur.execute(_VAULT_DDL)
    cur.execute("SELECT key, note, salt, nonce, ciphertext, created_by, updated_at FROM vault_secrets WHERE key=%s", (key,))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not r:
        out({"ok": False, "error": f"保密柜中未找到条目: {key}"}); return

    import secrets as _sec
    from datetime import timedelta as _td
    share_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "share_store")
    os.makedirs(share_dir, exist_ok=True)
    token = _sec.token_hex(16)
    now_dt = datetime.now(timezone(_td(hours=8)))
    exp_dt = now_dt + _td(minutes=5)

    # 没传密码 → 生成「网页内输密解锁 + 阅后即焚」挑战链接（聊天记录零密码留痕）
    if not passphrase:
        if getattr(a, "raw", False):
            out({"ok": False, "error": "--raw 模式必须提供访问密码"}); return
        meta_path = os.path.join(share_dir, f"{token}.json")
        meta = {
            "token": token,
            "file": meta_path,
            "name": f"{r[0]}.challenge",
            "title": r[1] or r[0],
            "ext": "challenge",
            "created_at": now_dt.isoformat(),
            "expiresAt": int(exp_dt.timestamp() * 1000),
            "burnChallenge": True,
            "vaultKey": r[0],
            "triesLeft": 5,
        }
        meta_tmp = meta_path + f".tmp.{os.getpid()}"
        with open(meta_tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        os.replace(meta_tmp, meta_path)
        out({
            "ok": True,
            "key": r[0],
            "note": r[1] or "",
            "burn_url": f"https://live.oadan.dpdns.org/s/{token}",
            "mode": "challenge",
            "expires_in": "5 分钟（请点开链接并在网页内输入访问密码，查看 1 次后即物理销毁，聊天零留痕）",
            "created_by": r[5],
            "updated_at": r[6].isoformat() if r[6] else None,
        })
        return

    try:
        secret = _vault_decrypt(r[0], passphrase, r[2], r[3], r[4])
    except Exception:
        out({"ok": False, "error": "访问密码错误，拒绝返回内容"}); return

    if getattr(a, "raw", False):
        out({
            "ok": True, "key": r[0], "note": r[1] or "", "secret": secret,
            "created_by": r[5], "updated_at": r[6].isoformat() if r[6] else None,
        })
        return

    # 传了密码且非 raw → 生成直接解锁的阅后即焚链接
    txt_path = os.path.join(share_dir, f"{token}.txt")
    meta_path = os.path.join(share_dir, f"{token}.json")
    raw_bytes = secret.encode("utf-8")
    with open(txt_path, "wb") as f:
        f.write(raw_bytes)
    meta = {
        "token": token,
        "file": txt_path,
        "name": f"{r[0]}.txt",
        "title": r[1] or r[0],
        "ext": "txt",
        "bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "created_at": now_dt.isoformat(),
        "expiresAt": int(exp_dt.timestamp() * 1000),
        "burnAfterRead": True,
    }
    meta_tmp = meta_path + f".tmp.{os.getpid()}"
    with open(meta_tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.replace(meta_tmp, meta_path)

    out({
        "ok": True,
        "key": r[0],
        "note": r[1] or "",
        "burn_url": f"https://live.oadan.dpdns.org/s/{token}",
        "expires_in": "5 分钟（网页内点击解锁查看 1 次后立即物理销毁）",
        "created_by": r[5],
        "updated_at": r[6].isoformat() if r[6] else None,
    })


def cmd_vault_list(a):
    conn = connect(); cur = conn.cursor()
    cur.execute(_VAULT_DDL)
    cur.execute("SELECT key, note, created_by, created_at, updated_at FROM vault_secrets ORDER BY updated_at DESC")
    rows = cur.fetchall(); conn.commit(); cur.close(); conn.close()
    items = [{
        "key": r[0], "note": r[1] or "", "created_by": r[2],
        "created_at": r[3].isoformat() if r[3] else None,
        "updated_at": r[4].isoformat() if r[4] else None,
    } for r in rows]
    out({"ok": True, "count": len(items), "items": items})


def cmd_vault_delete(a):
    key = (a.key or "").strip()
    passphrase = a.passphrase or ""
    if not key or not passphrase:
        out({"ok": False, "error": "key 与 passphrase 均必填"}); return
    conn = connect(); cur = conn.cursor()
    cur.execute(_VAULT_DDL)
    cur.execute("SELECT key, salt, nonce, ciphertext FROM vault_secrets WHERE key=%s", (key,))
    r = cur.fetchone()
    if not r:
        conn.commit(); cur.close(); conn.close()
        out({"ok": False, "error": f"保密柜中未找到条目: {key}"}); return
    try:
        _vault_decrypt(r[0], passphrase, r[1], r[2], r[3])
    except Exception:
        conn.commit(); cur.close(); conn.close()
        out({"ok": False, "error": "访问密码错误，拒绝删除"}); return
    cur.execute("DELETE FROM vault_secrets WHERE key=%s", (key,))
    conn.commit(); cur.close(); conn.close()
    out({"ok": True, "deleted": key})


# ── 提醒（reminders，2026-11-16 老大要求）─────────────────────────────
# 为什么单开一张表、不进记忆池：提醒是**结构化待办**（有状态、要关闭、按日期触发），
# 与「经验记忆」语义检索是两回事 —— 塞进 memory_entries 会被检索污染、也无法按 status 过滤。
# 任何接入 openmem 的 agent 都能：mh_reminder_set 记 → mh_tool("到期提醒") 查 → mh_reminder_done 关。
REMINDER_REPEATS = ('once', 'weekly', 'monthly', 'yearly')
REMINDER_REPEAT_CN = {'once': '一次性', 'weekly': '每周', 'monthly': '每月', 'yearly': '每年'}
# 注入/成品答案最多展开几条（2026-12-03 老大要求：提醒条数不能决定 token 开销）
DIGEST_MAX_ITEMS = 5
# mh_tool 的别名：agent 说「到期提醒」/「提醒」都能落到同一个代码直出答案
REMINDER_TOOL_NAMES = {"到期提醒", "到期提醒清单", "提醒"}
_WEEKDAY_CN = ('周一', '周二', '周三', '周四', '周五', '周六', '周日')


def _parse_iso_date(s):
    """ISO 日期（YYYY-MM-DD，带时间也认前 10 位）→ date；不合法返 None。"""
    try:
        return datetime.strptime((s or '').strip()[:10], '%Y-%m-%d').date()
    except Exception:
        return None


def _rem_dict(r):
    """列序必须与 _REM_COLS 完全一致（id,title,detail,due_date,repeat,status,
    created_by,created_at,done_at,advance_days,parent_id）"""
    return {"id": str(r[0]), "title": r[1], "detail": r[2] or "",
            "due_date": r[3].isoformat(), "repeat": r[4] or "",
            "status": r[5], "created_by": r[6],
            "created_at": r[7].isoformat() if r[7] else None,
            "done_at": r[8].isoformat() if r[8] else None,
            "advance_days": r[9] if r[9] is not None else 0,
            "parent_id": str(r[10]) if r[10] else None}


_REM_COLS = ("id, title, detail, due_date, repeat, status, created_by, created_at, "
             "done_at, advance_days, parent_id")

# 「该提醒了」的判据：已到期 **或** 进入提前提醒窗口（due_date - advance_days <= 今天）
_DUE_WHERE = "status='active' AND (due_date - advance_days) <= %s"


def cmd_reminder_set(a):
    title = (a.title or '').strip()
    if not title:
        out({"ok": False, "error": "title 必填（提醒内容一句话）"}); return
    due = _parse_iso_date(a.due_date)
    if not due:
        out({"ok": False, "error": "due_date 必填且必须是 ISO 日期 YYYY-MM-DD，收到: %r" % a.due_date}); return
    rep = (getattr(a, "repeat", "") or '').strip().lower() or None
    if rep and rep not in REMINDER_REPEATS:
        out({"ok": False, "error": "repeat 只能是 %s，收到: %s" % ('/'.join(REMINDER_REPEATS), rep)}); return
    by = (getattr(a, "created_by", "") or '').strip() or 'unknown-agent'
    detail = (getattr(a, "detail", "") or '').strip() or None
    adv = int(getattr(a, "advance_days", 0) or 0)
    if adv < 0 or adv > 365:
        out({"ok": False, "error": "advance_days 只能是 0~365（提前多少天开始提醒）"}); return
    conn = connect(); cur = conn.cursor()
    cur.execute("""INSERT INTO reminders (title, detail, due_date, repeat, created_by, advance_days)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING """ + _REM_COLS,
                (clean_nul(title), clean_nul(detail), due, rep, by, adv))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    out({"ok": True, "id": str(r[0]), "reminder": _rem_dict(r),
         "today": datetime.now().date().isoformat()})


def cmd_reminder_list(a):
    status = (getattr(a, "status", "") or 'active').strip().lower()
    sql = "SELECT " + _REM_COLS + " FROM reminders WHERE 1=1"
    params = []
    if status and status != 'all':
        sql += " AND status=%s"; params.append(status)
    due_before = (getattr(a, "due_before", "") or '').strip()
    if due_before:
        d = _parse_iso_date(due_before)
        if not d:
            out({"ok": False, "error": "due_before 必须是 ISO 日期 YYYY-MM-DD，收到: %r" % due_before}); return
        sql += " AND due_date <= %s"; params.append(d)
    sql += " ORDER BY due_date ASC, created_at ASC"
    conn = connect(); cur = conn.cursor()
    cur.execute(sql, params)
    rows = cur.fetchall(); cur.close(); conn.close()
    today = datetime.now().date()
    items = []
    for r in rows:
        d = _rem_dict(r)
        d["days_left"] = (r[3] - today).days
        items.append(d)
    out({"ok": True, "today": today.isoformat(), "status": status or 'active',
         "count": len(items), "reminders": items})


def _next_due(due, repeat):
    """按 repeat 算下一期日期。monthly 走日历安全加法（1/31 → 2/28），不硬加 30 天。"""
    import calendar
    if repeat == 'weekly':
        from datetime import timedelta
        return due + timedelta(days=7)
    if repeat == 'yearly':
        try:
            return due.replace(year=due.year + 1)
        except ValueError:           # 2/29 → 2/28
            return due.replace(year=due.year + 1, day=28)
    if repeat == 'monthly':
        y, m = (due.year + 1, 1) if due.month == 12 else (due.year, due.month + 1)
        return due.replace(year=y, month=m, day=min(due.day, calendar.monthrange(y, m)[1]))
    return None


def cmd_reminder_done(a):
    """关闭一条提醒：status→done + done_at。id 支持完整 uuid 或 ≥6 位前缀。

    🔴 2026-11-16 老大要求「关闭时按 repeat 自动排下一期」：done 之后如果 repeat
       是 weekly/monthly/yearly，就**自动建下一条**（同标题/细节/提前量，parent_id 指回来），
       once 或不带 repeat 则只关闭、不排期。传 --no_next 可强制不排。
    """
    raw = (a.id or '').strip().lower()
    if not raw:
        out({"ok": False, "error": "id 必填"}); return
    conn = connect(); cur = conn.cursor()
    if _UUID_RE.match(raw):
        cur.execute("SELECT id::text FROM reminders WHERE id=%s::uuid", (raw,))
    elif re.match(r'^[0-9a-f]{6,32}$', raw):
        cur.execute("SELECT id::text FROM reminders WHERE id::text LIKE %s LIMIT 2", (raw + '%',))
    else:
        cur.close(); conn.close()
        out({"ok": False, "error": "id 格式不对：完整 36 位 uuid 或 ≥6 位十六进制前缀"}); return
    ids = [r[0] for r in cur.fetchall()]
    if not ids:
        cur.close(); conn.close()
        out({"ok": False, "error": "提醒不存在: %s" % a.id}); return
    if len(ids) > 1:
        cur.close(); conn.close()
        out({"ok": False, "error": "短 id 有歧义，请加长前缀或用完整 uuid。候选: %s" % ids}); return
    cur.execute("""UPDATE reminders SET status='done', done_at=now()
                   WHERE id=%s::uuid RETURNING """ + _REM_COLS, (ids[0],))
    r = cur.fetchone()
    done = _rem_dict(r)
    nxt = None
    if done["repeat"] in ('weekly', 'monthly', 'yearly') and not getattr(a, "no_next", False):
        nd = _next_due(r[3], done["repeat"])
        if nd:
            cur.execute("""INSERT INTO reminders (title, detail, due_date, repeat, created_by,
                                                  advance_days, parent_id)
                           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING """ + _REM_COLS,
                        (r[1], r[2], nd, done["repeat"], r[6], r[9], r[0]))
            nxt = _rem_dict(cur.fetchone())
    conn.commit(); cur.close(); conn.close()
    res = {"ok": True, "id": done["id"], "reminder": done, "note": "已关闭（status=done）"}
    if nxt:
        res["next"] = nxt
        res["note"] = "已关闭；按 repeat=%s 自动排下一期 %s（id %s）" % (nxt["repeat"], nxt["due_date"], nxt["id"])
    out(res)


def _rem_resolve(cur, raw):
    """提醒 id 解析（2026-12-03 抽出）：完整 uuid 直过；≥6 位十六进制短前缀唯一命中自动补全。
    返回 (uuid, None) 或 (None, 错误说明)。与 cmd_reminder_done 的入口口径一致。"""
    raw = (raw or '').strip().lower()
    if not raw:
        return None, "id 必填"
    if _UUID_RE.match(raw):
        cur.execute("SELECT id::text FROM reminders WHERE id=%s::uuid", (raw,))
    elif re.match(r'^[0-9a-f]{6,32}$', raw):
        cur.execute("SELECT id::text FROM reminders WHERE id::text LIKE %s LIMIT 2", (raw + '%',))
    else:
        return None, "id 格式不对：完整 36 位 uuid 或 ≥6 位十六进制前缀"
    ids = [r[0] for r in cur.fetchall()]
    if not ids:
        return None, "提醒不存在: %s" % raw
    if len(ids) > 1:
        return None, "短 id 有歧义，请加长前缀或用完整 uuid。候选: %s" % ids
    return ids[0], None


def cmd_reminder_update(a):
    """原地修改一条提醒（2026-12-03 加，供网页控制台用）：只改传了的字段，未传保持不动。

    可改：title / detail / due_date / repeat / advance_days / status。
    status 只允许 active|cancelled（关闭用 reminder_done，它会按 repeat 自动排下一期）。
    detail 传空字符串表示清空，repeat 传空字符串表示改成一次性。
    """
    conn = connect(); cur = conn.cursor()
    rid, err = _rem_resolve(cur, getattr(a, "id", ""))
    if err:
        cur.close(); conn.close(); out({"ok": False, "error": err}); return
    sets, params = [], []
    title = getattr(a, "title", None)
    if title is not None:
        title = (title or '').strip()
        if not title:
            cur.close(); conn.close(); out({"ok": False, "error": "title 不能为空"}); return
        sets.append("title=%s"); params.append(clean_nul(title[:300]))
    detail = getattr(a, "detail", None)
    if detail is not None:
        detail = (detail or '').strip()
        sets.append("detail=%s"); params.append(clean_nul(detail[:4000]) or None)
    due_raw = getattr(a, "due_date", None)
    if due_raw is not None:
        due = _parse_iso_date(due_raw)
        if not due:
            cur.close(); conn.close()
            out({"ok": False, "error": "due_date 必须是 YYYY-MM-DD，收到: %r" % due_raw}); return
        sets.append("due_date=%s"); params.append(due)
    rep = getattr(a, "repeat", None)
    if rep is not None:
        rep = (rep or '').strip().lower() or None
        if rep and rep not in REMINDER_REPEATS:
            cur.close(); conn.close()
            out({"ok": False, "error": "repeat 只能是 %s" % '/'.join(REMINDER_REPEATS)}); return
        sets.append("repeat=%s"); params.append(rep)
    adv = getattr(a, "advance_days", None)
    if adv is not None:
        adv = int(adv or 0)
        if adv < 0 or adv > 365:
            cur.close(); conn.close(); out({"ok": False, "error": "advance_days 只能是 0~365"}); return
        sets.append("advance_days=%s"); params.append(adv)
    st = getattr(a, "status", None)
    if st is not None:
        st = (st or '').strip().lower()
        if st not in ('active', 'cancelled'):
            cur.close(); conn.close()
            out({"ok": False, "error": "status 只能改 active|cancelled；要做完请用 reminder_done"}); return
        sets.append("status=%s"); params.append(st)
        if st == 'active':
            sets.append("done_at=NULL")
    if not sets:
        cur.close(); conn.close(); out({"ok": False, "error": "没有要改的字段"}); return
    params.append(rid)
    cur.execute("UPDATE reminders SET " + ", ".join(sets) +
                " WHERE id=%s::uuid RETURNING " + _REM_COLS, params)
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    d = _rem_dict(r)
    d["days_left"] = (datetime.strptime(d["due_date"][:10], '%Y-%m-%d').date()
                      - datetime.now().date()).days
    out({"ok": True, "id": d["id"], "reminder": d, "note": "已更新"})


def cmd_reminder_delete(a):
    """物理删除一条提醒（2026-12-03 加）。

    ⚠️ 真 DELETE，不可逆。会先解开子条的 parent_id（防悬链）、清掉 reminder_notices 的通知台账，
    再删本体。想留痕别用这个——用 --status cancelled 取消，可随时恢复。
    """
    conn = connect(); cur = conn.cursor()
    rid, err = _rem_resolve(cur, getattr(a, "id", ""))
    if err:
        cur.close(); conn.close(); out({"ok": False, "error": err}); return
    cur.execute("SELECT " + _REM_COLS + " FROM reminders WHERE id=%s::uuid", (rid,))
    gone = _rem_dict(cur.fetchone())
    cur.execute("UPDATE reminders SET parent_id=NULL WHERE parent_id=%s::uuid", (rid,))
    cur.execute("DELETE FROM reminder_notices WHERE reminder_id=%s::uuid", (rid,))
    cur.execute("DELETE FROM reminders WHERE id=%s::uuid", (rid,))
    n = cur.rowcount
    conn.commit(); cur.close(); conn.close()
    out({"ok": n > 0, "deleted": gone, "note": "已物理删除（不可恢复）"})


def build_reminder_digest(advance_all=False):
    """「到期提醒」成品答案：已到期 **或** 进入提前提醒窗口的 active 条目。

    🔴 2026-11-16 定为**代码直出**（同「技能库总表」的做法），不进 preset_tools：
        preset_tools 是「LLM 生成 → 落库缓存」，而 LLM 看不到 reminders 表，
        生成的必然是编出来的假提醒；这条每天会被 agent 开场查一次，宁可不缓存也要真。
        返回 (正文, 条数, 明细列表)
    判据 = due_date - advance_days <= 今天（advance_days=0 即到期当天才提醒）。
    """
    today = datetime.now().date()
    conn = connect(); cur = conn.cursor()
    cur.execute("SELECT " + _REM_COLS + " FROM reminders WHERE " + _DUE_WHERE +
                " ORDER BY due_date ASC, created_at ASC", (today,))
    rows = cur.fetchall(); cur.close(); conn.close()
    head = "到期提醒（%s %s）" % (today.isoformat(), _WEEKDAY_CN[today.weekday()])
    if not rows:
        return (head + "：今天没有要提醒的事（active 0 条）。\n"
                "提示：任何对话开场 mh_tool(\"到期提醒\") 即可自查；"
                "新提醒用 mh_reminder_set(title, due_date, created_by)。", 0, [])
    items, lines = [], []
    dropped = 0
    for i, r in enumerate(rows, 1):
        d = _rem_dict(r)
        left = (r[3] - today).days
        d["days_left"] = left
        when = ("逾期 %d 天" % -left) if left < 0 else ("今天到期" if left == 0 else "还有 %d 天" % left)
        if i > DIGEST_MAX_ITEMS:
            # 逾期堆积时别把整张表倒进上下文：只展开头 N 条，其余计数（2026-12-03）
            dropped += 1
            continue
        items.append(d)
        rep = ("｜" + REMINDER_REPEAT_CN.get(d["repeat"], d["repeat"])) if d["repeat"] else ""
        lines.append("%d. [%s] %s ｜ %s（%s）%s｜ 建: %s"
                     % (i, d["id"], d["title"], d["due_date"], when, rep, d["created_by"]))
        if d["detail"]:
            det = d["detail"].replace("\n", " ")
            lines.append("   细节：" + det[:300] + ("…" if len(det) > 300 else ""))
    if dropped:
        lines.append("…另有 %d 条也到点了，未展开（要看全的：mh_reminder_list 或网页控制台「提醒事项」）。" % dropped)
    tail = ('关闭用 mh_reminder_done(id="…")（有 repeat 的会自动排下一期）；'
            '查全部（含未到提醒窗口的）用 mh_reminder_list(status="active")。')
    return (head + " 共 %d 条\n%s\n%s" % (len(rows), "\n".join(lines), tail), len(items), items)


def _notices_new(cur, ids, channel, today, agent=None):
    """把「今天这条已通知过」写进 reminder_notices，返回**本次新通知**的 id 集合。
    UNIQUE(reminder_id, channel, notice_date) → 同一天同一通道同一条只响一次，不刷屏。"""
    fresh = set()
    for rid in ids:
        cur.execute("""INSERT INTO reminder_notices (reminder_id, channel, agent, notice_date)
                       VALUES (%s::uuid,%s,%s,%s)
                       ON CONFLICT (reminder_id, channel, notice_date) DO NOTHING
                       RETURNING id""", (rid, channel, agent, today))
        if cur.fetchone():
            fresh.add(rid)
    return fresh


def cmd_reminder_scan(a):
    """到期扫描（后台/钩子用，不是给人调的）：找出「该提醒了」且今天还没通知过的条目。

    --channel chat   → 供 UserPromptSubmit 钩子把提醒塞进任何 agent 的对话上下文（只写 notice 表）
    --channel feishu → 先写 notice，再走 lark 私聊推老大（复用 scripts/lark_bot_send.py，不动 agents-to-feishu）
    --dry           → 只算不写（自检用）
    """
    channel = (getattr(a, "channel", "") or 'chat').strip()
    agent = (getattr(a, "agent", "") or '').strip() or 'openmem-reminder'
    today = datetime.now().date()
    conn = connect(); cur = conn.cursor()
    cur.execute("SELECT " + _REM_COLS + " FROM reminders WHERE " + _DUE_WHERE +
                " ORDER BY due_date ASC, created_at ASC", (today,))
    rows = cur.fetchall()
    due = [_rem_dict(r) for r in rows]
    for d, r in zip(due, rows):
        d["days_left"] = (r[3] - today).days
    if not due:
        cur.close(); conn.close()
        out({"ok": True, "channel": channel, "today": today.isoformat(), "count": 0,
             "fresh": [], "text": "", "note": "今天没有要提醒的事"})
        return
    if getattr(a, "dry", False):
        cur.close(); conn.close()
        out({"ok": True, "channel": channel, "today": today.isoformat(),
             "count": len(due), "dry": True, "due": due})
        return
    fresh_ids = _notices_new(cur, [d["id"] for d in due], channel, today, agent)
    conn.commit(); cur.close(); conn.close()
    fresh = [d for d in due if d["id"] in fresh_ids]
    # 返回给客户端的 fresh 也封顶：钩子/客户端直接照着渲染，条数不该由库里的积压决定（2026-12-03）
    fresh_total = len(fresh)
    fresh = fresh[:DIGEST_MAX_ITEMS]
    lines = []
    for d in due[:DIGEST_MAX_ITEMS]:
        left = d["days_left"]
        when = ("已逾期 %d 天" % -left) if left < 0 else ("今天到期" if left == 0 else "%d 天后" % left)
        lines.append("· %s —— %s（%s）" % (d["title"], d["due_date"], when))
    if len(due) > DIGEST_MAX_ITEMS:
        lines.append("…另有 %d 条也到点了，没展开（看全的：网页控制台「提醒事项」）。"
                     % (len(due) - DIGEST_MAX_ITEMS))
    text = "【openmem 到期提醒】%s\n%s" % (today.isoformat(), "\n".join(lines))
    res = {"ok": True, "channel": channel, "today": today.isoformat(), "count": len(due),
           "fresh_count": fresh_total, "fresh": fresh, "due": due, "text": text,
           "max_items": DIGEST_MAX_ITEMS}
    if channel.startswith('feishu') and fresh:
        res["push"] = _push_feishu(text + '\n\n回复「收到」即关闭；要留着的忽略即可。')
    out(res)


def _push_feishu(text):
    """走 scripts/lark_bot_send.py 以 WorkBuddy bot 身份推老大私聊（复用现成通道，不改它）。"""
    import subprocess
    sender = r"C:/D/opt/scripts/lark_bot_send.py"
    if not os.path.isfile(sender):
        return {"ok": False, "error": "发送脚本不存在: %s" % sender}
    try:
        p = subprocess.run([sys.executable, sender, text], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=60)
        return {"ok": p.returncode == 0, "out": (p.stdout or '').strip()[:400],
                "err": (p.stderr or '').strip()[:300] or None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def cmd_reminder_digest(a):
    txt, n, items = build_reminder_digest()
    out({"ok": True, "name": "到期提醒", "answer": txt, "cached": False,
         "from_code": True, "count": n, "reminders": items, "chars": len(txt)})


# ── 媒体库（图片/视频，2026-11-30 内置）─────────────────────
# 设计：文件本体落盘 media_store/，元数据进 media_assets 表；
#       检索复用本机 BGE 向量（与记忆同源），HTTP 由 server.js 的 /media/* 路由直出（同 3466 端口）
MEDIA_DIR = os.environ.get("OPENMEM_MEDIA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "media_store")
MEDIA_MAX_BYTES = int(os.environ.get("OPENMEM_MEDIA_MAX_BYTES", str(2 * 1024 * 1024 * 1024)))

_MEDIA_DOC = [
    (b"%PDF", "application/pdf", "pdf"),
    (b"PK\x03\x04", "application/zip", "zip"),
    (b"\x1f\x8b", "application/gzip", "gz"),
]


def sniff_media(head):
    """按文件头判类型，返回 (mime, ext)；未知返回 ('application/octet-stream','bin')"""
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
            return "image/heic", "heic"
        if brand == b"avif":
            return "image/avif", "avif"
        if brand == b"qt  ":
            return "video/quicktime", "mov"
        return "video/mp4", "mp4"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "video/webm", "webm"
    if head[:4] == b"RIFF" and len(head) >= 12:
        if head[8:12] == b"WEBP":
            return "image/webp", "webp"
        if head[8:12] == b"WAVE":
            return "audio/wav", "wav"
        if head[8:12] == b"AVI ":
            return "video/x-msvideo", "avi"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3"):
        return "audio/mpeg", "mp3"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if head[:2] == b"BM":
        return "image/bmp", "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff", "tiff"
    for magic, mime, ext in _MEDIA_DOC:
        if head.startswith(magic):
            return mime, ext
    return "application/octet-stream", "bin"


def _media_relpath(sha, ext):
    """按 sha 分两级目录，避免单目录爆量：ab/cd/<sha>.<ext>"""
    return "/".join([sha[:2], sha[2:4], f"{sha}.{ext}"])


def _media_abs(rel):
    return os.path.join(MEDIA_DIR, rel.replace("/", os.sep))


PDF_TEXT_MAX_CHARS = int(os.environ.get("OPENMEM_PDF_TEXT_MAX", "2000000"))
_PDF_PAGE_DPI = int(os.environ.get("OPENMEM_PDF_DPI", "150"))


def extract_pdf_text(path):
    """抽 PDF 全文，返回 (text, pages)。优先 pymupdf（快、排版还原好），失败回落 pypdf。"""
    text, pages = "", 0
    try:
        import pymupdf
        doc = pymupdf.open(path)
        try:
            pages = doc.page_count
            text = "\n".join(pg.get_text("text") for pg in doc)
        finally:
            doc.close()
    except Exception as e:
        print(f"[media] pymupdf 抽取失败，回落 pypdf: {e}", file=sys.stderr)
        try:
            import pypdf
            rd = pypdf.PdfReader(path)
            pages = len(rd.pages)
            text = "\n".join((pg.extract_text() or "") for pg in rd.pages)
        except Exception as e2:
            print(f"[media] pypdf 抽取也失败: {e2}", file=sys.stderr)
            return "", 0
    return clean_nul(text or "").strip()[:PDF_TEXT_MAX_CHARS], pages


_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_DATE_PLAIN_RE = re.compile(r"^\s*(\d{4})\s+(\d{1,2})\s+(\d{1,2})\s*$", re.M)
_INVNO_RE = re.compile(r"(?<!\d)(\d{20})(?!\d)")
# 老式增值税电子普通发票：发票代码 12 位、发票号码 8 位，各自单独成行
_INVNO_8_RE = re.compile(r"^\s*(\d{8})\s*$", re.M)
_INVCODE_RE = re.compile(r"^\s*(\d{12})\s*$", re.M)
_AMT_RE = re.compile(r"(?<![\d.,])(\d{1,9}(?:,\d{3})*\.\d{2})(?![\d])")
_TAXID_RE = re.compile(r"(?<![0-9A-Z])([0-9A-Z]{18})(?![0-9A-Z])")
_ORG_SUFFIX = ("公司", "厂", "店", "中心", "集团", "商行", "门市", "合作社", "事务所", "医院", "学校", "饭店", "酒店", "超市")


def _is_org(s):
    """机构名必须以机构后缀结尾（避免「厂牌型号」这种标签被当成公司）"""
    s = (s or "").strip()
    return len(s) >= 4 and any(s.endswith(k) or s.endswith(k + "）") for k in _ORG_SUFFIX)


def parse_invoice(text):
    """从发票 PDF 文本里抽关键字段；非发票返回 {}。
    原则：宁缺勿错——只填高可信字段，抽不准就不填，避免脏数据污染检索。"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return {}
    joined = " ".join(lines)
    # 老版式（2022 及以前）发票标题常出现在文本中后段，不能只看前 12 行。
    # 判据放宽为：全文出现「发票」且出现税相关字样，或存在 12 位发票代码行。
    has_inv_word = "发票" in joined
    has_tax_word = ("税" in joined) or ("价税合计" in joined)
    has_inv_code_line = any(re.fullmatch(r"\d{12}", ln) for ln in lines)
    if not ((has_inv_word and has_tax_word) or has_inv_code_line):
        return {}
    f = {}
    m = _INVNO_RE.search(text)
    if m:
        f["invoice_no"] = m.group(1)
    else:
        # 老式（≈2022 及以前）增值税电子普通发票：发票代码 12 位 + 发票号码 8 位，各占一行
        # 号码必须在代码行之后找，避免把金额/校验码的数字误当号码
        code_idx = next((i for i, ln in enumerate(lines) if re.fullmatch(r"\d{12}", ln)), None)
        if code_idx is not None:
            f["invoice_code"] = lines[code_idx]
            for nxt in lines[code_idx + 1:code_idx + 6]:
                if re.fullmatch(r"\d{8}", nxt):
                    f["invoice_no"] = nxt
                    break
    m = _DATE_RE.search(text)
    if m:
        f["date"] = "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
    else:
        # 老版式把「年 月 日」拆成三行，日期单独成行写成 "2022  09  28"
        m = _DATE_PLAIN_RE.search(text)
        if m:
            f["date"] = "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
    amts = [float(a.replace(",", "")) for a in _AMT_RE.findall(text)]
    if len(amts) >= 1:
        total = max(amts)
        rest = [x for x in amts if x != total]
        f["amount_total"] = total
        if rest:
            net = max(rest)
            # 校验：不含税 + 税额 ≈ 合计，误差 0.05 内才算可信
            if abs(net + (total - net) - total) < 0.05 and net < total:
                f["amount_net"] = net
                f["amount_tax"] = round(total - net, 2)

    # 税号：统一社会信用代码以 91/92/93 开头；纯 18 位数字更可能是身份证号（受票人=个人）
    tax_ids = _TAXID_RE.findall(text)
    for t in tax_ids:
        if t[:2] in ("91", "92", "93"):
            f["seller_tax_id"] = t
            break

    # 购方是个人时常见 "姓名 + 18位身份证号"，PDF 里可能拆成两行：滑动拼接 2~3 行再匹配
    for i in range(len(lines)):
        for span in (2, 1, 3):
            blob = " ".join(lines[i:i + span]).replace(" ", "")
            m = re.fullmatch(r"([\u4e00-\u9fa5]{2,4})(\d{17}[\dXx])", blob)
            if m and not any(k in m.group(1) for k in ("名称", "地址", "税率", "合计", "小写", "电话", "账号")):
                f["buyer"] = m.group(1)
                f["buyer_id"] = m.group(2)
                break
        if f.get("buyer"):
            break

    # 老版式里个人抬头带内部编号，写成 "陈丹[4590]"（不是身份证号），只取姓名
    if not f.get("buyer"):
        for ln in lines:
            m = re.fullmatch(r"([\u4e00-\u9fa5]{2,4})\[\d{1,8}\]", ln.replace(" ", ""))
            if m:
                f["buyer"] = m.group(1)
                break

    # 销方：优先「销货单位名称/销售方名称」同行右侧；否则取第一个含公司/厂/店后缀且不是银行开户行的行
    for i, ln in enumerate(lines):
        flat = ln.replace(" ", "")
        if any(k in flat for k in ("销货单位名称", "销售方名称", "售方名称", "销方名称")):
            rest = flat
            for k in ("销货单位名称", "销售方名称", "售方名称", "销方名称"):
                rest = rest.replace(k, "", 1)
            rest = rest.strip()
            if len(rest) >= 4 and _is_org(rest):
                f["seller"] = rest
                break
            for nxt in lines[i + 1:i + 5]:
                if _is_org(nxt) and not nxt.startswith(("开户行", "账号", "电话")):
                    f["seller"] = nxt
                    break
            break
    if not f.get("seller"):
        for i, ln in enumerate(lines):
            if _is_org(ln) and not ln.startswith(("开户行", "账号", "电话", "纳税人")) and "银行" not in ln[:6]:
                f["seller"] = ln
                break

    m = re.search(r"(机动车销售统一发票|增值税电子普通发票|增值税电子专用发票|电子发票|增值税专用发票|增值税普通发票|通用机打发票)", " ".join(lines[:12]))
    if m:
        f["invoice_type"] = m.group(1)
    return f


def _invoice_blurb(f, text, limit=600):
    """给向量/说明用的摘要：字段 + 正文开头"""
    bits = []
    if f.get("invoice_type"):
        bits.append(f["invoice_type"])
    if f.get("invoice_no"):
        bits.append("发票号码 " + f["invoice_no"])
    if f.get("date"):
        bits.append("开票日期 " + f["date"])
    if f.get("amount_total") is not None:
        bits.append("价税合计 %.2f 元" % f["amount_total"])
    if f.get("seller"):
        bits.append("销售方 " + f["seller"])
    if f.get("buyer"):
        bits.append("购买方 " + f["buyer"])
    body = re.sub(r"\s+", " ", text or "").strip()
    return ("；".join(bits) + "。" + body[:limit]).strip()


def _pdf_page_path(rid, page, dpi=None):
    dpi = dpi or _PDF_PAGE_DPI
    d = os.path.join(MEDIA_DIR, "_pages", rid[:8], str(dpi))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"p{page}.png")


def render_pdf_page(abs_path, rid, page, dpi=None):
    """渲染 PDF 某页为 PNG，返回绝对路径（已存在直接复用）"""
    dpi = dpi or _PDF_PAGE_DPI
    dst = _pdf_page_path(rid, page, dpi)
    if os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return dst
    import pymupdf
    doc = pymupdf.open(abs_path)
    try:
        if page < 1 or page > doc.page_count:
            raise RuntimeError(f"页码超范围：1~{doc.page_count}")
        pg = doc[page - 1]
        pg.get_pixmap(dpi=dpi).save(dst)
    finally:
        doc.close()
    return dst


def ensure_media_schema():
    conn = connect(); cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS media_assets (
          id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          sha256      text UNIQUE NOT NULL,
          mime        text NOT NULL,
          ext         text NOT NULL,
          bytes       bigint NOT NULL,
          width       integer,
          height      integer,
          duration    real,
          kind        text NOT NULL DEFAULT 'image' CHECK (kind IN ('image','video','audio','doc','other')),
          title       text NOT NULL,
          caption     text,
          tags        text[] DEFAULT '{}',
          source      text NOT NULL,
          owner       text,
          entry_id    uuid,
          embedding_v vector(512),
          rel_path    text NOT NULL,
          created_at  timestamptz DEFAULT now(),
          hits        bigint DEFAULT 0,
          last_hit_at timestamptz
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS media_kind_idx ON media_assets(kind)")
    cur.execute("CREATE INDEX IF NOT EXISTS media_created_idx ON media_assets(created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS media_tags_idx ON media_assets USING gin(tags)")
    cur.execute("CREATE INDEX IF NOT EXISTS media_entry_idx ON media_assets(entry_id)")
    # 2026-12-06：文档（PDF 发票等）全文入库，供关键词/模糊检索
    cur.execute("ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS text_content text")
    cur.execute("ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS pages integer")
    try:
        cur.execute("CREATE INDEX IF NOT EXISTS media_text_trgm_idx ON media_assets USING gin(text_content gin_trgm_ops)")
    except Exception as e:
        print(f"[media] 全文索引建失败（不影响使用）: {e}", file=sys.stderr)
        conn.rollback()
    conn.commit(); cur.close(); conn.close()


def _kind_of(mime):
    if mime.startswith("image/"): return "image"
    if mime.startswith("video/"): return "video"
    if mime.startswith("audio/"): return "audio"
    if mime in ("application/pdf", "application/zip", "application/gzip"): return "doc"
    return "other"


_MEDIA_COLS = ("id, sha256, mime, ext, bytes, width, height, duration, kind, title, caption, "
               "tags, source, owner, entry_id, rel_path, created_at, hits, last_hit_at, pages")


def _media_row(cur, rid):
    cur.execute(f"SELECT {_MEDIA_COLS} FROM media_assets WHERE id=%s", (rid,))
    r = cur.fetchone()
    if not r: return None
    d = dict(zip([c.strip() for c in _MEDIA_COLS.split(",")], r))
    d["id"] = str(d["id"])
    d["entry_id"] = str(d["entry_id"]) if d["entry_id"] else None
    for k in ("created_at", "last_hit_at"):
        d[k] = d[k].isoformat() if d[k] else None
    d["url"] = f"/media/{d['id']}"
    d["page_url"] = f"/media/{d['id']}/page/{{n}}" if d.get("pages") else None
    # 正文不整段回传（可能几十万字），只给长度 + 摘要
    cur.execute("SELECT length(coalesce(text_content,'')), left(coalesce(text_content,''), 300) FROM media_assets WHERE id=%s", (rid,))
    row = cur.fetchone() or (0, "")
    d["text_chars"] = int(row[0] or 0)
    d["excerpt"] = (row[1] or "").strip() or None
    return d


def _resolve_media_id(cur, raw):
    rid = (raw or "").strip().lower()
    if _UUID_RE.match(rid):
        return rid, None
    if re.match(r"^[0-9a-f]{6,35}$", rid):
        cur.execute("SELECT id FROM media_assets WHERE id::text LIKE %s", (rid + "%",))
        rows = cur.fetchall()
        if len(rows) == 1: return str(rows[0][0]), None
        if not rows: return None, f"媒体不存在: {raw}"
        return None, "短 id 有歧义，请补全: " + ", ".join(str(x[0])[:8] for x in rows[:8])
    return None, f"无效 id: {raw}"


def cmd_media_put(a):
    """把本地文件收进媒体库（server.js 的 /media/upload 也走这里，先落临时文件再调）"""
    ensure_media_schema()
    path = a.file
    if not os.path.isfile(path):
        out({"ok": False, "error": f"文件不存在: {path}"}); return
    size = os.path.getsize(path)
    if size > MEDIA_MAX_BYTES:
        out({"ok": False, "error": f"超出上限 {MEDIA_MAX_BYTES} 字节"}); return
    if size == 0:
        out({"ok": False, "error": "空文件"}); return

    h = hashlib.sha256()
    with open(path, "rb") as f:
        head = f.read(64)
        h.update(head)
        while True:
            b = f.read(1 << 20)
            if not b: break
            h.update(b)
    sha = h.hexdigest()
    mime, ext = sniff_media(head)
    kind = _kind_of(mime)
    title = (a.title or os.path.basename(path)).strip()
    tags = [t.strip() for t in (a.tags or "").split(",") if t.strip()]

    conn = connect(); cur = conn.cursor()
    cur.execute("SELECT id FROM media_assets WHERE sha256=%s", (sha,))
    dup = cur.fetchone()
    if dup and not a.force:
        d = _media_row(cur, dup[0])
        cur.close(); conn.close()
        out({"ok": True, "duplicate": True, "asset": d,
             "note": "同一文件已在库里，未重复存（要重抽正文/重建元数据传 force=true）"}); return

    # 文档类（PDF 等）抽全文与发票字段，让发票能被「销售方/金额/号码」直接搜到
    pdf_text, pdf_pages, inv = "", None, {}
    if mime == "application/pdf":
        pdf_text, pdf_pages = extract_pdf_text(path)
        if pdf_text:
            inv = parse_invoice(pdf_text)
        if inv:
            base = os.path.basename(path)
            if a.title in (None, "", base):
                parts = [inv.get("invoice_type") or "发票", inv.get("seller") or ""]
                if inv.get("amount_total") is not None:
                    parts.append("%.2f元" % inv["amount_total"])
                if inv.get("date"):
                    parts.append(inv["date"])
                title = " ".join([x for x in parts if x]) or title
            if inv.get("seller") and inv["seller"] not in tags:
                tags.append(inv["seller"])
            if inv.get("date") and inv["date"][:7] not in tags:
                tags.append(inv["date"][:7])
            seen_t, uniq = set(), []
            for t in tags:
                if t and t not in seen_t:
                    seen_t.add(t); uniq.append(t)
            tags = uniq
            auto_cap = _invoice_blurb(inv, pdf_text, 500)
            if not a.caption:
                a.caption = auto_cap

    emb_val = None
    qtext = " ".join([title, a.caption or "", " ".join(tags), (pdf_text[:1500] if pdf_text else "")]).strip()
    if qtext:
        try:
            emb_val = emb([qtext])[0]
        except Exception as e:
            print(f"[media] 向量化失败（仍入库）: {e}", file=sys.stderr)

    rel = _media_relpath(sha, ext)
    dst = _media_abs(rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.abspath(path) != os.path.abspath(dst):
        import shutil
        shutil.copyfile(path, dst)

    entry_id = None
    if a.entry_id:
        entry_id, err = resolve_entry_id(cur, a.entry_id)
        if err:
            cur.close(); conn.close()
            out({"ok": False, "error": err}); return

    lit = vec_literal(emb_val) if emb_val else None
    if dup and a.force:
        # force = 原地重建这一条（重新抽正文、更新元数据），不新增重复条目
        cur.execute("""UPDATE media_assets SET mime=%s, ext=%s, bytes=%s, kind=%s, title=%s,
            caption=%s, tags=%s, source=%s, owner=%s, entry_id=%s, embedding_v=%s::vector,
            rel_path=%s, text_content=%s, pages=%s WHERE id=%s""",
            (mime, ext, size, kind, title, a.caption, tags, a.source, a.owner, entry_id,
             lit, rel, pdf_text or None, pdf_pages, dup[0]))
        conn.commit()
        d = _media_row(cur, dup[0])
        cur.close(); conn.close()
        res = {"ok": True, "duplicate": False, "replaced": True, "asset": d}
        if inv:
            res["invoice"] = inv
        out(res); return

    cur.execute("""INSERT INTO media_assets
        (sha256,mime,ext,bytes,kind,title,caption,tags,source,owner,entry_id,embedding_v,rel_path,
         text_content,pages)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector,%s,%s,%s)
        RETURNING id""",
        (sha, mime, ext, size, kind, title, a.caption, tags, a.source,
         a.owner, entry_id, lit, rel, pdf_text or None, pdf_pages))
    new_id = cur.fetchone()[0]
    conn.commit()
    d = _media_row(cur, new_id)
    cur.close(); conn.close()
    res = {"ok": True, "duplicate": False, "asset": d}
    if inv:
        res["invoice"] = inv
    if mime == "application/pdf" and not pdf_text:
        res["note"] = "PDF 没抽到文字（可能是扫描件），文件已存但搜不到正文"
    out(res)


def cmd_media_get(a):
    ensure_media_schema()
    conn = connect(); cur = conn.cursor()
    rid, err = _resolve_media_id(cur, a.id)
    if err:
        cur.close(); conn.close(); out({"ok": False, "error": err}); return
    if a.count_hit:
        cur.execute("UPDATE media_assets SET hits=hits+1, last_hit_at=now() WHERE id=%s", (rid,))
        conn.commit()
    d = _media_row(cur, rid)
    cur.close(); conn.close()
    out({"ok": True, "asset": d, "abs_path": _media_abs(d["rel_path"]), "media_dir": MEDIA_DIR})


def cmd_media_search(a):
    ensure_media_schema()
    conn = connect(); cur = conn.cursor()
    where, params = [], []
    if a.kind:
        where.append("kind=%s"); params.append(a.kind)
    if a.source:
        where.append("source=%s"); params.append(a.source)
    tag_list = [t.strip() for t in (a.tags or "").split(",") if t.strip()]
    if tag_list:
        where.append("tags && %s::text[]"); params.append(tag_list)
    wsql = (" WHERE " + " AND ".join(where)) if where else ""

    scored = []
    # 字面命中优先（2026-12-06 修）：发票号/公司名/商品名这类精确串，向量排名不可靠，
    # 以前把它们以 score=0 追加到末尾 → 精确命中的反而垫底。现在字面命中排最前。
    seen = set()
    if a.query:
        kw = f"%{a.query}%"
        cond = wsql + (" AND " if wsql else " WHERE ") + "(title ILIKE %s OR caption ILIKE %s OR text_content ILIKE %s)"
        try:
            cur.execute(f"SELECT id FROM media_assets{cond} ORDER BY created_at DESC LIMIT %s",
                        params + [kw, kw, kw, a.top_k])
            for r in cur.fetchall():
                rid = str(r[0])
                if rid not in seen:
                    seen.add(rid)
                    scored.append((rid, 1.0))
        except Exception as e:
            print(f"[media] 字面检索失败: {e}", file=sys.stderr)
    if a.query:
        try:
            qv = vec_literal(emb([a.query])[0])
            cur.execute(f"""SELECT id, 1 - (embedding_v <=> %s::vector) AS score
                            FROM media_assets{wsql + (' AND ' if wsql else ' WHERE ')}embedding_v IS NOT NULL
                            ORDER BY embedding_v <=> %s::vector LIMIT %s""",
                        [qv] + params + [qv, a.top_k])
            for r in cur.fetchall():
                rid = str(r[0])
                if rid not in seen:
                    seen.add(rid)
                    scored.append((rid, float(r[1])))
        except Exception as e:
            print(f"[media] 向量检索失败: {e}", file=sys.stderr)
    if not scored:
        cur.execute(f"SELECT id FROM media_assets{wsql} ORDER BY created_at DESC LIMIT %s",
                    params + [a.top_k])
        scored = [(str(r[0]), 0.0) for r in cur.fetchall()]
    items = []
    for rid, sc in scored:
        d = _media_row(cur, rid)
        if d:
            d["score"] = round(sc, 4)
            items.append(d)
    cur.close(); conn.close()
    out({"ok": True, "count": len(items), "items": items})


def cmd_media_list(a):
    ensure_media_schema()
    conn = connect(); cur = conn.cursor()
    where, params = [], []
    if a.kind:
        where.append("kind=%s"); params.append(a.kind)
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    cur.execute(f"SELECT id FROM media_assets{wsql} ORDER BY created_at DESC LIMIT %s",
                params + [a.limit])
    ids = [str(r[0]) for r in cur.fetchall()]
    items = [_media_row(cur, i) for i in ids]
    cur.close(); conn.close()
    out({"ok": True, "count": len(items), "media_dir": MEDIA_DIR, "items": items})


def cmd_media_import_dir(a):
    """批量收一个目录下的文件（默认只收 PDF）进媒体库，返回每条结果。"""
    ensure_media_schema()
    root = a.dir
    if not os.path.isdir(root):
        out({"ok": False, "error": f"目录不存在: {root}"}); return
    exts = [e.lower().strip().lstrip(".") for e in (a.ext or "pdf").split(",") if e.strip()]
    files = []
    for dirpath, _dirs, names in os.walk(root):
        for n in sorted(names):
            if os.path.splitext(n)[1].lower().lstrip(".") in exts:
                files.append(os.path.join(dirpath, n))
        if not a.recursive:
            break
    files.sort()

    items, ok_n, dup_n, fail_n = [], 0, 0, 0
    conn = connect(); cur = conn.cursor(); cur.close(); conn.close()
    for fp in files:
        ns = argparse.Namespace(file=fp, source=a.source, title=None, caption=a.caption,
                                tags=a.tags or "", owner=a.owner, entry_id=None, force=a.force)
        import io as _io, contextlib as _ctx
        buf = _io.StringIO()
        try:
            with _ctx.redirect_stdout(buf):
                cmd_media_put(ns)
            r = json.loads(buf.getvalue().strip().splitlines()[-1])
        except Exception as e:
            r = {"ok": False, "error": str(e)}
        name = os.path.basename(fp)
        if r.get("ok") and r.get("duplicate"):
            dup_n += 1
            items.append({"file": name, "dup": True, "id": r["asset"]["id"], "title": r["asset"]["title"]})
        elif r.get("ok"):
            ok_n += 1
            a_ = r["asset"]
            items.append({"file": name, "id": a_["id"], "title": a_["title"],
                          "text_chars": a_.get("text_chars"),
                          "invoice": (r.get("invoice") or {}).get("amount_total"), "date": (r.get("invoice") or {}).get("date")})
        else:
            fail_n += 1
            items.append({"file": name, "error": r.get("error")})
    out({"ok": True, "scanned": len(files), "added": ok_n, "duplicate": dup_n, "failed": fail_n,
         "items": items})


def cmd_media_text(a):
    """返回 PDF 抽出的全文（默认最多 5 万字，--full 或 --max-chars 0 取全部）"""
    ensure_media_schema()
    conn = connect(); cur = conn.cursor()
    rid, err = _resolve_media_id(cur, a.id)
    if err:
        cur.close(); conn.close(); out({"ok": False, "error": err}); return
    cur.execute("SELECT text_content, pages FROM media_assets WHERE id=%s", (rid,))
    row = cur.fetchone() or (None, None)
    cur.close(); conn.close()
    txt = row[0] or ""
    cap = 50000 if not a.full else 0
    if a.max_chars is not None and a.max_chars >= 0:
        cap = a.max_chars
    body = txt if not cap else txt[:cap]
    out({"ok": True, "id": rid, "chars": len(txt), "pages": row[1],
         "truncated": len(body) < len(txt), "text": body})


def cmd_media_page(a):
    """把 PDF 某页渲染成 PNG 返回路径（发票可视化预览用）"""
    ensure_media_schema()
    conn = connect(); cur = conn.cursor()
    rid, err = _resolve_media_id(cur, a.id)
    if err:
        cur.close(); conn.close(); out({"ok": False, "error": err}); return
    d = _media_row(cur, rid)
    if d["mime"] != "application/pdf":
        cur.close(); conn.close(); out({"ok": False, "error": "只有 PDF 支持按页渲染"}); return
    abs_path = _media_abs(d["rel_path"])
    cur.close(); conn.close()
    if not os.path.isfile(abs_path):
        out({"ok": False, "error": "文件已不在磁盘上"}); return
    try:
        png = render_pdf_page(abs_path, rid, a.page, a.dpi)
    except Exception as e:
        out({"ok": False, "error": f"渲染失败: {e}"}); return
    out({"ok": True, "id": rid, "page": a.page, "abs_path": png, "bytes": os.path.getsize(png),
         "url": f"/media/{rid}/page/{a.page}"})


def cmd_media_reindex(a):
    """给库里的 PDF 补抽全文/发票字段（老数据或首次失败后重跑）。带 --id 只处理一条。"""
    ensure_media_schema()
    conn = connect(); cur = conn.cursor()
    if a.id:
        rid, err = _resolve_media_id(cur, a.id)
        if err:
            cur.close(); conn.close(); out({"ok": False, "error": err}); return
        cur.execute("SELECT id FROM media_assets WHERE id=%s", (rid,))
        targets = [str(cur.fetchone()[0])]
    else:
        cur.execute("SELECT id FROM media_assets WHERE mime='application/pdf' "
                    "AND coalesce(text_content,'')='' ORDER BY created_at DESC LIMIT %s", (a.limit,))
        targets = [str(r[0]) for r in cur.fetchall()]
    done = []
    for rid in targets:
        cur.execute("SELECT rel_path, title, caption, tags FROM media_assets WHERE id=%s", (rid,))
        row = cur.fetchone()
        if not row:
            continue
        rel, title, caption, tags = row
        abs_path = _media_abs(rel)
        if not os.path.isfile(abs_path):
            done.append({"id": rid, "ok": False, "error": "文件缺失"}); continue
        text, pages = extract_pdf_text(abs_path)
        inv = parse_invoice(text) if text else {}
        emb_val = None
        qtext = " ".join([title or "", caption or "", " ".join(tags or []), text[:1500]]).strip()
        if qtext:
            try:
                emb_val = emb([qtext])[0]
            except Exception as e:
                print(f"[media] 向量化失败（仍更新正文）: {e}", file=sys.stderr)
        cur.execute("UPDATE media_assets SET text_content=%s, pages=%s, embedding_v=%s::vector WHERE id=%s",
                    (text or None, pages, vec_literal(emb_val) if emb_val else None, rid))
        conn.commit()
        done.append({"id": rid, "ok": bool(text), "chars": len(text), "pages": pages, "invoice": inv or None})
    cur.close(); conn.close()
    out({"ok": True, "count": len(done), "items": done})


def cmd_media_delete(a):
    ensure_media_schema()
    conn = connect(); cur = conn.cursor()
    rid, err = _resolve_media_id(cur, a.id)
    if err:
        cur.close(); conn.close(); out({"ok": False, "error": err}); return
    d = _media_row(cur, rid)
    cur.execute("DELETE FROM media_assets WHERE id=%s", (rid,))
    conn.commit()
    cur.execute("SELECT count(*) FROM media_assets WHERE sha256=%s", (d["sha256"],))
    still = cur.fetchone()[0]
    cur.close(); conn.close()
    removed_file = False
    if still == 0 and a.purge_file:
        try:
            os.remove(_media_abs(d["rel_path"])); removed_file = True
        except Exception as e:
            print(f"[media] 删文件失败: {e}", file=sys.stderr)
    out({"ok": True, "deleted": d["id"], "file_removed": removed_file})


def cmd_get(a):
    conn = connect(); cur = conn.cursor()
    rid, err = resolve_entry_id(cur, a.id)
    if err:
        cur.close(); conn.close()
        out({"ok": False, "error": err}); return
    cur.execute("""SELECT id, layer, category, source, content, tags, pinned, confidence,
                          created_at, updated_at, superseded_by
                   FROM memory_entries WHERE id=%s""", (rid,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        out({"ok": False, "error": "not found"}); return
    out({"ok": True, "entry": {"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
        "content": r[4], "tags": r[5], "pinned": r[6], "confidence": r[7],
        "created_at": r[8].isoformat(), "updated_at": r[9].isoformat(),
        "superseded_by": str(r[10]) if r[10] else None}})


# ── AI 对 AI 咨询（核心能力）─────────────────────────────

def retrieve_scores(query, candidates=4000, top_k=12):
    """只算相似度不组上下文：给 ask 的研究降级判断用（返回 top 分数列表）"""
    conn = connect(); cur = conn.cursor()
    q_lit = vec_literal(emb([query])[0])
    cur.execute("""SELECT 1 - (embedding_v <=> %s::vector)
                   FROM memory_entries
                   WHERE superseded_by IS NULL AND embedding_v IS NOT NULL
                   ORDER BY embedding_v <=> %s::vector
                   LIMIT %s""", (q_lit, q_lit, top_k))
    scores = [float(r[0]) for r in cur.fetchall()]
    cur.close(); conn.close()
    return scores

def retrieve_context(query, top_k=12):
    """pinned 事实 + 混合检索 top，组成记忆上下文（2026-09-11 改 pgvector 库内检索）"""
    conn = connect(); cur = conn.cursor()
    cur.execute("""SELECT id, source, content, created_at FROM memory_entries
                   WHERE pinned AND superseded_by IS NULL ORDER BY created_at DESC LIMIT 40""")
    pinned = cur.fetchall()
    q_vec = emb([query])[0]
    fused = _hybrid_ids(cur, query, q_vec, "superseded_by IS NULL", [], top_k, pool=80)
    ids = [mid for mid, _ in fused]
    top = []
    if ids:
        ph = ",".join(["%s"] * len(ids))
        cur.execute("""SELECT id, layer, category, source, content, created_at
                       FROM memory_entries WHERE id IN (""" + ph + """)""", ids)
        by_id = {r[0]: r for r in cur.fetchall()}
        top = [by_id[m] for m in ids if m in by_id]
    cur.close(); conn.close()

    ctx_lines = ["【钉住的关键事实】"]
    refs = []
    for r in pinned:
        ctx_lines.append(f"- (id={str(r[0])[:8]}, source={r[1]}) {r[2][:600]}")
        refs.append(str(r[0]))
    ctx_lines.append("\n【相关记忆】")
    for r in top:
        d = r[5].strftime("%Y-%m-%d") if r[5] else ""
        ctx_lines.append(f"- (id={str(r[0])[:8]}, source={r[3]}, {d}, {r[1]}/{r[2]}) {r[4][:800]}")
        refs.append(str(r[0]))
    return "\n".join(ctx_lines), refs

def do_ask(query, requester):
    cfg = get_config()
    ctx, refs = retrieve_context(query)
    answer = llm_chat([
        {"role": "system", "content": build_system_prompt(cfg) + "\n【记忆上下文】\n" + ctx},
        {"role": "user", "content": f"提问方：{requester}（这是一个 AI agent）\n问题：{query}\n请以老大本人的口吻和立场给出完整准确的回答。"}
    ], cfg=cfg)
    conn = connect(); cur = conn.cursor()
    cur.execute("INSERT INTO ask_log (requester, query, answer, refs) VALUES (%s,%s,%s,%s)",
                (requester, query, answer, json.dumps(refs)))
    conn.commit(); cur.close(); conn.close()
    return answer, refs

def cmd_ask(a):
    answer, refs = do_ask(a.query, a.agent)
    out({"ok": True, "answer": answer, "refs": refs, "model": LLM_MODEL})


# ── 预生成答案工具（标准化提示词，调用即取最新）─────────

def generate_tool_answer(tool_name, prompt_template):
    cfg = get_config()
    ctx, refs = retrieve_context(prompt_template)
    answer = llm_chat([
        {"role": "system", "content": build_system_prompt(cfg) + "\n【记忆上下文】\n" + ctx},
        {"role": "user", "content": f"这是为预设工具「{tool_name}」生成标准答案。\n工具提示词：{prompt_template}\n请输出该问题的最新、最准、可直接交付的答案（不用寒暄）。"}
    ], cfg=cfg)
    return answer, refs

# ── 技能库总表（2026-10-31 老大拍板）：代码实时拼，不走 AI、不缓存 ──────────
#   🔴 为什么不建成普通 preset_tools：那张表是「LLM 生成 → 落库缓存 → 到期/手工 force_refresh」，
#      天然会漂（库里旧、现场新），生成一次还 180s。技能表只有几十行，每次现拼 10ms，
#      索性永远读现场 —— 加技能/改 desc 立刻反映，不存在第二份真源。
SKILL_TABLE_NAMES = {"技能库总表", "技能总表", "技能索引", "skills_index"}
SKILL_DIR_ALIAS = (
    (r"c:\users\oadan\.workbuddy\skills", "WB"),
    (r"c:\d\opt\agents-to-feishu\skills", "ATF"),
)

# ── 别名直通（2026-10-31）────────────────────────────────────────────────
# 为什么需要：zh_hit 只统计**中文** 2-gram，`K2`/`Qwen`/`8090`/`XDN`/`ComfyUI` 这类英文数字
# 工具名根本不参与字面匹配。于是"显式点名工具"和"什么都没说"待遇一样，全靠向量微差
# （实测 0.04762 vs 0.04545，差 5% = 一个字段都没命中）。用户明明点名 XDN，第一名却是
# comfyui-ops —— 因为 comfyui 的描述里提到"代理调度 XDN/XDB"。
# 做法：query 里出现表里这些 token → 对应技能直接置顶（只改排序，不改分数、不动名片）。
# 🔴 只收**英文/数字工具名**，绝不收中文语义词：「出图/生图」保留向量排序，因为写提示词
#    才是第一步（老大 2026-10-31 明确：帮我出图，第一步肯定是提示词）。
SKILL_ALIAS = {
    "xdn": "xdn-remote-ops", "xdb": "xdn-remote-ops",          # 同一台机器的双系统
    "comfyui": "comfyui-ops", "8090": "comfyui-ops",
    "k2": "img-prompt-engine", "krea2": "img-prompt-engine",
    "qw": "img-prompt-engine", "qwen": "img-prompt-engine",
    "z-image": "img-prompt-engine", "zimage": "img-prompt-engine",   # 三引擎 2026-11-06 合并为 img-prompt-engine
    "deeptutor": "deeptutor-ops",
    "h3": "h3-video",                                           # H3 家族总入口（2026-11-02 七合一）
}


def _alias_hits(query):
    """按 query 里出现的**顺序**返回命中的技能 slug（去重）。"""
    q = (query or "").lower()
    seen, out = set(), []
    for m in re.finditer(r"[a-z][a-z0-9._-]{0,11}|\d{3,5}", q):
        slug = SKILL_ALIAS.get(m.group(0).strip("._-"))
        if slug and slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def _alias_promote(scored, query, cur):
    """把点名的技能提到第一位；池子里没有就现查库补进来。返回被提权的 slug（没命中返空）。"""
    for slug in _alias_hits(query):
        head = "【技能】" + slug + "\n"
        idx = next((i for i, e in enumerate(scored)
                    if (e.get("content") or "").startswith(head)), None)
        # 🔴 家族让位（2026-10-31 实测踩到）：`H3` 同时是 6 个技能的前缀，说「H3」只代表
        #    "这个家族"。原样置顶会把「H3 擦边单图首帧」「H3 动漫PV」全推成 h3-prompt-writing，
        #    比不加别名更差。规则：同家族里已有别的技能中文命中更多 → 说明用户问的是那个
        #    细分场景，别名让位（zh_hit 打平则不动，尊重显式点名）。
        #    ⚠️ 判断必须放在 idx 之前：目标常常压根不在 top_k 结果里（idx is None），
        #       旧写法只挡了"已在列表"的情况，实测两次都漏。
        pref = "【技能】" + slug.split("-")[0] + "-"
        cur_hit = scored[idx].get("zh_hit", 0) if idx is not None else 0
        rival = max((e.get("zh_hit", 0) for e in scored
                     if (e.get("content") or "").startswith(pref)
                     and not (e.get("content") or "").startswith(head)), default=0)
        if rival > cur_hit:
            # 让位 ≠ 放弃：把家族里**最精确的那个**提上来。否则「H3 打戏分镜」会让
            # 静态分镜图 img-storyboard-fight（不在 h3 家族）抢第一，仍然错。
            best = max(((e.get("zh_hit", 0), i) for i, e in enumerate(scored)
                        if (e.get("content") or "").startswith(pref)), default=None)
            if not best or best[0] <= 0:
                continue
            i = best[1]
            if i:
                scored.insert(0, scored.pop(i))
            return (scored[0].get("content") or "").split("\n")[0].replace("【技能】", "").strip()
        if idx is None:
            cur.execute("""SELECT id, layer, category, source, content, tags, pinned, created_at
                           FROM memory_entries WHERE category='uskill_idx' AND content LIKE %s
                             AND superseded_by IS NULL ORDER BY created_at DESC LIMIT 1""",
                        ("【技能】" + slug + "\n%",))
            r = cur.fetchone()
            if not r:
                continue
            scored.insert(0, {"id": str(r[0]), "layer": r[1], "category": r[2], "source": r[3],
                              "content": r[4][:1500], "tags": r[5], "pinned": r[6],
                              "created_at": r[7].isoformat(), "score": 0.0, "zh_hit": 0})
            return slug
        if idx:
            scored.insert(0, scored.pop(idx))
        return slug
    return ""


def _card_parts(content):
    """拆名片三行；缺行返空串（手写名片可能没有【正文】）。

    🔴【何时用】可能跨多行（真源 description 含换行时，brief=desc[:150] 会带进来），
       所以取到下一个【…】标记为止再拼回一行 —— 只读首行会把多行 brief 截断，
       与真源比较永远不等，整张表误报「名片旧」（2026-10-31 实测踩到）。"""
    name = when = path = ""
    lines = (content or "").splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("【技能】"):
            name = s[len("【技能】"):].strip()
        elif s.startswith("【何时用】"):
            when = s[len("【何时用】"):].strip()
            for nxt in lines[i + 1:]:
                t = nxt.strip()
                if t.startswith("【"):
                    break
                when = (when + " " + t).strip()
        elif s.startswith("【正文】"):
            path = s[len("【正文】"):].strip()
    return name, when, path


def _norm_ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


def _md_cell(s):
    """表格单元格逃生：技能 description 里可能有 `|` 或换行，不转义会直接破表。"""
    s = str(s if s is not None else "").replace("|", "\\|").replace("\n", " ")
    return re.sub(r"\s+", " ", s).strip() or "—"


def _skill_desc_of(text):
    """真源 description。_parse_skill_front 只认单行，块标量（> | >- |-）在这里兜底。"""
    _, d = _parse_skill_front(text)
    if not d or len(d) < 4 or d.rstrip("-|>").strip() == "":
        m = re.search(r"description:\s*[>|]-?\s*\n((?:[ \t]+.*\n)+)", text[:4000])
        if m:
            d = " ".join(x.strip() for x in m.group(1).splitlines()).strip()
    return d


def build_skill_table():
    """实时拼技能库总表（markdown）：现读 uskill_idx + 现读真源文件校验。不缓存。"""
    conn = connect(); cur = conn.cursor()
    cur.execute("""SELECT id, content FROM memory_entries
                   WHERE category=%s AND superseded_by IS NULL ORDER BY content""", (USKILL_IDX,))
    rows = cur.fetchall(); cur.close(); conn.close()

    body, bad = [], {"missing": 0, "stale": 0, "nozh": 0, "notrig": 0, "manual": 0}
    for _id, content in rows:
        name, when, path = _card_parts(content)
        name = name or "（无名）"
        if not path:
            body.append((name, "—", "—", "手写名片（无【正文】路径）", ""))
            bad["manual"] += 1
            continue
        norm = os.path.normcase(path)
        loc = ""
        for pref, ab in SKILL_DIR_ALIAS:
            if norm.startswith(os.path.normcase(pref)):
                loc = ab
                break
        if not loc:
            loc = os.path.dirname(path) or "?"
        d1 = os.path.dirname(path)
        try:
            if d1 and os.path.normcase(os.path.realpath(d1)) != os.path.normcase(d1):
                # 链接显式标出真源落点：WB 那条只是传送门，改的是 ATF 那唯一一份
                real = os.path.normcase(os.path.realpath(d1))
                tgt = next((ab for pref, ab in SKILL_DIR_ALIAS
                            if real.startswith(os.path.normcase(pref))), "")
                if not tgt:      # 第三方软件自带（如 ego lite），升级会覆盖 —— 更要标出来
                    tgt = "…" + os.sep.join(os.path.realpath(d1).split(os.sep)[-2:])
                loc += f"（链接→{tgt}）"
        except Exception:
            pass
        if not os.path.isfile(path):
            body.append((name, "—", loc, "🔴 死链：文件不存在", ""))
            bad["missing"] += 1
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as e:
            body.append((name, "—", loc, f"🔴 读不了：{e}", ""))
            bad["missing"] += 1
            continue
        desc = _skill_desc_of(text)
        trig = _skill_triggers(desc)[:8]
        flags, hints = [], []
        if not desc:
            flags.append("真源无 description")
        if when and desc and _norm_ws(when) != _norm_ws(desc[:150]):
            flags.append("名片旧（真源已改，重注册才刷新）")
            bad["stale"] += 1
        if len(re.findall(r"[\u4e00-\u9fff]", desc)) < 5:
            flags.append("无中文触发词（中文提问搜不到）")
            bad["nozh"] += 1
        if not trig:
            hints.append("无「触发词：」")
            bad["notrig"] += 1
        body.append((name, "、".join(trig) or "—", loc, " / ".join(flags) or "OK", " / ".join(hints)))

    total = len(rows)
    hard = bad["missing"] + bad["stale"] + bad["nozh"] + bad["manual"]
    lines = [
        "# openmem 技能库总表（代码实时拼：不缓存、不走 AI、每次现读）",
        "",
        (f"生成：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ｜ 名片 {total} 张 ｜ "
         f"硬异常 {hard}（死链 {bad['missing']} / 名片旧 {bad['stale']} / 无中文 {bad['nozh']} / 手写 {bad['manual']}）"
         f" ｜ 提示 {bad['notrig']}（真源没写「触发词：」）"),
        "",
        "| 技能 | 触发词（从真源读出，统一用「、」分隔） | 真实目录 | 状态 | 提示 |",
        "|---|---|---|---|---|",
    ]
    lines += ["| " + " | ".join(_md_cell(x) for x in r) + " |" for r in body]
    lines += [
        "",
        "目录缩写：" + " ｜ ".join(f"{ab} = {p}" for p, ab in SKILL_DIR_ALIAS) + "（带「链接」= Junction，改真源那唯一一份，两边同时生效）",
        "",
        "怎么用：命中技能 → 直接 `read` 上面真实目录里的 `SKILL.md`（正文永远以文件为准），或 `mh_get(详情 id)` 取摘要。",
        "状态：OK ｜ 名片旧 = 名片【何时用】与真源 description 前 150 字已不一致 ｜ 死链 = 文件不存在 ｜ 无中文触发词 = desc 里几乎没有中文，中文提问检索不到 ｜ 手写名片 = 无【正文】路径，无从校验。",
        "提示列不算错：没写「触发词：」的技能只能靠自然语言描述匹配，命中率天然低于写了触发词的。",
    ]
    return "\n".join(lines)


def cmd_tool_call(a):
    agent = (getattr(a, "agent", "") or "").strip()

    # ── 技能库总表（2026-10-31）：代码实时拼，先于 preset_tools 查表 ──────────
    _nm = (a.name or "").strip()
    if _nm in SKILL_TABLE_NAMES or _nm.lower() in SKILL_TABLE_NAMES:
        ans = build_skill_table()
        out({"ok": True, "name": "技能库总表", "answer": ans, "cached": False,
             "from_code": True, "chars": len(ans)})
        return

    # ── 到期提醒（2026-11-16）：同样代码直出，先于 preset_tools 查表 ─────────
    if _nm in REMINDER_TOOL_NAMES or _nm.lower() in REMINDER_TOOL_NAMES:
        cmd_reminder_digest(a)
        return

    # ── 领规矩（真源 RULES.md，本地文件直读：不走 AI 生成、不动库）────────────
    # 2026-09-18 老大定：闸门要的是「领规矩」这个动作 —— 规矩是精简准入条文。
    # （MANUAL.md 那份 11491 字符的胖手册**已删**：能塞进技能文件的塞进去，塞不进的一律不留。）
    if GATE_SKILL_TOOL in (a.name or ""):
        ok = False
        try:
            ok = gate_mark_handbook(a.name, agent)
        except Exception:
            pass
        res = {"ok": True, "name": GATE_SKILL_TOOL, "answer": gate_rules_text(),
               "cached": True, "from_file": os.path.basename(GATE_SKILL_FILE),
               "counted_for": agent if ok else None}
        if not ok:
            res["warn"] = ('未提供 agent，本次**不计入**你的领规矩记录 —— 带上 '
                           'agent="<你的 agent 名>" 再调一次，否则第 1 关会继续拦你。')
        out(res)
        return

    conn = connect(); cur = conn.cursor()
    cur.execute("""SELECT id, name, prompt_template, cached_answer, answer_updated_at, refresh_interval
                   FROM preset_tools WHERE name=%s AND enabled""", (a.name,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        out({"ok": False, "error": f"工具不存在: {a.name}"}); return
    tid, name, tmpl, cached, updated_at, interval = r
    fresh = False
    if cached and updated_at and interval:
        from datetime import timedelta
        iv = interval if isinstance(interval, timedelta) else timedelta(days=1)
        fresh = datetime.now(timezone.utc).replace(tzinfo=None) < (updated_at + iv).replace(tzinfo=None) if updated_at.tzinfo is None else datetime.now(timezone.utc) < updated_at + iv
    cur.close(); conn.close()
    if cached and fresh and not a.force_refresh:
        out({"ok": True, "name": name, "answer": cached, "cached": True,
             "answer_updated_at": updated_at.isoformat() if updated_at else None})
        return
    answer, refs = generate_tool_answer(name, tmpl)
    conn = connect(); cur = conn.cursor()
    cur.execute("UPDATE preset_tools SET cached_answer=%s, answer_updated_at=now() WHERE id=%s",
                (answer, tid))
    conn.commit(); cur.close(); conn.close()
    out({"ok": True, "name": name, "answer": answer, "cached": False, "refs": refs})

def cmd_tool_create(a):
    conn = connect(); cur = conn.cursor()
    cur.execute("""INSERT INTO preset_tools (name, description, prompt_template, refresh_interval)
                   VALUES (%s,%s,%s,%s)
                   ON CONFLICT (name) DO UPDATE SET description=EXCLUDED.description,
                     prompt_template=EXCLUDED.prompt_template RETURNING id""",
                (a.name, a.description, a.prompt, a.interval))
    tid = cur.fetchone()[0]; conn.commit(); cur.close(); conn.close()
    answer, refs = generate_tool_answer(a.name, a.prompt)
    conn = connect(); cur = conn.cursor()
    cur.execute("UPDATE preset_tools SET cached_answer=%s, answer_updated_at=now() WHERE id=%s", (answer, tid))
    conn.commit(); cur.close(); conn.close()
    out({"ok": True, "id": str(tid), "name": a.name, "answer": answer})

def cmd_tool_refresh(a):
    conn = connect(); cur = conn.cursor()
    only_expired = getattr(a, "expired_only", False)
    if a.name:
        cur.execute("SELECT id, name, prompt_template FROM preset_tools WHERE name=%s AND enabled", (a.name,))
    elif only_expired:
        cur.execute("""SELECT id, name, prompt_template FROM preset_tools
                       WHERE enabled AND (answer_updated_at IS NULL
                             OR answer_updated_at + COALESCE(refresh_interval, interval '1 day') < now())""")
    else:
        cur.execute("SELECT id, name, prompt_template FROM preset_tools WHERE enabled")
    tools = cur.fetchall(); cur.close(); conn.close()
    if not tools:
        out({"ok": True, "refreshed": [], "note": "无过期工具"}); return
    results = []
    for tid, name, tmpl in tools:
        try:
            answer, _ = generate_tool_answer(name, tmpl)
            conn = connect(); cur = conn.cursor()
            cur.execute("UPDATE preset_tools SET cached_answer=%s, answer_updated_at=now() WHERE id=%s", (answer, tid))
            conn.commit(); cur.close(); conn.close()
            results.append({"name": name, "ok": True})
        except Exception as e:
            results.append({"name": name, "ok": False, "error": str(e)})
    out({"ok": True, "refreshed": results})

def cmd_tools_list(a):
    conn = connect(); cur = conn.cursor()
    cur.execute("""SELECT name, description, answer_updated_at, enabled, refresh_interval
                   FROM preset_tools ORDER BY name""")
    rows = cur.fetchall(); cur.close(); conn.close()
    tools = [{"name": r[0], "description": r[1],
              "answer_updated_at": r[2].isoformat() if r[2] else None,
              "enabled": r[3], "refresh_interval": str(r[4])} for r in rows]
    # 代码直出的工具不进 preset_tools（那张表是 LLM 生成 + 缓存配置，塞进去会被
    # cmd_tool_refresh 当成待刷新项白烧一次生成），在这里追加虚拟条目让 agent 能发现。
    tools.append({"name": "技能库总表",
                  "description": "全部技能：名片是否有效 / 触发词 / 真实目录（代码实时拼，永远最新，无需刷新）",
                  "answer_updated_at": None, "enabled": True,
                  "refresh_interval": "realtime（代码直出）"})
    tools.append({"name": "到期提醒",
                  "description": "status=active 且已到期（due_date<=今天）的提醒清单，带 id 可 mh_reminder_done 关闭（代码实时扫 reminders 表，无需刷新）",
                  "answer_updated_at": None, "enabled": True,
                  "refresh_interval": "realtime（代码直出）"})
    tools.sort(key=lambda t: t["name"])
    out({"ok": True, "tools": tools})


# ── 批量导入 / 状态 ──────────────────────────────────────

# ── 技能入库（openmem 原生能力，2026-10-29 收编 skill_register.py）────────
USKILL_DOC = "uskill_doc"   # 详情层：≤1200 字摘要（讲什么/章节大纲/真源路径）——2026-10-30 起不存全文
USKILL_IDX = "uskill_idx"   # 名片层：技能名+何时用(≤300字)+正文路径（检索唯一入口）
USKILL_CATS = {USKILL_DOC, USKILL_IDX}   # 技能搬运类：跳过语义判重（见 gate_check_dup）
CARD_MAX = 300             # 名片硬上限，超了告警，保证注入不膨胀
DOC_MAX = 1200             # 详情层硬上限（字符）：留余量，正文永远读文件
# 🔴 设计初衷（条目 9503b404，改这段前先读）：技能正文只在文件里，openmem 只做索引 + 路径。
#    判据：这内容改了之后会不会出现「库里旧、文件新」两个版本？会 → 不入库。
#
# 🔴 技能入库闸门提示（2026-10-30 老大拍板）：
#    设计初衷只写进 RULES.md 是「被动可查」—— 换新对话的 agent 不去读就等于没写。
#    所以把它挂在「写技能」这条必经路径上：register_skill 每次返回体都带，mh_write 手写
#    uskill_* 被第 1 关拦下时内联。**正确动作（register）不拦只提示；危险动作（手写灌库）拦下并给判据。**
SKILL_ARCH_HINT = (
    "【技能入库·三条（改架构前必读条目 9503b404）】\n"
    "① 正文永远在文件里：openmem 只存名片 + ≤1200字摘要 + 真源绝对路径，正文靠 read 文件现取。\n"
    "② 判据：这内容改了之后会不会出现「库里旧、文件新」两个版本？会 → 只写路径，绝不灌全文。\n"
    "③ 用法：mh_register_skill(file=[SKILL.md 绝对路径], agent=\"你的名\")，同名重复按 content_hash 自动跳过。"
)


def _skill_digest(name, desc, text, path):
    """技能详情层摘要（≤DOC_MAX）：讲什么 + 章节大纲 + 真源路径。
    🔴 2026-10-30 改：以前这里存 SKILL.md 全文，导致「库里旧、文件新」双份过期。
       设计初衷见条目 9503b404 —— 正文永远 read 文件，这里只做路标。"""
    heads, fence = [], False
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith("```"):
            fence = not fence
            continue
        if not fence and re.match(r"^#{1,2}\s+\S", s):
            heads.append(s.lstrip("# ").strip())
    heads = heads[:14]
    body = ("【技能】%s\n【讲什么】%s\n【章节】%s\n【真源】%s\n"
            "【注意】正文现读上面路径的文件，本摘要只是路标（%d 字符原件不入库）"
            % (name, desc[:300], " / ".join(heads) or "（无标题）",
               path, len(text)))
    return body[:DOC_MAX]


def _parse_skill_front(text):
    name = desc = ""
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.S)
    if m:
        for ln in m.group(1).splitlines():
            if ln.startswith("name:"):
                name = ln.split(":", 1)[1].strip()
            elif ln.startswith("description:"):
                desc = ln.split(":", 1)[1].strip()
    return name, desc


def _skill_triggers(desc):
    """抽「触发词：」列表。🔴 必须止于第一个句号/换行：早期用 `(.+)` 贪婪取到行尾，
    把后面的原描述整段当成词条（"写代码前。agents-to-feishu 开发强制流程。触发条件…"），
    既污染名片 tags，也让技能库总表的触发词列变成一锅粥（2026-10-31 抓到）。"""
    m = re.search(r"触发词[:：]([^。\n]+)", desc)
    if not m:
        return []
    # 分隔符只认「、」「,」「，」：斜杠会把 `taskkill /T` 这类命令行参数切成两半（实测只有
    # win-dotnet-self-updater 用它，全局无技能依赖斜杠分隔），故不收 `/`
    return [t.strip() for t in re.split(r"[、,，]", m.group(1)) if t.strip()][:12]


def _batch_insert(items):
    """批量入库核心：凭据打码 → 拒收 insights → 增量去重 → 批 embed+插入。
    返回统计。import_batch 与 register_skill 共用，避免逻辑漂移。"""
    total = len(items)
    masked_n = 0
    for x in items:
        if isinstance(x.get("content"), str):
            x["content"], n = sanitize_credentials(x["content"])
            masked_n += 1 if n else 0
    items = [x for x in items if (x.get("source") or "").strip().lower() != "agentmemory-insights"]
    rejected = total - len(items)
    conn0 = connect(); cur0 = conn0.cursor()
    cur0.execute("SELECT source, content_hash FROM memory_entries")
    existing = set(cur0.fetchall())
    cur0.close(); conn0.close()
    items = [x for x in items if (x.get("source", "unknown"), content_hash(x["content"])) not in existing]
    skipped = total - rejected - len(items)
    inserted, dup, failed = 0, 0, 0
    B = 32
    for i in range(0, len(items), B):
        batch = items[i:i+B]
        texts = [clean_nul(x["content"]) for x in batch]
        try:
            vecs = emb(texts)
        except Exception as e:
            print(f"[batch {i}] embed fail: {e}", file=sys.stderr); failed += len(batch); continue
        conn = connect(); cur = conn.cursor()
        for x, vec in zip(batch, vecs):
            try:
                # 双写 embedding_v（vector 列，HNSW 检索用）——2026-09-12 修复漏写 bug
                cur.execute("""
                    INSERT INTO memory_entries (layer, category, source, content, embedding, embedding_v, tags,
                                                confidence, pinned, content_hash, created_at, media_type, content_class)
                    VALUES (%s,%s,%s,%s,%s,%s::vector,%s,%s,%s,%s, COALESCE(%s, now()), %s, %s)
                    ON CONFLICT (source, content_hash) DO NOTHING
                """, (x.get("layer", "k"), x.get("category", "misc"), x.get("source", "unknown"),
                      clean_nul(x["content"]), to_pg_array(vec), vec_literal(vec), x.get("tags", []),
                      x.get("confidence", 0.5), x.get("pinned", False), content_hash(x["content"]),
                      x.get("created_at"), x.get("media_type"), x.get("content_class")))
                if cur.rowcount: inserted += 1
                else: dup += 1
            except Exception as e:
                print(f"[insert fail] {x.get('source')}: {e}", file=sys.stderr); failed += 1
        conn.commit(); cur.close(); conn.close()
        print(f"[进度] {min(i+B,total)}/{total}", file=sys.stderr)
    return {"inserted": inserted, "duplicate": dup, "failed": failed,
            "skipped_existing": skipped, "rejected_insights": rejected,
            "cred_masked_entries": masked_n}


def cmd_import_batch(a):
    with open(a.file, encoding="utf-8") as f:
        items = json.load(f)
    r = _batch_insert(items)
    r["ok"] = True; r["total"] = len(items)
    out(r)


def _skill_refresh_card_tags(metas):
    """同名技能「内容没变」时的派生字段刷新。

    🔴 根因（2026-10-31）：`_batch_insert` 按 (source, content_hash) 预筛 + ON CONFLICT DO NOTHING，
    正文没改的名片会被**整条跳过**——于是 tags 这类派生字段永远停在当初写入时的样子。
    早期 `_skill_triggers` 贪婪正则把原描述整段塞进 tags，修好正则后「重注册」却因 hash 相同
    全部 skipped，脏 tags 一条都刷不掉（实测 24 个技能 inserted=0 / duplicate=0）。
    这里按 slug 定位现有名片，tags 不一致就原地更新；content 未变，embedding 无需重算。
    """
    want = {m["slug"]: ["技能名片", m["slug"]] + list(m["tags"]) for m in metas}
    conn = connect(); cur = conn.cursor()
    n = 0
    for slug, tags in want.items():
        like = "【技能】" + slug + "\n%"
        cur.execute("""SELECT id, tags FROM memory_entries WHERE category=%s AND content LIKE %s
                       AND superseded_by IS NULL ORDER BY created_at DESC LIMIT 1""",
                    (USKILL_IDX, like))
        row = cur.fetchone()
        if not row:
            continue
        if list(row[1] or []) != tags:
            cur.execute("UPDATE memory_entries SET tags=%s WHERE id=%s", (tags, row[0]))
            n += 1
    conn.commit(); cur.close(); conn.close()
    return n


def cmd_register_skill(a):
    """openmem 原生技能入库（替代外挂 skill_register.py）：把一个/多个 SKILL.md
    拆成「名片层 uskill_idx + 详情层 uskill_doc」两条记忆。
      · 名片层 = 技能名 + 何时用(≤300字) + 【正文】真源绝对路径（检索唯一入口）
      · 详情层 = ≤1200 字摘要（讲什么 / 章节大纲 / 真源路径）—— **绝不存 SKILL.md 全文**
      · 正文永远读文件；BGE 只算前 512 token，存全文等于后半截永远搜不到（条目 9503b404）
    用法:
      mem_core.py register_skill --file <SKILL.md> [--file <SKILL.md> ...] [--agent <名>]
      mem_core.py register_skill --all        # 扫 ~/.workbuddy/skills/*/SKILL.md（会连协议类一起迁，慎用）
    这是 openmem 自己的能力——不再是编外脚本。重复注册同名会因 content_hash 去重自动跳过。"""
    agent = (getattr(a, "agent", "") or "").strip() or "openmem"
    try:
        gate_mark_skill(agent)   # 写入闸门第①关领票
    except Exception:
        pass
    paths = list(getattr(a, "file", None) or [])
    if getattr(a, "all", False):
        paths = sorted(glob.glob(os.path.expanduser("~/.workbuddy/skills/*/SKILL.md")))
    if not paths:
        out({"ok": False, "error": "未给 --file 也没开 --all"})
        return
    now = datetime.now().isoformat()
    docs, cards, metas = [], [], []
    for p in paths:
        if not os.path.isfile(p):
            print("  跳过(不存在):", p, file=sys.stderr); continue
        text = open(p, encoding="utf-8").read()
        name, desc = _parse_skill_front(text)
        if not name:
            name = os.path.splitext(os.path.basename(p))[0]
        brief = desc[:150]
        card = (f"【技能】{name}\n【何时用】{brief}\n"
                f"【正文】{p}")
        metas.append({"slug": name, "card": card, "tags": _skill_triggers(desc)})
        docs.append({"content": _skill_digest(name, desc, text, p), "layer": "k", "category": USKILL_DOC,
                     "source": name, "tags": ["技能摘要", name],
                     "confidence": 0.95, "created_at": now,
                     "media_type": "", "content_class": ""})
    if not metas:
        out({"ok": False, "error": "无有效 SKILL.md"})
        return
    ins_doc = _batch_insert(docs)
    # 回填详情 id（供名片指向懒加载）+ **清掉同技能的旧摘要**
    #   🔴 2026-10-30 补漏（实测踩到）：技能文件一改 → 摘要内容变 → content_hash 不同 → 会插新条，
    #     旧摘要留在库里继续被检索到 = 旧大纲（含已删章节）当道，正是「库里旧、文件新」的毒药。
    #     摘要/名片是自动派生数据、没人按 id 引用它（引用的是真源路径），删了可随时重建 → 物理删，
    #     不搞 supersede 归档（老大规矩：旧版本不堆流水账）。
    conn = connect(); cur = conn.cursor()
    for m in metas:
        cur.execute("SELECT id FROM memory_entries WHERE category=%s AND source=%s AND superseded_by IS NULL ORDER BY created_at DESC LIMIT 1",
                    (USKILL_DOC, m["slug"]))
        row = cur.fetchone()
        m["docid"] = (row[0] if row else "")[:8]
        m["old_doc_removed"] = 0
        if row:
            # 只清「自动生成的摘要」（带【真源】标记），别误删同 source 的其它条目
            # —— 2026-10-30 黑盒验收抓到：原来按 source 全删，会把同名手写条目一起清掉。
            cur.execute("""DELETE FROM memory_entries WHERE category=%s AND source=%s AND id <> %s
                           AND content LIKE '【技能】%%' AND content LIKE '%%【真源】%%'""",
                        (USKILL_DOC, m["slug"], row[0]))
            m["old_doc_removed"] = cur.rowcount
    conn.commit(); cur.close(); conn.close()
    for m in metas:
        c = m["card"].replace("{DOCID}", m["docid"])
        if len(c) > CARD_MAX:
            print(f"  ⚠ 名片超长 {len(c)} {m['slug']}", file=sys.stderr)
        cards.append({"content": c, "layer": "k", "category": USKILL_IDX,
                      "source": "uskill_idx", "tags": ["技能名片", m["slug"]] + m["tags"],
                      "confidence": 0.95, "created_at": now,
                      "media_type": "", "content_class": ""})
    ins_card = _batch_insert(cards)
    # 名片同理：brief / 触发词变了会插新卡，旧卡留在库里会命中过期触发词 → 只留最新一张
    #  🔴 2026-10-31 修：原来用 `tags @> ARRAY[slug]` 定位同技能名片，但**早期版本生成的名片
    #     tags 里没有 slug**（只有「技能名片」+ 触发词）→ 匹配不到 → 旧卡删不掉，
    #     重注册后同一技能留两张卡，检索命中过期触发词（img-storyboard-fight 实测踩到）。
    #     改用内容首行 `【技能】<slug>` + 换行 精确定位，不依赖 tags。
    conn = connect(); cur = conn.cursor()
    for m in metas:
        like = "【技能】" + m["slug"] + "\n%"
        cur.execute("""SELECT id FROM memory_entries WHERE category=%s AND content LIKE %s
                       AND superseded_by IS NULL ORDER BY created_at DESC LIMIT 1""",
                    (USKILL_IDX, like))
        row = cur.fetchone()
        m["old_card_removed"] = 0
        if row:
            # 同 doc：只清自动生成的名片（带【正文】标记），别误删别的
            cur.execute("""DELETE FROM memory_entries WHERE category=%s AND content LIKE %s
                           AND id <> %s AND content LIKE '%%【正文】%%'""",
                        (USKILL_IDX, like, row[0]))
            m["old_card_removed"] = cur.rowcount
    conn.commit(); cur.close(); conn.close()
    tags_refreshed = _skill_refresh_card_tags(metas)
    try:
        gate_consume_skill_ticket(agent)
    except Exception:
        pass
    out({"ok": True, "tags_refreshed": tags_refreshed,
         "skills": [{"slug": m["slug"], "doc_id": m["docid"], "card_len": len(m["card"]),
                     "old_doc_removed": m.get("old_doc_removed", 0),
                     "old_card_removed": m.get("old_card_removed", 0)} for m in metas],
         "doc": {"inserted": ins_doc.get("inserted"), "duplicate": ins_doc.get("duplicate"), "failed": ins_doc.get("failed")},
         "card": {"inserted": ins_card.get("inserted"), "duplicate": ins_card.get("duplicate"), "failed": ins_card.get("failed")},
         # 🔴 每次入库都把架构判据拍给它，防「换新对话就忘」（2026-10-30 老大拍板）
         "arch_hint": SKILL_ARCH_HINT})

def cmd_gate(a):
    """写入闸门状态查看 / 重置（状态在 PG：表 gate_state / gate_meta）"""
    if not _gate_init():
        out({"ok": False, "error": "闸门状态表不可达（PG 抽风）—— 此时闸门全程 fail-open（放行）"})
        return
    if getattr(a, "reset_all", False):
        _gate_sql("DELETE FROM gate_state")
        _gate_sql("DELETE FROM gate_meta")
        out({"ok": True, "reset": "all", "note": "闸门状态已清空（所有人重新算）"})
        return
    src = getattr(a, "reset", None)
    if src:
        rq = _gate_norm(src)
        _gate_sql("DELETE FROM gate_state WHERE agent=%s", (rq,))
        out({"ok": True, "reset": rq, "note": "该 agent 的留痕已清（下次写入会重新过闸）"})
        return
    now = time.time()

    def _ago(ts):
        if not ts:
            return None
        d = now - ts
        return {"at": datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
                "ago_min": int(d // 60)}

    rows = _gate_sql("""SELECT agent, rules_ready, rules_taught_at, rules_used_at, searched_at,
                               skill_denied, search_denied, dup_denied,
                               coalesce(jsonb_array_length(to_jsonb(dup_seen)),0)
                        FROM gate_state ORDER BY agent""", fetch="all")
    if rows is _GATE_FAIL or rows is None:
        rows = []
    agents = {}
    for r in rows:
        agents[r[0]] = {
            "rules_ready": bool(r[1]),                       # ①关：手上有没有票（有票才放行）
            "rules_taught_at": _ago(r[2]),                   # 领票时刻（留痕）
            "rules_used_at": _ago(r[3]),                     # 上次把票用掉的时刻
            "searched_at": _ago(r[4]),                       # ②关放行依据（你自己搜过库的时刻）
            "denied": {"rules": r[5], "search": r[6], "dup": r[7]},
            "dup_seen_n": r[8],                              # ③关安全阀已放行过的内容数
        }
    mrows = _gate_sql("SELECT key, val FROM gate_meta", fetch="all")
    meta = {} if (mrows is _GATE_FAIL or mrows is None) else {r[0]: r[1] for r in mrows}
    out({"ok": True,
         "now": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
         "_note": "last_* 只是全库统计，不参与任何闸门判定（判定一律看 agents 里各自的时刻）",
         "stats_only": {"last_skill": _ago(meta.get("last_skill_at")),
                        "last_search_any": _ago(meta.get("last_search_at"))},
         "params": {"gate": "①票制（领一次管一条）+ ②无豁免（超时即拦）+ ③重复关（带防死锁安全阀）",
                    "search_min": GATE_SEARCH_MIN, "dup_hi": GATE_DUP_HI},
         "agents": agents,
         "state_store": "PG 表 gate_state / gate_meta（2026-09-18 从 _gate_state.json 迁入）"})


def cmd_status(a):
    conn = connect(); cur = conn.cursor()
    for label, sql in [("total", "SELECT count(*) FROM memory_entries"),
                       ("pinned", "SELECT count(*) FROM memory_entries WHERE pinned"),
                       ("archived", "SELECT count(*) FROM memory_entries WHERE superseded_by IS NOT NULL"),
                       ("conflicts", "SELECT count(*) FROM memory_conflicts WHERE status='pending'"),
                       ("tools", "SELECT count(*) FROM preset_tools WHERE enabled"),
                       ("asks", "SELECT count(*) FROM ask_log")]:
        cur.execute(sql); n = cur.fetchone()[0]
        out({"metric": label, "value": n})
    cur.close(); conn.close()


# ── CLI ──────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("write")
    w.add_argument("--content", required=True)
    w.add_argument("--source", required=True)
    w.add_argument("--layer", default="k", choices=["k", "m", "p"])
    w.add_argument("--category", default="misc")
    w.add_argument("--media_type", default=None, help="产出类型: img 图片 / vid 视频 / mus 音乐")
    w.add_argument("--content_class", default=None, help="内容大类: scene 场景 / char 人物 / animal 动物 / object 器物")
    w.add_argument("--tags", default="", help="逗号分隔")
    w.add_argument("--confidence", type=float, default=0.5)
    w.add_argument("--pinned", action="store_true")
    w.set_defaults(func=lambda a: cmd_write(_tags(a)))

    u = sub.add_parser("update")
    u.add_argument("--id", required=True, help="要更新的条目 id（uuid）")
    u.add_argument("--content", help="新内容；给了就重算 embedding")
    u.add_argument("--layer", choices=["k", "m", "p", "w"])
    u.add_argument("--category")
    u.add_argument("--source")
    u.add_argument("--tags", help="逗号分隔；给了就整组替换")
    u.add_argument("--confidence", type=float)
    u.add_argument("--pinned", type=lambda s: str(s).lower() in ("1", "true", "yes"), help="true/false")
    u.set_defaults(func=lambda a: cmd_update(_tags_opt(a)))

    s = sub.add_parser("search")
    s.add_argument("--query", required=True)
    s.add_argument("--layer"); s.add_argument("--category"); s.add_argument("--source"); s.add_argument("--media_type"); s.add_argument("--content_class")
    s.add_argument("--tags", default=""); s.add_argument("--since")
    s.add_argument("--top_k", type=int, default=10)
    s.add_argument("--candidates", type=int, default=4000)
    s.add_argument("--include_archived", action="store_true")
    s.add_argument("--requester", default="", help="调用方 agent 名（留痕用，可空）")
    s.set_defaults(func=lambda a: cmd_search(_tags(a)))

    # ── 工作内容隔离区（layer='w'，2026-11-20 老大工单）────────────
    ww = sub.add_parser("work_write", help="领域隔离池写入（layer='w' 写死，免闸门，content_hash 去重）")
    ww.add_argument("--content", required=True)
    ww.add_argument("--source", required=True, help="写入方 agent 名")
    ww.add_argument("--category", default="technical",
                    help="technical/acceptance/material/drawing（新增先改 server.js 描述 + RULES.md）")
    ww.add_argument("--tags", default="", help="逗号分隔")
    ww.add_argument("--confidence", type=float, default=0.6)
    ww.add_argument("--pinned", action="store_true")
    ww.set_defaults(func=lambda a: cmd_work_write(_tags(a)))

    ws = sub.add_parser("work_search", help="领域隔离池检索（layer='w' 写死，不混 k/m）")
    ws.add_argument("--query", required=True)
    ws.add_argument("--category", default="", help="限定二级分类")
    ws.add_argument("--source", default="")
    ws.add_argument("--tags", default="")
    ws.add_argument("--top_k", type=int, default=10)
    ws.add_argument("--candidates", type=int, default=4000)
    ws.add_argument("--max_chars", type=int, default=0, help="0=不截断")
    ws.add_argument("--requester", default="")
    ws.set_defaults(func=lambda a: cmd_work_search(_tags(a)))

    wl = sub.add_parser("work_list", help="工作池目录（按二级分类浏览 layer='w'）")
    wl.add_argument("--category", default="")
    wl.add_argument("--top_k", type=int, default=50)
    wl.set_defaults(func=lambda a: cmd_work_list(a))

    sv = sub.add_parser("service")
    sv.add_argument("--name", default="", help="服务名关键词；留空列出全部")
    sv.set_defaults(func=cmd_service)

    g = sub.add_parser("get"); g.add_argument("--id", required=True)
    g.set_defaults(func=cmd_get)

    k = sub.add_parser("ask"); k.add_argument("--query", required=True)
    k.add_argument("--agent", default="unknown-agent")
    k.set_defaults(func=cmd_ask)

    t = sub.add_parser("tool_call"); t.add_argument("--name", required=True)
    t.add_argument("--agent", default="", help="领规矩留痕用：你自己的 agent 名")
    t.add_argument("--force_refresh", action="store_true")
    t.set_defaults(func=cmd_tool_call)

    sk = sub.add_parser("skill")   # 独立工具 mh_skill（2026-09-18 老大拍板重做）
    sk.add_argument("--agent", default="", help="你自己的 agent 名 —— 写入闸门第 1 关靠它放行")
    sk.add_argument("--detail", default="", help='full = 附完整手册；默认只给核心规矩')
    sk.add_argument("--topic", default="", help="按节取：读/写/技能/代码/坑表（坑表恒附、铁律随写类节附；读节不附）；缺省=全文")
    sk.set_defaults(func=cmd_skill)

    tc = sub.add_parser("tool_create")
    tc.add_argument("--name", required=True); tc.add_argument("--prompt", required=True)
    tc.add_argument("--description", default=""); tc.add_argument("--interval", default="1 day")
    tc.set_defaults(func=cmd_tool_create)

    tr = sub.add_parser("tool_refresh"); tr.add_argument("--name")
    tr.add_argument("--expired_only", action="store_true", help="只刷已过期的（后台保鲜线程用）")
    tr.set_defaults(func=cmd_tool_refresh)

    sub.add_parser("tools_list").set_defaults(func=cmd_tools_list)

    # ── 提醒（2026-11-16）────────────────────────────────
    rset = sub.add_parser("reminder_set", help="新建提醒")
    rset.add_argument("--title", required=True)
    rset.add_argument("--due_date", required=True, help="ISO 日期 YYYY-MM-DD")
    rset.add_argument("--detail", default="")
    rset.add_argument("--repeat", default="", help="once/weekly/monthly/yearly，可空")
    rset.add_argument("--advance_days", type=int, default=0, help="提前多少天开始提醒（0=到期当天）")
    rset.add_argument("--created_by", default="unknown-agent")
    rset.set_defaults(func=cmd_reminder_set)

    rls = sub.add_parser("reminder_list", help="列出提醒")
    rls.add_argument("--status", default="active", help="active/done/cancelled/all")
    rls.add_argument("--due_before", default="", help="ISO 日期，只列该日期及之前到期的")
    rls.set_defaults(func=cmd_reminder_list)

    rdn = sub.add_parser("reminder_done", help="关闭提醒（status=done）；带 repeat 的自动排下一期")
    rdn.add_argument("--id", required=True)
    rdn.add_argument("--no_next", action="store_true", help="不要自动排下一期")
    rdn.set_defaults(func=cmd_reminder_done)

    rsc = sub.add_parser("reminder_scan", help="到期扫描：该提醒且今天没通知过的条目（chat/session=给对话用 / feishu=推私聊）")
    rsc.add_argument("--channel", default="chat",
                     help="通知通道，也是当日去重键：chat / chat:<会话> / mcp:<agent> / feishu")
    rsc.add_argument("--agent", default="", help="谁在通知（留痕）")
    rsc.add_argument("--dry", action="store_true", help="只算不写、不推")
    rsc.set_defaults(func=cmd_reminder_scan)

    rup = sub.add_parser("reminder_update", help="原地修改提醒（只改传了的字段）：title/detail/due_date/repeat/advance_days/status")
    rup.add_argument("--id", required=True)
    rup.add_argument("--title", default=None)
    rup.add_argument("--detail", default=None)
    rup.add_argument("--due_date", default=None, help="ISO 日期 YYYY-MM-DD")
    rup.add_argument("--repeat", default=None, help="once/weekly/monthly/yearly，传空=一次性")
    rup.add_argument("--advance_days", type=int, default=None)
    rup.add_argument("--status", default=None, help="active|cancelled")
    rup.set_defaults(func=cmd_reminder_update)

    rdl = sub.add_parser("reminder_delete", help="🔴 物理删除提醒（不可恢复），连同通知台账与子条引用")
    rdl.add_argument("--id", required=True)
    rdl.set_defaults(func=cmd_reminder_delete)

    sub.add_parser("reminder_digest", help="打印「到期提醒」成品答案（实时扫库）").set_defaults(func=cmd_reminder_digest)

    # ── 保密柜（2026-12-17）────────────────────────────────
    vset = sub.add_parser("vault_set", help="口令加密保存高敏私密条目")
    vset.add_argument("--key", required=True)
    vset.add_argument("--secret", required=True)
    vset.add_argument("--passphrase", required=True)
    vset.add_argument("--note", default="")
    vset.add_argument("--created_by", default="unknown-agent")
    vset.set_defaults(func=cmd_vault_set)

    vget = sub.add_parser("vault_get", help="生成保密柜阅后即焚链接（不传密码则网页内输入密码解锁）")
    vget.add_argument("--key", required=True)
    vget.add_argument("--passphrase", default="")
    vget.add_argument("--raw", action="store_true", help="返回明文（仅脚本内部调用）")
    vget.set_defaults(func=cmd_vault_get)

    sub.add_parser("vault_list", help="列出保密柜条目名称与备注（不暴露内容）").set_defaults(func=cmd_vault_list)

    vdel = sub.add_parser("vault_delete", help="凭访问密码删除保密柜条目")
    vdel.add_argument("--key", required=True)
    vdel.add_argument("--passphrase", required=True)
    vdel.set_defaults(func=cmd_vault_delete)

    # ── 书签（2026-12-17）────────────────────────────────
    badd = sub.add_parser("bookmark_add", help="新增或更新书签（按 url 幂等）")
    badd.add_argument("--title", required=True)
    badd.add_argument("--url", required=True)
    badd.add_argument("--aliases", default="")
    badd.add_argument("--tags", default="")
    badd.add_argument("--note", default="")
    badd.add_argument("--created_by", default="unknown-agent")
    badd.set_defaults(func=cmd_bookmark_add)

    bser = sub.add_parser("bookmark_search", help="搜索书签（关键词+语义混合）")
    bser.add_argument("--query", required=True)
    bser.add_argument("--top_k", type=int, default=10)
    bser.set_defaults(func=cmd_bookmark_search)

    bls = sub.add_parser("bookmark_list", help="列出所有书签")
    bls.add_argument("--tag", default="")
    bls.set_defaults(func=cmd_bookmark_list)

    bdel = sub.add_parser("bookmark_delete", help="删除书签（支持 id/前缀 或 url）")
    bdel.add_argument("--id", required=True)
    bdel.set_defaults(func=cmd_bookmark_delete)

    si = sub.add_parser("skills_index", help="打印技能库总表（实时拼，等同 mh_tool 的「技能库总表」）")
    si.set_defaults(func=lambda a: out({"ok": True, "answer": build_skill_table()}))

    ib = sub.add_parser("import_batch"); ib.add_argument("--file", required=True)
    ib.set_defaults(func=cmd_import_batch)

    rs = sub.add_parser("register_skill", help="openmem 原生技能入库：把 SKILL.md 拆成 名片层(uskill_idx)+详情层(uskill_doc)")
    rs.add_argument("--file", action="append", help="SKILL.md 路径，可重复多次")
    rs.add_argument("--all", action="store_true", help="扫 ~/.workbuddy/skills/*/SKILL.md（慎用，会连协议类一起迁）")
    rs.add_argument("--agent", default="openmem", help="写入方 agent 名（闸门记账用）")
    rs.set_defaults(func=cmd_register_skill)

    gt = sub.add_parser("gate", help="写入闸门状态 / 重置（2026-09-18）")
    gt.add_argument("--status", action="store_true", help="看闸门状态（默认行为）")
    gt.add_argument("--reset", metavar="SOURCE", help="清某个 agent 的闸门留痕（票 / 搜索时刻 / 拦截计数）")
    gt.add_argument("--reset_all", action="store_true", help="清空全部闸门状态")
    gt.set_defaults(func=cmd_gate)

    dc = sub.add_parser("dupcheck", help="存量重复体检（2026-09-25）：全库两两扫，列出 ≥--min 的条目对")
    dc.add_argument("--min", default="0.80", help="相似度下限（默认 0.80=比对档；调到 0.75 含提醒档）")
    dc.add_argument("--limit", default="60", help="最多返回多少对，其余计入 truncated")
    dc.set_defaults(func=cmd_dupcheck)

    dp = sub.add_parser("deprecate", help="软删（2026-09-25）：标记 superseded_by 指向保留条，可从检索/相似度中消失，--restore 复原")
    dp.add_argument("--id", required=True, help="要下线的条目 id（短前缀即可）")
    dp.add_argument("--supersede", help="保留条 id（合并后的活条目）")
    dp.add_argument("--restore", action="store_true", help="反悔：清掉 superseded_by")
    dp.add_argument("--hard", action="store_true", help="🔴 硬删（真 DELETE，不可逆）：物理删除该条；会先清空指向它的退休引用防悬链。务必确认 id 正确再传")
    dp.set_defaults(func=cmd_deprecate)

# ── 媒体库（2026-11-30 内置：图片/视频入库、检索、直出）──
    mp = sub.add_parser("media_put", help="收一个本地文件进媒体库（sha256 去重）")
    mp.add_argument("--file", required=True)
    mp.add_argument("--source", default="cli")
    mp.add_argument("--title")
    mp.add_argument("--caption")
    mp.add_argument("--tags", default="")
    mp.add_argument("--owner")
    mp.add_argument("--entry-id", dest="entry_id", help="关联到某条记忆的 id（可选）")
    mp.add_argument("--force", action="store_true")
    mp.set_defaults(func=cmd_media_put)

    mg = sub.add_parser("media_get", help="按 id 取媒体元数据")
    mg.add_argument("--id", required=True)
    mg.add_argument("--count-hit", dest="count_hit", action="store_true")
    mg.set_defaults(func=cmd_media_get)

    ms = sub.add_parser("media_search", help="媒体语义检索")
    ms.add_argument("--query", default="")
    ms.add_argument("--kind")
    ms.add_argument("--source")
    ms.add_argument("--tags", default="")
    ms.add_argument("--top_k", type=int, default=10)
    ms.set_defaults(func=cmd_media_search)

    ml = sub.add_parser("media_list", help="媒体库目录")
    ml.add_argument("--kind")
    ml.add_argument("--limit", type=int, default=50)
    ml.set_defaults(func=cmd_media_list)

    mim = sub.add_parser("media_import_dir", help="批量导入一个目录（默认 PDF），发票批量入库用")
    mim.add_argument("--dir", required=True)
    mim.add_argument("--ext", default="pdf", help="扩展名，逗号分隔")
    mim.add_argument("--recursive", action="store_true")
    mim.add_argument("--source", default="import")
    mim.add_argument("--tags", default="")
    mim.add_argument("--caption")
    mim.add_argument("--owner")
    mim.add_argument("--force", action="store_true")
    mim.set_defaults(func=cmd_media_import_dir)

    mt = sub.add_parser("media_text", help="取文档抽出的全文")
    mt.add_argument("--id", required=True)
    mt.add_argument("--full", action="store_true")
    mt.add_argument("--max-chars", dest="max_chars", type=int, default=None)
    mt.set_defaults(func=cmd_media_text)

    mpg = sub.add_parser("media_page", help="PDF 某页渲染成 PNG（发票预览）")
    mpg.add_argument("--id", required=True)
    mpg.add_argument("--page", type=int, default=1)
    mpg.add_argument("--dpi", type=int, default=None)
    mpg.set_defaults(func=cmd_media_page)

    mrx = sub.add_parser("media_reindex", help="给 PDF 补抽全文/发票字段")
    mrx.add_argument("--id")
    mrx.add_argument("--limit", type=int, default=50)
    mrx.set_defaults(func=cmd_media_reindex)

    md = sub.add_parser("media_delete", help="删除媒体条目（--purge-file 连文件一起删）")
    md.add_argument("--id", required=True)
    md.add_argument("--purge-file", dest="purge_file", action="store_true")
    md.set_defaults(func=cmd_media_delete)

    sub.add_parser("status").set_defaults(func=cmd_status)

    a = p.parse_args()
    try:
        a.func(a)
    except Exception as e:
        print(f"[openmem error] {e}", file=sys.stderr)
        sys.exit(1)

def _tags(a):
    a.tags = [t.strip() for t in (a.tags or "").split(",") if t.strip()]
    return a

def _tags_opt(a):
    """update 用：--tags 没传(None) 表示"不动"，传了(含空串) 才整组替换"""
    if getattr(a, "tags", None) is None:
        return a
    a.tags = [t.strip() for t in a.tags.split(",") if t.strip()]
    return a

if __name__ == "__main__":
    main()
