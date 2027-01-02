'use strict';

// Tests for server.js: run with `node --test admin/app/` (Node 18+, no npm).
// A fake Dex (issuer <fake>/dex; auth, token and introspection in Dex's layout), a fake NATS monitor and a fake
// mw-pki run in this process or as a small script; the server is required after process.env
// points at them, because it reads its config once at load time, as in production.

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('http');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');

const CLIENT_ID = 'admin';
const OWNER = 'owner@example.test';
const PUBLIC_URL = 'http://admin.test';
const rand = (label) => `${label}-${crypto.randomBytes(12).toString('hex')}`;
const SECRETS = {
  OIDC_CLIENT_SECRET: rand('client-secret'),
  SESSION_SECRET: rand('session-secret'),
  SIGNER_TOKEN: rand('signer-token'),
  METRICS_TOKEN: rand('metrics-token'),
  MW_PKI_PIN: rand('pin'),
};
const TCTI = 'device:/dev/tpmrm-test';
// ROUTER_NAMES: the DNS names a router certificate may carry here. `tool-router` is also a
// valid tool CN, so one CN can be asked for under two profiles (the request_id replay test).
const ROUTER_NAMES = ['mesh.updates.example.test', 'router.example.test', 'tool-router'];

// Everything secret the fakes hand out, so the log test can look for each of them.
const issued = [];
const remember = (s) => (issued.push(s), s);

// ---------------------------------------------------------------------------
// Fakes
// ---------------------------------------------------------------------------

const kc = {
  issuer: '',
  codes: new Map(), // code -> what the auth request asked for
  idTokenPatch: {}, // per-test changes to the next ID token's claims
  idTokenRaw: undefined, // or the next id_token verbatim
  tokenFails: false,
  introspection: new Map(), // bearer token -> claims
  seen: [], // 'METHOD path?query' of every request to the fake
};
const DEX = '/dex';

function readAll(req) {
  return new Promise((resolve) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
  });
}

function reply(res, status, obj, headers = {}) {
  res.writeHead(status, { 'Content-Type': 'application/json', ...headers });
  res.end(JSON.stringify(obj));
}

// An unsigned-looking JWT: the server takes the ID token from the token endpoint over TLS and
// checks its claims, not its signature, so the signature part is filler.
function jwt(claims) {
  const enc = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
  return `${enc({ alg: 'RS256', typ: 'JWT' })}.${enc(claims)}.${crypto.randomBytes(32).toString('base64url')}`;
}

async function fakeDex(req, res) {
  const url = new URL(req.url, 'http://dex');
  kc.seen.push(`${req.method} ${url.pathname}${url.search}`);
  // Dex's layout: <issuer>/{auth,token,token/introspect}; /authorize for the override test.
  const proto = DEX;
  if (req.method === 'GET' && (url.pathname === `${proto}/auth` || url.pathname === `${proto}/authorize`)) {
    const q = Object.fromEntries(url.searchParams);
    const code = remember(rand('code'));
    kc.codes.set(code, q);
    const back = new URL(q.redirect_uri);
    back.searchParams.set('code', code);
    back.searchParams.set('state', q.state);
    res.writeHead(302, { Location: back.toString() });
    return res.end();
  }
  if (req.method === 'POST' && url.pathname === `${proto}/token`) {
    const f = Object.fromEntries(new URLSearchParams(await readAll(req)));
    if (kc.tokenFails) return reply(res, 400, { error: 'invalid_grant', echo: f.code_verifier });
    const asked = kc.codes.get(f.code);
    kc.codes.delete(f.code);
    const pkceOk =
      asked &&
      asked.code_challenge_method === 'S256' &&
      f.code_verifier &&
      crypto.createHash('sha256').update(f.code_verifier).digest('base64url') === asked.code_challenge;
    if (
      !asked ||
      f.client_id !== CLIENT_ID ||
      f.client_secret !== SECRETS.OIDC_CLIENT_SECRET ||
      f.redirect_uri !== asked.redirect_uri ||
      f.grant_type !== 'authorization_code' ||
      !pkceOk
    ) {
      return reply(res, 400, { error: 'invalid_grant' });
    }
    remember(f.code_verifier);
    const now = Math.floor(Date.now() / 1000);
    const claims = {
      iss: kc.issuer,
      aud: CLIENT_ID,
      azp: CLIENT_ID,
      sub: 'u1',
      iat: now,
      exp: now + 300,
      nonce: asked.nonce,
      email: OWNER,
      email_verified: true,
      ...kc.idTokenPatch,
    };
    return reply(res, 200, {
      access_token: remember(rand('access')),
      id_token: remember(kc.idTokenRaw ?? jwt(claims)),
      token_type: 'Bearer',
    });
  }
  if (req.method === 'POST' && url.pathname === `${proto}/token/introspect`) {
    const basic = Buffer.from(`${CLIENT_ID}:${SECRETS.OIDC_CLIENT_SECRET}`).toString('base64');
    if (req.headers.authorization !== `Basic ${basic}`)
      return reply(res, 401, { error: 'unauthorized_client' });
    const f = Object.fromEntries(new URLSearchParams(await readAll(req)));
    return reply(res, 200, kc.introspection.get(f.token) || { active: false });
  }
  return reply(res, 404, { error: 'not found' });
}

function natsMonitor(req, res) {
  const url = new URL(req.url, 'http://nats');
  if (url.pathname === '/varz')
    return reply(res, 200, {
      connections: 1,
      total_connections: 3,
      in_msgs: 10,
      out_msgs: 20,
      subscriptions: 2,
    });
  if (url.pathname === '/connz')
    return reply(res, 200, {
      connections: [{ cid: 7, name: 'kd240-7', ip: '10.0.0.7', in_msgs: 10, out_msgs: 20 }],
    });
  return reply(res, 404, {});
}

function listen(handler) {
  const s = http.createServer((req, res) =>
    Promise.resolve(handler(req, res)).catch(() => reply(res, 500, {})),
  );
  return new Promise((resolve) => s.listen(0, '127.0.0.1', () => resolve(s)));
}

// ---------------------------------------------------------------------------
// HTTP client (raw headers, so every Set-Cookie line is visible)
// ---------------------------------------------------------------------------

let base = '';

function request(method, p, { headers = {}, body, to = base, localAddress } = {}) {
  return new Promise((resolve, reject) => {
    const u = new URL(p, to);
    const data = body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body);
    const req = http.request(
      u,
      {
        method,
        localAddress,
        headers: { ...(data !== undefined ? { 'Content-Length': Buffer.byteLength(data) } : {}), ...headers },
      },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          let parsed = null;
          try {
            parsed = JSON.parse(text);
          } catch {
            /* not JSON */
          }
          resolve({
            status: res.statusCode,
            headers: res.headers,
            text,
            json: parsed,
            cookies: res.headers['set-cookie'] || [],
          });
        });
      },
    );
    req.on('error', reject);
    if (data !== undefined) req.write(data);
    req.end();
  });
}

function cookieValue(setCookies, name) {
  const line = setCookies.find((c) => c.startsWith(`${name}=`));
  return line === undefined ? undefined : decodeURIComponent(line.slice(name.length + 1).split(';')[0]);
}

function clears(setCookies, name) {
  return setCookies.some((c) => c.startsWith(`${name}=;`) && /Max-Age=0/.test(c));
}

