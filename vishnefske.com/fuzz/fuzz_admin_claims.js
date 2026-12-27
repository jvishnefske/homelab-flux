'use strict';

// Text the admin console takes from Keycloak or from a redirect and turns into decisions or
// output (admin/app/server.js): the ID token's payload (decodeJwt + idTokenRefusal), the
// `error` code of a refused login (oidcErrorText) and Prometheus label values (labelValue).

const { FuzzedDataProvider } = require('@jazzer.js/core');
const { admin, OIDC_ISSUER, OIDC_CLIENT_ID } = require('./admin_env.js');

function fail(msg) {
  throw new Error(msg);
}

// OIDC Core 3.1.3.7, independently of idTokenRefusal: the claims belong to this login.
function claimsMatch(c, nonce) {
  const aud = Array.isArray(c.aud) ? c.aud : c.aud ? [c.aud] : [];
  const azpOk = c.azp !== undefined ? c.azp === OIDC_CLIENT_ID : aud.length <= 1;
  return (
    c.iss === OIDC_ISSUER &&
    aud.includes(OIDC_CLIENT_ID) &&
    azpOk &&
    typeof c.exp === 'number' &&
    c.exp * 1000 > Date.now() &&
    typeof c.nonce === 'string' &&
    c.nonce === nonce
  );
}

// The inverse of the exposition format's label escaping (\\, \" and \n).
function unescapeLabel(s) {
  let out = '';
  for (let i = 0; i < s.length; i++) {
    if (s[i] !== '\\') {
      if (s[i] === '"' || s[i] === '\n') fail(`unescaped ${JSON.stringify(s[i])} in a label value`);
      out += s[i];
      continue;
    }
    const next = s[++i];
    if (next === 'n') out += '\n';
    else if (next === '\\' || next === '"') out += next;
    else fail(`bad escape in a label value: ${JSON.stringify(s)}`);
  }
  return out;
}

// Claims built from the values that matter, so the accepting paths are reached too.
function pickedClaims(fdp, nonce) {
  const now = Math.floor(Date.now() / 1000);
  const pick = (values) => fdp.pickValue(values);
  const c = {
    iss: pick([OIDC_ISSUER, `${OIDC_ISSUER}/`, 'https://evil.test/realms/fuzzrealm', undefined]),
    aud: pick([
      OIDC_CLIENT_ID,
      [OIDC_CLIENT_ID],
      [OIDC_CLIENT_ID, 'account'],
      ['a', 'b'],
      'other',
      [],
      undefined,
    ]),
    azp: pick([undefined, OIDC_CLIENT_ID, 'other', null]),
    exp: pick([now + 300, now - 5, String(now + 300), null, undefined, 1e300]),
    nonce: pick([nonce, `${nonce}x`, undefined, 0]),
  };
  for (const k of Object.keys(c)) if (c[k] === undefined) delete c[k];
  return c;
}

module.exports.fuzz = function (data) {
  const fdp = new FuzzedDataProvider(data);
  const mode = fdp.consumeIntegralInRange(0, 3);
  if (mode === 3) {
    const nonce = fdp.consumeString(24, 'ascii');
    const claims = pickedClaims(fdp, nonce);
    const jwt = `h.${Buffer.from(JSON.stringify(claims)).toString('base64url')}.s`;
    const decoded = admin.decodeJwt(jwt);
    const refusal = admin.idTokenRefusal(decoded, nonce);
    if ((refusal === null) !== claimsMatch(decoded, nonce))
      fail(`idTokenRefusal ${JSON.stringify(refusal)} for ${JSON.stringify(decoded)}`);
    return;
  }
  if (mode === 0) {
    const nonce = fdp.consumeString(24, 'ascii');
    const raw = fdp.consumeRemainingAsString('utf-8');
    // As the token endpoint's id_token, and as a JSON payload wrapped in a JWT.
    for (const jwt of [raw, `h.${Buffer.from(raw).toString('base64url')}.s`]) {
      const claims = admin.decodeJwt(jwt);
      if (claims === null || typeof claims !== 'object' || Array.isArray(claims))
        fail(`decodeJwt returned ${JSON.stringify(claims)} for ${JSON.stringify(jwt)}`);
      const refusal = admin.idTokenRefusal(claims, nonce);
      if ((refusal === null) !== claimsMatch(claims, nonce))
        fail(`idTokenRefusal ${JSON.stringify(refusal)} for ${JSON.stringify(claims)}`);
    }
    return;
  }
  if (mode === 1) {
    // Only the code goes on the page and in the log, and only in the specs' shape.
    const raw = fdp.consumeRemainingAsString('utf-8');
    const r = admin.oidcErrorText(raw);
    if (!/^[a-z_]{1,64}$/.test(r.code)) fail(`oidcErrorText code ${JSON.stringify(r.code)}`);
    if (r.code !== 'error' && r.code !== raw) fail('oidcErrorText changed a well-formed code');
    if (![400, 403].includes(r.status)) fail(`oidcErrorText status ${r.status}`);
    // The page text is one of two fixed sentences around the code: nothing else of `raw`.
    const m =
      /^Sign-in was (?:cancelled or refused at|refused by) the identity provider \(([a-z_]{1,64})\)\. Start again at \/login\.$/.exec(
        r.text,
      );
    if (!m || m[1] !== r.code) fail(`oidcErrorText text ${JSON.stringify(r.text)}`);
    return;
  }
  const s = fdp.consumeRemainingAsString('utf-8');
  if (unescapeLabel(admin.labelValue(s)) !== s) fail(`labelValue does not round-trip ${JSON.stringify(s)}`);
};
