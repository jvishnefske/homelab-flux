'use strict';

// vishnefske admin: the owner's console for the edge pub/sub.
// - Login: the OIDC provider at OIDC_ISSUER, Dex on this site (code flow with PKCE and a nonce,
//   client "admin"); only OWNER_EMAIL
//   with a verified email gets in. Sign-out is a same-origin POST.
// - Channels: live connections and totals from the NATS monitor port (/varz, /connz).
// - Certificates: the owner pastes a CSR (key made on their machine). The request is
//   queued (pending); the signer on the Wyse claims it (signing), runs `edge-ca issue`
//   and posts the certificate back (issued or failed).
//   The CA key never leaves the Wyse TPM, and this service never sees a private key.
// - Audit: every request and every signer result is appended to audit.log.
// - /metrics (bearer METRICS_TOKEN) for Prometheus. Grafana panels are embedded from GRAFANA_URL.
// - Enrolment: POST /api/enroll takes a CSR with the operator's bearer token from
//   `mwctl auth token` (Dex, checked by introspection) and signs it at once with the
//   mesh CA key on the TPM. `profile` says which mesh certificate: a board's (node), an
//   operator tool's (tool) or the router's TLS certificate (router, names from ROUTER_NAMES).
//   This server never touches the TPM itself: it runs `mw-pki` (middleware repo), whose CA
//   key is a SecureChip, so every TPM use goes through that trait.
// Zero npm dependencies: built-in http, crypto, fs, path, child_process and global fetch (Node 18+).

const http = require('http');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const net = require('net');
const path = require('path');
const { execFile } = require('child_process');

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------

const env = process.env;
const PORT = parseInt(env.PORT || '8080', 10);
const PUBLIC_URL = (env.PUBLIC_URL || `http://localhost:${PORT}`).replace(/\/$/, '');
const SECURE_COOKIES = PUBLIC_URL.startsWith('https://');
const REDIRECT_URI = `${PUBLIC_URL}/auth/callback`;

const OWNER_EMAIL = (env.OWNER_EMAIL || '').toLowerCase();
const OIDC_CLIENT_ID = env.OIDC_CLIENT_ID || 'admin';
const OIDC_CLIENT_SECRET = env.OIDC_CLIENT_SECRET || '';
// The OIDC provider's issuer (Dex: https://auth.<site>). Its endpoints default to Dex's layout
// (<issuer>/auth, /token, /token/introspect) and can each be overridden.
const OIDC_ISSUER = (env.OIDC_ISSUER || 'https://auth.vishnefske.com').replace(/\/$/, '');
const OIDC_AUTH_URL = env.OIDC_AUTH_URL || `${OIDC_ISSUER}/auth`;
const OIDC_TOKEN_URL = env.OIDC_TOKEN_URL || `${OIDC_ISSUER}/token`;

const SESSION_SECRET = env.SESSION_SECRET || crypto.randomBytes(32).toString('hex');
const SESSION_TTL_MS = 12 * 60 * 60 * 1000; // admin sessions: 12 hours
const NATS_MONITOR_URL = (env.NATS_MONITOR_URL || 'http://pubsub:8222').replace(/\/$/, '');
const GRAFANA_URL = (env.GRAFANA_URL || '').replace(/\/$/, '');
const GRAFANA_DASHBOARD = env.GRAFANA_DASHBOARD || 'pubsub';
const SIGNER_TOKEN = env.SIGNER_TOKEN || '';
const METRICS_TOKEN = env.METRICS_TOKEN || '';
const DATA_DIR = env.DATA_DIR || path.join(__dirname, 'data');
const REQUESTS_FILE = path.join(DATA_DIR, 'requests.json');
const AUDIT_FILE = path.join(DATA_DIR, 'audit.log');
// audit.log moves to audit.log.1 (replacing it) when it reaches this size, so the volume that
// also holds requests.json cannot be filled through the log.
const AUDIT_MAX_BYTES = parseInt(env.AUDIT_MAX_BYTES || String(10 * 1024 * 1024), 10);
// Addresses (or CIDRs) of the reverse proxy (Traefik). Only a request from one of them has its
// client address taken from X-Forwarded-For (the rightmost entry, the one the proxy added).
const TRUSTED_PROXIES = parseProxies(env.TRUSTED_PROXY || '');

// Enrolment (POST /api/enroll). Off until MW_PKI_BIN, MW_PKI_KEY and MW_PKI_CA are set.
const OIDC_INTROSPECT_URL = env.OIDC_INTROSPECT_URL || `${OIDC_ISSUER}/token/introspect`;
const ENROLL_CLIENT_ID = env.ENROLL_CLIENT_ID || 'mwctl'; // the client the token must come from
const ENROLL_AUDIENCE = env.ENROLL_AUDIENCE || OIDC_CLIENT_ID; // and be meant for (an audience mapper)
const MW_PKI_BIN = env.MW_PKI_BIN || '';
const MW_PKI_KEY = env.MW_PKI_KEY || ''; // the CA key's label on the token
const MW_PKI_CA = env.MW_PKI_CA || ''; // the CA certificate, PEM
// mw-pki's token settings and PIN, passed through to it and nothing else.
// tpm2-pkcs11 reads TPM2_PKCS11_TCTI, _STORE, _BACKEND (edge-ca uses esysdb: no FAPI probing)
// and _LOG_LEVEL; tpm2-tools reads TPM2TOOLS_TCTI.
const MW_PKI_ENV_NAMES = [
  'PKCS11_MODULE',
  'PKCS11_TOKEN',
  'MW_PKI_PIN',
  'SOFTHSM2_CONF',
  'TPM2_PKCS11_STORE',
  'TPM2_PKCS11_TCTI',
  'TPM2_PKCS11_BACKEND',
  'TPM2_PKCS11_LOG_LEVEL',
  'TPM2TOOLS_TCTI',
  'TSS2_LOG',
];
// What /api/enroll can issue. `node` and `tool` are client certificates (mw-pki client),
// `router` is the mesh router's TLS server certificate (mw-pki server). A profile is optional
// in the body and then inferred from the CN, but `router` is never inferred: a server
// certificate is issued only when it is asked for by name.
const ENROLL_PROFILES = ['node', 'tool', 'router'];
// The CNs the client profiles accept. These mirror mw-pki's own client_cn_ok exactly, because
// a CN this server takes and mw-pki refuses would come back as a confusing 422: `tool-<id>`
// is 1 to 63 of [a-z0-9-] starting with [a-z0-9], with no trailing and no doubled dash.
const NODE_CN_RE = /^kd240-[0-9a-f]{16}$/;
const TOOL_CN_RE = /^tool-(?=[a-z0-9-]{1,63}$)[a-z0-9](?:-?[a-z0-9])*$/;
// The DNS names a router certificate may carry, comma-separated (CN and every requested SAN
// must be one of them), e.g. ROUTER_NAMES=mesh.updates.vishnefske.com. Empty, the default,
// refuses the router profile outright.
const ROUTER_NAMES = (env.ROUTER_NAMES || '')
  .split(',')
  .map((x) => x.trim())
  .filter(Boolean);
const MAX_ROUTER_SANS = 8;
const DNS_LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
// /api/enroll per client address: a burst, then a steady rate. It is reachable without a session
// and each call costs an introspection round trip, so it is limited before anything else.
const ENROLL_BURST = parseInt(env.ENROLL_RATE_BURST || '10', 10);
const ENROLL_PER_MIN = parseInt(env.ENROLL_RATE_PER_MIN || '10', 10);

