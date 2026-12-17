/**
 * openmem 临时外链分享服务（1 小时自动失效）
 * - 对外只暴露 /s/<token>，URL 里没有 .pdf 后缀，浏览器/下载器不会自动抓取
 * - /s/<token>        → 预览页（PDF 用 iframe 内嵌，图片用 img）
 * - /s/<token>/v      → 原始字节，Content-Disposition: inline（预览，不下载）
 * - /s/<token>/dl     → 原始字节，attachment（要下载时才走这里）
 * - 过期后 410，并把临时文件删掉
 * 只绑 tailnet / 本机，不对外直连。
 */
const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { execFile } = require('child_process');

const PORT = Number(process.env.OPENMEM_SHARE_PORT || 18955);
const HOST = process.env.OPENMEM_SHARE_HOST || '0.0.0.0';
const ROOT = process.env.OPENMEM_SHARE_DIR || path.join(__dirname, 'share_store');
const OPENMEM_DIR = path.resolve(__dirname, '..');
const CORE_PY = path.join(OPENMEM_DIR, 'mem_core.py');
const PYTHON_BIN = process.env.OPENMEM_PYTHON || 'C:\\Users\\oadan\\AppData\\Local\\Programs\\Python\\Python312\\python.exe';
const IDLE_EXIT_MS = 10 * 60 * 1000;

fs.mkdirSync(ROOT, { recursive: true });

const MIME = {
  '.pdf': 'application/pdf',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.gif': 'image/gif',
  '.txt': 'text/plain; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.zip': 'application/zip',
  '.mp4': 'video/mp4',
  '.wav': 'audio/wav',
  '.mp3': 'audio/mpeg',
  '.m4a': 'audio/mp4',
  '.ogg': 'audio/ogg'
};

function metaPath(token) {
  return path.join(ROOT, token + '.json');
}

const tokenLocks = new Map();
function withTokenLock(token, fn) {
  const prev = tokenLocks.get(token) || Promise.resolve();
  const next = prev.then(() => fn(), () => fn());
  const tracked = next.finally(() => {
    if (tokenLocks.get(token) === tracked) tokenLocks.delete(token);
  });
  tokenLocks.set(token, tracked);
  return tracked;
}

function writeMetaAtomic(token, m) {
  const tmp = metaPath(token) + '.tmp.' + process.pid;
  fs.writeFileSync(tmp, JSON.stringify(m, null, 2), 'utf8');
  fs.renameSync(tmp, metaPath(token));
}

function readMeta(token) {
  try {
    const m = JSON.parse(fs.readFileSync(metaPath(token), 'utf8'));
    if (!m || typeof m.file !== 'string') return null;
    return m;
  } catch (e) {
    return null;
  }
}

function alive(m) {
  try {
    return Boolean(m && Date.now() < Number(m.expiresAt || 0) && fs.existsSync(m.file));
  } catch {
    return false;
  }
}

function purge(m) {
  try { if (m && m.file && m.file !== metaPath(m.token)) fs.unlinkSync(m.file); } catch (e) {}
  try { if (m && m.token) fs.unlinkSync(metaPath(m.token)); } catch (e) {}
}

