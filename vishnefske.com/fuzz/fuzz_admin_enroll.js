'use strict';

// The enrolment body's plan (admin/app/server.js enrollPlan, validDnsName). Security oracles:
// a client certificate's CN has exactly mw-pki's shape; a router certificate is issued only
// when asked for by name, with the CN first and every SAN a DNS name from ROUTER_NAMES.

const { FuzzedDataProvider } = require('@jazzer.js/core');
const { admin, ROUTER_NAMES } = require('./admin_env.js');

function fail(msg) {
  throw new Error(msg);
}

// RFC 1123 host name, written out by hand rather than as the server's regex.
function dnsNameRef(name) {
  if (typeof name !== 'string' || name.length < 1 || name.length > 253) return false;
  return name.split('.').every((label) => {
    if (label.length < 1 || label.length > 63) return false;
    if (label[0] === '-' || label[label.length - 1] === '-') return false;
    for (const ch of label)
      if (!((ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') || ch === '-')) return false;
    return true;
  });
}

function nodeCnRef(cn) {
  if (!cn.startsWith('kd240-') || cn.length !== 22) return false;
  for (const ch of cn.slice(6)) if (!'0123456789abcdef'.includes(ch)) return false;
  return true;
}

function toolCnRef(cn) {
  if (!cn.startsWith('tool-')) return false;
  const id = cn.slice(5);
  if (id.length < 1 || id.length > 63 || id.startsWith('-') || id.endsWith('-') || id.includes('--'))
    return false;
  for (const ch of id)
    if (!((ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') || ch === '-')) return false;
  return true;
}

const PROFILES = [undefined, 'node', 'tool', 'router', 'Router', '', 'toString'];
const NAMES = [...ROUTER_NAMES, 'mesh.evil.test', 'Mesh.updates.example.test', 'kd240-0123456789abcdef'];

function bodyFrom(fdp) {
  if (fdp.consumeBoolean()) {
    try {
      const b = JSON.parse(fdp.consumeRemainingAsString('utf-8'));
      if (b !== null && typeof b === 'object' && !Array.isArray(b)) return b;
    } catch {
      /* not JSON: nothing to plan */
    }
    return null;
  }
  const body = {};
  const profile = fdp.pickValue(PROFILES);
  if (profile !== undefined) body.profile = profile;
  body.cn = fdp.consumeBoolean() ? fdp.pickValue(NAMES) : fdp.consumeString(80, 'utf-8');
  if (fdp.consumeBoolean()) {
    const n = fdp.consumeIntegralInRange(0, 10);
    body.dns = [];
    for (let i = 0; i < n; i++)
      body.dns.push(fdp.consumeBoolean() ? fdp.pickValue(NAMES) : fdp.consumeString(40, 'utf-8'));
  }
  return body;
}

module.exports.fuzz = function (data) {
  const fdp = new FuzzedDataProvider(data);
  if (fdp.consumeIntegralInRange(0, 3) === 0) {
    const name = fdp.consumeRemainingAsString('utf-8');
    if (admin.validDnsName(name) !== dnsNameRef(name)) fail(`validDnsName(${JSON.stringify(name)})`);
    return;
  }
  const body = bodyFrom(fdp);
  if (body === null) return;
  const plan = admin.enrollPlan(body);
  if (plan.error !== undefined) {
    if (![400, 403].includes(plan.status) || typeof plan.error !== 'string') fail('malformed refusal');
    return;
  }
  const cn = body.cn;
  if (typeof cn !== 'string') fail('a plan for a non-string cn');
  if (plan.profile === 'node') {
    if (!nodeCnRef(cn) || plan.sans !== null) fail(`node plan for ${JSON.stringify(cn)}`);
  } else if (plan.profile === 'tool') {
    if (!toolCnRef(cn) || plan.sans !== null) fail(`tool plan for ${JSON.stringify(cn)}`);
  } else if (plan.profile === 'router') {
    if (body.profile !== 'router') fail('a router certificate that was not asked for by name');
    if (!Array.isArray(plan.sans) || plan.sans[0] !== cn) fail('router SANs do not lead with the CN');
    if (plan.sans.length > 9) fail('too many router SANs');
    for (const n of plan.sans)
      if (!dnsNameRef(n) || !ROUTER_NAMES.includes(n)) fail(`router SAN ${JSON.stringify(n)}`);
  } else {
    fail(`unknown profile ${JSON.stringify(plan.profile)}`);
  }
  if (body.profile !== undefined && body.profile !== plan.profile) fail('the plan changed the asked profile');
};
