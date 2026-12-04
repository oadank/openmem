# openmem

个人多 Agent 的**统一记忆中枢**：一个 PostgreSQL 库，一处写、全体读。

其他 AI 通过 MCP 接入；人通过 Web 控制台检索、问答、治理记忆。
除了「记事情」，它还管**提醒**、**媒体文件**、**生图提示词配方**、**技能索引**，并把工地/光伏业务单独隔成一层。

## 它解决什么

| 问题 | openmem 的做法 |
|---|---|
| 记忆散落在多个 agent / 文件 | 统一进 `memory_entries`，带向量与元数据 |
| 标准问题每个 bot 都重推一遍 | `preset_tools` 预生成答案，秒回且可保鲜 |
| 需要「像问本人一样」的综合回答 | `mh_ask`：检索记忆 + 画像 → LLM 回答，带引用 |
| 记过的事到日子没人提 | `reminders` + 对话注入钩子 + 飞书推送 |
| 图片/视频只能塞文本里 | `media_assets` + `media_store/` 落盘 + HTTP 直链 |
| 生图提示词散在各处 | 独立提示词库 `layer='p'`，与经验记忆分池 |
| 工地/光伏资料污染经验检索 | 独立工作池 `layer='w'`，双向隔离 |
| 新 agent 不知道有哪些技能 | `mh_register_skill` 建索引，`mh_tool("技能库总表")` 实时查 |

## 架构

```text
MCP clients (Claude / Codex / bots / …)
        │  Streamable HTTP :3466/mcp  或  stdio
        ▼
   server.js  ──spawn──►  mem_core.py  ──►  PostgreSQL (openmem)
   :3466 MCP / /media/*         │
                                ├── Embeddings API（OpenAI 兼容）
                                └── Chat LLM API（OpenAI 兼容）

   web_server.py :3467  ────────┘    （Web 控制台，复用同一内核）
```

- **`server.js`**：MCP 层（stdio / Streamable HTTP）＋ 内置媒体库的 `/media/*` 路由（同端口 3466，视频支持 Range）；工具转发到 Python 内核
- **`mem_core.py`**：业务内核 + CLI（写入闸门、混合检索、咨询、预设工具、提醒、媒体、提示词库、工作池、技能索引、导入）
- **`web_server.py` + `web_page.html`**：Web 控制台（检索 / 问答 / 治理 / 提醒 / 设置）
- **`cred_guard.py`**：写库前打码（防明文密钥进记忆）
- **`hooks/`**：各 agent 侧的前置/后置闸门脚本（见下文）

## 数据的四层

`memory_entries.layer` 区分四类内容，**检索默认互不串池**：

| layer | 含义 | 入口工具 |
|---|---|---|
| `k` | 知识（长期结论、规范、事实） | `mh_write` / `mh_search` |
| `m` | 记忆（某次事件、踩坑经过） | `mh_write` / `mh_search` |
| `p` | **提示词库**（生图/视频/音乐配方） | `mh_pr_*` |
| `w` | **工作内容隔离区**（工地/光伏技术、验收、物料、图纸） | `mh_w_*` |

另外还有三张「不进记忆检索」的表：`reminders`（待办）、`media_assets`（媒体库）、`preset_tools`（预生成答案）。

## 数据表

| 表 | 用途 |
|---|---|
| `memory_entries` | 记忆正文 + embedding + pinned / superseded 链 + `content_hash` 去重 |
| `memory_conflicts` | 治理待审冲突 |
| `preset_tools` | 预生成答案（prompt + 缓存 + 保鲜周期） |
| `ask_log` | 咨询日志与引用（Web 多轮用 `session_id` 归组） |
| `app_config` | 运行配置（persona / 模型 / key 等，覆盖环境变量默认值） |
| `reminders` | 结构化待办（到期日、提前量、repeat 周期、`parent_id` 串起自动排期） |
| `reminder_notices` | 已通知台账，`UNIQUE(提醒, 通道, 日期)` → 同一天同一通道只响一次 |
| `media_assets` | 媒体元数据（sha256 去重、kind、尺寸/时长、tags、`rel_path`、向量） |
| `search_log` | 检索留痕（谁查了什么、命中哪些 id） |
| `gate_state` | 每个 agent 的闸门状态（是否查过记忆、是否领过规矩票、被拦次数） |
| `gate_meta` | 闸门全局键值（如规则版本） |

建库：

```bash
createdb openmem
psql openmem -f schema.sql
```

