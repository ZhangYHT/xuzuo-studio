'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { DatabaseSync } = require('node:sqlite');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const https = require('node:https');
const { createPublishBridge } = require('../publish_bridge/bridge.cjs');
const { createBridgeServer, resolveDeviceCredentials } = require('../publish_bridge/http.cjs');
const { listenerOptions } = require('../publish_bridge/server.cjs');

const devices = [
  { device_id: 'fixture-device-a', token_env: 'FIXTURE_TOKEN_A', allowed_account_sec_uids: ['fixture-sec-a'] },
  { device_id: 'fixture-device-b', token_env: 'FIXTURE_TOKEN_B', allowed_account_sec_uids: ['fixture-sec-b'] },
];
const environment = { FIXTURE_TOKEN_A: 'fixture-only-a-not-a-real-credential', FIXTURE_TOKEN_B: 'fixture-only-b-not-a-real-credential' };
const firstId = '7700000000000000001', secondId = '7700000000000000002';
const fixedNow = Date.parse('2026-11-11T10:00:00+08:00');

function event(id = 'fixture-event', changes = {}) {
  return { schema_version: 1, event_id: id, device_id: 'fixture-device-a', batch_id: 'fixture-run', account_sec_uid: 'fixture-sec-a', submitted_at: new Date(fixedNow).toISOString(), publication_ids: [], accepted_count: 1, source: 'platform', ...changes };
}

function evidenceUpdate(receiptRevision, publicationIds = []) {
  return { schema_version: 1, receipt_revision: receiptRevision, publication_ids: publicationIds };
}

function fixture() {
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
  let now = fixedNow, sequence = 0, failEnqueue = false;
  const calls = [];
  const store = { db, accounts: () => db.prepare('SELECT * FROM accounts').all(), work: {
    enqueue(mode, options) {
      calls.push({ mode, options });
      assert.equal(options.in_transaction, true, 'bridge enqueue must join its event transaction');
      const ids = [];
      for (const account of store.accounts().filter(value => value.enabled && options.account_ids.includes(value.id))) {
        const pending = db.prepare("SELECT id FROM tasks WHERE account_id=? AND mode=? AND status IN ('queued','retry','waiting_login')").get(account.id, mode);
        if (pending) { ids.push(pending.id); continue; }
        const id = 'fixture-job-' + ++sequence;
        db.prepare("INSERT INTO tasks VALUES(?,?,?,'collect','queued',?,'{}',?,?,NULL)").run(id, account.id, mode, JSON.stringify({ author: account.sec_uid, source: options.source }), now, new Date(now).toISOString());
        ids.push(id);
      }
      if (failEnqueue) throw new Error('fixture enqueue failure');
      return ids;
    },
  } };
  const create = (overrides = {}) => createPublishBridge({ store, devices, clock: () => now, retryDelaysMs: [10, 20], visibilityWindowMs: 1000, ...overrides });
  const bridge = create();
  return { db, store, bridge, create, calls, advance: delta => { now += delta; }, fail: value => { failEnqueue = value; },
    success(id, added = 0, overrides = {}) { db.prepare("UPDATE tasks SET status='success',progress=?,finished_at=? WHERE id=?").run(JSON.stringify({ collection: { added }, sync: { complete: true, conflicts: 0 }, ...overrides }), new Date(now).toISOString(), id); },
    seen(id, { author = 'fixture-sec-a', synced = false } = {}) {
      db.prepare('INSERT OR REPLACE INTO posts VALUES(?,?)').run(id, author);
      db.prepare('INSERT OR REPLACE INTO post_state VALUES(?,?)').run(id, synced ? 0 : 1);
      if (synced) {
        db.prepare('INSERT OR REPLACE INTO sheet_rows VALUES(?,?,2)').run(author, id);
        db.prepare("INSERT OR REPLACE INTO sync_cells VALUES(?,?,'{}')").run(author, id);
      }
    },
  };
}

test('device credentials require separate runtime variables and nonempty explicit account scopes', () => {
  assert.equal(resolveDeviceCredentials(devices, environment).length, 2);
  assert.throws(() => resolveDeviceCredentials(devices, {}), /凭据环境变量/);
  assert.throws(() => resolveDeviceCredentials([{ ...devices[0], allowed_account_sec_uids: [] }], environment), /白名单/);
  assert.throws(() => resolveDeviceCredentials(devices, { ...environment, FIXTURE_TOKEN_B: environment.FIXTURE_TOKEN_A }), /多设备共用/);
  assert.throws(() => resolveDeviceCredentials([{ ...devices[0], token: 'not-permitted-in-config' }], environment), /token_env/);
});

