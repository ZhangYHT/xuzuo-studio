# 浏览器测试安全约定

本项目在 Windows 上使用本机 Chrome/Edge 完成账号登录与投稿自动化。Chromium 153+ 的全新配置目录可能触发 Windows 交互式登录失败；连续 10 次失败会锁定本地账户 10 分钟（安全事件 4625 / 4740）。

## 强制要求

项目控制的每一次浏览器启动都必须携带以下参数，包括 Playwright JS 的 chromium.launch / chromium.launchPersistentContext、Python 的 launch_persistent_context，以及直接启动 Chrome/Edge 的子进程或计划任务：

    --disable-features=AutofillAiWalletPrivatePasses

- 如果同时存在其他 --disable-features 开关，必须合并为一个逗号分隔的开关，不得静默覆盖。
- 新增浏览器启动入口时，先补齐该参数再运行浏览器测试。
- 同一台机器不要并发运行多个使用全新配置目录的 Chrome/Edge 测试；默认使用静态检查与单元测试。
- 只有在受控启动验证通过、且 4625 事件为 0 的前提下，才可以考虑移除该保护。

上游问题：<https://issues.chromium.org/issues/541310282> ，相关：<https://issues.chromium.org/issues/562403601>
