#!/usr/bin/env node
/**
 * openmem 记忆中枢 MCP Server
 * 老大的统一记忆：一个库（PostgreSQL openmem），一处写，全体读
 *
 * 用法:
 *   node server.js                 # stdio 模式
 *   node server.js --http 3466     # HTTP 模式（nssm 服务用）
 *
 * 工具:
 *   mh_write   写入记忆/知识（强制 source）
 *   mh_update  按 id 原地更新一条记忆（保留 id，重算向量）
 *   mh_search  混合检索（向量+关键词过滤+时间，pinned 加权）
 *   mh_service 查 nssm 服务台账（按服务名精确匹配）
 *   mh_get     按 id 取单条
 *   mh_ask     AI 对 AI 咨询：像问老大本人一样，给完整准确答案（litellm GwV4F）
 *   mh_tool    预生成答案工具：标准化提示词，直接拿最新备好的答案（秒回）
 *   mh_skill   写入规矩（写入闸门第 1 关的准入入口；默认全文，topic= 按节分发，坑表恒附、铁律随写类节附）
 *   mh_tools_list / mh_status
 *   mh_reminder_set / mh_reminder_list / mh_reminder_done  跨 agent 提醒（reminders 表）
 *   mh_w_write / mh_w_search / mh_w_list  领域隔离池（layer='w'，与 k/m/p 分池）
 */

import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import { z } from 'zod';
import { appendFileSync } from 'fs';
import { spawn } from 'child_process';
import { createServer } from 'http';
import { randomUUID } from 'crypto';
import { existsSync, readFileSync, readdirSync, mkdirSync, writeFileSync, unlinkSync, statSync, createReadStream } from 'fs';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));

