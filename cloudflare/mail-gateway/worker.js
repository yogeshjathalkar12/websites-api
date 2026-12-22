// Raptor mail gateway: a Cloudflare Worker that turns an HTTPS request into one email sent over SMTP.
//
// WHY: the Raptor server runs on a free host that blocks the mail ports (25/465/587), so it cannot send through a customer's own mailbox.
// A Worker may open outbound TCP connections (not port 25), so the server asks this Worker to do the SMTP conversation instead. Everything else
// (daily limits, sending hours, opt-outs, unsubscribe links, tracking, analytics) stays on the server; this file only moves the bytes.
//
// DEPLOY (free plan): Cloudflare dashboard > Workers & Pages > Create > Hello World > Edit code > paste this whole file > Deploy.
// Then Settings > Variables and Secrets > add a SECRET named GATEWAY_SECRET (a long random string; the same value goes into the server's
// MAIL_GATEWAY_SECRET). The server's MAIL_GATEWAY_URL is this Worker's address (https://<name>.<account>.workers.dev).
//
// ENDPOINTS (all POST with header X-Gateway-Secret; JSON in, JSON out):
//   /probe   {host, port, security}                     opens the connection and reads the greeting; sends and logs nothing. For the first test.
//   /verify  {host, port, security, username, password} logs in and quits: "is this mailbox usable?"
//   /send    {host, port, security, username, password, from, to, message}   sends one RFC 822 message (to: one address or a list)
// Answer: {ok: true, code, detail} or {ok: false, stage, code, detail}; stage is connect | tls | auth | from | rcpt | data.
//
// PRIVACY: the mailbox password arrives in the request body over HTTPS and lives in memory for the length of one call. Nothing is stored and
// nothing from a request is ever logged. Do not add console.log of request data.
import { connect } from 'cloudflare:sockets';

const ALLOWED_PORTS = [465, 587, 2525];      // never 25: Cloudflare blocks it, and it is the port spam uses
const MAX_BODY_BYTES = 3 * 1024 * 1024;
const STEP_TIMEOUT_MS = 20000;
const encoder = new TextEncoder();
const decoder = new TextDecoder();

class GatewayError extends Error {
  constructor(stage, code, detail) { super(detail); this.stage = stage; this.code = code; this.detail = detail; }
}

const withTimeout = (promise, ms, stage) => new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new GatewayError(stage, 0, 'The mail server did not answer in time.')), ms);
  promise.then((v) => { clearTimeout(timer); resolve(v); }, (e) => { clearTimeout(timer); reject(e); });
});

function sameSecret(given, expected) {
  if (!given || !expected || given.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < expected.length; i++) diff |= given.charCodeAt(i) ^ expected.charCodeAt(i);
  return diff === 0;
}

function checkTarget(body) {
  const host = String(body.host || '').trim().toLowerCase();
  const port = Number(body.port);
  const security = String(body.security || 'starttls').toLowerCase();
  if (!/^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$/.test(host) || !host.includes('.') || /^\d+(\.\d+){3}$/.test(host)) throw new GatewayError('connect', 0, 'Use the mail server host name (like smtp.gmail.com), not an address.');
  if (!ALLOWED_PORTS.includes(port)) throw new GatewayError('connect', 0, `Port ${port} is not allowed. Use 587 (STARTTLS) or 465 (SSL/TLS).`);
  if (!['starttls', 'ssl'].includes(security)) throw new GatewayError('connect', 0, 'Connection type must be starttls or ssl.');
  return { host, port, security };
}

// One SMTP conversation over a socket. Replies are read line by line; a reply is finished by a line like "250 text" (a space after the code).
class Smtp {
  constructor(socket) { this.attach(socket); }

  attach(socket) {
    this.socket = socket;
    this.reader = socket.readable.getReader();
    this.writer = socket.writable.getWriter();
    this.buffer = '';
  }

  async reply(stage) {
    const lines = [];
    for (;;) {
      const newline = this.buffer.indexOf('\n');
      if (newline >= 0) {
        const line = this.buffer.slice(0, newline).replace(/\r$/, '');
        this.buffer = this.buffer.slice(newline + 1);
        lines.push(line);
        if (/^\d{3}( |$)/.test(line)) return { code: Number(line.slice(0, 3)), lines, text: lines.map((l) => l.slice(4)).join(' ') };
        continue;
      }
      const chunk = await withTimeout(this.reader.read(), STEP_TIMEOUT_MS, stage);
      if (chunk.done) throw new GatewayError(stage, 0, 'The mail server closed the connection.');
      this.buffer += decoder.decode(chunk.value, { stream: true });
    }
  }

  async write(text) { await this.writer.write(encoder.encode(text)); }

  async command(line, stage) {
    await this.write(line + '\r\n');
    return this.reply(stage);
  }

  // After STARTTLS the same socket carries TLS: release the stream locks, upgrade, take new ones.
  upgrade() {
    this.reader.releaseLock();
    this.writer.releaseLock();
    this.attach(this.socket.startTls());
  }

  async close() {
    try { await this.write('QUIT\r\n'); } catch (e) { /* already gone */ }
    try { this.reader.releaseLock(); this.writer.releaseLock(); } catch (e) { /* locks already released */ }
    try { await this.socket.close(); } catch (e) { /* already closed */ }
  }
}

const b64 = (text) => btoa(String.fromCharCode(...encoder.encode(text)));

function expect(reply, ok, stage) {
  if (!ok.includes(reply.code)) throw new GatewayError(stage, reply.code, reply.text || 'The mail server refused the request.');
  return reply;
}

