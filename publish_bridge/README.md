# 外部采集联动桥接

此服务与外部采集服务部署在同一台 Windows 主机，接收投稿工具发来的成功条目事件，再把对应账号放入原有增量队列。采集、登录、素材处理和通知同步继续由采集服务执行。服务不启动浏览器或第二个 worker。

开发版仅使用自造设备、账号与事件测试。真实账号绑定和设备凭据在使用者验收接入时配置；示例文件不包含真实账号或密钥。

## 运行

要求 Node 24，以及已部署、已有 worker 的外部采集服务。将无密钥配置放在部署主机的运维目录，参照 `config.example.json` 填写设备ID、该设备允许访问的非空 `sec_uid` 白名单，以及保存凭据的环境变量名称 `token_env`。禁止用昵称、投稿工具本地账号UUID或通配符代替平台 `sec_uid`。

在服务运行环境设置 `WATCH_PROJECT_DIR` 为既有采集项目的绝对路径。默认数据库目录为该项目的 `data`；已有部署若使用其它位置，通过 `WATCH_DATA_DIR` 指定同一数据目录。设备凭据由各 `token_env` 对应的运行时环境变量提供，每个设备使用独立值。配置文件仅保存变量名称，服务不会生成凭据或打印它们。

```powershell
node publish_bridge/server.cjs --config C:\ServiceConfig\publish-bridge.json
```

默认通过HTTP监听 `127.0.0.1:18768`。内网设备可以直接连接HTTPS桥接服务。此时将 `bind_host` 设为服务器的明确IPv4地址，并在 `tls.cert_file` 指定证书PEM的绝对路径，通过 `tls.key_env` 指定运行时私钥环境变量名称。私钥也可通过 `tls.key_file` 指定绝对文件路径，两个来源只能选择一个。服务要求TLS 1.2及以上，客户端必须校验证书和服务器地址。

通过TLS反向代理接入时，可以继续使用默认回环HTTP监听，代理保留客户端的 `Authorization: Bearer ...`。在 `allowed_hosts` 指定准确的 `主机:端口`，例如 `sync.example.internal:18768`，在 `allowed_origins` 指定确实需要的浏览器来源。桌面后端客户端无需Origin。服务不开放CORS，未配置TLS时仅允许回环HTTP监听。

启动日志会打印桥接版本与数据格式版本（`Publish bridge <版本> (schema <N>) listening ...`），部署排查时先比对这一行即可确认实际运行的构建。

### 设备自动登记

内网工作站可以在首次连接时自动领取设备编号与凭据，管理员无需逐台填写。在 `config.json` 增加 `enrollment` 段后启用：

```json
"enrollment": {
  "enabled": true,
  "public_endpoint": "https://sync.example.internal:18768",
  "allowed_networks": ["192.0.2.0/24"],
  "max_devices": 100,
  "per_minute": 5
}
```

- `allowed_networks` 使用IPv4 CIDR；留空表示不限制来源网络。建议始终填写内网网段。
- 登记接口 `POST /v1/enrollments` 不接受凭据；成功响应返回 `endpoint`、`device_id` 和只在这一次返回的 `credential`。服务端只保存凭据的SHA-256摘要，文件位于 `private/enrolled-devices.json`。
- 同一 `machine_id` 重复登记会轮换凭据，便于重装或重置后重新接入；总量受 `max_devices` 限制，同一来源IP受 `per_minute` 限流。
- 自动登记的设备可以访问采集服务中的全部账号；如需按账号收紧，请改用 `devices` 静态白名单。撤销设备时停止服务，将该设备条目标记为 `"revoked": true` 后重启。
- 自动登记不等于账号绑定：哪些账号参与采集仍由采集服务自身的账号与开关决定。
- 内网桥接通常使用自签证书。投稿端首次登记时会固定服务器证书的SHA-256指纹（`tls_pin`），后续请求指纹不符即拒绝；也可通过 `XUZUO_COLLECTION_CA` 指定私有 CA 改用标准链验证。更换证书后需清除投稿端的 `tls_pin` 并重新登记。

### 命名与数据兼容

`publish_bridge_events`、`publish_bridge_jobs`、`publish_bridge_evidence` 三个表前缀是**部署兼容约定**：生产数据库里保存着在途事件，表名或列含义变更前必须提供迁移方案并更新本文档与 `version.cjs` 的 `SCHEMA_VERSION`。不要为了改名而改名；确需变更时先在部署环境完成表迁移。

此进程使用上述三个自有表及索引，沿用既有 `openStore` 的正常初始化路径。事件、补证与各自入队操作在同一事务中提交，已有worker负责领取、恢复和重试。定时器每5秒调度到期事件，重启继续使用已保存事件和时间。

