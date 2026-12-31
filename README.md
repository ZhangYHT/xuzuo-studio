<!-- 序作 · Xuzuo Studio -->
<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.png">
    <img src="docs/assets/banner-light.png" alt="序作 Xuzuo Studio：内容有序，发布有据" width="100%">
  </picture>
</div>

<h1 align="center">序作 · Xuzuo Studio</h1>

<p align="center">
  <b>面向抖音图文与视频的多账号投稿工作台</b><br>
  <sub>素材、文案、排期、执行与回执，收进一张桌子。</sub>
</p>

<p align="center">
  <img alt="GitHub Release" src="https://img.shields.io/github/v/release/ZhangYHT/xuzuo-studio?style=flat-square&amp;color=254AC3">
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-272C29?style=flat-square&logo=windows&logoColor=white">
  <img alt=".NET and Avalonia" src="https://img.shields.io/badge/.NET%2010-Avalonia%2012-512BD4?style=flat-square&logo=dotnet&logoColor=white">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="Node" src="https://img.shields.io/badge/Node-24-339933?style=flat-square&logo=nodedotjs&logoColor=white">
  <img alt="文档" src="https://img.shields.io/badge/docs-%E4%B8%AD%E6%96%87-B94E39?style=flat-square">
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> &nbsp;·&nbsp;
  <a href="#功能导览">功能导览</a> &nbsp;·&nbsp;
  <a href="#从素材到回执">工作流</a> &nbsp;·&nbsp;
  <a href="#系统架构">系统架构</a> &nbsp;·&nbsp;
  <a href="#开发与构建">开发</a> &nbsp;·&nbsp;
  <a href="#文档">文档</a> &nbsp;·&nbsp;
  <a href="#常见问题">FAQ</a>
</p>

---

序作是一个运行在 Windows 上的本机投稿工作台。它把 **整理素材 → 编写文案 → 安排账号 → 串行投稿 → 核对回执 → 通知采集** 串成一条可追溯的链路：账号、素材和记录都留在自己的电脑上，每条计划在入队时冻结内容，提交结果不明时先核对、不重发。

界面使用 Avalonia 与 .NET 10 原生运行，本机服务由 Python 承载，工作区是一个 SQLite 数据库加素材目录；投稿适配器通过 Playwright 驱动本机 Google Chrome。

| 适合 | 不适合 |
| :-- | :-- |
| 自己或团队管理的多个普通抖音号 | 批量注册、养号、刷量或群控 |
| 图文为主、兼顾视频，需要预约公开 | 绕过验证码、指纹伪装或平台风控 |
| 希望发布后有回执、截图与采集闭环 | 追求“零封禁”或无人值守的全自动发布 |

## 快速开始

### 环境要求

| 项目 | 要求 |
| :-- | :-- |
| 系统 | Windows 10 1809（17763）及以上 / Windows 11，x64 |
| 浏览器 | 已安装 Google Chrome，用于账号登录与投稿 |
| 运行时 | 安装包自带 .NET 10 与 Python 运行时，无需另装 |
| 采集联动（可选） | Node.js 24，仅桥接服务需要 |

### 安装

