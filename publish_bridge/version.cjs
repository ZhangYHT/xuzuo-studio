'use strict';

// Version marker for operations: printed once at startup so the deployed
// bridge build can be identified from service.log without diffing files.
const BRIDGE_VERSION = '0.7.1';
// Bump only together with an explicit data migration. The table prefix is a
// deployment compatibility contract; see README "命名与数据兼容".
const SCHEMA_VERSION = 1;

module.exports = { BRIDGE_VERSION, SCHEMA_VERSION };