运维停止桥接进程不会删除事件、采集任务或现有账号。设备环境变量或TLS文件变更需要重启服务。不要让另一份采集程序打开不同数据库目录，否则事件会进入错误的队列。Windows服务启动和设备凭据分发由部署环境配置。

## HTTP协议

除设备登记外，所有接口均要求有效Bearer凭据；静态配置设备仅能列出、通知及查看自己白名单中的账号，自动登记设备可以访问采集服务中的全部账号。另一设备的事件不可读取。

`POST /v1/enrollments` 用于内网工作站首次自动登记（需在配置中启用，见"设备自动登记"）：

```json
{"machine_id": "stable-machine-identifier", "label": "可选设备名称"}
```

成功返回 `201`：

```json
{"endpoint":"https://sync.example.internal:18768","device_id":"publish-device-uuid","credential":"仅在本次响应返回的凭据","accounts":null}
```

错误码：`enrollment_disabled`（未启用）、`enrollment_forbidden`（来源网络不在白名单）、`enrollment_throttled`（限流）、`enrollment_limit`（达到设备上限）、`invalid_enrollment`（`machine_id` 或 `label` 格式无效）。

`GET /v1/accounts` 返回采集服务实际存在且在设备白名单内的账号，包括暂停状态：

```json
{"accounts":[{"id":"publish-account-uuid","sec_uid":"platform-sec-uid","handle":"account-handle","nickname":"账号昵称","enabled":true}]}
```

`POST /v1/publication-events` 接收以下字段。每次点击开始发布产生一个 `batch_id`；客户端可为每条已成功提交的作品发送一个不同 `event_id`，并使用 `accepted_count: 1`。同一批次的事件独立追踪，不把失败条目算入成功事件。

```json
{
  "schema_version": 1,
  "event_id": "device-run-item-event",
  "device_id": "configured-device-id",
  "batch_id": "one-user-publication-run",
  "account_sec_uid": "platform-sec-uid",
  "submitted_at": "2026-11-11T10:00:00+08:00",
  "expected_publish_at": null,
  "publication_ids": [],
  "accepted_count": 1,
  "source": "platform"
}
```

`source` 为 `platform` 或 `manual`，保留通知来源。`publication_ids` 是平台18至20位投稿ID字符串，不能用JavaScript数值传递。未取得ID时传空数组。每事件最多100条成功投稿，ID数量不能超过成功数量；只有全部ID可逐条核对时才可能得到精确 `synced`。部分ID仍可接受，但不会把未标识的作品算成精确匹配。

`expected_publish_at` 为带时区的实际预约时间，未知时省略或传null。时间字段支持带时区的ISO格式。未来预约先保存为 `waiting_publication`，到期后才入队，不借已有排队任务提前采集。账号暂停时仍保存通知，状态为 `needs_attention`；恢复监控后尚未入队的通知可继续调度。

成功返回202：

```json
{"event_id":"device-run-item-event","status":"accepted","job_ids":["existing-publish-job-id"]}
```

此接受回执持久化。相同ID和规范化后的同一事件重发，永远返回原接受回执；包括预约事件最初的空 `job_ids`。同ID改内容返回409。JSON字段次序、同一时间的等价时区写法和ID列表次序不影响事件比较。查询接口返回当前任务列表。

`GET /v1/publication-events/{event_id}` 返回：

```json
{"event_id":"device-run-item-event","status":"queued","job_ids":["existing-publish-job-id"],"message":"已加入对应账号的增量采集队列","updated_at":"2026-11-11T02:00:00.000Z","evidence_revision":0,"publication_ids":[]}
```

可选字段为 `added`、`added_scope` 和 `checked_at`。`added_scope: expected_ids` 表示本事件预期ID相对接受时的新入库数量；`account_scan` 表示关联账号扫描新增量，可能包括同账号其它投稿。

### 回执链接补充核对

已保存回执后来补充或修正作品链接时，使用 `POST /v1/publication-events/{event_id}/evidence` 提交当前回执修订对应的完整核对目标。设备认证、事件归属和账号授权沿用事件查询规则。成功返回200。

```json
{
  "schema_version": 1,
  "receipt_revision": 17,
  "publication_ids": ["7700000000000000001"]
}
```

`receipt_revision` 为1至9007199254740991的整数。ID格式和数量上限沿用原投稿事件的 `accepted_count`。空数组表示撤回此前补充的核对目标，查询回到账号级检查。客户端优先使用平台明确返回的作品ID，其余链接须解析为完整抖音作品ID。

