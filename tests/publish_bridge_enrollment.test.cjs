'use strict';

// Device self-enrollment over the LAN: a workstation asks once for a device id
// and credential, then uses normal Bearer routes. No collection source is loaded.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { DatabaseSync } = require('node:sqlite');
const { createPublishBridge } = require('../publish_bridge/bridge.cjs');
const { createBridgeServer } = require('../publish_bridge/http.cjs');
const { createDeviceRegistry } = require('../publish_bridge/registry.cjs');

const fixedNow = Date.parse('2026-11-30T10:00:00+08:00');
const testRoot = path.resolve(__dirname, '..', 'output', 'tests');
fs.mkdirSync(testRoot, { recursive: true });

function storeFixture() {
  const db = new DatabaseSync(':memory:');
  db.exec(`PRAGMA foreign_keys=ON;
    CREATE TABLE accounts(id TEXT PRIMARY KEY,sec_uid TEXT UNIQUE,handle TEXT,nickname TEXT,enabled INTEGER);
    INSERT INTO accounts VALUES('fixture-account-a','fixture-sec-a','fixture-handle-a','自造账号甲',1),('fixture-account-b','fixture-sec-b','fixture-handle-b','自造账号乙',1);
    CREATE TABLE posts(id TEXT PRIMARY KEY,author_sec_uid TEXT);
    CREATE TABLE post_state(post_id TEXT PRIMARY KEY,dirty INTEGER);
    CREATE TABLE sheet_rows(author TEXT,post_id TEXT,row_number INTEGER,PRIMARY KEY(author,post_id));
    CREATE TABLE sync_cells(author TEXT,post_id TEXT,payload TEXT,PRIMARY KEY(author,post_id));
    CREATE TABLE conflicts(author TEXT,post_id TEXT,status TEXT);
    CREATE TABLE tasks(id TEXT PRIMARY KEY,account_id TEXT,mode TEXT,stage TEXT,status TEXT,payload TEXT,progress TEXT,due_at INTEGER,created_at TEXT,finished_at TEXT);
  `);
  const store = { db, accounts: () => db.prepare('SELECT * FROM accounts').all(), work: { enqueue: () => [] } };
  return { db, store };
}

function stateFile(label) {
  return path.join(testRoot, `enrolled-${label}-${process.pid}-${Math.random().toString(36).slice(2)}.json`);
}
function enrollmentOptions(overrides = {}) {
  return { enabled: true, public_endpoint: 'https://fixture-bridge.invalid:18768', allowed_networks: ['127.0.0.0/8'], max_devices: 5, per_minute: 5, ...overrides };
}
function openServer({ enrollment = enrollmentOptions(), statePath } = {}) {
  const { db, store } = storeFixture();
  const registry = createDeviceRegistry({ devices: [], environment: {}, stateFile: statePath, enrollment, clock: () => fixedNow });
  const bridge = createPublishBridge({ store, registry, clock: () => fixedNow });
  const server = createBridgeServer({ bridge, registry, allowedHosts: [], allowedOrigins: [] });
  return { db, registry, bridge, server };
}
function call(server, method, pathName, { body, token } = {}) {
  const { port } = server.address();
  return new Promise((resolve, reject) => {
    const headers = {};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (token) headers.Authorization = 'Bearer ' + token;
    const request = http.request({ host: '127.0.0.1', port, method, path: pathName, headers, agent: false }, response => {
      const chunks = [];
      response.on('data', chunk => chunks.push(chunk));
      response.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8');
        let value = null;
        try { value = JSON.parse(text); } catch {}
        resolve({ status: response.statusCode, value });
      });
    });
    request.on('error', reject);
    if (body !== undefined) request.write(JSON.stringify(body));
    request.end();
  });
}
async function listen(server) { await new Promise(resolve => server.listen(0, '127.0.0.1', resolve)); return server; }
function close(server) { server.closeAllConnections?.(); return new Promise(resolve => server.close(resolve)); }

