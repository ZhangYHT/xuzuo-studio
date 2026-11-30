'use strict';

const http = require('node:http');
const https = require('node:https');
const { timingSafeEqual } = require('node:crypto');
const { BridgeError, deviceScopes } = require('./contract.cjs');

function resolveDeviceCredentials(devices, environment) {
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

function createBridgeServer({ bridge, devices, environment = process.env, allowedHosts = [], allowedOrigins = [], tls = null, logger = () => {} } = {}) {
  if (!bridge?.submitEvent || !bridge?.eventStatus || !bridge?.submitEvidence) throw new BridgeError('缺少桥接服务工厂', 500, 'configuration_error');
  const credentials = resolveDeviceCredentials(devices, environment);
  if (!Array.isArray(allowedHosts) || allowedHosts.some(value => {
    const match = typeof value === 'string' && /^([A-Za-z0-9.-]+):(\d{1,5})$/.exec(value);
    return !match || Number(match[2]) < 1 || Number(match[2]) > 65535;
  })) throw new BridgeError('allowed_hosts需要为明确主机地址与端口', 500, 'configuration_error');
  if (!Array.isArray(allowedOrigins) || allowedOrigins.some(value => { try { const url = new URL(value); return !['http:', 'https:'].includes(url.protocol) || url.origin !== value; } catch { return true; } })) throw new BridgeError('allowed_origins需要为明确的HTTP或HTTPS来源', 500, 'configuration_error');
  const configuredHosts = new Set(allowedHosts.map(value => value.toLowerCase())), configuredOrigins = new Set(allowedOrigins);

  function principal(request) {
    const host = request.headers.host;
    const localHosts = new Set([`127.0.0.1:${server.address()?.port}`, `localhost:${server.address()?.port}`]);
    if (typeof host !== 'string' || !localHosts.has(host.toLowerCase()) && !configuredHosts.has(host.toLowerCase())) throw new BridgeError('请求Host未获准', 403, 'host_forbidden');
    const origin = request.headers.origin;
    const scheme = tls ? 'https' : 'http';
    if (request.headers['sec-fetch-site'] === 'cross-site' || origin && origin !== `${scheme}://${host}` && !configuredOrigins.has(origin)) throw new BridgeError('浏览器跨站来源未获准', 403, 'origin_forbidden');
    const match = /^Bearer ([^\s\x00-\x1f\x7f]+)$/i.exec(request.headers.authorization || '');
    if (!match) throw new BridgeError('需要有效设备凭据', 401, 'unauthorized');
    const candidate = Buffer.from(match[1], 'utf8');
    const found = credentials.find(value => value.token.length === candidate.length && timingSafeEqual(candidate, value.token));
    if (!found) throw new BridgeError('设备认证失败', 401, 'unauthorized');
    return found.deviceId;
  }
  async function body(request) {
    if (!/^application\/json(?:\s*;|$)/i.test(request.headers['content-type'] || '')) throw new BridgeError('请求需要JSON内容', 415, 'unsupported_media_type');
    const declared = Number(request.headers['content-length']);
    if (Number.isFinite(declared) && declared > 64000) throw new BridgeError('事件请求超过64KB', 413, 'request_too_large');
    const chunks = []; let size = 0;
    for await (const chunk of request) {
      size += chunk.length;
      if (size > 64000) throw new BridgeError('事件请求超过64KB', 413, 'request_too_large');
      chunks.push(chunk);
    }
    try { return JSON.parse(Buffer.concat(chunks).toString('utf8')); }
    catch { throw new BridgeError('JSON内容无效', 400, 'invalid_json'); }
  }
  function reply(response, status, value) {
    response.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer', ...(status === 401 ? { 'WWW-Authenticate': 'Bearer' } : {}) });
    response.end(JSON.stringify(value));
  }
  const handler = async (request, response) => {
    try {
      const deviceId = principal(request), address = new URL(request.url, 'http://127.0.0.1');
      if (address.search) throw new BridgeError('此接口不接受查询参数');
      if (request.method === 'GET' && address.pathname === '/v1/accounts') return reply(response, 200, bridge.accounts(deviceId));
      if (request.method === 'POST' && address.pathname === '/v1/publication-events') return reply(response, 202, bridge.submitEvent(deviceId, await body(request)));
      const evidence = /^\/v1\/publication-events\/([A-Za-z0-9][A-Za-z0-9._:-]{0,127})\/evidence$/.exec(address.pathname);
      if (request.method === 'POST' && evidence) return reply(response, 200, bridge.submitEvidence(deviceId, evidence[1], await body(request)));
      const match = /^\/v1\/publication-events\/([A-Za-z0-9][A-Za-z0-9._:-]{0,127})$/.exec(address.pathname);
      if (request.method === 'GET' && match) return reply(response, 200, bridge.eventStatus(deviceId, match[1]));
      throw new BridgeError('接口不存在', 404, 'not_found');
    } catch (error) {
      const status = error instanceof BridgeError ? error.status : 500;
      // Only fixed codes/statuses reach logs. Headers, bodies and thrown runtime
      // messages may contain sensitive data and are deliberately excluded.
      logger({ status, code: error instanceof BridgeError ? error.code : 'internal_error' });
      if (response.headersSent) return response.destroy();
      reply(response, status, { error: error instanceof BridgeError ? error.message : '桥接服务暂时失败，请使用相同event_id重试', code: error instanceof BridgeError ? error.code : 'internal_error' });
    }
  };
  const server = tls ? https.createServer({ ...tls, minVersion: 'TLSv1.2' }, handler) : http.createServer(handler);
  server.requestTimeout = 15000;
  server.headersTimeout = 10000;
  return server;
}

module.exports = { createBridgeServer, resolveDeviceCredentials };
