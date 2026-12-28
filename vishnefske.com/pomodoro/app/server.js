'use strict';

// Pomodoro timer service for vishnefske.com
//
// - Owner (OWNER_EMAIL) signs in through Keycloak (OIDC) and controls the timer.
// - Anyone can view the live timer status (no login required).
// - Zero npm dependencies: built-in http + crypto + global fetch (Node 18+).
// - State is persisted to ${DATA_DIR}/state.json so it survives restarts.

const http = require('http');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------

const PORT = parseInt(process.env.PORT || '8080', 10);
const OWNER_EMAIL = (process.env.OWNER_EMAIL || 'jvishnefske@gmail.com').toLowerCase();
// OIDC provider. Either set OIDC_ISSUER (any provider, e.g. Dex at
// https://auth.vishnefske.com; endpoints default to ${issuer}/auth and
// ${issuer}/token, overridable with OIDC_AUTH_URL / OIDC_TOKEN_URL), or leave
// it unset to use Keycloak: KEYCLOAK_URL is the public base URL (no trailing
// slash) and the issuer is ${KEYCLOAK_URL}/realms/${KEYCLOAK_REALM}.
// OIDC_ISSUER wins when both are set.
const KEYCLOAK_URL = (process.env.KEYCLOAK_URL || 'https://auth.vishnefske.com').replace(/\/$/, '');
const KEYCLOAK_REALM = process.env.KEYCLOAK_REALM || 'vishnefske';
const OIDC_CLIENT_ID = process.env.OIDC_CLIENT_ID || 'pomodoro';
const OIDC_CLIENT_SECRET = process.env.OIDC_CLIENT_SECRET || '';
const GENERIC_ISSUER = (process.env.OIDC_ISSUER || '').replace(/\/$/, '');
const OIDC_ISSUER = GENERIC_ISSUER || `${KEYCLOAK_URL}/realms/${KEYCLOAK_REALM}`;
const OIDC_AUTH_URL =
  process.env.OIDC_AUTH_URL ||
  (GENERIC_ISSUER ? `${GENERIC_ISSUER}/auth` : `${OIDC_ISSUER}/protocol/openid-connect/auth`);
const OIDC_TOKEN_URL =
  process.env.OIDC_TOKEN_URL ||
  (GENERIC_ISSUER ? `${GENERIC_ISSUER}/token` : `${OIDC_ISSUER}/protocol/openid-connect/token`);
// Public origin, e.g. https://timer.vishnefske.com (no trailing slash).
const PUBLIC_URL = (process.env.PUBLIC_URL || `http://localhost:${PORT}`).replace(/\/$/, '');
const REDIRECT_URI = `${PUBLIC_URL}/auth/callback`;
const SESSION_SECRET = process.env.SESSION_SECRET || crypto.randomBytes(32).toString('hex');
const DATA_DIR = process.env.DATA_DIR || path.join(__dirname, 'data');
const STATE_FILE = path.join(DATA_DIR, 'state.json');
const SESSION_TTL_MS = 30 * 24 * 60 * 60 * 1000; // 30 days
const SECURE_COOKIES = PUBLIC_URL.startsWith('https://');

if (!OIDC_CLIENT_SECRET) {
  console.warn('[pomodoro] WARNING: OIDC_CLIENT_SECRET not set — login will not work.');
}

// ---------------------------------------------------------------------------
// Persisted timer state
// ---------------------------------------------------------------------------

const DEFAULTS = {
  phase: 'work', // 'work' | 'break'
  status: 'idle', // 'idle' | 'running' | 'paused'
  label: '', // what the owner is working on
  endsAt: null, // epoch ms when a running phase ends
  remainingMs: null, // remaining ms while paused
  durations: { work: 25 * 60 * 1000, break: 5 * 60 * 1000 },
  completedWork: 0, // completed work sessions today
  completedDate: null, // YYYY-MM-DD the count belongs to
  updatedAt: Date.now(),
};

let state = loadState();

function loadState() {
  try {
    const raw = fs.readFileSync(STATE_FILE, 'utf8');
    const parsed = JSON.parse(raw);
    return { ...DEFAULTS, ...parsed, durations: { ...DEFAULTS.durations, ...(parsed.durations || {}) } };
  } catch {
    return { ...DEFAULTS };
  }
}

