'use strict';

const { BridgeError, identifier, normalizeEvent, normalizeEvidence, deviceScopes } = require('./contract.cjs');
const TERMINAL = new Set(['synced', 'checked']);
const ACTIVE_TASKS = new Set(['queued', 'retry', 'waiting_login', 'running']);
const decode = (text, fallback = {}) => { try { return JSON.parse(text); } catch { return fallback; } };

function createPublishBridge({ store, devices = [], registry, clock = Date.now, retryDelaysMs = [60000, 180000, 600000], visibilityWindowMs = 86400000 } = {}) {
  if (!store?.db?.prepare || typeof store.work?.enqueue !== 'function') throw new BridgeError('需要已打开的采集服务Store', 500, 'configuration_error');
  if (!Array.isArray(retryDelaysMs) || retryDelaysMs.length > 10 || retryDelaysMs.some(value => !Number.isSafeInteger(value) || value < 1) || !Number.isSafeInteger(visibilityWindowMs) || visibilityWindowMs < 1) throw new BridgeError('可见性重查配置无效', 500, 'configuration_error');
  const { db } = store;
  // Without an explicit registry the bridge only needs static config scopes;
  // resolving runtime tokens stays the HTTP layer's job.
  const scopeMap = devices.length ? deviceScopes(devices) : new Map();
  const deviceRegistry = registry || { scopes: deviceId => scopeMap.get(deviceId) };
  // Only bridge-owned tables are added. Existing collection jobs and tasks remain
  // owned by store.work; enqueue joins this transaction with in_transaction.
  // NAMING CONTRACT: publish_bridge_ tables are a deployment compatibility
  // contract. Deployed databases carry live events; never rename this prefix
  // without a migration in deployment config and README "命名与数据兼容".
  // The schema version lives in version.cjs and is printed at startup.
  db.exec(`
    CREATE TABLE IF NOT EXISTS publish_bridge_events(
      event_id TEXT PRIMARY KEY,device_id TEXT NOT NULL,batch_id TEXT NOT NULL,account_sec_uid TEXT NOT NULL,
      payload TEXT NOT NULL,acceptance TEXT NOT NULL,baseline_ids TEXT NOT NULL,status TEXT NOT NULL,
      message TEXT NOT NULL,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,due_at INTEGER NOT NULL,
      next_check_at INTEGER,deadline INTEGER NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,
      last_finished_job_id TEXT,checked_at TEXT,added INTEGER,polled_at INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS publish_bridge_due ON publish_bridge_events(status,next_check_at,due_at);
    CREATE INDEX IF NOT EXISTS publish_bridge_batches ON publish_bridge_events(device_id,batch_id);
    CREATE TABLE IF NOT EXISTS publish_bridge_jobs(
      ordinal INTEGER PRIMARY KEY,event_id TEXT NOT NULL,job_id TEXT NOT NULL,created_at INTEGER NOT NULL,
      UNIQUE(event_id,job_id),FOREIGN KEY(event_id) REFERENCES publish_bridge_events(event_id));
    CREATE TABLE IF NOT EXISTS publish_bridge_evidence(
      event_id TEXT NOT NULL,receipt_revision INTEGER NOT NULL,publication_ids TEXT NOT NULL,created_at INTEGER NOT NULL,
      PRIMARY KEY(event_id,receipt_revision),FOREIGN KEY(event_id) REFERENCES publish_bridge_events(event_id));
  `);
  if (!db.prepare('PRAGMA table_info(publish_bridge_events)').all().some(column => column.name === 'polled_at')) db.exec('ALTER TABLE publish_bridge_events ADD COLUMN polled_at INTEGER NOT NULL DEFAULT 0');

  function transaction(action) {
    db.exec('BEGIN IMMEDIATE');
    try { const result = action(); db.exec('COMMIT'); return result; }
    catch (error) { db.exec('ROLLBACK'); throw error; }
  }
  function authorize(deviceId, secUid) {
    // null means an enrolled LAN device may use every account the collection
    // service knows; a Set means the static config whitelist applies.
    const allowed = deviceRegistry.scopes(deviceId);
    if (allowed === undefined || allowed !== null && secUid && !allowed.has(secUid)) throw new BridgeError('此设备没有对应账号的访问权限', 403, 'account_forbidden');
    return allowed;
  }
  function row(eventId) { return db.prepare('SELECT * FROM publish_bridge_events WHERE event_id=?').get(eventId); }
  function jobs(eventId) { return db.prepare('SELECT job_id FROM publish_bridge_jobs WHERE event_id=? ORDER BY ordinal').all(eventId).map(value => value.job_id); }
  function account(secUid) { return db.prepare('SELECT id,sec_uid,handle,nickname,enabled FROM accounts WHERE sec_uid=?').get(secUid); }
  function currentEvidence(event) {
    const latest = db.prepare('SELECT receipt_revision,publication_ids FROM publish_bridge_evidence WHERE event_id=? ORDER BY receipt_revision DESC LIMIT 1').get(event.event_id);
    return { evidence_revision: latest?.receipt_revision ?? 0,
      publication_ids: latest ? decode(latest.publication_ids, []) : decode(event.payload).publication_ids };
  }
  function update(event, status, message, patch = {}) {
    const changes = { status, message, ...patch };
    if (!Object.entries(changes).some(([key, value]) => event[key] !== value)) return event;
    changes.updated_at = clock();
    const keys = Object.keys(changes);
    db.prepare(`UPDATE publish_bridge_events SET ${keys.map(key => key + '=?').join(',')} WHERE event_id=?`).run(...keys.map(key => changes[key]), event.event_id);
    return { ...event, ...changes };
  }
  function enqueue(event, target) {
    const ids = store.work.enqueue('incremental', { account_ids: [target.id], source: 'publication_bridge', in_transaction: true });
    if (!ids.length) return update(event, 'needs_attention', '账号未能加入采集队列，请在采集服务核对监控状态');
    let addedJobs = 0;
    for (const jobId of ids) addedJobs += Number(db.prepare('INSERT OR IGNORE INTO publish_bridge_jobs(event_id,job_id,created_at) VALUES(?,?,?)').run(event.event_id, jobId, clock()).changes);
    return update(event, 'queued', '已加入对应账号的增量采集队列', { attempts: event.attempts + addedJobs, next_check_at: null });
  }
  function evidence(event, input) {
    const baseline = new Set(decode(event.baseline_ids, []));
    let found = 0, verified = 0, added = 0, conflicts = 0, wrongAuthor = false;
    for (const id of input.publication_ids) {
      const post = db.prepare('SELECT author_sec_uid FROM posts WHERE id=?').get(id);
      if (!post) continue;
      if (post.author_sec_uid !== input.account_sec_uid) { wrongAuthor = true; continue; }
      found += 1; if (!baseline.has(id)) added += 1;
      const dirty = db.prepare('SELECT dirty FROM post_state WHERE post_id=?').get(id);
      const mapped = db.prepare('SELECT 1 FROM sheet_rows WHERE author=? AND post_id=?').get(input.account_sec_uid, id);
      const synced = db.prepare('SELECT 1 FROM sync_cells WHERE author=? AND post_id=?').get(input.account_sec_uid, id);
      const open = Number(db.prepare("SELECT count(*) AS n FROM conflicts WHERE author=? AND post_id=? AND status='open'").get(input.account_sec_uid, id).n);
      conflicts += open;
      if (dirty?.dirty === 0 && mapped && synced && !open) verified += 1;
    }
    return { found, verified, added, conflicts, wrongAuthor };
  }
  function scanAdded(eventId) {
    let added = 0;
    for (const task of db.prepare("SELECT t.progress FROM publish_bridge_jobs b JOIN tasks t ON t.id=b.job_id WHERE b.event_id=? AND t.status='success'").all(eventId)) {
      const count = decode(task.progress).collection?.added;
      if (Number.isSafeInteger(count) && count > 0) added += count;
    }
    return added;
  }
  function lastTask(eventId) {
    return db.prepare('SELECT t.* FROM publish_bridge_jobs b JOIN tasks t ON t.id=b.job_id WHERE b.event_id=? ORDER BY b.ordinal DESC LIMIT 1').get(eventId);
  }
  function reconcile(event, allowQueue) {
    if (TERMINAL.has(event.status)) return event;
    const input = { ...decode(event.payload), ...currentEvidence(event) }, now = clock(), target = account(event.account_sec_uid);
    const eventScope = deviceRegistry.scopes(event.device_id);
    if (eventScope === undefined || eventScope !== null && !eventScope.has(event.account_sec_uid)) return update(event, 'needs_attention', '设备账号授权已变更，事件已暂停');
    if (!target) return update(event, 'needs_attention', '对应账号已从采集服务移除');
    if (!target.enabled) return update(event, 'needs_attention', '对应账号已暂停监控，恢复前不会新增采集任务');
    if (now < event.due_at) return update(event, 'waiting_publication', '已保存平台预约时间，尚未到增量检查时间');
    const proof = evidence(event, input), completeIds = input.publication_ids.length === input.accepted_count;
    if (proof.wrongAuthor) return update(event, 'needs_attention', '投稿ID与事件账号不匹配，请核对投稿结果');
    if (proof.conflicts) return update(event, 'needs_attention', '预期投稿在同步服务核对中存在人工修改冲突，请到采集服务处理', { added: proof.added });
    if (completeIds && proof.verified === input.accepted_count) return update(event, 'synced', '本轮提供的投稿ID已按作者核对并完成同步服务核对', { checked_at: new Date(now).toISOString(), added: proof.added, next_check_at: null });
    const task = lastTask(event.event_id);
    if (!task && jobs(event.event_id).length) return update(event, 'needs_attention', '原采集任务记录已不存在，请先核对队列恢复情况');
    if (!task) return allowQueue ? enqueue(event, target) : update(event, 'accepted', '事件已接收，等待调度增量检查');
    if (ACTIVE_TASKS.has(task.status)) {
      if (task.status === 'waiting_login') return update(event, 'needs_attention', '采集任务等待观察账号登录，请在采集服务完成登录');
      return update(event, task.status === 'running' ? 'running' : 'queued', task.status === 'retry' ? '采集任务正在按原队列策略重试' : task.status === 'running' ? '对应账号的采集与同步服务核对正在执行' : '对应账号的增量检查已排队');
    }
    if (task.status !== 'success') return update(event, 'needs_attention', task.status === 'partial' ? '采集或同步服务核对尚未完整完成，请在采集服务核对差额或冲突' : task.status === 'paused' ? '采集任务已暂停，请在采集服务恢复' : '采集任务未成功结束，请到采集服务查看并重试');
    const result = decode(task.progress);
    if (result.sync?.complete !== true || Number(result.sync?.conflicts || 0) !== 0) return update(event, 'needs_attention', '任务缺少无冲突的同步服务核对完成证据，请在采集服务核对');
    const scanCount = scanAdded(event.event_id), untracked = input.publication_ids.length < input.accepted_count;
    const budgetEnded = event.attempts >= retryDelaysMs.length + 1 || now >= event.deadline;
    if (untracked && (scanCount > 0 || budgetEnded) && proof.verified === input.publication_ids.length) {
      return update(event, 'checked', scanCount > 0 ? '增量检查和同步服务核对完成；未逐条匹配本轮作品，新增数为账号扫描结果' : '有界增量重查已完成，暂未识别本轮作品；未逐条匹配，必要时请人工核对', { checked_at: new Date(now).toISOString(), added: scanCount, next_check_at: null });
    }
    if (budgetEnded) return update(event, 'needs_attention', '有界重查后仍未核对齐预期投稿ID，请检查公开可见性或同步状态', { added: proof.added, next_check_at: null });
    if (event.last_finished_job_id !== task.id) {
      const delay = retryDelaysMs[Math.min(Math.max(0, event.attempts - 1), retryDelaysMs.length - 1)];
      return update(event, 'pending_visibility', untracked ? '本次增量扫描暂无可匹配的新内容，将有界重查；未逐条匹配本轮作品' : `已核对 ${proof.verified}/${input.accepted_count} 个预期投稿，等待其公开可见或完成同步`, { last_finished_job_id: task.id, next_check_at: now + delay, added: untracked ? scanCount : proof.added });
    }
    if (allowQueue && event.next_check_at <= now) return enqueue(event, target);
    return update(event, 'pending_visibility', event.message);
  }
  function view(event) {
    const input = decode(event.payload), current = currentEvidence(event);
    const result = { event_id: event.event_id, status: event.status, job_ids: jobs(event.event_id), message: event.message,
      updated_at: new Date(event.updated_at).toISOString(), ...current };
    if (event.added != null) {
      // IDs supplied later have no known baseline at the original submission.
      // Preserve account-scan attribution instead of claiming a new matched post.
      const lateIds = current.publication_ids.some(id => !input.publication_ids.includes(id));
      result.added = lateIds ? scanAdded(event.event_id) : event.added;
      result.added_scope = !lateIds && current.publication_ids.length === input.accepted_count ? 'expected_ids' : 'account_scan';
    }
    if (event.checked_at) result.checked_at = event.checked_at;
    return result;
  }

  return {
    accounts(deviceId) {
      const allowed = authorize(deviceId);
      const values = allowed === null ? store.accounts() : store.accounts().filter(value => allowed.has(value.sec_uid));
      return { accounts: values.map(({ id, sec_uid, handle, nickname, enabled }) => ({ id, sec_uid, handle, nickname, enabled: Boolean(enabled) })) };
    },
    submitEvent(deviceId, value) {
      const input = normalizeEvent(value);
      if (deviceId !== input.device_id) throw new BridgeError('事件device_id与认证设备不一致', 403, 'device_mismatch');
      authorize(deviceId, input.account_sec_uid);
      return transaction(() => {
        const previous = row(input.event_id), payload = JSON.stringify(input);
        if (previous) {
          if (previous.device_id !== deviceId || previous.payload !== payload) throw new BridgeError('event_id已用于不同事件内容', 409, 'event_conflict');
          return decode(previous.acceptance);
        }
        const target = account(input.account_sec_uid);
        if (!target) throw new BridgeError('账号尚未加入外部采集服务', 422, 'account_not_configured');
        const now = clock(), due = Math.max(now, input.expected_publish_at ? Date.parse(input.expected_publish_at) : now);
        const baseline = input.publication_ids.filter(id => db.prepare('SELECT 1 FROM posts WHERE id=? AND author_sec_uid=?').get(id, input.account_sec_uid));
        db.prepare(`INSERT INTO publish_bridge_events(event_id,device_id,batch_id,account_sec_uid,payload,acceptance,baseline_ids,status,message,created_at,updated_at,due_at,deadline)
          VALUES(?,?,?,?,?,?,?,'accepted','事件已持久化',?,?,?,?)`).run(input.event_id, deviceId, input.batch_id, input.account_sec_uid, payload, '{}', JSON.stringify(baseline), now, now, due, due + visibilityWindowMs);
        let event = row(input.event_id);
        event = !target.enabled ? update(event, 'needs_attention', '对应账号已暂停监控，恢复前不会新增采集任务') : due > now ? update(event, 'waiting_publication', '已保存平台预约时间，尚未到增量检查时间') : enqueue(event, target);
        const acceptance = { event_id: event.event_id, status: 'accepted', job_ids: jobs(event.event_id) };
        db.prepare('UPDATE publish_bridge_events SET acceptance=? WHERE event_id=?').run(JSON.stringify(acceptance), event.event_id);
        return acceptance;
      });
    },
    submitEvidence(deviceId, eventId, value) {
      identifier(eventId, 'event_id'); authorize(deviceId);
      return transaction(() => {
        let event = row(eventId);
        if (!event || event.device_id !== deviceId) throw new BridgeError('事件不存在', 404, 'event_not_found');
        authorize(deviceId, event.account_sec_uid);
        const input = normalizeEvidence(value, decode(event.payload).accepted_count);
        const ids = JSON.stringify(input.publication_ids);
        const previous = db.prepare('SELECT publication_ids FROM publish_bridge_evidence WHERE event_id=? AND receipt_revision=?').get(eventId, input.receipt_revision);
        if (previous && previous.publication_ids !== ids) throw new BridgeError('同一回执修订号已保存不同核对证据', 409, 'evidence_conflict');
        const current = currentEvidence(event);
        const changed = !previous && input.receipt_revision > current.evidence_revision && ids !== JSON.stringify(current.publication_ids);
        if (!previous) {
          db.prepare('INSERT INTO publish_bridge_evidence VALUES(?,?,?,?)').run(eventId, input.receipt_revision, ids, clock());
        }
        if (changed) {
          const last = lastTask(eventId), now = clock();
          event = update(event, 'accepted', '回执证据已更新，正在重新核对作品', {
            checked_at: null, added: null, attempts: last && ACTIVE_TASKS.has(last.status) ? 1 : 0,
            next_check_at: now, polled_at: 0,
            last_finished_job_id: last?.status === 'success' ? last.id : null,
            deadline: Math.max(now, event.due_at) + visibilityWindowMs,
          });
        }
        return { ...view(reconcile(event, changed)), accepted_receipt_revision: input.receipt_revision };
      });
    },
    eventStatus(deviceId, eventId) {
      identifier(eventId, 'event_id'); authorize(deviceId);
      return transaction(() => {
        const event = row(eventId);
        if (!event || event.device_id !== deviceId) throw new BridgeError('事件不存在', 404, 'event_not_found');
        authorize(deviceId, event.account_sec_uid);
        return view(reconcile(event, false));
      });
    },
    tick({ limit = 100 } = {}) {
      if (!Number.isInteger(limit) || limit < 1 || limit > 1000) throw new BridgeError('tick limit无效');
      return transaction(() => {
        const events = db.prepare("SELECT * FROM publish_bridge_events WHERE status NOT IN ('synced','checked') ORDER BY polled_at,COALESCE(next_check_at,due_at),created_at,event_id LIMIT ?").all(limit);
        return events.map(event => {
          db.prepare('UPDATE publish_bridge_events SET polled_at=? WHERE event_id=?').run(clock(), event.event_id);
          return view(reconcile(event, true));
        });
      });
    },
  };
}

module.exports = { createPublishBridge };