test('same event repeats return immutable acceptance; conflicts and unknown targets cannot enqueue', () => {
  const f = fixture();
  try {
    const original = f.bridge.submitEvent('fixture-device-a', event());
    assert.deepEqual(f.bridge.submitEvent('fixture-device-a', { ...event(), expected_publish_at: null }), original);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_events').get().n, 1);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM tasks').get().n, 1);
    assert.throws(() => f.bridge.submitEvent('fixture-device-a', event('fixture-event', { accepted_count: 2 })), error => error.status === 409);
    assert.throws(() => f.bridge.submitEvent('fixture-device-a', event('other', { account_sec_uid: 'fixture-sec-b' })), error => error.status === 403);
    assert.throws(() => f.bridge.submitEvent('fixture-device-a', event('other', { device_id: 'fixture-device-b' })), error => error.status === 403);
    assert.equal(f.bridge.accounts('fixture-device-a').accounts.length, 1);
  } finally { f.db.close(); }
});

test('event and collection enqueue roll back together when enqueue fails', () => {
  const f = fixture();
  try {
    f.fail(true);
    assert.throws(() => f.bridge.submitEvent('fixture-device-a', event()), /fixture enqueue failure/);
    for (const table of ['publish_bridge_events', 'publish_bridge_jobs', 'tasks']) assert.equal(f.db.prepare(`SELECT count(*) AS n FROM ${table}`).get().n, 0);
    f.fail(false);
    assert.equal(f.bridge.submitEvent('fixture-device-a', event()).job_ids.length, 1);
  } finally { f.db.close(); }
});

test('canonical event receipt tolerates ID order/timezone spelling and a removed queue record never silently resubmits', () => {
  const f = fixture();
  try {
    const input = event('canonical', { accepted_count: 2, publication_ids: [secondId, firstId], submitted_at: '2026-11-11T10:00:00+08:00' });
    const acceptance = f.bridge.submitEvent('fixture-device-a', input);
    assert.deepEqual(f.bridge.submitEvent('fixture-device-a', { ...input, publication_ids: [firstId, secondId], submitted_at: '2026-11-11T02:00:00Z' }), acceptance);
    f.db.prepare('DELETE FROM tasks WHERE id=?').run(acceptance.job_ids[0]);
    f.bridge.tick();
    assert.equal(f.calls.length, 1);
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'canonical').status, 'needs_attention');
  } finally { f.db.close(); }
});