1. 从 [GitHub Releases](https://github.com/ZhangYHT/xuzuo-studio/releases) 下载文件名含 `NativeRelease-x64` 的 Windows x64 安装包。
2. 默认安装到 `%LOCALAPPDATA%\Programs\XuzuoStudio`。安装包尚未签名，Windows 可能提示“未知发布者”。
3. 左侧「新手向导」会按账号、素材、投稿、结果四步做原地引导：先把对应界面带到前面，再高亮这一步该点的按钮，完成后自动跟进。

### 第一次发布

1. **登录账号** —— 账号管理 → 添加账号 → 在专用 Chrome 窗口扫码 → 核对头像、昵称与抖音号。
2. **准备作品** —— 作品库 → 导入图片、视频、ZIP 或文件夹 → 编辑正文、话题、音乐与公开日期。
3. **安排账号** —— 勾选作品 → 开始发布 → 逐条勾选目标账号 → 确认；队列会在本机串行执行。
4. **核对结果** —— 平台明确接收后生成回执；在发布记录中补截图、导出 CSV，或前往创作者后台核对。

> [!TIP]
> 没有安装 Chrome 时，账号页和向导会显示安装提示，仍可先整理素材。第一次使用建议先打开「运行设置」检查执行器状态。

工作区数据默认位于 `%LOCALAPPDATA%\XuzuoStudio`，与安装目录分离。覆盖升级与卸载都不会删除业务数据和登录档案。

在「运行设置 → 软件更新」可以手动检查最新正式版。0.6.22 起，发现更新后会直接显示更新日志，也可以将安装包下载到本机 NTFS 文件夹。序作会核对 SHA-256，请在队列空闲时退出软件，再运行保存的安装包。

## 功能导览

| 模块 | 你能做什么 |
| :-- | :-- |
| **账号管理** | 每个抖音号使用独立的 Chrome 登录目录；扫码后核对头像、昵称与抖音号，账号页自动刷新登录状态与上次核验时间。 |
| **作品库** | 导入图片、视频、ZIP 或整个文件夹；预览、拖拽分目录、合并图文、调整图片顺序，默认每份素材生成一条作品。 |
| **作品编辑** | 正文、话题、标题、音乐分类与公开日期一次保存；支持逐行编辑、模板分配和 Excel / CSV 表格映射批量修改。 |
| **发布安排** | 一条作品可勾选多个账号；每组「作品 × 账号」保存入队时的内容快照，不同账号可以保留各自版本。 |
| **发布队列** | 同一台电脑上的任务串行执行；支持暂停、仅继续本条、取消与结果核对，处理中与已完成分栏展示。 |
| **发布记录** | 平台明确接收即生成回执，记录链接、公开时间、审核状态与截图，可按账号、日期、类型或批次筛选导出。 |
| **采集联动** | 成功条目通知外部采集服务，按白名单账号增量入队；通知可查看处理结果并重试。 |
| **回收站** | 作品、文件夹、账号、计划与回执统一回收，可按原层级恢复，彻底删除需要再次确认。 |
| **新手向导** | 四步原地引导：高亮当前该操作的按钮并给出说明，完成一步自动跟进；可随时退出，进度取自工作区实际状态。 |

## 设计原则

1. **一次确认，一份快照。** 作品入队时保存当时的正文、话题、音乐和素材版本；已确认内容只读。要改稿先取消计划，同一条作品发给不同账号时各自保留自己的版本。
2. **结果不明，不猜不重发。** 点击提交前先落盘提交意图；网络中断、页面异常或服务崩溃后，该条进入「待核对」并保持占用，其他稿件继续，确认未提交后才允许取消或重排。
3. **状态分开记，不塞进一个字段。** 计划状态、执行阶段、平台结果、回执进度与截图状态分别保存，界面只负责把它们合成一句可读的提示。
4. **每个破坏性动作都有退路。** 回收站保留原层级，升级前生成工作区快照，队列可暂停与单条继续，旧版本可生成独立回退副本。

## 界面

桌面界面采用 Material You 与 Apple 视觉语汇的融合设计：暖纸中性底、品牌靛蓝主色与珊瑚签名色，导航为胶囊指示器，状态用胶囊而不是纯文字，页面底部以动作条取代整排按钮。支持跟随系统的明暗主题与紧凑／默认／宽松三档密度，设置位于「运行设置 → 界面」。

<p align="center">
  <img src="docs/assets/workbench-light.png" alt="工作台浅色" width="49%">
  <img src="docs/assets/queue-dark.png" alt="发布队列深色" width="49%">
</p>

设计令牌、组件规范、主题与密度机制见 [界面设计系统](docs/design-system.md)；本次改动的范围、验证方式与已知事项见 [界面重做记录](docs/frontend-redesign-2026-11-30.md)；密度与同屏约束见 [同屏编辑与紧凑布局](docs/compact-layout.md)。

## 从素材到回执

```mermaid
flowchart LR
  A["导入素材<br/>图片 · 视频 · ZIP"] --> B["保存作品<br/>文案 · 话题<br/>音乐 · 日期"]
  B --> C["勾选账号<br/>作品 × 账号"]
  C --> D["本机串行<br/>专用 Chrome"]
  D --> E{"平台明确接收？"}
  E -->|是| F["回执归档<br/>链接 · 截图<br/>CSV"]
  E -->|否 / 不明| G["待核对<br/>禁止重发"]
  F --> H["采集联动<br/>增量更新"]
```

- **回执以平台明确接收为完成点**，不等待审核通过或作品公开；审核状态与公开时间继续单独跟踪。
- **截图是独立附件。** 截图失败不影响回执完成，界面显示「回执已完成，截图待补」，可在独立任务中重试。
- **结果不明时保持占用。** 原条禁止重发，先人工核对；其余作品可以继续执行，不会因为一条异常停掉整批。

## 系统架构

```mermaid
flowchart LR
  UI["桌面端<br/>Avalonia"] --> SVC["本机服务<br/>Python · SQLite"]
  SVC --> EXE["执行器<br/>Playwright"]
  EXE --> CHROME["Chrome<br/>账号档案"]
  CHROME --> DOUYIN["抖音<br/>创作平台"]
  SVC -.->|成功事件| BRIDGE["采集桥接<br/>Node 24"]
  BRIDGE --> WATCH["外部采集服务<br/>采集队列"]
```

| 组件 | 技术 | 职责 |
| :-- | :-- | :-- |
| 原生桌面 | Avalonia 12.1 / .NET 10 | 作品库、编辑器、队列与回收站的高频交互；通过本机 HTTP 访问服务 |
| 本机服务 | Python 3.12 / SQLite | 内容版本、计划状态机、执行恢复、回执完整性；只监听 `127.0.0.1` |
| 投稿执行器 | Playwright / 本机 Chrome | 复用账号固定登录目录，同机全局串行，提交前核对页面与身份 |
| 采集桥接 | Node.js 24 | 把成功事件写入外部采集服务数据库，由采集服务采集，不启动第二个 worker |

工作区的账号、素材、回执与浏览器档案均保存在安装目录之外；同一数据目录只运行一份后端，重复启动会唤醒已有窗口。

## 日常操作

<details>
<summary><b>展开：七步操作与导入说明</b></summary>

1. **账号管理**：添加账号，并在该账号自己的 Chrome 窗口扫码。已有账号可选中后点击「登录抖音」，登录后核对头像、昵称和抖音号。账号页打开时会自动更新登录状态和上次核验时间。
2. **作品库**：点击「新建作品」可用一组图片或一个视频创建作品；成批导入用「导入文件 / ZIP」或「导入文件夹」，默认每份素材生成一条作品并按相对路径分类。预览中可把稿件拖到其他目录；按目录合为图文时只使用仍勾选的图片，可调整顺序或撤销移除。
3. **编辑作品**：填写描述、话题和音乐分类。新导入稿件默认把解析后的文件名放进正文，抖音标题框供手填；批量编辑支持逐行、模板和表格映射。音乐默认从「卡点」当前加载的可用列表选曲，也可换分类。预约稿件在抖音编辑页设置公开日期与时刻，所选时刻在执行时不再自动滑动。
4. **安排发布**：在作品库勾选具体稿件，或按目录选择一批，点击发布并明确勾选每条稿件对应的账号。同一稿件与账号已有待处理计划时，可查看原计划；全选列表时会自动跳过这一项。确认后打开本批「发布队列」。
5. **队列控制**：队列支持按状态、账号和目录筛选；「勾选当前目录」只勾选符合当前筛选条件的稿件，翻页或改变筛选会保留已有勾选。需要修改时点「编辑本条」，保存后该条保持暂停，等你手动继续；接领暂停时可用「仅继续本条」恢复选中的一条。
6. **核对回执**：平台确认接收后，记录进入「已完成」，审核状态单独显示。点击「查看未通过作品」会打开对应账号的创作者后台并筛选到「未通过」。发布记录可按作品当前所在目录筛选，详情可查看投稿时的目录；可勾选导出或回收，回收后可查看详情及恢复。
7. **采集联动**：服务地址由部署方在「运行设置 → 采集联动」填写；首次「核对连接」会为这台电脑自动登记设备并领取凭据（管理员也可提供设备凭据手动填写），随后在「账号管理」设置采集绑定；处理结果可在「采集通知」查看并重试。HTTPS 证书会严格校验，内网自签桥请配置 `XUZUO_COLLECTION_CA` 指向 CA 文件。

导入支持 JPEG、PNG、WebP、GIF、静态 AVIF，以及 MP4、MOV、M4V、WebM；自动识别实际格式并保留来源文件名。静态 AVIF 转为原显示尺寸的 PNG，视频可预览首帧。动态 AVIF 请先导出为视频或选择一张静态图片。

回收文件夹会一起移入子目录和作品，可在回收站恢复原层级；单条回收默认一起处理这次因此变空的导入目录。账号窗口打开时，请保存编辑内容并关闭对应 Chrome 窗口后再回收账号。

</details>

## 升级、回退与卸载

覆盖升级前，请在队列空闲时退出旧版。安装器沿用原安装位置与工作区配置；首次启动会检查原生运行时、为数据库和关联素材生成快照，再切换到新库。旧队列会暂停，登录档案继续使用原目录。旧版程序无法打开已升级的工作区。

需要核对升级后的投稿活动时运行 `--rollback-report`；符合条件时用 `--restore-previous-to <全新目录>` 生成独立、已暂停执行的旧版副本。卸载只移除程序与快捷方式，默认保留业务数据和浏览器登录档案。完整命令与验收口径见 [Windows 发行说明](packaging/README.md)。

## 开发与构建

### 环境

- Python 3.12（下文命令假定 `python` 指向它）
- .NET 10 SDK
- Node.js 24（采集桥接与相关测试）
- Google Chrome；Inno Setup 7（仅构建安装包）

### 从源码运行

```powershell
dotnet build desktop_avalonia/Xuzuo.Desktop.csproj

python launcher.py --native-desktop .\desktop_avalonia\bin\Debug\net10.0\Xuzuo.Desktop.exe --no-workers --data-dir output\isolated-workspace --port 0
```

`--no-workers` 暂停后台任务，`--data-dir` 使用隔离工作区，适合开发与验收。只启动本机服务：

```powershell
python launcher.py --headless --no-browser --data-dir output\fictional-workspace --port 0
python launcher.py --headless --stop --data-dir output\fictional-workspace
```

Desktop 窗口首次连接成功后才会启动后台任务；测试和验收请始终使用新造或隔离的工作区，不要指向真实业务工作区。

### 测试

```powershell
python -m unittest discover -s tests -p "test_*.py"
node --test tests/publish_bridge.test.cjs

dotnet build tests/avalonia/Xuzuo.Desktop.Smoke.csproj
python tests/avalonia/run_smoke.py
```

> 部分用例会读写本机工作区，或依赖 Node / Chrome 环境；浏览器相关测试请在隔离数据目录中串行运行，不要与正在投稿的队列并行。

### 打包

```powershell
python -m pip install --only-binary=:all: --index-url https://pypi.org/simple --target output\build-deps -r packaging\requirements-build.txt
.\packaging\build.ps1 -NativeRelease
```

构建脚本不会自动下载依赖；请先准备官方 Inno Setup 的 `ISCC.exe`（可用 `-Iscc` 指定）。依赖版本、清单校验、安装器验收与回退流程见 [Windows 发行说明](packaging/README.md)。

## 目录结构

```text
.
├─ desktop_avalonia/    原生桌面端：Avalonia 12 / .NET 10
├─ workbench/           领域层：素材、作品、队列、执行、回执、采集
├─ server.py            本机 HTTP 服务
├─ launcher.py          启动器：实例、工作区、升级与回退
├─ publish_bridge/     外部采集联动桥接（可选，Node.js 24）
├─ packaging/           PyInstaller / Inno Setup 构建与发行验收
├─ tests/               领域、接口、桌面与桥接回归
└─ docs/                设计、接口与版本记录
```

## 文档

| 文档 | 内容 |
| :-- | :-- |
| [系统设计](docs/system-design.md) | 对象生命周期、状态机、模块边界与执行流程 |
| [管理接口](docs/management-api.md) | 本机 HTTP 契约、数据形态与一致性规则 |
| [Windows 发行](packaging/README.md) | 构建、安装、覆盖升级、回退与发行验收 |
| [外部采集桥接](publish_bridge/README.md) | 可选设备、白名单、TLS、事件协议与运维 |
| [验证计划](docs/validation-plan.md) | 验收场景、证据口径与边界 |
| [界面设计系统](docs/design-system.md) | 设计令牌、组件、主题与密度 |
| [架构与风险审查](docs/architecture-review-2026-12-29.md) | 模块边界、数据所有权、潜在隐患与整理路线 |
| [浏览器测试安全](docs/browser-testing-safety.md) | 本机浏览器自动化必须遵守的账户锁定保护 |
| [发行说明](docs/releases/0.6.22.md) | 0.6.21 / 0.6.22 的更新与安装说明 |

早期文档保留各自的日期和版本；当前桌面实现以 [系统设计](docs/system-design.md) 与本文为准。更多材料：[前期研究](docs/predevelopment-review.md)、[界面设计系统](docs/design-system.md)、[界面重做记录](docs/frontend-redesign-2026-11-30.md)。

## 边界与安全

> [!WARNING]
> 序作面向自己或团队管理的普通抖音账号，不提供验证码绕过、指纹伪装或“零封禁”保证。独立浏览器档案、随机间隔和少量成功测试不能证明账号不会受限。请遵守抖音平台规则，并自行备份工作区数据。

- 投稿默认由 Patchright 驱动（Playwright 的修补版）；如需切回原驱动，设置环境变量 `XUZUO_DRIVER=playwright` 后重启序作，`/api/health` 会显示当前使用的驱动。
- 平台风控信号（验证码、「操作频繁」等）出现时，本条立即停止并暂停该账号其余待发计划，不做自动重试。
- 安装包当前尚未签名，可能触发 SmartScreen 或“未知发布者”提示。
- 每个账号固定在一台电脑上操作，串行控制归属于该电脑的业务空间；不要在多台机器上同时操作同一账号。
- 投稿使用本机 Chrome 与账号自己的登录目录；代码不读取或复制认证资料。

## 常见问题

<details>
<summary><b>工作区数据在哪里？如何备份或迁移？</b></summary>

默认在 `%LOCALAPPDATA%\XuzuoStudio`，可在 `HKCU\Software\XuzuoStudio` 的 `DataDirectory` 指定其他绝对路径。备份时先退出工作台，再复制整个数据目录（数据库、素材、暂存、日志与浏览器档案都在其中）。工作台每天还会在数据目录的 `backups` 下保留最近 14 份 SQLite 数据库快照；素材仍需按上述方式完整备份。迁移安装位置不会移动工作区。
</details>

<details>
<summary><b>为什么“结果不明”时不能直接重发？</b></summary>

因为平台可能已经接收，只是本机没有拿到可核验的信号。直接重发会造成重复投稿。序作会先落盘提交意图，把该条保持为「待核对」并禁止重发；人工核对原页面或创作者后台后，再决定取消、继续或重新安排。
</details>

<details>
<summary><b>支持哪些素材格式？</b></summary>

图片支持 JPEG、PNG、WebP、GIF 与静态 AVIF；视频支持 MP4、MOV、M4V、WebM；也可导入 ZIP 或整个文件夹。自动识别实际格式并保留来源文件名，视频可预览首帧。动态 AVIF 请先导出为视频或选择一张静态图片。
</details>

<details>
<summary><b>支持 macOS 或 Linux 吗？</b></summary>

不支持。序作是 Windows x64 原生工作台，依赖 Windows 的相关运行时、安装器和本机 Chrome 登录目录。
</details>

<details>
<summary><b>采集联动是必需的吗？</b></summary>

不是。它是可选的增值链路：未配置采集服务时，本机投稿、队列和回执仍可正常使用；配置后，平台接收的成功条目会通知外部采集服务增量更新。
</details>

<details>
<summary><b>升级后旧计划为什么暂停了？</b></summary>

升级会为旧库生成快照并暂停执行授权，避免在数据结构切换期间继续提交。确认升级完成后，在原生发布队列里勾选需要继续的计划，手动继续即可。旧版程序无法打开升级后的工作区，需要回退时生成独立副本。
</details>

<details>
<summary><b>账号会被平台限制吗？</b></summary>

不能保证不受限。独立浏览器档案与随机间隔只是隔离和降速，不是平台风控的豁免。少量成功测试不能证明长期安全；请控制发布节奏，并遵守平台规则。
</details>

## 致谢

本仓库当前未声明自有许可证；如需使用、复制、修改或分发代码，请先与项目维护者确认。第三方组件遵循各自许可证，详见 [第三方组件声明](THIRD-PARTY-NOTICES.md)；本仓库不接受外部代码贡献，见 [CONTRIBUTING.md](CONTRIBUTING.md)。

界面采用 Material You 与 Apple 视觉语汇的融合设计：暖纸中性底、品牌靛蓝与珊瑚签名色，明暗两套主题与三档密度（见 [界面设计系统](docs/design-system.md)）。感谢 [Avalonia](https://avaloniaui.net/)、[Playwright](https://playwright.dev/)、[SQLite](https://www.sqlite.org/)、[Node.js](https://nodejs.org/)、[Noto Sans SC](https://fonts.google.com/noto)、[Inter](https://rsms.me/inter/) 与 [Lucide](https://lucide.dev/) 等开源项目。

<div align="center">
  <br>
  <sub><b>内容有序，发布有据。</b></sub><br>
  <sub>Xuzuo Studio · 0.7.14 · Windows x64</sub>
</div>