function saveState() {
  state.updatedAt = Date.now();
  try {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    fs.writeFileSync(STATE_FILE, JSON.stringify(state, null, 2));
  } catch (err) {
    console.error('[pomodoro] failed to persist state:', err.message);
  }
}

function todayStr() {
  return new Date().toISOString().slice(0, 10);
}

// Roll the daily counter over at midnight, and lazily finalize a running
// phase whose time has elapsed (the server has no background timer).
function finalize() {
  if (state.completedDate !== todayStr()) {
    state.completedDate = todayStr();
    state.completedWork = 0;
  }
  if (state.status === 'running' && state.endsAt && Date.now() >= state.endsAt) {
    if (state.phase === 'work') state.completedWork += 1;
    state.status = 'idle';
    state.endsAt = null;
    state.remainingMs = null;
    saveState();
  }
}

function publicView() {
  finalize();
  let remainingMs = 0;
  if (state.status === 'running') remainingMs = Math.max(0, state.endsAt - Date.now());
  else if (state.status === 'paused') remainingMs = state.remainingMs || 0;
  return {
    phase: state.phase,
    status: state.status,
    label: state.label,
    remainingMs,
    endsAt: state.status === 'running' ? state.endsAt : null,
    durations: state.durations,
    completedWork: state.completedWork,
    owner: OWNER_EMAIL,
    serverNow: Date.now(),
    updatedAt: state.updatedAt,
  };
}

// Owner actions ------------------------------------------------------------

function applyAction(body) {
  const action = body.action;
  switch (action) {
    case 'start': {
      const phase = body.phase === 'break' ? 'break' : 'work';
      state.phase = phase;
      state.status = 'running';
      state.endsAt = Date.now() + state.durations[phase];
      state.remainingMs = null;
      break;
    }
    case 'pause':
      if (state.status === 'running') {
        state.remainingMs = Math.max(0, state.endsAt - Date.now());
        state.status = 'paused';
        state.endsAt = null;
      }
      break;
    case 'resume':
      if (state.status === 'paused') {
        state.endsAt = Date.now() + (state.remainingMs || 0);
        state.status = 'running';
        state.remainingMs = null;
      }
      break;
    case 'reset':
      state.status = 'idle';
      state.endsAt = null;
      state.remainingMs = null;
      break;
    case 'label':
      state.label = String(body.label || '').slice(0, 120);
      break;
    case 'durations': {
      const work = clampMin(body.workMinutes, 1, 180, 25);
      const brk = clampMin(body.breakMinutes, 1, 120, 5);
      state.durations = { work: work * 60000, break: brk * 60000 };
      break;
    }
    default:
      return { ok: false, error: 'unknown action' };
  }
  saveState();
  return { ok: true };
}

function clampMin(v, lo, hi, dflt) {
  const n = Math.round(Number(v));
  if (!Number.isFinite(n)) return dflt;
  return Math.min(hi, Math.max(lo, n));
}

// ---------------------------------------------------------------------------
// Cookies & signed sessions
// ---------------------------------------------------------------------------

function sign(value) {
  const sig = crypto.createHmac('sha256', SESSION_SECRET).update(value).digest('base64url');
  return `${value}.${sig}`;
}

function unsign(signed) {
  if (!signed) return null;
  const i = signed.lastIndexOf('.');
  if (i < 0) return null;
  const value = signed.slice(0, i);
  const sig = signed.slice(i + 1);
  const expected = crypto.createHmac('sha256', SESSION_SECRET).update(value).digest('base64url');
  const a = Buffer.from(sig);
  const b = Buffer.from(expected);
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return null;
  return value;
}

function makeSession(email) {
  const payload = Buffer.from(JSON.stringify({ email, exp: Date.now() + SESSION_TTL_MS })).toString(
    'base64url',
  );
  return sign(payload);
}

function readSession(req) {
  const cookies = parseCookies(req);
  const signed = cookies['pomodoro_session'];
  const value = unsign(signed);
  if (!value) return null;
  try {
    const data = JSON.parse(Buffer.from(value, 'base64url').toString('utf8'));
    if (!data.exp || Date.now() > data.exp) return null;
    return data; // { email, exp }
  } catch {
    return null;
  }
}

function isOwner(req) {
  const s = readSession(req);
  return !!(s && s.email && s.email.toLowerCase() === OWNER_EMAIL);
}