test('future publication survives factory restart and duplicate notifications never enqueue early', () => {
  const f = fixture();
  try {
    const input = event('future', { expected_publish_at: new Date(fixedNow + 100).toISOString() });
    const acceptance = f.bridge.submitEvent('fixture-device-a', input);
    assert.deepEqual(acceptance.job_ids, []);
    const restarted = f.create();
    restarted.tick();
    assert.equal(restarted.eventStatus('fixture-device-a', 'future').status, 'waiting_publication');
    assert.deepEqual(restarted.submitEvent('fixture-device-a', input), acceptance);
    assert.equal(f.calls.length, 0);
    f.advance(101); restarted.tick();
    assert.equal(f.calls.length, 1);
    assert.equal(restarted.eventStatus('fixture-device-a', 'future').status, 'queued');
    assert.deepEqual(restarted.submitEvent('fixture-device-a', input), acceptance);
    assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('paused account stores attention state and queues only after monitoring resumes', () => {
  const f = fixture();
  try {
    f.db.prepare('UPDATE accounts SET enabled=0 WHERE id=?').run('fixture-account-a');
    assert.deepEqual(f.bridge.submitEvent('fixture-device-a', event()).job_ids, []);
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'needs_attention');
    f.bridge.tick(); assert.equal(f.calls.length, 0);
    f.db.prepare('UPDATE accounts SET enabled=1 WHERE id=?').run('fixture-account-a');
    f.bridge.tick(); assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('zero new posts without IDs remain pending before bounded rechecks end as checked, never synced', () => {
  const f = fixture();
  try {
    const initial = f.bridge.submitEvent('fixture-device-a', event());
    f.success(initial.job_ids[0], 0);
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'pending_visibility');
    f.bridge.tick(); assert.equal(f.calls.length, 1);
    for (const delay of [11, 21]) {
      f.advance(delay); f.bridge.tick();
      const current = f.bridge.eventStatus('fixture-device-a', 'fixture-event');
      f.success(current.job_ids.at(-1), 0);
      f.bridge.eventStatus('fixture-device-a', 'fixture-event');
    }
    const result = f.bridge.eventStatus('fixture-device-a', 'fixture-event');
    assert.equal(result.status, 'checked'); assert.equal(result.added, 0);
    assert.equal(result.added_scope, 'account_scan'); assert.ok(result.checked_at);
    assert.match(result.message, /暂未识别本轮作品/);
    f.advance(5000); f.bridge.tick(); assert.equal(f.calls.length, 3);
  } finally { f.db.close(); }
});

test('positive account scan without IDs is checked and explicitly not a per-publication match', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event()); f.success(accepted.job_ids[0], 3);
    const result = f.bridge.eventStatus('fixture-device-a', 'fixture-event');
    assert.equal(result.status, 'checked'); assert.equal(result.added, 3); assert.match(result.message, /未逐条匹配/);
  } finally { f.db.close(); }
});

test('late evidence upgrades checked without changing original submission or acceptance', () => {
  const f = fixture();
  try {
    const original = event();
    const accepted = f.bridge.submitEvent('fixture-device-a', original);
    f.success(accepted.job_ids[0], 2);
    assert.equal(f.bridge.eventStatus('fixture-device-a', original.event_id).status, 'checked');
    const stored = f.db.prepare('SELECT payload,acceptance FROM publish_bridge_events').get();
    f.seen(firstId, { synced: true });
    const result = f.bridge.submitEvidence('fixture-device-a', original.event_id, evidenceUpdate(2, [firstId]));
    assert.equal(result.status, 'synced');
    assert.equal(result.accepted_receipt_revision, 2);
    assert.equal(result.evidence_revision, 2);
    assert.deepEqual(result.publication_ids, [firstId]);
    assert.equal(result.added_scope, 'account_scan');
    assert.equal(result.added, 2);
    assert.deepEqual(f.db.prepare('SELECT payload,acceptance FROM publish_bridge_events').get(), stored);
    assert.deepEqual(f.bridge.submitEvent('fixture-device-a', original), accepted);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_events').get().n, 1);
    assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('evidence revisions are immutable and out-of-order replay cannot change current IDs', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event());
    f.success(accepted.job_ids[0], 1);
    f.seen(firstId, { synced: true }); f.seen(secondId, { synced: true });
    f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId]));
    f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(4, [secondId]));
    const replay = f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(3, [firstId]));
    assert.equal(replay.accepted_receipt_revision, 3);
    assert.equal(replay.evidence_revision, 4);
    assert.deepEqual(replay.publication_ids, [secondId]);
    assert.deepEqual(f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(4, [secondId])),
                     { ...f.bridge.eventStatus('fixture-device-a', 'fixture-event'), accepted_receipt_revision: 4 });
    assert.throws(() => f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(3, [])), error => error.status === 409 && error.code === 'evidence_conflict');
    const cleared = f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(5));
    assert.equal(cleared.status, 'checked');
    assert.deepEqual(cleared.publication_ids, []);
    const old = f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(4, [secondId]));
    assert.equal(old.evidence_revision, 5);
    assert.deepEqual(old.publication_ids, []);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_evidence').get().n, 4);
    assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('lost evidence response followed by reverting IDs remains ordered across factory restart', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event());
    f.success(accepted.job_ids[0], 1);
    f.seen(firstId, { synced: true }); f.seen(secondId, { synced: true });
    f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId]));
    f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(3, [secondId]));
    const restarted = f.create();
    const current = restarted.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(4, [firstId]));
    const replay = restarted.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(3, [secondId]));
    assert.equal(current.status, 'synced');
    assert.equal(replay.evidence_revision, 4);
    assert.deepEqual(replay.publication_ids, [firstId]);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_events').get().n, 1);
    assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('new missing IDs reopen an expired check while same IDs preserve its retry budget', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event());
    f.success(accepted.job_ids[0], 1);
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'checked');
    f.advance(2000);
    const result = f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId]));
    assert.equal(result.status, 'queued');
    assert.equal(f.calls.length, 2);
    const before = f.db.prepare('SELECT attempts,deadline,checked_at,added FROM publish_bridge_events').get();
    assert.equal(before.checked_at, null);
    assert.equal(before.added, null);
    const newer = f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(3, [firstId]));
    assert.equal(newer.status, 'queued');
    assert.deepEqual(f.db.prepare('SELECT attempts,deadline,checked_at,added FROM publish_bridge_events').get(), before);
    assert.equal(f.calls.length, 2);
    f.success(newer.job_ids.at(-1), 0);
    f.seen(firstId, { synced: true });
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'synced');
  } finally { f.db.close(); }
});

