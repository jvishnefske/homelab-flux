'use strict';

// Loads admin/app/server.js the way production does: config from the environment, read once
// at require time. The values are fixed so the targets can check signatures and allowlists
// against them. Requiring the server creates it but does not listen.

const os = require('os');
const path = require('path');

const SESSION_SECRET = 'fuzz-session-secret-0123456789abcdef';
const OWNER_EMAIL = 'owner@example.test';
const TRUSTED_PROXY = '10.0.0.0/8, 192.0.2.7, fd00::/8, ::1';
const ROUTER_NAMES = ['mesh.updates.example.test', 'router.example.test', 'tool-router'];
const KEYCLOAK_URL = 'https://auth.example.test';
const KEYCLOAK_REALM = 'fuzzrealm';
const OIDC_CLIENT_ID = 'admin';

Object.assign(process.env, {
  SESSION_SECRET,
  OWNER_EMAIL,
  TRUSTED_PROXY,
  ROUTER_NAMES: ROUTER_NAMES.join(','),
  KEYCLOAK_URL,
  KEYCLOAK_REALM,
  OIDC_CLIENT_ID,
  PUBLIC_URL: 'https://admin.example.test',
  OIDC_CLIENT_SECRET: 'fuzz-client-secret',
  SIGNER_TOKEN: 'fuzz-signer-token',
  METRICS_TOKEN: 'fuzz-metrics-token',
  DATA_DIR: path.join(os.tmpdir(), 'vishnefske-admin-fuzz'),
});

const realWarn = console.warn;
console.warn = () => {}; // the load-time "not set" warnings and refused-login lines
const admin = require('../admin/app/server.js');
console.warn = realWarn;

module.exports = {
  admin,
  SESSION_SECRET,
  OWNER_EMAIL,
  TRUSTED_PROXY,
  ROUTER_NAMES,
  OIDC_ISSUER: `${KEYCLOAK_URL}/realms/${KEYCLOAK_REALM}`,
  OIDC_CLIENT_ID,
};