function parseCookies(req) {
  const header = req.headers.cookie || '';
  const out = {};
  header.split(';').forEach((part) => {
    const i = part.indexOf('=');
    if (i < 0) return;
    // A malformed %-escape would throw; skip that cookie instead of failing the request.
    try {
      out[part.slice(0, i).trim()] = decodeURIComponent(part.slice(i + 1).trim());
    } catch {
      /* ignore undecodable cookie */
    }
  });
  return out;
}

function cookie(name, value, maxAgeMs) {
  const parts = [`${name}=${encodeURIComponent(value)}`, 'Path=/', 'HttpOnly', 'SameSite=Lax'];
  if (SECURE_COOKIES) parts.push('Secure');
  if (maxAgeMs === 0) parts.push('Max-Age=0');
  else if (maxAgeMs) parts.push(`Max-Age=${Math.floor(maxAgeMs / 1000)}`);
  return parts.join('; ');
}

// ---------------------------------------------------------------------------
// HTTP helpers
// ---------------------------------------------------------------------------

function send(res, status, body, headers = {}) {
  res.writeHead(status, { 'Cache-Control': 'no-store', ...headers });
  res.end(body);
}

function json(res, status, obj, headers = {}) {
  send(res, status, JSON.stringify(obj), { 'Content-Type': 'application/json; charset=utf-8', ...headers });
}

function html(res, status, body, headers = {}) {
  send(res, status, body, { 'Content-Type': 'text/html; charset=utf-8', ...headers });
}

function readBody(req) {
  return new Promise((resolve) => {
    let data = '';
    req.on('data', (c) => {
      data += c;
      if (data.length > 1e6) req.destroy();
    });
    req.on('end', () => {
      try {
        resolve(data ? JSON.parse(data) : {});
      } catch {
        resolve({});
      }
    });
  });
}

// ---------------------------------------------------------------------------
// Keycloak OIDC (authorization code flow)
// ---------------------------------------------------------------------------

// The authorization request carries a random `state` (CSRF), an OIDC `nonce`
// (binds the ID token to this login) and a PKCE S256 code challenge. All three
// secrets live in one short-lived HMAC-signed, HttpOnly cookie.
const STATE_COOKIE = 'oauth_state';
const STATE_TTL_MS = 10 * 60 * 1000;

function randomToken(bytes = 32) {
  return crypto.randomBytes(bytes).toString('base64url');
}

function pkceChallenge(verifier) {
  return crypto.createHash('sha256').update(verifier).digest('base64url');
}

function safeEqual(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false;
  const x = Buffer.from(a);
  const y = Buffer.from(b);
  return x.length === y.length && crypto.timingSafeEqual(x, y);
}

function startLogin(res) {
  const login = {
    state: randomToken(16),
    nonce: randomToken(16),
    verifier: randomToken(32), // 43 chars, within RFC 7636's 43-128
    exp: Date.now() + STATE_TTL_MS,
  };
  const params = new URLSearchParams({
    client_id: OIDC_CLIENT_ID,
    redirect_uri: REDIRECT_URI,
    response_type: 'code',
    scope: 'openid email profile',
    state: login.state,
    nonce: login.nonce,
    code_challenge: pkceChallenge(login.verifier),
    code_challenge_method: 'S256',
  });
  const url = `${OIDC_AUTH_URL}?${params}`;
  const value = Buffer.from(JSON.stringify(login)).toString('base64url');
  send(res, 302, '', {
    Location: url,
    'Set-Cookie': cookie(STATE_COOKIE, sign(value), STATE_TTL_MS),
  });
}

function readLoginState(req) {
  const value = unsign(parseCookies(req)[STATE_COOKIE]);
  if (!value) return null;
  try {
    const data = JSON.parse(Buffer.from(value, 'base64url').toString('utf8'));
    if (
      !data ||
      typeof data.state !== 'string' ||
      typeof data.nonce !== 'string' ||
      typeof data.verifier !== 'string' ||
      !data.exp ||
      Date.now() > data.exp
    )
      return null;
    return data;
  } catch {
    return null;
  }
}