test('evidence preserves scheduled publication, paused monitoring and active task ownership', () => {
  const f = fixture();
  try {
    f.bridge.submitEvent('fixture-device-a', event('future-evidence', { expected_publish_at: new Date(fixedNow + 100).toISOString() }));
    assert.equal(f.bridge.submitEvidence('fixture-device-a', 'future-evidence', evidenceUpdate(2, [firstId])).status, 'waiting_publication');
    assert.equal(f.calls.length, 0);
    f.advance(101); f.bridge.tick();
    const job = f.bridge.eventStatus('fixture-device-a', 'future-evidence').job_ids[0];
    f.db.prepare("UPDATE tasks SET status='running' WHERE id=?").run(job);
    const active = f.bridge.submitEvidence('fixture-device-a', 'future-evidence', evidenceUpdate(3, [secondId]));
    assert.equal(active.status, 'running');
    assert.equal(f.calls.length, 1);
    f.db.prepare('UPDATE accounts SET enabled=0 WHERE id=?').run('fixture-account-a');
    assert.equal(f.bridge.submitEvidence('fixture-device-a', 'future-evidence', evidenceUpdate(4)).status, 'needs_attention');
    assert.equal(f.db.prepare('SELECT status FROM tasks WHERE id=?').get(job).status, 'running');
  } finally { f.db.close(); }
});

test('invalid evidence and cross-device ownership cannot write audit rows', () => {
  const f = fixture();
  try {
    f.bridge.submitEvent('fixture-device-a', event());
    for (const value of [null, [], {}, evidenceUpdate(0), evidenceUpdate(-1), evidenceUpdate(1.5),
                         evidenceUpdate(Number.MAX_SAFE_INTEGER + 1), evidenceUpdate('2'),
                         evidenceUpdate(2, [7700000000000000001]), evidenceUpdate(2, [firstId, secondId]),
                         evidenceUpdate(2, [firstId, firstId]), { ...evidenceUpdate(2), accepted_count: 2 }]) {
      assert.throws(() => f.bridge.submitEvidence('fixture-device-a', 'fixture-event', value), error => error.status === 422);
    }
    assert.throws(() => f.bridge.submitEvidence('fixture-device-b', 'fixture-event', evidenceUpdate(2)), error => error.status === 404);
    assert.throws(() => f.bridge.submitEvidence('fixture-device-a', 'missing-event', evidenceUpdate(2)), error => error.status === 404);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_evidence').get().n, 0);
  } finally { f.db.close(); }
});

test('new evidence and its follow-up enqueue roll back together', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event());
    f.success(accepted.job_ids[0], 1);
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'checked');
    const before = f.db.prepare('SELECT * FROM publish_bridge_events').get();
    f.fail(true);
    assert.throws(() => f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId])), /fixture enqueue failure/);
    assert.deepEqual(f.db.prepare('SELECT * FROM publish_bridge_events').get(), before);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_evidence').get().n, 0);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM tasks').get().n, 1);
    f.fail(false);
    assert.equal(f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId])).status, 'queued');
  } finally { f.db.close(); }
});

test('same IDs and repeated evidence do not enqueue due work or refresh deadlines', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event());
    f.success(accepted.job_ids[0], 0);
    f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId]));
    const currentJob = f.bridge.eventStatus('fixture-device-a', 'fixture-event').job_ids.at(-1);
    f.success(currentJob, 0);
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'pending_visibility');
    const before = f.db.prepare('SELECT attempts,deadline,next_check_at FROM publish_bridge_events').get();
    f.advance(100);
    f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(3, [firstId]));
    f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId]));
    assert.equal(f.calls.length, 2);
    assert.deepEqual(f.db.prepare('SELECT attempts,deadline,next_check_at FROM publish_bridge_events').get(), before);
    f.bridge.tick();
    assert.equal(f.calls.length, 3);
  } finally { f.db.close(); }
});

