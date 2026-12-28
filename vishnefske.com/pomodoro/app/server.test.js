'use strict';

// Tests for the Keycloak OIDC login and logout of server.js.
// Run: node --test pomodoro/app/   (Node 18+, no dependencies)
//
// A fake Keycloak serves the authorization endpoint (records the request and
// redirects back with a code) and the token endpoint (returns an unsigned
// id_token whose claims each test can tamper with).

const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const KC_PORT = 19201;
const APP_PORT = 19210;
const KC_URL = `http://127.0.0.1:${KC_PORT}`;
const PUBLIC_URL = `http://127.0.0.1:${APP_PORT}`;
const REALM = 'testrealm';
const CLIENT_ID = 'pomodoro-test';
const CLIENT_SECRET = 'test-client-secret';
const OWNER = 'owner@example.com';
const ISSUER = `${KC_URL}/realms/${REALM}`;

const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pomodoro-test-'));

Object.assign(process.env, {
  PORT: String(APP_PORT),
  OWNER_EMAIL: OWNER,
  KEYCLOAK_URL: KC_URL,
  KEYCLOAK_REALM: REALM,
  OIDC_CLIENT_ID: CLIENT_ID,
  OIDC_CLIENT_SECRET: CLIENT_SECRET,
  PUBLIC_URL,
  SESSION_SECRET: 'test-session-secret',
  DATA_DIR: dataDir,
});

const { server } = require('./server.js');

// ---------------------------------------------------------------------------
// Fake Keycloak
// ---------------------------------------------------------------------------

const codes = new Map(); // code -> { challenge, method, nonce, verifier? }
let lastTokenRequest = null;
let tamper = (claims) => claims; // per-test hook to alter id_token claims

function b64url(obj) {
  return Buffer.from(JSON.stringify(obj)).toString('base64url');
}

// A fake provider on `base`: authorize endpoint at `authPath`, token endpoint
// at `tokenPath`, issuing id_tokens with `iss` = `issuer`.
function createFakeProvider({ base, authPath, tokenPath, issuer }) {
  return http.createServer((req, res) => {
    const url = new URL(req.url, base);
    if (req.method === 'GET' && url.pathname === authPath) {
      const q = url.searchParams;
      const code = crypto.randomBytes(8).toString('hex');
      codes.set(code, {
        challenge: q.get('code_challenge'),
        method: q.get('code_challenge_method'),
        nonce: q.get('nonce'),
      });
      const back = new URL(q.get('redirect_uri'));
      if (q.get('client_id') !== CLIENT_ID) back.searchParams.set('error', 'invalid_client');
      else back.searchParams.set('code', code);
      back.searchParams.set('state', q.get('state'));
      res.writeHead(302, { Location: back.toString() });
      return res.end();
    }
    if (req.method === 'POST' && url.pathname === tokenPath) {
      let body = '';
      req.on('data', (c) => {
        body += c;
      });
      req.on('end', () => {
        const form = new URLSearchParams(body);
        lastTokenRequest = Object.fromEntries(form);
        const entry = codes.get(form.get('code'));
        codes.delete(form.get('code'));
        if (!entry || form.get('client_secret') !== CLIENT_SECRET) {
          res.writeHead(400, { 'Content-Type': 'application/json' });
          return res.end(JSON.stringify({ error: 'invalid_grant' }));
        }
        const now = Math.floor(Date.now() / 1000);
        const claims = tamper({
          iss: issuer,
          aud: CLIENT_ID,
          azp: CLIENT_ID,
          sub: 'owner-id',
          exp: now + 300,
          iat: now,
          nonce: entry.nonce,
          email: OWNER,
          email_verified: true,
        });
        const idToken = `${b64url({ alg: 'none', typ: 'JWT' })}.${b64url(claims)}.`;
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ access_token: 'at', id_token: idToken, token_type: 'Bearer' }));
      });
      return;
    }
    res.writeHead(404);
    res.end();
  });
}

const kc = createFakeProvider({
  base: KC_URL,
  authPath: `/realms/${REALM}/protocol/openid-connect/auth`,
  tokenPath: `/realms/${REALM}/protocol/openid-connect/token`,
  issuer: ISSUER,
});

// ---------------------------------------------------------------------------
// HTTP helper (raw http so Set-Cookie arrives as an array on Node 18)
// ---------------------------------------------------------------------------