test('enrollment is closed unless enabled', async () => {
  const { server } = openServer({ enrollment: enrollmentOptions({ enabled: false }) });
  await listen(server);
  const response = await call(server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0001' } });
  assert.equal(response.status, 404);
  await close(server);
});

test('an enrolled device receives a working credential and sees every account', async () => {
  const statePath = stateFile('basic');
  const { server } = openServer({ statePath });
  await listen(server);
  const enrolled = await call(server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0001', label: '测试工作站' } });
  assert.equal(enrolled.status, 201);
  assert.match(enrolled.value.device_id, /^[0-9a-f-]{36}$/);
  assert.ok(enrolled.value.credential.length > 20);
  assert.equal(enrolled.value.endpoint, 'https://fixture-bridge.invalid:18768');
  const accounts = await call(server, 'GET', '/v1/accounts', { token: enrolled.value.credential });
  assert.equal(accounts.status, 200);
  assert.deepEqual(accounts.value.accounts.map(account => account.sec_uid).sort(), ['fixture-sec-a', 'fixture-sec-b']);
  const anonymous = await call(server, 'GET', '/v1/accounts');
  assert.equal(anonymous.status, 401);
  await close(server);
  fs.rmSync(statePath, { force: true });
});

test('re-enrolling the same machine rotates the credential but keeps the device id', async () => {
  const statePath = stateFile('rotate');
  const { server } = openServer({ statePath });
  await listen(server);
  const first = await call(server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0002' } });
  const second = await call(server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0002' } });
  assert.equal(second.status, 201);
  assert.equal(second.value.device_id, first.value.device_id);
  assert.notEqual(second.value.credential, first.value.credential);
  assert.equal((await call(server, 'GET', '/v1/accounts', { token: first.value.credential })).status, 401);
  assert.equal((await call(server, 'GET', '/v1/accounts', { token: second.value.credential })).status, 200);
  await close(server);
  fs.rmSync(statePath, { force: true });
});

test('network restriction, rate limit and invalid machine ids are rejected', async () => {
  const restricted = openServer({ enrollment: enrollmentOptions({ allowed_networks: ['192.0.2.0/24'] }) });
  await listen(restricted.server);
  const forbidden = await call(restricted.server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0003' } });
  assert.equal(forbidden.status, 403);
  await close(restricted.server);

  const statePath = stateFile('throttle');
  const throttled = openServer({ statePath, enrollment: enrollmentOptions({ per_minute: 1 }) });
  await listen(throttled.server);
  assert.equal((await call(throttled.server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0004' } })).status, 201);
  assert.equal((await call(throttled.server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0005' } })).status, 429);
  assert.equal((await call(throttled.server, 'POST', '/v1/enrollments', { body: { machine_id: 'bad id!' } })).status, 429);
  await close(throttled.server);

  const invalid = openServer({ statePath: stateFile('invalid') });
  await listen(invalid.server);
  assert.equal((await call(invalid.server, 'POST', '/v1/enrollments', { body: { machine_id: 'bad id!' } })).status, 422);
  await close(invalid.server);
  fs.rmSync(statePath, { force: true });
});

test('enrolled devices survive a restart and the credential keeps working', async () => {
  const statePath = stateFile('restart');
  const first = openServer({ statePath });
  await listen(first.server);
  const enrolled = await call(first.server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0006' } });
  await close(first.server);
  const second = openServer({ statePath });
  await listen(second.server);
  assert.equal((await call(second.server, 'GET', '/v1/accounts', { token: enrolled.value.credential })).status, 200);
  await close(second.server);
  fs.rmSync(statePath, { force: true });
});

test('device cap and label validation apply', async () => {
  const statePath = stateFile('cap');
  const { server } = openServer({ statePath, enrollment: enrollmentOptions({ max_devices: 1, per_minute: 10 }) });
  await listen(server);
  assert.equal((await call(server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0007' } })).status, 201);
  assert.equal((await call(server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0008' } })).status, 409);
  assert.equal((await call(server, 'POST', '/v1/enrollments', { body: { machine_id: 'fixture-machine-0009', label: 'x'.repeat(65) } })).status, 422);
  await close(server);
  fs.rmSync(statePath, { force: true });
});