test('new evidence with zero configured retries uses one bounded fresh scan', () => {
  const f = fixture();
  try {
    const bridge = f.create({ retryDelaysMs: [] });
    const accepted = bridge.submitEvent('fixture-device-a', event());
    f.success(accepted.job_ids[0], 0);
    assert.equal(bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'checked');
    const result = bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId]));
    assert.equal(result.status, 'queued');
    f.success(result.job_ids.at(-1), 0);
    assert.equal(bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'needs_attention');
    f.advance(100); bridge.tick();
    assert.equal(f.calls.length, 2);
  } finally { f.db.close(); }
});

test('an active scan counts toward a zero-retry evidence verification budget', () => {
  const f = fixture();
  try {
    const bridge = f.create({ retryDelaysMs: [] });
    const accepted = bridge.submitEvent('fixture-device-a', event());
    f.db.prepare("UPDATE tasks SET status='running' WHERE id=?").run(accepted.job_ids[0]);
    assert.equal(bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId])).status, 'running');
    f.success(accepted.job_ids[0], 0);
    assert.equal(bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'needs_attention');
    bridge.tick();
    assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('evidence ID order is canonicalized for immutable revision replay', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event('two-ids', { accepted_count: 2 }));
    f.success(accepted.job_ids[0], 1);
    f.seen(firstId, { synced: true }); f.seen(secondId, { synced: true });
    const original = f.bridge.submitEvidence('fixture-device-a', 'two-ids', evidenceUpdate(2, [secondId, firstId]));
    assert.equal(original.status, 'synced');
    assert.deepEqual(original.publication_ids, [firstId, secondId]);
    assert.deepEqual(f.bridge.submitEvidence('fixture-device-a', 'two-ids', evidenceUpdate(2, [firstId, secondId])), original);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_evidence').get().n, 1);
  } finally { f.db.close(); }
});

test('supplemental IDs still require matching author and conflict-free synchronization', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event());
    f.success(accepted.job_ids[0], 1);
    f.seen(firstId, { author: 'fixture-sec-b', synced: true });
    assert.equal(f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(2, [firstId])).status, 'needs_attention');
    f.seen(secondId, { synced: true });
    f.db.prepare("INSERT INTO conflicts VALUES(?,?,'open')").run('fixture-sec-a', secondId);
    assert.equal(f.bridge.submitEvidence('fixture-device-a', 'fixture-event', evidenceUpdate(3, [secondId])).status, 'needs_attention');
    f.db.prepare('DELETE FROM conflicts').run();
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'fixture-event').status, 'synced');
    assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('known IDs require author, clean post state and SyncService mapping/baseline; wrong author never syncs', () => {
  const f = fixture();
  try {
    const accepted = f.bridge.submitEvent('fixture-device-a', event('known', { publication_ids: [firstId] }));
    f.seen(firstId); f.success(accepted.job_ids[0], 1);
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'known').status, 'pending_visibility');
    f.seen(firstId, { synced: true });
    const result = f.bridge.eventStatus('fixture-device-a', 'known');
    assert.equal(result.status, 'synced'); assert.equal(result.added_scope, 'expected_ids'); assert.equal(result.added, 1);
    f.bridge.submitEvent('fixture-device-a', event('wrong-author', { publication_ids: [secondId] }));
    f.seen(secondId, { author: 'fixture-sec-b', synced: true });
    assert.equal(f.bridge.eventStatus('fixture-device-a', 'wrong-author').status, 'needs_attention');
  } finally { f.db.close(); }
});

test('known IDs missing after successful zero scans cannot become synced or checked', () => {
  const f = fixture();
  try {
    const bridge = f.create({ retryDelaysMs: [] });
    const accepted = bridge.submitEvent('fixture-device-a', event('missing-known', { publication_ids: [firstId] }));
    f.success(accepted.job_ids[0], 0);
    assert.equal(bridge.eventStatus('fixture-device-a', 'missing-known').status, 'needs_attention');
  } finally { f.db.close(); }
});

