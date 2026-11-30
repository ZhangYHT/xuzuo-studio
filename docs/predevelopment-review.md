# 开发前调研记录

查阅日期为 2026 年 11 月 3 日，时区为 Asia/Shanghai。当前证据来自公开官方文档和固定版本的开源源码静态阅读。账号实际兼容性、作品效果和长期运行表现等待后续验证。

## 当前判断

social-auto-upload 具备可参考的图文、视频和图文 BGM 操作流程。每账号持久浏览器档案、准确配乐、提交结果核对和用户所需回执仍有适配工作。

用户的录屏和回执样例会决定最终入口、首版范围和交付格式。目前保持官方自行接入、服务商授权、浏览器发布三个候选路径。

## 固定版本与证据范围

- 仓库为 dreammis/social-auto-upload。
- 本次读取的 main 指向 commit `3847fff01f5434a8a32829833163cd6723cabc59`，提交时间为 2026-10-22T18:42:09Z。
- 抖音主文件 blob SHA 为 `f6ac2be74c3cb618b5817caf7f3bee51cccd2a58`。通过 GitHub 连接器按该 commit 读取源码。
- Web 检索缓存与连接器读到的 main 文件行数曾出现差异，下列源码链接均固定到上述 commit。
- 已核查抖音主文件、CLI 入口、声明相关测试和依赖配置。其他平台与仓库整体能力仍按各自证据评估。
- 本次工作为静态核查。源码中的重试路径只能表明重复提交的可能性，实际平台是否生成重复作品仍需要受控验证。