const IDENTITY_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;
const RID_RE = /^[0-9a-f-]{36}$/;
// A request is open (blocks a second request for the same identity) until it is issued or failed.
const OPEN_STATUSES = ['pending', 'signing'];
const STATUSES = ['pending', 'signing', 'issued', 'failed'];
const MAX_BODY = 64 * 1024;
const MAX_CSR = 8 * 1024;
const MAX_CERT = 16 * 1024;

for (const [name, value] of Object.entries({
  OWNER_EMAIL,
  OIDC_CLIENT_SECRET,
  SIGNER_TOKEN,
  METRICS_TOKEN,
})) {
  if (!value) console.warn(`[admin] WARNING: ${name} is not set; the related function is disabled`);
}

// ---------------------------------------------------------------------------
// Request queue and audit log (JSON file in DATA_DIR)
// ---------------------------------------------------------------------------

// Only a missing file is an empty store. A file that does not parse stops every request that
// needs the store (500), so the next save cannot replace the history with an empty list.
function loadRequests() {
  let text;
  try {
    text = fs.readFileSync(REQUESTS_FILE, 'utf8');
  } catch (err) {
    if (err.code === 'ENOENT') return [];
    throw err;
  }
  try {
    const list = JSON.parse(text);
    if (Array.isArray(list)) return list;
  } catch {
    /* reported below */
  }
  throw new Error(
    `${REQUESTS_FILE} is not a JSON array; refusing to use or overwrite it (repair or move it by hand)`,
  );
}