// Walks the browser through /login -> Dex -> /auth/callback. Returns the callback response.
async function login(patch = {}, at = base) {
  kc.idTokenPatch = patch;
  const start = await request('GET', '/login', { to: at });
  assert.equal(start.status, 302);
  const state = cookieValue(start.cookies, 'admin_login_state');
  assert.ok(state, 'login sets the state cookie');
  const atKc = await request('GET', start.headers.location, { to: start.headers.location });
  assert.equal(atKc.status, 302);
  const cb = new URL(atKc.headers.location);
  assert.equal(cb.origin + cb.pathname, `${PUBLIC_URL}/auth/callback`);
  return request('GET', cb.pathname + cb.search, {
    to: at,
    headers: { Cookie: `admin_login_state=${encodeURIComponent(state)}` },
  });
}

let session = '';
const owner = (extra = {}) => ({ Cookie: `admin_session=${encodeURIComponent(session)}`, ...extra });
const ownerPost = () => owner({ Origin: PUBLIC_URL, 'Content-Type': 'application/json' });
const signer = (token = SECRETS.SIGNER_TOKEN) => ({
  Authorization: `Bearer ${token}`,
  'Content-Type': 'application/json',
});

// ---------------------------------------------------------------------------
// Setup
// ---------------------------------------------------------------------------

const logs = [];
let tmp;
let kcServer;
let natsServer;
let app;
let csrPem;

function openssl(...args) {
  return execFileSync('openssl', args, { stdio: ['ignore', 'pipe', 'pipe'] }).toString();
}

test.before(async () => {
  tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'admin-test-'));
  kcServer = await listen(fakeDex);
  natsServer = await listen(natsMonitor);
  const kcUrl = `http://127.0.0.1:${kcServer.address().port}`;
  kc.issuer = `${kcUrl}${DEX}`;

  // A throwaway CA and a fake mw-pki that signs with it, and fails if the server passes it
  // anything outside its allowlist (or leaves out the tpm2-pkcs11 TCTI).
  openssl(
    'req',
    '-x509',
    '-newkey',
    'ec',
    '-pkeyopt',
    'ec_paramgen_curve:P-256',
    '-nodes',
    '-days',
    '1',
    '-subj',
    '/CN=test mesh CA',
    '-keyout',
    path.join(tmp, 'ca.key'),
    '-out',
    path.join(tmp, 'ca.crt'),
  );
  // The CSR comes back on stdout (no -out), straight into the requests below.
  csrPem = openssl(
    'req',
    '-new',
    '-newkey',
    'ec',
    '-pkeyopt',
    'ec_paramgen_curve:P-256',
    '-nodes',
    '-subj',
    '/CN=board',
    '-keyout',
    path.join(tmp, 'board.key'),
  );
  const fakePki = path.join(tmp, 'mw-pki');
  fs.writeFileSync(
    fakePki,
    `#!/bin/sh
# mw-pki client --key <label> <ca.crt> <csr> <cn> <out>
# mw-pki server --key <label> <ca.crt> <csr> <out> <san>...
[ "$2" = --key ] && [ "$3" = test-ca-key ] || { echo "bad args" >&2; exit 2; }
[ -z "\${SIGNER_TOKEN+x}\${OIDC_CLIENT_SECRET+x}\${SESSION_SECRET+x}" ] || { echo "env not filtered" >&2; exit 3; }
[ "\${TPM2_PKCS11_TCTI:-}" = "${TCTI}" ] || { echo "TPM2_PKCS11_TCTI not passed" >&2; exit 4; }
echo x >> "${path.join(tmp, 'pki-calls')}"
echo "$*" >> "${path.join(tmp, 'pki-argv')}"
case "$1" in
client)
  # The one CN this stand-in refuses, as the real mw-pki refuses a CN it dislikes.
  [ "$6" != tool-ca-refuses ] || { echo "CN '$6' is not acceptable" >&2; exit 5; }
  exec openssl x509 -req -in "$5" -CA "$4" -CAkey "${path.join(tmp, 'ca.key')}" -subj "/CN=$6" \\
    -set_serial 0x$(openssl rand -hex 8) -days 1 -out "$7" 2>/dev/null
  ;;
server)
  ca=$4; csr=$5; out=$6
  shift 6
  sans=
  for n in "$@"; do sans="\${sans:+$sans,}DNS:$n"; done
  printf 'subjectAltName=%s\\nextendedKeyUsage=serverAuth\\n' "$sans" > "$out.ext"
  # mw-pki takes the CN from the first SAN; so does this.
  exec openssl x509 -req -in "$csr" -CA "$ca" -CAkey "${path.join(tmp, 'ca.key')}" -subj "/CN=$1" \\
    -extfile "$out.ext" -set_serial 0x$(openssl rand -hex 8) -days 1 -out "$out" 2>/dev/null
  ;;
*)
  echo "bad subcommand $1" >&2; exit 2
  ;;
esac
`,
    { mode: 0o700 },
  );

  Object.assign(process.env, SECRETS, {
    PUBLIC_URL,
    OWNER_EMAIL: OWNER,
    OIDC_ISSUER: `${kc.issuer}/`, // a trailing slash is dropped
    OIDC_CLIENT_ID: CLIENT_ID,
    NATS_MONITOR_URL: `http://127.0.0.1:${natsServer.address().port}`,
    DATA_DIR: path.join(tmp, 'data'),
    MW_PKI_BIN: fakePki,
    MW_PKI_KEY: 'test-ca-key',
    MW_PKI_CA: path.join(tmp, 'ca.crt'),
    TPM2_PKCS11_TCTI: TCTI,
    ROUTER_NAMES: ROUTER_NAMES.join(', '), // the spaces are trimmed
    TRUSTED_PROXY: '127.0.0.1', // tests stand in for Traefik and set X-Forwarded-For
    AUDIT_MAX_BYTES: '4096',
    ENROLL_RATE_BURST: '5',
    ENROLL_RATE_PER_MIN: '1',
  });
  for (const name of ['log', 'warn', 'error']) {
    console[name] = (...args) =>
      logs.push(
        args
          .map((a) => (a instanceof Error ? a.stack : typeof a === 'string' ? a : JSON.stringify(a)))
          .join(' '),
      );
  }
  app = require('./server.js');
  await new Promise((resolve) => app.server.listen(0, '127.0.0.1', resolve));
  base = `http://127.0.0.1:${app.server.address().port}`;
});

test.after(async () => {
  for (const s of [app && app.server, kcServer, natsServer]) {
    if (!s) continue;
    s.closeAllConnections();
    await new Promise((resolve) => s.close(resolve));
  }
  fs.rmSync(tmp, { recursive: true, force: true });
});

// ---------------------------------------------------------------------------
// Login
// ---------------------------------------------------------------------------

test('login sends PKCE S256 and a nonce, and the happy path makes a session', async () => {
  const start = await request('GET', '/login');
  const auth = new URL(start.headers.location);
  assert.equal(auth.origin + auth.pathname, `${kc.issuer}/auth`);
  assert.equal(auth.searchParams.get('code_challenge_method'), 'S256');
  assert.match(auth.searchParams.get('code_challenge'), /^[A-Za-z0-9_-]{43}$/);
  assert.match(auth.searchParams.get('nonce'), /^[0-9a-f]{32}$/);
  assert.ok(auth.searchParams.get('state'));

  const cb = await login();
  assert.equal(cb.status, 302);
  assert.equal(cb.headers.location, '/');
  assert.ok(clears(cb.cookies, 'admin_login_state'), 'state cookie cleared');
  session = cookieValue(cb.cookies, 'admin_session');
  assert.ok(session);
  const me = await request('GET', '/api/me', { headers: owner() });
  assert.equal(me.status, 200);
  assert.equal(me.json.email, OWNER);
});