[固定版本](https://github.com/dreammis/social-auto-upload/tree/3847fff01f5434a8a32829833163cd6723cabc59)

## 开源发布模块的适配缺口

| 观察 | 对本项目的影响 | 源码证据 |
| --- | --- | --- |
| 图文和视频启动 Chromium 后，通过 storage_state 文件创建上下文 | 每账号长期浏览器档案、互斥和人工接管需要进一步适配 | [视频入口](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L971)、[图文入口](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L1230) |
| 图文音乐按名称搜索并选第一张结果卡，失败返回 False，调用方继续发布 | 同名版本、最终曲目确认和缺少配乐时的处理需要用户定标准 | [音乐选择](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L561)、[调用点](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L1209) |
| 发布循环以跳转内容管理页判完成，等待超时后继续循环并再次尝试点击 | 需要保存提交阶段、限定重试并核对原作品，防止结果不明确时重复操作 | [视频提交](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L1071)、[图文提交](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L1215) |
| CLI 上传函数返回账号文件路径 | 作品 ID、链接、审核状态及回执数据需要补充取得 | [CLI 视频](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/sau_commands/douyin.py#L115)、[CLI 图文](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/sau_commands/douyin.py#L148) |
| 视频上传在缺省声明时赋值为“内容由AI生成”，CLI 帮助却描述省略参数则不设置 | 必须根据实际素材及用户确认设置声明，评估时覆盖完整上传入口 | [默认赋值](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L1049)、[参数帮助](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/sau_commands/douyin.py#L50) |
| 验证码辅助函数将传入值写入日志 | 复用前需要调整敏感信息处理 | [辅助函数](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L748) |
| 图文校验标题 20 字、图片 35 张、正文 1000 字，公共标题填表截取前 30 字 | 这些是源码实现约束，平台实际限制按入口核实；填写后需要回读和明确提示，避免文案发生未确认变化 | [图文校验](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L1153)、[标题填写](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L381) |

抖音模块内能找到异常调试截图调用，但本次检查的入口中尚未发现用户需要的作品页回执归档流程。后续复用评估应明确其输出证据。[截图调用](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/uploader/douyin_uploader/main.py#L1109)

声明相关测试检查了构造参数和声明辅助方法。完整上传入口中的缺省赋值仍需独立覆盖，现有测试是否通过尚未执行确认。[已有测试](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/tests/test_douyin_declaration.py)

该固定版本仓库许可证为 MIT，后续决定复用范围时一起保留对应许可信息。[许可证](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/LICENSE)

## 与需求相关的上游改动

以下状态核查于北京时间 2026 年 11 月 3 日 19 时左右。代码按 head SHA 固定，合并状态会随上游变化。

### PR 294 的持久档案和单次提交

该 PR 当时开放、尚未合并，GitHub 返回 mergeable=false。head 为 `05407a882122fd9e5c4607f2c6cf7aedc8e6f275`，base 为旧版本 `0012d2c355f88f683cc38dde2a2db209e14091bc`，共改动 14 个文件。

新增 helper 使用持久浏览器目录以及跨平台文件锁，可作为每账号档案与互斥的参考。其档案标识依赖账号会话文件的规范化路径，仍存在会话文件与档案双源同步。目录迁移、首次登录和异常恢复需要另行设计。

提交改为点击一次后等待约 120 秒，遇到验证提示退出；成功判定仍依赖内容管理页，且验证提示会使浏览器上下文结束。作品标识取得、审核状态、回执和保留现场的人工接管继续待补。BGM 仍沿用主线首结果选择及失败继续行为。

它修改的 CLI 结构基于旧主线，当前平台命令已拆分，未来采用时需要按功能移植。作者说明仅做了离线浏览器与回归测试，真实发布兼容性仍待验证。

[PR 294](https://github.com/dreammis/social-auto-upload/pull/294)、[档案 helper](https://github.com/Billy775326/social-auto-upload/blob/05407a882122fd9e5c4607f2c6cf7aedc8e6f275/utils/account_browser.py)、[固定 head 抖音模块](https://github.com/Billy775326/social-auto-upload/blob/05407a882122fd9e5c4607f2c6cf7aedc8e6f275/uploader/douyin_uploader/main.py)

### PR 304 的页面兼容和资源清理

该 PR 当时开放、尚未合并，head 为 `78777c345c73d5862945adfad5540cad74f11fb4`，base 为本次核查的主线版本。北京时间 2026 年 11 月 3 日 16 时 23 分更新，共改动 3 个文件。

补丁放宽标题 placeholder 定位，缩小浮层清理选择器，并为视频上传主体添加异常资源清理。作者报告的问题是当前页面标题变化、正文容器可能被宽泛选择器误删及异常浏览器残留。这些页面现象仍需真实流程核实。

新增验证主要为 mock 测试，作者报告结果与本轮实际执行结果分开记录。提交结果核验、BGM 和回执缺口继续存在；前置初始化失败以及图文链路也需要分别检查。

[PR 304](https://github.com/dreammis/social-auto-upload/pull/304)、[固定 head 抖音模块](https://github.com/HongChenGG/social-auto-upload/blob/78777c345c73d5862945adfad5540cad74f11fb4/uploader/douyin_uploader/main.py)

两个 PR 分别提供可参考的实现片段，彼此基线和验证范围不同。目前将它们用于估算适配工作和设计验证场景。

## 官方入口的核查

### 账号类型与开发者主体

官方入驻 FAQ 将网站和移动应用列在企业身份下，个人身份列出的应用类型有所限制。因此，普通抖音账号、账号蓝 V、应用开发者主体和具体发布权限要分别核对。

后端视频及图文接口的公开文档仍可读，列出 video.create.bind、能力申请和用户授权。公开页面可读只能证明该文档存在，账号和应用实际可用性需要后续确认。[开发者入驻 FAQ](https://developer.open-douyin.com/docs/resource/zh-CN/developer/join/issues)、[视频接口](https://developer.open-douyin.com/docs/resource/zh-CN/dop/develop/openapi/video-management/douyin/create-video/video-create)、[图文接口](https://developer.open-douyin.com/docs/resource/zh-CN/dop/develop/openapi/video-management/douyin/create-image-text/create-image-text)

### 发布和分享能力的区别

SDK/H5 投稿会把内容送入抖音编辑或发布页面，由用户操作发布。专门规范对这些能力列出主体、应用状态和场景要求。后端代发在另一份使用规范中限定为企业内部或签约账号内容管理，要求用户操作实时或预设发布，并展示当前素材、文案和目标账号。

生活服务方案页的部分准入描述与专门规范存在差异，各页面缺少足以确定适用先后关系的明确版本信息。SDK/H5 的资本及注册年限要求应按其对应能力理解，后端代发按自身规范和控制台结果核实。[发布能力使用规范](https://developer.open-douyin.com/docs/resource/zh-CN/dop/operation-standard/platform-capabilities/useclue)、[移动/网站应用能力申请及使用规范](https://developer.open-douyin.com/docs/resource/zh-CN/dop/operation-standard/platform-capabilities/usage-spec/)、[生活服务方案](https://developer.open-douyin.com/docs/resource/zh-CN/mini-app/open-capacity/solutions/Life-Service-Solutions/marketing)

### 图文与音乐

官方图文接口包含音乐及音量参数，use_image_direct 标注单独开放。音乐获取方式、原图图文的最终呈现和账号实际可用能力继续列为待验证项。接口文档、浏览器实现和插件文档中的图片张数限制不同，后续按实际发布入口验证。[图文接口](https://developer.open-douyin.com/docs/resource/zh-CN/dop/develop/openapi/video-management/douyin/create-image-text/create-image-text)

## AiToEarn 候选的证据

当前文档明确包含复用浏览器登录状态的抖音插件发布路径。公开通用参数中未列出专门 BGM 参数，作品 ID、链接和发布时间在返回结构中为可选项，需要实际验证其取得条件。

发布流程文档同时保留授权与短链说明，短链路径可能要求用户在手机完成确认。具体账号走哪条路径、能否取得配乐和回执所需信息，应按对应路径验证。[插件发布](https://docs.aitoearn.ai/zh/use/plugin-publish)、[发布流程](https://docs.aitoearn.ai/zh/use/publish-flow)

## 随机化和浏览器档案的验证范围

专用 userDataDir 能保留浏览器状态，同一目录同时只能由一个实例使用。每账号档案的验收目标可明确为登录连续、身份正确、占用互斥和人工接管顺畅。[Playwright 档案文档](https://playwright.dev/docs/api/class-browsertype#browser-type-launch-persistent-context)、[Chrome 远程调试说明](https://developer.chrome.com/blog/remote-debugging-port)

随机策略的计划时间、间隔、候选选择和重试上限可以通过运行记录验收。平台风控事件可记录出现时间、页面提示和当时操作；目前资料不足以量化随机化对长期封禁概率的影响。抖音协议仍限制自动化接入。[抖音用户服务协议](https://www.douyin.com/draft/douyin_agreement/douyin_agreement_user.html?id=6773906068725565448)

## 本机环境观察

本次仅检查了可执行文件位置及版本。

- PATH 默认 Python 为 3.14.5。
- Codex 已有的独立运行时 Python 为 3.12.14。
- 该版本 social-auto-upload 声明 Python 范围为 3.10 至 3.12，因此将来评估时需要明确解释器。
- 在本次检查的 PATH 和 Codex 运行时依赖目录内未找到 ffmpeg 或 ffprobe。收到录屏后再按实际文件选择可用的查看或抽帧能力。
- 仓库依赖配置固定 patchright 1.58.2。浏览器兼容性和环境副作用仍待后续评估。

[依赖配置](https://github.com/dreammis/social-auto-upload/blob/3847fff01f5434a8a32829833163cd6723cabc59/pyproject.toml)

## 继续推进的顺序

1. 收到典型图文录屏和回执样例后，按 validation-plan.md 还原真实流程及耗时。
2. 确认实际发布入口、素材结构、配乐和交付完成条件。
3. 将上述源码缺口与现有上游改动逐项比较，选择需要复用和调整的最小范围。
4. 形成用户可审阅的首版范围及验证结果，再进入实际实现。
