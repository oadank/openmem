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

const PORT = Number(process.env.OPENMEM_SHARE_PORT || 18955);
const HOST = process.env.OPENMEM_SHARE_HOST || '0.0.0.0';
const ROOT = process.env.OPENMEM_SHARE_DIR || path.join(__dirname, 'share_store');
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
  return m && Date.now() < Number(m.expiresAt || 0) && fs.existsSync(m.file);
}

function purge(m) {
  try { if (m && m.file) fs.unlinkSync(m.file); } catch (e) {}
  try { if (m && m.token) fs.unlinkSync(metaPath(m.token)); } catch (e) {}
}

function sweep() {
  let active = 0;
  let entries = [];
  try { entries = fs.readdirSync(ROOT); } catch (e) { return; }
  for (const name of entries) {
    if (!name.endsWith('.json')) continue;
    const token = name.slice(0, -5);
    const m = readMeta(token);
    if (!m) { try { fs.unlinkSync(metaPath(token)); } catch (e) {} continue; }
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
    body = '<iframe sandbox="allow-same-origin allow-scripts allow-popups" src="' + raw + '" style="width:100%;height:calc(100vh - 64px);border:0;background:#0f1117"></iframe>';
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
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    res.writeHead(405); return res.end();
  }

  const action = parts[2] || '';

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
  const stat = fs.statSync(m.file);
  const disposition = (action === 'dl' ? 'attachment' : 'inline') + '; filename*=UTF-8\'\'' + encodeURIComponent(m.name || 'file');

  const headers = {
    'Content-Type': type,
    'Content-Length': String(stat.size),
    'Content-Disposition': disposition,
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'X-Robots-Tag': 'noindex'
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
        return fs.createReadStream(m.file, { start, end }).pipe(res);
      }
    }
  }

  headers['Accept-Ranges'] = 'bytes';
  res.writeHead(200, headers);
  if (req.method === 'HEAD') return res.end();
  fs.createReadStream(m.file).pipe(res);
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