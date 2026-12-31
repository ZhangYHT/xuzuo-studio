# 项目架构整理与风险审查

日期：2026-12-29  
范围：当前工作区源码（0.7.14 变更后）  
基线：0.7.10 体检报告、0.7.11–0.7.14 实现与验证

## 1. 结论摘要

项目的主边界是清楚的：桌面端只经本机 HTTP 访问工作区；`workbench/` 不反向依赖 `server.py`、`launcher.py`、`packaging/` 或 `desktop_avalonia/`；SQLite 事务、媒体暂存、浏览器执行分别由 `Store`、`Media`、`BrowserManager`/发布器负责。

本次整理没有为了“看起来整齐”而一次性搬迁大文件，而是先做低回归风险的边界收口：

- 上传文件的本地 CDP 注入从发布器抽到 `workbench/browser_upload.py`。
- 导入进度从服务进程状态抽到 `workbench/import_progress.py`。
- 作品库目录的节点、选择、筛选、计数和轮询快照缓存集中在 `LibraryFoldersViewModel.cs`。
- 目录栏本身改为跟随主题表面，不再使用独立的白色底板。
- 目录在后台刷新且服务器数据未变时复用同一批节点，修复滚动/刷新时选中状态闪烁、消失。
- 增加 `tests/test_architecture_boundaries.py`，用自动化检查防止领域层反向依赖外层或重新引入不安全的 shell/TLS 行为。

还没有把 `store.py`、`media.py`、`douyin.py`、`server.py` 一次性拆成多个包，原因是这四个模块承担了目前最多的一致性约束和回归成本，应先补契约、分页和可观测性，再按职责迁移；相关隐患列在下面。

## 2. 当前架构

```text
desktop_avalonia/       Avalonia 12 / .NET 10 原生界面
  ShellViewModel       页面状态、导航、轮询、跨页协调
  LibraryFoldersView   目录树 UI；LibraryFoldersViewModel 负责快照、选择、筛选、计数
  WorkspaceClient      唯一 HTTP 客户端
        │  本机 loopback + X-Workspace-Token
        ▼
server.py              ThreadingHTTPServer，认证、上传解析、路由
        │
        ▼
workbench/             领域与基础设施
  store.py / organization.py / publication_queue.py / batches.py / publication.py
  media.py / thumbnails.py / import_progress.py
  browser.py / browser_driver.py / browser_upload.py / douyin.py / douyin_identity.py
  execution.py / execution_monitor.py / evidence_worker.py / publication_checkpoints.py
  integration.py / evidence_queue.py / account_login.py / purge.py / retention.py
  workspace.py / runtime.py / credentials.py / process_owner.py
        │
        ├─ SQLite（WAL，单写者，代际目录）
        ├─ media / staging / backups
        ├─ profiles（Chrome 每账号 profile）
        └─ logs（launcher/worker）
launcher.py            单实例租约、工作区升级、服务与桌面生命周期、token 下发
publish_bridge/        可选 Node.js 采集桥
packaging/             PyInstaller、Inno Setup、冻结源码一致性与发行 smoke
```

### 数据所有权

- `Store`：账号、作品、计划、回执、目录、设置、幂等请求、执行尝试、检查点的持久化与一致性。
- `Media`：媒体文件、暂存预览、缩略图、导入提交的原子提升。
- `BrowserManager` / `DouyinPublisher`：账号专用 Chrome、登录目录、页面交互和提交意图。
- `ExecutionWorker` / `EvidenceWorker`：后台执行与回执证据采集，只能经持久化状态改变业务结果。
- `server.py`：只负责传输边界，不拥有领域事实；`launcher.py` 负责进程边界。

## 3. 本次已处理的隐患

