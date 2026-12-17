# openmem 接入总交代（mh_skill）

> 接上 openmem 必读。只给条文、秒回、没有第二份手册。设计取舍与理由全文见条目 `9503b404`。
> 省 token 可带 `topic=` 只取一节（读 / 写 / 技能 / 代码 / 坑表），坑表恒附、铁律随写类节附上（读节不带）；不带 = 全文。

> 🔴 **通用前置闸门（对所有连上 openmem 的 agent 生效）**：接到任务、动手前，先 `mh_search(category="uskill_idx", top_k=3)` 查技能库；命中现成技能照着做，没命中再自己干。

## 读
- **入口**：MCP `http://127.0.0.1:3466/mcp`（前缀 `mh_`）；人看的控制台 `http://127.0.0.1:3467`。
- 🔴 地址统一写 **`127.0.0.1`**，别写 `localhost` —— 服务只监听 IPv4，部分客户端不回退，别赌。
- **查询梯队**：`mh_tools_list` → `mh_tool(name)`（标准问题秒回，别现搜别猜）→ `mh_service` / `mh_search(query, top_k)` → 最后才 `mh_ask`。动手前先 `mh_status` 拿 capabilities。
- 🔴 **开场看提醒**：每个对话开场调一次 `mh_tool(name="到期提醒")`（代码实时扫 `reminders` 表，只给 `status=active` 且已进入提醒窗口 `due_date - advance_days <= 今天`）。有到期项就直接告诉老大，别等他问。关闭用 `mh_reminder_done(id=…)`；新提醒 `mh_reminder_set(title, due_date, created_by, advance_days)` —— 提醒是结构化待办，**不用领票**（票只管记忆写入）。
  - **挂在钩子里的自动版**：桌面端 `UserPromptSubmit` 已挂 `openmem/hooks/reminder_inject.py`，你自己不用再查——只要库里有到期项，老大一说话它就把提醒塞进你的上下文（一天一条会话只弹一次，去重键 `chat:<会话id>`）。看到那段注入，照它要求在回复末尾提一句即可。
  - **没有钩子的客户端**（飞书 bot / CLI）：调 `mh_reminder_scan(channel="mcp:<你的名>")` 主动扫，当日去重同样在库里。
  - **飞书推送**：openmem 服务内部每 30 分钟扫一次 `--channel feishu`，当日有新的到期项就以 WorkBuddy bot 身份推老大私聊（一天最多一条）。不用额外做定时任务。
  - 🔔 **主动提议（2026-11-16 老大定）**：聊到**有明确日期/期限**的事（「下周三前交」「11 月底截止」），老大没叫你记也要问一句「要不要我记个提醒？」—— 他答「要」才 `mh_reminder_set(...)`，答「不用」就别追；模糊期限（「过阵子」）不提议；一次只提一条、一句话说完；要提前准备的（疫苗/体检/证件）给 `advance_days`（一般 7，远的 30）。
- `mh_search` 语义检索；`mh_get(id)` 按条目取全文，别全库搜全文。
- 🔴 联网 / 调外部 API 前先搜 openmem —— 老大记忆优先，别重复造轮子、重复踩坑。

## 写
1. **先搜** `mh_search(关键词, requester="<你的名>")`，换 1~2 个近义词再搜一遍。
2. **有则 `mh_update(id, …)`** 保留 id（引用链不断），不新增。
3. **无则 `mh_write`**（source 必填 = 记账键，见下）。
4. **同主题只维护一条活条目**，版本/状态变了就 update，禁止一版一条流水账。

写错怎么收：**能改** → `mh_update`；**确认两条是同一件事**、增量已并入保留条 → `mh_deprecate(id=下线条, supersede=保留条)` 落 `superseded_by`（🔴 只在正文写「本条取代 X」机器读不到，必须落字段；`restore=true` 可反悔）；**老大点名的误写/垃圾要无痕清除** → `mh_deprecate(id, hard=true)` 物理 DELETE，不可逆。

### 三道闸门（当场判，无豁免）
| 关 | 拦什么 | 怎么过 |
|---|---|---|
| ① 规矩关 | 手上没票（没领过，或那张已用掉） | `mh_skill(agent="<你的名>")` 领票。**票管一条，写成功即作废** |
| ② 查重关 | 你自己 30min 内没搜过库 | `mh_search(…, requester="<你的名>")` 后再写 |
| ③ 重复关 | 与库内条目相似度过高 | ≥0.88 拒 → `mh_update` 合并；≥0.855 拦一次贴老条目原文，读完仍判不同原样再交即放；≥0.84 放行但要你自判 |

🔴 分数不是结论：0.98 可能是同模板不同实体，0.82 可能是同一件事两份 —— 判同判异只能 `mh_get` 读原文。台账族（`source=agent-matrix` 的 services/capabilities）只认「首行同名」，手写条目不豁免。③ 有防死锁阀：同内容被拦过一次、再交即放。

### 🔴 领票按 `source` 记账，不是按 agent（踩过）
写普通记忆 → `mh_skill(agent="workbuddy")`（报你自己的名）；写技能条目 → `mh_skill(agent="<技能名>")`，如 `mh_skill(agent="h3-prompt-writing")`。报错名 = 票买了报不了销，第①关永远拦。规矩/查重均按各自 agent 记账，别人领过搜过不代表你可以跳过。

