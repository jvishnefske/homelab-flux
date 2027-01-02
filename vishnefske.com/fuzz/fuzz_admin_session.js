'use strict';

// Cookies, signed sessions, the login-state cookie and bearer tokens (admin/app/server.js).
// Security oracles: nothing verifies without the HMAC of its exact value under the session
// secret; a session made by the server reads back from any surrounding Cookie header; a bearer
// check passes only for exactly "Bearer <token>".

const crypto = require('crypto');
const { FuzzedDataProvider } = require('@jazzer.js/core');
const { admin, SESSION_SECRET } = require('./admin_env.js');

const hmac = (secret, value) => crypto.createHmac('sha256', secret).update(value).digest('base64url');

function fail(msg) {
  throw new Error(msg);
}

// The raw signed cookie must carry the right signature for whatever readSession returned.
function checkVerified(raw, what) {
  if (typeof raw !== 'string') fail(`${what} verified without a cookie`);
  const i = raw.lastIndexOf('.');
  if (i < 0 || raw.slice(i + 1) !== hmac(SESSION_SECRET, raw.slice(0, i)))
    fail(`${what} verified a cookie without its HMAC: ${JSON.stringify(raw)}`);
}

function checkCookieHeader(header) {
  const req = { headers: { cookie: header } };
  const cookies = admin.parseCookies(req);
  if (!(cookies instanceof Map)) fail('parseCookies did not return a Map');
  for (const [k, v] of cookies) {
    if (typeof v !== 'string') fail('a cookie value is not a string');
    if (k !== k.trim() || k.includes(';') || k.includes('=')) fail(`bad cookie name ${JSON.stringify(k)}`);
  }
  const now = Date.now();
  const session = admin.readSession(req);
  if (session !== null) {
    checkVerified(cookies.get('admin_session'), 'readSession');
    if (!(session.exp > now)) fail('readSession returned an expired session');
  }
  const login = admin.readLoginState(req);
  if (login !== null) {
    checkVerified(cookies.get('admin_login_state'), 'readLoginState');
    if (!(login.exp > now && login.state && login.verifier && login.nonce)) fail('incomplete login state');
  }
}

module.exports.fuzz = function (data) {
  const fdp = new FuzzedDataProvider(data);
  const mode = fdp.consumeIntegralInRange(0, 3);
  if (mode === 0) {
    // An arbitrary Cookie header. Node hands headers over as latin1 strings.
    checkCookieHeader(fdp.consumeRemainingAsString('latin1'));
    return;
  }
  if (mode === 1) {
    // Sign/unsign: round trip, a signature under another secret, and every one-character
    // change to a good signature are refused.
    const value = fdp.consumeString(256, 'utf-8');
    const other = fdp.consumeString(32, 'utf-8');
    const signed = admin.sign(value);
    if (admin.unsign(signed) !== value) fail('unsign(sign(v)) !== v');
    const forged = `${value}.${hmac(`${SESSION_SECRET}${other}x`, value)}`;
    if (admin.unsign(forged) !== null) fail('a signature under another secret verified');
    const sigStart = signed.lastIndexOf('.') + 1;
    const pos = sigStart + fdp.consumeIntegralInRange(0, signed.length - sigStart - 1);
    const ch = fdp.consumeString(1, 'latin1') || 'A';
    const mutated = signed.slice(0, pos) + ch + signed.slice(pos + 1);
    if (mutated !== signed && admin.unsign(mutated) !== null) fail('a changed signature verified');
    const tail = fdp.consumeRemainingAsString('latin1');
    if (admin.unsign(tail) !== null) checkVerified(tail, 'unsign');
    return;
  }
  if (mode === 2) {
    // A session the server made reads back from inside any other cookies.
    const email = fdp.consumeString(128, 'utf-8');
    const before = fdp.consumeString(512, 'latin1');
    const value = admin.makeSession(email);
    const header = `${before}; admin_session=${encodeURIComponent(value)}`;
    const s = admin.readSession({ headers: { cookie: header } });
    if (s === null || s.email !== email) fail(`own session did not read back from ${JSON.stringify(header)}`);
    checkCookieHeader(header);
    return;
  }
  // Bearer tokens: true only for exactly "Bearer <token>".
  const token = fdp.consumeString(64, 'ascii');
  const header = fdp.consumeBoolean() ? `Bearer ${token}` : fdp.consumeRemainingAsString('latin1');
  const ok = admin.bearerOk({ headers: { authorization: header } }, token);
  // A header value cannot hold CR or LF, and the check's `.+` does not match them either.
  const expected = token !== '' && !/[\r\n]/.test(token) && header === `Bearer ${token}`;
  if (ok !== expected) {
    fail(`bearerOk(${JSON.stringify(header)}, ${JSON.stringify(token)}) = ${ok}`);
  }
};