补证按事件与回执修订号逐项持久化，最大修订号提供当前核对目标。同版本同一规范ID列表可幂等重放，同版本不同ID列表返回409 `evidence_conflict`。较旧版本仍可进入审计记录，响应提供当前最大版本。原投稿的接受回执继续由投稿事件表提供，补证使用独立审计表。

```json
{
  "event_id": "device-run-item-event",
  "accepted_receipt_revision": 17,
  "evidence_revision": 17,
  "publication_ids": ["7700000000000000001"],
  "status": "synced",
  "job_ids": ["existing-publish-job-id"],
  "message": "本轮提供的投稿ID已按作者核对并完成通知同步",
  "updated_at": "2026-11-11T02:10:00.000Z"
}
```

`accepted_receipt_revision` 确认本次请求修订已经保存，`evidence_revision` 与 `publication_ids` 表示服务端当前生效证据。GET查询也提供当前证据版本。首次补证前版本为0，目标来自原投稿通知。

新最高版本改变ID列表时，会重新核对作者、入库与通知同步，必要时安排有界增量检查。相同ID的新版本沿用当前预算。进行中的采集任务继续处理原账号，未来预约仍按原预约时刻调度。后补ID采用 `account_scan` 的新增量口径，避免缺少接受时基线时产生错误的逐条新增归因。

客户端可仅持久化成功确认的 `evidence_ack_revision`。回执当前修订更高时发送该修订的当前完整ID列表，支持链接A到B再清空或改回A。响应丢失后继续按修订重试，应用状态时核对当前回执修订与响应证据版本，避免旧响应覆盖新修改。

| 状态 | 含义 |
| --- | --- |
| accepted | 事件持久化，等待调度 |
| waiting_publication | 已保存未来预约时间，到期前不入队 |
| queued | 使用原有采集队列等待执行或重试 |
| running | 原有采集worker正在处理 |
| pending_visibility | 扫描未见预期内容，等待有界重查 |
| synced | 全部预期ID的作者、入库、无dirty待同步、通知同步行映射和同步基线均已核对，且没有对应未处理冲突 |
| checked | 增量采集和通知同步完成，但没有逐条匹配本轮全部作品 |
| needs_attention | 账号暂停/移除、等待登录、任务失败/部分完成、冲突，或完整预期ID在预算内仍未核对齐 |

无ID时，首次0新增不会算完成。默认在60秒、180秒、600秒后有界重查，最多4次扫描，24小时可见性窗口。成功扫描出现新增可返回 `checked`，消息仍明确未逐条匹配；重查预算用完后仍为0也返回 `checked` 并提示暂未识别本轮作品，必要时人工核对。有完整ID的事件只有逐条核对齐才返回 `synced`，预算用完仍缺ID则 `needs_attention`。

现有日常任务可与事件共用同一增量任务。若账号已有排队/重试/等待登录的增量任务则复用；若已有运行中任务，沿用既有入队规则安排后续任务。此服务不会取消、提前或改写日常采集计划。单次扫描完成与投稿在平台公开是不同状态，预约时间本身不能证明作品已公开。

错误码包括401认证失败、403设备/账号/Host/Origin越界、404事件不存在、409同ID内容冲突、422字段或账号配置错误。请求体限制64KB。日志只允许固定错误码和状态码，不记录请求头、正文或原始异常内容。

## 音频附件恢复

集中采集端启用音频归档后，具有音乐ID的非静音作品需要确认当前音乐附件。缺少音频时保留待同步状态，原任务按既有退避规则最多尝试四次，达到上限进入需处理。文字及图片已完成的部分可复用。人工G列覆盖决定通过同步快照记录，选择平台来源时重新确认附件。

当前客户端沿用queued、running及needs_attention等现有状态表达恢复进度。任务成功与complete、dirty共同参与桥接完成判定。11月16日本机及远端各45项回归通过，正式单稿复核及原正式图文归档结果见本项目音频补偿验证目录。

## 本地验证

```powershell
node --test --test-isolation=none tests/publish_bridge.test.cjs tests/publish_bridge_enrollment.test.cjs
```

测试使用内存SQLite和项目临时目录，显式虚拟凭据与自造账号，不访问远端、不跑采集、不读取认证。实际部署及设备接入仍需使用者在验收时完成。

如需执行与既有 `openStore` 的源码兼容测试，另设 `BRIDGE_TEST_WATCH_PROJECT_DIR` 指向采集项目源码目录。该测试只加载 `lib/store.cjs`，数据库仍创建于本项目 `output/tests` 的独立临时目录，并在结束时清理；不会打开源码目录的业务库。未设置该测试变量时仅跳过这一项兼容测试。