function saveRequests(list) {
  fs.mkdirSync(DATA_DIR, { recursive: true });
  const tmp = `${REQUESTS_FILE}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(list, null, 2));
  fs.renameSync(tmp, REQUESTS_FILE);
}

// audit.log keeps who was refused, but only as a plain e-mail address: anything else the
// identity provider sent is recorded as "unknown". The address is rebuilt from a fixed alphabet,
// so no byte of the provider's answer is copied into the file as it came.
const AUDIT_EMAIL = /^[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,253}$/;
const AUDIT_ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789._%+-@';
function auditIdentity(email) {
  const text = String(email || '').toLowerCase();
  if (!AUDIT_EMAIL.test(text)) return 'unknown';
  return Array.from(text, (c) => AUDIT_ALPHABET[AUDIT_ALPHABET.indexOf(c)]).join('');
}

function audit(who, action, detail) {
  fs.mkdirSync(DATA_DIR, { recursive: true });
  try {
    if (fs.statSync(AUDIT_FILE).size >= AUDIT_MAX_BYTES) fs.renameSync(AUDIT_FILE, `${AUDIT_FILE}.1`);
  } catch (err) {
    if (err.code !== 'ENOENT') throw err;
  }
  fs.appendFileSync(
    AUDIT_FILE,
    JSON.stringify({ at: new Date().toISOString(), who, action, ...detail }) + '\n',
  );
}

function publicRequest(r) {
  // Never return the CSR's bytes or the certificate here; /api/certs/:rid/cert.pem serves the cert.
  return {
    rid: r.rid,
    identity: r.identity,
    requested_by: r.requested_by,
    requested_at: r.requested_at,
    status: r.status,
    claimed_at: r.claimed_at || null,
    serial: r.serial || null,
    error: r.error || null,
    note: r.note || null,
    completed_at: r.completed_at || null,
  };
}

// ---------------------------------------------------------------------------
// Cookies & signed sessions (same scheme as the pomodoro app)
// ---------------------------------------------------------------------------

function sign(value) {
  return `${value}.${crypto.createHmac('sha256', SESSION_SECRET).update(value).digest('base64url')}`;
}

function unsign(signed) {
  if (!signed || !signed.includes('.')) return null;
  const i = signed.lastIndexOf('.');
  const value = signed.slice(0, i);
  const expected = crypto.createHmac('sha256', SESSION_SECRET).update(value).digest('base64url');
  const a = Buffer.from(signed.slice(i + 1));
  const b = Buffer.from(expected);
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return null;
  return value;
}

// A Map, not a plain object: the names come from the client, and a name such as `__proto__`
// must stay a cookie name instead of reaching an object's prototype.
function parseCookies(req) {
  const out = new Map();
  for (const part of (req.headers.cookie || '').split(';')) {
    const idx = part.indexOf('=');
    if (idx < 0) continue;
    try {
      out.set(part.slice(0, idx).trim(), decodeURIComponent(part.slice(idx + 1).trim()));
    } catch {
      /* ignore undecodable cookie */
    }
  }
  return out;
}

function cookie(name, value, maxAgeMs) {
  const parts = [
    `${name}=${encodeURIComponent(value)}`,
    'Path=/',
    'HttpOnly',
    'SameSite=Lax',
    `Max-Age=${Math.floor(maxAgeMs / 1000)}`,
  ];
  if (SECURE_COOKIES) parts.push('Secure');
  return parts.join('; ');
}

function makeSession(email) {
  const payload = Buffer.from(JSON.stringify({ email, exp: Date.now() + SESSION_TTL_MS })).toString(
    'base64url',
  );
  return sign(payload);
}

function readSession(req) {
  const value = unsign(parseCookies(req).get('admin_session'));
  if (!value) return null;
  try {
    const s = JSON.parse(Buffer.from(value, 'base64url').toString('utf8'));
    return s.exp > Date.now() ? s : null;
  } catch {
    return null;
  }
}

function currentOwner(req) {
  const s = readSession(req);
  return s && OWNER_EMAIL && s.email === OWNER_EMAIL ? OWNER_EMAIL : null;
}

function bearerOk(req, expected) {
  if (!expected) return false;
  const m = /^Bearer (.+)$/.exec(req.headers.authorization || '');
  if (!m) return false;
  const a = Buffer.from(m[1]);
  const b = Buffer.from(expected);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

// ---------------------------------------------------------------------------
// Responses
// ---------------------------------------------------------------------------

const SECURITY_HEADERS = {
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'same-origin',
  'Content-Security-Policy': [
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    `frame-src ${GRAFANA_URL || "'none'"}`,
    "frame-ancestors 'none'",
  ].join('; '),
};

function send(res, status, body, headers = {}) {
  res.writeHead(status, { ...SECURITY_HEADERS, ...headers });
  res.end(body);
}

function json(res, status, obj) {
  send(res, status, JSON.stringify(obj), { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
}

function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (c) => {
      size += c.length;
      if (size > limit) {
        reject(Object.assign(new Error('body too large'), { status: 413 }));
        req.destroy();
      } else {
        chunks.push(c);
      }
    });
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });
}

// ---------------------------------------------------------------------------
// OIDC login (authorization code flow with PKCE S256 and a nonce)
// ---------------------------------------------------------------------------

const LOGIN_STATE_TTL_MS = 10 * 60 * 1000;
const CLEAR_STATE = cookie('admin_login_state', '', 0);

// The state cookie carries everything the callback must match: state (CSRF), the PKCE
// verifier (the code is useless without it) and the nonce (binds the ID token to this login).
// It is HMAC-signed and HttpOnly; none of it is secret from the browser that started the login.
function startLogin(res) {
  const login = {
    state: crypto.randomBytes(16).toString('hex'),
    verifier: crypto.randomBytes(32).toString('base64url'),
    nonce: crypto.randomBytes(16).toString('hex'),
    exp: Date.now() + LOGIN_STATE_TTL_MS,
  };
  const params = new URLSearchParams({
    client_id: OIDC_CLIENT_ID,
    redirect_uri: REDIRECT_URI,
    response_type: 'code',
    scope: 'openid email profile',
    state: login.state,
    nonce: login.nonce,
    code_challenge: crypto.createHash('sha256').update(login.verifier).digest('base64url'),
    code_challenge_method: 'S256',
  });
  send(res, 302, '', {
    Location: `${OIDC_AUTH_URL}?${params}`,
    'Set-Cookie': cookie(
      'admin_login_state',
      sign(Buffer.from(JSON.stringify(login)).toString('base64url')),
      LOGIN_STATE_TTL_MS,
    ),
  });
}

function readLoginState(req) {
  const value = unsign(parseCookies(req).get('admin_login_state'));
  if (!value) return null;
  try {
    const s = JSON.parse(Buffer.from(value, 'base64url').toString('utf8'));
    return s.exp > Date.now() && s.state && s.verifier && s.nonce ? s : null;
  } catch {
    return null;
  }
}

// The JWT's payload as a claims object; {} for anything else (a payload of `null`, a number or
// an array is no claims set, and idTokenRefusal reads properties of what this returns).
function decodeJwt(jwt) {
  try {
    const claims = JSON.parse(Buffer.from(jwt.split('.')[1], 'base64url').toString('utf8'));
    return claims !== null && typeof claims === 'object' && !Array.isArray(claims) ? claims : {};
  } catch {
    return {};
  }
}

// Why the ID token's claims do not belong to this login, or null when they do (OIDC Core 3.1.3.7).
// The token comes straight from the provider's token endpoint over TLS in exchange for our code and
// client secret, which the spec accepts in place of checking the signature; these checks keep a
// token for another client, issuer or login from being accepted.
function idTokenRefusal(c, nonce) {
  if (c.iss !== OIDC_ISSUER) return 'wrong issuer';
  const aud = Array.isArray(c.aud) ? c.aud : c.aud ? [c.aud] : [];
  if (!aud.includes(OIDC_CLIENT_ID)) return 'wrong audience';
  if (c.azp !== undefined ? c.azp !== OIDC_CLIENT_ID : aud.length > 1) return 'wrong authorized party';
  if (typeof c.exp !== 'number' || c.exp * 1000 <= Date.now()) return 'expired';
  if (typeof c.nonce !== 'string' || c.nonce !== nonce) return 'wrong nonce';
  return null;
}

function endCallback(res, status, text) {
  // Every callback outcome clears the one-time state cookie.
  return send(res, status, text, { 'Content-Type': 'text/plain', 'Set-Cookie': CLEAR_STATE });
}

// When the provider will not issue a code at all it redirects here with `error`, `error_description`
// and the state, and no code (RFC 6749 4.1.2.1, OIDC Core 3.1.2.6). Saying "invalid login state"
// for that hides the cause: a provider that answers invalid_scope looks exactly like a forged
// callback. The error code is shown, so the owner can see what to fix.
const OIDC_ERROR_RE = /^[a-z_]{1,64}$/; // the shape of the codes the specs define

// The page and the log carry nothing but the code, and only in the specs' shape. Everything in
// that redirect is attacker-controllable, and error_description is the provider's prose, which is no
// more ours to copy than the token endpoint's body; the code alone names the cause.
function oidcErrorText(raw) {
  const code = OIDC_ERROR_RE.test(raw) ? raw : 'error';
  // access_denied is the one refusal that is the person's own: they cancelled, or the provider will
  // not let this account in. Nothing is wrong with the request, so 403, not 400. Every other code
  // (invalid_scope, unauthorized_client, unsupported_response_type) means our authorization
  // request was not one the provider would honour: 400, as for a callback we cannot make sense of.
  if (code === 'access_denied') {
    return {
      code,
      status: 403,
      text: 'Sign-in was cancelled or refused at the identity provider (access_denied). Start again at /login.',
    };
  }
  return {
    code,
    status: 400,
    text: `Sign-in was refused by the identity provider (${code}). Start again at /login.`,
  };
}

async function handleCallback(req, res, url) {
  const code = url.searchParams.get('code');
  const returnedState = url.searchParams.get('state');
  const login = readLoginState(req);
  const error = url.searchParams.get('error');
  if (error !== null) {
    // With no code there is nothing to exchange, so the state is not a gate here: a forged error
    // redirect can show this page and nothing else. It is still worth knowing whether the refusal
    // belonged to a login we started. Anyone can send one, so this goes to the console log only,
    // like a made-up enrolment token, and cannot grow audit.log.
    const matched = login && returnedState ? returnedState === login.state : null;
    const refusal = oidcErrorText(error);
    console.warn(
      `[admin] login refused by the identity provider: ${refusal.code} (state ${matched === null ? 'missing' : matched ? 'matched' : 'did not match'})`,
    );
    return endCallback(res, refusal.status, refusal.text);
  }
  if (!code || !returnedState || !login || returnedState !== login.state) {
    return endCallback(res, 400, 'Invalid login state. Start again at /login.');
  }
  try {
    const tokenResp = await fetch(OIDC_TOKEN_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({
        code,
        client_id: OIDC_CLIENT_ID,
        client_secret: OIDC_CLIENT_SECRET,
        redirect_uri: REDIRECT_URI,
        grant_type: 'authorization_code',
        code_verifier: login.verifier,
      }),
      signal: AbortSignal.timeout(10000),
    });
    if (!tokenResp.ok) {
      // Only the status: the body is the provider's, and is not ours to copy into logs.
      console.error(`[admin] token exchange failed: HTTP ${tokenResp.status}`);
      return endCallback(res, 502, 'Could not complete login with the identity provider.');
    }
    const claims = decodeJwt((await tokenResp.json()).id_token || '');
    const refusal = idTokenRefusal(claims, login.nonce);
    if (refusal) {
      audit('unknown', 'login_rejected', { reason: refusal });
      return endCallback(
        res,
        403,
        'The sign-in provider returned an ID token that does not match this login.',
      );
    }
    const email = (claims.email || '').toLowerCase();
    if (!OWNER_EMAIL || claims.email_verified !== true || email !== OWNER_EMAIL) {
      const reason = claims.email_verified === true ? 'not the owner' : 'e-mail not verified';
      audit(auditIdentity(email), 'login_denied', { reason });
      return endCallback(res, 403, 'This account is not allowed to use the admin console.');
    }
    // From here the account is the configured owner, so that is what is recorded.
    audit(OWNER_EMAIL, 'login', {});
    return send(res, 302, '', {
      Location: '/',
      'Set-Cookie': [cookie('admin_session', makeSession(OWNER_EMAIL), SESSION_TTL_MS), CLEAR_STATE],
    });
  } catch (err) {
    console.error('[admin] callback error:', err.message);
    return endCallback(res, 500, 'Unexpected error during login.');
  }
}

// ---------------------------------------------------------------------------
// Channels: NATS monitor port
// ---------------------------------------------------------------------------

async function natsGet(p) {
  const r = await fetch(NATS_MONITOR_URL + p, { signal: AbortSignal.timeout(3000) });
  if (!r.ok) throw new Error(`NATS ${p} returned ${r.status}`);
  return r.json();
}

async function channelsSnapshot() {
  const [varz, connz] = await Promise.all([natsGet('/varz'), natsGet('/connz?limit=1024')]);
  const clients = (connz.connections || []).map((c) => ({
    cid: c.cid,
    identity: c.authorized_user || c.name || `cid-${c.cid}`,
    ip: c.ip,
    uptime: c.uptime,
    subscriptions: c.subscriptions,
    in_msgs: c.in_msgs,
    out_msgs: c.out_msgs,
    in_bytes: c.in_bytes,
    out_bytes: c.out_bytes,
    pending_bytes: c.pending_bytes,
  }));
  return {
    connections: varz.connections,
    total_connections: varz.total_connections,
    in_msgs: varz.in_msgs,
    out_msgs: varz.out_msgs,
    in_bytes: varz.in_bytes,
    out_bytes: varz.out_bytes,
    subscriptions: varz.subscriptions,
    slow_consumers: varz.slow_consumers,
    max_connections: varz.max_connections,
    clients,
  };
}

// ---------------------------------------------------------------------------
// Prometheus text exposition
// ---------------------------------------------------------------------------

function labelValue(s) {
  return String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/\n/g, '\\n');
}

async function metricsText() {
  const lines = [];
  const gauge = (name, help, value, labels = '') => {
    if (lines.length === 0 || !lines.some((l) => l === `# HELP ${name} ${help}`)) {
      lines.push(`# HELP ${name} ${help}`);
      lines.push(`# TYPE ${name} ${name.endsWith('_total') ? 'counter' : 'gauge'}`);
    }
    lines.push(`${name}${labels} ${Number(value) || 0}`);
  };
  try {
    const s = await channelsSnapshot();
    gauge('pubsub_up', 'NATS monitor reachable (1) or not (0)', 1);
    gauge('pubsub_connections', 'Open client connections', s.connections);
    gauge('pubsub_connections_total', 'Client connections accepted since start', s.total_connections);
    gauge('pubsub_subscriptions', 'Active subscriptions', s.subscriptions);
    gauge('pubsub_in_msgs_total', 'Messages received by the broker', s.in_msgs);
    gauge('pubsub_out_msgs_total', 'Messages sent by the broker', s.out_msgs);
    gauge('pubsub_in_bytes_total', 'Bytes received by the broker', s.in_bytes);
    gauge('pubsub_out_bytes_total', 'Bytes sent by the broker', s.out_bytes);
    gauge('pubsub_slow_consumers_total', 'Clients disconnected or flagged as slow', s.slow_consumers);
    const perUser = new Map();
    for (const c of s.clients) {
      const u = perUser.get(c.identity) || { connections: 0, in_msgs: 0, out_msgs: 0 };
      u.connections += 1;
      u.in_msgs += c.in_msgs || 0;
      u.out_msgs += c.out_msgs || 0;
      perUser.set(c.identity, u);
    }
    for (const [user, u] of perUser) {
      const labels = `{identity="${labelValue(user)}"}`;
      gauge(
        'pubsub_identity_connections',
        'Open connections per certificate identity',
        u.connections,
        labels,
      );
      gauge('pubsub_identity_in_msgs_total', 'Messages received per identity', u.in_msgs, labels);
      gauge('pubsub_identity_out_msgs_total', 'Messages sent per identity', u.out_msgs, labels);
    }
  } catch {
    gauge('pubsub_up', 'NATS monitor reachable (1) or not (0)', 0);
  }
  const reqs = loadRequests();
  for (const status of STATUSES) {
    gauge(
      'admin_cert_requests',
      'Certificate requests by status',
      reqs.filter((r) => r.status === status).length,
      `{status="${status}"}`,
    );
  }
  return lines.join('\n') + '\n';
}

