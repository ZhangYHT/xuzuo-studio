# 界面设计系统（Material You × Apple）

> 版本：2026-11-30 重构后 ｜ 适用范围：`desktop_avalonia/` 原生桌面界面 ｜ 样式入口：`desktop_avalonia/Theme/`

## 1. 视觉定位

Material You 的**形状、层级与色彩语义**（胶囊导航、色调表面、状态胶囊、胶囊按钮）承担在 Apple 式**克制的暖中性底、精确排版与紧凑密度**上。网页版工作台已移除，本文件是唯一界面规范。

- 品牌锚点：primary 靛蓝 `#3B53C7`（种子 `#244BC5`），tertiary 珊瑚 `#A93625`（种子 `#ED6950`，用于"需要被看见"的状态）。
- 中性色沿用"纸"家族：浅色 `#FCF9F1`，深色为暖炭黑 `#15130C`。

## 2. 设计令牌

令牌定义在 `desktop_avalonia/Theme/Tokens.axaml` 的 `ThemeDictionaries`（Light/Dark），全部通过 `DynamicResource` 引用，因此切换主题实时生效。

| 角色 | 浅色 | 深色 | 用途 |
|---|---|---|---|
| Surface | `#FCF9F1` | `#15130C` | 窗口背景 |
| SurfaceLow / Container / High / Highest | `#F6F3EB` / `#F1EEE5` / `#EBE8DF` / `#E5E2D9` | `#1D1B16` / `#212019` / `#2C2A23` / `#37352D` | 导轨、卡片、表头、悬停 |
| OnSurface / OnSurfaceVariant / Muted | `#1D1B16` / `#44483D` / `#8A8F80` | `#EBE8DF` / `#C3C9BA` / `#9AA091` | 主/次/弱文字 |
| Primary / OnPrimary | `#3B53C7` / `#FFFFFF` | `#BBBBFF` / `#062979` | 主操作、选中 |
| PrimaryContainer / OnPrimaryContainer | `#DCD8FF` / `#001655` | `#233D9F` / `#DCD8FF` | 导航选中、主操作胶囊 |
| Tertiary / Container | `#A93625` / `#FFC7AF` | `#FFA68C` / `#852316` | 需核对、品牌签名 |
| Success / Warning / Danger (+Container) | 见令牌文件 | 见令牌文件 | 状态胶囊 |
| Outline / OutlineVariant | `#C3C9BA` / `#E4E1D6` | `#4C4A3E` / `#34322A` | 描边、发丝线 |

兼容别名（旧视图过渡用）：`Paper`、`Panel`、`Rail`、`Ink`、`MutedInk`、`Rule`、`Accent`、`Signal`，全部指向新令牌。

### 字体

- 拉丁与数字：**Inter**（`Avalonia.Fonts.Inter` 官方包，`fonts:Inter#Inter`）。
- 中文：**Noto Sans SC**（OFL 1.1），内嵌 400/500/600 三个静态实例，GB2312 子集，每个约 2.1MB，位于 `desktop_avalonia/Assets/Fonts/`。
- 字重只用 400/500/600；标题负字距约 -2%，标签 +1%；数字等宽由表格排版保证。

### 形状 / 层级 / 密度

| 项 | 取值 |
|---|---|
| 圆角 | 输入 12、卡片 16、对话框 20、胶囊 999 |
| 阴影 | 仅浮层：菜单/对话框/Toast；列表用 1px 发丝线分层（不做毛玻璃） |
| 行高 | 紧凑 30 / 默认 36 / 宽松 40（见 §4） |
| 动作 | 主操作实心、次操作描边、辅助文本按钮；每页最多 1 主 + 3–5 次 + "⋯" |

## 3. 组件