function sweep() {
  let active = 0;
  let entries = [];
  try { entries = fs.readdirSync(ROOT); } catch (e) { return 0; }
  const now = Date.now();
  for (const name of entries) {
    if (!name.endsWith('.json') || name.includes('.tmp.')) continue;
    const token = name.slice(0, -5);
    const m = readMeta(token);
    if (!m) {
      // 刚创建 <5s 的文件可能是并发写入中，避免误删
      try {
        const st = fs.statSync(metaPath(token));
        if (now - st.mtimeMs < 5000) continue;
        fs.unlinkSync(metaPath(token));
      } catch (e) {}
      continue;
    }
    if (alive(m)) { active++; continue; }
    purge(m);
  }
  return active;
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

function remainText(ms) {
  const min = Math.max(0, Math.round(ms / 60000));
  if (min >= 60) return Math.floor(min / 60) + ' 小时 ' + (min % 60) + ' 分钟';
  return min + ' 分钟';
}

function challengePageHtml(m, token) {
  return '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
    + '<meta name="viewport" content="width=device-width,initial-scale=1">'
    + '<meta name="robots" content="noindex,nofollow">'
    + '<title>' + esc(m.title || '机密信息（口令解锁）') + '</title>'
    + '<style>'
    + '*{box-sizing:border-box}'
    + 'html,body{margin:0;min-height:100vh;background:#0f1117;color:#e2e8f0;font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;display:flex;align-items:center;justify-content:center;padding:20px}'
    + '.card{width:100%;max-width:540px;background:#161b26;border:1px solid #262f40;border-radius:16px;padding:26px 24px;box-shadow:0 14px 40px rgba(0,0,0,.5)}'
    + '.badge{display:inline-block;padding:3px 10px;border-radius:999px;background:rgba(56,189,248,.14);border:1px solid rgba(56,189,248,.32);color:#7dd3fc;font-size:12px;font-weight:600;margin-bottom:12px}'
    + 'h1{margin:0 0 8px;font-size:19px;color:#f8fafc;word-break:break-word}'
    + '.sub{font-size:13px;color:#94a3b8;margin-bottom:18px}'
    + '.inp{width:100%;padding:12px 14px;border-radius:10px;border:1px solid #334155;background:#0f131c;color:#f8fafc;font-size:15px;margin-bottom:12px;outline:none}'
    + '.inp:focus{border-color:#3b82f6}'
    + '.btn{width:100%;padding:12px 18px;border:0;border-radius:10px;background:linear-gradient(135deg,#2563eb,#4f46e5);color:#fff;font-size:15px;font-weight:600;cursor:pointer}'
    + '.btn:hover{filter:brightness(1.1)}'
    + '.btn:disabled{opacity:.6;cursor:wait}'
    + '.err{color:#f87171;font-size:13px;margin-top:10px;display:none}'
    + '.secret-box{display:none;margin-top:6px}'
    + '.row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 14px;background:#0f131c;border:1px solid #252e40;border-radius:10px;margin-bottom:10px}'
    + '.row-txt{font-family:ui-monospace,Consolas,monospace;font-size:14px;color:#f1f5f9;word-break:break-all;user-select:all}'
    + '.cp{flex-shrink:0;padding:4px 12px;border-radius:6px;border:1px solid #334155;background:#1e293b;color:#7dd3fc;font-size:12px;cursor:pointer}'
    + '.cp:hover{background:#334155}'
    + '.burned-tip{margin-top:14px;padding:10px 12px;border-radius:8px;background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.3);color:#fca5a5;font-size:12px;text-align:center}'
    + '</style></head><body>'
    + '<div class="card">'
    + '<div class="badge">零聊天留痕 · 阅后即焚</div>'
    + '<h1>' + esc(m.title || '机密信息') + '</h1>'
    + '<div class="sub" id="sub">请输入访问密码解锁（剩余有效期 ' + remainText(Number(m.expiresAt) - Date.now()) + '，解锁 1 次后即销毁）</div>'
    + '<form id="frm" onsubmit="return doUnlock(event)">'
    + '<input class="inp" id="pwd" type="password" placeholder="输入访问密码" autocomplete="off" autofocus required>'
    + '<button class="btn" id="unlockBtn" type="submit">验证密码并查看（看后立即销毁）</button>'
    + '</form>'
    + '<div class="err" id="err"></div>'
    + '<div class="secret-box" id="secretBox"></div>'
    + '</div>'
    + '<script>'
    + 'async function doUnlock(e){e.preventDefault();'
    + 'var b=document.getElementById("unlockBtn"),p=document.getElementById("pwd").value,err=document.getElementById("err");'
    + 'err.style.display="none";b.disabled=true;b.innerText="正在校验并解密...";'
    + 'try{var r=await fetch("/s/' + token + '/unlock",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({passphrase:p})});'
    + 'var d=await r.json().catch(()=>({}));'
    + 'if(!r.ok){if(r.status===410){document.getElementById("frm").style.display="none";document.getElementById("sub").innerText="该链接已销毁或已过期";return;}'
    + 'b.disabled=false;b.innerText="验证密码并查看（看后立即销毁）";err.textContent=d.error||"密码错误";err.style.display="block";return;}'
    + 'document.getElementById("frm").style.display="none";document.getElementById("sub").innerText="已解锁查看（该一次性链接已彻底销毁）";'
    + 'var box=document.getElementById("secretBox");box.style.display="block";'
    + 'd.content.split(/\\r?\\n/).forEach(function(line){if(!line.trim())return;'
    + 'var row=document.createElement("div");row.className="row";'
    + 'var sp=document.createElement("span");sp.className="row-txt";sp.textContent=line;'
    + 'var cpVal=line;var m=line.match(/^[^：:]+[：:]\\s*(.+)$/);if(m&&!line.startsWith("网址")&&!line.startsWith("http"))cpVal=m[1];'
    + 'var bt=document.createElement("button");bt.className="cp";bt.type="button";bt.textContent="复制";'
    + 'bt.onclick=function(){navigator.clipboard.writeText(cpVal).then(function(){bt.textContent="已复制";setTimeout(function(){bt.textContent="复制";},1500);});};'
    + 'row.appendChild(sp);row.appendChild(bt);box.appendChild(row);});'
    + 'var tip=document.createElement("div");tip.className="burned-tip";tip.textContent="⚠️ 一次性链接已物理销毁，关闭或刷新本页后将无法再次打开。";box.appendChild(tip);'
    + '}catch(ex){b.disabled=false;b.innerText="验证密码并查看（看后立即销毁）";err.textContent="网络异常";err.style.display="block";}}'
    + '</script></body></html>';
}

function burnPageHtml(m, token) {
  return '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
    + '<meta name="viewport" content="width=device-width,initial-scale=1">'
    + '<meta name="robots" content="noindex,nofollow">'
    + '<title>' + esc(m.title || '机密信息（阅后即焚）') + '</title>'
    + '<style>'
    + '*{box-sizing:border-box}'
    + 'html,body{margin:0;min-height:100vh;background:#0f1117;color:#e2e8f0;font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;display:flex;align-items:center;justify-content:center;padding:20px}'
    + '.card{width:100%;max-width:540px;background:#161b26;border:1px solid #262f40;border-radius:16px;padding:26px 24px;box-shadow:0 14px 40px rgba(0,0,0,.5)}'
    + '.badge{display:inline-block;padding:3px 10px;border-radius:999px;background:rgba(245,158,11,.14);border:1px solid rgba(245,158,11,.32);color:#fbbf24;font-size:12px;font-weight:600;margin-bottom:12px}'
    + 'h1{margin:0 0 8px;font-size:19px;color:#f8fafc;word-break:break-word}'
    + '.sub{font-size:13px;color:#94a3b8;margin-bottom:20px}'
    + '.btn{width:100%;padding:12px 18px;border:0;border-radius:10px;background:linear-gradient(135deg,#2563eb,#4f46e5);color:#fff;font-size:15px;font-weight:600;cursor:pointer}'
    + '.btn:hover{filter:brightness(1.1)}'
    + '.btn:disabled{opacity:.6;cursor:wait}'
    + '.secret-box{display:none;margin-top:6px}'
    + '.row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 14px;background:#0f131c;border:1px solid #252e40;border-radius:10px;margin-bottom:10px}'
    + '.row-txt{font-family:ui-monospace,Consolas,monospace;font-size:14px;color:#f1f5f9;word-break:break-all;user-select:all}'
    + '.cp{flex-shrink:0;padding:4px 12px;border-radius:6px;border:1px solid #334155;background:#1e293b;color:#7dd3fc;font-size:12px;cursor:pointer}'
    + '.cp:hover{background:#334155}'
    + '.burned-tip{margin-top:14px;padding:10px 12px;border-radius:8px;background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.3);color:#fca5a5;font-size:12px;text-align:center}'
    + '</style></head><body>'
    + '<div class="card">'
    + '<div class="badge">阅后即焚 · 仅可解锁 1 次</div>'
    + '<h1>' + esc(m.title || '机密信息') + '</h1>'
    + '<div class="sub" id="sub">未点解锁前链接不会失效（有效期还剩 ' + remainText(Number(m.expiresAt) - Date.now()) + '）</div>'
    + '<button class="btn" id="unlockBtn" onclick="unlock()">点击解锁查看（看后立即从服务器销毁）</button>'
    + '<div class="secret-box" id="secretBox"></div>'
    + '</div>'
    + '<script>'
    + 'async function unlock(){'
    + 'var b=document.getElementById("unlockBtn");b.disabled=true;b.innerText="正在解密并销毁...";'
    + 'try{var r=await fetch("/s/' + token + '/burn",{method:"POST"});'
    + 'if(!r.ok){document.getElementById("sub").innerText="该链接已销毁或已过期";b.style.display="none";return;}'
    + 'var d=await r.json();b.style.display="none";document.getElementById("sub").innerText="已解锁查看（服务器端已物理销毁）";'
    + 'var box=document.getElementById("secretBox");box.style.display="block";'
    + 'd.content.split(/\\r?\\n/).forEach(function(line){if(!line.trim())return;'
    + 'var row=document.createElement("div");row.className="row";'
    + 'var sp=document.createElement("span");sp.className="row-txt";sp.textContent=line;'
    + 'var cpVal=line;var m=line.match(/^[^：:]+[：:]\\s*(.+)$/);if(m&&!line.startsWith("网址")&&!line.startsWith("http"))cpVal=m[1];'
    + 'var bt=document.createElement("button");bt.className="cp";bt.textContent="复制";'
    + 'bt.onclick=function(){navigator.clipboard.writeText(cpVal).then(function(){bt.textContent="已复制";setTimeout(function(){bt.textContent="复制";},1500);});};'
    + 'row.appendChild(sp);row.appendChild(bt);box.appendChild(row);});'
    + 'var tip=document.createElement("div");tip.className="burned-tip";tip.textContent="⚠️ 服务端文件已彻底删除，关闭或刷新本页后将无法再次打开。";box.appendChild(tip);'
    + '}catch(e){b.disabled=false;b.innerText="网络错误，点击重试";}}'
    + '</script></body></html>';
}

function pageHtml(m, token) {
  const ext = path.extname(m.file).toLowerCase();
  const isPdf = ext === '.pdf';
  const isHtml = ext === '.html' || ext === '.htm';
  const isTxt = ext === '.txt';
  const isImg = ['.png', '.jpg', '.jpeg', '.webp', '.gif'].includes(ext);
  const isAudio = ['.wav', '.mp3', '.m4a', '.ogg'].includes(ext);
  const isVideo = ['.mp4'].includes(ext);
  const raw = '/s/' + token + '/v';
  let body;
  if (isAudio) {
    // 音频直接在页面里给播放器，手机/电脑都能直接点开听
    body = '<div style="padding:24px 16px;text-align:center">'
      + '<audio controls preload="auto" style="width:min(720px,100%)" src="' + raw + '"></audio>'
      + '<p style="color:#8b93a7;font-size:12px;margin-top:14px">如果播放器不出现，点右上「新窗口打开」或「下载原件」</p>'
      + '</div>';
  } else if (isVideo) {
    body = '<div style="text-align:center"><video controls preload="metadata" style="max-width:100%;max-height:calc(100vh - 132px)" src="' + raw + '"></video></div>';
  } else if (isPdf) {
    body = '<iframe src="' + raw + '#view=FitH" style="width:100%;height:calc(100vh - 132px);border:0"></iframe>';
  } else if (isHtml) {
    body = '<iframe sandbox="allow-same-origin allow-scripts allow-popups allow-popups-to-escape-sandbox" src="' + raw + '" style="width:100%;height:calc(100vh - 64px);border:0;background:#0f1117"></iframe>';
  } else if (isTxt) {
    body = '<iframe src="' + raw + '" style="width:100%;height:calc(100vh - 64px);border:0;background:#ffffff"></iframe>';
  } else if (isImg) {
    body = '<div style="text-align:center"><img src="' + raw + '" style="max-width:100%;max-height:calc(100vh - 132px)"></div>';
  } else {
    body = '<p style="text-align:center;color:#8b93a7">此文件类型不支持在线预览，请点下方按钮下载。</p>';
  }
  return '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
    + '<meta name="viewport" content="width=device-width,initial-scale=1">'
    + '<meta name="robots" content="noindex,nofollow">'
    + '<title>' + esc(m.title || m.name || '文件预览') + '</title>'
    + '<style>'
    + 'html,body{margin:0;background:#0f1117;color:#e6e9f0;font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}'
    + '.bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;padding:10px 16px;border-bottom:1px solid #232834;background:#151922}'
    + '.bar b{font-size:14px;font-weight:600}'
    + '.bar span{color:#8b93a7;font-size:12px}'
    + '.bar a{color:#7dd3fc;text-decoration:none;font-size:13px;border:1px solid #2a3342;border-radius:6px;padding:4px 10px}'
    + '</style></head><body>'
    + '<div class="bar"><div><b>' + esc(m.title || m.name) + '</b><br><span>链接 ' + remainText(Number(m.expiresAt) - Date.now()) + '后失效</span></div>'
    + '<div><a href="' + raw + '" target="_blank">新窗口打开</a> <a href="/s/' + token + '/dl">下载原件</a></div></div>'
    + body
    + '</body></html>';
}

function gone(res) {
  res.writeHead(410, { 'Content-Type': 'text/html; charset=utf-8' });
  res.end('<!DOCTYPE html><meta charset="utf-8"><body style="background:#0f1117;color:#e6e9f0;font:15px -apple-system,\'Segoe UI\',sans-serif;text-align:center;padding:80px 20px">'
    + '<h2 style="font-weight:600">链接已失效</h2><p style="color:#8b93a7">该分享已过期，文件已删除。</p></body>');
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://x');
  const parts = url.pathname.split('/').filter(Boolean);
  if (parts[0] === 'healthz') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    return res.end(JSON.stringify({ ok: true, active: sweep() || 0 }));
  }
  if (parts[0] !== 's' || parts.length < 2) {
    res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
    return res.end('not found');
  }
  const token = parts[1].replace(/[^a-zA-Z0-9_-]/g, '');
  const m = readMeta(token);
  if (!alive(m)) { if (m) purge(m); return gone(res); }

  const action = parts[2] || '';

  if (m.burnChallenge) {
    if (req.method === 'POST' && action === 'unlock') {
      let rawBody = '';
      req.on('data', chunk => { if (rawBody.length < 4096) rawBody += chunk; });
      req.on('end', () => {
        let pass = '';
        try { pass = String((JSON.parse(rawBody || '{}') || {}).passphrase || ''); } catch {}
        if (!pass) {
          res.writeHead(400, { 'Content-Type': 'application/json; charset=utf-8' });
          return res.end(JSON.stringify({ ok: false, error: '请输入访问密码' }));
        }
        withTokenLock(token, () => new Promise(resolve => {
          const curM = readMeta(token);
          if (!alive(curM)) {
            if (curM) purge(curM);
            res.writeHead(410, { 'Content-Type': 'application/json; charset=utf-8' });
            res.end(JSON.stringify({ ok: false, error: '该链接已销毁或已过期' }));
            return resolve();
          }
          execFile(PYTHON_BIN, [CORE_PY, 'vault_get', '--key', curM.vaultKey, '--passphrase', pass, '--raw'], {
            cwd: OPENMEM_DIR, windowsHide: true, timeout: 15000, env: { ...process.env, PYTHONUTF8: '1' }
          }, (err, stdout) => {
            let parsed = null;
            try { parsed = JSON.parse(stdout || '{}'); } catch {}
            if (!err && parsed && parsed.ok && typeof parsed.secret === 'string') {
              purge(curM);
              res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex' });
              res.end(JSON.stringify({ ok: true, content: parsed.secret }));
              return resolve();
            }
            const left = Math.max(0, Number(curM.triesLeft || 5) - 1);
            if (left <= 0) {
              purge(curM);
              res.writeHead(410, { 'Content-Type': 'application/json; charset=utf-8' });
              res.end(JSON.stringify({ ok: false, error: '密码连续错误次数过多，链接已自动销毁' }));
              return resolve();
            }
            curM.triesLeft = left;
            try { writeMetaAtomic(token, curM); } catch {}
            res.writeHead(401, { 'Content-Type': 'application/json; charset=utf-8' });
            res.end(JSON.stringify({ ok: false, error: `访问密码错误（还可尝试 ${left} 次）` }));
            return resolve();
          });
        }));
      });
      return;
    }
    if ((req.method === 'GET' || req.method === 'HEAD') && !action) {
      const html = challengePageHtml(m, token);
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex' });
      return res.end(req.method === 'HEAD' ? '' : html);
    }
    res.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8' });
    return res.end('challenge protected');
  }

  if (m.burnAfterRead) {
    if (req.method === 'POST' && action === 'burn') {
      withTokenLock(token, () => {
        const curM = readMeta(token);
        if (!alive(curM)) {
          if (curM) purge(curM);
          res.writeHead(410, { 'Content-Type': 'application/json; charset=utf-8' });
          return res.end(JSON.stringify({ ok: false, error: '该链接已销毁或已过期' }));
        }
        let content = '';
        try { content = fs.readFileSync(curM.file, 'utf8'); } catch {
          purge(curM);
          res.writeHead(410, { 'Content-Type': 'application/json; charset=utf-8' });
          return res.end(JSON.stringify({ ok: false, error: '该链接已销毁或已过期' }));
        }
        purge(curM);
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex' });
        return res.end(JSON.stringify({ ok: true, content }));
      });
      return;
    }
    if ((req.method === 'GET' || req.method === 'HEAD') && !action) {
      const html = burnPageHtml(m, token);
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex' });
      return res.end(req.method === 'HEAD' ? '' : html);
    }
    res.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8' });
    return res.end('burn-after-read protected');
  }

  if (req.method !== 'GET' && req.method !== 'HEAD') {
    res.writeHead(405); return res.end();
  }

  if (!action) {
    const html = pageHtml(m, token);
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex' });
    return res.end(html);
  }

  if (action !== 'v' && action !== 'dl') {
    res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
    return res.end('not found');
  }

  const ext = path.extname(m.file).toLowerCase();
  const type = MIME[ext] || 'application/octet-stream';
  let stat;
  try {
    stat = fs.statSync(m.file);
  } catch (e) {
    purge(m);
    return gone(res);
  }
  const disposition = (action === 'dl' ? 'attachment' : 'inline') + '; filename*=UTF-8\'\'' + encodeURIComponent(m.name || 'file');

  const headers = {
    'Content-Type': type,
    'Content-Length': String(stat.size),
    'Content-Disposition': disposition,
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'X-Robots-Tag': 'noindex'
  };

  const pipeSafe = (opts) => {
    const stream = fs.createReadStream(m.file, opts);
    stream.on('error', () => {
      if (!res.headersSent) gone(res);
      else res.destroy();
    });
    stream.pipe(res);
  };

  const range = req.headers.range;
  if (range && action === 'v') {
    const mt = /bytes=(\d*)-(\d*)/.exec(range);
    if (mt) {
      let start = mt[1] ? parseInt(mt[1], 10) : 0;
      let end = mt[2] ? parseInt(mt[2], 10) : stat.size - 1;
      if (start <= end && start < stat.size) {
        end = Math.min(end, stat.size - 1);
        res.writeHead(206, Object.assign({}, headers, {
          'Content-Length': String(end - start + 1),
          'Content-Range': 'bytes ' + start + '-' + end + '/' + stat.size,
          'Accept-Ranges': 'bytes'
        }));
        if (req.method === 'HEAD') return res.end();
        return pipeSafe({ start, end });
      }
    }
  }

  headers['Accept-Ranges'] = 'bytes';
  res.writeHead(200, headers);
  if (req.method === 'HEAD') return res.end();
  pipeSafe();
});

server.listen(PORT, HOST, () => {
  console.log('[share] listening ' + HOST + ':' + PORT + ' root=' + ROOT);
});

sweep();
let idleSince = Date.now();
setInterval(() => {
  const active = sweep() || 0;
  if (active === 0) {
    if (Date.now() - idleSince > IDLE_EXIT_MS) {
      console.log('[share] no active shares, exiting');
      process.exit(0);
    }
  } else {
    idleSince = Date.now();
  }
}, 30000).unref();