// ---------------------------------------------------------------------------
// Certificate requests
// ---------------------------------------------------------------------------

function validCsr(csr) {
  return (
    typeof csr === 'string' &&
    csr.length <= MAX_CSR &&
    /^-----BEGIN CERTIFICATE REQUEST-----[\s\S]+-----END CERTIFICATE REQUEST-----\s*$/.test(csr.trim())
  );
}

function validCertificate(pem) {
  return (
    typeof pem === 'string' &&
    pem.length <= MAX_CERT &&
    /^-----BEGIN CERTIFICATE-----[\s\S]+-----END CERTIFICATE-----/.test(pem.trim())
  );
}

// ---------------------------------------------------------------------------
// Enrolment: bearer token from mwctl, signed at once by mw-pki on the TPM
// ---------------------------------------------------------------------------

function enrollConfigured() {
  return Boolean(MW_PKI_BIN && MW_PKI_KEY && MW_PKI_CA && OIDC_CLIENT_SECRET && OWNER_EMAIL);
}

// The provider's view of the token (RFC 7662). The admin client authenticates with its secret.
async function introspect(token) {
  const basic = Buffer.from(
    `${encodeURIComponent(OIDC_CLIENT_ID)}:${encodeURIComponent(OIDC_CLIENT_SECRET)}`,
  ).toString('base64');
  const r = await fetch(OIDC_INTROSPECT_URL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded', Authorization: `Basic ${basic}` },
    body: new URLSearchParams({ token, token_type_hint: 'access_token' }),
    signal: AbortSignal.timeout(5000),
  });
  if (!r.ok) throw new Error(`introspection answered HTTP ${r.status}`);
  return flattenIntrospection(await r.json());
}

// Dex (RFC 7662 at /token/introspect) answers with `email`, `email_verified` and `azp` nested
// under `ext`, where other providers put them at the top. Lift exactly those three, and only when the
// top level lacks them, so `ext` can never override `active`, `iss`, `aud` or `client_id`.
function flattenIntrospection(c) {
  if (!c || typeof c !== 'object' || !c.ext || typeof c.ext !== 'object') return c;
  const out = { ...c };
  for (const k of ['email', 'email_verified', 'azp']) {
    if (out[k] === undefined && c.ext[k] !== undefined) out[k] = c.ext[k];
  }
  return out;
}

// Why the introspected token may not enrol, or null when it may.
function enrollRefusal(c) {
  if (!c || c.active !== true) return 'the token is not active';
  if (c.iss !== OIDC_ISSUER) return 'the token is from another issuer';
  // Dex reports the same client in `azp` and `client_id`; a token where they disagree is not
  // one it issued.
  if (c.azp && c.client_id && c.azp !== c.client_id) return 'the token names two different clients';
  if ((c.azp || c.client_id) !== ENROLL_CLIENT_ID) return `the token is not from client ${ENROLL_CLIENT_ID}`;
  const aud = Array.isArray(c.aud) ? c.aud : c.aud ? [c.aud] : [];
  if (!aud.includes(ENROLL_AUDIENCE)) return `the token is not meant for ${ENROLL_AUDIENCE}`;
  if (c.email_verified !== true || String(c.email || '').toLowerCase() !== OWNER_EMAIL)
    return 'this account may not enrol boards';
  return null;
}

// Which certificate a CN asks for when the body names no profile. `router` is deliberately
// not inferred here: the router's TLS names are not something a CN can claim by itself.
function inferProfile(cn) {
  if (cn.startsWith('kd240-')) return 'node';
  if (cn.startsWith('tool-')) return 'tool';
  return null;
}

// A record written before profiles existed carries none; its CN says which one it was.
function recordProfile(r) {
  return r.profile || inferProfile(r.identity);
}

// A DNS name as a router certificate may carry it: 1 to 253 characters of lowercase letters,
// digits, dots and hyphens, in labels of at most 63 that neither start nor end with a hyphen.
function validDnsName(name) {
  return (
    typeof name === 'string' &&
    name.length >= 1 &&
    name.length <= 253 &&
    name.split('.').every((label) => DNS_LABEL_RE.test(label))
  );
}

// The router's TLS certificate: the CN and every requested SAN must be a DNS name (checked
// first, so a malformed name is never compared against the allowlist) and must appear in
// ROUTER_NAMES. mw-pki takes the CN from the first SAN, so the CN leads the list.
function routerPlan(cn, dns) {
  if (ROUTER_NAMES.length === 0)
    return { status: 403, error: 'this server issues no router certificates (ROUTER_NAMES is empty)' };
  if (!validDnsName(cn)) return { status: 400, error: 'cn must be a DNS name for the router profile' };
  const names = dns === undefined ? [cn] : dns;
  if (
    !Array.isArray(names) ||
    names.length < 1 ||
    names.length > MAX_ROUTER_SANS ||
    !names.every(validDnsName)
  ) {
    return { status: 400, error: `dns must be an array of 1 to ${MAX_ROUTER_SANS} DNS names` };
  }
  const sans = [...new Set([cn, ...names])];
  const refused = sans.find((n) => !ROUTER_NAMES.includes(n));
  if (refused) return { status: 403, error: `${refused} is not one of this server's router names` };
  return { profile: 'router', sans };
}

