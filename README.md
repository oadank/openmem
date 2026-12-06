# openmem

个人多 Agent 的**统一记忆中枢**：一个 PostgreSQL 库，一处写、全体读。

其他 AI 通过 MCP 接入；人通过 Web 控制台检索、问答、治理记忆。
除了记事情，它还管**提醒**、**媒体文件**、**生图提示词配方**、**技能索引**，并把某一业务/项目领域的专有资料单独隔成一层。

## 它解决什么

| 问题 | openmem 的做法 |
|---|---|
| 记忆散落在多个 agent / 文件 | 统一进 `memory_entries`，带向量与元数据 |
| 标准问题每个 bot 都重推一遍 | `preset_tools` 预生成答案，秒回且可保鲜 |
| 需要「像问本人一样」的综合回答 | `mh_ask`：检索记忆 + 画像 → LLM 回答，带引用 |
| 记过的事到日子没人提 | `reminders` + 对话注入钩子 + 飞书推送 |
| 图片/视频只能塞文本里 | `media_assets` + `media_store/` 落盘 + HTTP 直链 |
| 生图提示词散在各处 | 独立提示词库 `layer='p'`，与经验记忆分池 |
| 业务领域资料污染通用记忆 | 独立领域池 `layer='w'`，双向隔离 |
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

| 文件 | 角色 |
|---|---|
| `server.js` | MCP 层（stdio / Streamable HTTP）＋ 媒体库 `/media/*` 路由（同端口 3466，视频支持 Range），工具转发到 Python 内核 |
| `mem_core.py` | 业务内核 + CLI：写入闸门、混合检索、咨询、预设工具、提醒、媒体、提示词库、工作池、技能索引、导入 |
| `web_server.py` + `web_page.html` | Web 控制台：检索 / 问答 / 治理 / 提醒 / 设置 |
| `cred_guard.py` | 写库前打码，防明文密钥进记忆 |
| `hooks/` | 各 agent 侧前置/后置闸门脚本，按需安装 |

## 数据的四层

`memory_entries.layer` 区分四类内容，**检索默认互不串池**：

| layer | 含义 | 内容举例 | 入口工具 |
|---|---|---|---|
| `k` | 知识（长期结论、规范、事实） | 环境事实、服务端口、项目索引 | `mh_write` / `mh_search` |
| `m` | 记忆（某次事件、踩坑经过） | 事故复盘、临时决策 | `mh_write` / `mh_search` |
| `p` | 提示词库 | 生图 / 视频 / 音乐配方 | `mh_pr_*` |
| `w` | 领域隔离池 | 某业务/项目的技术规范、验收口径、物料规格、图纸资料 | `mh_w_*` |

不进记忆检索的三类数据各自成表：`reminders`（待办）、`media_assets`（媒体）、`preset_tools`（预生成答案）。

## 数据表（核心 8 张）

| 表 | 用途 |
|---|---|
| `memory_entries` | 记忆正文 + embedding + pinned / superseded 链 + `content_hash` 去重 |
| `memory_conflicts` | 治理待审冲突 |
| `preset_tools` | 预生成答案（prompt + 缓存 + 保鲜周期） |
| `ask_log` | 咨询日志与引用（Web 多轮用 `session_id` 归组） |
| `app_config` | 运行配置（persona / 模型 / key，覆盖环境变量默认值） |
| `reminders` | 结构化待办（到期日、提前量、repeat 周期、`parent_id` 串起自动排期） |
| `reminder_notices` | 已通知台账，`UNIQUE(提醒, 通道, 日期)`，同一天同一通道只响一次 |
| `media_assets` | 媒体元数据（sha256 去重、kind、尺寸/时长、tags、`rel_path`、向量） |

## 数据表（辅助 3 张，自动建）

| 表 | 用途 | 何时创建 |
|---|---|---|
| `search_log` | 检索留痕：谁查了什么、命中哪些 id | 首次检索 |
| `gate_state` | 每个 agent 的闸门状态：查过记忆没、领过规矩票没、被拦次数 | 首次写入 |
| `gate_meta` | 闸门全局键值（如规则版本） | 首次写入 |

建库：

```bash
createdb openmem
psql openmem -f schema.sql
```

