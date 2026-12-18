# capcut-mcp 🎬

![CI](https://github.com/xhj-cloud/capcut-mcp/actions/workflows/ci.yml/badge.svg)

本地视频 **AI 分析 + 智能高光剪辑** 的 MCP 服务器：AI agent 逐帧"看懂"视频、挑出精彩片段，**直接生成剪映 Pro / Final Cut Pro 工程文件**——不渲染最终视频，成片永远由你在 NLE 里定稿。

> **English summary** — `capcut-mcp` is a local-first MCP server that turns an AI agent into a video editor:
>
> 1. **`video_analyze`** — extracts frames and sends them (concurrently, with checkpoint-resume) to a local VLM (LM Studio, any OpenAI-compatible endpoint) for detailed scene descriptions. Your video never leaves the machine. No VLM at all? **`video_show_frames`** returns frames as images so a multimodal agent can watch and summarize by itself.
> 2. **`video_suggest_highlights`** — the agent picks highlight segments (time ranges + titles) from those descriptions.
> 3. **`capcut_generate_draft` / `fcp_generate_project`** — writes the selection **as an NLE project file**: a JianYing Pro (CapCut Pro) draft, or FCPXML pushed straight into a running Final Cut Pro. No final render, ever.
>
> Notable points:
> - First public read/write of the **encrypted JianYing Pro** draft format on both platforms — no key extraction: the app's own `libvideoeditor.dylib` (macOS, via `dlopen`) / `videoeditor.dll` (Windows, via ctypes) does the AES-GCM work (see [below](#剪映草稿加密macos--windows实测-app-1080-2026-11)).
> - Dual-NLE output with a **normalized timeline structure** (JianYing ↔ FCP results are interchangeable).
> - 17 MCP tools, 66 tests (macOS + Linux + Windows CI), zero cloud dependencies (pure-ffmpeg tools — incl. `video_show_frames` — work with LM Studio off).
> - Frame analysis runs **concurrently** (configurable) and **resumes from checkpoint** after an interruption.
>
> Quick start (macOS): install deps → load a vision model in LM Studio → point your MCP client at `server.py` (config in [启动与接入](#启动与接入)).

两种用法，共用同一套服务层：

| 形态 | 入口 | 适合 |
|---|---|---|
| Web 应用 | FastAPI + 前端页面（端口 5000） | 人在浏览器里点点点 |
| **MCP 服务器** | `python server.py`（stdio） | 让 AI agent（DSH / Claude Code / Cursor…）直接剪辑视频 |

## 工作原理

```
  视频文件                本地 LM Studio（VLM）              NLE 工程
┌────────────┐   抽帧(ffmpeg)   ┌──────────────┐   选片提示   ┌──────────────────┐
│ VID0001.   │ ───────────────> │ 逐帧画面描述  │ ───────────> │ 剪映 Pro 草稿     │
│ mp4        │   每 1s 一帧     │ + 综合报告    │   AI 推荐    │ （5 处重新加密）  │
└────────────┘                  └──────────────┘  时间段+标题  └──────────────────┘
      │                                     │                        或
      │  video_cut (ffmpeg 导出片段)         │  缓存到 .json/.md        ┌──────────────────┐
      └────────────────────────────────────>│  <──────────────────────>│ Final Cut Pro    │
                                            └──────────────┘  FCPXML 推送 │ （.fcpbundle）  │
                                                                           └──────────────────┘
```

- 全部在本机运行，视频不上传任何云服务
- 分析结果按文件缓存，重复分析零成本（`force=true` 重跑）
- AI 剪辑**只产工程文件**：不渲染、不导出最终视频

## 依赖

- Python 3.10+（venv）
- ffmpeg / ffprobe 在 PATH 中（`brew install ffmpeg`）
- LM Studio（或任何 OpenAI 兼容端点），加载一个**视觉多模态模型**（如 LLaVA、Qwen2-VL）
  - AI 分析/选片功能依赖它；probe/import/cut/NLE 工程生成等纯 ffmpeg 功能不依赖
- 剪映（`capcut_*` 工具需要）：macOS 剪映 Pro（首次使用自动编译加解密 shim，需 clang++）/
  Windows 剪映专业版（ctypes 直调其 `videoeditor.dll`，纯标准库，无编译步骤；
  自动探测 `C:\Program Files\JianyingPro\*` 与新版按用户安装位置
  `%LOCALAPPDATA%\JianyingPro\Apps\*`，多版本取版本号最大；
  也可用 `JY_INSTALL_DIR` 指安装目录、`JY_DLL` 直指 DLL）
- Final Cut Pro（`fcp_*` 推送工具需要；`fcp_read_project` 只需 XML 文件；FCP 为 Mac 独占产品，Windows 上 3 个 `fcp_*` 工具不可用）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 配置（config.yaml）

| 键 | 说明 | 环境变量覆盖 |
|---|---|---|
| `lm_studio.base_url` | OpenAI 兼容 API 地址（默认 `http://localhost:1234/v1`） | `LM_STUDIO_URL` |
| `lm_studio.api_key` | LM Studio 不需要真实 key | `LM_STUDIO_API_KEY` |
| `lm_studio.model` | 模型名；`auto` = 取服务端第一个已加载模型 | `LM_STUDIO_MODEL` |
| `analysis.frame_interval` | 抽帧间隔秒数（默认 1） | — |
| `analysis.max_frames` | 单次分析最大帧数（默认 600 ≈ 10 分钟视频） | — |
| `paths.upload_dir` | 视频库目录（相对项目根，默认 `./data/uploads`，支持子文件夹） | — |
| `server.host` | Web 应用监听地址（默认 `127.0.0.1`，**无鉴权，勿直接暴露公网**） | — |
| `server.port` | Web 应用端口（默认 5000） | `PORT` |

配置文件查找顺序：`$VIDEO_ANALYZER_CONFIG` → `./config.yaml` → 项目根 `config.yaml`。

## Web 应用

```bash
.venv/bin/python -m backend.main        # 或 uvicorn backend.main:app --port 5000
```

打开 http://localhost:5000 ：视频管理（上传/导入/移动/删除）→ 分析（逐帧 AI 描述 + 报告）→ 剪辑（AI 推荐 + 导出）。

部署脚本：`setup.sh`（macOS launchd / Linux systemd），`com.video-analyzer.plist` / `video-analyzer.service`。

## MCP 服务器

把「VLM 逐帧理解 → 高光选片 → ffmpeg 导出 → NLE 工程生成」暴露成 MCP 工具，供任意 MCP 客户端接入。

### 工具列表（17 个）

**视频分析**：

| 工具 | 作用 | 依赖 LM Studio |
|---|---|---|
| `video_list` | 列出视频库所有视频（含分析/剪辑状态） | 否 |
| `video_probe` | 元数据：时长/分辨率/帧率/编码（接受 video_id 或文件路径） | 否 |
| `video_import` | 把库外视频**复制**入库（源文件不动），返回 video_id | 否 |
| `video_analyze` | 抽帧 + VLM 逐帧描述（并发 + 断点续跑）+ 综合报告；已有缓存直接返回（`force=true` 重跑）；`model` 可指定别的视觉端点 | 是 |
| `video_suggest_highlights` | AI 基于分析结果推荐精彩片段（时间段 + 标题）；长视频自动分块分级汇总，中间内容不丢失 | 是 |
| `video_cut` | 按时间段导出片段（默认重编码精确切点；`fast=true` 流复制秒出） | 否 |
| `video_list_clips` | 列出已导出剪辑（文件名/大小/时长） | 否 |
| `video_clip_preview` | 从剪辑抽帧返回**图片**：单帧（`at_seconds`）或 `sheet=true` 接触印相纸（N 帧拼一张图，省 token 核对边界） | 否 |
| `video_show_frames` | 均匀抽 N 帧返回**图片**，agent 用自己的视觉能力直接看视频出概况/选片（支持时间段放大） | 否 |
| `ai_backend_check` | 诊断 LM Studio 连接 + 视觉模型能力 | — |

**NLE 工程读写**（AI 剪辑只产出工程文件，不渲染最终视频）：

| 工具 | 作用 | 说明 |
|---|---|---|
| `fcp_list_libraries` | 磁盘扫描 Final Cut Pro 库（.fcpbundle），列出事件/项目 | 不依赖 FCP 运行、无授权要求 |
| `fcp_read_project` | 解析 FCP 导出的 FCPXML → 归一化时间线（素材 + in/out + 位置） | FCP 里 文件→导出→XML |
| `fcp_generate_project` | 片段列表 → FCPXML（官方 DTD 本地校验）→ Launch Services 推送 → 磁盘验证 | `dry_run=true` 只出 XML；`copy_assets` 控制素材是否入库 |
| `capcut_list_drafts` | 列出剪映 Pro 草稿（时长/轨道/片段数） | 解密真实内容（可信源），回退明文缓存 |
| `capcut_read_draft` | 读剪映草稿 → 归一化时间线（与 FCP 输出结构一致） | 优先解密 `draft_info.json`（可信源）；时间换算为秒 |
| `capcut_generate_draft` | 片段列表 → 新草稿（写入草稿目录 + 登记注册表） | 全克隆 donor + 5 处重新加密；素材不在 `~/Movies` 自动复制；以 app 打开为准 |

**系统诊断**：

| 工具 | 作用 | 说明 |
|---|---|---|
| `system_doctor` | 一次体检：ffmpeg/ffprobe / 视频库 / LM Studio / 剪映（双后端）/ FCP DTD / 素材目录 | 新环境部署或报「缺依赖」时先调它；纯只读，给状态 + 修复指引 |

推荐 agent 工作流（两条，按需选）：

- **本地 VLM 管线**：`video_list`/`video_probe` 看素材 → `video_import` 入库 →
  `video_analyze`（长视频先小 `max_frames` 快跑）→ `video_suggest_highlights` →
  `video_cut` → `video_clip_preview` 目检
- **agent 自己看**（不需要 LM Studio）：`video_show_frames` 看分镜图出概况 →
  agent 直接挑时间段 → `video_cut` / NLE 工程生成

NLE 工作流：分析选段后二选一 ——
`fcp_generate_project`（推送到 Final Cut Pro，素材自动入库）或
`capcut_generate_draft`（生成剪映 Pro 草稿）；读回已有工程用
`fcp_read_project` / `capcut_read_draft`，归一化结构一致可互换处理。

### 剪映草稿加密（macOS + Windows，实测 app 10.8.0, 2026-11）

剪映的草稿是加密的（两平台同一格式）：`draft_info.json`（时间线，可信源）、
`template-2.tmp`、`Timelines/<uuid>/draft_info.json|template-2.tmp`、
`draft_meta_info.json`（元数据）共 5 处密文。AES-GCM 密钥内嵌在 app 二进制中
（macOS: `libvideoeditor.dylib` / Windows: `videoeditor.dll`），不导出。

本项目的做法（`mcp_server/jy_crypto.py` 双后端，自动选择）——
**两个平台都让 app 自己的代码做加解密，无需知道密钥**：

| 平台 | 后端 | 机制 |
|---|---|---|
| macOS | `dylib` | 首次用 clang++ 编译 shim（缓存 `~/.cache/video-analyzer-mcp/`），`dlopen` app 自带 dylib，调 `lvve::EncryptUtils::encrypt/decrypt`（`this` 可传 NULL，Itanium sret 约定） |
| Windows | `dll` | ctypes 直调安装目录的 `videoeditor.dll`（FFI 移植自 [aoguai/pyJianYingDraft](https://github.com/aoguai/pyJianYingDraft)（Apache-2.0）：MSVC 符号名 + 32 字节 MSVC `std::string` 布局），纯标准库零编译 |

两个后端都在**隔离子进程**中执行实际调用（DLL/dylib 崩溃不带走 MCP 服务）；
Windows 后端加密后默认做回环自检（`JY_NO_ROUNDTRIP=1` 关闭）。
因为密钥始终由本机安装的 app 持有，**app 升级换钥时行为自动跟随**，
只有导出符号变化才需要适配（`jy_decrypt` 能解出可读 JSON 即验证通过）。

> **⚠️ 剪映专业版 11.7.0+ 解密限制（Windows）**：自 11.7 起官方把解密密钥改为
> **运行时注入**（`VESDKModule::SetCryptorKeyDelegate` / `ICryptoKeyStore`），外部进程
> 直接调 `videoeditor.dll` 的 `EncryptUtils::decrypt` 会恒返回 `ok=true` 但 **0 字节**
> （`encrypt` 不受影响）。详见 [aoguai/pyJianYingDraft#1](https://github.com/aoguai/pyJianYingDraft/issues/1)。
> 本项目对 11.7+ 的处理：`jy_encrypt` 自动跳过回环自检（密文仍由 app 官方加密器产出，
> app 运行时用自己的密钥委托即可解开），`jy_decrypt` 抛出含修复指引的明确错误；
> `capcut_read_draft`/`list_drafts` 回退明文 `template.tmp` 读取。因此 **11.7+ 上生成草稿
> 完全可用——实测 2026-12：剪映 11.9.3 能正常打开并编辑本工具生成的无 donor 最小草稿**；
> 受限的只是"读取/克隆 app 已存的加密草稿"（外部 decrypt 恒空）。`dll_decrypt_supported()`
> 按安装版本号门控，11.7 以下的 Windows 行为不变。

草稿根目录：macOS `~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft` /
Windows `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft`
（均可用 `CAPCUT_DRAFTS_ROOT` 覆盖）。

写入策略：全克隆一个真实的空草稿（donor，保留 app 生成的全部结构与附件），
替换时间线内容后重新加密 5 处文件并登记注册表；macOS 剪映是沙盒应用（仅
`~/Movies` 全可读），素材不在其下会自动复制到 `~/Movies/JianYing-AI-素材/`
（Windows 无沙盒限制）。片段 timerange 必须用 `{start, duration}`
（写 `{start, end}` 会被 app 回退成 1 帧）。

### 启动与接入

入口是顶层 `server.py`（从任意 cwd 可启动；等价于项目根下 `python -m mcp_server`）。
下面用 `<project_root>` 指代仓库克隆目录、`<venv-python>` 指代 venv 里的 python。

**通用 JSON 配置**（DSH / Claude Desktop / Cursor / Windsurf / Zed 等）：

```json
{
  "mcpServers": {
    "capcut-mcp": {
      "command": "<project_root>/.venv/bin/python",
      "args": ["<project_root>/server.py"]
    }
  }
}
```

> 建议给工具调用放宽超时（如 10 分钟）：`video_analyze` 是逐帧 VLM 推理，
> 耗时与帧数成正比（长视频传小 `max_frames` 快跑）。
> 逐帧分析默认 2 并发（`analysis.max_concurrency`）且逐帧写检查点：
> 中途超时/崩溃后再次调用会自动从第一个未完成帧续跑，不从头重来。

**Claude Code**：

```bash
claude mcp add capcut-mcp \
  -s user \
  -- <project_root>/.venv/bin/python \
     <project_root>/server.py
```

手动冒烟测试（在任意目录）：

```bash
<project_root>/.venv/bin/python <project_root>/server.py
# 应静默等待 stdio；另开终端用任意 MCP 客户端连上它
```

**DeepSeek Harness（插件形式，含前端面板）**：

独立插件包 `dsh-video-analyzer`（本机在 `~/projects/dsh-video-analyzer`），一次安装同时接入
MCP 工具 + GUI 侧边栏面板，不污染主仓库：

```bash
# 插件内 cordis.patch.yml 声明 stdio MCP 服务器（17 个工具，超时 1 小时）
# index.js 宿主端注册只读状态 API：/api/video-analyzer/library|analysis|clips|drafts|backend
# client.js 客户端面板「视频分析器」：视频库 / 分析结果 / 剪映草稿 / LM Studio 状态，5s 轮询
```

- 安装（DSH 插件管理器或 `dsh plugin --profile <name> add file:<插件目录>`），
  live profile 即时生效；客户端面板需刷新一次 GUI 页面。
- 面板是只读状态视图；所有操作（分析/选片/出草稿）走会话里的 MCP 工具。
- 数据源与 MCP 完全同源（`data/uploads` + 剪映草稿目录），项目根可用
  环境变量 `DSH_VA_PROJECT` 覆盖。

### Windows 独立 exe（免装 Python / ffmpeg）

`build-exe.bat` 用 PyInstaller 把整个 MCP 服务打成单个 `dist\video-analyzer.exe`
（内置 ffmpeg/ffprobe + 全部依赖，实测 ~107 MB）。入口 `frozen_entry.py`：冻结运行时
自动把数据/配置写到 `%APPDATA%\capcut-mcp\` 并把内置 ffmpeg 加进 PATH（开发态 no-op，
与 `server.py` 共存）。

打包：需 `.venv` + `pip install pyinstaller` + 本机 ffmpeg（改脚本里 `FFMPEG_BIN`
变量为你的 ffmpeg 目录），运行 `build-exe.bat` 即可。

目标机接入——把 MCP 客户端配置指向 exe 即可，无需装 Python/配 ffmpeg（客户端按
stdio 拉起，使用者不碰命令行）：

```json
{
  "mcpServers": {
    "video-analyzer": { "command": "C:\\路径\\video-analyzer.exe", "args": [] }
  }
}
```

- `capcut_*` 剪映工具仍需本机装剪映专业版（exe 调本机 `videoeditor.dll` 加密）；
  剪映 11.7+ 上仅"生成草稿"可用（见上方[解密限制](#剪映草稿加密macos--windows实测-app-1080-2026-11)）。
- `fcp_*` 三工具 Mac 独占，Windows 上自动不可用。

### 数据布局

```
data/uploads/                  # 视频库（paths.upload_dir，支持子文件夹）
  VID0001_我的视频.mp4
  VID0001_我的视频_frames/     # 抽帧结果
  VID0001_我的视频_analysis.json / .md   # 分析结果
  _clips/VID0001_我的视频/     # 导出的剪辑
    clip_01_城市航拍全景.mp4
```

- 视频 `video_id` = 文件名（不含扩展名）
- 剪辑输出**绝不覆盖**：同名自动加 `_2`/`_3` 后缀
- `video_import` 是复制不是移动，源文件保持不动

## 测试

```bash
.venv/bin/python -m pytest tests/ -v
```

- 18 个 Web 端用例（上传导入 / 分析报告 / 剪辑目录随视频移动删除等回归）
- 21 个 MCP 端到端用例（真实 stdio 子进程 + 官方 MCP client；ffmpeg 现场生成测试视频）
- 5 个分析管线用例（并发上限 / checkpoint 续跑 / 提示词变更作废 / 损坏回退 / 乱序完成）
- 5 个选片用例（单级直选 / 分级两级汇总 / 块失败回退 / 分块不变量 / 自定义提示词）
- 16 个加解密用例（MSVC std::string 布局 / 后端选择 / CLI 约定 / 11.7+ 版本门控 / dylib·dll 往返 + encrypt 冒烟）
- 1 个配置用例（UTF-8 读取 config.yaml，Windows GBK locale 回归）

CI（GitHub Actions）在 push / PR 时自动跑同一套测试：Linux（Python 3.11 + 3.13）
+ Windows（Python 3.11）。其中 6 个用例依赖本机安装的 NLE app，缺失时自动跳过——
FCP DTD 校验 ×1 / 剪映草稿读写 e2e ×1 / dylib·dll 加解密往返 ×3 / dll encrypt 冒烟 ×1。
实测：**CI（Linux）与 CI（Windows，无剪映）均 60 passed + 6 skipped**；
装了剪映/FCP 的 Mac 本机 63 passed + 3 skipped（3 个 Windows 专属 dll 用例跳过）；
装好剪映专业版 11.9.3 的 Windows 实测 62 passed + 4 skipped（dll 往返 ×2 因
[11.7+ 解密限制](#剪映草稿加密macos--windows实测-app-1080-2026-11)跳过、dylib/FCP 跳过，
encrypt 冒烟 + 草稿 e2e 真跑）。11.7 以下的 Windows 上 dll 往返 ×2 会真跑（64 passed + 2 skipped）。

## 目录结构

```
server.py              # MCP 服务器入口（stdio，任意 cwd 可启动）
backend/               # FastAPI Web 应用
  main.py              # 入口（API 路由 + 前端静态托管）
  config.py            # 配置加载（config.yaml + 环境变量）
  routes/              # videos / analysis / clips 路由
  services/            # video_processor(抽帧) / ai_analyzer(VLM) / frame_pipeline(并发+checkpoint) /
                       # video_editor(ffmpeg剪辑) / report_generator
mcp_server/            # MCP 服务器实现
  server.py            # 17 个 MCP 工具（10 视频分析 + 6 NLE 工程读写 + 1 系统体检）
  highlight_selection.py # 高光选片（单级直选 / 长视频分块分级汇总）
  library.py           # 视频库共享工具（解析/导入/防覆盖输出）
  fcp_xml.py           # FCPXML 构建/解析 + 官方 DTD 本地校验
  fcp_live.py          # FCP 推送（Launch Services）+ 库磁盘扫描
  jianying.py          # 剪映草稿读写（全克隆 donor 写入；macOS/Windows 同构）
  jy_crypto.py         # 加解密双后端（darwin: dylib shim / win32: ctypes 调 videoeditor.dll）
  jy_crypto_shim.cpp   # macOS 加解密 shim（dlopen 剪映 dylib 调 EncryptUtils）
  jianying_template.json # 新格式空草稿骨架（app 10.8 实测结构，无 donor 时回退）
  __main__.py          # python -m mcp_server（需在项目根启动）
frontend/              # 静态前端（index.html + css + js）
tests/                 # Web 18 + MCP e2e 21 + 管线 5 + 选片 5 + 加解密 16 + 配置 1 = 66 例
```

## 开发计划（Roadmap）

> 目标场景：≤10 分钟的活动/讲座/会议素材 → 高光混剪工程文件。

**Phase 0 · 开源准备（本周）**
- [x] 剪映 Pro 草稿加密读写打通（dlopen app dylib → EncryptUtils）
- [x] FCP FCPXML 读写 + 推送运行中的 FCP
- [x] 40 个测试（18 Web + 17 MCP stdio 端到端 + 5 分析管线）+ GitHub Actions CI
- [x] AGPL-3.0 许可证 + 路径通用化 + 英文摘要
- [x] 逐帧分析并发化（`max_concurrency`）+ checkpoint 断点续跑
- [x] 修复 `video_suggest_highlights` 的 6000 字截断：10 分钟视频的帧描述也有 ~12 万字，
      旧实现只让 AI 看到头尾 → 分块分级汇总（场景级描述再选片，`scene_list` 返回压缩结果供核对）

**Phase 1 · 分析质量（1~2 周）** ← 活动视频的最大质量杠杆
- [x] 多模态路线 A `video_show_frames`：均匀抽 N 帧（默认 12、上限 48、可指定时间段）
      作为图片返回给 agent，由 agent 自己的视觉模型出概况/选片——**不依赖 LM Studio**，
      纯 ffmpeg；支持"把 3:00–4:00 按 10 秒间隔再看一遍"的交互式放大
- [x] 多模态路线 B BYO 模型：`video_analyze` / `video_suggest_highlights` 加可选 `model`
      参数指定视觉端点（LM Studio 多模型按任务挑；换端点走 `LM_STUDIO_URL` 环境变量；
      指向云端=用户显式选择）。`ai_backend_check` 报错时给出三条出路，纯文本模型不再是死路
- [ ] 音频理解：本地 ASR（whisper.cpp / LM Studio 音频模型）→ 带时间戳转录；
      按"说了什么"选片（金句、掌声、笑声、关键讲话），画面+文字双通道
- [ ] 场景自适应采样：场景切点检测（ffmpeg）+ 两级采样（粗扫全部场景 →
      有趣场景密抽），提高敬酒/握手/颁奖等瞬间的命中率
- [ ] 叙事结构选片：开场-发展-高潮-收尾、相似镜头去重、节奏控制
- [ ] 选片预览：候选片段缩略图九宫格 + 描述，用户确认后才生成工程

**Phase 2 · 工程能力（1~2 月）**
- [ ] 自动字幕：ASR 时间戳 → 剪映文字轨 / FCP 字幕轨（讲座、活动视频刚需）
- [ ] 剪映草稿增强：标题/花字、转场、BGM
- [ ] FCP 能力对标（参考 [fcp-mcp-server](https://github.com/DareDev256/fcp-mcp-server) 的公开做法）：
      预览 filmstrip、静音移除、QC（闪帧/空隙/重复素材）
- [ ] 剪映 Windows 版支持（社区 [pyJianYingDraft](https://pypi.org/project/pyjianyingdraft/) 活跃，Mac Pro 版目前是本项目独解）
- [ ] 一键安装脚本（brew ffmpeg + LM Studio 视觉模型推荐）

**Phase 3 · 生态（长期）**
- [ ] 多机位切换、片头/片尾模板系统
- [ ] 输出预设：9:16 竖屏（抖音）/ 16:9（B 站）/ 1:1（朋友圈）
- [ ] Web UI 升级：拖拽时间线 + 高光确认
- [ ] 剪映版本兼容矩阵 + 密钥轮换自动检测（app 升级后主动告警）

**非目标（明确不做）**
- ❌ 渲染最终视频 —— AI 剪辑只产 NLE 工程文件，定稿与导出由人完成
- ❌ 云 API —— 视频与模型全部本地（未来 ASR 也本地）
- ❌ 二进制 patch FCP/剪映 —— 只用官方格式（FCPXML）与 app 自带代码（EncryptUtils）

## 已知限制与风险

- **剪映草稿是非官方加密格式**：密钥由 app 二进制持有（本项目不持有），app 升级换钥
  行为自动跟随；风险在导出符号/草稿结构变化 → 用 `jy_decrypt` 解 `draft_info.json`
  验证（能解出可读 JSON 即可继续用）
- **FCP 无程序化导出**（Apple 只开放导入）：读已有工程需手动 文件→导出→XML，
  或用 `fcp_list_libraries` 磁盘扫描定位
- **走本地 VLM 的路径需 LM Studio 运行并加载视觉模型**；纯 ffmpeg 工具
  （probe/import/cut/NLE 生成/`video_show_frames`）不依赖——`video_show_frames`
  让多模态 agent 直接看帧出概况，是"LM Studio 没起/没视觉模型"时的完整替代
- **剪映 Pro 是 macOS 沙盒应用**：仅 `~/Movies` 全可读 + 用户选定书签；
  库外素材自动复制到 `~/Movies/JianYing-AI-素材/`（可用 `CAPCUT_MEDIA_DIR` 改目录；
  Windows 无此限制）
- **平台覆盖**：10 个视频分析工具支持 macOS/Windows/Linux；3 个剪映工具支持
  macOS/Windows（需本机安装对应剪映，缺失时快速报错并给出安装指引）；
  3 个 FCP 工具仅 macOS（Final Cut Pro 为 Mac 独占产品）
- 剪映/FCP 的 app 升级可能改变草稿结构或 FCPXML 行为，以"app 打开验证"为准

## 与相关项目对比（2026-11）

| 项目 | 定位 | 与本项目差异 |
|---|---|---|
| [fcp-mcp-server](https://github.com/DareDev256/fcp-mcp-server) | FCPXML 深度编辑：102 个操作（QC/关键帧/节拍同步/AI 生成填充/MCP Apps 时间线 UI） | 不做 VLM 逐帧理解，不能"看视频找高光"；仅 FCP 单 NLE |
| [pyJianYingDraft](https://pypi.org/project/pyjianyingdraft/)（及 [aoguai fork](https://github.com/aoguai/pyJianYingDraft)） | 剪映草稿生成/导出（Python，Windows 为主；fork 支持 Windows 加密草稿读写） | 无 Mac 版加密读写（本项目 FFI 参考其 Windows 实现）、无 VLM 分析、无 FCP、非 MCP |
| [FableCut](https://github.com/ronak-create/FableCut) | 浏览器 JSON 时间线编辑器，AI agent 可驱动 | 无本地 VLM 分析，不产 NLE 工程文件 |
| [vision-tool](https://github.com/farhanic017/vision-tool) | MCP 视觉/视频理解服务器 | 只做分析，不产 NLE 工程 |
| **本项目** | **VLM 逐帧理解 → 高光选片 → 剪映 Pro / FCP 工程文件**，全本地 | 首个公开的剪映 Pro 10.x 草稿加密读写（macOS + Windows 双平台）；双 NLE 归一化时间线 |

定位说明：FCP 深度编辑赛道已有强竞品（fcp-mcp-server），本项目 FCP 侧只保证
"AI 高光组装"够用（片段顺序拼接 + 素材入库 + 推送），深度编辑能力按 Phase 2
路线渐进对标，不与它拼 102 个操作。

## 法律声明

- 本项目仅供个人学习与研究使用。剪映草稿加密实现基于 **app 自带的官方代码**
  （macOS: `dlopen` 调用其导出的 `EncryptUtils`；Windows: ctypes 调用同一导出），
  不含密钥、不分发 app 二进制；密钥与格式版权归剪映（CapCut）所有
- Windows 侧 ctypes FFI 移植自 [aoguai/pyJianYingDraft](https://github.com/aoguai/pyJianYingDraft)
  的 `draft_crypto.py`（Apache-2.0），保留其许可与署名
- 剪映、CapCut、Final Cut Pro 为各自公司的商标，本项目与其无任何隶属或背书关系
- 请仅对自身拥有使用权的视频进行编辑，并遵守各 app 服务条款与当地法律法规
- 因使用本项目导致的 app 账号/数据问题，作者不承担责任

## 贡献

欢迎 Issue 与 PR。开发流程：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest tests/ -v      # 提交前必须全绿（CI: Linux py3.11/3.13 + Windows py3.11）
```

- 改动 `mcp_server/` 请先跑 `tests/test_mcp_server.py`（真实 stdio 端到端）
- 剪映相关改动必须"app 打开验证"通过，并在 Issue 里注明 app 版本

## 许可证

[AGPL-3.0](LICENSE) — 详见 LICENSE 文件。