for (const [name, patch] of [
  ['wrong iss', { iss: 'https://evil.test/other' }],
  ['wrong aud', { aud: 'other-client' }],
  ['aud array without the client', { aud: ['a', 'b'] }],
  ['wrong azp', { aud: [CLIENT_ID, 'other'], azp: 'other' }],
  ['wrong nonce', { nonce: 'not-the-nonce' }],
  ['missing nonce', { nonce: undefined }],
  ['expired', { exp: Math.floor(Date.now() / 1000) - 5 }],
  ['unverified email', { email_verified: false }],
  ['someone else', { email: 'intruder@example.test' }],
]) {
  test(`login refuses an ID token with ${name}, and clears the state cookie`, async () => {
    const cb = await login(patch);
    assert.equal(cb.status, 403);
    assert.equal(cookieValue(cb.cookies, 'admin_session'), undefined);
    assert.ok(clears(cb.cookies, 'admin_login_state'));
  });
}

// Found by fuzz/fuzz_admin_claims.js: a payload that is valid JSON but not an object (`null`)
// made idTokenRefusal throw, and the callback answered 500 instead of refusing the token.
test('login refuses an ID token whose payload is not a claims object', async () => {
  const enc = (s) => Buffer.from(s).toString('base64url');
  try {
    for (const payload of ['null', '5084', '"owner"', '[]']) {
      kc.idTokenRaw = `${enc('{"alg":"RS256"}')}.${enc(payload)}.sig`;
      const cb = await login();
      assert.equal(cb.status, 403, payload);
      assert.equal(cookieValue(cb.cookies, 'admin_session'), undefined);
      assert.ok(clears(cb.cookies, 'admin_login_state'));
      assert.deepEqual(app.decodeJwt(kc.idTokenRaw), {});
    }
  } finally {
    kc.idTokenRaw = undefined;
  }
});

// Found by fuzz/fuzz_admin_net.js: `10.0.0.0/8x` was read as /8, and a bad prefix such as
// `::/!` failed inside BlockList with an error that did not name TRUSTED_PROXY.
test('TRUSTED_PROXY takes only addresses and CIDRs with a prefix length in range', () => {
  const block = app.parseProxies(' 10.0.0.0/8, 192.0.2.7 ,fd00::/8,, ::1/128 ');
  assert.ok(block.check('10.200.0.1', 'ipv4'));
  assert.ok(block.check('192.0.2.7', 'ipv4'));
  assert.ok(!block.check('192.0.2.8', 'ipv4'));
  assert.ok(block.check('fd00::5', 'ipv6'));
  for (const bad of [
    '10.0.0.0/8x',
    '::/!',
    '10.0.0.1/',
    '10.0.0.0/33',
    'fd00::/129',
    '10.0.0.0/8/9',
    'proxy',
  ]) {
    assert.throws(() => app.parseProxies(bad), /^Error: TRUSTED_PROXY: /, bad);
  }
});

test('login accepts an aud array that holds the client when azp is the client', async () => {
  const cb = await login({ aud: [CLIENT_ID, 'account'], azp: CLIENT_ID });
  assert.equal(cb.status, 302);
});

test('a callback with a forged state or no cookie is refused and clears the cookie', async () => {
  const start = await request('GET', '/login');
  const state = cookieValue(start.cookies, 'admin_login_state');
  const forged = await request('GET', '/auth/callback?code=x&state=forged', {
    headers: { Cookie: `admin_login_state=${encodeURIComponent(state)}` },
  });
  assert.equal(forged.status, 400);
  assert.ok(clears(forged.cookies, 'admin_login_state'));
  const none = await request('GET', '/auth/callback?code=x&state=y');
  assert.equal(none.status, 400);
  assert.ok(clears(none.cookies, 'admin_login_state'));
});

// ---------------------------------------------------------------------------
// The identity provider refuses the authorization request (RFC 6749 4.1.2.1)
// ---------------------------------------------------------------------------

// A login this browser started: the state Dex will echo, and the cookie that goes with it.
async function startedLogin() {
  const start = await request('GET', '/login');
  const value = cookieValue(start.cookies, 'admin_login_state');
  assert.ok(value);
  return {
    state: new URL(start.headers.location).searchParams.get('state'),
    headers: { Cookie: `admin_login_state=${encodeURIComponent(value)}` },
  };
}

const errorCallback = (query, headers = {}) =>
  request('GET', `/auth/callback?${new URLSearchParams(query)}`, { headers });

test('a refused authorization request names the error code and clears the state cookie', async () => {
  const { state, headers } = await startedLogin();
  const description = 'Invalid scopes: openid email profile';
  const cb = await errorCallback(
    { error: 'invalid_scope', error_description: description, state, iss: kc.issuer },
    headers,
  );
  assert.equal(cb.status, 400);
  assert.equal(cb.headers['content-type'], 'text/plain');
  assert.match(cb.text, /invalid_scope/);
  assert.match(cb.text, /\/login/);
  assert.ok(clears(cb.cookies, 'admin_login_state'));
  assert.equal(cookieValue(cb.cookies, 'admin_session'), undefined);
  assert.ok(
    logs.some(
      (l) =>
        l.includes('login refused by the identity provider: invalid_scope') && l.includes('state matched'),
    ),
  );
  // The provider's prose is not repeated, in the page or the log.
  assert.ok(!cb.text.includes(description));
  assert.ok(!logs.some((l) => l.includes(description)));
});

test('a cancelled sign-in gets its own line and 403', async () => {
  const { state, headers } = await startedLogin();
  const cb = await errorCallback({ error: 'access_denied', state }, headers);
  assert.equal(cb.status, 403);
  assert.match(cb.text, /cancelled or refused/);
  assert.match(cb.text, /access_denied/);
  assert.ok(clears(cb.cookies, 'admin_login_state'));
});

test('a refused request with a bad or missing state is still reported, and the state logged', async () => {
  const { headers } = await startedLogin();
  const forged = await errorCallback({ error: 'invalid_scope', state: 'forged' }, headers);
  assert.equal(forged.status, 400);
  assert.match(forged.text, /invalid_scope/);
  assert.ok(clears(forged.cookies, 'admin_login_state'));
  assert.ok(logs.some((l) => l.includes('invalid_scope') && l.includes('state did not match')));

  // No cookie at all (a bookmarked callback, or a redirect to a browser that never started one).
  const none = await errorCallback({ error: 'temporarily_unavailable', state: 'whatever' });
  assert.equal(none.status, 400);
  assert.match(none.text, /temporarily_unavailable/);
  assert.ok(clears(none.cookies, 'admin_login_state'));
  assert.ok(logs.some((l) => l.includes('temporarily_unavailable') && l.includes('state missing')));

  // The cookie is there but Dex echoed no state.
  const { headers: h2 } = await startedLogin();
  const noState = await errorCallback({ error: 'server_error' }, h2);
  assert.equal(noState.status, 400);
  assert.ok(logs.some((l) => l.includes('server_error') && l.includes('state missing')));
});