// 本地 .env（gitignore）：OPENMEM_PYTHON 等
try {
  const envPath = join(__dirname, '.env');
  if (existsSync(envPath)) {
    for (const line of readFileSync(envPath, 'utf8').split(/\r?\n/)) {
      const t = line.trim();
      if (!t || t.startsWith('#') || !t.includes('=')) continue;
      const i = t.indexOf('=');
      const k = t.slice(0, i).trim();
      const v = t.slice(i + 1).trim().replace(/^["']|["']$/g, '');
      if (k && !(k in process.env)) process.env[k] = v;
    }
  }
} catch { /* ignore */ }

const args = process.argv.slice(2);
const httpPortIdx = args.indexOf('--http');
const HTTP_PORT = httpPortIdx >= 0 ? parseInt(args[httpPortIdx + 1], 10) : null;

const PYTHON = process.env.OPENMEM_PYTHON || 'python';
const CORE = join(__dirname, 'mem_core.py');
if (!existsSync(CORE)) { console.error(`[openmem] 内核缺失: ${CORE}`); process.exit(1); }

// 读请求体：必须按 Buffer 收集后一次性 UTF-8 解码。
// 逐块 body += chunk 会把跨块的多字节字符拆成 U+FFFD（长中文写入静默变乱码）。
const BODY_MAX_BYTES = 48 * 1024 * 1024;
async function readBodyText(req) {
  const chunks = [];
  let total = 0;
  for await (const chunk of req) {
    const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    total += buf.length;
    if (total > BODY_MAX_BYTES) throw new Error('请求体过大');
    chunks.push(buf);
  }
  return Buffer.concat(chunks).toString('utf8');
}

const MAIL_SCRIPT = join(__dirname, '..', 'scripts', 'mail_check.py');
const MAIL_IDLE_SCRIPT = join(__dirname, '..', 'scripts', 'mail_idle_watcher.py');

function runPy(scriptPath, subArgs, timeout = 120000) {
  return new Promise((resolve, reject) => {
    const proc = spawn(PYTHON, [scriptPath, ...subArgs], {
      cwd: __dirname,
      timeout,
      windowsHide: true,
      env: { ...process.env, PYTHONUTF8: '1' }
    });
    // 必须 setEncoding('utf8') 后拼：直接 += Buffer 会按块各自解码，
    // 多字节 UTF-8 跨块时被截成 U+FFFD，长中文结果静默损坏。
    let stdout = '', stderr = '';
    const MAX_OUT = 2 * 1024 * 1024;
    proc.stdout.setEncoding('utf8');
    proc.stderr.setEncoding('utf8');
    proc.stdout.on('data', d => { if (stdout.length < MAX_OUT) stdout += d; });
    proc.stderr.on('data', d => { if (stderr.length < 65536) stderr += d; });
    proc.on('close', code => {
      if (code === 0) resolve(stdout);
      else reject(new Error(stdout.trim() || stderr.trim() || `script exit ${code}`));
    });
    proc.on('error', reject);
  });
}

function runCore(subArgs, timeout = 120000) {
  return runPy(CORE, subArgs, timeout);
}

function runMail(subArgs, timeout = 45000) {
  return runPy(MAIL_SCRIPT, subArgs, timeout);
}

function parseCore(raw) {
  try { return JSON.parse(raw); }
  catch { throw new Error(`内核输出异常: ${raw.slice(0, 300)}`); }
}

const T = (text, isError = false) => ({ content: [{ type: 'text', text }], ...(isError ? { isError } : {}) });
const J = (obj) => T(JSON.stringify(obj, null, 2));

// 媒体直链基址（2026-12-06）：以前写死成某个 tailnet IP，别人部署本项目后链接必然错。
// 优先级：OPENMEM_MEDIA_BASE_URL（部署方自配）→ 最近一次请求的 Host 头 → 本机回环。
// 跨部署把文件交给 agent 请优先用 mh_media_fetch（直接回字节），链接只作辅助。
const MEDIA_BASE = String(process.env.OPENMEM_MEDIA_BASE_URL || '').replace(/\/+$/, '');
let lastRequestHost = '';
function mediaUrl(p) {
  if (!p) return p;
  if (MEDIA_BASE) return MEDIA_BASE + p;
  if (lastRequestHost) return `http://${lastRequestHost}${p}`;
  return `http://127.0.0.1:${HTTP_PORT || 3466}${p}`;
}

// wildcards 词库缓存（2026-10-01）：文件加载一次常驻内存，bot 随机抽取秒回。
// 词库本体在 _local/wildcards/*.txt，与经验记忆/提示词库(layer=p)三方隔离，不进任何检索。
const WC_CACHE = new Map();

function createOpenmemServer() {
  const s = new McpServer({ name: 'openmem', version: '0.1.0' });

  s.tool('mh_write', '写入一条记忆/知识到老大的统一记忆中枢（openmem）。source 必填=写入方 agent 名。layer: k=知识 m=记忆。category: rules/facts/projects/lessons/knowledge/archive/verification/services/capabilities/misc（或项目名如 dsh / agents-to-feishu）。重要结论不写入=任务不算完成。',
    {
      content: z.string().min(1).max(20000).describe('记忆内容正文'),
      source: z.string().min(1).max(100).describe('写入方 agent 名，如 codex / dsh / WorkBuddy'),
      layer: z.enum(['k', 'm']).default('k').describe('k=知识 m=记忆'),
      category: z.string().max(100).default('misc').describe('rules/facts/projects/lessons/knowledge/archive/verification/services/capabilities/misc，或项目名如 dsh / agents-to-feishu。🔴 技能入库别用本工具手写 uskill_idx/uskill_doc，走 mh_register_skill（正文只在文件里，库只存路径）'),
      tags: z.array(z.string()).default([]).describe('标签列表'),
      confidence: z.number().min(0).max(1).default(0.5),
      pinned: z.boolean().default(false).describe('关键事实钉住，免疫自动归档')
    },
    async (p) => {
      try {
        if (/^agentmemory-insights$/i.test(p.source || ''))
          return T('拒绝写入：agentmemory 总结管线的自动产出（insights 抽象方法论）不收进 openmem——会污染检索，老大已定性。有具体上下文的 lessons 可以用真实 agent 名写。', true);
        const a = ['write', '--content', p.content, '--source', p.source,
          '--layer', p.layer, '--category', p.category,
          '--tags', (p.tags || []).join(','), '--confidence', String(p.confidence)];
        if (p.pinned) a.push('--pinned');
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`写入失败: ${e.message}`, true); }
    });

  s.tool('mh_update', '按 id **原地更新**一条记忆（改错字、补内容、转 pinned、换 category 都用这个）。只改传了的字段，未传的保持不动；改了 content 会自动重算向量与 hash。**保留 id**，不打断 superseded_by / 冲突记录引用链——优于"删了重写"。改内容前建议先 mh_get 看一眼原文。',
    {
      id: z.string().regex(/^[0-9a-fA-F][0-9a-fA-F-]{4,34}[0-9a-fA-F]$/).describe('条目 id：完整 36 位 uuid，或 ≥6 位十六进制短 id（唯一前缀服务端自动解析）'),
      content: z.string().min(1).max(20000).optional().describe('新内容（给了就整条替换并重算向量）'),
      layer: z.enum(['k', 'm', 'w']).optional().describe("换层：k/m=记忆，w=领域隔离池（迁移存量用）。改成 w 前请确认内容确属某业务领域的专有资料"),
      source: z.string().max(100).optional(),
      tags: z.array(z.string()).optional().describe('给了就整组替换，不给则不动'),
      confidence: z.number().min(0).max(1).optional(),
      pinned: z.boolean().optional().describe('true/false；不给则不动')
    },
    async (p) => {
      try {
        const a = ['update', '--id', p.id];
        if (p.content) a.push('--content', p.content);
        for (const k of ['layer', 'category', 'source']) if (p[k]) a.push(`--${k}`, p[k]);
        if (Array.isArray(p.tags)) a.push('--tags', p.tags.join(','));
        if (typeof p.confidence === 'number') a.push('--confidence', String(p.confidence));
        if (typeof p.pinned === 'boolean') a.push('--pinned', String(p.pinned));
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`更新失败: ${e.message}`, true); }
    });

  s.tool('mh_search', '检索老大的统一记忆，返回**原始条目**（适合查历史细节、具体事件、某个坑的完整经过）。混合检索：向量语义 + 元数据过滤(layer/category/source/tags/时间)。⚠️ 但「老大是什么人 / 什么偏好 / 本机环境 / 服务与端口 / 某项目怎么改」这类**标准问题请先试 mh_tools_list → mh_tool**（成品答案，秒回、后台已保鲜），不要直接搜、更不要猜。注意：nssm 服务台账（agent-matrix/services）默认不返回，要查某服务的启动参数/端口用 source="agent-matrix" 显式指定。🔴 硬规矩：访问 GitHub 或任何需凭据/代理的外部 API 前，必须先在此搜访问方法（如 query="GitHub 凭据"）再动手；报限流/403 先怀疑没走通道，禁止空手重试。⚠️ 提示词库（layer=p）已与本记忆池分池，本工具**搜不到提示词**：找配方/**生图取词**都用 mh_pr_search / mh_pr_best / mh_pr_random（人像场景传 kind="img_char_sfw"），写入用 mh_pr_write —— 严禁把提示词用 mh_write 写回记忆池（会污染经验检索）。🔴 通用前置闸门（对所有接入 openmem 的 agent 生效，不靠单个人设）：接到任务、动手前，先以 category="uskill_idx" 调本工具查技能库（top_k=3），命中现成技能就照着做、别重造；对所有 agent（workbuddy/claude/codex/dsh/mimo/codebuddy…）通用。',
    {
      query: z.string().min(1).max(2000).describe('查询问题或关键词'),
      layer: z.enum(['k', 'm']).optional(),
      category: z.string().optional(),
      source: z.string().optional(),
      tags: z.array(z.string()).default([]),
      since: z.string().optional().describe('ISO 日期，如 2026-09-01'),
      top_k: z.number().min(1).max(50).default(10),
      include_archived: z.boolean().default(false).describe('含已归档旧版本'),
      max_chars: z.number().min(0).max(20000).default(400).describe('每条正文最多返回多少字，默认 400（省上下文）；0 = 不截断，要全文优先用 mh_get(id)'),
      requester: z.string().max(100).optional().describe('你自己的 agent 名（留痕治理用，可不填）')
    },
    async (p) => {
      try {
        const alog = (s) => { try { appendFileSync('C:/D/opt/openmem/access.log', `[${new Date().toISOString()}] ${s}\n`); } catch (_) {} };
        alog(`SEARCH requester=${p.requester || 'mcp-client'} category=${p.category || '-'} query=${JSON.stringify(p.query).slice(0, 200)}`);
        const a = ['search', '--query', p.query, '--top_k', String(p.top_k),
          '--tags', (p.tags || []).join(','), '--requester', String(p.requester || 'mcp-client')];
        for (const k of ['layer', 'category', 'source', 'since']) if (p[k]) a.push(`--${k}`, p[k]);
        if (p.include_archived) a.push('--include_archived');
        const res = parseCore(await runCore(a));
        // 🔴 2026-11-16 老大令「压 token 落实到代码」：每条正文默认截断 400 字。
        // 以前返回全文，一轮三条约 3–5KB，光记忆查询就吃掉大半上下文。
        // 要全文：传 max_chars=0，或用 mh_get(id) 单条取。
        {
          const mc = Number(p.max_chars === undefined ? 400 : p.max_chars) || 0;
          const rows = (res && (res.results || res.entries)) || [];
          if (mc > 0) {
            for (const r0 of rows) {
              const c = String((r0 && r0.content) || '');
              if (c.length > mc) {
                r0.content = c.slice(0, mc) + `…（已截 ${c.length} 字 → 前 ${mc} 字，全文用 mh_get(id=${r0.id})）`;
                r0.truncated = true;
              }
            }
          }
        }
        try {
          const r = (res && res.results) || (res && res.entries) || [];
          const top = r[0];
          if (top) alog(`  -> top1 id=${top.id} score=${top.score} content=${(String(top.content || '')).replace(/\n/g, ' ').slice(0, 90)}`);
          else alog('  -> no hit');
        } catch (_) {}
        return J(res);
      } catch (e) { return T(`检索失败: ${e.message}`, true); }
    });

  s.tool('mh_service', '查本机 nssm 服务台账：按服务名返回该服务的启动参数/端口/路径等配置明细（不走语义检索，按名精确匹配）。不知道确切名字就先不传 name，会列出全部服务名。',
    { name: z.string().optional().describe('服务名关键词，如 dsh / claude / visionqa；留空列出全部服务名') },
    async (p) => {
      try {
        const a = ['service'];
        if (p.name) a.push('--name', p.name);
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`查服务台账失败: ${e.message}`, true); }
    });

  s.tool('mh_reminder_set', '【提醒·新建】把一条「到日子要做的事」记进 openmem 的 reminders 表（与记忆池分池，不参与检索/查重）。之后任何接入 openmem 的 agent（reasonix/claude/codex/workbuddy/dsh…）开场调 mh_tool("到期提醒") 就能看到它，老大确认后 mh_reminder_done(id) 关闭。🔴 提醒是结构化待办，改它不用领 mh_skill 票（票是防记忆重复条目，与待办无关）。',
    {
      title: z.string().min(1).max(300).describe('提醒内容一句话，必填'),
      due_date: z.string().min(8).max(32).describe('到期日，ISO 日期 YYYY-MM-DD（必填）'),
      detail: z.string().max(4000).optional().describe('补充说明（可选）'),
      repeat: z.enum(['once', 'weekly', 'monthly', 'yearly']).optional().describe('重复方式，可空=一次性；done 时带 repeat 会自动排下一期'),
      advance_days: z.number().int().min(0).max(365).default(0).describe('提前多少天开始提醒（0=到期当天；疫苗这种想提前一周就传 7）'),
      created_by: z.string().max(100).optional().describe('建这条的 agent 名（如 reasonix / workbuddy）')
    },
    async (p) => {
      try {
        const a = ['reminder_set', '--title', p.title, '--due_date', p.due_date,
          '--created_by', p.created_by || 'unknown-agent'];
        if (p.detail) a.push('--detail', p.detail);
        if (p.repeat) a.push('--repeat', p.repeat);
        if (p.advance_days) a.push('--advance_days', String(p.advance_days));
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`建提醒失败: ${e.message}`, true); }
    });

  s.tool('mh_reminder_list', '【提醒·列表】按状态查提醒（默认只看 active），带 days_left（负数=已逾期）。查「有什么待办/提醒/要办的事」用这个；只看已到期的成品答案用 mh_tool("到期提醒")。',
    {
      status: z.enum(['active', 'done', 'cancelled', 'all']).default('active').describe('默认 active；all=全部'),
      due_before: z.string().max(32).optional().describe('只列该日期（YYYY-MM-DD）及之前到期的')
    },
    async (p) => {
      try {
        const a = ['reminder_list', '--status', p.status || 'active'];
        if (p.due_before) a.push('--due_before', p.due_before);
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`查提醒失败: ${e.message}`, true); }
    });

  s.tool('mh_reminder_done', '【提醒·关闭】老大确认做完了 → status 改 done 并记 done_at。**带 repeat（weekly/monthly/yearly）的会自动排下一期**（同标题/细节/提前量），返回体里的 next 就是新那条；不想要下期传 no_next=true。id 支持完整 uuid 或 ≥6 位前缀。',
    {
      id: z.string().min(6).max(64).describe('提醒 id：完整 uuid 或 ≥6 位十六进制前缀'),
      no_next: z.boolean().default(false).describe('true=只关闭，不按 repeat 排下一期')
    },
    async (p) => {
      try {
        const a = ['reminder_done', '--id', p.id];
        if (p.no_next) a.push('--no_next');
        return J(parseCore(await runCore(a, 60000)));
      }
      catch (e) { return T(`关闭提醒失败: ${e.message}`, true); }
    });

  s.tool('mh_reminder_update', '【提醒·修改】原地改一条提醒，只改传了的字段（title/detail/due_date/repeat/advance_days/status），未传的保持不动。status 只能 active|cancelled（要标记做完用 mh_reminder_done，它会按 repeat 自动排下一期）。id 支持完整 uuid 或 ≥6 位前缀。',
    {
      id: z.string().min(6).max(64).describe('提醒 id：完整 uuid 或 ≥6 位十六进制前缀'),
      title: z.string().max(300).optional().describe('新的提醒内容'),
      detail: z.string().max(4000).optional().describe('新的备注；传空串=清空'),
      due_date: z.string().max(32).optional().describe('新的到期日 YYYY-MM-DD'),
      repeat: z.enum(['', 'once', 'weekly', 'monthly', 'yearly']).optional().describe('重复方式；传空串=一次性'),
      advance_days: z.number().int().min(0).max(365).optional().describe('提前多少天开始提醒'),
      status: z.enum(['active', 'cancelled']).optional().describe('active=待办/cancelled=取消（可随时改回）')
    },
    async (p) => {
      try {
        const a = ['reminder_update', '--id', p.id];
        if (p.title !== undefined) a.push('--title', p.title);
        if (p.detail !== undefined) a.push('--detail', p.detail);
        if (p.due_date !== undefined) a.push('--due_date', p.due_date);
        if (p.repeat !== undefined) a.push('--repeat', p.repeat);
        if (p.advance_days !== undefined) a.push('--advance_days', String(p.advance_days));
        if (p.status !== undefined) a.push('--status', p.status);
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`修改提醒失败: ${e.message}`, true); }
    });

  s.tool('mh_reminder_delete', '🔴【提醒·删除】物理删除一条提醒，**不可恢复**（连同它的通知台账；子条的 parent_id 会被解开）。只是想不提醒了，请优先用 mh_reminder_update(status="cancelled") 或 mh_reminder_done。调用前必须跟老大确认 id。',
    {
      id: z.string().min(6).max(64).describe('提醒 id：完整 uuid 或 ≥6 位十六进制前缀')
    },
    async (p) => {
      try {
        return J(parseCore(await runCore(['reminder_delete', '--id', p.id], 60000)));
      } catch (e) { return T(`删除提醒失败: ${e.message}`, true); }
    });

  s.tool('mh_reminder_scan', '【提醒·到期扫描】没有 UserPromptSubmit 钩子的客户端（飞书 bot / CLI）用这个主动扫一次：返回「已到期或进入提前提醒窗口」的提醒，并标记今天已通知过（同一天同一通道同一条只响一次）。channel="chat" 只登记不推送（给自己塞进上下文用）；channel="feishu" 会额外以 WorkBuddy bot 身份推老大飞书私聊。钩子已自动调用，人一般不用调。返回最多 5 条（fresh 已封顶），超出的看 fresh_count 与 text 末行。',
    {
      channel: z.string().max(60).default('chat').describe('通知通道，也是当日去重键：chat / mcp:<你的名> / feishu'),
      agent: z.string().max(100).optional().describe('谁在扫（留痕）'),
      dry: z.boolean().default(false).describe('只算不写不推，自检用')
    },
    async (p) => {
      try {
        const a = ['reminder_scan', '--channel', p.channel || 'chat'];
        if (p.agent) a.push('--agent', p.agent);
        if (p.dry) a.push('--dry');
        return J(parseCore(await runCore(a, 90000)));
      } catch (e) { return T(`扫描失败: ${e.message}`, true); }
    });

  s.tool('mh_vault_set', '【保密柜·存入】使用访问密码（scrypt + AES-256-GCM）加密保存高敏私密内容（如备用验证码/恢复码）到独立 vault_secrets 表，不进普通记忆池也不参与检索。口令本身不落盘。',
    {
      key: z.string().min(1).max(120).describe('条目键名（如 google_backup_codes_cmychzi）'),
      secret: z.string().min(1).max(20000).describe('要加密保存的私密内容'),
      passphrase: z.string().min(1).max(200).describe('访问密码（每次取回必须提供相同密码）'),
      note: z.string().max(300).optional().describe('纯说明备注（非敏感信息，mh_vault_list 可见）'),
      created_by: z.string().max(100).optional().describe('写入的 agent 名')
    },
    async (p) => {
      try {
        const a = ['vault_set', '--key', p.key, '--secret', p.secret, '--passphrase', p.passphrase,
          '--created_by', p.created_by || 'unknown-agent'];
        if (p.note) a.push('--note', p.note);
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`存入保密柜失败: ${e.message}`, true); }
    });

  s.tool('mh_vault_get', '【保密柜·取回】当老大要某条账号密码或备用验证码时，直接传 key 调用本工具即可生成「网页内输密解锁 + 阅后即焚」一次性链接（无需在聊天框里让老大发密码，彻底做到聊天记录零密码留痕）。若老大主动给了 passphrase 也可一并传入。',
    {
      key: z.string().min(1).max(120).describe('条目键名（可先用 mh_vault_list 查）'),
      passphrase: z.string().max(200).optional().describe('可选：不传则生成网页输密解锁链接（推荐，聊天不留密码）')
    },
    async (p) => {
      try {
        const a = ['vault_get', '--key', p.key];
        if (p.passphrase) a.push('--passphrase', p.passphrase);
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`读取保密柜失败: ${e.message}`, true); }
    });

  s.tool('mh_vault_list', '【保密柜·目录】列出保密柜中所有条目的键名（key）和备注（note），绝不返回任何密文或明文内容。当不确定条目 key 名时先用它查。',
    {},
    async () => {
      try {
        return J(parseCore(await runCore(['vault_list'], 60000)));
      } catch (e) { return T(`列出保密柜失败: ${e.message}`, true); }
    });

  s.tool('mh_vault_delete', '【保密柜·删除】校验访问密码后物理删除指定保密柜条目。',
    {
      key: z.string().min(1).max(120).describe('条目键名'),
      passphrase: z.string().min(1).max(200).describe('访问密码')
    },
    async (p) => {
      try {
        return J(parseCore(await runCore(['vault_delete', '--key', p.key, '--passphrase', p.passphrase], 60000)));
      } catch (e) { return T(`删除保密柜条目失败: ${e.message}`, true); }
    });

  const MAIL_ACCOUNTS = z.enum(['oadank', 'cmychzi', 'ochdank', 'qq'])
    .describe('邮箱别名：oadank(oadank@gmail.com) / cmychzi(cmychzi@gmail.com) / ochdank(ochdank@gmail.com) / qq(oadank@qq.com)');

  s.tool('mh_mail_status', '【邮箱·状态】检查 4 个绑定邮箱（oadank / cmychzi / ochdank / qq）的授权码配置与 IMAP 连通性。',
    {
      passphrase: z.string().max(200).optional().describe('可选：若授权码存在 openmem 保密柜中，传入老大提供的访问密码')
    },
    async (p) => {
      try {
        const a = [];
        if (p.passphrase) a.push('--passphrase', p.passphrase);
        a.push('status');
        return J(parseCore(await runMail(a, 45000)));
      } catch (e) { return T(`查邮箱状态失败: ${e.message}`, true); }
    });

  s.tool('mh_mail_list', '【邮箱·收件箱】只读列出指定邮箱收件箱最近 N 封邮件的 uid、时间、发件人、主题（不改未读状态）。',
    {
      account: MAIL_ACCOUNTS,
      limit: z.number().int().min(1).max(50).default(10).describe('返回条数，默认 10'),
      passphrase: z.string().max(200).optional().describe('可选：若授权码存在 openmem 保密柜中，传入访问密码')
    },
    async (p) => {
      try {
        const a = [];
        if (p.passphrase) a.push('--passphrase', p.passphrase);
        a.push('list', '--account', p.account, '--limit', String(p.limit || 10));
        return J(parseCore(await runMail(a, 45000)));
      } catch (e) { return T(`列邮件失败: ${e.message}`, true); }
    });

  s.tool('mh_mail_search', '【邮箱·搜索】在指定邮箱收件箱按关键词搜索邮件（如 Google、验证码、工单号）。纯只读。',
    {
      account: MAIL_ACCOUNTS,
      query: z.string().min(1).max(200).describe('搜索关键词'),
      limit: z.number().int().min(1).max(50).default(10).describe('返回条数，默认 10'),
      passphrase: z.string().max(200).optional().describe('可选：若授权码存在 openmem 保密柜中，传入访问密码')
    },
    async (p) => {
      try {
        const a = [];
        if (p.passphrase) a.push('--passphrase', p.passphrase);
        a.push('search', '--account', p.account, '--query', p.query, '--limit', String(p.limit || 10));
        return J(parseCore(await runMail(a, 45000)));
      } catch (e) { return T(`搜邮件失败: ${e.message}`, true); }
    });

  s.tool('mh_mail_read', '【邮箱·读正文】按 uid 只读获取指定邮件的正文纯文本（自动解 HTML/编码）。',
    {
      account: MAIL_ACCOUNTS,
      uid: z.string().min(1).max(64).describe('邮件 UID（由 mh_mail_list 或 mh_mail_search 返回）'),
      passphrase: z.string().max(200).optional().describe('可选：若授权码存在 openmem 保密柜中，传入访问密码')
    },
    async (p) => {
      try {
        const a = [];
        if (p.passphrase) a.push('--passphrase', p.passphrase);
        a.push('read', '--account', p.account, '--uid', String(p.uid));
        return J(parseCore(await runMail(a, 45000)));
      } catch (e) { return T(`读邮件失败: ${e.message}`, true); }
    });

  s.tool('mh_mail_send', '【邮箱·发信】通过指定绑定邮箱（oadank / cmychzi / ochdank / qq）发送邮件。⚠️ 安全铁律：除老大在当前对话明确指令外，发信前必须先向老大确认发件账号、收件人和正文内容。',
    {
      account: MAIL_ACCOUNTS,
      to: z.string().min(3).max(200).describe('收件人邮箱地址，或直接填别名（oadank / cmychzi / ochdank / qq）'),
      subject: z.string().min(1).max(300).describe('邮件主题'),
      body: z.string().min(1).max(20000).describe('邮件正文（纯文本）'),
      passphrase: z.string().max(200).optional().describe('可选：若授权码存在 openmem 保密柜中，传入访问密码')
    },
    async (p) => {
      try {
        const a = [];
        if (p.passphrase) a.push('--passphrase', p.passphrase);
        a.push('send', '--account', p.account, '--to', p.to, '--subject', p.subject, '--body', p.body);
        return J(parseCore(await runMail(a, 45000)));
      } catch (e) { return T(`发送邮件失败: ${e.message}`, true); }
    });

  s.tool('mh_mail_delete', '🔴【邮箱·删信】从指定邮箱收件箱删除指定 UID 的邮件（EXPUNGE 移出收件箱）。⚠️ 高危操作：调用前必须经老大明确确认或指明要删的邮件 UID。',
    {
      account: MAIL_ACCOUNTS,
      uid: z.string().min(1).max(64).describe('要删除的邮件 UID'),
      passphrase: z.string().max(200).optional().describe('可选：若授权码存在 openmem 保密柜中，传入访问密码')
    },
    async (p) => {
      try {
        const a = [];
        if (p.passphrase) a.push('--passphrase', p.passphrase);
        a.push('delete', '--account', p.account, '--uid', String(p.uid));
        return J(parseCore(await runMail(a, 45000)));
      } catch (e) { return T(`删除邮件失败: ${e.message}`, true); }
    });

  s.tool('mh_bookmark_add', '【书签·收藏】把常用网页/网盘/文档链接收藏到 openmem 独立 bookmarks 表（免闸门、按 url 幂等更新），支持设置多个别名/关键词（aliases）方便以后任意叫法都能搜出来。',
    {
      title: z.string().min(1).max(200).describe('书签主标题（如 正泰技术方案链接）'),
      url: z.string().min(4).max(1000).describe('完整链接 URL'),
      aliases: z.string().max(1000).optional().describe('逗号分隔的别名或搜索关键词（如 正泰图集,晋陕甘宁青210-72N组件技术方案汇总）'),
      tags: z.string().max(500).optional().describe('逗号分隔的标签（如 正泰,光伏,技术方案）'),
      note: z.string().max(1000).optional().describe('补充说明'),
      created_by: z.string().max(100).optional().describe('写入的 agent 名')
    },
    async (p) => {
      try {
        const a = ['bookmark_add', '--title', p.title, '--url', p.url, '--created_by', p.created_by || 'unknown-agent'];
        if (p.aliases) a.push('--aliases', p.aliases);
        if (p.tags) a.push('--tags', p.tags);
        if (p.note) a.push('--note', p.note);
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`添加书签失败: ${e.message}`, true); }
    });

  s.tool('mh_bookmark_search', '【书签·搜索】按关键词或语义搜索收藏的书签（搜标题/别名/标签/备注），秒返对应 URL。当老大找某份资料链接、网盘地址或方案链接时优先调这个。',
    {
      query: z.string().min(1).max(300).describe('搜索关键词（如 正泰图集 / 210-72N / 晋陕甘宁青）'),
      top_k: z.number().int().min(1).max(50).default(10).describe('返回条数，默认 10')
    },
    async (p) => {
      try {
        return J(parseCore(await runCore(['bookmark_search', '--query', p.query, '--top_k', String(p.top_k || 10)], 60000)));
      } catch (e) { return T(`搜书签失败: ${e.message}`, true); }
    });

  s.tool('mh_bookmark_list', '【书签·列表】列出所有收藏的书签（可选按单个 tag 过滤）。',
    {
      tag: z.string().max(100).optional().describe('可选：按标签过滤')
    },
    async (p) => {
      try {
        const a = ['bookmark_list'];
        if (p.tag) a.push('--tag', p.tag);
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`列书签失败: ${e.message}`, true); }
    });

  s.tool('mh_bookmark_delete', '【书签·删除】按书签 id（或前缀）或 url 删除书签。',
    {
      id: z.string().min(4).max(1000).describe('书签 id/前缀 或 完整 url')
    },
    async (p) => {
      try {
        return J(parseCore(await runCore(['bookmark_delete', '--id', p.id], 60000)));
      } catch (e) { return T(`删除书签失败: ${e.message}`, true); }
    });

  s.tool('mh_dupcheck', '【存量重复体检 · 2026-09-25 加】把全库两两比一遍，列出相似度 ≥min 的**条目对**。写入闸门只管新写入，库里已经堆下的重复只能靠它扫。返回每对含双方 id/首行/分数/tier：tier=hard(≥0.88) 基本是同一件事的第二份 → 合并；tier=ask(≥0.855) 必须 mh_get 把两条原文都读完再判；tier=note 只表示"该看一眼"。🔴 铁律：**分数不配当结论** —— 实测 0.9889 的两条可以是两个不同服务的台账（同模板不同实体），0.82 的两条可以是同一件事的两份。判同判异只能读原文。台账族（source=agent-matrix 的 services/capabilities）已自动豁免，不会再来烦你。',
    {
      min: z.number().min(0.5).max(1).default(0.8).describe('相似度下限，默认 0.80；0.88 以上基本是真重复'),
      limit: z.number().int().min(1).max(300).default(40).describe('最多返回多少对（按分数降序）')
    },
    async (p) => {
      try {
        return J(parseCore(await runCore(['dupcheck', '--min', String(p.min ?? 0.8), '--limit', String(p.limit ?? 40)], 240000)));
      } catch (e) { return T(`体检失败: ${e.message}`, true); }
    });

  s.tool('mh_deprecate', '【下线/删除 · 2026-09-25 加】两种模式：① 软删（默认）：标记 superseded_by 指向保留条，立刻从检索/查重/体检消失，原文仍在，传 restore=true 复原——用于"两条是同一件事，已合并到保留条"。② 🔴 硬删（传 hard=true）：真 DELETE 物理删除，不可逆，会先清空指向它的退休引用防悬链。**调用硬删前必须向用户确认 id 正确**，误删只能从 _backup_*.sql 恢复。⚠️ 规矩：优先软删；硬删只用于确认彻底无用的条目。',
    {
      id: z.string().regex(/^[0-9a-fA-F][0-9a-fA-F-]{4,34}[0-9a-fA-F]$/).describe('要下线/删除的条目 id（uuid 或 ≥6 位短前缀）'),
      supersede: z.string().regex(/^[0-9a-fA-F][0-9a-fA-F-]{4,34}[0-9a-fA-F]$/).optional().describe('保留条 id（合并后的活条目）；restore 时可省'),
      restore: z.boolean().default(false).describe('true=反悔复原（清掉 superseded_by）'),
      hard: z.boolean().default(false).describe('🔴 true=硬删（物理 DELETE，不可逆），调用前必须确认 id')
    },
    async (p) => {
      try {
        const a = ['deprecate', '--id', p.id];
        if (p.restore) a.push('--restore');
        else if (p.hard) a.push('--hard');
        else if (p.supersede) a.push('--supersede', p.supersede);
        return J(parseCore(await runCore(a, 60000)));
      } catch (e) { return T(`下线失败: ${e.message}`, true); }
    });

  s.tool('mh_get', '按 id 取单条记忆完整内容。id 可传完整 36 位 uuid 或 ≥6 位短前缀（唯一命中自动解析）。',
    { id: z.string().regex(/^[0-9a-fA-F][0-9a-fA-F-]{4,34}[0-9a-fA-F]$/).describe('完整 uuid 或 ≥6 位短 id 前缀') },
    async (p) => {
      try { return J(parseCore(await runCore(['get', '--id', p.id]))); }
      catch (e) { return T(`读取失败: ${e.message}`, true); }
    });

  s.tool('mh_ask', 'AI 对 AI 咨询：像直接问老大陈丹本人一样提问，openmem 基于全部记忆给出完整、准确、口语化的答案（走 litellm GwV4F，**数秒级，较慢**）。**只在 mh_tool 里没有对应成品答案、且问题需要理解+综合时才用**：要标准答案走 mh_tool（秒回），要原始记忆片段走 mh_search（更快）。',
    {
      query: z.string().min(1).max(4000).describe('要问老大/问记忆的问题'),
      agent: z.string().max(100).default('unknown-agent').describe('提问方 agent 名')
    },
    async (p) => {
      try {
        return J(parseCore(await runCore(['ask', '--query', p.query, '--agent', p.agent], 240000)));
      } catch (e) { return T(`咨询失败: ${e.message}`, true); }
    });

  s.tool('mh_skill', '【接入必读·总交代】openmem 读 + 写 + 加技能的全部规矩，一次说清（不走 LLM、秒回）：① 读侧——mh_status 看 capabilities、mh_tool 取成品答案、联网 / 调外部 API 前先搜 openmem；② 写侧——写入四步 + 三道闸门（被第 1 关拦下时，调本工具**带 agent** 即放行，不带 agent 继续被拦）；③ 加技能——mh_register_skill。🔴 票制：领一次只放行一条，写成功即作废，下次再写还得回来领。**这是唯一交代入口，没有第二份手册。** 省 token 可带 topic=读|写|技能|代码|坑表 只取一节（坑表恒附；铁律随写类节附上，读节不带），不带 = 全文。',
    {
      agent: z.string().max(100).optional().describe('你自己的 agent 名（如 claude / codex / mimo / workbuddy / dsh）。**必填** —— 闸门靠它记账；不填则第 1 关会继续拦你。'),
      topic: z.string().max(20).optional().describe('按节取：读 / 写 / 技能 / 代码 / 坑表（含铁律；读节只附坑表），不中回落全文；缺省 = 全文')
    },
    async (p) => {
      try {
        const a = ['skill', '--agent', p.agent || '', '--topic', p.topic || ''];
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`领规矩失败: ${e.message}`, true); }
    });

  s.tool('mh_tool', '【首选 · 秒回】调用预生成答案工具：标准化提示词 + 后台已备好最新最准的答案，**不走 LLM、几乎零等待**。凡「老大是什么人 / 偏好习惯 / 铁律清单 / 本机环境 / 服务与端口 / 12 bot 花名册 / 项目索引」这类**标准问题一律先用这个**，别用 mh_search 现搜、更别凭印象猜。不知道有哪些成品答案就先调 mh_tools_list（一次看清全部 + 新鲜度）。🔴 其中「技能库总表」是代码实时拼的：技能名 / 触发词 / 真实目录 / 名片是否过期，每次现读、永远最新、无需 force_refresh。同样代码直出的还有「到期提醒」= status=active 且已到期的提醒清单（每个对话开场查一次，有到期项主动告诉老大；关闭用 mh_reminder_done）。⚠️ 写入规矩请用 mh_skill，别在这里领。',
    {
      name: z.string().min(1).describe('工具名，如 主人的喜好；另有「技能库总表」= 全部技能的名片是否有效/触发词/真实目录（代码实时拼，永远最新）'),
      agent: z.string().max(100).optional().describe('你自己的 agent 名（如 claude / codex / mimo），选填。'),
      force_refresh: z.boolean().default(false).describe('强制重新生成')
    },
    async (p) => {
      try {
        const a = ['tool_call', '--name', p.name];
        if (p.agent) a.push('--agent', p.agent);
        if (p.force_refresh) a.push('--force_refresh');
        return J(parseCore(await runCore(a, 240000)));
      } catch (e) { return T(`工具调用失败: ${e.message}`, true); }
    });

  s.tool('mh_tools_list', '列出全部预生成答案工具及答案新鲜度。', {},
    async () => {
      try { return J(parseCore(await runCore(['tools_list']))); }
      catch (e) { return T(`失败: ${e.message}`, true); }
    });

  s.tool('mh_status', 'openmem 健康状态：总条数/钉住数/归档数/待审冲突/工具数/咨询次数，外加 capabilities（openmem 原生能力声明——接上即自带，零人设）。', {},
    async () => {
      try {
        const raw = await runCore(['status']);
        const metrics = {};
        for (const line of raw.trim().split('\n').filter(Boolean)) {
          const o = JSON.parse(line); metrics[o.metric] = o.value;
        }
        // 🔴 能力自声明：任何接入 openmem 的 agent 调 mh_status 即自动获得，无需改人设
        const capabilities = [
          { tool: 'mh_register_skill', intent: '把某技能加入/注册进 openmem 技能库', triggers: ['把 X 加入技能库', '注册技能', '登记技能', '让 openmem 学会 X 技能', '把某 SKILL.md 收进记忆'], arg: 'file=SKILL.md 绝对路径数组' },
          { tool: 'mh_search', intent: '语义搜记忆/知识/技能名片', triggers: ['查一下 openmem', '有没有相关的...', '我记得...'], arg: 'query + 可选 category' },
          { tool: 'mh_write', intent: '写入一条记忆/知识', triggers: ['记一下', '把结论存进 openmem'], arg: '需先 mh_skill 领票' },
          { tool: 'mh_tool', intent: '看已到期的提醒（每个对话开场自查一次）', triggers: ['有什么提醒', '到期了没', '今天要办什么', '有没有待办'], arg: 'name="到期提醒"（代码实时扫 reminders 表）' },
          { tool: 'mh_reminder_set', intent: '记一条「到日子要做的事」当提醒', triggers: ['提醒我', '记个待办', 'X 号要做 Y', '别忘了'], arg: 'title + due_date(YYYY-MM-DD) + created_by' },
          { tool: 'mh_reminder_list', intent: '按状态查提醒（active/done/all）', triggers: ['提醒清单', '还有哪些没做'], arg: 'status=active' },
          { tool: 'mh_reminder_done', intent: '老大确认做完了 → 关闭提醒（带 repeat 自动排下一期）', triggers: ['做完了', '收到', '关掉这条提醒'], arg: 'id（uuid 或 ≥6 位前缀）' },
          { tool: 'mh_reminder_scan', intent: '主动扫一次到期提醒并登记通知（无钩子客户端用）', triggers: ['今天有什么提醒', '扫一下提醒'], arg: 'channel=chat / feishu' },
          { tool: 'mh_w_write', intent: '把某个业务领域的专有资料写进领域隔离池（layer=w，与经验记忆分池，免闸门）', triggers: ['记一条行业规则', '存项目技术口径', '把这条验收标准存起来', '写进工作区'], arg: 'content + source + category(technical/acceptance/material/drawing)' },
          { tool: 'mh_w_search', intent: '只搜领域隔离池（layer=w）；碰该领域专有问题先来这里', triggers: ['这个工艺怎么规定的', '验收标准是什么', '物料规格表', '图纸说明'], arg: 'query + 可选 category' },
          { tool: 'mh_w_list', intent: '按二级分类翻领域隔离池目录', triggers: ['工作区有哪些内容', '领域资料目录', '按分类列一下'], arg: '可选 category' }
        ];
        // 开场自查广播：提醒是「跨 agent 共享的待办」，任何 agent 接上就该主动看一眼
        const reminder_hint = {
          rule: '每个对话开场调一次 mh_tool(name="到期提醒")；有到期项就直接告诉老大，别等他问。',
          close: '老大确认后 mh_reminder_done(id=…) 关闭；新提醒 mh_reminder_set(title, due_date, created_by)。',
          why: '写在 openmem 层：reasonix / claude / codex / workbuddy / dsh 共用同一张 reminders 表，不需要各自实现扫描。'
        };
        // 🔴 通用前置闸门：对所有接入 openmem 的 agent 生效，不靠单个人设。WorkBuddy/CodeBuddy 桌面端已用 UserPromptSubmit hook 自动执行，这里再广播一次兜底。
        const skill_gate = {
          rule: '接到任务、动手前，先 mh_search(category="uskill_idx", top_k=3) 查技能库；命中现成技能就照着做，没命中再自己干。',
          cost: '约 2KB/次、恒定（与技能总数无关），不浪费 token；反而省——避免每个 agent 重造已存在的技能。',
          why: '对所有接入 openmem 的 agent（workbuddy/claude/codex/dsh/mimo/codebuddy…）通用，写在 openmem 层，不依赖任何客户端的人设或记忆。',
          hook: 'WorkBuddy/CodeBuddy 桌面端已挂 UserPromptSubmit hook 自动执行此闸门；其他客户端靠本广播 + 各自 SessionStart hook。'
        };
        return J({ ok: true, ...metrics, capabilities, reminder_hint, skill_gate });
      } catch (e) { return T(`失败: ${e.message}`, true); }
    });

  // ── 提示词库专用工具组（mh_pr_*，layer='p'）───────────────────
  // 与经验记忆彻底分池：写死 layer='p'，默认 mh_search 检索不到它们（见 mem_core _filters）。
  // 正文仍以 git prompt-lib 为真源，这里只存「索引卡 + 评分 + 定位」，kind 即 category。
  const PR_KINDS = "kind=提示词类别（按 媒体类型_内容大类_子类 命名，如 img_scene_xianxia / vid_h3 / img_char_sfw）；media_type=img图片/vid视频/mus音乐，content_class=scene场景/char人物/animal动物/object器物；用新类别先与老大确认";

