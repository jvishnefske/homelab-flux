'use strict';

// TRUSTED_PROXY parsing and the client address taken from X-Forwarded-For
// (admin/app/server.js). Security oracle: a peer that is not a trusted proxy can never choose
// the address it is rate-limited and logged under; a trusted proxy's request gets either the
// peer or the rightmost forwarded entry, and only if that is an IP address.

const net = require('net');
const { FuzzedDataProvider } = require('@jazzer.js/core');
const { admin, TRUSTED_PROXY } = require('./admin_env.js');

function fail(msg) {
  throw new Error(msg);
}

// The entries TRUSTED_PROXY may hold: an address, or an address and a prefix length in range.
function strictEntry(item) {
  const m = /^([^/]+)(?:\/(\d{1,3}))?$/.exec(item);
  if (!m) return false;
  const v = net.isIP(m[1]);
  if (v === 0) return false;
  if (m[2] === undefined) return true;
  return Number(m[2]) <= (v === 6 ? 128 : 32);
}

const plain = (a) => String(a || '').replace(/^::ffff:(?=\d+\.)/, '');
const trusted = admin.parseProxies(TRUSTED_PROXY);
const isTrusted = (a) => net.isIP(a) !== 0 && trusted.check(a, net.isIP(a) === 6 ? 'ipv6' : 'ipv4');

const PEERS = ['10.1.2.3', '192.0.2.7', '192.0.2.8', '::ffff:10.9.9.9', 'fd00::1', '::1', '2001:db8::1'];

module.exports.fuzz = function (data) {
  const fdp = new FuzzedDataProvider(data);
  if (fdp.consumeBoolean()) {
    const list = fdp.consumeRemainingAsString('latin1');
    let ok = true;
    try {
      admin.parseProxies(list);
    } catch (err) {
      ok = false;
      if (!(err instanceof Error) || !err.message.startsWith('TRUSTED_PROXY: '))
        fail(`parseProxies threw ${err && err.name}: ${err && err.message}`);
    }
    const items = list
      .split(',')
      .map((x) => x.trim())
      .filter(Boolean);
    if (ok && !items.every(strictEntry)) fail(`parseProxies accepted ${JSON.stringify(list)}`);
    if (!ok && items.every(strictEntry)) fail(`parseProxies refused ${JSON.stringify(list)}`);
    return;
  }
  const peer = fdp.consumeBoolean() ? fdp.pickValue(PEERS) : fdp.consumeString(48, 'latin1');
  const xff = fdp.consumeRemainingAsString('latin1');
  const got = admin.clientAddress({ socket: { remoteAddress: peer }, headers: { 'x-forwarded-for': xff } });
  if (typeof got !== 'string') fail('clientAddress did not return a string');
  const p = plain(peer);
  if (!isTrusted(p)) {
    if (got !== p) fail(`untrusted peer ${JSON.stringify(peer)} was given address ${JSON.stringify(got)}`);
    return;
  }
  const entries = xff.split(',').map((x) => plain(x.trim()));
  const last = entries[entries.length - 1];
  if (got !== p && !(got === last && net.isIP(got) !== 0))
    fail(`trusted peer ${p} with X-Forwarded-For ${JSON.stringify(xff)} gave ${JSON.stringify(got)}`);
};
