'use strict';

// Device registry: static devices come from config.json plus environment
// tokens; LAN workstations may enroll themselves once and receive their own
// device_id and credential. Only a hash of each enrolled credential is kept.

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { BridgeError, deviceScopes } = require('./contract.cjs');

const MACHINE_ID = /^[A-Za-z0-9._:-]{8,128}$/;
const LABEL_LIMIT = 64;

function sha256(value) { return crypto.createHash('sha256').update(value).digest('hex'); }
function credentialsFromEnvironment(devices, environment) {
  deviceScopes(devices);
  const tokens = new Set();
  return devices.map(device => {
    if (typeof device.token_env !== 'string' || !/^[A-Z][A-Z0-9_]{0,127}$/.test(device.token_env) || Object.hasOwn(device, 'token')) throw new BridgeError('设备仅能通过token_env指定运行时凭据', 500, 'configuration_error');
    const token = environment[device.token_env];
    if (typeof token !== 'string' || !token || /[\s\x00-\x1f\x7f]/.test(token) || token.length > 4096 || tokens.has(token)) throw new BridgeError('设备凭据环境变量缺失、格式无效或被多设备共用', 500, 'configuration_error');
    tokens.add(token);
    return { deviceId: device.device_id, token: Buffer.from(token, 'utf8') };
  });
}
function ipv4ToNumber(value) {
  const parts = value.split('.');
  if (parts.length !== 4 || parts.some(part => !/^\d{1,3}$/.test(part) || Number(part) > 255)) return null;
  return parts.reduce((total, part) => total * 256 + Number(part), 0);
}
function inNetwork(address, network) {
  const [base, bitsText] = String(network).split('/');
  const bits = Number(bitsText);
  const remote = ipv4ToNumber(address), target = ipv4ToNumber(base);
  if (remote === null || target === null || !Number.isInteger(bits) || bits < 0 || bits > 32) return false;
  const mask = bits === 0 ? 0 : (0xffffffff << (32 - bits)) >>> 0;
  return (remote & mask) >>> 0 === (target & mask) >>> 0;
}
function remoteAddress(request) {
  const raw = request.socket?.remoteAddress || '';
  return raw.startsWith('::ffff:') ? raw.slice(7) : raw;
}

