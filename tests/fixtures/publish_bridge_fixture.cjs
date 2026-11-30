'use strict';

// A local-only test host. It loads collection-service source but opens only the test's
// owned database. Worker completion and SyncService metadata are fixture operations.
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');
const { createPublishBridge } = require('../../publish_bridge/bridge.cjs');
const { createBridgeServer } = require('../../publish_bridge/http.cjs');

const sourceProject = process.argv[2], fixtureRoot = path.resolve(process.argv[3] || '');
const listenPort = process.argv[4] === undefined ? 0 : Number(process.argv[4]);
const testRoot = path.resolve(__dirname, '..', '..', 'output', 'tests');
if (!sourceProject || !path.isAbsolute(sourceProject) || !fixtureRoot.startsWith(testRoot + path.sep) || fixtureRoot === testRoot || !fs.existsSync(fixtureRoot)) throw new Error('fixture source/root invalid');
if (!Number.isSafeInteger(listenPort) || listenPort < 0 || listenPort > 65535) throw new Error('fixture port invalid');
const { openStore } = require(path.join(sourceProject, 'lib', 'store.cjs'));
const store = openStore(path.join(fixtureRoot, 'sync'));
const first = store.accounts().find(account => account.sec_uid === 'fixture-sec-a') || store.saveAccount({ handle: 'fixture-handle-a', sec_uid: 'fixture-sec-a', nickname: '自造采集账号甲' });
const second = store.accounts().find(account => account.sec_uid === 'fixture-sec-b') || store.saveAccount({ handle: 'fixture-handle-b', sec_uid: 'fixture-sec-b', nickname: '自造采集账号乙' });
const devices = [
  { device_id: 'fixture-device-a', token_env: 'FIXTURE_TOKEN_A', allowed_account_sec_uids: [first.sec_uid] },
  { device_id: 'fixture-device-b', token_env: 'FIXTURE_TOKEN_B', allowed_account_sec_uids: [second.sec_uid] },
];
const credentials = { FIXTURE_TOKEN_A: 'fixture-e2e-only-a-never-real', FIXTURE_TOKEN_B: 'fixture-e2e-only-b-never-real' };
let clock = Date.now();
const bridge = createPublishBridge({ store, devices, clock: () => clock, retryDelaysMs: [10, 20] });
const server = createBridgeServer({ bridge, devices, environment: credentials });
const requests = [];
server.on('request', request => requests.push({ method: request.method, path: new URL(request.url, 'http://127.0.0.1').pathname }));
const lines = readline.createInterface({ input: process.stdin });
const respond = value => process.stdout.write(JSON.stringify(value) + '\n');

function snapshot() {
  return {
    tasks: store.db.prepare('SELECT id,account_id,mode,status,due_at,payload FROM tasks ORDER BY created_at,id').all().map(row => ({ ...row, payload: JSON.parse(row.payload) })),
    events: store.db.prepare('SELECT event_id,device_id,batch_id,account_sec_uid,payload,acceptance,status,due_at FROM publish_bridge_events ORDER BY created_at,event_id').all().map(row => ({ ...row, payload: JSON.parse(row.payload), acceptance: JSON.parse(row.acceptance) })),
    evidence: store.db.prepare('SELECT event_id,receipt_revision,publication_ids FROM publish_bridge_evidence ORDER BY event_id,receipt_revision').all().map(row => ({ ...row, publication_ids: JSON.parse(row.publication_ids) })),
    requests: [...requests], worker_owner: store.setting('worker_owner'),
    posts: store.db.prepare('SELECT id,author_sec_uid FROM posts ORDER BY id').all(),
  };
}

function complete(command) {
  const task = store.work.claim();
  if (!task || command.job_id && task.id !== command.job_id) throw new Error('fixture claim mismatch');
  const target = store.account(task.account_id);
  for (const id of command.post_ids || []) {
    store.savePosts([{ id, author_sec_uid: target.sec_uid, create_time: Math.floor(clock / 1000), caption: '自造采集文案', type: 'image_album', image_urls: [], music: {} }]);
    // These writes stand in for a completed SyncService operation. No SyncService CLI,
    // media download, observation browser or public platform is contacted.
    store.db.prepare('UPDATE post_state SET dirty=0 WHERE post_id=?').run(id);
    store.db.prepare('INSERT OR REPLACE INTO sheet_rows VALUES(?,?,2)').run(target.sec_uid, id);
    store.db.prepare("INSERT OR REPLACE INTO sync_cells VALUES(?,?,'{}')").run(target.sec_uid, id);
  }
  store.work.finish(task.id, 'success', 'fixture collection complete', { collection: { added: command.added ?? (command.post_ids || []).length }, sync: { complete: true, conflicts: 0 } });
  bridge.tick();
  return { job_id: task.id, ...snapshot() };
}

let chain = Promise.resolve();
lines.on('line', text => {
  chain = chain.then(() => {
    const command = JSON.parse(text);
    let result;
    switch (command.operation) {
      case 'snapshot': result = snapshot(); break;
      case 'complete': result = complete(command); break;
      case 'tick': result = { statuses: bridge.tick(), ...snapshot() }; break;
      case 'set_clock':
        if (!Number.isSafeInteger(command.value)) throw new Error('fixture clock invalid');
        clock = command.value; result = { statuses: bridge.tick(), ...snapshot() }; break;
      case 'set_enabled': {
        const account = command.sec_uid === second.sec_uid ? second : first;
        store.saveAccount(account, { enabled: Boolean(command.enabled) }, account.id);
        result = { statuses: bridge.tick(), ...snapshot() }; break;
      }
      case 'daily': result = { job_ids: store.work.enqueue('incremental', { account_ids: [first.id], source: 'schedule' }), ...snapshot() }; break;
      case 'shutdown':
        respond({ ok: true, result: {} });
        lines.close(); server.closeAllConnections(); server.close(() => { store.db.close(); process.exit(0); }); return;
      default: throw new Error('fixture command unknown');
    }
    respond({ ok: true, result });
  }).catch(error => respond({ ok: false, error: error.message }));
});
server.listen(listenPort, '127.0.0.1', () => respond({ ready: true, endpoint: `http://127.0.0.1:${server.address().port}` }));
server.once('error', () => { process.stderr.write('fixture listener failed\n'); process.exitCode = 1; lines.close(); store.db.close(); });
