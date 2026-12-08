import http from 'node:http';
import fs from 'node:fs';

const BROWSER_WS = process.env.CDP_BROWSER_WS || 'ws://127.0.0.1:9222/devtools/browser';
const PORT = Number(process.env.CDP_BRIDGE_PORT || 3457);
const ws = new WebSocket(BROWSER_WS);
const pending = new Map();
const sessions = new Map();
let nextId = 0;
let connected = false;

function send(method, params = {}, sessionId) {
  return new Promise((resolve, reject) => {
    if (!connected) return reject(new Error('browser disconnected'));
    const id = ++nextId;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
  });
}

ws.onopen = () => {
  connected = true;
  console.log(`[cdp-bridge] connected to ${BROWSER_WS}`);
};
ws.onclose = () => {
  connected = false;
  console.log('[cdp-bridge] browser disconnected');
  for (const { reject } of pending.values()) reject(new Error('browser disconnected'));
  pending.clear();
};
ws.onerror = (event) => console.error('[cdp-bridge] websocket error', event.message || event);
ws.onmessage = (event) => {
  const message = JSON.parse(event.data);
  if (!message.id || !pending.has(message.id)) return;
  const { resolve, reject } = pending.get(message.id);
  pending.delete(message.id);
  if (message.error) reject(new Error(JSON.stringify(message.error)));
  else resolve(message.result);
};

async function attach(targetId) {
  if (sessions.has(targetId)) return sessions.get(targetId);
  const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
  sessions.set(targetId, sessionId);
  return sessionId;
}

async function targetSession(body) {
  let targetId = body.targetId;
  if (!targetId && body.urlIncludes) {
    const { targetInfos } = await send('Target.getTargets');
    targetId = targetInfos.find((item) => item.type === 'page' && item.url.includes(body.urlIncludes))?.targetId;
  }
  if (!targetId) throw new Error('target not found');
  return { targetId, sessionId: await attach(targetId) };
}

function json(res, status, value) {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(value));
}

async function readBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
}

const server = http.createServer(async (req, res) => {
  try {
    if (req.method === 'GET' && req.url === '/health') return json(res, 200, { status: 'ok', connected });
    if (req.method === 'GET' && req.url === '/targets') return json(res, 200, await send('Target.getTargets'));
    const body = await readBody(req);
    if (req.method === 'POST' && req.url === '/eval') {
      const { sessionId } = await targetSession(body);
      const result = await send('Runtime.evaluate', { expression: body.expression, returnByValue: true, awaitPromise: true }, sessionId);
      return json(res, 200, result);
    }
    if (req.method === 'POST' && req.url === '/click') {
      const { sessionId } = await targetSession(body);
      const result = await send('Runtime.evaluate', { expression: `(()=>{const e=document.querySelector(${JSON.stringify(body.selector)});if(!e)return false;e.click();return true})()`, returnByValue: true }, sessionId);
      return json(res, 200, result);
    }
    if (req.method === 'POST' && req.url === '/setFiles') {
      const { sessionId } = await targetSession(body);
      const { root } = await send('DOM.getDocument', { depth: -1 }, sessionId);
      const { nodeId } = await send('DOM.querySelector', { nodeId: root.nodeId, selector: body.selector }, sessionId);
      await send('DOM.setFileInputFiles', { nodeId, files: body.files }, sessionId);
      return json(res, 200, { ok: true });
    }
    if (req.method === 'POST' && req.url === '/navigate') {
      const { sessionId } = await targetSession(body);
      const result = await send('Page.navigate', { url: body.url }, sessionId);
      return json(res, 200, result);
    }
    if (req.method === 'POST' && req.url === '/screenshot') {
      const { sessionId } = await targetSession(body);
      const result = await send('Page.captureScreenshot', { format: 'png' }, sessionId);
      fs.writeFileSync(body.filePath, Buffer.from(result.data, 'base64'));
      return json(res, 200, { ok: true, filePath: body.filePath });
    }
    return json(res, 404, { error: 'not found' });
  } catch (error) {
    return json(res, 500, { error: error.message });
  }
});

server.listen(PORT, '127.0.0.1', () => console.log(`[cdp-bridge] http://127.0.0.1:${PORT}`));
