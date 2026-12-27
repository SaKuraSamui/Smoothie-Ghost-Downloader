<div align="center">

<img src="docs/images/logo.png" alt="Smoothie Ghost Downloader" width="112" height="112" />

# Smoothie Ghost Downloader

适用于 [Ghost Downloader 3](https://github.com/XiaoYouChR/Ghost-Downloader-3) 的 **60–360 Hz 跨平台自适应垂直同步与丝滑界面引擎** 功能包（`vsync_scroll_pack`）

<p>
<a href="https://github.com/SaKuraSamui/Smoothie-Ghost-Downloader/stargazers"><img src="https://m3-markdown-badges.vercel.app/stars/1/2/SaKuraSamui/Smoothie-Ghost-Downloader" alt="GitHub Stars" height="30" /></a>
<a href="https://github.com/SaKuraSamui/Smoothie-Ghost-Downloader/issues"><img src="https://m3-markdown-badges.vercel.app/issues/1/2/SaKuraSamui/Smoothie-Ghost-Downloader" alt="GitHub Issues" height="30" /></a>
<a href="LICENSE"><img src="https://ziadoua.github.io/m3-Markdown-Badges/badges/LicenceGPLv3/licencegplv32.svg" alt="GPLv3 License" height="30" /></a>
<img src="https://ziadoua.github.io/m3-Markdown-Badges/badges/Python/python2.svg" alt="Python" height="30" />
<img src="https://ziadoua.github.io/m3-Markdown-Badges/badges/Windows/windows2.svg" alt="Windows" height="30" />
</p>

[下载发布版](https://github.com/SaKuraSamui/Smoothie-Ghost-Downloader/releases) | [反馈问题](https://github.com/SaKuraSamui/Smoothie-Ghost-Downloader/issues) | [上游项目](https://github.com/XiaoYouChR/Ghost-Downloader-3)

<br />

<img src="docs/images/smoothie-banner.png" alt="Smoothie Ghost Downloader v2.9.6 滚动与切页流畅度对比" width="100%" />

</div>

> [!NOTE]
> 当前推荐在 **Windows（Windows 10 / 11）** 下使用；**macOS 与 Linux** 仍待进一步深度优化与实机适配（持续适配中）。

## 功能

* **60–360 Hz 跨平台全链路垂直同步**：接管下载任务列表、设置页滚动区、设置左侧分组导航列表以及主界面侧栏页面切换动画，按窗口独立跟踪多显示器刷新率（支持跨屏拖拽实时同步）；Windows 内置双显卡 / VRR / 远程桌面防空转保护，macOS 针对 60/120 Hz ProMotion、低电量模式与外接高刷显示器专项调优，Linux 分别针对 Wayland 合成器同步与 X11 零漂移调度适配。
* **万级任务零卡顿滚动与原生触控板支持**：滚动与拖动滚动条期间不再反复创建销毁任务卡片控件，结合滚动方向预测提前预烘下一视口区域，配合端到端帧预算自适应调度，在 10,000 条真实任务下拖动滚动条帧率由 **6.8 FPS 提升至 160 FPS（23.5×）**；macOS 与 Linux 触控板支持原生 1:1 跟手滚动，传统鼠标滚轮保持高刷丝滑曲线。
* **原生 1:1 零漂移还原**：动态采样实卡布局参数，兼容自定义字体、125% / 150% / 175% / 200% 及 Linux 分数缩放、Fluent / MD3 主题以及 macOS / Linux 透明模糊背景，完整保留所有扩展功能包卡片格式、文件图标、状态提示与 `12×12` 顶角圆角，静止与滚动切换无感衔接。
* **轻量内存与零常驻开销**：仅在视口附近维护轻量动态瓦片环，万级任务滚动峰值内存约 **14.9 MiB**，停止滚动后自动清空释放；页面切换快照动画结束后立即销毁，待机 **0 MiB** 常驻占用与 **0% 空闲 CPU**。
* **单文件零第三方依赖**：仅包含 `manifest.toml` 与单文件 `pack.py`（2,441 行），不修改 Ghost Downloader 3 原版核心代码，卸载或禁用后立即完整恢复原生行为。

## 实测对比

测试环境：Windows 11，160 Hz 显示器（`6.25 ms` 帧预算），`175%` DPI 缩放，`1100×750` 视口，10,000 条真实任务。

| 场景 | 原版 GD3 | Smoothie v2.9.6 | 提升效果 |
| :--- | :--- | :--- | :--- |
| 滚动条快速拖动 | `6.8 FPS`（最高卡顿 `199.1 ms`） | **`160 FPS`**（0 建卡） | **23.5×** |
| P95 帧间隔稳定性 | `161.1 ms` | **`5.99 ms`** | **缩减 26.9×** |
| 综合滚动帧率 | `45.2 FPS` | **`160 FPS`** | **3.5×** |
| 设置页滚动 | `60.0 FPS` | **`160 FPS`** | **2.7×** |
| 侧栏整页切换 | `64.6 FPS` | **`160 FPS`**（单帧直绘 `1.21 ms`） | **2.5×** |
| 侧栏导航列表滚动 | `62.4 FPS`（P50 `15.47 ms`） | **`131.9 FPS`**（P50 `6.40 ms`） | **2.1×** |
| 滚轮连续滑动 | `101.0 FPS`（5 次明显卡顿） | **`160 FPS`**（0 卡顿） | **满刷无卡顿** |

## 下载与安装

**环境要求**：官方 [Ghost Downloader 3](https://github.com/XiaoYouChR/Ghost-Downloader-3) `v4.6.0+`，无需安装任何额外依赖。

### 方式一：下载 Release 压缩包安装（推荐）

1. 前往 [Releases](https://github.com/SaKuraSamui/Smoothie-Ghost-Downloader/releases) 下载最新版 `vsync_scroll_pack-2.9.6.zip`。
2. 解压至 Ghost Downloader 3 的功能包目录：
   * **Windows**：`%LOCALAPPDATA%\GhostDownloader\features\vsync_scroll_pack`
   * **macOS**：`~/Library/Application Support/GhostDownloader/features/vsync_scroll_pack`
   * **Linux**：`~/.local/share/GhostDownloader/features/vsync_scroll_pack`
3. 确保目录内直接包含 `manifest.toml` 与 `pack.py`（避免多余一层嵌套文件夹），重启 Ghost Downloader 3 即可自动生效。

### 方式二：从源码直接安装

```powershell
# Windows (PowerShell)
$dst = "$env:LOCALAPPDATA\GhostDownloader\features\vsync_scroll_pack"
git clone https://github.com/SaKuraSamui/Smoothie-Ghost-Downloader.git $dst
```

> 如需临时关闭或卸载，可在 Ghost Downloader 3 的功能包管理中停用，或直接删除上述 `vsync_scroll_pack` 文件夹后重启。

## 兼容性说明

* **推荐使用 Windows（Windows 10 / 11）**：针对高刷新率显示器深度优化（60–360 Hz 实时同步）；**macOS（含 ProMotion 60/120 Hz、外接高刷显示器与原生触控板）与 Linux（Wayland / X11）** 已完成基础跨平台适配，仍待进一步深度优化与实机验证（持续适配中）。
* 支持 Fluent 原生深浅色主题与第三方 MD3 主题，兼容所有已安装的协议与站点功能包卡片。
* 加载页进度环等动态页面会自动保持原生动画，不影响正常加载反馈。

## 开源协议与致谢

基于 [GNU GPL v3.0](LICENSE) 开源。功能包架构与下载器核心来自上游 [XiaoYouChR/Ghost-Downloader-3](https://github.com/XiaoYouChR/Ghost-Downloader-3)。