> `reminders` / `reminder_notices` 在 `schema.sql` 里；`media_assets` 等辅助表由 `mem_core.py` 首次使用时自建，不用手动执行。

## 快速开始

| 依赖 | 要求 |
|---|---|
| Node.js | 18+（`@modelcontextprotocol/sdk` + `zod`） |
| Python | 3.10+，`psycopg2-binary`、`requests`（见 `requirements.txt`） |
| PostgreSQL | 14+，向量列 `real[512]`，本机 BGE 模型 `bge-small-zh-v1.5` |
| LLM 端点 | OpenAI 兼容的 embeddings + chat |

```bash
npm install
python -m pip install -r requirements.txt
cp .env.example .env     # 编辑 PG / LLM / embedding；进程启动自动读，不要提交
```

| 可选本地文件（均 gitignore） | 用途 |
|---|---|
| `persona.local.txt` | `mh_ask` 默认主人画像（Web 设置若已保存则以库为准） |
| `cred_guard_local.py` | 短口令精确替换表（公开仓 `cred_guard.py` 默认空表） |
| `media_store/` | 媒体文件本体，可被 `OPENMEM_MEDIA_DIR` 覆盖 |

| 启动方式 | 命令 | 用途 |
|---|---|---|
| MCP over HTTP | `node server.js --http 3466` | 同时提供 `/media/*` 媒体直链 |
| MCP over stdio | `node server.js` | 本地进程直连 |
| Web 控制台 | `python web_server.py --port 3467` | 人用界面 |

## MCP 接入

| 传输 | 配置 |
|---|---|
| HTTP | `{ "mcpServers": { "openmem": { "url": "http://127.0.0.1:3466/mcp" } } }` |
| stdio | `{ "mcpServers": { "openmem": { "command": "node", "args": ["./server.js"] } } }` |

## MCP 工具（32 个）

### 记忆基本操作（5）

| 工具 | 作用 |
|---|---|
| `mh_write` | 写入记忆（`source` 必填，`layer` k/m，写前过查重三档闸门） |
| `mh_update` | 按 id 原地更新，保留 id，重算向量 |
| `mh_get` | 按 id 取单条，支持 ≥6 位短 id 前缀 |
| `mh_search` | 混合检索：向量 + 元数据过滤 |
| `mh_status` | 健康与统计 |

### 问答与预设答案（3）

| 工具 | 作用 |
|---|---|
| `mh_ask` | AI 对 AI 咨询，答案带 `REF` 引用 |
| `mh_tool` | 取预生成答案，秒回；「技能库总表」「到期提醒」为代码直出 |
| `mh_tools_list` | 列出全部预设工具及新鲜度 |

### 提醒系统（6）

| 工具 | 作用 |
|---|---|
| `mh_reminder_set` | 新建提醒：到期日、`advance_days` 提前量、`repeat` 周期 |
| `mh_reminder_list` | 按状态列出，带 `days_left`，负数=逾期 |
| `mh_reminder_update` | 原地改标题 / 日期 / 周期 / 提前量 / 状态 |
| `mh_reminder_done` | 关闭并记 `done_at`；带 `repeat` 时自动排下一期 |
| `mh_reminder_delete` | 物理删除，不可恢复 |
| `mh_reminder_scan` | 到期扫描，`channel="feishu"` 可直接推飞书 |

### 媒体库（9）

| 工具 | 作用 |
|---|---|
| `mh_media_put` | 收文件进媒体库，落 `media_store/`，sha256 去重 |
| `mh_media_get` | 取元数据 + 可访问直链 |
| `mh_media_search` | 语义 / 关键词搜媒体，支持 `kind` 过滤 |
| `mh_media_list` | 按时间倒序列目录 |
| `mh_media_delete` | 删条目，`purge_file` 时连文件删 |
| `mh_media_import_dir` | 批量导入目录（默认收 PDF），发票一次性入库 |
| `mh_media_page` | PDF 某页渲染成 PNG，核对版面用 |
| `mh_media_reindex` | 给老 PDF 补抽全文 / 发票字段 |
| `mh_media_fetch` | **直接把文件字节返回给 agent**（图片→image 块，PDF→resource 块），不依赖任何外链域名 |

### 提示词库 layer=`p`（5）