function request(urlStr, { method = 'GET', headers = {}, body } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request(urlStr, { method, headers }, (res) => {
      let data = '';
      res.setEncoding('utf8');
      res.on('data', (c) => {
        data += c;
      });
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: data }));
    });
    req.on('error', reject);
    if (body) req.write(body);
    req.end();
  });
}

function setCookies(res) {
  return res.headers['set-cookie'] || [];
}

function cookieValue(res, name) {
  const c = setCookies(res).find((s) => s.startsWith(`${name}=`));
  if (!c) return undefined;
  return c.slice(name.length + 1).split(';')[0];
}

function isCleared(res, name) {
  return setCookies(res).some((s) => s.startsWith(`${name}=;`) && /Max-Age=0/.test(s));
}

// Run a full login: /login -> fake Keycloak auth -> /auth/callback.
async function login() {
  const start = await request(`${PUBLIC_URL}/login`);
  assert.strictEqual(start.status, 302);
  const stateCookie = cookieValue(start, 'oauth_state');
  assert.ok(stateCookie, 'login sets the oauth_state cookie');
  const authUrl = new URL(start.headers.location);
  const atKc = await request(authUrl.toString());
  assert.strictEqual(atKc.status, 302);
  const callbackUrl = atKc.headers.location;
  const cb = await request(callbackUrl, { headers: { Cookie: `oauth_state=${stateCookie}` } });
  return { start, authUrl, callbackUrl, stateCookie, cb };
}

async function ownerSessionCookie() {
  tamper = (c) => c;
  const { cb } = await login();
  assert.strictEqual(cb.status, 302);
  return cookieValue(cb, 'pomodoro_session');
}

// ---------------------------------------------------------------------------

test.before(async () => {
  await new Promise((r) => kc.listen(KC_PORT, '127.0.0.1', r));
  await new Promise((r) => server.listen(APP_PORT, '127.0.0.1', r));
});

test.after(async () => {
  await new Promise((r) => server.close(r));
  await new Promise((r) => kc.close(r));
  fs.rmSync(dataDir, { recursive: true, force: true });
});

test.beforeEach(() => {
  tamper = (c) => c;
  lastTokenRequest = null;
});

test('happy path: PKCE S256 + nonce, owner gets a session', async () => {
  const { authUrl, cb } = await login();
  const q = authUrl.searchParams;
  assert.strictEqual(authUrl.origin + authUrl.pathname, `${ISSUER}/protocol/openid-connect/auth`);
  assert.strictEqual(q.get('code_challenge_method'), 'S256');
  assert.ok(q.get('nonce') && q.get('nonce').length >= 16, 'nonce present');
  assert.ok(q.get('state'), 'state present');
  assert.ok(lastTokenRequest, 'token endpoint was called');
  const verifier = lastTokenRequest.code_verifier;
  assert.ok(verifier && verifier.length >= 43 && verifier.length <= 128, 'code_verifier length per RFC 7636');
  const s256 = crypto.createHash('sha256').update(verifier).digest('base64url');
  assert.strictEqual(s256, q.get('code_challenge'));
  assert.strictEqual(lastTokenRequest.grant_type, 'authorization_code');
  assert.strictEqual(lastTokenRequest.redirect_uri, `${PUBLIC_URL}/auth/callback`);

  assert.strictEqual(cb.status, 302);
  assert.strictEqual(cb.headers.location, '/app');
  const session = setCookies(cb).find((s) => s.startsWith('pomodoro_session='));
  assert.ok(session, 'session cookie set');
  assert.match(session, /HttpOnly/);
  assert.match(session, /SameSite=Lax/);
  assert.ok(isCleared(cb, 'oauth_state'), 'state cookie cleared on success');

  const app = await request(`${PUBLIC_URL}/app`, {
    headers: { Cookie: `pomodoro_session=${cookieValue(cb, 'pomodoro_session')}` },
  });
  assert.strictEqual(app.status, 200);
  assert.match(app.body, /<form method="post" action="\/logout"/);
});

