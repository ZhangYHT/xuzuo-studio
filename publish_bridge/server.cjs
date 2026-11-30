'use strict';

const fs = require('node:fs');
const path = require('node:path');
const net = require('node:net');
const { createPublishBridge } = require('./bridge.cjs');
const { createBridgeServer } = require('./http.cjs');
const { createDeviceRegistry } = require('./registry.cjs');
const { BRIDGE_VERSION, SCHEMA_VERSION } = require('./version.cjs');

function listenerOptions(config, environment = process.env) {
  const host = config.bind_host ?? '127.0.0.1';
  if (typeof host !== 'string' || !net.isIPv4(host)) throw new Error('桥接监听地址需要为明确IPv4地址');
  const port = config.port ?? 18768;
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('桥接端口无效');
  if (config.tls == null) {
    if (host !== '127.0.0.1') throw new Error('未配置TLS时桥接HTTP仅监听127.0.0.1');
    return { host, port, tls: null };
  }
  if (typeof config.tls !== 'object' || Array.isArray(config.tls)) throw new Error('TLS需要指定证书与私钥文件');
  if (typeof config.tls.cert_file !== 'string' || !path.isAbsolute(config.tls.cert_file)) throw new Error('TLS证书需要使用绝对文件路径');
  let key;
  if (config.tls.key_env != null) {
    if (config.tls.key_file != null || typeof config.tls.key_env !== 'string' || !/^[A-Z][A-Z0-9_]{0,127}$/.test(config.tls.key_env)) throw new Error('TLS私钥需要仅指定key_env或key_file之一');
    key = environment[config.tls.key_env];
    if (typeof key !== 'string' || !key.trim()) throw new Error('TLS私钥环境变量缺失');
  } else {
    if (typeof config.tls.key_file !== 'string' || !path.isAbsolute(config.tls.key_file)) throw new Error('TLS私钥需要使用绝对文件路径');
    key = fs.readFileSync(config.tls.key_file);
  }
  return { host, port, tls: { key, cert: fs.readFileSync(config.tls.cert_file) } };
}

function start({ configFile, environment = process.env } = {}) {
  if (!configFile) throw new Error('需要--config指定无密钥的设备及账号白名单配置');
  const config = JSON.parse(fs.readFileSync(path.resolve(configFile), 'utf8'));
  const project = environment.WATCH_PROJECT_DIR;
  if (!project || !path.isAbsolute(project)) throw new Error('WATCH_PROJECT_DIR需要指向已部署采集项目的绝对路径');
  const listener = listenerOptions(config, environment);
  const registry = createDeviceRegistry({
    devices: config.devices || [],
    environment,
    stateFile: path.join(__dirname, 'private', 'enrolled-devices.json'),
    enrollment: config.enrollment || null,
  });
  const { openStore } = require(path.join(project, 'lib', 'store.cjs'));
  // recoverJobs stays false. Queue recovery and task execution remain exclusively
  // owned by the existing collection worker; this process never claims a job.
  const store = openStore(environment.WATCH_DATA_DIR || path.join(project, 'data'));
  let server;
  try {
    const bridge = createPublishBridge({ store, registry, ...(config.visibility_retry_delays_ms ? { retryDelaysMs: config.visibility_retry_delays_ms } : {}) });
    server = createBridgeServer({ bridge, registry, allowedHosts: config.allowed_hosts || [], allowedOrigins: config.allowed_origins || [], tls: listener.tls });
    const timer = setInterval(() => { try { bridge.tick(); } catch { console.error('Publish bridge scheduler failed; pending events remain durable.'); } }, 5000);
    timer.unref();
    server.listen(listener.port, listener.host, () => console.log(`Publish bridge ${BRIDGE_VERSION} (schema ${SCHEMA_VERSION}) listening on ${listener.tls ? 'https' : 'http'}://${listener.host}:${listener.port}`));
    let closing = false;
    const close = () => {
      if (closing) return; closing = true; clearInterval(timer);
      server.close(() => store.db.close());
      server.closeIdleConnections();
    };
    server.once('error', () => { clearInterval(timer); store.db.close(); console.error('Publish bridge could not start.'); process.exitCode = 1; });
    return { server, bridge, close };
  } catch (error) { store.db.close(); throw error; }
}

if (require.main === module) {
  try {
    const index = process.argv.indexOf('--config');
    const running = start({ configFile: index >= 0 ? process.argv[index + 1] : null });
    process.once('SIGINT', running.close); process.once('SIGTERM', running.close);
  } catch { console.error('Publish bridge startup failed. Check config, WATCH_PROJECT_DIR and device credential environment variables.'); process.exitCode = 1; }
}

module.exports = { start, listenerOptions };
