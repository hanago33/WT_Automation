#!/usr/bin/env node
// _cdp_fetch.js — 通过 CDP 驱动已启动的 Chrome 抓取微信文章正文。
//
// 依赖：Node 24+ 自带全局 WebSocket 与 fetch，无 npm 依赖。
// 背景：微信公众号正文用 curl / headless Chrome 直取会报「环境异常」，
//       必须用有界面的 Chrome 先打开一次合集页（种下 poc_sid cookie），
//       再导航到文章页才能拿到 #js_content。
//
// 用法：
//   node _cdp_fetch.js open  <url> [settle_ms]     仅导航并等待（用于打开合集页种 cookie）
//   node _cdp_fetch.js fetch <url> [timeout_ms]    导航后轮询 #js_content 并提取正文
//
// 输出：stdout 一行 JSON。退出码：0=成功；3=超时未见正文（suspect 带页面文本片段）；
//       1=传输或其他错误。CDP 端口可用环境变量 CDP_HTTP 覆盖，默认 http://127.0.0.1:9333。

'use strict';

const CDP_HTTP = process.env.CDP_HTTP || 'http://127.0.0.1:9333';

function die(code, obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
  process.exit(code);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    const pending = new Map();
    const handlers = [];
    let nextId = 1;
    ws.addEventListener('open', () => {
      resolve({
        send(method, params = {}) {
          const id = nextId++;
          return new Promise((res, rej) => {
            pending.set(id, { res, rej });
            ws.send(JSON.stringify({ id, method, params }));
          });
        },
        onEvent(fn) { handlers.push(fn); },
        close() { try { ws.close(); } catch { /* already closed */ } },
      });
    });
    ws.addEventListener('message', (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.id && pending.has(msg.id)) {
        const p = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.error) p.rej(new Error(msg.error.message || 'cdp error'));
        else p.res(msg.result);
      } else if (msg.method) {
        for (const fn of handlers) fn(msg);
      }
    });
    ws.addEventListener('error', () => reject(new Error('websocket error')));
  });
}

async function main() {
  const [mode, url, argMs] = process.argv.slice(2);
  if (!mode || !url || !['open', 'fetch'].includes(mode)) {
    die(1, { ok: false, error: 'usage: node _cdp_fetch.js open|fetch <url> [ms]' });
  }

  let targets;
  try {
    const r = await fetch(`${CDP_HTTP}/json/list`);
    targets = await r.json();
  } catch (e) {
    die(1, { ok: false, error: `CDP endpoint unreachable: ${e.message}` });
  }
  const page = targets.find((t) => t.type === 'page' && !String(t.url).startsWith('devtools'));
  if (!page) die(1, { ok: false, error: 'no page target on CDP endpoint' });

  const cdp = await connect(page.webSocketDebuggerUrl);
  try {
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    let loaded = false;
    cdp.onEvent((m) => { if (m.method === 'Page.loadEventFired') loaded = true; });

    const nav = await cdp.send('Page.navigate', { url });
    if (nav.errorText) die(1, { ok: false, error: `navigate: ${nav.errorText}` });

    // 等 load 事件（20s 兜底），再给前端脚本/懒加载一段沉降时间
    const t0 = Date.now();
    while (!loaded && Date.now() - t0 < 20000) await sleep(150);
    await sleep(mode === 'open' ? (Number(argMs) || 8000) : 1200);

    const location = await cdp.send('Runtime.evaluate', {
      expression: 'location.href', returnByValue: true,
    });
    const finalUrl = (location.result && location.result.value) || page.url;

    if (mode === 'open') {
      die(0, { ok: true, mode, final_url: finalUrl });
    }

    // fetch 模式：轮询等 #js_content 出现
    const timeoutMs = Number(argMs) || 25000;
    const pollStart = Date.now();
    let found = false;
    while (Date.now() - pollStart < timeoutMs) {
      const r = await cdp.send('Runtime.evaluate', {
        expression: "!!document.querySelector('#js_content')", returnByValue: true,
      });
      if (r.result && r.result.value === true) { found = true; break; }
      await sleep(300);
    }

    if (!found) {
      // 取页面文本片段，供上层判断是否触发「环境异常/验证」
      const r = await cdp.send('Runtime.evaluate', {
        expression:
          "(() => { const b = document.body; return b ? b.innerText.replace(/\\s+/g,' ').slice(0, 300) : ''; })()",
        returnByValue: true,
      });
      die(3, {
        ok: false,
        error: '#js_content not found within timeout',
        suspect: (r.result && r.result.value) || '',
        final_url: finalUrl,
      });
    }

    const extract = await cdp.send('Runtime.evaluate', {
      expression: `(() => {
        const pick = (sel) => {
          const el = document.querySelector(sel);
          return el ? el.textContent.replace(/\\s+/g, ' ').trim() : '';
        };
        const c = document.querySelector('#js_content');
        return {
          title: pick('#activity-name') || document.title || '',
          account: pick('#js_name'),
          author: pick('#js_author_name'),
          publish_time: pick('#publish_time'),
          html: c ? c.innerHTML : '',
          imgs: c
            ? Array.from(c.querySelectorAll('img')).map(
                (i) => i.getAttribute('data-src') || i.getAttribute('src') || '')
            : [],
        };
      })()`,
      returnByValue: true,
    });
    die(0, { ok: true, ...(extract.result.value || {}), final_url: finalUrl });
  } finally {
    cdp.close();
  }
}

main().catch((e) => die(1, { ok: false, error: String((e && e.message) || e) }));