const refusals = [
  ['wrong iss', (c) => ({ ...c, iss: 'http://evil.example/realms/testrealm' })],
  ['wrong aud', (c) => ({ ...c, aud: 'other-client' })],
  ['aud array without client', (c) => ({ ...c, aud: ['a', 'b'] })],
  ['wrong azp', (c) => ({ ...c, aud: [CLIENT_ID, 'other'], azp: 'other' })],
  ['expired', (c) => ({ ...c, exp: Math.floor(Date.now() / 1000) - 10 })],
  [
    'missing exp',
    (c) => {
      const x = { ...c };
      delete x.exp;
      return x;
    },
  ],
  ['wrong nonce', (c) => ({ ...c, nonce: 'not-the-nonce' })],
  [
    'missing nonce',
    (c) => {
      const x = { ...c };
      delete x.nonce;
      return x;
    },
  ],
  ['unverified email', (c) => ({ ...c, email_verified: false })],
  ['email_verified as string', (c) => ({ ...c, email_verified: 'true' })],
  ['other email', (c) => ({ ...c, email: 'someone@example.com' })],
];

for (const [name, fn] of refusals) {
  test(`refuses id_token with ${name}`, async () => {
    tamper = fn;
    const { cb } = await login();
    assert.strictEqual(cb.status, 403);
    assert.strictEqual(cookieValue(cb, 'pomodoro_session'), undefined, 'no session issued');
    assert.ok(isCleared(cb, 'oauth_state'), 'state cookie cleared');
  });
}

test('aud array containing the client with matching azp is accepted', async () => {
  tamper = (c) => ({ ...c, aud: [CLIENT_ID, 'account'], azp: CLIENT_ID });
  const { cb } = await login();
  assert.strictEqual(cb.status, 302);
  assert.ok(cookieValue(cb, 'pomodoro_session'));
});

test('denial at Keycloak (error=access_denied) clears the state cookie', async () => {
  const start = await request(`${PUBLIC_URL}/login`);
  const stateCookie = cookieValue(start, 'oauth_state');
  const state = new URL(start.headers.location).searchParams.get('state');
  const cb = await request(
    `${PUBLIC_URL}/auth/callback?error=access_denied&state=${encodeURIComponent(state)}`,
    { headers: { Cookie: `oauth_state=${stateCookie}` } },
  );
  assert.strictEqual(cb.status, 403);
  assert.ok(isCleared(cb, 'oauth_state'));
  assert.strictEqual(cookieValue(cb, 'pomodoro_session'), undefined);
});

test('state mismatch or missing state cookie is refused and clears the cookie', async () => {
  const start = await request(`${PUBLIC_URL}/login`);
  const stateCookie = cookieValue(start, 'oauth_state');
  const bad = await request(`${PUBLIC_URL}/auth/callback?code=x&state=wrong`, {
    headers: { Cookie: `oauth_state=${stateCookie}` },
  });
  assert.strictEqual(bad.status, 400);
  assert.ok(isCleared(bad, 'oauth_state'));
  const none = await request(`${PUBLIC_URL}/auth/callback?code=x&state=wrong`);
  assert.strictEqual(none.status, 400);
  assert.ok(isCleared(none, 'oauth_state'));
});

test('token endpoint error is refused and clears the state cookie', async () => {
  const start = await request(`${PUBLIC_URL}/login`);
  const stateCookie = cookieValue(start, 'oauth_state');
  const state = new URL(start.headers.location).searchParams.get('state');
  const cb = await request(`${PUBLIC_URL}/auth/callback?code=unknown&state=${encodeURIComponent(state)}`, {
    headers: { Cookie: `oauth_state=${stateCookie}` },
  });
  assert.strictEqual(cb.status, 502);
  assert.ok(isCleared(cb, 'oauth_state'));
});

test('POST /logout from the same origin signs out', async () => {
  const session = await ownerSessionCookie();
  const res = await request(`${PUBLIC_URL}/logout`, {
    method: 'POST',
    headers: { Cookie: `pomodoro_session=${session}`, Origin: PUBLIC_URL, 'Content-Length': '0' },
  });
  assert.strictEqual(res.status, 303);
  assert.strictEqual(res.headers.location, '/');
  assert.ok(isCleared(res, 'pomodoro_session'));
});

test('POST /logout cross-origin or without Origin is refused', async () => {
  const session = await ownerSessionCookie();
  for (const origin of ['https://evil.example', 'null', undefined]) {
    const headers = { Cookie: `pomodoro_session=${session}`, 'Content-Length': '0' };
    if (origin !== undefined) headers.Origin = origin;
    const res = await request(`${PUBLIC_URL}/logout`, { method: 'POST', headers });
    assert.strictEqual(res.status, 403, `origin ${origin}`);
    assert.ok(!isCleared(res, 'pomodoro_session'), `session kept for origin ${origin}`);
  }
});