async function open(target, openSocket) {
  let socket;
  try {
    socket = openSocket({ hostname: target.host, port: target.port }, { secureTransport: target.security === 'ssl' ? 'on' : 'starttls', allowHalfOpen: false });
  } catch (err) {
    throw new GatewayError('connect', 0, `Could not reach ${target.host}:${target.port} (${err.message || err}).`);
  }
  const smtp = new Smtp(socket);
  try {
    expect(await smtp.reply('connect'), [220], 'connect');
    let hello = expect(await smtp.command('EHLO raptor-gateway.invalid', 'connect'), [250], 'connect');
    if (target.security === 'starttls') {
      if (!hello.lines.some((l) => /STARTTLS/i.test(l))) throw new GatewayError('tls', 0, 'This mail server does not offer a secure (STARTTLS) connection on this port.');
      expect(await smtp.command('STARTTLS', 'tls'), [220], 'tls');
      smtp.upgrade();
      hello = expect(await smtp.command('EHLO raptor-gateway.invalid', 'tls'), [250], 'tls');
    }
    return { smtp, hello };
  } catch (err) {
    await smtp.close();
    if (err instanceof GatewayError) throw err;
    throw new GatewayError('connect', 0, `Could not talk to ${target.host}:${target.port} (${err.message || err}).`);
  }
}

async function login(smtp, hello, username, password) {
  const offered = hello.lines.map((l) => l.slice(4)).find((l) => /^AUTH\b/i.test(l)) || '';
  const methods = offered.toUpperCase().split(/\s+/);
  let reply;
  if (methods.includes('PLAIN')) {
    reply = await smtp.command('AUTH PLAIN ' + b64(`\u0000${username}\u0000${password}`), 'auth');
  } else if (methods.includes('LOGIN')) {
    expect(await smtp.command('AUTH LOGIN', 'auth'), [334], 'auth');
    expect(await smtp.command(b64(username), 'auth'), [334], 'auth');
    reply = await smtp.command(b64(password), 'auth');
  } else {
    throw new GatewayError('auth', 0, 'This mail server offers no password sign-in on this connection.');
  }
  if (reply.code !== 235) throw new GatewayError('auth', reply.code, 'The mail server rejected the username or password.');
}

// Dot-stuffing and CRLF line ends, as the DATA command requires. Two passes over the text and no per-line work: a message with a file is megabytes long,
// and a free Worker is allowed only a few milliseconds of CPU (the earlier split/map/join version took about twice as long).
export function prepareData(message) {
  const text = String(message).replace(/\r\n?|\n/g, '\r\n').replace(/\r\n\./g, '\r\n..');
  return (text.startsWith('.') ? '.' + text : text).replace(/(\r\n)+$/, '') + '\r\n.\r\n';
}

const address = (value) => {
  const text = String(value || '').trim().replace(/^.*<([^>]+)>.*$/, '$1');
  if (!/^[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+$/.test(text)) throw new GatewayError('from', 0, 'That email address does not look valid.');
  return text;
};

export async function handle(path, body, openSocket) {
  const target = checkTarget(body);
  if (path === '/probe') {
    const { smtp, hello } = await open(target, openSocket);
    await smtp.close();
    return { ok: true, code: 250, detail: `Connected to ${target.host}:${target.port} (${target.security}); ${hello.lines.length} capability lines.` };
  }
  const username = String(body.username || '');
  const password = String(body.password || '');
  if (!username || !password) throw new GatewayError('auth', 0, 'A username and password are required.');
  const { smtp, hello } = await open(target, openSocket);
  try {
    await login(smtp, hello, username, password);
    if (path === '/verify') return { ok: true, code: 235, detail: 'Signed in.' };
    const from = address(body.from);
    const recipients = (Array.isArray(body.to) ? body.to : [body.to]).map(address);
    if (!recipients.length || recipients.length > 5) throw new GatewayError('rcpt', 0, 'Between one and five recipients.');
    expect(await smtp.command(`MAIL FROM:<${from}>`, 'from'), [250], 'from');
    for (const rcpt of recipients) expect(await smtp.command(`RCPT TO:<${rcpt}>`, 'rcpt'), [250, 251], 'rcpt');
    expect(await smtp.command('DATA', 'data'), [354], 'data');
    await smtp.write(prepareData(body.message));
    const done = expect(await smtp.reply('data'), [250], 'data');
    return { ok: true, code: done.code, detail: done.text };
  } finally {
    await smtp.close();
  }
}

const json = (status, data) => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } });

export default {
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    if (request.method === 'GET' && path === '/health') return json(200, { ok: true, name: 'raptor-mail-gateway' });
    if (request.method !== 'POST' || !['/probe', '/verify', '/send'].includes(path)) return json(404, { ok: false, detail: 'Not found.' });
    if (!sameSecret(request.headers.get('X-Gateway-Secret'), env.GATEWAY_SECRET)) return json(401, { ok: false, stage: 'auth', code: 401, detail: 'Wrong or missing gateway secret.' });
    const length = Number(request.headers.get('Content-Length') || 0);
    if (length > MAX_BODY_BYTES) return json(413, { ok: false, stage: 'data', code: 413, detail: 'The message is too large.' });
    let body;
    try { body = await request.json(); } catch (e) { return json(400, { ok: false, stage: 'connect', code: 400, detail: 'The request was not valid JSON.' }); }
    try {
      return json(200, await handle(path, body, connect));
    } catch (err) {
      if (err instanceof GatewayError) return json(200, { ok: false, stage: err.stage, code: err.code, detail: err.detail });
      return json(200, { ok: false, stage: 'connect', code: 0, detail: 'The gateway could not complete the request.' });   // never echo internals
    }
  },
};