// What to issue for this body: { profile, sans } (sans null for a client certificate), or
// { status, error } to answer with instead. Nothing here has a side effect.
function enrollPlan(body) {
  const bad = (error) => ({ status: 400, error });
  if (body.profile !== undefined && !ENROLL_PROFILES.includes(body.profile))
    return bad(`profile must be one of ${ENROLL_PROFILES.join(', ')}`);
  const cn = body.cn;
  // Before any regex: `RE.test(x)` coerces, so `["tool-laptop"]` would pass a CN test and
  // then reach mw-pki's argv as an array.
  if (typeof cn !== 'string') return bad('cn must be a string');
  const profile = body.profile || inferProfile(cn);
  if (!profile) return bad('cn must be kd240-<16 hex digits> or tool-<id>, or profile must say which');
  if (body.dns !== undefined && profile !== 'router') return bad('dns belongs to the router profile only');
  if (profile === 'router') return routerPlan(cn, body.dns);
  if (profile === 'node') {
    return NODE_CN_RE.test(cn) ? { profile, sans: null } : bad('cn must be kd240-<16 hex digits>');
  }
  return TOOL_CN_RE.test(cn)
    ? { profile, sans: null }
    : bad('cn must be tool-<id>: 1 to 63 of [a-z0-9-], no leading, trailing or doubled dash');
}

// Each entry is an address or an address/prefix-length; anything else stops the server at start
// with a TRUSTED_PROXY error rather than being read loosely (`10.0.0.0/8x` as /8) or failing
// inside BlockList with an error that does not name the setting.
function parseProxies(list) {
  const block = new net.BlockList();
  for (const item of list
    .split(',')
    .map((x) => x.trim())
    .filter(Boolean)) {
    const m = /^([^/]+)(?:\/(\d{1,3}))?$/.exec(item);
    const version = m ? net.isIP(m[1]) : 0;
    if (!version) throw new Error(`TRUSTED_PROXY: not an address or CIDR: ${item}`);
    const type = version === 6 ? 'ipv6' : 'ipv4';
    if (m[2] === undefined) {
      block.addAddress(m[1], type);
      continue;
    }
    const bits = Number(m[2]);
    if (bits > (version === 6 ? 128 : 32))
      throw new Error(`TRUSTED_PROXY: prefix length out of range: ${item}`);
    block.addSubnet(m[1], bits, type);
  }
  return block;
}

function plainAddress(a) {
  return String(a || '').replace(/^::ffff:(?=\d+\.)/, '');
}

function clientAddress(req) {
  const peer = plainAddress(req.socket.remoteAddress);
  const type = net.isIP(peer) === 6 ? 'ipv6' : 'ipv4';
  if (!net.isIP(peer) || !TRUSTED_PROXIES.check(peer, type)) return peer;
  const forwarded = String(req.headers['x-forwarded-for'] || '')
    .split(',')
    .map((x) => plainAddress(x.trim()));
  const last = forwarded[forwarded.length - 1];
  return net.isIP(last) ? last : peer;
}

const buckets = new Map(); // client address -> { tokens, at }

// True when `addr` has used up its budget. Full buckets are dropped, which bounds the map to
// the clients that are actually busy; past a hard cap new clients are refused, not admitted.
function rateLimited(addr) {
  const now = Date.now();
  const refill = (b) => Math.min(ENROLL_BURST, b.tokens + ((now - b.at) * ENROLL_PER_MIN) / 60000);
  if (buckets.size > 1000) for (const [k, b] of buckets) if (refill(b) >= ENROLL_BURST) buckets.delete(k);
  if (!buckets.has(addr) && buckets.size > 10000) return true;
  const b = buckets.get(addr) || { tokens: ENROLL_BURST, at: now };
  b.tokens = refill(b);
  b.at = now;
  buckets.set(addr, b);
  if (b.tokens < 1) return true;
  b.tokens -= 1;
  return false;
}

// One signing at a time: the TPM serialises anyway, and a queue keeps errors per request.
let pkiQueue = Promise.resolve();

function runPki(args, timeoutMs) {
  const childEnv = { PATH: env.PATH || '/usr/bin:/bin', HOME: env.HOME || os.tmpdir() };
  for (const name of MW_PKI_ENV_NAMES) if (env[name] !== undefined) childEnv[name] = env[name];
  return new Promise((resolve, reject) => {
    execFile(
      MW_PKI_BIN,
      args,
      { env: childEnv, timeout: timeoutMs, maxBuffer: 64 * 1024 },
      (err, stdout, stderr) => {
        if (err)
          reject(
            new Error(
              String(stderr || err.message)
                .trim()
                .slice(0, 300),
            ),
          );
        else resolve(stdout);
      },
    );
  });
}

// The leaf certificate (PEM) for `csr`, issued with the CA key on the token: `mw-pki client`
// as `cn` (clientAuth) when `sans` is null, otherwise `mw-pki server` with those SANs
// (serverAuth, its CN taken from the first one).
function signWithPki(csr, cn, sans) {
  const job = pkiQueue.then(async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'enroll-'));
    try {
      const csrPath = path.join(dir, 'board.csr');
      const outPath = path.join(dir, 'board.crt');
      fs.writeFileSync(csrPath, csr, { mode: 0o600 });
      await runPki(
        sans
          ? ['server', '--key', MW_PKI_KEY, MW_PKI_CA, csrPath, outPath, ...sans]
          : ['client', '--key', MW_PKI_KEY, MW_PKI_CA, csrPath, cn, outPath],
        60000,
      );
      return fs.readFileSync(outPath, 'utf8');
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  pkiQueue = job.catch(() => {});
  return job;
}

const enrollsInFlight = new Set(); // request_ids being signed right now

// A repeat of an enrolment that already issued (the client lost the answer and retried with the
// same request_id) gets the stored certificate instead of a second signing.
function priorEnrolment(requestId) {
  return requestId ? loadRequests().find((r) => r.via === 'mwctl' && r.request_id === requestId) : undefined;
}