## 技能
- MCP：`mh_register_skill(file=["<SKILL.md 绝对路径>"], agent="<你的名>")`；命令行 `py -3 mem_core.py register_skill --file <SKILL.md>`（同名重复自动跳过，幂等）。🔴 用 `py -3`：本机 PATH 首位的 `python` 是 WorkBuddy 自带的 3.13，没装 psycopg2。
- 🔴 手写 `category=uskill_idx|uskill_doc` 的 `mh_write` **直接拒收**（`gate: skill_layer`，不看票）；改已有条目走 `mh_update`，新增走 `mh_register_skill`。同名重注册会自动清同 slug 旧摘要/旧名片（防「库里旧、文件新」）。
- 架构：名片 `uskill_idx`（技能名 / 何时用 / **正文真源绝对路径**）+ 详情 `uskill_doc`（≤1200 字摘要），**正文永远只在文件里**，openmem 只做索引 + 路径。判据一句话：「这内容改了之后，会不会出现库里旧 / 文件新两个版本？」会 → 不入库，只写路径。
- 设计取舍与理由全文：`mh_get("9503b404")`。

## 领域隔离池（layer='w'）

某个业务 / 项目领域的**专有资料**专用池（行业规范、工艺口径、验收标准、物料规格、图纸索引）。**与通用记忆(k/m)、提示词库(p) 彻底分池。**

- 写：`mh_w_write(content, source, category=…)` —— 免闸门（不用领票、不做语义查重），只保留内容精确去重
- 搜：`mh_w_search(query, category=…)`
- 目录：`mh_w_list(category=…)`
- 🔴 **碰该领域专有问题先 `mh_w_search`，不要用 `mh_search`** —— 默认池按设计就搜不到这一层
- 🔴 **领域专有内容不要写进 `mh_write`** —— 会污染通用知识池；已有条目要改归属用 `mh_update(id=…, layer='w')`

二级分类：`technical` 技术规范 / `acceptance` 验收标准 / `material` 物料规格 / `drawing` 图纸资料。加分类要同时改 `mem_core.py` 的 `WORK_CATS`、`server.js` 的工具描述与本节。

## 代码
```
[文件] C:\D\opt\agents-to-feishu\src\config\render.ts:530
[符号] syncModelToCli(botId, model) : void
[作用] 一键切模型时把 model 写进该 bot 的 CLI 配置
[坑]   必须无条件调用，早期加了 if 判断 → dsh/deeptutor 不生效
```
🔴 `[文件]` / `[符号]` 必须原样照抄 —— 它们是检索钥匙，翻译成大白话就永远搜不到。一条卡片一件事，代码永远现读。

## 坑表
| 坑 | 对策 |
|---|---|
| `mh_search` 传 `limit` | **不报错但静默失效**，一律用 `top_k` |
| 条目写超 ~512 token | BGE 只算前 512，后半截永远搜不到 —— 长文只存路径 |
| 改了条目没刷成品答案 | = 白改（`mh_tool` 另一套缓存），要 `force_refresh` |
| 符号类查询写大白话 | 符号原样进 query（`syncModelToCli` / `18800`） |
| `curl GET /mcp` 探活 | 挂死 3 分钟 —— 用 `sc query openmem` |
| Git Bash 的 curl 发中文 | GBK 乱码 —— 测中文用 Python requests |
| MCP 响应乱码 | 显式 `r.content.decode('utf-8')`，别用 `r.text` |
| 直连 PG 查 uuid 列表 | 写 `::uuid[]` 转型，否则 `uuid = text` 不存在 |
| 报条数报全量 | 只报有效数（`superseded_by is null`） |

## 保密柜与 4 邮箱收件
- **保密柜（`mh_vault_*`）**：高敏私密条目（各系统/网站账号密码 `account_*`、谷歌备用验证码等）存在独立加密表 `vault_secrets`（`scrypt + AES-256-GCM`），不进 `mh_search`。查任何账号密码或备用码时，先 `mh_vault_list` 找对应 `key`，直接调 `mh_vault_get(key)` 生成「网页输密解锁 + 阅后即焚」一次性链接给老大（无需在聊天框里索要密码，聊天记录零留痕）；存入/更新用 `mh_vault_set(key, secret, passphrase, note)`。
- **4 邮箱收发删（`mh_mail_*`）**：支持 `oadank`（`oadank@gmail.com`）、`cmychzi`（`cmychzi@gmail.com`）、`ochdank`（`ochdank@gmail.com`）、`qq`（`oadank@qq.com`）。查状态 `mh_mail_status`、列收件箱 `mh_mail_list(account)`、搜信 `mh_mail_search(account, query)`、读正文 `mh_mail_read(account, uid)`、发信 `mh_mail_send(account, to, subject, body)`、删信 `mh_mail_delete(account, uid)`。⚠️ **发信与删信前，除老大明确点名指定外，必须先向老大确认目标后再执行**。
- **书签收藏（`mh_bookmark_*`）**：常用网盘/文档/方案链接存在独立 `bookmarks` 表（免闸门）。收藏用 `mh_bookmark_add(title, url, aliases, tags, note)`；找链接先调 `mh_bookmark_search(query)`（支持标题、别名、标签与 BGE 语义混合秒搜）；列目录 `mh_bookmark_list`、删条目 `mh_bookmark_delete`。

## 铁律
- 🔴 **凭据不进 openmem**（唯一例外 = `~/.workbuddy/MEMORY.md` 凭据段，老大授权）。
- 🔴 **正文不进 openmem**：技能正文、代码、文档全文一律只存路径（判据见「技能」节）。
- 🔴 写 embedding 必须同步 `embedding_v vector(512)`，否则检索不到。