test("an error value outside the specs' shape is never reflected", async () => {
  const { state, headers } = await startedLogin();
  const generic = 'Sign-in was refused by the identity provider (error). Start again at /login.';
  for (const hostile of [
    '<script>alert(1)</script>',
    '"><img src=x onerror=alert(1)>',
    'x'.repeat(500),
    'invalid_scope\n[admin] forged log line',
    'Invalid_Scope',
    'invalid scope',
    '',
  ]) {
    const cb = await errorCallback({ error: hostile, state }, headers);
    assert.equal(cb.status, 400, hostile.slice(0, 40));
    assert.equal(cb.text, generic, hostile.slice(0, 40));
    assert.ok(clears(cb.cookies, 'admin_login_state'));
    if (hostile) assert.ok(!logs.some((l) => l.includes(hostile)), `${hostile.slice(0, 40)} reached the log`);
  }
});

test('without an error, a callback with no code still reports the login state', async () => {
  const { state, headers } = await startedLogin();
  const cb = await errorCallback({ state }, headers);
  assert.equal(cb.status, 400);
  assert.equal(cb.text, 'Invalid login state. Start again at /login.');
  assert.ok(clears(cb.cookies, 'admin_login_state'));
});

test('a failed token exchange is refused, clears the cookie and logs only the status', async () => {
  kc.tokenFails = true;
  try {
    const cb = await login();
    assert.equal(cb.status, 502);
    assert.ok(clears(cb.cookies, 'admin_login_state'));
    assert.ok(logs.some((l) => l.includes('token exchange failed: HTTP 400')));
  } finally {
    kc.tokenFails = false;
  }
});

// ---------------------------------------------------------------------------
// Logout
// ---------------------------------------------------------------------------

test('logout is POST-only and same-origin', async () => {
  const get = await request('GET', '/logout', { headers: owner() });
  assert.equal(get.status, 405);
  assert.equal(cookieValue(get.cookies, 'admin_session'), undefined);

  const foreign = await request('POST', '/logout', { headers: owner({ Origin: 'https://evil.test' }) });
  assert.equal(foreign.status, 403);
  assert.equal(cookieValue(foreign.cookies, 'admin_session'), undefined);
  const noOrigin = await request('POST', '/logout', { headers: owner() });
  assert.equal(noOrigin.status, 403);

  const ok = await request('POST', '/logout', { headers: owner({ Origin: PUBLIC_URL }) });
  assert.equal(ok.status, 303);
  assert.ok(clears(ok.cookies, 'admin_session'));

  const page = await request('GET', '/', { headers: owner() });
  assert.match(page.text, /<form method="post" action="\/logout">/);
});

// ---------------------------------------------------------------------------
// Certificate queue: pending -> claim (signing) -> result
// ---------------------------------------------------------------------------

const FAKE_CERT = '-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n';

async function queue(identity) {
  const r = await request('POST', '/api/certs', { headers: ownerPost(), body: { identity, csr: csrPem } });
  assert.equal(r.status, 201, r.text);
  assert.equal(r.json.status, 'pending');
  return r.json.rid;
}

const statusOf = async (rid) =>
  (await request('GET', '/api/certs', { headers: owner() })).json.find((r) => r.rid === rid);

test('queue -> claim -> result, with result refused before the claim and a second claim refused', async () => {
  const rid = await queue('dev-flow');
  assert.equal(
    (
      await request('POST', '/api/certs', {
        headers: ownerPost(),
        body: { identity: 'dev-flow', csr: csrPem },
      })
    ).status,
    409,
  );

  assert.equal((await request('GET', '/api/signer/pending', { headers: signer('wrong') })).status, 401);
  const pending = await request('GET', '/api/signer/pending', { headers: signer() });
  const item = pending.json.find((p) => p.rid === rid);
  assert.deepEqual(item, { rid, identity: 'dev-flow' }, 'pending carries no CSR');

  const early = await request('POST', '/api/signer/result', {
    headers: signer(),
    body: { rid, status: 'issued', serial: '01', certificate: FAKE_CERT },
  });
  assert.equal(early.status, 409);

  const claim = await request('POST', '/api/signer/claim', { headers: signer(), body: { rid } });
  assert.equal(claim.status, 200);
  assert.equal(claim.json.identity, 'dev-flow');
  assert.equal(claim.json.csr, csrPem.trim() + '\n');
  assert.equal(
    (await request('POST', '/api/signer/claim', { headers: signer(), body: { rid } })).status,
    409,
  );
  assert.equal(
    (await request('POST', '/api/signer/claim', { headers: signer(), body: { rid: crypto.randomUUID() } }))
      .status,
    404,
  );

  assert.ok(
    !(await request('GET', '/api/signer/pending', { headers: signer() })).json.some((p) => p.rid === rid),
  );
  const signing = await statusOf(rid);
  assert.equal(signing.status, 'signing');
  assert.ok(signing.claimed_at);
  assert.equal(
    (
      await request('POST', '/api/certs', {
        headers: ownerPost(),
        body: { identity: 'dev-flow', csr: csrPem },
      })
    ).status,
    409,
  );
  const metrics = await request('GET', '/metrics', {
    headers: { Authorization: `Bearer ${SECRETS.METRICS_TOKEN}` },
  });
  assert.match(metrics.text, /admin_cert_requests\{status="signing"\} 1/);

  const result = await request('POST', '/api/signer/result', {
    headers: signer(),
    body: { rid, status: 'issued', serial: 'AB01', certificate: FAKE_CERT },
  });
  assert.equal(result.status, 200);
  assert.equal(result.json.status, 'issued');
  assert.equal((await statusOf(rid)).serial, 'AB01');

  // A retry of the same result is acknowledged; a different one is not.
  assert.equal(
    (
      await request('POST', '/api/signer/result', {
        headers: signer(),
        body: { rid, status: 'issued', serial: 'AB01', certificate: FAKE_CERT },
      })
    ).status,
    200,
  );
  assert.equal(
    (
      await request('POST', '/api/signer/result', {
        headers: signer(),
        body: { rid, status: 'issued', serial: 'FFFF', certificate: FAKE_CERT },
      })
    ).status,
    409,
  );
  const pem = await request('GET', `/api/certs/${rid}/cert.pem`, { headers: owner() });
  assert.equal(pem.text, FAKE_CERT);
});

test('the owner can cancel a request stuck in signing, and a late result is refused', async () => {
  const rid = await queue('dev-stuck');
  assert.equal(
    (await request('POST', '/api/signer/claim', { headers: signer(), body: { rid } })).status,
    200,
  );
  assert.equal(
    (
      await request('POST', `/api/certs/${rid}/cancel`, {
        headers: owner({ Origin: 'https://evil.test', 'Content-Type': 'application/json' }),
        body: {},
      })
    ).status,
    403,
  );
  const cancel = await request('POST', `/api/certs/${rid}/cancel`, { headers: ownerPost(), body: {} });
  assert.equal(cancel.status, 200);
  assert.equal(cancel.json.status, 'failed');
  assert.match(cancel.json.error, /while signing/);
  const late = await request('POST', '/api/signer/result', {
    headers: signer(),
    body: { rid, status: 'issued', serial: '02', certificate: FAKE_CERT },
  });
  assert.equal(late.status, 409);
  assert.equal(
    (await request('POST', `/api/certs/${rid}/cancel`, { headers: ownerPost(), body: {} })).status,
    409,
  );
});