| 工具 | 作用 |
|---|---|
| `mh_pr_write` | 写提示词索引卡：用途 / 类别 / 真源路径 / 实测结论 |
| `mh_pr_search` | 只在提示词库里搜，`kind="img_char_sfw"` 等直达类别 |
| `mh_pr_best` | 取某类别当前最佳配方，pinned / 高置信优先 |
| `mh_pr_get` | 按 id 取单张索引卡 |
| `mh_pr_random` | 从本地 wildcards 随机抽一条完整可用提示词 |

### 领域隔离池 layer=`w`（3）

| 工具 | 作用 |
|---|---|
| `mh_w_write` | 写领域专有资料：technical / acceptance / material / drawing |
| `mh_w_search` | 只搜领域池，绝不混入通用记忆与提示词 |
| `mh_w_list` | 按二级分类翻目录 |

### 技能索引与治理（5）

| 工具 | 作用 |
|---|---|
| `mh_register_skill` | 登记 SKILL.md：名片层 + ≤1200 字摘要 + 正文绝对路径 |
| `mh_skill` | 领「写入规矩票」，含闸门说明与坑表 |
| `mh_dupcheck` | 全库两两查重体检，输出条目对与相似度分档 |
| `mh_deprecate` | 下线 / 软删（合并到保留条）或硬删 |
| `mh_service` | 服务台账按名查询（若已导入 agent-matrix） |

### 调用顺序

| 场景 | 用哪个 |
|---|---|
| 标准问题（例如「本机服务与端口」「项目索引」这类高频问答） | `mh_tool` |
| 要原始片段、查历史细节 | `mh_search` |
| 要综合口吻、像问本人 | `mh_ask` |
| 生图取词 | `mh_pr_search` / `mh_pr_best` / `mh_pr_random` |
| 某领域专有规范 / 验收 / 物料 / 图纸 | `mh_w_search`（用 `mh_search` 搜不到） |

写入示例：

```text
mh_write(content="…结论/坑…", source="<agent名>", layer="m",
         category="lessons", tags=["…"], confidence=0.8)
```

## 提醒系统

| 环节 | 实现 | 不做的后果 |
|---|---|---|
| 存储 | `reminders` 表，支持提前量、周期、完成后自动排下一期 | 记了没地方放 |
| 注入 | `hooks/reminder_inject.py` 挂 `UserPromptSubmit`，到期提醒直接进模型上下文 | 到日子没人提 |
| 推送 | `mh_reminder_scan(channel="feishu")` 以 bot 身份推飞书私聊 | 不开对话就收不到 |
| 去重 | `reminder_notices` 的 `UNIQUE(提醒, 通道, 日期)` | 同一条一天响十遍 |

跨机客户端：`GET /api/reminder/scan?channel=chat:<name>&agent=<name>`。
提醒与记忆**分池**：不进语义检索、不参与查重，改提醒不需要「写入票」。

## 媒体库

| 项 | 说明 |
|---|---|
| 落盘 | 文件本体进 `media_store/`，按 sha256 前两位分目录 |
| 元数据 | 进 `media_assets`，含 kind / 尺寸 / 时长 / tags / 向量 |
| 文档全文 | PDF 自动抽正文进 `text_content`（pymupdf，失败回落 pypdf），建 pg_trgm 模糊索引 |
| 发票解析 | PDF 是发票时自动抽 发票号码 / 开票日期 / 价税合计 / 不含税 / 税额 / 销售方 / 购买方，标题和标签自动补齐 |
| 按页预览 | PDF 任意页可渲染成 PNG（默认 150 dpi，缓存复用） |
| 去重 | sha256 唯一约束，同一文件重复入库不存两份 |
| 检索 | 复用本机 BGE 向量，与记忆同源，中文描述可直接搜 |
| 端口 | 与 MCP 同端口 3466，视频支持 Range 拖进度 |
| 跨部署 | 链接只是「本机部署」的便利；别的 agent 要文件请用 `mh_media_fetch` 取字节，自己存盘/发对话/截图 |

**数据库不隔离**：媒体元数据就在 openmem 自己的库里（库名默认 `openmem`，public schema，表 `media_assets`），
和 `memory_entries` 同库不同表，但一样走 `mh_search` 之外的独立媒体检索。文件本体在 `media_store/`，
已进 `.gitignore`，**不进 git、不随 clone 走**——换机器要自己拷 `media_store/`。

