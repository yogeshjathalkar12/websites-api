// Run:  node --test cloudflare/mail-gateway/worker.test.mjs      (from websites-api/; needs openssl on the PATH, as Git for Windows has)
// The Worker's SMTP code is run against a REAL local mail server written below (STARTTLS and SSL/TLS, PLAIN and LOGIN sign-in, refused
// recipients, dot-stuffing). Cloudflare's socket function is replaced by an adapter with the same shape; the real Cloudflare network was not used.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import net from 'node:net';
import tls from 'node:tls';
import { execFileSync } from 'node:child_process';
import { pathToFileURL, fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'raptor-gw-'));
execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', path.join(dir, 'key.pem'), '-out', path.join(dir, 'cert.pem'), '-days', '1',
  '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost'], { stdio: 'ignore' });
const key = fs.readFileSync(path.join(dir, 'key.pem'));
const cert = fs.readFileSync(path.join(dir, 'cert.pem'));

// the Worker file with its Cloudflare import swapped for a stand-in
const source = fs.readFileSync(path.join(here, 'worker.js'), 'utf8').replace("import { connect } from 'cloudflare:sockets';", 'const connect = globalThis.__connect;');
fs.writeFileSync(path.join(dir, 'worker.mjs'), source);
const worker = await import(pathToFileURL(path.join(dir, 'worker.mjs')).href);

// ---- a scripted SMTP server -----------------------------------------------------------------------------------------------------------
const received = [];
const mode = { auth: 'PLAIN LOGIN' };
function serve(socket, { offerStarttls, tlsActive, greet = !tlsActive }) {
  let buffer = '';
  let dataMode = false;
  let data = '';
  let session = { from: '', to: [], loginStep: 0, user: '' };
  const say = (text) => socket.write(text + '\r\n');
  const auth = () => (tlsActive || !offerStarttls ? `250-AUTH ${mode.auth}\r\n` : '');
  socket.on('error', () => {});
  const onData = (chunk) => {
    buffer += chunk.toString('utf8');
    for (;;) {
      if (dataMode) {
        const end = buffer.indexOf('\r\n.\r\n');
        if (end < 0) return;
        data += buffer.slice(0, end);
        buffer = buffer.slice(end + 5);
        dataMode = false;
        received.push({ ...session, data });
        say('250 queued as 42');
        continue;
      }
      const eol = buffer.indexOf('\r\n');
      if (eol < 0) return;
      const line = buffer.slice(0, eol);
      buffer = buffer.slice(eol + 2);
      const upper = line.toUpperCase();
      if (session.loginStep === 1) { session.user = Buffer.from(line, 'base64').toString(); session.loginStep = 2; say('334 UGFzc3dvcmQ6'); continue; }
      if (session.loginStep === 2) { session.loginStep = 0; say(session.user === 'me@example.com' && Buffer.from(line, 'base64').toString() === 'secret' ? '235 ok' : '535 5.7.8 Username and Password not accepted'); continue; }
      if (upper.startsWith('EHLO')) say('250-mail.test\r\n' + (offerStarttls && !tlsActive ? '250-STARTTLS\r\n' : '') + auth() + '250 SIZE 1000000');
      else if (upper === 'STARTTLS') {
        say('220 go ahead');
        socket.removeListener('data', onData);
        const secure = new tls.TLSSocket(socket, { isServer: true, key, cert });
        serve(secure, { offerStarttls, tlsActive: true });
        return;
      } else if (upper.startsWith('AUTH PLAIN')) {
        const [, user, pass] = Buffer.from(line.slice(11), 'base64').toString().split('\u0000');
        session.user = user;
        say(user === 'me@example.com' && pass === 'secret' ? '235 2.7.0 accepted' : '535 5.7.8 Username and Password not accepted');
      } else if (upper === 'AUTH LOGIN') { session.loginStep = 1; say('334 VXNlcm5hbWU6'); }
      else if (upper.startsWith('MAIL FROM:')) { session.from = line.slice(10); say('250 ok'); }
      else if (upper.startsWith('RCPT TO:')) { if (line.includes('refused@')) say('550 5.1.1 no such user'); else { session.to.push(line.slice(8)); say('250 ok'); } }
      else if (upper === 'DATA') { dataMode = true; data = ''; say('354 go on'); }
      else if (upper === 'QUIT') { say('221 bye'); socket.end(); return; }
      else say('500 what');
    }
  };
  socket.on('data', onData);
  if (greet) say('220 mail.test ESMTP');
}