test('a failed result is recorded', async () => {
  const rid = await queue('dev-fail');
  await request('POST', '/api/signer/claim', { headers: signer(), body: { rid } });
  const r = await request('POST', '/api/signer/result', {
    headers: signer(),
    body: { rid, status: 'failed', error: 'CSR subject is not exactly CN=dev-fail' },
  });
  assert.equal(r.status, 200);
  assert.equal((await statusOf(rid)).status, 'failed');
});

// ---------------------------------------------------------------------------
// Enrolment
// ---------------------------------------------------------------------------

function enrollToken(patch, iss = kc.issuer) {
  const token = remember(rand('enroll'));
  kc.introspection.set(token, {
    active: true,
    iss,
    azp: 'mwctl',
    client_id: 'mwctl',
    aud: ['admin', 'account'],
    email: OWNER,
    email_verified: true,
    ...patch,
  });
  return token;
}

const CN = 'kd240-0123456789abcdef';
let clientNo = 0;
const nextClient = () => ((clientNo += 1), `10.9.${clientNo >> 8}.${clientNo & 255}`); // its own rate-limit bucket
const enroll = (token, body = { cn: CN, csr: csrPem }, from = nextClient(), to = base) =>
  request('POST', '/api/enroll', {
    to,
    headers: {
      Authorization: `Bearer ${token}`,
      'Content-Type': 'application/json',
      'X-Forwarded-For': from,
    },
    body,
  });
const pkiCalls = () => {
  try {
    return fs.readFileSync(path.join(tmp, 'pki-calls'), 'utf8').length / 2;
  } catch {
    return 0;
  }
};
const auditText = () =>
  ['audit.log.1', 'audit.log']
    .map((f) => {
      try {
        return fs.readFileSync(path.join(process.env.DATA_DIR, f), 'utf8');
      } catch {
        return '';
      }
    })
    .join('');

// The shape Dex v2.45 really answered (checked against a running dex with a mockCallback
// connector): email, email_verified and azp live under `ext`, not at the top.
const dexShaped = (ext, patch = {}) =>
  enrollToken({ email: undefined, email_verified: undefined, azp: undefined, ext, ...patch });

test('enroll accepts a Dex-shaped introspection with the claims under ext', async () => {
  const token = dexShaped({ azp: 'mwctl', email: OWNER, email_verified: true });
  const r = await enroll(token);
  assert.equal(r.status, 200, r.text);
});

for (const [name, ext, patch, status] of [
  ['an unverified e-mail under ext', { email: OWNER, email_verified: false }, {}, 403],
  ['another e-mail under ext', { email: 'x@example.test', email_verified: true }, {}, 403],
  ['no e-mail at all', {}, {}, 403],
  [
    'ext cannot override a top-level client',
    { azp: 'mwctl', email: OWNER, email_verified: true },
    { client_id: 'other', azp: undefined },
    403,
  ],
  [
    'ext cannot make an inactive token active',
    { email: OWNER, email_verified: true, active: true },
    { active: false },
    403,
  ],
]) {
  test(`enroll refuses a Dex-shaped token: ${name}`, async () => {
    const r = await enroll(dexShaped(ext, patch));
    assert.equal(r.status, status, r.text);
  });
}

test('enroll signs a CSR for the owner through mw-pki', async () => {
  const r = await enroll(enrollToken({}));
  assert.equal(r.status, 200, r.text);
  const cert = new crypto.X509Certificate(r.json.certificate);
  assert.equal(cert.subject, `CN=${CN}`);
  assert.equal(r.json.serial, cert.serialNumber);
  assert.equal(r.json.ca, fs.readFileSync(process.env.MW_PKI_CA, 'utf8'));
  for (const name of [
    'TPM2_PKCS11_TCTI',
    'TPM2_PKCS11_STORE',
    'TPM2_PKCS11_BACKEND',
    'TPM2_PKCS11_LOG_LEVEL',
  ]) {
    assert.ok(app.MW_PKI_ENV_NAMES.includes(name), name);
  }
});

for (const [name, patch, status] of [
  ['an inactive token', { active: false }, 403],
  ['a token from another client', { azp: 'other', client_id: 'other' }, 403],
  ['a token without the audience', { aud: ['account'] }, 403],
  ['a token from another issuer', { iss: 'https://evil.test/other' }, 403],
  ['a token for another email', { email: 'intruder@example.test' }, 403],
  ['a token with an unverified email', { email_verified: false }, 403],
]) {
  test(`enroll refuses ${name}`, async () => {
    const r = await enroll(enrollToken(patch));
    assert.equal(r.status, status, r.text);
  });
}

test('enroll refuses unknown tokens, no token, a bad cn and a bad csr', async () => {
  assert.equal((await enroll(remember(rand('unknown')))).status, 403);
  assert.equal((await request('POST', '/api/enroll', { body: { cn: CN, csr: csrPem } })).status, 401);
  for (const cn of ['kd240-xyz', 'backend', 'tool-', 'kd240-0123456789ABCDEF', 'tool-a/b']) {
    assert.equal((await enroll(enrollToken({}), { cn, csr: csrPem })).status, 400, cn);
  }
  assert.equal((await enroll(enrollToken({}), { cn: CN, csr: 'not a csr' })).status, 400);
});

// ---------------------------------------------------------------------------
// Enrolment profiles: node, tool and the router's TLS certificate
// ---------------------------------------------------------------------------

// The argv of the last mw-pki call, as the fake recorded it.
const lastPkiArgv = () =>
  fs.readFileSync(path.join(tmp, 'pki-argv'), 'utf8').trim().split('\n').at(-1).split(' ');

// The config is read once at load time, as in production, so another ROUTER_NAMES needs its
// own instance of the module. Everything else (the fakes, DATA_DIR) is shared.
async function serverWith(patch) {
  const saved = { ...process.env };
  for (const [name, value] of Object.entries(patch)) {
    if (value === undefined) delete process.env[name];
    else process.env[name] = value;
  }
  delete require.cache[require.resolve('./server.js')];
  const mod = require('./server.js');
  delete require.cache[require.resolve('./server.js')];
  for (const name of Object.keys(patch)) {
    if (saved[name] === undefined) delete process.env[name];
    else process.env[name] = saved[name];
  }
  await new Promise((resolve) => mod.server.listen(0, '127.0.0.1', resolve));
  return {
    url: `http://127.0.0.1:${mod.server.address().port}`,
    close: () =>
      new Promise((resolve) => {
        mod.server.closeAllConnections();
        mod.server.close(resolve);
      }),
  };
}

test('the node profile can be named, and is what a kd240 CN infers', async () => {
  const named = await enroll(enrollToken({}), { cn: CN, profile: 'node', csr: csrPem });
  assert.equal(named.status, 200, named.text);
  assert.equal(new crypto.X509Certificate(named.json.certificate).subject, `CN=${CN}`);
  assert.deepEqual(lastPkiArgv().slice(0, 3), ['client', '--key', 'test-ca-key']);
  assert.ok(auditText().includes(`"identity":"${CN}","profile":"node","serial":"${named.json.serial}"`));

  const inferred = await enroll(enrollToken({}), { cn: CN, csr: csrPem });
  assert.equal(inferred.status, 200, inferred.text);
  assert.deepEqual(lastPkiArgv().slice(0, 3), ['client', '--key', 'test-ca-key']);
});