**为什么推荐 `mh_media_fetch`**：直链里含部署方的域名/IP，别人用你这套代码时域名不同，链接就废了。
`mh_media_fetch` 把 base64 塞进 MCP 响应，任何接得上的 agent 都能拿到同一个文件，自行保存并发送。

| 路由 | 作用 |
|---|---|
| `GET /media/<id>` | 原文件直出 |
| `GET /media/<id>/meta` | 元数据 JSON |
| `GET /media/<id>/page/<n>` | PDF 第 n 页渲染成 PNG（`?dpi=`） |
| `GET /media/<id>/text` | PDF 抽出的全文（`?raw=1` 返回纯文本） |
| `GET /media/?kind=image&limit=` | 目录列表 |
| `GET /media/search?q=&kind=` | 语义检索 |
| `POST /media/upload` | 上传（`?title=&caption=&tags=&source=&owner=`） |
| `DELETE /media/<id>?purge=1` | 删条目，可连文件删 |

发票批量入库：`mh_media_import_dir(dir="C:\\发票目录")`，或
`python mem_core.py media_import_dir --dir <目录> --recursive`。重复文件按 sha256 自动跳过；
老数据补抽正文用 `mh_media_reindex`。

> 图片 / 视频**不要塞进 `mh_write` 正文**，正文只存路径，媒体走媒体库。

## 提示词库与领域隔离池

| layer | 存什么 | 隔离规则 |
|---|---|---|
| `p` 提示词库 | 索引卡：用途 + 类别 + 真源路径 + 实测评分 / seed，正文在 git | `mh_search` 搜不到，必须 `mh_pr_*`；反之也不污染经验检索，避免两份真源漂移 |
| `w` 领域隔离池 | 某业务/项目的技术规范、验收口径、物料规格、图纸资料 | `mh_w_search` 只搜本池，并关闭技能别名直通，防 `layer='k'` 名片被硬插进工作结果 |

## 技能索引

| 项 | 规则 |
|---|---|
| 存什么 | 名片（技能名 + 何时用 ≤300 字）+ ≤1200 字摘要 + 真源绝对路径 |
| 不存什么 | `SKILL.md` 全文，正文永远只在文件里 |
| 判据 | 这内容改了会不会出现「库里旧、文件新」两个版本？会 → 只登记路径 |
| 总表 | `mh_tool("技能库总表")` 每次现读文件拼表，永远最新，无需刷新 |
| 查重 | `uskill_idx` / `uskill_doc` 跳过语义判重，真重复由 `content_hash` 挡 |

## Web 控制台

默认 `http://127.0.0.1:3467`，**无鉴权**，勿对公网裸奔。

| 场景 | 做法 |
|---|---|
| 想上 TLS | 设 `OPENMEM_WEB_TLS_CERT` / `OPENMEM_WEB_TLS_KEY` 指向 PEM，有证书即走 https |
| 没配证书 | 自动回落 http，不用改代码 |

| 页签 | 能力 |
|---|---|
| 问问中枢 | 流式问答、引用卡片、历史 |
| 检索 | 语义检索 + 高亮，可编辑 / 删除 |
| 浏览 | 分页 + 分类 / 来源过滤 |
| 提醒事项 | 增删改、标记完成、逾期徽标 |
| 预设工具 | 查看 / 刷新缓存答案 |
| 入职包 | 导出新 agent 需要的钉住事实与工具清单 |
| 设置 | 提示词 / 模型 / key，写入 `app_config` 即时生效 |

| 方法 | 主要 API |
|---|---|
| GET | `/api/stats` `/api/health` `/api/search` `/api/browse` `/api/entry` `/api/tools` `/api/history` `/api/refs` `/api/onboarding` `/api/reminders` `/api/reminder/scan` `/api/config` `/api/models` `/api/agent/status` |
| POST | `/api/ask_stream` `/api/entry/edit` `/api/tool/refresh` `/api/tool/create` `/api/reminder/create` `/api/reminder/update` `/api/reminder/done` `/api/config` `/api/config/reset` `/api/absorb` |
| POST（治理） | `/api/govern/scan` `/api/govern/job` `/api/govern/verify` `/api/govern/execute` |

## 写入闸门

写入前有三道闸门，防记忆库被同质内容灌满。