test('GET /logout does not sign out', async () => {
  const session = await ownerSessionCookie();
  const res = await request(`${PUBLIC_URL}/logout`, { headers: { Cookie: `pomodoro_session=${session}` } });
  assert.strictEqual(res.status, 302);
  assert.strictEqual(res.headers.location, '/');
  assert.deepStrictEqual(setCookies(res), []);
  const app = await request(`${PUBLIC_URL}/app`, { headers: { Cookie: `pomodoro_session=${session}` } });
  assert.strictEqual(app.status, 200);
});

test('owner-only endpoints refuse anonymous users; public ones stay open', async () => {
  const app = await request(`${PUBLIC_URL}/app`);
  assert.strictEqual(app.status, 302);
  assert.strictEqual(app.headers.location, '/login');
  const api = await request(`${PUBLIC_URL}/api/timer`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'start' }),
  });
  assert.strictEqual(api.status, 401);
  const forged = await request(`${PUBLIC_URL}/api/timer`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Cookie: 'pomodoro_session=eyJ9.forged' },
    body: JSON.stringify({ action: 'start' }),
  });
  assert.strictEqual(forged.status, 401);
  const status = await request(`${PUBLIC_URL}/api/status`);
  assert.strictEqual(status.status, 200);
  assert.strictEqual(JSON.parse(status.body).owner, OWNER);
  const home = await request(`${PUBLIC_URL}/`);
  assert.strictEqual(home.status, 200);
});

async function currentLabel() {
  return JSON.parse((await request(`${PUBLIC_URL}/api/status`)).body).label;
}

// An explicit `origin: undefined` / `type: undefined` omits that header.
function timerPost(session, opts = {}) {
  const origin = 'origin' in opts ? opts.origin : PUBLIC_URL;
  const type = 'type' in opts ? opts.type : 'application/json';
  const { body } = opts;
  const headers = { Cookie: `pomodoro_session=${session}` };
  if (origin !== undefined) headers.Origin = origin;
  if (type !== undefined) headers['Content-Type'] = type;
  return request(`${PUBLIC_URL}/api/timer`, { method: 'POST', headers, body });
}

test('owner session can drive the timer with a same-origin JSON request', async () => {
  const session = await ownerSessionCookie();
  const res = await timerPost(session, { body: JSON.stringify({ action: 'start', phase: 'work' }) });
  assert.strictEqual(res.status, 200);
  assert.strictEqual(JSON.parse(res.body).status.status, 'running');
  const lbl = await timerPost(session, {
    type: 'application/json; charset=utf-8',
    body: JSON.stringify({ action: 'label', label: 'same-origin label' }),
  });
  assert.strictEqual(lbl.status, 200);
  assert.strictEqual(await currentLabel(), 'same-origin label');
});

test('POST /api/timer refuses cross-site or non-JSON requests even with the owner cookie', async () => {
  const session = await ownerSessionCookie();
  await timerPost(session, { body: JSON.stringify({ action: 'label', label: 'before' }) });
  const evil = JSON.stringify({ action: 'label', label: 'pwned' });
  const cases = [
    [
      'text/plain form from a sibling subdomain',
      { origin: 'https://evil.127.0.0.1', type: 'text/plain', body: evil },
    ],
    ['text/plain from the same origin', { type: 'text/plain', body: evil }],
    ['urlencoded form', { type: 'application/x-www-form-urlencoded', body: evil }],
    ['no Content-Type', { type: undefined, body: evil }],
    ['JSON from another origin', { origin: 'https://evil.example', body: evil }],
    ['JSON with Origin null', { origin: 'null', body: evil }],
    ['JSON without Origin', { origin: undefined, body: evil }],
  ];
  for (const [name, opts] of cases) {
    const res = await timerPost(session, opts);
    assert.strictEqual(res.status, 403, name);
    assert.strictEqual(await currentLabel(), 'before', `timer unchanged: ${name}`);
  }
});

test('framing protection on /app', async () => {
  const session = await ownerSessionCookie();
  const app = await request(`${PUBLIC_URL}/app`, { headers: { Cookie: `pomodoro_session=${session}` } });
  assert.strictEqual(app.status, 200);
  assert.match(app.headers['content-security-policy'] || '', /frame-ancestors 'none'/);
  assert.strictEqual(app.headers['x-frame-options'], 'DENY');
});