async function handleEnroll(req, res) {
  if (!enrollConfigured()) return json(res, 503, { error: 'enrolment is not configured on this server' });
  if (rateLimited(clientAddress(req))) {
    return send(res, 429, JSON.stringify({ error: 'too many enrolment attempts; wait a minute' }), {
      'Content-Type': 'application/json',
      'Retry-After': '60',
    });
  }
  const m = /^Bearer ([A-Za-z0-9._~+/=-]{1,8192})$/.exec(req.headers.authorization || '');
  if (!m) return json(res, 401, { error: 'a bearer token is required (mwctl auth token)' });
  let claims;
  try {
    claims = await introspect(m[1]);
  } catch (err) {
    console.error('[admin] introspection failed:', err.message);
    return json(res, 502, { error: 'could not check the token with the sign-in provider' });
  }
  const refusal = enrollRefusal(claims);
  if (refusal) {
    // Anyone can send an inactive or made-up token; those go to the console log only, so they
    // cannot grow audit.log. A real token that is refused is worth an audit line.
    if (!claims || claims.active !== true)
      console.warn(`[admin] enroll refused from ${JSON.stringify(clientAddress(req))}: ${refusal}`);
    else audit(auditIdentity(claims.email), 'enroll_denied', { reason: refusal });
    return json(res, 403, { error: refusal });
  }
  // enrollRefusal accepted only the owner's verified e-mail, so the owner is who this is.
  const who = OWNER_EMAIL;
  const body = await readJson(req, res, MAX_BODY);
  if (body === undefined) return undefined;
  const plan = enrollPlan(body);
  if (plan.error) return json(res, plan.status, { error: plan.error });
  if (!validCsr(body.csr)) return json(res, 400, { error: 'csr must be a PEM certificate request' });
  if (
    body.request_id !== undefined &&
    (typeof body.request_id !== 'string' || !UUID_RE.test(body.request_id))
  ) {
    return json(res, 400, { error: 'request_id must be a lowercase UUID' });
  }
  const csr = body.csr.trim() + '\n';
  const csrHash = crypto.createHash('sha256').update(csr).digest('hex');
  // Everything that can fail without side effects happens before mw-pki signs.
  const ca = fs.readFileSync(MW_PKI_CA, 'utf8');
  const prior = priorEnrolment(body.request_id);
  if (prior) {
    if (
      prior.requested_by !== who ||
      prior.identity !== body.cn ||
      prior.csr_sha256 !== csrHash ||
      recordProfile(prior) !== plan.profile
    ) {
      return json(res, 409, { error: 'request_id was already used for a different enrolment' });
    }
    audit(who, 'enroll_repeated', {
      rid: prior.rid,
      identity: prior.identity,
      profile: recordProfile(prior),
      serial: prior.serial,
    });
    return json(res, 200, { certificate: prior.certificate, ca, serial: prior.serial });
  }
  if (body.request_id && enrollsInFlight.has(body.request_id)) {
    return json(res, 409, { error: 'this request_id is being signed right now; retry in a moment' });
  }
  if (body.request_id) enrollsInFlight.add(body.request_id);
  try {
    return await enrollSign(res, who, body, csr, csrHash, ca, plan);
  } finally {
    enrollsInFlight.delete(body.request_id);
  }
}

async function enrollSign(res, who, body, csr, csrHash, ca, plan) {
  let certificate;
  try {
    certificate = await signWithPki(csr, body.cn, plan.sans);
  } catch (err) {
    console.error('[admin] mw-pki failed:', err.message);
    audit(who, 'enroll_failed', { identity: body.cn, profile: plan.profile });
    return json(res, 422, { error: 'the CA did not issue a certificate for this request' });
  }
  let serial = null;
  try {
    serial = new crypto.X509Certificate(certificate).serialNumber;
  } catch {
    /* mw-pki wrote it; a parse failure here only loses the serial in the log */
  }
  const now = new Date().toISOString();
  const rec = {
    rid: crypto.randomUUID(),
    request_id: body.request_id || null,
    identity: body.cn,
    profile: plan.profile,
    requested_by: who,
    requested_at: now,
    status: 'issued',
    serial,
    certificate,
    csr_sha256: csrHash,
    completed_at: now,
    via: 'mwctl',
  };
  // The certificate exists now: record that first, then the request list, and hand the
  // certificate back even if the list cannot be saved.
  audit(who, 'cert_enrolled', {
    rid: rec.rid,
    identity: rec.identity,
    profile: rec.profile,
    serial,
    via: 'mwctl',
  });
  try {
    const list = loadRequests();
    list.push(rec);
    saveRequests(list);
  } catch (err) {
    console.error(`[admin] enrolment ${rec.rid} issued but not saved to the request list: ${err.message}`);
  }
  return json(res, 200, { certificate, ca, serial });
}

// ---------------------------------------------------------------------------
// Pages
// ---------------------------------------------------------------------------