test('daily pending queue is reused, running task is left intact and per-item events share batch ID', () => {
  const f = fixture();
  try {
    f.db.prepare("INSERT INTO tasks VALUES('daily','fixture-account-a','incremental','collect','queued','{\"source\":\"schedule\"}','{}',0,'old',NULL)").run();
    const first = f.bridge.submitEvent('fixture-device-a', event('item-one'));
    assert.deepEqual(first.job_ids, ['daily']);
    assert.deepEqual(JSON.parse(f.db.prepare("SELECT payload FROM tasks WHERE id='daily'").get().payload), { source: 'schedule' });
    f.db.prepare("UPDATE tasks SET status='running' WHERE id='daily'").run();
    const second = f.bridge.submitEvent('fixture-device-a', event('item-two'));
    assert.notEqual(second.job_ids[0], 'daily');
    assert.equal(f.db.prepare("SELECT status FROM tasks WHERE id='daily'").get().status, 'running');
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM tasks').get().n, 2);
    assert.equal(f.db.prepare("SELECT count(*) AS n FROM publish_bridge_events WHERE batch_id='fixture-run'").get().n, 2);
  } finally { f.db.close(); }
});

test('fair scheduler continues past attention events to reach due scheduled publications', () => {
  const f = fixture();
  try {
    f.db.prepare("UPDATE accounts SET enabled=0 WHERE sec_uid='fixture-sec-a'").run();
    for (let index = 0; index < 8; index++) f.bridge.submitEvent('fixture-device-a', event('paused-' + index));
    f.bridge.submitEvent('fixture-device-b', event('scheduled-b', { device_id: 'fixture-device-b', account_sec_uid: 'fixture-sec-b', expected_publish_at: new Date(fixedNow + 10).toISOString() }));
    f.advance(20);
    for (let index = 0; index < 5; index++) f.bridge.tick({ limit: 2 });
    assert.equal(f.bridge.eventStatus('fixture-device-b', 'scheduled-b').status, 'queued');
    assert.equal(f.calls.length, 1);
  } finally { f.db.close(); }
});

test('HTTP always authenticates, enforces device/account/owner scope and rejects cross-site/Host misuse without token logs', async () => {
  const f = fixture(), logs = [], server = createBridgeServer({ bridge: f.bridge, devices, environment, logger: entry => logs.push(entry) });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  async function request(route, { token = environment.FIXTURE_TOKEN_A, body, headers = {} } = {}) {
    return new Promise((resolve, reject) => {
      const request = http.request(base + route, { method: body ? 'POST' : 'GET', headers: { ...(token ? { Authorization: 'Bearer ' + token } : {}), ...(body ? { 'Content-Type': 'application/json' } : {}), ...headers } }, response => {
        const chunks = []; response.on('data', chunk => chunks.push(chunk));
        response.once('end', () => { try { resolve({ status: response.statusCode, data: JSON.parse(Buffer.concat(chunks).toString()) }); } catch (error) { reject(error); } });
      });
      request.once('error', reject); request.setTimeout(5000, () => request.destroy(new Error('fixture HTTP timeout')));
      request.end(body ? JSON.stringify(body) : undefined);
    });
  }
  try {
    assert.equal((await request('/v1/accounts', { token: '' })).status, 401);
    assert.equal((await request('/v1/publication-events', { token: '', body: event() })).status, 401);
    assert.equal((await request('/v1/publication-events/fixture-event', { token: '' })).status, 401);
    assert.equal((await request('/v1/publication-events/fixture-event/evidence', { token: '', body: evidenceUpdate(2) })).status, 401);
    const accounts = await request('/v1/accounts'); assert.equal(accounts.status, 200); assert.equal(accounts.data.accounts[0].sec_uid, 'fixture-sec-a'); assert.equal(accounts.data.accounts.length, 1);
    assert.equal((await request('/v1/accounts', { headers: { Origin: 'https://other.invalid' } })).status, 403);
    assert.equal((await request('/v1/accounts', { headers: { 'Sec-Fetch-Site': 'cross-site' } })).status, 403);
    assert.equal((await request('/v1/accounts', { headers: { Host: 'other.invalid' } })).status, 403);
    assert.equal((await request('/v1/publication-events', { body: event('outside', { account_sec_uid: 'fixture-sec-b' }) })).status, 403);
    const accepted = await request('/v1/publication-events', { body: event() }); assert.equal(accepted.status, 202);
    assert.deepEqual((await request('/v1/publication-events', { body: event() })).data, accepted.data);
    assert.equal((await request('/v1/publication-events', { body: event('fixture-event', { accepted_count: 2 }) })).status, 409);
    assert.equal((await request('/v1/publication-events/fixture-event', { token: environment.FIXTURE_TOKEN_B })).status, 404);
    assert.equal((await request('/v1/publication-events/fixture-event')).data.status, 'queued');
    assert.equal((await request('/v1/publication-events/fixture-event/evidence', { token: environment.FIXTURE_TOKEN_B, body: evidenceUpdate(2) })).status, 404);
    const evidence = await request('/v1/publication-events/fixture-event/evidence', { body: evidenceUpdate(2, [firstId]) });
    assert.equal(evidence.status, 200);
    assert.equal(evidence.data.accepted_receipt_revision, 2);
    assert.equal(evidence.data.evidence_revision, 2);
    assert.deepEqual(evidence.data.publication_ids, [firstId]);
    assert.equal((await request('/v1/publication-events/fixture-event/evidence', { body: evidenceUpdate(2) })).status, 409);
    assert.equal((await request('/v1/publication-events/fixture-event/evidence', { body: evidenceUpdate(0) })).status, 422);
    assert.equal((await request('/v1/publication-events/missing/evidence', { body: evidenceUpdate(2) })).status, 404);
    assert(!JSON.stringify(logs).includes(environment.FIXTURE_TOKEN_A));
    assert(logs.every(entry => Object.keys(entry).every(key => ['status', 'code'].includes(key))));
  } finally { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); f.db.close(); }
});