// Validate the ID token's claims. A missing azp is fine when aud is exactly
// this client (Dex omits azp for a single audience). The token comes straight from the provider's
// token endpoint over TLS (back channel, client-authenticated), so its
// signature is not re-verified here; the claims still have to be for us, for
// this login, and current. Returns an error string, or null when valid.
function checkIdTokenClaims(claims, expectedNonce) {
  if (!claims || typeof claims !== 'object') return 'no id_token';
  if (claims.iss !== OIDC_ISSUER) return 'issuer mismatch';
  const aud = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
  if (!aud.includes(OIDC_CLIENT_ID)) return 'audience mismatch';
  if (claims.azp !== undefined && claims.azp !== OIDC_CLIENT_ID) return 'authorized party mismatch';
  if (aud.length > 1 && claims.azp === undefined) return 'missing authorized party';
  if (typeof claims.exp !== 'number' || claims.exp * 1000 <= Date.now()) return 'token expired';
  if (!safeEqual(claims.nonce, expectedNonce)) return 'nonce mismatch';
  return null;
}

async function handleCallback(req, res, url) {
  // The state cookie is single-use: clear it whatever the outcome.
  const clearState = cookie(STATE_COOKIE, '', 0);
  const fail = (status, title, msg) =>
    html(res, status, page(title, `<p class="msg">${msg}</p>`), { 'Set-Cookie': clearState });

  const login = readLoginState(req);
  const returnedState = url.searchParams.get('state');
  if (!login || !returnedState || !safeEqual(returnedState, login.state)) {
    return fail(400, 'Login failed', 'Invalid OAuth state. <a href="/login">Try again</a>.');
  }
  if (url.searchParams.get('error')) {
    // e.g. access_denied when the user cancels at Keycloak.
    return fail(
      403,
      'Login cancelled',
      'Sign-in was not completed. <a href="/login">Try again</a> or <a href="/">view the public status</a>.',
    );
  }
  const code = url.searchParams.get('code');
  if (!code) {
    return fail(400, 'Login failed', 'Missing authorization code. <a href="/login">Try again</a>.');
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
    });
    if (!tokenResp.ok) {
      // Log only the status and the OAuth error code, never the body's other fields.
      let errCode = '';
      try {
        errCode = String((await tokenResp.json()).error || '');
      } catch {
        /* not JSON */
      }
      console.error(`[pomodoro] token exchange failed: HTTP ${tokenResp.status} ${errCode.slice(0, 64)}`);
      return fail(
        502,
        'Login failed',
        'Could not exchange the login code with Keycloak. <a href="/login">Try again</a>.',
      );
    }
    const tokens = await tokenResp.json();
    const claims = decodeJwt(tokens && tokens.id_token);
    const problem = checkIdTokenClaims(claims, login.nonce);
    if (problem) {
      console.error(`[pomodoro] rejected id_token: ${problem}`);
      return fail(
        403,
        'Login failed',
        'The sign-in response could not be verified. <a href="/login">Try again</a>.',
      );
    }
    const email = (typeof claims.email === 'string' ? claims.email : '').toLowerCase();

    if (claims.email_verified !== true || email !== OWNER_EMAIL) {
      return html(
        res,
        403,
        page(
          'Not authorized',
          `<p class="msg">Signed in as <b>${escapeHtml(email || 'unknown')}</b>, but only <b>${escapeHtml(OWNER_EMAIL)}</b> can control this timer.</p>
         <p><a class="btn" href="/">View the public status</a></p>`,
        ),
        { 'Set-Cookie': clearState },
      );
    }

    return send(res, 302, '', {
      Location: '/app',
      'Set-Cookie': [cookie('pomodoro_session', makeSession(email), SESSION_TTL_MS), clearState],
    });
  } catch (err) {
    console.error('[pomodoro] callback error:', err && err.message);
    return fail(500, 'Login failed', 'Unexpected error during login. <a href="/login">Try again</a>.');
  }
}

function decodeJwt(jwt) {
  try {
    const payload = jwt.split('.')[1];
    return JSON.parse(Buffer.from(payload, 'base64url').toString('utf8'));
  } catch {
    return {};
  }
}

// Owner pages must not be framed (clickjacking). The public status page is
// left embeddable.
const NO_FRAMING = { 'Content-Security-Policy': "frame-ancestors 'none'", 'X-Frame-Options': 'DENY' };

function isSameOrigin(req) {
  return req.headers.origin === PUBLIC_URL;
}

// State-changing API calls: Origin must be PUBLIC_URL and the body JSON.
function isSameOriginJson(req) {
  const type = String(req.headers['content-type'] || '')
    .split(';')[0]
    .trim()
    .toLowerCase();
  return isSameOrigin(req) && type === 'application/json';
}

