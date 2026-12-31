# 第三方组件与许可

本产品包含或链接以下第三方组件。它们遵循各自的许可证；本仓库自身的许可状态不改变这些义务。

| 组件 | 用途 | 许可证 | 许可文本 |
| :-- | :-- | :-- | :-- |
| Noto Sans SC（子集，400/500/600） | 中文字体 | SIL Open Font License 1.1 | licenses/OFL-1.1-NotoSansSC.txt |
| Inter | 拉丁字母与数字字体 | SIL Open Font License 1.1 | licenses/OFL-1.1-Inter.txt |
| Lucide 图标（子集） | 界面图标 | ISC License | licenses/ISC-Lucide.txt |
| Avalonia 12 | 桌面界面框架 | MIT License | licenses/Avalonia-MIT.txt |
| .NET 10 运行时 | 桌面运行时 | MIT License | https://github.com/dotnet/runtime/blob/main/LICENSE.TXT |
| Python 3.12 | 本机服务运行时 | PSF License | 安装包内 licenses/python/LICENSE.txt |
| PyInstaller | 打包工具（引导程序随应用分发） | GPL-2.0-or-later（含引导程序例外） | 安装包内 licenses/pyinstaller/COPYING.txt |
| Playwright | 浏览器自动化（默认驱动） | Apache-2.0 | 安装包内 licenses/playwright/LICENSE |
| Patchright（Playwright 的修改版） | 浏览器自动化（首选驱动，修补两处 CDP 协议痕迹） | Apache-2.0 | 安装包内 licenses/patchright/ |
| PyAV 与 FFmpeg 库 | 视频解码 | BSD-3-Clause / LGPL-2.1-or-later | 安装包内 licenses/av/、licenses/third-party/LGPL-2.1.txt |
| Pillow | 图片解码与校验 | MIT-CMU (HPND) | 安装包内 licenses/pillow/LICENSE |
| SQLite | 本机数据存储 | Public Domain | https://www.sqlite.org/copyright.html |
| Inno Setup | 安装器（构建期） | Inno Setup License | https://jrsoftware.org/files/is/license.txt |

发行包中随附上述组件的许可文本：安装目录下 _internal/licenses/。FFmpeg 以 LGPL 动态库形式随 PyAV 分发，DLL 与可执行程序分离存放，符合 LGPL 对库替换的要求。

若你是版权持有人并认为本项目的使用方式需要调整，请通过项目仓库的 Issue 联系项目维护者。