function createDeviceRegistry({ devices = [], environment = process.env, stateFile = null, enrollment = null, clock = Date.now } = {}) {
  if (!Array.isArray(devices)) throw new BridgeError('设备配置格式无效', 500, 'configuration_error');
  // Enrollment-only deployments have no static devices; contract validation for
  // explicit device lists still applies whenever at least one is configured.
  const staticDevices = devices.length ? credentialsFromEnvironment(devices, environment) : [];
  const scopeMap = devices.length ? deviceScopes(devices) : new Map();
  const staticScopes = new Map(staticDevices.map(device => [device.deviceId, scopeMap.get(device.deviceId)]));
  const settings = enrollment && typeof enrollment === 'object' ? {
    enabled: enrollment.enabled === true,
    publicEndpoint: typeof enrollment.public_endpoint === 'string' ? enrollment.public_endpoint.replace(/\/$/, '') : null,
    networks: Array.isArray(enrollment.allowed_networks) ? enrollment.allowed_networks.filter(value => typeof value === 'string') : [],
    maxDevices: Number.isSafeInteger(enrollment.max_devices) && enrollment.max_devices > 0 ? Math.min(enrollment.max_devices, 1000) : 100,
    perMinute: Number.isSafeInteger(enrollment.per_minute) && enrollment.per_minute > 0 ? Math.min(enrollment.per_minute, 60) : 5,
  } : { enabled: false };
  const state = { devices: [] };
  if (stateFile && fs.existsSync(stateFile)) {
    try {
      const parsed = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
      if (Array.isArray(parsed?.devices)) state.devices = parsed.devices.filter(item => item && typeof item.device_id === 'string' && typeof item.machine_id === 'string' && typeof item.credential_hash === 'string');
    } catch { throw new BridgeError('已登记设备文件无法读取', 500, 'configuration_error'); }
  }
  const byHash = new Map(state.devices.filter(item => !item.revoked).map(item => [item.credential_hash, item]));
  const byMachine = new Map(state.devices.map(item => [item.machine_id, item]));
  const attempts = new Map();
  function persist() {
    if (!stateFile) return;
    fs.mkdirSync(path.dirname(stateFile), { recursive: true });
    const temporary = stateFile + '.' + process.pid + '.tmp';
    fs.writeFileSync(temporary, JSON.stringify({ version: 1, devices: state.devices }, null, 2), { mode: 0o600 });
    fs.renameSync(temporary, stateFile);
  }
  function rateAllowed(address) {
    const now = clock();
    const recent = (attempts.get(address) || []).filter(at => now - at < 60000);
    if (recent.length >= settings.perMinute) return false;
    recent.push(now);
    attempts.set(address, recent);
    return true;
  }
  return {
    enrollmentEnabled: settings.enabled,
    enroll(machineId, label, request) {
      if (!settings.enabled) throw new BridgeError('设备自动登记未开启', 403, 'enrollment_disabled');
      const address = remoteAddress(request);
      if (settings.networks.length && !settings.networks.some(network => inNetwork(address, network))) throw new BridgeError('当前网络不允许自动登记设备', 403, 'enrollment_forbidden');
      if (!rateAllowed(address)) throw new BridgeError('设备登记过于频繁，请稍后重试', 429, 'enrollment_throttled');
      if (typeof machineId !== 'string' || !MACHINE_ID.test(machineId)) throw new BridgeError('machine_id格式无效', 422, 'invalid_enrollment');
      if (label != null && (typeof label !== 'string' || label.length > LABEL_LIMIT)) throw new BridgeError('设备名称格式无效', 422, 'invalid_enrollment');
      const credential = crypto.randomBytes(32).toString('base64url');
      const hash = sha256(credential);
      let device = byMachine.get(machineId);
      if (!device) {
        if (state.devices.filter(item => !item.revoked).length >= settings.maxDevices) throw new BridgeError('已达到设备登记上限，请由管理员清理', 409, 'enrollment_limit');
        device = { device_id: crypto.randomUUID(), machine_id: machineId, label: label || '', created_at: new Date(clock()).toISOString(), revoked: false };
        state.devices.push(device);
        byMachine.set(machineId, device);
      }
      if (device.credential_hash) byHash.delete(device.credential_hash);
      device.credential_hash = hash;
      device.last_seen_at = new Date(clock()).toISOString();
      if (label != null) device.label = label;
      byHash.set(hash, device);
      persist();
      return { endpoint: settings.publicEndpoint, device_id: device.device_id, credential, accounts: null };
    },
    authenticate(token) {
      const candidate = Buffer.from(token, 'utf8');
      for (const device of staticDevices) if (device.token.length === candidate.length && crypto.timingSafeEqual(candidate, device.token)) return device.deviceId;
      const enrolled = byHash.get(sha256(candidate));
      return enrolled ? enrolled.device_id : null;
    },
    scopes(deviceId) {
      if (staticScopes.has(deviceId)) return staticScopes.get(deviceId);
      const enrolled = state.devices.find(item => item.device_id === deviceId && !item.revoked);
      return enrolled ? null : undefined;
    },
    devices() {
      return [
        ...staticDevices.map(device => ({ device_id: device.deviceId, source: 'config', revoked: false })),
        ...state.devices.map(device => ({ device_id: device.device_id, source: 'enrolled', label: device.label, machine_id: device.machine_id, created_at: device.created_at, last_seen_at: device.last_seen_at, revoked: Boolean(device.revoked) })),
      ];
    },
  };
}

module.exports = { createDeviceRegistry, credentialsFromEnvironment };