// ── 媒体库（2026-11-30 内置）────────────────────────────
  s.tool('mh_media_put', '【媒体·入库】把一张图片/一段视频/一个文件收进 openmem 内置媒体库（文件落 media_store/，元数据进 media_assets 表，sha256 自动去重）。path 传服务端本地绝对路径；也可以先在任意机器上传到 POST /media/upload。📄 PDF 会自动抽全文 + 解析发票字段（发票号码/开票日期/价税合计/销货单位/购买方），之后能按销售方、金额、发票号直接搜到。🔴 图片/视频/PDF 不要塞进 mh_write 正文（正文只存路径，媒体走这里）。',
    {
      file: z.string().min(1).describe('服务端（LeCoo）本地文件绝对路径，如 C:\\\\Users\\\\oadan\\\\Pictures\\\\a.jpg'),
      source: z.string().max(100).default('mcp').describe('谁放进来的（agent 名）'),
      title: z.string().max(300).optional().describe('标题，默认用文件名'),
      caption: z.string().max(4000).optional().describe('描述/说明（会参与语义检索，写清楚内容）'),
      tags: z.array(z.string()).default([]).describe('标签'),
      owner: z.string().max(100).optional().describe('归属人/设备，如 阿丹 / GS'),
      entry_id: z.string().optional().describe('可选：关联到某条记忆的 id'),
      force: z.boolean().default(false).describe('同 sha256 已存在时仍新增一条')
    },
    async (p) => {
      try {
        const a = ['media_put', '--file', p.file, '--source', p.source,
          '--tags', (p.tags || []).join(',')];
        if (p.title) a.push('--title', p.title);
        if (p.caption) a.push('--caption', p.caption);
        if (p.owner) a.push('--owner', p.owner);
        if (p.entry_id) a.push('--entry-id', p.entry_id);
        if (p.force) a.push('--force');
        const r = parseCore(await runCore(a));
        if (r && r.asset) r.asset.url_full = mediaUrl(r.asset.url);
        return J(r);
      } catch (e) { return T(`媒体入库失败: ${e.message}`, true); }
    });

  s.tool('mh_media_get', '【媒体·取元数据】按 id（完整 uuid 或 ≥6 位短前缀）取一件媒体的元数据 + 公网/tailnet 可访问的直链 URL。要**看图/看视频内容本身**，拿返回的 url_full 去 fetch 或直接打开即可（任何机器都通）。',
    { id: z.string().min(6) },
    async (p) => {
      try {
        const r = parseCore(await runCore(['media_get', '--id', p.id, '--count-hit']));
        if (r && r.asset) r.asset.url_full = mediaUrl(r.asset.url);
        return J(r);
      } catch (e) { return T(`取媒体失败: ${e.message}`, true); }
    });

  s.tool('mh_media_search', '【媒体·检索】按语义/关键词搜媒体库（图片、视频、音频、文档统一一个池）。中文描述直接搜（如「电动车激活码」「身份证正面」「年会视频」「加油站发票 200 元」），走本机 BGE 向量，并对 PDF 正文做字面命中（发票号/金额/公司名直接搜得到）。返回每项带 url_full 直链。',
    {
      query: z.string().default('').describe('找什么；留空=按时间倒序列目录'),
      kind: z.enum(['image', 'video', 'audio', 'doc', 'other']).optional().describe('限定类型'),
      tags: z.array(z.string()).default([]),
      top_k: z.number().min(1).max(50).default(10)
    },
    async (p) => {
      try {
        const a = ['media_search', '--query', p.query || '', '--top_k', String(p.top_k),
          '--tags', (p.tags || []).join(',')];
        if (p.kind) a.push('--kind', p.kind);
        const r = parseCore(await runCore(a));
        if (r && r.items) r.items.forEach(i => { i.url_full = mediaUrl(i.url); });
        return J(r);
      } catch (e) { return T(`媒体检索失败: ${e.message}`, true); }
    });

  s.tool('mh_media_list', '【媒体·目录】列媒体库最近的条目（按时间倒序），带直链 URL。查「媒体库里都有什么」用这个。',
    {
      kind: z.enum(['image', 'video', 'audio', 'doc', 'other']).optional(),
      limit: z.number().min(1).max(200).default(50)
    },
    async (p) => {
      try {
        const a = ['media_list', '--limit', String(p.limit)];
        if (p.kind) a.push('--kind', p.kind);
        const r = parseCore(await runCore(a));
        if (r && r.items) r.items.forEach(i => { i.url_full = mediaUrl(i.url); });
        return J(r);
      } catch (e) { return T(`列媒体失败: ${e.message}`, true); }
    });

  s.tool('mh_media_delete', '【媒体·删除】删掉一条媒体记录；purge_file=true 时若没有别的条目引用同一文件，连磁盘文件一起删。删前请确认 id。',
    {
      id: z.string().min(6),
      purge_file: z.boolean().default(false).describe('连磁盘文件一起删（同一文件无其他引用时）')
    },
    async (p) => {
      try {
        const a = ['media_delete', '--id', p.id];
        if (p.purge_file) a.push('--purge-file');
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`删除媒体失败: ${e.message}`, true); }
    });

  s.tool('mh_media_import_dir', '【媒体·批量导入】把一个目录下的文件批量收进媒体库（默认只收 PDF），发票按文件夹一次性入库用。每条返回 id/标题/正文长度/金额/日期，重复文件自动跳过。',
    {
      dir: z.string().min(1).describe('服务端（LeCoo）本地目录绝对路径，如 C:\\\\Users\\\\oadan\\\\Desktop\\\\发票'),
      ext: z.string().max(200).default('pdf').describe('要收的扩展名，逗号分隔，默认只收 pdf'),
      recursive: z.boolean().default(false).describe('是否递归子目录'),
      source: z.string().max(100).default('import'),
      tags: z.array(z.string()).default([]),
      caption: z.string().max(4000).optional(),
      owner: z.string().max(100).optional(),
      force: z.boolean().default(false).describe('已存在的同文件重新抽取正文/重建元数据')
    },
    async (p) => {
      try {
        const a = ['media_import_dir', '--dir', p.dir, '--ext', p.ext, '--source', p.source,
          '--tags', (p.tags || []).join(',')];
        if (p.recursive) a.push('--recursive');
        if (p.caption) a.push('--caption', p.caption);
        if (p.owner) a.push('--owner', p.owner);
        if (p.force) a.push('--force');
        const r = parseCore(await runCore(a, 600000));
        return J(r);
      } catch (e) { return T(`批量导入失败: ${e.message}`, true); }
    });

  s.tool('mh_media_page', '【媒体·PDF 预览】把库里某个 PDF 的第 n 页渲染成 PNG，返回本地路径和直链。看发票长什么样、核对版面时用（只在本地生成，不改原文件）。',
    {
      id: z.string().min(6),
      page: z.number().min(1).default(1).describe('页码，从 1 开始'),
      dpi: z.number().min(72).max(400).optional().describe('渲染分辨率，默认 150')
    },
    async (p) => {
      try {
        const a = ['media_page', '--id', p.id, '--page', String(p.page)];
        if (p.dpi) a.push('--dpi', String(p.dpi));
        const r = parseCore(await runCore(a, 120000));
        if (r && r.ok) {
          r.abs_path = r.abs_path;
          r.url_full = mediaUrl(r.url);
        }
        return J(r);
      } catch (e) { return T(`PDF 渲染失败: ${e.message}`, true); }
    });

  s.tool('mh_media_reindex', '【媒体·重抽正文】给库里之前没抽到正文的 PDF 补抽全文和发票字段（老的入库数据、或扫描件后来能抽了）。带 id 只处理一条，否则按时间倒序处理 limit 条。',
    {
      id: z.string().min(6).optional(),
      limit: z.number().min(1).max(200).default(50)
    },
    async (p) => {
      try {
        const a = ['media_reindex', '--limit', String(p.limit)];
        if (p.id) a.push('--id', p.id);
        const r = parseCore(await runCore(a, 600000));
        return J(r);
      } catch (e) { return T(`重抽正文失败: ${e.message}`, true); }
    });

  // 【媒体·取文件本体】2026-12-06：链接是「本机部署」的产物，别人 clone 本项目后没有同样的域名。
  // 所以给 agent 一条不依赖任何域名/网络的路：直接把文件字节塞进 MCP 响应，agent 落盘后自己发。
  s.tool('mh_media_fetch',
    '【媒体·取文件本体】把库里一件媒体的**真实文件内容**直接返回给调用方，不依赖任何外链域名，跨机器/跨部署都能用。' +
    '图片返回 image 内容块；PDF/其他文件返回 resource 内容块（base64 blob，mimeType 真实），客户端可存成本地文件。' +
    '典型用法：要发票 → mh_media_search 拿到 id → mh_media_fetch 拿 PDF → 自己保存后附到自己的对话/聊天里，需要截图就再调 mh_media_page 拿该页 PNG。' +
    'as=auto 按 mime 决定；as=page 直接返回第 page 页 PNG（PDF 预览图，最省事地发给客户看）。',
    {
      id: z.string().min(6).describe('媒体 id（完整 uuid 或 ≥6 位短前缀）'),
      as: z.enum(['auto', 'image', 'pdf', 'blob', 'page']).default('auto')
        .describe('auto=按类型（图片→image 块，PDF/文件→resource 块）；page=PDF 指定页渲染成 PNG 图片块'),
      page: z.number().min(1).default(1).describe('as=page 时的页码，从 1 开始'),
      dpi: z.number().min(72).max(300).default(150).describe('as=page 时的渲染 DPI'),
      max_bytes: z.number().min(1024).max(64 * 1024 * 1024).default(16 * 1024 * 1024)
        .describe('超过这个大小就拒绝（防止把 agent 上下文撑爆），默认 16MB')
    },
    async (p) => {
      try {
        const r = parseCore(await runCore(['media_get', '--id', p.id, '--count-hit']));
        if (!r || !r.ok) return T(`取媒体失败: ${(r && r.error) || '未找到'}`, true);
        const asset = r.asset;
        let abs = r.abs_path, mime = asset.mime || 'application/octet-stream';

        // as=page：PDF 转成第 N 页 PNG，agent 可直接当图片发（截图效果，不用自己转）
        if (p.as === 'page') {
          const a = ['media_page', '--id', p.id, '--page', String(p.page), '--dpi', String(p.dpi)];
          const pr = parseCore(await runCore(a, 120000));
          if (!pr.ok) return T(`PDF 渲染失败: ${pr.error}`, true);
          abs = pr.abs_path; mime = 'image/png';
        }

        if (!abs || !existsSync(abs)) return T('文件已不在磁盘上（记录还在，实体丢了）', true);
        const st = statSync(abs);
        if (st.size > p.max_bytes) {
          return T(`文件 ${(st.size / 1048576).toFixed(1)}MB 超过 max_bytes=${(p.max_bytes / 1048576).toFixed(0)}MB，` +
            `可放宽 max_bytes 或用 as=page 取单页 PNG`, true);
        }
        const b64 = readFileSync(abs).toString('base64');
        const isImg = /^image\//.test(mime);
        const wantImg = p.as === 'image' || (p.as === 'auto' && isImg) || p.as === 'page';
        const meta = {
          ok: true, id: asset.id, title: asset.title, mime, bytes: st.size,
          invoice: asset.invoice || undefined, text_chars: asset.text_chars,
          note: wantImg ? '已按 image 内容块返回，直接展示或存成图片即可'
                        : '已按 resource 内容块返回 base64，存成本地文件即可（PDF 可再调 mh_media_page 出截图）'
        };
        if (wantImg) {
          return { content: [
            { type: 'text', text: JSON.stringify(meta, null, 2) },
            { type: 'image', data: b64, mimeType: mime }
          ] };
        }
        return { content: [
          { type: 'text', text: JSON.stringify(meta, null, 2) },
          { type: 'resource', resource: {
              uri: `openmem://media/${asset.id}/${encodeURIComponent(asset.title || 'file')}`,
              mimeType: mime, blob: b64 } }
        ] };
      } catch (e) { return T(`取文件失败: ${e.message}`, true); }
    });

  s.tool('mh_pr_write', '【提示词库·写入】把一条提示词索引卡写进独立的 prompt 库（layer=p，与记忆分池，不进 mh_search）。存的是「用途+适用模型(kind)+git正文路径+规则指纹+实测评分/seed」这类索引，不塞正文全文（正文在 git prompt-lib，防多真源漂移）。写前同样要先 mh_pr_search 查重、按提示领 mh_skill 票。' + PR_KINDS,
    {
      content: z.string().min(1).max(6000).describe('索引卡正文：这条提示词干什么/适用什么/正文在 git 哪个文件/实测结论'),
      kind: z.string().max(40).default('vid_h3').describe(PR_KINDS),
      media_type: z.string().max(20).optional().describe('产出类型：img 图片 / vid 视频 / mus 音乐'),
      content_class: z.string().max(20).optional().describe('内容大类：scene 场景 / char 人物 / animal 动物 / object 器物'),
      source: z.string().max(100).default('dsh').describe('写入方 agent 名（闸门记账用）'),
      tags: z.array(z.string()).default([]),
      confidence: z.number().min(0).max(1).default(0.6),
      pinned: z.boolean().default(false).describe('最佳配方钉住，免疫归档')
    },
    async (p) => {
      try {
        const a = ['write', '--layer', 'p', '--category', p.kind, '--source', p.source,
          '--content', p.content, '--confidence', String(p.confidence)];
        if (p.tags && p.tags.length) a.push('--tags', p.tags.join(','));
        if (p.media_type) a.push('--media_type', p.media_type);
        if (p.content_class) a.push('--content_class', p.content_class);
        if (p.pinned) a.push('--pinned');
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`提示词写入失败: ${e.message}`, true); }
    });

  s.tool('mh_pr_search', '【提示词库·检索】只在 prompt 库（layer=p）里搜，绝不混进经验记忆。要"H3 换脸怎么写不崩""Qwen 编辑提示词模板"这类现成配方就用它，传 kind 直达该类别。🔴 生图取词主入口：传 kind="img_char_sfw" = 按场景语义搜整段人像提示词（如"秋天树下美女""雪地黑大衣""咖啡馆窗边"），返回可直接用的完整段落——任何生图/画图任务第一步先来这里取词，禁止从零手编 prompt。',
    {
      query: z.string().min(1).max(2000).describe('要找什么提示词/场景'),
      kind: z.string().max(40).optional().describe('限定类别：vid_h3（H3视频）/ qwen-image / img_char_sfw（美女人像）/ img_scene_xianxia（仙侠场景）等；留空=搜全部提示词'),
      media_type: z.string().max(20).optional().describe('硬性筛：只返回 img 图片 / vid 视频 / mus 音乐'),
      content_class: z.string().max(20).optional().describe('硬性筛：只返回 scene 场景 / char 人物 / animal 动物 / object 器物'),
      tags: z.array(z.string()).default([]),
      top_k: z.number().min(1).max(50).default(10),
      requester: z.string().max(100).optional()
    },
    async (p) => {
      try {
        const a = ['search', '--layer', 'p', '--query', p.query, '--top_k', String(p.top_k),
          '--tags', (p.tags || []).join(','), '--requester', String(p.requester || 'mcp-client')];
        if (p.kind) a.push('--category', p.kind);
        if (p.media_type) a.push('--media_type', p.media_type);
        if (p.content_class) a.push('--content_class', p.content_class);
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`提示词检索失败: ${e.message}`, true); }
    });

  s.tool('mh_pr_best', '【提示词库·最佳配方】按类别取"当前最该用"的提示词（pinned/高置信优先排序）。要"H3 现在最好用那版""换脸最稳的那条"秒回，不必自己翻。',
    {
      kind: z.string().max(40).default('vid_h3').describe(PR_KINDS),
      media_type: z.string().max(20).optional().describe('硬性筛：只返回 img 图片 / vid 视频 / mus 音乐'),
      content_class: z.string().max(20).optional().describe('硬性筛：只返回 scene 场景 / char 人物 / animal 动物 / object 器物'),
      hint: z.string().max(400).default('').describe('可选：进一步限定场景，如 换脸 / 快节奏舞蹈'),
      top_k: z.number().min(1).max(20).default(5)
    },
    async (p) => {
      try {
        const q = (p.hint || '最佳 推荐 best 配方 通用').trim();
        const a = ['search', '--layer', 'p', '--category', p.kind, '--query', q, '--top_k', String(p.top_k)];
        if (p.media_type) a.push('--media_type', p.media_type);
        if (p.content_class) a.push('--content_class', p.content_class);
        const r = parseCore(await runCore(a));
        const list = (r && (r.results || r.entries || r)) || [];
        if (Array.isArray(list)) {
          list.sort((x, y) => (Number(y.pinned) - Number(x.pinned)) || ((y.confidence || 0) - (x.confidence || 0)));
        }
        return J({ ok: true, kind: p.kind, best: list });
      } catch (e) { return T(`取最佳提示词失败: ${e.message}`, true); }
    });

  s.tool('mh_pr_get', '【提示词库·取单条】按 id 取一条提示词索引卡全文（prompt 库内）。',
    { id: z.string().regex(/^[0-9a-fA-F][0-9a-fA-F-]{4,34}[0-9a-fA-F]$/).describe('完整 uuid 或 ≥6 位短前缀') },
    async (p) => {
      try { return J(parseCore(await runCore(['get', '--id', p.id]))); }
      catch (e) { return T(`读取失败: ${e.message}`, true); }
    });

  s.tool('mh_register_skill', '【技能·入库】openmem 原生能力。**🔴 当用户说「把 X 加入/注册技能库」「登记技能」「让 openmem 学会 X 技能」「把某 SKILL.md 收进记忆」时，直接调用本工具——不用问命令、不用改人设，openmem 接上即自带此能力。** 把一个或多个 SKILL.md 登记进技能库，自动拆两层：名片层 uskill_idx（技能名 + 何时用≤300字 + **【正文】真源绝对路径**，检索唯一入口）+ 详情层 uskill_doc（**≤1200 字摘要**：讲什么 + 章节大纲 + 真源路径；mh_get(id) 取摘要）。🔴 **架构铁律：技能正文永远在文件里，openmem 只做索引 + 路径**——不存 SKILL.md 全文（BGE 只算前 512 token，存了后半截也永远搜不到；且必然「库里旧、文件新」双份过期）。判据：这内容改了会不会出现库里旧/文件新两个版本？会 → 只写路径。改架构前先 mh_get("9503b404")。语义触发（意思相近也能命中）、注入恒定（检索只碰名片层，与技能总数无关）。重复登记同名按 content_hash 自动跳过。file 传 SKILL.md 绝对路径数组，如 ["C:/Users/oadan/.workbuddy/skills/xdn-remote-ops/SKILL.md"]。',
    {
      file: z.array(z.string()).min(1).describe('SKILL.md 文件路径数组，如 ["C:/Users/oadan/.workbuddy/skills/xdn-remote-ops/SKILL.md"]'),
      agent: z.string().max(100).default('openmem').describe('写入方 agent 名（闸门记账用）')
    },
    async (p) => {
      try {
        const a = ['register_skill', '--agent', p.agent];
        for (const f of p.file) a.push('--file', f);
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`技能入库失败: ${e.message}`, true); }
    });

  // ── 工作内容隔离区（mh_w_*，layer='w'，2026-11-20 老大工单）────────
  // 🔴 领域隔离池。layer='w' 在 mem_core 里写死，本层不接受 layer 参数；
  //    mh_search 的 layer 枚举仍是 k/m，所以这一池天然不出现在默认检索里（隔离核心）。
  const W_CATS = "category=二级分类（technical 技术规范 / acceptance 验收标准 / material 物料规格 / drawing 图纸资料）；新增分类需同时改 mem_core.py 的 WORK_CATS、本描述与 RULES.md「领域隔离池」一节";

  s.tool('mh_w_write', '【领域池·写入】某个业务/项目领域的专有资料池（layer=w），与通用记忆(k/m)、提示词库(p)彻底分池。🔴 通用 AI 开发知识别写这里——通用结论仍用 mh_write。免闸门（不用 mh_skill 领票、不做语义查重），只保留内容精确去重；source 必填=写入方 agent 名。' + W_CATS,
    {
      content: z.string().min(1).max(20000).describe('领域业务内容正文（技术规范、验收口径、物料规格、图纸索引）'),
      source: z.string().min(1).max(100).describe('写入方 agent 名，如 workbuddy / reasonix'),
      category: z.string().max(40).default('technical').describe(W_CATS),
      tags: z.array(z.string()).default([]).describe('标签列表'),
      confidence: z.number().min(0).max(1).default(0.6),
      pinned: z.boolean().default(false).describe('关键事实钉住，免疫自动归档')
    },
    async (p) => {
      try {
        const a = ['work_write', '--content', p.content, '--source', p.source,
          '--category', p.category, '--tags', (p.tags || []).join(','),
          '--confidence', String(p.confidence)];
        if (p.pinned) a.push('--pinned');
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`工作区写入失败: ${e.message}`, true); }
    });

  s.tool('mh_w_search', '【领域池·检索】只在领域隔离池（layer=w）里搜，绝不混入通用记忆与提示词。🔴 碰某领域专有规范/验收/物料/图纸问题先来这里，用 mh_search 搜不到这些内容。',
    {
      query: z.string().min(1).max(2000).describe('要找什么领域专有内容'),
      category: z.string().max(40).optional().describe('限定二级分类：technical / acceptance / material / drawing'),
      tags: z.array(z.string()).default([]),
      top_k: z.number().min(1).max(50).default(10),
      max_chars: z.number().min(0).max(20000).default(0).describe('每条正文最多返回多少字，默认 0=不截断'),
      requester: z.string().max(100).optional()
    },
    async (p) => {
      try {
        const a = ['work_search', '--query', p.query, '--top_k', String(p.top_k),
          '--tags', (p.tags || []).join(','), '--requester', String(p.requester || 'mcp-client')];
        if (p.category) a.push('--category', p.category);
        const res = parseCore(await runCore(a));
        const mc = Number(p.max_chars === undefined ? 0 : p.max_chars) || 0;
        const rows = (res && (res.results || res.entries)) || [];
        if (mc > 0) {
          for (const r0 of rows) {
            const c = String((r0 && r0.content) || '');
            if (c.length > mc) {
              r0.content = c.slice(0, mc) + `…（已截 ${c.length} 字 → 前 ${mc} 字，全文用 mh_get(id=${r0.id})）`;
              r0.truncated = true;
            }
          }
        }
        return J(res);
      } catch (e) { return T(`工作区检索失败: ${e.message}`, true); }
    });

  s.tool('mh_w_list', '【领域池·目录】列出领域隔离池（layer=w）的二级分类与条目预览，按分类翻目录用。不传 category 返回全部分类统计 + 最近条目。',
    {
      category: z.string().max(40).optional().describe('只看某个二级分类：technical / acceptance / material / drawing'),
      top_k: z.number().min(1).max(200).default(50).describe('最多列多少条')
    },
    async (p) => {
      try {
        const a = ['work_list', '--top_k', String(p.top_k)];
        if (p.category) a.push('--category', p.category);
        return J(parseCore(await runCore(a)));
      } catch (e) { return T(`工作区目录读取失败: ${e.message}`, true); }
    });

  s.tool('mh_pr_random', '【wildcards·随机抽取】从本地 wildcards 素材库（SFW 人像/自拍整段提示词，5500+ 条）随机抽**一条完整提示词**，直接可当生图 prompt 用。🔴 任何生图/画图任务第一步必须先来这里取词（定向场景用 mh_pr_search 传 kind="img_char_sfw"，无特定要求就本工具抽签），拿到整段再按需加工，禁止从零手编 prompt。与经验记忆/提示词配方库三方隔离（不进库、不进任何检索）。',
    {
      file: z.string().max(100).optional().describe('词库文件名（_local/wildcards/ 下，如 img_char_sfw_portrait），不给则随机选一个')
    },
    async (p) => {
      try {
        const dir = join(__dirname, '_local', 'wildcards');
        if (!existsSync(dir)) return T('wildcards 目录不存在: ' + dir, true);
        const files = readdirSync(dir).filter(f => f.endsWith('.txt'));
        if (!files.length) return T('wildcards 目录为空', true);
        let file;
        if (p.file) {
          file = files.find(f => f === p.file || f === p.file + '.txt');
          if (!file) return T(`词库不存在: ${p.file}（现有: ${files.join(', ')}）`, true);
        } else {
          file = files[Math.floor(Math.random() * files.length)];
        }
        let lines = WC_CACHE.get(file);
        if (!lines) {
          lines = readFileSync(join(dir, file), 'utf8').split(/\r?\n/)
            .map(t => t.trim()).filter(t => t.length >= 20);
          WC_CACHE.set(file, lines);
        }
        if (!lines.length) return T(`词库为空: ${file}`, true);
        const idx = Math.floor(Math.random() * lines.length);
        return J({ ok: true, file, index: idx, total: lines.length, prompt: lines[idx] });
      } catch (e) { return T(`随机抽取失败: ${e.message}`, true); }
    });

  return s;
}