// ---------------------------------------------------------------------------
// Generic OIDC_ISSUER (Dex): the app config is read at module load, so each
// variant runs server.js as a child process against a fake Dex (no /realms;
// /auth and /token).
// ---------------------------------------------------------------------------

const { spawn } = require('node:child_process');

const DEX_PORT = 19202;
const DEX_URL = `http://127.0.0.1:${DEX_PORT}`;
const DEX_APP_PORT = 19211;

const dex = createFakeProvider({
  base: DEX_URL,
  authPath: '/auth',
  tokenPath: '/token',
  issuer: DEX_URL,
});

// Same as dex, but at non-default endpoint paths (for OIDC_AUTH_URL/TOKEN_URL).
const DEX_ALT_PORT = 19203;
const DEX_ALT_URL = `http://127.0.0.1:${DEX_ALT_PORT}`;
const dexAlt = createFakeProvider({
  base: DEX_ALT_URL,
  authPath: '/custom/authorize',
  tokenPath: '/custom/oauth/token',
  issuer: DEX_ALT_URL,
});

function startApp(port, env) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pomodoro-dex-'));
  const child = spawn(process.execPath, [path.join(__dirname, 'server.js')], {
    env: {
      PATH: process.env.PATH,
      PORT: String(port),
      OWNER_EMAIL: OWNER,
      OIDC_CLIENT_ID: CLIENT_ID,
      OIDC_CLIENT_SECRET: CLIENT_SECRET,
      PUBLIC_URL: `http://127.0.0.1:${port}`,
      SESSION_SECRET: 'test-session-secret',
      DATA_DIR: dir,
      ...env,
    },
    stdio: ['ignore', 'pipe', 'inherit'],
  });
  const ready = new Promise((resolve, reject) => {
    child.once('error', reject);
    child.stdout.on('data', (d) => {
      if (String(d).includes('listening')) resolve();
    });
  });
  const stop = async () => {
    const exited = new Promise((r) => child.once('exit', r));
    child.kill();
    await exited;
    fs.rmSync(dir, { recursive: true, force: true });
  };
  return ready.then(() => ({ base: `http://127.0.0.1:${port}`, stop }));
}

// /login -> provider auth endpoint -> /auth/callback against the app at `base`.
async function loginAt(base) {
  const start = await request(`${base}/login`);
  assert.strictEqual(start.status, 302);
  const stateCookie = cookieValue(start, 'oauth_state');
  const authUrl = new URL(start.headers.location);
  const atProvider = await request(authUrl.toString());
  assert.strictEqual(atProvider.status, 302);
  const cb = await request(atProvider.headers.location, {
    headers: { Cookie: `oauth_state=${stateCookie}` },
  });
  return { authUrl, cb };
}

test.describe('generic OIDC_ISSUER (Dex)', () => {
  let app;
  test.before(async () => {
    await new Promise((r) => dex.listen(DEX_PORT, '127.0.0.1', r));
    // A trailing slash on OIDC_ISSUER is stripped; KEYCLOAK_* is ignored.
    app = await startApp(DEX_APP_PORT, {
      OIDC_ISSUER: `${DEX_URL}/`,
      KEYCLOAK_URL: 'http://127.0.0.1:1',
      KEYCLOAK_REALM: 'ignored',
    });
  });
  test.after(async () => {
    await app.stop();
    await new Promise((r) => dex.close(r));
  });

  test('end-to-end login uses ${issuer}/auth and ${issuer}/token', async () => {
    const { authUrl, cb } = await loginAt(app.base);
    assert.strictEqual(authUrl.origin + authUrl.pathname, `${DEX_URL}/auth`);
    assert.strictEqual(authUrl.searchParams.get('code_challenge_method'), 'S256');
    assert.ok(lastTokenRequest, 'fake Dex token endpoint was called');
    assert.strictEqual(cb.status, 302);
    assert.strictEqual(cb.headers.location, '/app');
    assert.ok(cookieValue(cb, 'pomodoro_session'));
  });

  test('rejects a token whose iss is the Keycloak-style realm URL', async () => {
    tamper = (c) => ({ ...c, iss: `${DEX_URL}/realms/${REALM}` });
    const { cb } = await loginAt(app.base);
    assert.strictEqual(cb.status, 403);
    assert.strictEqual(cookieValue(cb, 'pomodoro_session'), undefined);
  });

  test('rejects a token whose iss has a different origin', async () => {
    tamper = (c) => ({ ...c, iss: 'http://evil.example' });
    const { cb } = await loginAt(app.base);
    assert.strictEqual(cb.status, 403);
  });

  test('accepts a missing azp only when aud is exactly the client', async () => {
    tamper = (c) => {
      const x = { ...c };
      delete x.azp;
      return x;
    };
    const ok = await loginAt(app.base);
    assert.strictEqual(ok.cb.status, 302, 'single aud, no azp');
    assert.ok(cookieValue(ok.cb, 'pomodoro_session'));

    tamper = (c) => {
      const x = { ...c, aud: [CLIENT_ID] };
      delete x.azp;
      return x;
    };
    assert.strictEqual((await loginAt(app.base)).cb.status, 302, 'aud array of just the client');

    for (const aud of [[CLIENT_ID, 'other'], 'other', ['other']]) {
      tamper = (c) => {
        const x = { ...c, aud };
        delete x.azp;
        return x;
      };
      const res = await loginAt(app.base);
      assert.strictEqual(res.cb.status, 403, `aud ${JSON.stringify(aud)} without azp`);
      assert.strictEqual(cookieValue(res.cb, 'pomodoro_session'), undefined);
    }
  });

  test('the other claim checks still apply', async () => {
    for (const fn of [
      (c) => ({ ...c, nonce: 'nope' }),
      (c) => ({ ...c, email_verified: false }),
      (c) => ({ ...c, email: 'someone@example.com' }),
      (c) => ({ ...c, azp: 'other' }),
      (c) => ({ ...c, exp: Math.floor(Date.now() / 1000) - 10 }),
    ]) {
      tamper = fn;
      assert.strictEqual((await loginAt(app.base)).cb.status, 403);
    }
  });
});

