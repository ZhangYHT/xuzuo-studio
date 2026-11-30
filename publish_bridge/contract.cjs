'use strict';

class BridgeError extends Error {
  constructor(message, status = 422, code = 'invalid_request') {
    super(message); this.status = status; this.code = code;
  }
}

function identifier(value, label) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(value)) {
    throw new BridgeError(`${label}需要为1至128位字母、数字或 . _ : -`);
  }
  return value;
}

function timestamp(value, label) {
  if (typeof value !== 'string' || value.length > 64) throw new BridgeError(`${label}需要包含时区的ISO时间`);
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?(Z|[+-](\d{2}):(\d{2}))$/.exec(value);
  const epoch = Date.parse(value);
  if (!match || !Number.isFinite(epoch)) throw new BridgeError(`${label}需要包含时区的ISO时间`);
  const [, year, month, day, hour, minute, second] = match.map((part, index) => index > 0 && index < 7 ? Number(part) : part);
  const date = new Date(Date.UTC(year, month - 1, day));
  if (year < 2000 || year > 2100 || date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day || hour > 23 || minute > 59 || second > 59 || Number(match[8] || 0) > 14 || Number(match[9] || 0) > 59 || (Number(match[8]) === 14 && Number(match[9]) !== 0)) {
    throw new BridgeError(`${label}不是有效时间`);
  }
  return new Date(epoch).toISOString();
}

function normalizeEvent(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new BridgeError('事件需要为JSON对象');
  const allowed = new Set(['schema_version', 'event_id', 'device_id', 'batch_id', 'account_sec_uid', 'submitted_at', 'expected_publish_at', 'publication_ids', 'accepted_count', 'source']);
  if (Object.keys(input).some(key => !allowed.has(key))) throw new BridgeError('事件包含当前协议不支持的字段');
  if (input.schema_version !== 1) throw new BridgeError('仅支持schema_version 1');
  if (typeof input.account_sec_uid !== 'string' || !input.account_sec_uid || input.account_sec_uid.length > 256 || /[\s\x00-\x1f\x7f]/.test(input.account_sec_uid)) throw new BridgeError('account_sec_uid格式有误');
  if (!Number.isInteger(input.accepted_count) || input.accepted_count < 1 || input.accepted_count > 100) throw new BridgeError('accepted_count需要为1至100的整数');
  const publicationIds = normalizePublicationIds(input.publication_ids, input.accepted_count);
  if (!['platform', 'manual'].includes(input.source)) throw new BridgeError('source需要为platform或manual');
  return {
    schema_version: 1, event_id: identifier(input.event_id, 'event_id'), device_id: identifier(input.device_id, 'device_id'),
    batch_id: identifier(input.batch_id, 'batch_id'), account_sec_uid: input.account_sec_uid,
    submitted_at: timestamp(input.submitted_at, 'submitted_at'),
    expected_publish_at: input.expected_publish_at == null ? null : timestamp(input.expected_publish_at, 'expected_publish_at'),
    publication_ids: publicationIds, accepted_count: input.accepted_count, source: input.source,
  };
}

function normalizePublicationIds(value, acceptedCount) {
  if (!Array.isArray(value) || value.length > acceptedCount || value.some(id => typeof id !== 'string' || !/^\d{18,20}$/.test(id)) || new Set(value).size !== value.length) throw new BridgeError('publication_ids需要为不重复的18至20位投稿ID字符串，数量不能超过accepted_count');
  return [...value].sort();
}

function normalizeEvidence(input, acceptedCount) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new BridgeError('补充核对证据需要为JSON对象');
  const allowed = new Set(['schema_version', 'receipt_revision', 'publication_ids']);
  if (Object.keys(input).some(key => !allowed.has(key))) throw new BridgeError('补充核对证据包含当前协议不支持的字段');
  if (input.schema_version !== 1) throw new BridgeError('仅支持schema_version 1');
  if (!Number.isSafeInteger(input.receipt_revision) || input.receipt_revision < 1) throw new BridgeError('receipt_revision需要为正整数安全修订号');
  return { receipt_revision: input.receipt_revision, publication_ids: normalizePublicationIds(input.publication_ids, acceptedCount) };
}

function deviceScopes(devices) {
  if (!Array.isArray(devices) || !devices.length) throw new BridgeError('至少配置一个设备及其账号白名单', 500, 'configuration_error');
  const scopes = new Map();
  for (const device of devices) {
    const id = identifier(device.device_id, 'device_id');
    const list = device.allowed_account_sec_uids;
    if (scopes.has(id) || !Array.isArray(list) || !list.length || list.some(value => typeof value !== 'string' || !value || value.length > 256 || /[\s\x00-\x1f\x7f]/.test(value))) throw new BridgeError('设备ID重复或账号白名单为空/无效', 500, 'configuration_error');
    scopes.set(id, new Set(list));
  }
  return scopes;
}

module.exports = { BridgeError, identifier, normalizeEvent, normalizeEvidence, deviceScopes };