test('LAN listener requires TLS with explicit certificate and private key sources', t => {
  assert.deepEqual(listenerOptions({}), { host: '127.0.0.1', port: 18768, tls: null });
  for (const bind_host of ['0.0.0.0', '192.0.2.20']) {
    assert.throws(() => listenerOptions({ bind_host }), /未配置TLS/);
  }
  for (const bind_host of ['https://192.0.2.20', '192.0.2.20:18768', 'localhost', '127.0.0.1\n']) {
    assert.throws(() => listenerOptions({ bind_host }), /IPv4/);
  }
  for (const port of [0, 65536, '18768', 18768.5]) {
    assert.throws(() => listenerOptions({ port }), /端口/);
  }
  const cert_file = path.resolve('fixture-certificate.pem'), key_file = path.resolve('fixture-private-key.pem');
  const certificate = Buffer.from('synthetic-certificate'), fileKey = Buffer.from('synthetic-private-key');
  const read = t.mock.method(fs, 'readFileSync', file => {
    assert([cert_file, key_file].includes(file));
    return file === cert_file ? certificate : fileKey;
  });
  const config = { bind_host: '192.0.2.20', tls: { cert_file, key_file } };
  assert.deepEqual(listenerOptions(config), { host: '192.0.2.20', port: 18768, tls: { cert: certificate, key: fileKey } });
  assert.equal(read.mock.calls.length, 2);
  const runtime = { SYNTHETIC_TLS_KEY: 'synthetic-runtime-private-key' };
  assert.deepEqual(listenerOptions({ ...config, tls: { cert_file, key_env: 'SYNTHETIC_TLS_KEY' } }, runtime).tls,
    { cert: certificate, key: runtime.SYNTHETIC_TLS_KEY });
  for (const tls of [{ cert_file }, { cert_file: 'relative.pem', key_file }, { cert_file, key_file: 'relative.pem' },
    { cert_file, key_env: 'SYNTHETIC_TLS_KEY', key_file }, { cert_file, key_env: 'not-an-env-name' }, { cert_file, key_env: 'MISSING_KEY' }]) {
    assert.throws(() => listenerOptions({ ...config, tls }, runtime), /TLS/);
  }
});

test('HTTPS uses TLS 1.2 or newer and accepts only the matching HTTPS browser origin', async t => {
  // A transport spy exercises the routing and scheme boundary without storing a
  // fixture private key. Deployment verifies the actual certificate handshake.
  const tls = { cert: Buffer.from('synthetic-certificate'), key: Buffer.from('synthetic-private-key'), minVersion: 'TLSv1' };
  const create = t.mock.method(https, 'createServer', (options, handler) => http.createServer(handler));
  const f = fixture();
  const server = createBridgeServer({ bridge: f.bridge, devices, environment, tls });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const host = `127.0.0.1:${server.address().port}`;
  async function request(origin) {
    return new Promise((resolve, reject) => {
      const request = http.request(`http://${host}/v1/accounts`, { headers: { Authorization: 'Bearer ' + environment.FIXTURE_TOKEN_A, Origin: origin } }, response => {
        response.resume(); response.once('end', () => resolve(response.statusCode));
      });
      request.once('error', reject); request.setTimeout(5000, () => request.destroy(new Error('fixture TLS routing timeout')));
      request.end();
    });
  }
  try {
    assert.equal(create.mock.calls.length, 1);
    assert.equal(create.mock.calls[0].arguments[0].minVersion, 'TLSv1.2');
    assert.equal(create.mock.calls[0].arguments[0].key, tls.key);
    assert.equal(create.mock.calls[0].arguments[0].cert, tls.cert);
    assert.equal(await request(`https://${host}`), 200);
    assert.equal(await request(`http://${host}`), 403);
    assert.equal(await request('https://other.invalid'), 403);
  } finally { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); f.db.close(); }
});