| 组件 | 类名 | 说明 |
|---|---|---|
| 卡片 | `Border.card` / `cardLow` / `panel` | 圆角 16，无描边 |
| 状态胶囊 | `Border.chip` + `primary/success/warning/danger/tertiary` | 高度 22–26，全圆角 |
| 数据行 | `Border.dataRow` | 下缘发丝线，行高由密度档控制 |
| 表头 | `Border.dataHeader` | SurfaceHigh 圆角条 |
| 动作条 | `Border.actionBar` | 上缘发丝线，页面底部 |
| 统计磁贴 | `Border.statTile` + `statIcon` / `TextBlock.statValue` | 首页指标卡：图标、可点的去向链接、大号数值 |
| 状态横幅 | `Border.homeBanner` + `success/warning/danger/primary` | 首页需要用户注意的状态，色调对应队列、执行器与采集的真实状态 |
| 快捷磁贴 | `Button.quickTile` + `Border.quickIcon` | 右栏一键动作，悬停显示 SurfaceContainer 底 |
| 状态行 | `Border.statusDot` + `TextBlock.statusValue` | 右栏运行状态：圆点与文字同色，`success/warning/danger` 三种语义 |
| 导航 | `ListBox.nav` | 胶囊选中底（PrimaryContainer），Lucide 图标 + 文本 |
| 按钮 | `Button` + `primary/tonal/text/danger/small/icon/fab` | 高 34，圆角 12 |
| 图标 | `c:Icon` + `Theme/Icons.axaml` | Lucide（ISC），描边 1.9@24，跟随前景色 |

## 4. 主题与密度

- 入口：顶栏"外观"按钮（跟随系统/浅色/深色），以及「运行设置 → 界面」Tab（外观 + 密度）。
- 存储：`HKCU\\Software\\XuzuoStudio` 的 `InterfaceTheme`（0/1/2）与 `InterfaceDensity`（0/1/2）。
- 密度通过窗口类 `density-compact|default|spacious` 生效，影响行高、卡片内距、动作条内距与页面间距。
- 默认档必须在 **1076×536**（1366×768 / 125%）下保持常用项同屏；`CompactWindowChecks` 守着这条约束。

### 工作台驾驶舱

首页是「状态监控 + 调度队列 + 卡片总览」的组合：左列为主区（指标磁贴 → 状态横幅 → 最近接收），右列为 300px 宽的快捷操作、运行状态与工作区说明。

| 区块 | 数据来源（不接假数据） |
|---|---|
| 指标磁贴（处理中 / 今日已接收 / 作品库 / 启用账号） | `GET /api/v4/overview`、`GET /api/v4/publication-queue` 的 counts |
| 状态横幅 | 由队列 counts/error 与 `GET /api/v4/runtime-settings` 的执行器、采集错误派生 |
| 最近接收 | `GET /api/v4/publication-queue?section=completed&limit=5` |
| 运行状态（工作区 / 执行器 / 采集联动 / 客户端） | 连接状态、`runtime-settings`、`/api/health` 版本 |

短窗口（`Window.short-client`）下右栏整体折叠，只保留主列，保证 1076×536 内同屏。

## 5. 可访问性与约束

- 焦点可见：所有可交互控件保留 Fluent 焦点环；图标与文字对照明度均达到正文对比度。
- 危险操作保留二次确认，颜色统一走 `Danger` 令牌。
- 材质：不做 Mica/毛玻璃，Win10 与 Win11 视觉一致。
- 新增界面必须复用令牌与类名，不要直接写十六进制颜色。
## 6. 截图与回归工具

- 页面截图：`python tests/avalonia/run_smoke.py --design <输出目录>`，会渲染 8 个页面 × 明暗两套 + 1076×536 紧凑视口，并把 7 个任务对话框渲染到 `<输出目录>/dialogs/`。
- 视觉实现位于 `tests/avalonia/DesignPreview.cs` 与 `tests/avalonia/DialogPreview.cs`，可继续扩页或扩对话框。
- 结构回归：`tests/avalonia/CompactWindowChecks.cs`（1076×536 同屏）、`WindowsLayoutChecks.cs`（真实 Win32 窗口）、`TaskDialogLayoutChecks.cs`（六个可变尺寸对话框）。