> `reminders` / `reminder_notices` 在 `schema.sql` 中；
> `media_assets` / `search_log` / `gate_state` / `gate_meta` 由 `mem_core.py` 首次使用时自动建表，无需手动执行。

## 快速开始

### 1. 依赖

- Node.js 18+
- Python 3.10+：`psycopg2-binary`、`requests`（见 `requirements.txt`）
- PostgreSQL 14+（向量列用 `real[512]` / `vector(512)`，本机 BGE 模型 `bge-small-zh-v1.5`）
- OpenAI 兼容的 **embeddings** 与 **chat** 端点

```bash
npm install   # @modelcontextprotocol/sdk + zod（若未提供 package.json，按需安装）
python -m pip install -r requirements.txt
```

### 2. 配置

```bash
cp .env.example .env
# 编辑 .env：PG、LLM、embedding 等
```

进程启动时会自动读项目根目录的 `.env`（**不要提交**）。

可选本地文件（均 gitignore）：

| 文件 | 用途 |
|---|---|
| `persona.local.txt` | `mh_ask` 默认主人画像（Web 设置若已保存则以库为准） |
| `cred_guard_local.py` | 短口令精确替换表（公开仓 `cred_guard.py` 默认空表） |
| `media_store/` | 媒体文件本体（可被 `OPENMEM_MEDIA_DIR` 覆盖） |

### 3. 启动

```bash
# MCP over HTTP（同时提供 /media/* 媒体直链）
node server.js --http 3466

# MCP over stdio
node server.js

# Web 控制台
python web_server.py --port 3467
```

## MCP 接入

HTTP：

```json
{ "mcpServers": { "openmem": { "url": "http://127.0.0.1:3466/mcp" } } }
```

stdio：

```json
{ "mcpServers": { "openmem": { "command": "node", "args": ["./server.js"] } } }
```

## MCP 工具（32 个）

### 记忆基本操作

| 工具 | 作用 |
|---|---|
| `mh_write` | 写入记忆（`source` 必填；`layer` k/m；写前过查重三档闸门） |
| `mh_update` | 按 id 原地更新（保留 id，重算向量） |
| `mh_get` | 按 id 取单条（支持 ≥6 位短 id 前缀） |
| `mh_search` | 混合检索（向量 + 元数据过滤） |
| `mh_status` | 健康与统计 |

### 问答与预设答案

| 工具 | 作用 |
|---|---|
| `mh_ask` | AI 对 AI 咨询，答案带 `REF` 引用 |
| `mh_tool` | 取预生成答案（秒回；「技能库总表」「到期提醒」为代码直出） |
| `mh_tools_list` | 列出全部预设工具及新鲜度 |

### 提醒系统

| 工具 | 作用 |
|---|---|
| `mh_reminder_set` | 新建提醒（到期日、`advance_days` 提前量、`repeat` 周期） |
| `mh_reminder_list` | 按状态列出提醒（带 `days_left`，负数=逾期） |
| `mh_reminder_update` | 原地改标题/日期/周期/提前量/状态 |
| `mh_reminder_done` | 关闭并记 `done_at`；带 `repeat` 时自动排下一期 |
| `mh_reminder_delete` | 物理删除（不可恢复） |
| `mh_reminder_scan` | 到期扫描：返回已到期/进入提醒窗口的条目，`channel="feishu"` 可直接推飞书 |

### 媒体库

| 工具 | 作用 |
|---|---|
| `mh_media_put` | 收文件进媒体库（落 `media_store/`，sha256 去重） |
| `mh_media_get` | 取元数据 + 可访问直链 |
| `mh_media_search` | 语义/关键词搜媒体（支持 `kind` 过滤） |
| `mh_media_list` | 按时间倒序列目录 |
| `mh_media_delete` | 删条目（`purge_file` 时连文件删） |

### 提示词库（layer=`p`，与记忆分池）

| 工具 | 作用 |
|---|---|
| `mh_pr_write` | 写提示词索引卡（用途 / 类别 / 真源路径 / 实测结论） |
| `mh_pr_search` | 只在提示词库里搜（`kind="img_char_sfw"` 等直达类别） |
| `mh_pr_best` | 取某类别当前最佳配方（pinned / 高置信优先） |
| `mh_pr_get` | 按 id 取单张索引卡 |
| `mh_pr_random` | 从本地 wildcards 随机抽一条完整可用提示词 |

### 工作内容隔离区（layer=`w`）