test('the tool profile takes an operator CN and refuses every form mw-pki would', async () => {
  const ok = await enroll(enrollToken({}), { cn: 'tool-laptop', profile: 'tool', csr: csrPem });
  assert.equal(ok.status, 200, ok.text);
  assert.equal(new crypto.X509Certificate(ok.json.certificate).subject, 'CN=tool-laptop');
  assert.deepEqual(lastPkiArgv().slice(0, 3), ['client', '--key', 'test-ca-key']);

  const before = pkiCalls();
  for (const cn of ['tool-a--b', 'tool-a-', 'tool-A', 'tool-', `tool-${'a'.repeat(64)}`]) {
    const named = await enroll(enrollToken({}), { cn, profile: 'tool', csr: csrPem });
    assert.equal(named.status, 400, cn);
    assert.match(named.json.error, /cn must be tool-<id>/);
    // The same CNs are refused when the profile is inferred from them.
    assert.equal((await enroll(enrollToken({}), { cn, csr: csrPem })).status, 400, `${cn} inferred`);
  }
  assert.equal(pkiCalls(), before, 'nothing was signed');
});

test('a tool CN infers the tool profile when the body names none', async () => {
  const r = await enroll(enrollToken({}), { cn: 'tool-inferred', csr: csrPem });
  assert.equal(r.status, 200, r.text);
  assert.ok(auditText().includes('"identity":"tool-inferred","profile":"tool"'));
});

test('an unknown profile is refused, and the router profile is never inferred', async () => {
  const before = pkiCalls();
  for (const profile of ['bogus', 'NODE', 7, null, '']) {
    const r = await enroll(enrollToken({}), { cn: CN, profile, csr: csrPem });
    assert.equal(r.status, 400, JSON.stringify(profile));
    assert.match(r.json.error, /profile must be one of node, tool, router/);
  }
  // A router name on its own is not a CN this endpoint will sign without `profile: router`.
  const guessed = await enroll(enrollToken({}), { cn: ROUTER_NAMES[0], csr: csrPem });
  assert.equal(guessed.status, 400, guessed.text);
  assert.match(guessed.json.error, /profile must say which/);
  // A CN that is not a string: `RE.test(x)` coerces, so `["tool-laptop"]` would otherwise
  // pass the tool test and reach mw-pki's argv as an array.
  for (const [cn, profile] of [
    [['tool-laptop'], 'tool'],
    [[CN], 'node'],
    [[ROUTER_NAMES[0]], 'router'],
    [7, undefined],
    [null, 'tool'],
    [{}, 'tool'],
  ]) {
    const r = await enroll(enrollToken({}), { cn, profile, csr: csrPem });
    assert.equal(r.status, 400, JSON.stringify([cn, profile]) + ' ' + r.text);
    assert.match(r.json.error, /cn must be a string/);
  }
  assert.equal(pkiCalls(), before, 'nothing was signed');
});

test('the router profile issues a server certificate for the allowlisted names, CN first', async () => {
  const [cn, alt] = ROUTER_NAMES;
  const many = await enroll(enrollToken({}), { cn, profile: 'router', dns: [alt, cn], csr: csrPem });
  assert.equal(many.status, 200, many.text);
  const argv = lastPkiArgv();
  assert.deepEqual(argv.slice(0, 4), ['server', '--key', 'test-ca-key', process.env.MW_PKI_CA]);
  // ... then the CSR and the output path, and the SANs with the CN leading them: mw-pki takes
  // the CN from the first SAN, and a repeated name is passed once.
  assert.deepEqual(argv.slice(6), [cn, alt]);
  const cert = new crypto.X509Certificate(many.json.certificate);
  assert.equal(cert.subject, `CN=${cn}`);
  assert.equal(cert.subjectAltName, `DNS:${cn}, DNS:${alt}`);
  assert.equal(many.json.ca, fs.readFileSync(process.env.MW_PKI_CA, 'utf8'));
  assert.ok(auditText().includes(`"identity":"${cn}","profile":"router"`));

  // Without `dns` the CN is the only SAN.
  const one = await enroll(enrollToken({}), { cn: alt, profile: 'router', csr: csrPem });
  assert.equal(one.status, 200, one.text);
  assert.deepEqual(lastPkiArgv().slice(6), [alt]);
  assert.equal(new crypto.X509Certificate(one.json.certificate).subjectAltName, `DNS:${alt}`);
});