const PAGE = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>vishnefske admin</title>
<style>
body{font:14px/1.4 system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
header{background:#1d2330;color:#fff;padding:12px 20px;display:flex;justify-content:space-between;align-items:center}
header a,header button{color:#cfd6e4}
header form{display:inline;margin:0}
header button{background:none;padding:0;text-decoration:underline;font:inherit}
main{padding:20px;display:grid;gap:20px;max-width:1200px;margin:auto}
section{background:#fff;border-radius:8px;padding:16px;box-shadow:0 1px 2px #0001;overflow-x:auto}
h2{margin:0 0 12px;font-size:16px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:12px}
.card{border:1px solid #e3e7ee;border-radius:6px;padding:10px}
.card b{display:block;font-size:22px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:6px;border-bottom:1px solid #eef1f5;font-size:13px;white-space:nowrap}
input,textarea{width:100%;box-sizing:border-box;font:13px monospace;padding:6px;margin:4px 0 8px}
button{padding:8px 14px;background:#1d2330;color:#fff;border:0;border-radius:5px;cursor:pointer}
pre{background:#f1f3f7;padding:8px;overflow-x:auto}
.grafana{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px}
iframe{width:100%;height:240px;border:0}
.muted{color:#6b7385}
.bad{color:#b00020}
</style></head>
<body>
<header><b>vishnefske · middleware admin</b><span><span id="who" class="muted"></span> · <form method="post" action="/logout"><button>sign out</button></form></span></header>
<main>
<section>
  <h2>Channels</h2>
  <div class="cards" id="cards"></div>
  <p class="bad" id="chanerr"></p>
  <table><thead><tr><th>identity</th><th>client ip</th><th>uptime</th><th>subs</th><th>in msgs</th><th>out msgs</th><th>in bytes</th><th>out bytes</th></tr></thead><tbody id="conns"></tbody></table>
</section>
<section>
  <h2>Grafana</h2>
  <div class="grafana" id="panels"></div>
  <p class="muted" id="panelsnote"></p>
</section>
<section>
  <h2>Provision an mTLS client certificate</h2>
  <p class="muted">The key is made on your machine and never leaves it. Create the key and CSR, then paste the CSR below. The Wyse signs it with the edge CA.</p>
  <pre>openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout &lt;id&gt;.key -out &lt;id&gt;.csr -subj "/CN=&lt;id&gt;"</pre>
  <form id="prov">
    <label>Identity (the device id, which must equal the CSR's CN)<input id="identity" pattern="[a-z0-9][a-z0-9-]{0,62}" required></label>
    <label>CSR (PEM)<textarea id="csr" rows="6" required></textarea></label>
    <button>Queue request</button> <span id="provmsg" class="muted"></span>
  </form>
</section>
<section>
  <h2>Certificate requests</h2>
  <p class="muted">pending: waiting for the Wyse. signing: the Wyse has claimed it and is running edge-ca; it never goes back to pending by itself, so a request that stays in signing needs a look on the Wyse (<code>sudo edge-ca list</code>, the signer's journal) before you cancel it.</p>
  <table><thead><tr><th>requested</th><th>by</th><th>identity</th><th>status</th><th>serial</th><th>certificate</th><th></th></tr></thead><tbody id="reqs"></tbody></table>
</section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const el = (tag, text, cls) => { const e = document.createElement(tag); if (text != null) e.textContent = String(text); if (cls) e.className = cls; return e; };
const LOGIN = 'login';
const STUCK_MS = 10 * 60 * 1000; // the signer polls every ~15 s; ten minutes in signing is not normal
function fmtBytes(n) { n = Number(n) || 0; const u = ['B', 'KB', 'MB', 'GB']; let i = 0; while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; } return n.toFixed(i ? 1 : 0) + ' ' + u[i]; }
function fmtUptime(s) { return String(s || ''); }
async function api(path, opts) {
  const r = await fetch(path, Object.assign({ credentials: 'same-origin' }, opts || {}));
  if (r.status === 401) { location.href = '/login'; throw new Error(LOGIN); }
  const body = r.headers.get('content-type') && r.headers.get('content-type').includes('json') ? await r.json() : null;
  if (!r.ok) throw new Error((body && body.error) || ('HTTP ' + r.status));
  return body;
}
async function refreshChannels() {
  try {
    const d = await api('/api/channels');
    const cards = $('cards'); cards.replaceChildren();
    [['connections', d.connections], ['connects since start', d.total_connections], ['in msgs', d.in_msgs], ['out msgs', d.out_msgs],
     ['in', fmtBytes(d.in_bytes)], ['out', fmtBytes(d.out_bytes)], ['subscriptions', d.subscriptions], ['slow consumers', d.slow_consumers]]
      .forEach(([k, v]) => { const c = el('div', null, 'card'); c.append(el('b', v), el('span', k, 'muted')); cards.append(c); });
    const tb = $('conns'); tb.replaceChildren();
    for (const c of d.clients) {
      const tr = el('tr');
      [c.identity, c.ip, fmtUptime(c.uptime), c.subscriptions, c.in_msgs, c.out_msgs, fmtBytes(c.in_bytes), fmtBytes(c.out_bytes)].forEach((v) => tr.append(el('td', v)));
      tb.append(tr);
    }
    $('chanerr').textContent = '';
  } catch (e) { if (e.message !== LOGIN) $('chanerr').textContent = 'Broker metrics unavailable: ' + e.message; }
}
async function refreshCerts() {
  try {
    const list = await api('/api/certs');
    const tb = $('reqs'); tb.replaceChildren();
    for (const r of list) {
      const tr = el('tr');
      const stuck = r.status === 'signing' && r.claimed_at && Date.now() - Date.parse(r.claimed_at) > STUCK_MS;
      const status = r.status + (r.claimed_at && r.status === 'signing' ? ' since ' + r.claimed_at.replace('T', ' ').slice(11, 19) : '') + (r.error ? ' (' + r.error + ')' : '') + (r.note ? ' (note: ' + r.note + ')' : '');
      tr.append(el('td', r.requested_at.replace('T', ' ').slice(0, 19)), el('td', r.requested_by), el('td', r.identity), el('td', stuck ? status + ' (stuck?)' : status, stuck ? 'bad' : null), el('td', r.serial || ''));
      const td = el('td');
      if (r.status === 'issued') { const a = el('a', 'download .crt'); a.href = '/api/certs/' + encodeURIComponent(r.rid) + '/cert.pem'; td.append(a); }
      const act = el('td');
      if (r.status === 'pending' || r.status === 'signing') {
        const b = el('button', 'cancel');
        b.addEventListener('click', () => cancelRequest(r));
        act.append(b);
      }
      tr.append(td, act); tb.append(tr);
    }
  } catch (e) { if (e.message !== LOGIN) console.error(e); }
}
async function cancelRequest(r) {
  const warn = r.status === 'signing'
    ? 'The Wyse claimed this request and may already have issued it. Check "sudo edge-ca list" there first. Cancel anyway?'
    : 'Cancel this request?';
  if (!confirm(warn)) return;
  try {
    await api('/api/certs/' + encodeURIComponent(r.rid) + '/cancel', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  } catch (e) { if (e.message !== LOGIN) alert('Cancel failed: ' + e.message); }
  refreshCerts();
}
async function setupPanels() {
  const cfg = await api('/api/config');
  const box = $('panels');
  if (!cfg.grafana_url) { $('panelsnote').textContent = 'GRAFANA_URL is not set.'; return; }
  for (const id of [1, 2, 3, 4]) {
    const f = document.createElement('iframe');
    f.src = cfg.grafana_url + '/d-solo/' + encodeURIComponent(cfg.grafana_dashboard) + '/pubsub?orgId=1&panelId=' + id + '&refresh=30s&theme=light';
    f.loading = 'lazy';
    box.append(f);
  }
}
$('prov').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('provmsg').textContent = '';
  try {
    await api('/api/certs', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ identity: $('identity').value.trim(), csr: $('csr').value.trim() }) });
    $('provmsg').textContent = 'Queued. The Wyse signs it within about a minute.';
    $('csr').value = '';
    refreshCerts();
  } catch (err) { if (err.message !== LOGIN) $('provmsg').textContent = 'Failed: ' + err.message; }
});
(async () => {
  try { const me = await api('/api/me'); $('who').textContent = me.email; } catch (e) { return; }
  refreshChannels(); refreshCerts(); setupPanels();
  setInterval(refreshChannels, 5000);
  setInterval(refreshCerts, 10000);
})();
</script>
</body></html>`;

// ---------------------------------------------------------------------------
// Signer protocol: pending -> claim (signing) -> result (issued | failed)
// ---------------------------------------------------------------------------

// The claim makes signing at-most-once per request: a request leaves `pending` before the
// signer runs edge-ca, so a signer that cannot post its result never signs it a second time.
// A request in `signing` is never put back to pending automatically (that could issue twice);
// the owner can see it and cancel it after checking the Wyse.

// The body as a plain JSON object, or undefined once it has answered the client itself.
// (JSON.parse never yields undefined, so the signal cannot be confused with a body.)
async function readJson(req, res, limit) {
  let body;
  try {
    body = JSON.parse(await readBody(req, limit));
  } catch (err) {
    json(res, err.status || 400, { error: 'bad body' });
    return undefined;
  }
  if (body === null || typeof body !== 'object' || Array.isArray(body)) {
    json(res, 400, { error: 'the body must be a JSON object' });
    return undefined;
  }
  return body;
}

async function handleSignerClaim(req, res) {
  const body = await readJson(req, res, 4096);
  if (body === undefined) return undefined;
  const list = loadRequests();
  const r =
    typeof body.rid === 'string' && RID_RE.test(body.rid) ? list.find((x) => x.rid === body.rid) : null;
  if (!r) return json(res, 404, { error: 'no request with that rid' });
  if (r.status !== 'pending') return json(res, 409, { error: `the request is ${r.status}, not pending` });
  r.status = 'signing';
  r.claimed_at = new Date().toISOString();
  saveRequests(list);
  audit('signer', 'cert_claimed', { rid: r.rid, identity: r.identity });
  return json(res, 200, { rid: r.rid, identity: r.identity, csr: r.csr });
}

// A repeat of a result the server already took (the signer's first POST landed but its answer
// was lost) is acknowledged, so the signer can drop it from its journal.
function sameResult(r, body) {
  if (r.status !== body.status) return false;
  return body.status === 'failed' || r.serial === body.serial;
}

async function handleSignerResult(req, res) {
  const body = await readJson(req, res, MAX_CERT + 4096);
  if (body === undefined) return undefined;
  const list = loadRequests();
  const r =
    typeof body.rid === 'string' && RID_RE.test(body.rid) ? list.find((x) => x.rid === body.rid) : null;
  if (!r) return json(res, 404, { error: 'no request with that rid' });
  if (r.status !== 'signing') {
    if (sameResult(r, body)) return json(res, 200, publicRequest(r));
    return json(res, 409, {
      error: `the request is ${r.status}; results are taken only for claimed (signing) requests`,
    });
  }
  if (body.status === 'issued') {
    if (!validCertificate(body.certificate) || typeof body.serial !== 'string' || body.serial.length > 128) {
      return json(res, 400, { error: 'issued results need certificate and serial' });
    }
    r.status = 'issued';
    r.serial = body.serial;
    r.certificate = body.certificate.trim() + '\n';
    // e.g. edge-ca issued the certificate but its broker sync failed: the owner should look.
    if (body.note !== undefined) r.note = String(body.note).slice(0, 300);
  } else if (body.status === 'failed') {
    r.status = 'failed';
    r.error = String(body.error || 'signing failed').slice(0, 300);
  } else {
    return json(res, 400, { error: 'status must be issued or failed' });
  }
  r.completed_at = new Date().toISOString();
  saveRequests(list);
  audit('signer', `cert_${r.status}`, {
    rid: r.rid,
    identity: r.identity,
    serial: r.serial || null,
    error: r.error || null,
    note: r.note || null,
  });
  return json(res, 200, publicRequest(r));
}

// The owner gives up on an open request. For `signing` the Wyse may already have issued the
// certificate; the page asks the owner to check there first. A late result is then refused.
function handleCancel(res, who, rid) {
  const list = loadRequests();
  const r = list.find((x) => x.rid === rid);
  if (!r) return json(res, 404, { error: 'no request with that rid' });
  if (!OPEN_STATUSES.includes(r.status))
    return json(res, 409, { error: `the request is already ${r.status}` });
  const was = r.status;
  r.status = 'failed';
  r.error = was === 'signing' ? 'cancelled by the owner while signing' : 'cancelled by the owner';
  r.completed_at = new Date().toISOString();
  saveRequests(list);
  audit(who, 'cert_cancelled', { rid: r.rid, identity: r.identity, was });
  return json(res, 200, publicRequest(r));
}

// Browsers send Origin on every POST, so a cross-site form or fetch shows a foreign one.
function sameOrigin(req) {
  return req.headers.origin === PUBLIC_URL;
}

// Same-origin JSON only; a cross-site form cannot set Content-Type: application/json.
function sameOriginJson(req) {
  return sameOrigin(req) && (req.headers['content-type'] || '').startsWith('application/json');
}

// ---------------------------------------------------------------------------
// Router
// ---------------------------------------------------------------------------

async function route(req, res) {
  const url = new URL(req.url, PUBLIC_URL);
  const p = url.pathname;
  const m = req.method;

  if (m === 'GET' && p === '/healthz') return send(res, 200, 'ok\n', { 'Content-Type': 'text/plain' });

  if (m === 'GET' && p === '/login') return startLogin(res);
  if (m === 'GET' && p === '/auth/callback') return handleCallback(req, res, url);
  if (p === '/logout') {
    // POST only, and same-origin: a link or a cross-site form must not sign the owner out.
    if (m !== 'POST') return send(res, 405, 'use POST\n', { Allow: 'POST', 'Content-Type': 'text/plain' });
    if (!sameOrigin(req)) return send(res, 403, 'bad origin\n', { 'Content-Type': 'text/plain' });
    return send(res, 303, '', { Location: '/login', 'Set-Cookie': cookie('admin_session', '', 0) });
  }

  // Prometheus: bearer token, not the session cookie.
  if (m === 'GET' && p === '/metrics') {
    if (!bearerOk(req, METRICS_TOKEN))
      return send(res, 401, 'unauthorized\n', { 'Content-Type': 'text/plain' });
    return send(res, 200, await metricsText(), { 'Content-Type': 'text/plain; version=0.0.4' });
  }

  // Board enrolment from `just provision`: the operator's bearer token, not a session cookie.
  if (m === 'POST' && p === '/api/enroll') return handleEnroll(req, res);

  // Signer (on the Wyse): bearer token.
  if (p.startsWith('/api/signer/')) {
    if (!bearerOk(req, SIGNER_TOKEN)) return json(res, 401, { error: 'unauthorized' });
    if (m === 'GET' && p === '/api/signer/pending') {
      // No CSR here: the signer gets it from the claim, so it cannot sign without claiming.
      const pending = loadRequests()
        .filter((r) => r.status === 'pending')
        .map((r) => ({ rid: r.rid, identity: r.identity }));
      return json(res, 200, pending);
    }
    if (m === 'POST' && p === '/api/signer/claim') return handleSignerClaim(req, res);
    if (m === 'POST' && p === '/api/signer/result') return handleSignerResult(req, res);
    return json(res, 404, { error: 'not found' });
  }

  // Everything below needs the owner's session.
  const who = currentOwner(req);

  if (m === 'GET' && p === '/') {
    if (!who) return send(res, 302, '', { Location: '/login' });
    return send(res, 200, PAGE, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
  }

  if (p.startsWith('/api/')) {
    if (!who) return json(res, 401, { error: 'login required' });

    if (m === 'GET' && p === '/api/me') return json(res, 200, { email: who });
    if (m === 'GET' && p === '/api/config') {
      return json(res, 200, { grafana_url: GRAFANA_URL || null, grafana_dashboard: GRAFANA_DASHBOARD });
    }
    if (m === 'GET' && p === '/api/channels') {
      try {
        return json(res, 200, await channelsSnapshot());
      } catch (err) {
        return json(res, 503, { error: `NATS monitor unreachable: ${err.message}` });
      }
    }
    if (m === 'GET' && p === '/api/certs') {
      return json(res, 200, loadRequests().slice().reverse().map(publicRequest));
    }
    if (m === 'POST' && p === '/api/certs') {
      if (!sameOriginJson(req)) return json(res, 403, { error: 'bad origin or content type' });
      const body = await readJson(req, res, MAX_BODY);
      if (body === undefined) return undefined;
      if (typeof body.identity !== 'string' || !IDENTITY_RE.test(body.identity)) {
        return json(res, 400, { error: 'identity must be lowercase letters, digits and dashes' });
      }
      if (!validCsr(body.csr)) return json(res, 400, { error: 'csr must be a PEM certificate request' });
      const list = loadRequests();
      if (list.some((r) => r.identity === body.identity && OPEN_STATUSES.includes(r.status))) {
        return json(res, 409, { error: 'a request for this identity is already open (pending or signing)' });
      }
      const rec = {
        rid: crypto.randomUUID(),
        identity: body.identity,
        csr: body.csr.trim() + '\n',
        requested_by: who,
        requested_at: new Date().toISOString(),
        status: 'pending',
      };
      list.push(rec);
      saveRequests(list);
      audit(who, 'cert_requested', { rid: rec.rid, identity: rec.identity });
      return json(res, 201, publicRequest(rec));
    }
    const cancelMatch = /^\/api\/certs\/([0-9a-f-]{36})\/cancel$/.exec(p);
    if (m === 'POST' && cancelMatch) {
      if (!sameOriginJson(req)) return json(res, 403, { error: 'bad origin or content type' });
      return handleCancel(res, who, cancelMatch[1]);
    }
    const certMatch = /^\/api\/certs\/([0-9a-f-]{36})\/cert\.pem$/.exec(p);
    if (m === 'GET' && certMatch) {
      const r = loadRequests().find((x) => x.rid === certMatch[1]);
      if (!r || r.status !== 'issued') return json(res, 404, { error: 'no issued certificate' });
      return send(res, 200, r.certificate, {
        'Content-Type': 'application/x-pem-file',
        'Content-Disposition': `attachment; filename="${r.identity}.crt"`,
        'Cache-Control': 'no-store',
      });
    }
    return json(res, 404, { error: 'not found' });
  }

  return send(res, 404, 'not found\n', { 'Content-Type': 'text/plain' });
}

const server = http.createServer((req, res) => {
  route(req, res).catch((err) => {
    console.error('[admin] request error:', err.message);
    if (!res.headersSent) send(res, 500, 'internal error\n', { 'Content-Type': 'text/plain' });
  });
});

if (require.main === module) {
  server.listen(PORT, () => {
    console.log(`[admin] listening on :${PORT} owner=${OWNER_EMAIL || '(unset)'} nats=${NATS_MONITOR_URL}`);
  });
}

module.exports = {
  server,
  metricsText,
  validCsr,
  validCertificate,
  idTokenRefusal,
  enrollRefusal,
  IDENTITY_RE,
  MW_PKI_ENV_NAMES,
  // The parsers of request-supplied text, for fuzz/fuzz_admin_*.js (fuzz/README.md).
  sign,
  unsign,
  parseCookies,
  makeSession,
  readSession,
  readLoginState,
  decodeJwt,
  oidcErrorText,
  bearerOk,
  parseProxies,
  clientAddress,
  validDnsName,
  enrollPlan,
  labelValue,
};