test.describe('OIDC_AUTH_URL / OIDC_TOKEN_URL overrides', () => {
  let app;
  test.before(async () => {
    await new Promise((r) => dexAlt.listen(DEX_ALT_PORT, '127.0.0.1', r));
    app = await startApp(DEX_APP_PORT + 1, {
      OIDC_ISSUER: DEX_ALT_URL,
      OIDC_AUTH_URL: `${DEX_ALT_URL}/custom/authorize`,
      OIDC_TOKEN_URL: `${DEX_ALT_URL}/custom/oauth/token`,
    });
  });
  test.after(async () => {
    await app.stop();
    await new Promise((r) => dexAlt.close(r));
  });

  test('login goes through the overridden endpoints', async () => {
    const { authUrl, cb } = await loginAt(app.base);
    assert.strictEqual(authUrl.origin + authUrl.pathname, `${DEX_ALT_URL}/custom/authorize`);
    assert.strictEqual(cb.status, 302);
    assert.ok(cookieValue(cb, 'pomodoro_session'));
  });
});

test.describe('Keycloak config unchanged without OIDC_ISSUER', () => {
  let app;
  test.before(async () => {
    app = await startApp(DEX_APP_PORT + 2, { KEYCLOAK_URL: KC_URL, KEYCLOAK_REALM: REALM });
  });
  test.after(() => app.stop());

  test('uses the realm issuer and protocol/openid-connect endpoints', async () => {
    const { authUrl, cb } = await loginAt(app.base);
    assert.strictEqual(authUrl.origin + authUrl.pathname, `${ISSUER}/protocol/openid-connect/auth`);
    assert.strictEqual(cb.status, 302);
    assert.ok(cookieValue(cb, 'pomodoro_session'));
  });

  test('a Dex-style iss is refused', async () => {
    tamper = (c) => ({ ...c, iss: KC_URL });
    assert.strictEqual((await loginAt(app.base)).cb.status, 403);
  });
});

test.describe('OIDC_ISSUER wins over KEYCLOAK_*', () => {
  let app;
  test.before(async () => {
    await new Promise((r) => dex.listen(DEX_PORT, '127.0.0.1', r));
    app = await startApp(DEX_APP_PORT + 3, {
      OIDC_ISSUER: DEX_URL,
      KEYCLOAK_URL: KC_URL,
      KEYCLOAK_REALM: REALM,
    });
  });
  test.after(async () => {
    await app.stop();
    await new Promise((r) => dex.close(r));
  });

  test('authorize goes to the generic issuer, not Keycloak', async () => {
    const { authUrl } = await loginAt(app.base);
    assert.strictEqual(authUrl.origin + authUrl.pathname, `${DEX_URL}/auth`);
  });
});