// ── 提醒每日飞书推送（2026-11-16 老大要求：到日子要主动响，不能只等对话）───────
// 复用现有保鲜线程的节奏：每 30 分钟扫一次 reminders（mem_core reminder_scan --channel feishu）。
// 当日去重在 reminder_notices 里管着（UNIQUE(提醒,通道,日期)）→ 实际每天只推一次，扫多了也无害。
// 推送通道 = scripts/lark_bot_send.py（WorkBuddy bot → 老大私聊），不动 agents-to-feishu。
function startReminderPush() {
  const TICK_MS = 30 * 60 * 1000;
  const run = async () => {
    try {
      const raw = await runCore(['reminder_scan', '--channel', 'feishu', '--agent', 'openmem-daily'], 120000);
      const d = JSON.parse(raw);
      if (d.count > 0 && d.fresh_count > 0) {
        console.error(`[openmem] 提醒推送: ${d.fresh_count} 条新到期已推飞书`);
      }
    } catch (e) {
      console.error(`[openmem] 提醒推送失败: ${String(e).slice(0, 200)}`);
    }
  };
  setTimeout(run, 2 * 60 * 1000);   // 启动 2 分钟后先扫一次
  const timer = setInterval(run, TICK_MS);
  if (timer.unref) timer.unref();
  console.error('[openmem] 提醒推送线程已启动（每 30 分钟扫，当日去重=每天最多推一次）');
}