test('configured Host exceptions always include a valid explicit port', () => {
  const f = fixture();
  try {
    for (const host of ['sync.internal', 'sync.internal:0', 'sync.internal:65536', 'https://sync.internal:18768']) {
      assert.throws(() => createBridgeServer({ bridge: f.bridge, devices, environment, allowedHosts: [host] }), /主机地址与端口/);
    }
    const server = createBridgeServer({ bridge: f.bridge, devices, environment, allowedHosts: ['sync.internal:18768'] });
    server.close();
  } finally { f.db.close(); }
});

test('event validation rejects invalid counts, dates and ID numbers before any persistence', () => {
  const f = fixture();
  try {
    for (const changes of [{ accepted_count: 0 }, { accepted_count: 101 }, { publication_ids: [7700000000000000001] }, { submitted_at: '2026-02-30T10:00:00+08:00' }, { submitted_at: '2026-11-11T10:00:00' }, { source: 'unknown' }]) assert.throws(() => f.bridge.submitEvent('fixture-device-a', event('invalid', changes)), error => error.status === 422);
    assert.equal(f.db.prepare('SELECT count(*) AS n FROM publish_bridge_events').get().n, 0);
  } finally { f.db.close(); }
});

const sourceProject = process.env.BRIDGE_TEST_WATCH_PROJECT_DIR;
test('existing collection openStore integration persists scheduled events across real DB reopen and respects original queue', { skip: !sourceProject }, () => {
  const { openStore } = require(path.join(sourceProject, 'lib', 'store.cjs'));
  const root = path.resolve(__dirname, '..', 'output', 'tests'); fs.mkdirSync(root, { recursive: true });
  const directory = fs.mkdtempSync(path.join(root, 'bridge-compat-'));
  let store;
  try {
    let now = fixedNow;
    store = openStore(directory);
    const account = store.saveAccount({ handle: 'fixture-compat', sec_uid: 'fixture-sec-a', nickname: '自造兼容账号' });
    const bridge = createPublishBridge({ store, devices, clock: () => now });
    const input = event('persistent-future', { expected_publish_at: new Date(now + 100).toISOString() });
    const acceptance = bridge.submitEvent('fixture-device-a', input);
    assert.deepEqual(acceptance.job_ids, []);
    const evidence = bridge.submitEvidence('fixture-device-a', input.event_id, evidenceUpdate(2, [firstId]));
    assert.equal(evidence.status, 'waiting_publication');
    store.db.close(); store = openStore(directory);
    const restarted = createPublishBridge({ store, devices, clock: () => now });
    assert.deepEqual(restarted.submitEvent('fixture-device-a', input), acceptance);
    const persisted = restarted.eventStatus('fixture-device-a', input.event_id);
    assert.equal(persisted.evidence_revision, 2);
    assert.deepEqual(persisted.publication_ids, [firstId]);
    assert.equal(store.work.tasks().length, 0);
    now += 101; restarted.tick();
    assert.equal(store.work.tasks().length, 1);
    const original = store.work.claim(); assert.equal(original.account_id, account.id);
    const next = restarted.submitEvent('fixture-device-a', event('after-running'));
    assert.notEqual(next.job_ids[0], original.id);
    assert.equal(store.db.prepare('SELECT status FROM tasks WHERE id=?').get(original.id).status, 'running');
    assert.equal(store.work.tasks().length, 2);
    assert.equal(store.setting('worker_owner'), null);
  } finally {
    if (store) { try { store.db.close(); } catch { /* Already closed before a failed reopen. */ } }
    const resolved = path.resolve(directory); assert.equal(path.dirname(resolved), root);
    fs.rmSync(resolved, { recursive: true, force: true });
  }
});
