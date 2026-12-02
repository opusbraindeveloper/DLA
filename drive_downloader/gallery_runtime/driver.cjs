const path = require('node:path');
const { createInterface } = require('node:readline');
const { chromium } = require(path.join(process.env.DLA_GALLERY_RUNTIME, 'playwright'));

const input = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const send = value => process.stdout.write(JSON.stringify(value) + '\n');
const pending = new Map();
const MAX_SCROLL_STEPS = 12;
const RESULT_BYTES = 60 * 1024;

async function readReplies() {
  for await (const line of input) {
    const reply = JSON.parse(line);
    const resolve = pending.get(reply.id);
    pending.delete(reply.id);
    resolve(reply);
  }
  for (const resolve of pending.values()) resolve({ denied: true });
}

async function scanPage(view, deadline, timeout, linkExtensions, collect) {
  let steps = 0;
  while (Date.now() < deadline) {
    const snapshot = await view.evaluate(({ canScroll, linkExtensions }) => {
      const links = [];
      const elements = document.links;
      let limited = elements.length > 2048;
      const extensions = new Set(linkExtensions);
      for (let i = 0; i < Math.min(elements.length, 2048); i += 1) {
        const anchor = elements[i];
        if (typeof anchor.href !== 'string') continue;
        let url;
        try { url = new URL(anchor.href); } catch { continue; }
        if (url.protocol !== 'http:' && url.protocol !== 'https:') continue;
        let pathname = url.pathname;
        try { pathname = decodeURIComponent(pathname); } catch {}
        const filename = pathname.split('/').at(-1);
        const extension = filename.slice(filename.lastIndexOf('.')).toLowerCase();
        const download = anchor.hasAttribute('download');
        if (!download && !extensions.has(extension)) continue;
        url.hash = '';
        if (links.length >= 120 || url.href.length > 2048) {
          limited = true;
          continue;
        }
        links.push([url.href, download ? 'file' : 'link']);
      }
      const root = document.scrollingElement;
      const bottom = root ? root.scrollHeight - root.clientHeight : 0;
      const atBottom = !root || root.scrollTop >= bottom - 1;
      if (!atBottom && canScroll) {
        const distance = Math.max(1, Math.floor(root.clientHeight * 0.85));
        root.scrollTo({ top: Math.min(bottom, root.scrollTop + distance), behavior: 'instant' });
      }
      return { atBottom, links, limited };
    }, { canScroll: steps < MAX_SCROLL_STEPS, linkExtensions });
    collect(snapshot);
    if (snapshot.atBottom) return true;
    if (steps === MAX_SCROLL_STEPS) return false;
    steps += 1;
    await view.waitForTimeout(timeout(250));
  }
  return false;
}

async function run() {
  const header = await input.next();
  const { page, milliseconds, linkExtensions = [] } = JSON.parse(header.value);
  void readReplies().catch(() => process.exit(1));
  const deadline = Date.now() + milliseconds;
  const timeout = maximum => Math.max(1, Math.min(maximum, deadline - Date.now()));
  const browser = await chromium.launch({
    executablePath: process.env.DLA_GALLERY_BROWSER,
    args: ['--disable-background-networking', '--disable-quic'],
    headless: true, timeout: timeout(7000),
  });
  const assets = new Map();
  let limited = false, next = 0, assetBytes = 0;
  function addAsset(url, kind) {
    const existing = assets.get(url);
    if (existing && (kind === 'link' || kind === 'file')) return;
    const size = Buffer.byteLength(JSON.stringify([url, kind])) + 1;
    const oldSize = existing ? Buffer.byteLength(JSON.stringify([url, existing])) + 1 : 0;
    if (assetBytes + size - oldSize > RESULT_BYTES) {
      limited = true;
      return;
    }
    assets.set(url, kind);
    assetBytes += size - oldSize;
  }
  try {
    const context = await browser.newContext({ serviceWorkers: 'block', acceptDownloads: false });
    await context.routeWebSocket('**/*', ws => ws.close());
    await context.route('**/*', async route => {
      const request = route.request();
      if (next >= 56 || Date.now() >= deadline || request.url().length > 16000) {
        limited = true;
        await route.abort().catch(() => {});
        return;
      }
      const id = ++next;
      const frame = await new Promise(resolve => {
        pending.set(id, resolve);
        send({ id, method: request.method(), kind: request.resourceType(), url: request.url() });
      });
      if (frame.mime && ['image', 'media', 'fetch', 'xhr'].includes(request.resourceType())) {
        const kind = frame.mime.split('/')[0];
        if (['image', 'audio', 'video'].includes(kind)) addAsset(request.url(), kind);
      }
      if (frame.denied || frame.body === null) await route.abort().catch(() => {});
      else await route.fulfill({ status: 200, headers: frame.headers, body: Buffer.from(frame.body, 'base64') }).catch(() => {});
    });
    const view = await context.newPage();
    try {
      await view.goto(page, { waitUntil: 'domcontentloaded', timeout: timeout(7000) });
      await view.waitForLoadState('networkidle', { timeout: timeout(1800) })
        .catch(() => { limited = true; });
      if (!await scanPage(view, deadline, timeout, linkExtensions, snapshot => {
        limited ||= snapshot.limited;
        for (const [url, kind] of snapshot.links) addAsset(url, kind);
      })) limited = true;
      await view.waitForLoadState('networkidle', { timeout: timeout(1800) });
    } catch {
      limited = true;
    }
    send({ assets: [...assets], limited });
  } finally {
    await browser.close();
  }
}

run().then(() => process.exit(0), () => process.exit(1));
