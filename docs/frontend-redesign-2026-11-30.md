# 界面重做记录（2026-11-30）

## 目标与范围

把原生桌面界面重做为 Material You 与 Apple 的融合风格，只保留 Avalonia 主界面，移除遗留网页工作台。业务规则、投稿链路、HTTP API、数据格式均未改变。

## 视觉与令牌

- 固定品牌色板：暖纸中性底 + 靛蓝主色 + 珊瑚签名色；浅色 `#FCF9F1`，深色暖炭黑 `#15130C`。
- 字体：Inter（拉丁/数字）+ Noto Sans SC 400/500/600（GB2312 子集，内嵌）；字重只用 400/500/600。
- 形状：卡片 16、对话框 20、按钮/输入 12、状态胶囊全圆角；阴影只用于浮层。
- 令牌与组件规范见 [界面设计系统](design-system.md)。

## 交互结构

- 左侧 208px 导航导轨，客户区宽度 < 1120 时自动收成 76px 图标轨。
- 每页「标题 → 工具条 → 内容 → 动作条」；动作条 = 1 主操作 + 常驻次级 + 「⋯」溢出菜单；勾选后出现上下文条。
- 队列页原有 12 个并排按钮收敛为：核对提交结果/继续本条、查看稿件、编辑本条、取消本条、立即补发、移除本条 + ⋯（设置执行方式、查看未通过作品）。
- 状态一律使用胶囊（需处理、待核对、已完成、公开可见、截图待补等），不再用纯文字列。

## 主题与密度

- 外观：跟随系统 / 浅色 / 深色；入口在顶栏「外观」与「运行设置 → 界面」。
- 密度：紧凑 30 / 默认 36 / 宽松 40 行高，同样在「界面」Tab 切换。
- 偏好写入 `HKCU\\Software\\XuzuoStudio` 的 `InterfaceTheme` / `InterfaceDensity`；切换实时生效。

## 移除网页工作台

- 删除 `web/`（页面、脚本、样式、示例 SVG）与 `tests/web_titles.test.cjs`。
- `server.py` 不再把非 API 路径映射到网页目录；未知路径返回 404。`/media/` 素材与 `/api/` 管理接口不变。
- 打包校验改为「发行包不允许出现任何 `_internal/web/` 资源」。

## 验证方式

| 检查 | 命令 | 结果 |
|---|---|---|
| 构建 | `dotnet build desktop_avalonia/Xuzuo.Desktop.csproj` 与 `tests/avalonia/Xuzuo.Desktop.Smoke.csproj` | 0 警告 0 错误 |
| 原生全量 smoke | `python tests/avalonia/run_smoke.py` | 通过 |
| 真实 Win32 布局 | `python tests/avalonia/run_smoke.py --windows-layout` | 8 页控件均在客户区内 |
| 界面截图 | `python tests/avalonia/run_smoke.py --design <目录>` | 8 页 × 明暗 + 7 个对话框 × 明暗 |
| Avalonia 相关 Python 测试 | `pytest tests/test_avalonia_*.py` | 通过 |

截图工具：`tests/avalonia/DesignPreview.cs`（页面）、`tests/avalonia/DialogPreview.cs`（对话框）。

## 已知事项

- 全量 pytest 中，Qt 遗留用例（缺 PySide6）与浏览器用例（缺 playwright）在本机无法运行；相关失败与本次界面改动无关（已在 HEAD 工作树对照确认）。
- 安装包未在本机构建；发行流水线需要 Inno Setup 环境。