| 项 | 处理 |
|---|---|
| 目录选中反复丢失 | 根因是目录页每 8 秒刷新时 `LoadWorks` 每次重建节点；0.7.14 增加目录快照/修订号比较，相同快照只更新计数，不替换节点，选择框选中和 TreeView 选择得以保留。 |
| 目录样式游离 | 目录列表与筛选框改用主题 `SurfaceContainer`，不再使用白色 `SurfaceLowest` 底板。 |
| 目录计数失真 | 父目录计数含子目录；根目录用目录快照总数；修复从根目录勾选时虚拟目录进入多选范围的问题。 |
| 50 MB 大视频发布失败 | Playwright/Patchright 的 `set_input_files` 共享 50 MB 远端传输限制；改由本机 Chrome CDP `DOM.setFileInputFiles` 设置本机路径，并保留回退。 |
| 旧 multipart 并发内存放大 | 限制同时进行的 multipart 上传为 2 个；仍是过渡措施，未完成流式化。 |
| 发布失败日志缺上下文 | 发布失败记录操作、异常类型、耗时、重试、是否超时和页面是否关闭，不记录用户文案和文件路径。 |
| 边界漂移 | 新增架构边界测试，禁止 workbench 导入外层入口、直接导入浏览器驱动包、shell=True 或关闭 TLS 校验。 |

## 4. 仍存在的潜在隐患（按优先级）

### 高

1. **旧 multipart 仍把请求体读入内存并复制解析。** `server.py` 的 `read_body/uploads` 仍整包 `rfile.read` 后再 `parsebytes`；当前只把并发压到 2，单个请求上限 250 MB，两个并发大请求加上解析副本的内存峰值仍可能超过 1 GB。桌面端已不走此接口，建议下一阶段直接退役旧 multipart 导入，或写流式解析，并在关闭前返回明确迁移提示。
2. **本机信任边界仍依赖同一用户环境。** token 已经不再经 HTTP 下发，但运行期仍存在环境变量和 `.runtime/workspace-token` 中；同一 Windows 用户的其他进程可以读取该文件或环境变量。若要求防御同用户恶意进程，应改用受 ACL 保护的命名管道、DPAPI 绑定或等价机制。`/api/health` 仍无需 token，会暴露版本、实例 ID 和驱动名。
3. **Chrome DevTools 本机端点没有工作区级认证。** 发布时专用 Chrome 以 `--remote-debugging-port=0` 监听 loopback，任何本机进程在端口存活期间都可能尝试连接；账号 profile 含登录会话。需要确认是否额外限制 IP/防火墙/进程、缩短暴露窗口，或在架构上把 CDP 控制面纳入受保护通道。
4. **列表接口没有真正分页。** `/api/state`、作品/账号/回执的 GET 路径仍把整个资源集合加载到内存并返回，桌面端也整表加载；工作区每 8 秒轮询还会重复读取。目录树缓存只消除了目录面板的重建，不解决大作品库的 SQL、JSON 和内存成本。建议为作品/账号/回执提供游标与服务端搜索，桌面端改成按需页和增量合并；先落地作品库，再复用。
5. **自动备份只覆盖 SQLite，未覆盖素材，也没有恢复入口。** `backups/workbench-YYYYMMDD.sqlite3` 在同一个数据目录；磁盘损坏、误删 media 或同盘故障会同时丢失业务库和素材。至少要在界面提供导出/导入校验和工作区级恢复演练，并考虑将数据库与关键素材清单备份到独立磁盘。
6. **平台页面适配仍是硬编码选择器，且无失败页面诊断快照。** `douyin.py` 大量依赖 `long-card`、`phone-screen-`、`semi-*` 等页面实现；平台改版时只能通用性地暂停，用户难以判断是登录、风控、限流、页面改版还是包体限制。CDP 大文件上传也假设上传控件位于主 frame。建议建立版本化 selector 适配表、失败时保存脱敏 DOM 结构摘要并把“页面改版”和“账号风险”分成不同恢复动作。

### 中