// Logout is a POST from the control page's form. A same-origin form submit
// carries an Origin header equal to PUBLIC_URL; anything else (cross-site
// form, missing Origin) is refused, so other sites cannot sign the owner out.
function handleLogout(req, res) {
  if (!isSameOrigin(req)) {
    return html(
      res,
      403,
      page(
        'Forbidden',
        '<p class="msg">Cross-site sign-out refused. <a href="/app">Back to the timer</a>.</p>',
      ),
    );
  }
  return send(res, 303, '', { Location: '/', 'Set-Cookie': cookie('pomodoro_session', '', 0) });
}

// ---------------------------------------------------------------------------
// Router
// ---------------------------------------------------------------------------

const server = http.createServer(async (req, res) => {
  let url;
  try {
    url = new URL(req.url, PUBLIC_URL);
  } catch {
    return json(res, 400, { ok: false, error: 'bad request' });
  }
  const p = url.pathname;

  try {
    if (req.method === 'GET' && p === '/') return html(res, 200, statusPage());
    if (req.method === 'GET' && p === '/app') {
      if (!isOwner(req)) return send(res, 302, '', { Location: '/login' });
      return html(res, 200, controlPage(), NO_FRAMING);
    }
    if (req.method === 'GET' && p === '/login') return startLogin(res);
    // await so errors from the async handler land in the catch below
    if (req.method === 'GET' && p === '/auth/callback') return await handleCallback(req, res, url);
    if (req.method === 'POST' && p === '/logout') return handleLogout(req, res);
    // A plain link to /logout no longer signs out (that would let any page do it).
    if (req.method === 'GET' && p === '/logout') return send(res, 302, '', { Location: '/' });
    if (req.method === 'GET' && p === '/api/status') return json(res, 200, publicView());
    if (req.method === 'GET' && p === '/healthz') return json(res, 200, { ok: true });

    if (req.method === 'POST' && p === '/api/timer') {
      if (!isOwner(req)) return json(res, 401, { ok: false, error: 'not authorized' });
      // SameSite=Lax still sends the cookie from sibling subdomains (same site),
      // so require a same-origin JSON request: a cross-origin page cannot send
      // Content-Type: application/json without a CORS preflight we never answer.
      if (!isSameOriginJson(req)) return json(res, 403, { ok: false, error: 'forbidden' });
      const body = await readBody(req);
      const result = applyAction(body);
      return json(res, result.ok ? 200 : 400, { ...result, status: publicView() });
    }

    return html(
      res,
      404,
      page('Not found', '<p class="msg">Nothing here. <a href="/">Go to the timer</a>.</p>'),
    );
  } catch (err) {
    console.error('[pomodoro] request error:', err);
    return json(res, 500, { ok: false, error: 'server error' });
  }
});

module.exports = { server };

// Listen only when run directly (`node server.js`); tests require() the module.
if (require.main === module) {
  // Last line of defence: log instead of letting one bad request kill the process.
  process.on('unhandledRejection', (err) => {
    console.error('[pomodoro] unhandled rejection:', err);
  });

  server.listen(PORT, () => {
    console.log(`[pomodoro] listening on :${PORT}  owner=${OWNER_EMAIL}  public=${PUBLIC_URL}`);
  });
}

// ---------------------------------------------------------------------------
// Views
// ---------------------------------------------------------------------------

function escapeHtml(s) {
  return String(s).replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );
}