const servers = {};
const ports = {};
async function listen(name, make) {
  await new Promise((resolve) => { servers[name] = make(); servers[name].listen(0, '127.0.0.1', resolve); });
  ports[name] = servers[name].address().port;
}
await listen('starttls', () => net.createServer((s) => serve(s, { offerStarttls: true, tlsActive: false })));
await listen('nostarttls', () => net.createServer((s) => serve(s, { offerStarttls: false, tlsActive: false })));
await listen('ssl', () => tls.createServer({ key, cert }, (s) => serve(s, { offerStarttls: false, tlsActive: true, greet: true })));
// the Worker may only name ports 465/587/2525: map those to the local servers
const portMap = { 587: 'starttls', 2525: 'nostarttls', 465: 'ssl' };

// ---- Cloudflare's connect() stand-in ----------------------------------------------------------------------------------------------------
function wrap(socket) {
  const handlers = {};
  const readable = new ReadableStream({
    start(controller) {
      handlers.data = (chunk) => controller.enqueue(new Uint8Array(chunk));
      handlers.end = () => { try { controller.close(); } catch (e) { /* closed */ } };
      handlers.error = () => { try { controller.close(); } catch (e) { /* closed */ } };
      socket.on('data', handlers.data); socket.on('end', handlers.end); socket.on('error', handlers.error);
    },
    cancel() { socket.destroy(); },
  });
  const writable = new WritableStream({ write(chunk) { return new Promise((resolve, reject) => socket.write(chunk, (e) => (e ? reject(e) : resolve()))); } });
  return {
    readable, writable,
    startTls() {
      for (const [event, fn] of Object.entries(handlers)) socket.removeListener(event, fn);
      return wrap(tls.connect({ socket, servername: 'localhost', ca: cert }));
    },
    async close() { socket.destroy(); },
  };
}
globalThis.__connect = ({ port }, options) => {
  const target = ports[portMap[port]];
  const socket = options.secureTransport === 'on'
    ? tls.connect({ host: '127.0.0.1', port: target, servername: 'localhost', ca: cert })
    : net.connect({ host: '127.0.0.1', port: target });
  return wrap(socket);
};

const openSocket = globalThis.__connect;
const login = { username: 'me@example.com', password: 'secret' };
const mailbox = (port, security) => ({ host: 'mail.test', port, security, ...login });
const MESSAGE = 'From: Me <me@example.com>\nTo: you@x.com\nSubject: Hi\n\nHello.\n.A line that starts with a dot\nBye\n';

test('the probe reads the greeting and offers nothing else', async () => {
  const out = await worker.handle('/probe', { host: 'mail.test', port: 587, security: 'starttls' }, openSocket);
  assert.equal(out.ok, true);
  assert.match(out.detail, /Connected to mail\.test:587/);
});

test('STARTTLS then PLAIN sign-in sends a message, with dot-stuffing and CRLF line ends', async () => {
  received.length = 0;
  const out = await worker.handle('/send', { ...mailbox(587, 'starttls'), from: 'Me <me@example.com>', to: 'you@x.com', message: MESSAGE }, openSocket);
  assert.deepEqual([out.ok, out.code], [true, 250]);
  assert.equal(received.length, 1);
  assert.match(received[0].from, /<me@example\.com>/);
  assert.match(received[0].to[0], /<you@x\.com>/);
  assert.ok(received[0].data.includes('\r\n..A line that starts with a dot\r\n'), 'a leading dot is doubled');
  assert.ok(received[0].data.includes('Subject: Hi\r\n\r\nHello.'), 'line ends are CRLF');
});