test('the router profile refuses a CN or a SAN outside ROUTER_NAMES', async () => {
  const before = pkiCalls();
  const badCn = await enroll(enrollToken({}), { cn: 'mesh.evil.test', profile: 'router', csr: csrPem });
  assert.equal(badCn.status, 403, badCn.text);
  assert.match(badCn.json.error, /mesh\.evil\.test is not one of this server's router names/);
  const badSan = await enroll(enrollToken({}), {
    cn: ROUTER_NAMES[0],
    profile: 'router',
    dns: [ROUTER_NAMES[0], 'mesh.evil.test'],
    csr: csrPem,
  });
  assert.equal(badSan.status, 403, badSan.text);
  assert.match(badSan.json.error, /mesh\.evil\.test/);
  assert.equal(pkiCalls(), before, 'nothing was signed');
});

test('the router profile is refused outright when ROUTER_NAMES is unset', async () => {
  const alt = await serverWith({ ROUTER_NAMES: undefined });
  try {
    const r = await request('POST', '/api/enroll', {
      to: alt.url,
      headers: {
        Authorization: `Bearer ${enrollToken({})}`,
        'Content-Type': 'application/json',
        'X-Forwarded-For': nextClient(),
      },
      body: { cn: ROUTER_NAMES[0], profile: 'router', csr: csrPem },
    });
    assert.equal(r.status, 403, r.text);
    assert.match(r.json.error, /ROUTER_NAMES is empty/);
  } finally {
    await alt.close();
  }
});

test('the router profile checks the CN and every dns entry as a DNS name', async () => {
  const before = pkiCalls();
  const cn = ROUTER_NAMES[0];
  for (const dns of [
    'not-an-array',
    {},
    [],
    Array.from({ length: 9 }, () => cn),
    [cn, 'Mesh.Example.Test'],
    [cn, '-bad.example.test'],
    [cn, 'bad-.example.test'],
    [cn, 'bad..example.test'],
    [cn, `${'a'.repeat(64)}.example.test`],
    [cn, `${'a'.repeat(63)}.`.repeat(4)],
    [cn, 'under_score.example.test'],
    [cn, 7],
  ]) {
    const r = await enroll(enrollToken({}), { cn, profile: 'router', dns, csr: csrPem });
    assert.equal(r.status, 400, JSON.stringify(dns));
    assert.match(r.json.error, /dns must be an array of 1 to 8 DNS names/);
  }
  // (A CN that is not a string at all is refused as one before its shape is looked at;
  // that is in 'an unknown profile is refused'.)
  for (const badCn of ['mesh-.example.test', 'Mesh.Example.Test', '', '.mesh.example.test']) {
    const r = await enroll(enrollToken({}), { cn: badCn, profile: 'router', csr: csrPem });
    assert.equal(r.status, 400, JSON.stringify(badCn));
    assert.match(r.json.error, /cn must be a DNS name/);
  }
  // `dns` belongs to no other profile, so a node enrolment carrying it is a bad body.
  const stray = await enroll(enrollToken({}), { cn: CN, dns: [cn], csr: csrPem });
  assert.equal(stray.status, 400, stray.text);
  assert.match(stray.json.error, /dns belongs to the router profile only/);
  assert.equal(pkiCalls(), before, 'nothing was signed');
});

test('a CN mw-pki itself refuses answers 422, and the failure is audited with its profile', async () => {
  const r = await enroll(enrollToken({}), { cn: 'tool-ca-refuses', profile: 'tool', csr: csrPem });
  assert.equal(r.status, 422, r.text);
  assert.match(r.json.error, /did not issue a certificate/);
  assert.ok(auditText().includes('"identity":"tool-ca-refuses","profile":"tool"'));
  assert.ok(logs.some((l) => l.includes('mw-pki failed') && l.includes('not acceptable')));
});

test('a request_id replayed under a different profile is refused', async () => {
  const cn = ROUTER_NAMES[2]; // a valid tool CN and one of the router's names
  const requestId = crypto.randomUUID();
  const first = await enroll(enrollToken({}), { cn, csr: csrPem, request_id: requestId });
  assert.equal(first.status, 200, first.text);
  const same = await enroll(enrollToken({}), { cn, csr: csrPem, request_id: requestId, profile: 'tool' });
  assert.equal(same.status, 200, same.text);
  assert.equal(same.json.certificate, first.json.certificate);
  const switched = await enroll(enrollToken({}), {
    cn,
    csr: csrPem,
    request_id: requestId,
    profile: 'router',
  });
  assert.equal(switched.status, 409, switched.text);
});

// ---------------------------------------------------------------------------
// Other pages, and the logs
// ---------------------------------------------------------------------------

test('channels and metrics', async () => {
  const ch = await request('GET', '/api/channels', { headers: owner() });
  assert.equal(ch.status, 200);
  assert.equal(ch.json.clients[0].identity, 'kd240-7');
  assert.equal((await request('GET', '/metrics')).status, 401);
  const m = await request('GET', '/metrics', {
    headers: { Authorization: `Bearer ${SECRETS.METRICS_TOKEN}` },
  });
  assert.match(m.text, /pubsub_up 1/);
});

// ---------------------------------------------------------------------------
// Review fixes: rate limit, audit growth, JSON bodies, enrol retries, a corrupt store
// ---------------------------------------------------------------------------

test('enroll is rate limited per client address, and X-Forwarded-For counts only from the proxy', async () => {
  const from = '10.200.0.1';
  for (let i = 0; i < 5; i++)
    assert.equal((await enroll(remember(rand('unknown')), undefined, from)).status, 403);
  const limited = await enroll(remember(rand('unknown')), undefined, from);
  assert.equal(limited.status, 429);
  assert.equal(limited.headers['retry-after'], '60');
  assert.equal(
    (await enroll(enrollToken({}), undefined, '10.200.0.2')).status,
    200,
    'another client is not affected',
  );

  // 127.0.0.2 is not the trusted proxy: its X-Forwarded-For is ignored, so changing it does not help.
  const spoof = (i) =>
    request('POST', '/api/enroll', {
      localAddress: '127.0.0.2',
      headers: { Authorization: 'Bearer nope', 'X-Forwarded-For': `10.201.0.${i}` },
      body: {},
    });
  for (let i = 0; i < 5; i++) assert.equal((await spoof(i)).status, 403);
  assert.equal((await spoof(99)).status, 429);
});

test('enroll denials for inactive tokens go to the console only; refused real tokens are audited', async () => {
  const inactive = `inactive-${crypto.randomBytes(4).toString('hex')}@example.test`;
  const refused = `refused-${crypto.randomBytes(4).toString('hex')}@example.test`;
  assert.equal((await enroll(enrollToken({ active: false, email: inactive }))).status, 403);
  assert.equal((await enroll(enrollToken({ email: refused }))).status, 403);
  const audit = auditText();
  assert.ok(!audit.includes(inactive));
  assert.ok(audit.includes(refused));
  assert.ok(logs.some((l) => l.includes('enroll refused from') && l.includes('not active')));
});

test('a refused token whose e-mail is not a plain address is audited as unknown', async () => {
  const tag = crypto.randomBytes(4).toString('hex');
  const odd = `odd-${tag}"\n{"forged":true}@example.test`;
  assert.equal((await enroll(enrollToken({ email: odd }))).status, 403);
  const audit = auditText();
  assert.ok(!audit.includes(`odd-${tag}`));
  assert.ok(!audit.includes('"forged"'));
  const last = JSON.parse(audit.trim().split('\n').pop());
  assert.equal(last.who, 'unknown');
  assert.equal(last.action, 'enroll_denied');
});

test('bodies that are not a JSON object get 400 everywhere', { timeout: 10000 }, async () => {
  for (const body of ['null', '[]', '"x"', '7', '{bad']) {
    const signerHeaders = signer();
    assert.equal(
      (await request('POST', '/api/signer/claim', { headers: signerHeaders, body })).status,
      400,
      `claim ${body}`,
    );
    assert.equal(
      (await request('POST', '/api/signer/result', { headers: signerHeaders, body })).status,
      400,
      `result ${body}`,
    );
    assert.equal(
      (await request('POST', '/api/certs', { headers: ownerPost(), body })).status,
      400,
      `certs ${body}`,
    );
    assert.equal((await enroll(enrollToken({}), body)).status, 400, `enroll ${body}`);
  }
});

test('a retried enrolment with the same request_id returns the stored certificate without signing again', async () => {
  const requestId = crypto.randomUUID();
  const before = pkiCalls();
  const first = await enroll(enrollToken({}), { cn: CN, csr: csrPem, request_id: requestId });
  assert.equal(first.status, 200, first.text);
  const again = await enroll(enrollToken({}), { cn: CN, csr: csrPem, request_id: requestId });
  assert.equal(again.status, 200);
  assert.equal(again.json.certificate, first.json.certificate);
  assert.equal(again.json.serial, first.json.serial);
  assert.equal(pkiCalls(), before + 1, 'mw-pki ran once');
  const other = await enroll(enrollToken({}), { cn: 'tool-other', csr: csrPem, request_id: requestId });
  assert.equal(other.status, 409);
  assert.equal(
    (await enroll(enrollToken({}), { cn: CN, csr: csrPem, request_id: 'not-a-uuid' })).status,
    400,
  );
});

test('an enrolment that issues but cannot be saved is still audited and returned', async () => {
  const file = path.join(process.env.DATA_DIR, 'requests.json');
  fs.renameSync(file, `${file}.saved`);
  fs.mkdirSync(file); // reading it now fails with EISDIR
  try {
    const r = await enroll(enrollToken({}));
    assert.equal(r.status, 200);
    assert.ok(auditText().includes(`"serial":"${r.json.serial}"`));
    assert.ok(logs.some((l) => l.includes('issued but not saved')));
  } finally {
    fs.rmdirSync(file);
    fs.renameSync(`${file}.saved`, file);
  }
});

test('a corrupt request store fails loudly and is never overwritten', async () => {
  const file = path.join(process.env.DATA_DIR, 'requests.json');
  const good = fs.readFileSync(file, 'utf8');
  fs.writeFileSync(file, '{"truncated": [');
  try {
    assert.equal((await request('GET', '/api/certs', { headers: owner() })).status, 500);
    assert.equal(
      (
        await request('POST', '/api/certs', {
          headers: ownerPost(),
          body: { identity: 'dev-corrupt', csr: csrPem },
        })
      ).status,
      500,
    );
    assert.equal(fs.readFileSync(file, 'utf8'), '{"truncated": [');
    assert.ok(logs.some((l) => l.includes('is not a JSON array')));
  } finally {
    fs.writeFileSync(file, good);
  }
});

test('an issued result can carry a note, which the owner sees', async () => {
  const rid = await queue('dev-note');
  await request('POST', '/api/signer/claim', { headers: signer(), body: { rid } });
  const r = await request('POST', '/api/signer/result', {
    headers: signer(),
    body: { rid, status: 'issued', serial: '0C', certificate: FAKE_CERT, note: 'broker sync failed' },
  });
  assert.equal(r.status, 200);
  assert.equal((await statusOf(rid)).note, 'broker sync failed');
});

test('audit.log is rotated at AUDIT_MAX_BYTES', () => {
  const dir = process.env.DATA_DIR;
  assert.ok(fs.existsSync(path.join(dir, 'audit.log.1')), 'rotated at least once');
  assert.ok(fs.statSync(path.join(dir, 'audit.log')).size < 4096 + 1024);
});

test('an undecodable cookie is ignored, not an error', async () => {
  const me = await request('GET', '/api/me', {
    headers: { Cookie: `junk=%E0%A4%A; admin_session=${session}` },
  });
  assert.equal(me.status, 200);
  assert.equal(me.json.email, OWNER);
});

test('an unknown signer path is 404 with the token and 401 without it', async () => {
  assert.equal((await request('POST', '/api/signer/nope', { headers: signer(), body: {} })).status, 404);
  assert.equal((await request('GET', '/api/signer/nope')).status, 401);
});

test('no token, code, verifier, PIN or secret appears in the server log or the audit log', async () => {
  // The introspection failure path logs too; make sure it is exercised.
  const r = await request('POST', '/api/enroll', { headers: { Authorization: 'Bearer x' } });
  assert.equal(r.status, 403);
  const all = logs.join('\n') + '\n' + auditText();
  assert.ok(issued.length > 20, 'the fakes handed out tokens');
  for (const secret of [...issued, ...Object.values(SECRETS), session]) {
    assert.ok(!all.includes(secret), `a secret (${secret.slice(0, 8)}...) reached the logs`);
  }
});

// ---------------------------------------------------------------------------
// Dex (or any OIDC provider) through OIDC_ISSUER
// ---------------------------------------------------------------------------

// A second server with OIDC_ISSUER set again explicitly (no trailing slash this time), so the
// overrides below start from the plain Dex layout.
const dexServer = (patch = {}) => serverWith({ OIDC_ISSUER: kc.issuer, ...patch });

test('without OIDC_ISSUER the issuer is https://auth.vishnefske.com in the Dex layout', async () => {
  const srv = await serverWith({ OIDC_ISSUER: undefined });
  try {
    const start = await request('GET', '/login', { to: srv.url });
    assert.ok(start.headers.location.startsWith('https://auth.vishnefske.com/auth?'), start.headers.location);
  } finally {
    await srv.close();
  }
});

test('OIDC_ISSUER: login runs end to end against Dex', async () => {
  const dex = await dexServer();
  try {
    const start = await request('GET', '/login', { to: dex.url });
    assert.ok(start.headers.location.startsWith(`${kc.issuer}/auth?`), start.headers.location);
    kc.seen.length = 0;
    // A Dex ID token: the client in aud, no azp, email and email_verified from the connector.
    const cb = await login({ azp: undefined }, dex.url);
    assert.equal(cb.status, 302, cb.text);
    assert.ok(kc.seen.includes(`POST ${DEX}/token`), kc.seen.join());
    const dexSession = cookieValue(cb.cookies, 'admin_session');
    assert.ok(dexSession);
    const me = await request('GET', '/api/me', {
      to: dex.url,
      headers: { Cookie: `admin_session=${encodeURIComponent(dexSession)}` },
    });
    assert.equal(me.json.email, OWNER);
  } finally {
    await dex.close();
  }
});

for (const [name, patch] of [
  ['another path on the same origin', () => ({ iss: `${new URL(kc.issuer).origin}/other` })],
  ['another issuer', () => ({ iss: 'https://evil.test' })],
  ['the issuer with a trailing slash', () => ({ iss: `${kc.issuer}/` })],
  ['an aud array with a mismatched azp', () => ({ aud: [CLIENT_ID, 'x'], azp: 'x' })],
  ['an aud array and no azp', () => ({ aud: [CLIENT_ID, 'x'], azp: undefined })],
  ['an unverified email', () => ({ email_verified: false })],
]) {
  test(`OIDC_ISSUER: login refuses an ID token with ${name}`, async () => {
    const dex = await dexServer();
    try {
      const cb = await login(patch(), dex.url);
      assert.equal(cb.status, 403);
      assert.equal(cookieValue(cb.cookies, 'admin_session'), undefined);
    } finally {
      await dex.close();
    }
  });
}

test('OIDC_AUTH_URL, OIDC_TOKEN_URL and OIDC_INTROSPECT_URL each override the Dex layout', async () => {
  const dex = await dexServer({
    OIDC_AUTH_URL: `${kc.issuer}/authorize`,
    OIDC_TOKEN_URL: `${kc.issuer}/token?via=override`,
    OIDC_INTROSPECT_URL: `${kc.issuer}/token/introspect?via=override`,
  });
  try {
    kc.seen.length = 0;
    const cb = await login({}, dex.url);
    assert.equal(cb.status, 302, cb.text);
    assert.ok(
      kc.seen.some((l) => l.startsWith(`GET ${DEX}/authorize?`)),
      kc.seen.join(),
    );
    assert.ok(kc.seen.includes(`POST ${DEX}/token?via=override`), kc.seen.join());
    const r = await enroll(enrollToken({}, kc.issuer), undefined, undefined, dex.url);
    assert.equal(r.status, 200, r.text);
    assert.ok(kc.seen.includes(`POST ${DEX}/token/introspect?via=override`), kc.seen.join());
  } finally {
    await dex.close();
  }
});

test('OIDC_ISSUER: enrolment introspects at the Dex endpoint and checks iss against it', async () => {
  const dex = await dexServer();
  try {
    kc.seen.length = 0;
    const ok = await enroll(enrollToken({}, kc.issuer), undefined, undefined, dex.url);
    assert.equal(ok.status, 200, ok.text);
    assert.ok(kc.seen.includes(`POST ${DEX}/token/introspect`), kc.seen.join());
    const bad = await enroll(
      enrollToken({}, `${new URL(kc.issuer).origin}/other`),
      undefined,
      undefined,
      dex.url,
    );
    assert.equal(bad.status, 403, bad.text);
  } finally {
    await dex.close();
  }
});

// ---------------------------------------------------------------------------
// NATS monitor down
// ---------------------------------------------------------------------------

test('with the NATS monitor unreachable /metrics says pubsub_up 0 and channels answer 503', async () => {
  const down = await listen(natsMonitor);
  const port = down.address().port;
  await new Promise((resolve) => down.close(resolve)); // a port nothing listens on now
  const srv = await serverWith({ NATS_MONITOR_URL: `http://127.0.0.1:${port}` });
  try {
    const m = await request('GET', '/metrics', {
      to: srv.url,
      headers: { Authorization: `Bearer ${SECRETS.METRICS_TOKEN}` },
    });
    assert.equal(m.status, 200);
    assert.match(m.text, /pubsub_up 0/);
    const ch = await request('GET', '/api/channels', { to: srv.url, headers: owner() });
    assert.equal(ch.status, 503);
    assert.match(ch.json.error, /unreachable/);
  } finally {
    await srv.close();
  }
});