const STYLES = `
  :root{
    --bg:#0f1117; --panel:#171a23; --ink:#e8eaf0; --muted:#9aa3b2;
    --work:#ff6b6b; --break:#34d399; --idle:#5b6472; --ring:#262b38;
    --accent:#7c8cff;
  }
  *{box-sizing:border-box}
  body{margin:0;font-family:ui-sans-serif,-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
    background:radial-gradient(1200px 800px at 50% -10%,#1a1f2e,#0f1117);color:var(--ink);
    min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:24px}
  a{color:var(--accent)}
  .wrap{width:100%;max-width:520px;text-align:center}
  .owner{color:var(--muted);font-size:14px;letter-spacing:.02em;margin-bottom:8px}
  .label{font-size:20px;font-weight:600;min-height:28px;margin:0 0 18px}
  .dial{position:relative;width:300px;height:300px;margin:0 auto 8px}
  .dial svg{transform:rotate(-90deg)}
  .dial .center{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
  .time{font-variant-numeric:tabular-nums;font-size:64px;font-weight:700;letter-spacing:-.02em}
  .phase{margin-top:4px;font-size:13px;text-transform:uppercase;letter-spacing:.18em;color:var(--muted)}
  .pill{display:inline-block;padding:4px 12px;border-radius:999px;font-size:12px;font-weight:600;
    text-transform:uppercase;letter-spacing:.08em;margin-top:14px}
  .pill.running{background:rgba(124,140,255,.15);color:#aeb8ff}
  .pill.paused{background:rgba(245,200,90,.15);color:#f5c85a}
  .pill.idle{background:rgba(120,130,150,.15);color:#aab2c0}
  .meta{margin-top:22px;color:var(--muted);font-size:14px}
  .panel{background:var(--panel);border:1px solid var(--ring);border-radius:16px;padding:20px;margin-top:24px}
  .row{display:flex;gap:10px;flex-wrap:wrap;justify-content:center;margin-top:12px}
  .btn{appearance:none;border:1px solid var(--ring);background:#1f2430;color:var(--ink);
    padding:10px 16px;border-radius:10px;font-size:15px;font-weight:600;cursor:pointer;text-decoration:none}
  .btn:hover{border-color:var(--accent)}
  .btn.primary{background:var(--accent);border-color:var(--accent);color:#0b0e16}
  .btn.work{background:var(--work);border-color:var(--work);color:#1a0808}
  .btn.break{background:var(--break);border-color:var(--break);color:#062016}
  input[type=text],input[type=number]{background:#0f1219;border:1px solid var(--ring);color:var(--ink);
    border-radius:10px;padding:10px 12px;font-size:15px;width:100%}
  .field{display:flex;flex-direction:column;gap:6px;text-align:left;margin-top:10px}
  .field label{font-size:13px;color:var(--muted)}
  .nums{display:flex;gap:12px}
  .nums .field{flex:1}
  .foot{margin-top:18px;font-size:13px;color:var(--muted)}
  .msg{color:var(--muted);font-size:16px;line-height:1.6}
  .linkbtn{appearance:none;background:none;border:0;padding:0;font:inherit;color:var(--accent);text-decoration:underline;cursor:pointer}
`;

function page(title, inner) {
  return `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>${escapeHtml(title)}</title><style>${STYLES}</style></head>
<body><div class="wrap"><h1 style="margin:0 0 12px;font-size:22px">${escapeHtml(title)}</h1>${inner}</div></body></html>`;
}

// Shared client script: renders the dial from /api/status, ticking locally.
function clientScript(extra = '') {
  return `
  const TAU = 2*Math.PI, R = 130, C = TAU*R;
  const ring = document.getElementById('ring');
  const timeEl = document.getElementById('time');
  const phaseEl = document.getElementById('phase');
  const labelEl = document.getElementById('label');
  const pillEl = document.getElementById('pill');
  const metaEl = document.getElementById('meta');
  let view = null, skewMs = 0;
  const COLORS = { work:'#ff6b6b', break:'#34d399', idle:'#5b6472' };
  function fmt(ms){ const s=Math.max(0,Math.round(ms/1000)); const m=Math.floor(s/60); const r=s%60; return m+':'+String(r).padStart(2,'0'); }
  function now(){ return Date.now()+skewMs; }
  function render(){
    if(!view) return;
    let remaining = 0, total = view.durations[view.phase] || 1;
    if(view.status==='running' && view.endsAt) remaining = Math.max(0, view.endsAt - now());
    else if(view.status==='paused') remaining = view.remainingMs || 0;
    else { remaining = 0; }
    const frac = view.status==='idle' ? 0 : Math.min(1, remaining/total);
    const color = COLORS[view.phase] || COLORS.idle;
    ring.style.stroke = view.status==='idle' ? COLORS.idle : color;
    ring.style.strokeDashoffset = C*(1-frac);
    timeEl.textContent = view.status==='idle' ? fmt(total) : fmt(remaining);
    phaseEl.textContent = view.phase==='break' ? 'Break' : 'Focus';
    labelEl.textContent = view.label || (view.phase==='break' ? 'Taking a break' : '');
    pillEl.className = 'pill '+view.status;
    pillEl.textContent = view.status;
    metaEl.textContent = view.completedWork + ' focus session' + (view.completedWork===1?'':'s') + ' done today';
    if(typeof onRender==='function') onRender(view);
  }
  async function poll(){
    try{
      const r = await fetch('/api/status',{cache:'no-store'});
      view = await r.json();
      skewMs = view.serverNow - Date.now();
      render();
    }catch(e){}
  }
  setInterval(render, 250);
  setInterval(poll, 3000);
  poll();
  ${extra}
  `;
}