| 闸门 | 判定 | 行为 |
|---|---|---|
| ① 规矩票 | 该 agent 没领过 `mh_skill` 票 | 首次写入被拦，带票重交即放行 |
| ② 就近检索 | `gate_state.searched_at` 无记录 | 没查过记忆不许动手写 |
| ③ 查重三档 | 相似度 ≥0.88 / ≥0.80 / ≥0.75 | 硬拦只许 `mh_update` 合并 / 当场比对原文 / 放行但点名提示 |

| 例外 | 规则 |
|---|---|
| 防死锁安全阀 | 同一版内容被拦过一次后再交一次即放行，防真该写却被卡死 |
| 台账族豁免 | `source=agent-matrix` 的 services / capabilities 只按首行标题判同，避免同模板不同实体被 0.98 误杀 |

## Agent 侧钩子（`hooks/`）

这些是给 agent 用的，不是服务本体必需，按需挑着装。

| 脚本 | 挂点 | 作用 |
|---|---|---|
| `memory_gate.py` | PreToolUse | 本轮没查过 openmem，动手类工具一律 deny |
| `skill_gate_hook.py` | UserPromptSubmit | 每轮注入技能检索总纲 |
| `reminder_inject.py` | UserPromptSubmit | 到期提醒注入上下文 |
| `goal_gate.py` | PreToolUse | 没落合格目标不许动手 |
| `ops_gate.py` | PreToolUse（Bash） | 文本级硬拦已知错误操作 |
| `long_task_guard.py` | PreToolUse | 长任务必须后台执行 |
| `file_hygiene_guard.py` | PreToolUse | 写文件前先过卫生检查 |
| `ledger_gate.py` / `ledger_ack.py` | PreToolUse | 片子比错误台账新就不许交付 |
| `deliver_check.py` | PreToolUse | 交付图片前必须亲眼看一遍 |
| `verbosity_guard.py` | Stop | 回复超长退回重写 |
| `prompt_guard.py` | PreToolUse | 生图提示词必须锁构图 |
| `canvas_asset_guard.py` | PreToolUse | 测试素材必须来自画布资产 |
| `asr_gate.py` | PreToolUse | 禁云端 ASR，只走本地 |

## CLI（不经 MCP）

| 命令 | 作用 |
|---|---|
| `python mem_core.py write --content "..." --source me --layer m --category lessons` | 写一条 |
| `python mem_core.py search --query "..." --top_k 5` | 检索 |
| `python mem_core.py ask --query "..." --agent mybot` | 咨询 |
| `python mem_core.py status` | 看状态 |

## 辅助脚本

| 文件 | 用途 |
|---|---|
| `import_sources.py` | 从本地 markdown 目录批量导入（路径按环境改） |
| `import_agentmatrix.py` | 服务总表目录指纹同步导入 |
| `mcp_call.py` | 命令行调用 MCP 工具 |
| `audit_*.py` | 一次性审计 / 聚类辅助 |

## 配置与环境变量

| 层级 | 优先级 |
|---|---|
| 数据库 `app_config` | 最高（模型、key、persona 等） |
| 环境变量 / `.env` | 次之 |
| 代码默认值 | 兜底 |

| 变量 | 默认 | 说明 |
|---|---|---|
| `OPENMEM_MEDIA_DIR` | `./media_store` | 媒体文件落盘目录 |
| `OPENMEM_MEDIA_BASE_URL` | 空 | 媒体直链基址；空则用请求 Host 拼，部署方无需配 |
| `OPENMEM_MEDIA_MAX_BYTES` | 2 GB | 单个媒体文件上限 |
| `OPENMEM_PDF_TEXT_MAX` | 2000000 | 单个 PDF 入库正文最多存多少字 |
| `OPENMEM_PDF_DPI` | 150 | PDF 按页渲染默认 DPI |

## 安全

| 项 | 说明 |
|---|---|
| 密钥 | 只放 `.env` 或服务环境变量，不写进源码、不提交 git |
| `cred_guard` | 写入时的尽力打码，不能替代密钥治理 |
| Web / MCP | 默认无鉴权，本机或反向代理 + 认证后再暴露 |
| 媒体直链 | 同样无鉴权，拿到 `/media/<id>` 的 id 即可下载 |

## License

按你的仓库选择（例如 MIT）。