| 工具 | 作用 |
|---|---|
| `mh_w_write` | 写工地/光伏业务内容（technical / acceptance / material / drawing） |
| `mh_w_search` | 只搜工作池，绝不混入经验记忆与提示词 |
| `mh_w_list` | 按二级分类翻目录 |

### 技能索引与治理

| 工具 | 作用 |
|---|---|
| `mh_register_skill` | 登记 SKILL.md：名片层 + ≤1200 字摘要 + **正文绝对路径**（正文永远留文件） |
| `mh_skill` | 领「写入规矩票」，含闸门说明与坑表 |
| `mh_dupcheck` | 全库两两查重体检，输出条目对与相似度分档 |
| `mh_deprecate` | 下线/软删（合并到保留条）或硬删 |
| `mh_service` | 服务台账按名查询（若已导入 agent-matrix） |

**建议优先级**：标准问题 → `mh_tool` → 需要原始片段 → `mh_search` → 需要综合口吻 → `mh_ask`。
**写入纪律**：先查重（`mh_search` / `mh_dupcheck`）再写；同一件事用 `mh_update` 合并，不要新增一份。

写入示例：

```text
mh_write(content="…结论/坑…", source="<agent名>", layer="m",
         category="lessons", tags=["…"], confidence=0.8)
```

## 提醒系统

三层配合，缺一层就会「记了但没人提」：

1. **存储**：`reminders` 表，支持提前量、周期、完成后自动排下一期。
2. **注入**：`hooks/reminder_inject.py` 挂在 agent 的 `UserPromptSubmit` 上，快到期的提醒直接进模型上下文，AI 在正常回复里顺口提醒。
3. **推送**：`mh_reminder_scan(channel="feishu")` 以 bot 身份推到飞书私聊；同一天同一通道同一条只响一次（`reminder_notices` 去重）。

跨机客户端只需 `GET /api/reminder/scan?channel=chat:<name>&agent=<name>`。

> 提醒与记忆**分池**：不进语义检索、不参与查重。改提醒不需要「写入票」。

## 媒体库

- 文件本体落 `media_store/`（按 sha256 前两位分目录），元数据进 `media_assets`
- **sha256 自动去重**：同一文件重复入库不会存两份
- 检索复用本机 BGE 向量，与记忆同源，所以「电动车激活码」「身份证正面」这种中文描述可直接搜
- HTTP 直出（同 3466 端口）：

```text
GET    /media/<id>            原文件（支持 Range，视频可拖进度）
GET    /media/<id>/meta       元数据 JSON
GET    /media/?kind=image&limit=   目录列表
GET    /media/search?q=&kind=      语义检索
POST   /media/upload          上传（?title=&caption=&tags=&source=&owner=）
DELETE /media/<id>?purge=1    删条目（可连文件删）
```

> 图片/视频**不要塞进 `mh_write` 正文**，正文只存路径，媒体走媒体库。

## 提示词库与工作隔离区

- **提示词库 `layer='p'`**：与经验记忆物理分池。`mh_search` 搜不到提示词，必须用 `mh_pr_*`；反之提示词也不会污染经验检索。存的是「索引卡」（用途 + 类别 + 真源路径 + 实测评分/seed），正文在 git 里，避免两份真源漂移。
- **工作池 `layer='w'`**：工地/光伏的施工工艺、验收口径、物料规格、图纸索引。`mh_w_search` 只在本池内检索，同时关闭技能别名直通，防止名片类条目（`layer='k'`）被硬插进工作结果。

## 技能索引

技能正文永远在 `SKILL.md` 文件里，openmem 只存**名片 + ≤1200 字摘要 + 真源绝对路径**：

- 判据：这内容改了会不会出现「库里旧、文件新」两个版本？会 → 不入库，只登记路径
- `mh_tool("技能库总表")` 每次现读文件拼表，永远最新，无需刷新
- 技能搬运类（`uskill_idx` / `uskill_doc`）跳过语义判重，真正的重复由 `content_hash` 挡住

## Web 控制台