function dialMarkup() {
  return `
  <div class="dial">
    <svg width="300" height="300" viewBox="0 0 300 300">
      <circle cx="150" cy="150" r="130" fill="none" stroke="#262b38" stroke-width="14"/>
      <circle id="ring" cx="150" cy="150" r="130" fill="none" stroke="#5b6472" stroke-width="14"
        stroke-linecap="round" stroke-dasharray="${(2 * Math.PI * 130).toFixed(2)}" stroke-dashoffset="${(2 * Math.PI * 130).toFixed(2)}"/>
    </svg>
    <div class="center">
      <div id="time" class="time">25:00</div>
      <div id="phase" class="phase">Focus</div>
    </div>
  </div>`;
}

function statusPage() {
  const inner = `
  <div class="owner">${escapeHtml(OWNER_EMAIL)}'s timer</div>
  <p id="label" class="label"></p>
  ${dialMarkup()}
  <div><span id="pill" class="pill idle">idle</span></div>
  <div id="meta" class="meta"></div>
  <div class="foot"><a href="/app">Owner sign in →</a></div>
  <script>${clientScript()}</script>`;
  return page(`${OWNER_EMAIL} — Pomodoro`, inner);
}

function controlPage() {
  const inner = `
  <div class="owner">Signed in as ${escapeHtml(OWNER_EMAIL)} ·
    <form method="post" action="/logout" style="display:inline"><button type="submit" class="linkbtn">sign out</button></form></div>
  <p id="label" class="label"></p>
  ${dialMarkup()}
  <div><span id="pill" class="pill idle">idle</span></div>
  <div id="meta" class="meta"></div>

  <div class="panel">
    <div class="field">
      <label for="labelInput">What are you working on?</label>
      <input id="labelInput" type="text" maxlength="120" placeholder="e.g. Writing the quarterly report">
    </div>
    <div class="row">
      <button class="btn work" onclick="act({action:'start',phase:'work'})">Start focus</button>
      <button class="btn break" onclick="act({action:'start',phase:'break'})">Start break</button>
      <button class="btn" id="pauseBtn" onclick="togglePause()">Pause</button>
      <button class="btn" onclick="act({action:'reset'})">Reset</button>
    </div>
    <div class="nums" style="margin-top:16px">
      <div class="field"><label for="workMin">Focus minutes</label><input id="workMin" type="number" min="1" max="180" value="25"></div>
      <div class="field"><label for="breakMin">Break minutes</label><input id="breakMin" type="number" min="1" max="120" value="5"></div>
    </div>
    <div class="row"><button class="btn primary" onclick="saveDurations()">Save durations</button></div>
  </div>
  <div class="foot"><a href="/">View public status page →</a></div>

  <script>${clientScript(`
    const labelInput = document.getElementById('labelInput');
    const workMin = document.getElementById('workMin');
    const breakMin = document.getElementById('breakMin');
    const pauseBtn = document.getElementById('pauseBtn');
    let labelDirty = false, durDirty = false;
    labelInput.addEventListener('input', ()=>{ labelDirty = true; });
    workMin.addEventListener('input', ()=>{ durDirty = true; });
    breakMin.addEventListener('input', ()=>{ durDirty = true; });
    labelInput.addEventListener('change', ()=>{ act({action:'label', label: labelInput.value}); labelDirty=false; });
    function onRender(v){
      if(!labelDirty && document.activeElement!==labelInput) labelInput.value = v.label || '';
      if(!durDirty && document.activeElement!==workMin) workMin.value = Math.round(v.durations.work/60000);
      if(!durDirty && document.activeElement!==breakMin) breakMin.value = Math.round(v.durations.break/60000);
      pauseBtn.textContent = v.status==='paused' ? 'Resume' : 'Pause';
    }
    async function act(body){
      const r = await fetch('/api/timer',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      if(r.ok){ const d = await r.json(); view = d.status; skewMs = view.serverNow - Date.now(); render(); }
      else if(r.status===401){ location.href='/login'; }
    }
    function togglePause(){ act({action: view && view.status==='paused' ? 'resume' : 'pause'}); }
    function saveDurations(){ act({action:'durations', workMinutes:+workMin.value, breakMinutes:+breakMin.value}); durDirty=false; }
  `)}</script>`;
  return page('Timer control', inner);
}