// 预设工具保鲜（2026-09-11 第一档优化）：后台按 refresh_interval 自动刷新过期缓存，
// 解决"隔天第一次调用要现场重算、慢十几秒"的问题。只刷过期的，不浪费 LLM 调用。
function startToolRefresher() {
  const TICK_MS = 30 * 60 * 1000; // 每 30 分钟扫一次
  const run = async () => {
    try {
      const raw = await runCore(['tool_refresh', '--expired_only'], 900000);
      console.error(`[openmem] 预设工具保鲜: ${raw.trim().slice(0, 300)}`);
    } catch (e) {
      console.error(`[openmem] 预设工具保鲜失败: ${e.message}`);
    }
  };
  setTimeout(run, 60 * 1000);
  const timer = setInterval(run, TICK_MS);
  if (timer.unref) timer.unref();
  console.error('[openmem] 预设工具保鲜线程已启动（每 30 分钟检查过期）');
}

// ══ 媒体库内置路由（2026-11-30）═══════════════════════════
  // 与 /mcp 同端口、同进程：不需要新服务、不新开端口。
  //   GET  /media/<id>            → 直出原文件（支持 Range，视频可拖进度）
  //   GET  /media/<id>/meta       → 元数据 JSON
  //   GET  /media/                → 目录列表（?kind=image｜video&limit=）
  //   GET  /media/search?q=&kind= → 语义检索
  //   POST /media/upload          → 收文件：?title=&caption=&tags=&source=&own
  //                                 文件名走 ?name= 或 X-Filename 头；body 是原始字节
  //   DELETE /media/<id>          → 删条目（?purge=1 连文件删）
  async function handleMedia(req, res, urlObj) {
    const parts = urlObj.pathname.split('/').filter(Boolean); // ['media', ...]
    const sub = parts[1] || '';
    const MEDIA_ROOT = process.env.OPENMEM_MEDIA_DIR || join(__dirname, 'media_store');

    const json = (obj, code = 200) => {
      res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify(obj, null, 2));
    };

    // 直接读库拿元数据 + 落盘路径（用 Python 内核，保持单一口径）
    const coreGet = async (id) => parseCore(await runCore(['media_get', '--id', String(id)]));

    if (req.method === 'GET' && sub === '' ) {
      const kind = urlObj.searchParams.get('kind') || '';
      const limit = urlObj.searchParams.get('limit') || '50';
      const a = ['media_list', '--limit', limit];
      if (kind) a.push('--kind', kind);
      return json(parseCore(await runCore(a)));
    }

    if (req.method === 'GET' && sub === 'search') {
      const a = ['media_search',
        '--query', urlObj.searchParams.get('q') || '',
        '--top_k', urlObj.searchParams.get('top_k') || '10'];
      const kind = urlObj.searchParams.get('kind'); if (kind) a.push('--kind', kind);
      const tags = urlObj.searchParams.get('tags'); if (tags) a.push('--tags', tags);
      return json(parseCore(await runCore(a)));
    }

    if (req.method === 'DELETE' && sub) {
      const a = ['media_delete', '--id', sub];
      if (urlObj.searchParams.get('purge') === '1') a.push('--purge-file');
      return json(parseCore(await runCore(a)));
    }

    if (req.method === 'POST' && sub === 'upload') {
      // 原始字节直接进 body（不引 multipart 依赖）；上限由内核 OPENMEM_MEDIA_MAX_BYTES 把关
      const chunks = [];
      let total = 0;
      for await (const c of req) { total += c.length; chunks.push(c); }
      const buf = Buffer.concat(chunks);
      if (!buf.length) return json({ ok: false, error: '空 body' }, 400);

      const tmpDir = join(__dirname, '_local', 'media_tmp');
      if (!existsSync(tmpDir)) mkdirSync(tmpDir, { recursive: true });
      const rawName = (urlObj.searchParams.get('name') || req.headers['x-filename'] || 'upload.bin').toString();
      const safeName = rawName.replace(/[\\/:*?"<>|]/g, '_').slice(-120) || 'upload.bin';
      const tmp = join(tmpDir, `${randomUUID()}_${safeName}`);
      writeFileSync(tmp, buf);

      try {
        const a = ['media_put', '--file', tmp,
          '--source', urlObj.searchParams.get('source') || 'http-upload',
          '--title', urlObj.searchParams.get('title') || safeName,
          '--tags', urlObj.searchParams.get('tags') || ''];
        const cap = urlObj.searchParams.get('caption'); if (cap) a.push('--caption', cap);
        const own = urlObj.searchParams.get('owner'); if (own) a.push('--owner', own);
        const ent = urlObj.searchParams.get('entry_id'); if (ent) a.push('--entry-id', ent);
        if (urlObj.searchParams.get('force') === '1') a.push('--force');
        const r = parseCore(await runCore(a));
        if (r && r.asset) r.asset.url_full = `http://${req.headers.host || '127.0.0.1:3466'}${r.asset.url}`;
        return json(r, r.ok ? 200 : 400);
      } finally {
        try { unlinkSync(tmp); } catch {}
      }
    }

    // /media/<id>/page/<n> ：PDF 单页 PNG（发票预览）
    if (req.method === 'GET' && sub && parts[2] === 'page') {
      const page = parseInt(parts[3] || '1', 10) || 1;
      const dpi = urlObj.searchParams.get('dpi');
      const a = ['media_page', '--id', sub, '--page', String(page)];
      if (dpi) a.push('--dpi', dpi);
      let r;
      try { r = parseCore(await runCore(a, 120000)); } catch (e) { return json({ ok: false, error: e.message }, 500); }
      if (!r.ok) return json(r, 404);
      if (!existsSync(r.abs_path)) return json({ ok: false, error: '渲染结果缺失' }, 500);
      const buf = readFileSync(r.abs_path);
      res.writeHead(200, {
        'Content-Type': 'image/png',
        'Content-Length': String(buf.length),
        'Cache-Control': 'public, max-age=31536000, immutable',
      });
      return res.end(buf);
    }

    // /media/<id>/text ：PDF 抽出的全文
    if (req.method === 'GET' && sub && parts[2] === 'text') {
      let r;
      try { r = parseCore(await runCore(['media_text', '--id', sub], 60000)); }
      catch (e) { return json({ ok: false, error: e.message }, 500); }
      if (!r.ok) return json(r, 404);
      const wantRaw = urlObj.searchParams.get('raw') === '1';
      if (wantRaw) {
        res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8' });
        return res.end(r.text || '');
      }
      return json(r);
    }

    // /media/<id> 与 /media/<id>/meta
    if (req.method === 'GET' && sub) {
      const wantMeta = urlObj.pathname.endsWith('/meta');
      let r;
      try { r = await coreGet(sub); } catch (e) { return json({ ok: false, error: e.message }, 500); }
      if (!r.ok) return json(r, 404);
      const asset = r.asset;
      if (wantMeta) return json({ ok: true, asset, abs_path: r.abs_path });

      const filePath = r.abs_path;
      if (!filePath || !existsSync(filePath)) return json({ ok: false, error: '文件已不在磁盘上' }, 410);

      const stat = statSync(filePath);
      const size = stat.size;
      const range = req.headers.range;
      const baseHeaders = {
        'Content-Type': asset.mime || 'application/octet-stream',
        'Accept-Ranges': 'bytes',
        'Cache-Control': 'public, max-age=31536000, immutable',
        'Content-Disposition': `inline; filename*=UTF-8''${encodeURIComponent(asset.title || 'file')}`,
      };

      if (range) {
        const m = /bytes=(\d*)-(\d*)/.exec(range);
        if (m) {
          let start = m[1] ? parseInt(m[1], 10) : 0;
          let end = m[2] ? parseInt(m[2], 10) : size - 1;
          if (isNaN(start) || start < 0) start = 0;
          if (isNaN(end) || end >= size) end = size - 1;
          if (start > end) {
            res.writeHead(416, { 'Content-Range': `bytes */${size}` });
            return res.end();
          }
          res.writeHead(206, {
            ...baseHeaders,
            'Content-Range': `bytes ${start}-${end}/${size}`,
            'Content-Length': String(end - start + 1),
          });
          return createReadStream(filePath, { start, end }).pipe(res);
        }
      }

      res.writeHead(200, { ...baseHeaders, 'Content-Length': String(size) });
      return createReadStream(filePath).pipe(res);
    }

    return json({ ok: false, error: 'unknown media endpoint' }, 404);
  }

function startMailIdleWatcher() {
  if (!existsSync(MAIL_IDLE_SCRIPT)) return;
  let child = null;
  let stopping = false;
  let backoffMs = 5000;
  let restartTimer = null;

  const scheduleRestart = (reason) => {
    if (stopping || restartTimer) return;
    console.error(`[openmem] mail-idle ${reason}，${Math.round(backoffMs / 1000)}s 后重启`);
    restartTimer = setTimeout(() => {
      restartTimer = null;
      launch();
    }, backoffMs);
    backoffMs = Math.min(backoffMs * 2, 60000);
  };

  const launch = () => {
    if (stopping) return;
    const startedAt = Date.now();
    try {
      child = spawn(PYTHON, [MAIL_IDLE_SCRIPT], {
        cwd: __dirname,
        windowsHide: true,
        env: { ...process.env, PYTHONUTF8: '1' }
      });
    } catch (e) {
      scheduleRestart(`spawn异常(${e.message})`);
      return;
    }
    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', d => process.stderr.write(d));
    child.stderr.on('data', d => process.stderr.write(d));
    child.on('error', err => {
      scheduleRestart(`进程错误(${err.message})`);
    });
    child.on('exit', code => {
      if (Date.now() - startedAt > 30000) backoffMs = 5000;
      scheduleRestart(`退出(${code})`);
    });
  };
  const cleanup = () => {
    stopping = true;
    if (restartTimer) { clearTimeout(restartTimer); restartTimer = null; }
    if (child && !child.killed) {
      try { child.kill(); } catch {}
    }
  };
  process.on('exit', cleanup);
  process.on('SIGINT', () => { cleanup(); process.exit(0); });
  process.on('SIGTERM', () => { cleanup(); process.exit(0); });
  launch();
}

async function main() {
  startToolRefresher();
  startReminderPush();
  if (HTTP_PORT) {
    startMailIdleWatcher();
    // ===== 有 session 支持（2026-09-30：openclaw 2026.9.7 的 MCP client 要求 initialize 返回
    // Mcp-Session-Id，无状态模式会让它 initialize 永远"未完成"而超时。codex/claude/reasonix
    // 对无状态兼容所以一直没事。改法：带 session id 的请求路由到注册表中的持久实例；不带 id 的
    // 请求保持原有 per-request 新建实例行为 —— 老客户端零影响。30 分钟无活动清理。=====）
    const sessions = new Map(); // sessionId -> { server, transport, lastSeen }
    setInterval(() => {
      const now = Date.now();
      for (const [sid, s] of sessions) {
        if (now - s.lastSeen > 30 * 60 * 1000) {
          sessions.delete(sid);
          try { s.transport.close(); } catch {}
          try { s.server.close(); } catch {}
        }
      }
    }, 10 * 60 * 1000);

    const httpServer = createServer(async (req, res) => {
      try {
        if (req.headers.host) lastRequestHost = req.headers.host;
        res.setHeader('Access-Control-Allow-Origin', '*');
        res.setHeader('Access-Control-Allow-Methods', 'POST, GET, OPTIONS, DELETE');
        res.setHeader('Access-Control-Allow-Headers', 'Content-Type, Mcp-Session-Id, MCP-Protocol-Version');
        if (req.method === 'OPTIONS') { res.writeHead(204); res.end(); return; }
        // 内置媒体库：/media/* 与 /mcp 同端口同进程（2026-11-30）
        if (req.url === '/media' || req.url.startsWith('/media/') || req.url.startsWith('/media?')) {
          const u = new URL(req.url, 'http://localhost');
          try { await handleMedia(req, res, u); }
          catch (e) {
            console.error('[media] 处理失败', e);
            try { res.writeHead(500, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ ok: false, error: e.message })); } catch {}
          }
          return;
        }
        if (req.url !== '/mcp' && !req.url.startsWith('/mcp/')) {
          res.writeHead(404, { 'Content-Type': 'text/plain' });
          res.end('Not Found. Use POST /mcp or /media/*'); return;
        }

      const sid = req.headers['mcp-session-id'];
      console.error(`[http] ${req.method} sid=${sid || '-'} url=${req.url}`);

      // GET 无 session id：openclaw 2026.9.x 的客户端先 GET 开 SSE 流再 initialize，
      // 有状态 transport 对无 id GET 直接 400。openmem 无服务端推送需求 → 返回合法空 SSE 保活流。
      if (req.method === 'GET' && !sid) {
        res.writeHead(200, {
          'Content-Type': 'text/event-stream',
          'Cache-Control': 'no-cache, no-transform',
          'Connection': 'keep-alive',
        });
        res.write(': openmem keep-alive (no session; POST /mcp to initialize)\n\n');
        const keepalive = setInterval(() => {
          try { res.write(': ka\n\n'); } catch {}
        }, 25000);
        req.on('close', () => { clearInterval(keepalive); try { res.end(); } catch {} });
        return;
      }

      // 带 session id 且注册表命中 → 复用持久实例
      if (sid && sessions.has(sid)) {
        const s = sessions.get(sid);
        s.lastSeen = Date.now();
        let body;
        try { body = await readBodyText(req); }
        catch (e) {
          try { res.writeHead(400, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32700, message: 'Invalid request body: ' + e.message } })); } catch {}
          return;
        }
        let pb;
        try { pb = JSON.parse(body); } catch { pb = undefined; }
        patchAcceptHeader(req);
        await s.transport.handleRequest(req, res, pb);
        return;
      }
      // 带 id 但未命中（TTL 过期/服务重启）：不再返回 404，改为现场新建实例按无状态处理。
      // openmem 工具本身不依赖会话状态，客户端用旧 sid 也能直接成功，无需重连 → 根除 Session not found。
      // 内部 30 分钟空闲清理仍照常运行（防句柄泄漏），但被清理后请求照样能 served，用户侧不再感知"断开"。
      if (sid) {
        console.error(`[http] sid=${sid} 未命中（已过期/重启），按无状态现场处理（兜底防 Session not found）`);
        // 不 return，落到下方「无 session id」分支新建实例处理
      }

      // 无 session id → 按请求类型分流（2026-09-30 修复回归）：
      // ① initialize 请求 → 有 session 模式（openclaw 2026.9.x 需要 initialize 返回 session id）
      // ② 其他请求 → 无状态模式（原行为：WorkBuddy/codex/claude/reasonix 等客户端每次裸调
      //    tools/call 不带 sid，无状态 transport 跳过初始化检查直接处理。若也走有 session
      //    模式，新建 server 未 initialize 就收 tools/call 会报 "Server not initialized"）
      let body;
      try { body = await readBodyText(req); }
      catch (e) {
        try { res.writeHead(400, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32700, message: 'Invalid request body: ' + e.message } })); } catch {}
        return;
      }
      let parsedBody;
      try { parsedBody = JSON.parse(body); } catch { parsedBody = undefined; }

      const isInitialize = parsedBody && parsedBody.method === 'initialize';
      const requestServer = createOpenmemServer();
      // 响应格式尊重客户端原始 Accept：只声明 application/json 的客户端（如 openclaw 2026.9.7）
      // 用 JSON 回（enableJsonResponse），声明了 text/event-stream 的走默认 SSE 回。
      const rawAccept = getRawAccept(req);
      const wantJson = rawAccept.includes('application/json') && !rawAccept.includes('text/event-stream');
      let transport;
      if (isInitialize) {
        transport = new StreamableHTTPServerTransport({
          sessionIdGenerator: () => randomUUID(),
          enableJsonResponse: wantJson,
          onsessioninitialized: (newSid) => {
            sessions.set(newSid, { server: requestServer, transport, lastSeen: Date.now() });
          },
          onsessionclosed: (closedSid) => {
            sessions.delete(closedSid);
          },
        });
      } else {
        // 无状态：原行为原样保留，用完即弃防句柄泄漏
        transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined });
        res.on('close', () => {
          try { transport.close(); } catch {}
          try { requestServer.close(); } catch {}
        });
      }
      await requestServer.connect(transport);

      patchAcceptHeader(req);
      await transport.handleRequest(req, res, parsedBody);
      } catch (e) {
        console.error('[http] 未捕获异常:', e);
        if (!res.headersSent) {
          try { res.writeHead(500, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ ok: false, error: 'internal error' })); } catch {}
        }
      }
    });

    // 读取客户端原始 Accept（patchAcceptHeader 改写 headers 前先取）
    function getRawAccept(req) {
      let raw = '';
      const h = req.rawHeaders;
      for (let i = 0; i < h.length; i += 2) {
        if (h[i].toLowerCase() === 'accept') raw += (raw ? ',' : '') + h[i + 1];
      }
      return raw.toLowerCase();
    }

    // 补全 Accept header（防 SDK 对缺 text/event-stream 的请求回 406；响应格式由 enableJsonResponse 决定）
    function patchAcceptHeader(req) {
      const origRawHeaders = req.rawHeaders;
      const hasAccept = origRawHeaders.some((h, i) => i % 2 === 0 && h.toLowerCase() === 'accept');
      const acceptVals = origRawHeaders.filter((h, i) => i % 2 === 1).join(',');
      if (!hasAccept || !acceptVals.includes('text/event-stream') || !acceptVals.includes('application/json')) {
        Object.defineProperty(req, 'rawHeaders', {
          get() {
            const filtered = [];
            for (let i = 0; i < origRawHeaders.length; i += 2) {
              if (origRawHeaders[i].toLowerCase() === 'accept') continue;
              filtered.push(origRawHeaders[i], origRawHeaders[i + 1]);
            }
            filtered.push('Accept', 'application/json, text/event-stream');
            return filtered;
          }, configurable: true
        });
      }
    }

    httpServer.listen(HTTP_PORT, '0.0.0.0', () => {
      console.error(`[openmem] HTTP 模式启动: http://0.0.0.0:${HTTP_PORT}/mcp（session 支持已启用）`);
    });
  } else {
    const transport = new StdioServerTransport();
    await createOpenmemServer().connect(transport);
    console.error('[openmem] stdio 模式启动');
  }
}

main().catch(e => { console.error('[openmem fatal]', e); process.exit(1); });