默认 `https://127.0.0.1:3467`（**无鉴权**，勿对公网裸奔；2026-10-22 起单栈 https，证书 `C:\D\opt\certs\localhost\`，缺证书自动回落 http；curl 测试加 `--ssl-no-revoke`）。

| 页签 | 能力 |
|---|---|
| 问问中枢 | 流式问答、引用卡片、历史 |
| 检索 | 语义检索 + 高亮，可编辑/删除 |
| 浏览 | 分页 + 分类/来源过滤 |
| 提醒事项 | 增删改、标记完成、逾期徽标 |
| 预设工具 | 查看/刷新缓存答案 |
| 入职包 | 导出新 agent 需要的钉住事实与工具清单 |
| 设置 | 提示词 / 模型 / key（写入 `app_config`，即时生效） |

主要 API：

```text
GET  /api/stats /api/health /api/search /api/browse /api/entry
GET  /api/tools /api/history /api/refs /api/onboarding
GET  /api/reminders /api/reminder/scan
GET  /api/config /api/models /api/agent/status
POST /api/ask_stream /api/entry/edit /api/tool/refresh /api/tool/create
POST /api/reminder/create /api/reminder/update /api/reminder/done
POST /api/config /api/config/reset /api/absorb
POST /api/govern/scan /api/govern/job /api/govern/verify /api/govern/execute
```

## 写入闸门

`mem_core.py` 写入前有三道闸门，防止记忆库被同质内容灌满：

| 闸门 | 行为 |
|---|---|
| ① 规矩票 | 未领 `mh_skill` 票的 agent 首次写入被拦，带票重交即放行 |
| ② 就近检索 | 写前必须查过记忆（`gate_state.searched_at` 记账） |
| ③ 查重三档 | ≥0.88 硬拦（只许 `mh_update` 合并）／≥0.80 当场比对原文／≥0.75 放行但点名提示 |

防死锁安全阀：同一版内容被拦过一次后再交一次即放行；台账族（`source=agent-matrix` 的 services/capabilities）只按首行标题判同，避免同模板不同实体被 0.98 误杀。

## Agent 侧钩子（`hooks/`）

| 脚本 | 挂点 | 作用 |
|---|---|---|
| `memory_gate.py` | PreToolUse | 本轮没查过 openmem，动手类工具一律 deny |
| `skill_gate_hook.py` | UserPromptSubmit | 每轮注入技能检索总纲 |
| `reminder_inject.py` | UserPromptSubmit | 到期提醒注入上下文 |
| `goal_gate.py` | PreToolUse | 没落合格目标不许动手 |
| `ops_gate.py` | PreToolUse(Bash) | 文本级硬拦已知错误操作 |
| `long_task_guard.py` | PreToolUse | 长任务必须后台执行 |
| `file_hygiene_guard.py` | PreToolUse | 写文件前先过卫生检查 |
| `ledger_gate.py` / `ledger_ack.py` | PreToolUse | 片子比错误台账新就不许交付 |
| `deliver_check.py` | PreToolUse | 交付图片前必须亲眼看一遍 |
| `verbosity_guard.py` | Stop | 回复超长退回重写 |
| `prompt_guard.py` / `canvas_asset_guard.py` / `asr_gate.py` | PreToolUse | 生图提示词锁构图 / 画布素材来源 / 禁云端 ASR |

这些是「给 agent 用的」，不是 openmem 服务本体必需；按需挑着装。

## CLI（不经 MCP）

```bash
python mem_core.py write --content "..." --source me --layer m --category lessons
python mem_core.py search --query "..." --top_k 5
python mem_core.py ask --query "..." --agent mybot
python mem_core.py status
```

## 辅助脚本

| 文件 | 用途 |
|---|---|
| `import_sources.py` | 从本地 markdown 目录批量导入（路径请按环境改） |
| `import_agentmatrix.py` | 服务总表目录指纹同步导入 |
| `mcp_call.py` | 命令行调用 MCP 工具 |
| `audit_*.py` | 一次性审计/聚类辅助 |

## 配置优先级

对 AI 问答相关项（模型、key、persona 等）：

```text
数据库 app_config  >  环境变量 / .env  >  代码默认值
```

## 环境变量（除 .env 常用项外）

| 变量 | 默认 | 说明 |
|---|---|---|
| `OPENMEM_MEDIA_DIR` | `./media_store` | 媒体文件落盘目录 |
| `OPENMEM_MEDIA_MAX_BYTES` | 2 GB | 单个媒体文件上限 |

## 安全

- 密钥只放 `.env` 或服务环境变量，**不要写进源码或提交 git**
- `cred_guard` 是写入时的尽力打码，不能替代密钥治理
- Web / MCP 默认无鉴权：本机或反向代理 + 认证后再暴露
- 媒体直链同样无鉴权，`/media/<id>` 拿到 id 即可下载

## License

按你的仓库选择（例如 MIT）。