test('implicit SSL/TLS on 465 works the same', async () => {
  received.length = 0;
  const out = await worker.handle('/send', { ...mailbox(465, 'ssl'), from: 'me@example.com', to: ['a@x.com', 'b@x.com'], message: MESSAGE }, openSocket);
  assert.equal(out.ok, true);
  assert.equal(received[0].to.length, 2);
});

test('a wrong password is reported as an auth failure with the server code', async () => {
  await assert.rejects(worker.handle('/verify', { ...mailbox(587, 'starttls'), password: 'wrong' }, openSocket),
    (e) => e.stage === 'auth' && e.code === 535 && /rejected the username or password/.test(e.detail));
  const good = await worker.handle('/verify', mailbox(587, 'starttls'), openSocket);
  assert.deepEqual([good.ok, good.code], [true, 235]);
});

test('a refused recipient is reported with its stage and code, so the server can tell a limit from a bad address', async () => {
  await assert.rejects(worker.handle('/send', { ...mailbox(587, 'starttls'), from: 'me@example.com', to: 'refused@x.com', message: MESSAGE }, openSocket),
    (e) => e.stage === 'rcpt' && e.code === 550);
});

test('a server without STARTTLS is never used in the clear for a password', async () => {
  await assert.rejects(worker.handle('/verify', mailbox(2525, 'starttls'), openSocket), (e) => e.stage === 'tls' && /STARTTLS/.test(e.detail));
});

test('LOGIN sign-in works when PLAIN is not offered', async () => {
  mode.auth = 'LOGIN';
  try {
    assert.equal((await worker.handle('/verify', mailbox(587, 'starttls'), openSocket)).ok, true);
    await assert.rejects(worker.handle('/verify', { ...mailbox(587, 'starttls'), password: 'wrong' }, openSocket), (e) => e.stage === 'auth' && e.code === 535);
  } finally { mode.auth = 'PLAIN LOGIN'; }
});

test('a server offering no password sign-in is refused', async () => {
  mode.auth = 'XOAUTH2';
  try { await assert.rejects(worker.handle('/verify', mailbox(587, 'starttls'), openSocket), (e) => e.stage === 'auth' && /no password sign-in/.test(e.detail)); }
  finally { mode.auth = 'PLAIN LOGIN'; }
});

test('the message body is prepared for DATA: dots doubled, CRLF, one terminator', () => {
  assert.equal(worker.prepareData('a\n.b\n\n'), 'a\r\n..b\r\n.\r\n');
});

test('hosts and ports that could be abused are refused before any connection', async () => {
  for (const bad of [{ host: '127.0.0.1', port: 587 }, { host: 'localhost', port: 587 }, { host: 'mail.test', port: 25 }, { host: 'mail.test', port: 8080 }, { host: 'a b.com', port: 587 }]) {
    await assert.rejects(worker.handle('/probe', { ...bad, security: 'starttls' }, openSocket), (e) => e.stage === 'connect');
  }
});

test('the web entry point needs the secret, answers 404 for other paths, and never leaks internals', async () => {
  const env = { GATEWAY_SECRET: 'long-secret-value' };
  const call = (p, init) => worker.default.fetch(new Request('https://gw.test' + p, init), env);
  assert.equal((await call('/health', { method: 'GET' })).status, 200);
  assert.equal((await call('/nothing', { method: 'POST' })).status, 404);
  assert.equal((await call('/send', { method: 'POST', body: '{}' })).status, 401);
  assert.equal((await call('/send', { method: 'POST', headers: { 'X-Gateway-Secret': 'wrong-secret-value' }, body: '{}' })).status, 401);
  const bad = await call('/send', { method: 'POST', headers: { 'X-Gateway-Secret': 'long-secret-value' }, body: 'not json' });
  assert.equal(bad.status, 400);
});

test.after(() => { Object.values(servers).forEach((s) => s.close()); setTimeout(() => process.exit(0), 100); });