7. **`Media.lock` 是全局粗锁。** 导入预览/提交、媒体清理和缩略图等媒体操作共享一把锁；大视频提交期间其他素材操作会串行等待。0.7.11 的硬链接减少了二次复制，但锁粒度未改变；且硬链接复用后暂存文件和 media 共享 inode，提交时没有重新校验 SHA-256，若暂存文件在预览后被本机其他进程改写，media 内容会跟着变。建议按 preview 粒度加锁，并在硬链接提交前重新核对大小/哈希或改为不可写副本。
8. **历史留存策略仍有缺口。** `requests`、`batch_previews` 等已有 30 天清理，但 `changes`、`publication_batches` 等审计数据仍无上限；`requests` 到期删除也会让极晚到达的旧重试不再命中幂等记录。应按资源定义幂等窗口、保留期和审计归档，并对活动计划/回滚安全检查设置边界。
9. **大量宽泛异常捕获与跨层调用。** `workbench` 中仍有约 60 处 `except Exception`，容易吞掉真实故障或把错误都折叠成暂停；本次新增了有界的发布失败日志，但没有贯穿请求 ID、任务 ID、阶段的结构化日志链路。建议定义少量明确异常类型，关键边界记录关联 ID 和阶段，UI 只读安全摘要。
10. **大文件与磁盘压力保护不足。** 本地导入前没有可用磁盘空间/配额预估；失败回滚、暂存清理、硬链接回退和 Windows 文件锁/杀毒软件占用仍可能造成残留。建议导入前预留空间、启动时扫描孤立暂存、定期输出磁盘释放量，并为磁盘满、权限拒绝、网络盘中断加回归。
11. **调度/时钟边界没有专项防护。** 平台预约、本机分钟窗口、watchdog、系统休眠/时钟跳变之间缺少显式可注入时钟的完整回归覆盖；当前业务时区主要按 Asia/Shanghai 假设。建议覆盖 DST/跨日/时钟回拨/休眠恢复，并把“错过窗口”保持为显式状态而不是隐式过期。
12. **安装包未签名，更新信任链依赖下载校验。** 安装包仍可能触发 SmartScreen；只有 manifest 和 SHA-256 校验时，发布源和哈希清单本身的信任仍是关键。建议签名安装包并验证签名链，更新检查同时显示来源和校验结果。

### 低与工程治理

13. **核心文件过大。** 当前 `store.py` 约 188 KB、`media.py` 约 84 KB、`douyin.py` 约 83 KB、`server.py` 约 58 KB；列表/状态、媒体管线、发布适配和 HTTP 传输混在同一文件中。建议按“状态 repository → 媒体管线 → 平台适配 → HTTP 适配”顺序拆分，保持每步有契约测试。
14. **自动化测试时间与稳定成本高。** 全量 Python 约 1207 项、13–26 分钟；浏览器夹具依赖本机 Chrome/网络，曾出现临时目录占用错误；打包脚本常以 `-SkipTests` 启动，真实安装生命周期门禁不是每次必跑。建议将慢测试分组、夹具使用独立端口/profile 并等待进程退出，CI 串行执行浏览器组。
15. **双驱动和部署体积。** 安装包同时携带 Patchright 与 Playwright（约 40 MB），默认优先 Patchright；缺少 Patchright 时会回退 Playwright。应明确安装版是否允许回退，并在启动日志/运行设置显示实际驱动版本，避免“以为在用 Patchright”。
16. **响应式状态层仍有隐式共享。** `ShellViewModel` 的全局 `LoadAsync` 与定时器会驱动多个页面的刷新；目录快照缓存修复了目录闪烁，但其他页面的刷新仍可能覆盖焦点、选择或滚动位置。建议每个页面拥有独立刷新令牌和可合并快照，跨页只共享明确的数据版本。

## 5. 建议架构整理路线

1. **当前版本已做：** 边界守卫、上传 CDP 适配、导入进度、目录快照缓存与主题修正、发布失败日志。
2. **下一步（优先）：** 作品列表服务端游标分页/搜索；旧 multipart 退役或流式解析；数据库+素材备份导出与恢复演练；本机 token 和 CDP 控制面进一步收口。
3. **随后：** 媒体锁细化与硬链接校验；平台 selector 适配层与失败 DOM 摘要；历史数据保留策略统一；浏览器测试夹具去抖动。
4. **最后做结构搬迁：** 把 `store/media/douyin/server` 按职责拆包；在此之前先用架构边界测试和新增契约测试锁住行为，避免大搬家引入不可见回归。

## 6. 当前验证基线

- Python 全量回归：0.7.14 为 1211 项通过、11 项跳过（含新增目录刷新与架构边界用例）。
- Avalonia 离屏 smoke、目录计数/搜索/滚动/刷新/多选检查、布局检查通过。
- 原生冻结包 smoke、嵌入源码一致性核对通过。
- 目录刷新测试覆盖：同快照重复加载不替换节点、滚动后选中仍存在、重新排序重载仍按既有约定替换节点并保留路径。
