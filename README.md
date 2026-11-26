# Video AI Analyzer 🎬

本地视频 **AI 分析 + 智能剪辑** 系统：

1. 上传视频，按秒抽帧
2. 本地 LLM（LM Studio，OpenAI 兼容 API）**逐帧理解画面**，生成分析报告
3. AI 根据逐帧描述**推荐精彩片段**（高光选片）
4. **ffmpeg 导出剪辑**（精确/快速两种模式，绝不覆盖已有文件）

两种用法，共用同一套服务层：

| 形态 | 入口 | 适合 |
|---|---|---|
| Web 应用 | FastAPI + 前端页面（端口 5000） | 人在浏览器里点点点 |
| **MCP 服务器** | `python -m mcp_server`（stdio） | 让 AI agent（DSH / Claude Code / Cursor…）直接剪辑视频 |

全部在本机运行，视频不上传任何云服务。

## 依赖

- Python 3.10+（venv）
- ffmpeg / ffprobe 在 PATH 中（`brew install ffmpeg`）
- LM Studio（或任何 OpenAI 兼容端点），加载一个**视觉多模态模型**（如 LLaVA、Qwen2-VL）
  - AI 分析/选片功能依赖它；probe/import/cut 等纯 ffmpeg 功能不依赖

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
| `server.port` | Web 应用端口（默认 5000） | `PORT` |

配置文件查找顺序：`$VIDEO_ANALYZER_CONFIG` → `./config.yaml` → 项目根 `config.yaml`。

## Web 应用

```bash
.venv/bin/python -m backend.main        # 或 uvicorn backend.main:app --port 5000
```

打开 http://localhost:5000 ：视频管理（上传/导入/移动/删除）→ 分析（逐帧 AI 描述 + 报告）→ 剪辑（AI 推荐 + 导出）。

部署脚本：`setup.sh`（macOS launchd / Linux systemd），`com.video-analyzer.plist` / `video-analyzer.service`。

## MCP 服务器

把「VLM 逐帧理解 → 高光选片 → ffmpeg 导出」暴露成 MCP 工具，供任意 MCP 客户端接入。

### 工具列表（15 个）

**视频分析**：

| 工具 | 作用 | 依赖 LM Studio |
|---|---|---|
| `video_list` | 列出视频库所有视频（含分析/剪辑状态） | 否 |
| `video_probe` | 元数据：时长/分辨率/帧率/编码（接受 video_id 或文件路径） | 否 |
| `video_import` | 把库外视频**复制**入库（源文件不动），返回 video_id | 否 |
| `video_analyze` | 抽帧 + VLM 逐帧描述 + 综合报告；已有缓存直接返回（`force=true` 重跑） | 是 |
| `video_suggest_highlights` | AI 基于分析结果推荐精彩片段（时间段 + 标题） | 是 |
| `video_cut` | 按时间段导出片段（默认重编码精确切点；`fast=true` 流复制秒出） | 否 |
| `video_list_clips` | 列出已导出剪辑（文件名/大小/时长） | 否 |
| `video_clip_preview` | 从剪辑抽一帧返回**图片**，供 agent 目检成片 | 否 |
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

推荐 agent 工作流：`video_list`/`video_probe` 看素材 → `video_import` 入库 →
`video_analyze`（长视频先小 `max_frames` 快跑）→ `video_suggest_highlights` →
`video_cut` → `video_clip_preview` 目检。

NLE 工作流：分析选段后二选一 ——
`fcp_generate_project`（推送到 Final Cut Pro，素材自动入库）或
`capcut_generate_draft`（生成剪映 Pro 草稿）；读回已有工程用
`fcp_read_project` / `capcut_read_draft`，归一化结构一致可互换处理。

#### 剪映草稿加密（实测 app 10.8.0, 2026-11）

剪映 Pro 的草稿是加密的：`draft_info.json`（时间线，可信源）、
`template-2.tmp`、`Timelines/<uuid>/draft_info.json|template-2.tmp`、
`draft_meta_info.json`（元数据）共 5 处密文。AES-GCM 密钥内嵌在 app 的
`libvideoeditor.dylib` 中，不导出。

本项目的做法（`jy_crypto_shim.cpp` + `jianying.py`）：首次使用用 clang++ 编译
一个 shim（缓存于 `~/.cache/video-analyzer-mcp/`），`dlopen` 剪映 app 自带的
dylib，直接调用它导出的 `lvve::EncryptUtils::encrypt/decrypt` 成员函数
（`this` 可传 NULL，Itanium sret 约定）——**加解密全部由 app 自己的代码完成，
无需知道密钥**。app 升级换钥后需重新验证（`jy_decrypt` 能解出可读 JSON 即可）。

写入策略：全克隆一个真实的空草稿（donor，保留 app 生成的全部结构与附件），
替换时间线内容后重新加密 5 处文件并登记注册表；素材若不在 `~/Movies`
（剪映是 macOS 沙盒应用，仅 `~/Movies` 全可读）会自动复制到
`~/Movies/JianYing-AI-素材/`。片段 timerange 必须用 `{start, duration}`
（写 `{start, end}` 会被 app 回退成 1 帧）。

### 启动与接入

入口是顶层 `server.py`（从任意 cwd 可启动；等价于项目根下 `python -m mcp_server`）。

**通用 JSON 配置**（DSH / Claude Desktop / Cursor / Windsurf / Zed 等）：

```json
{
  "mcpServers": {
    "video-analyzer": {
      "command": "/Users/xianghaojing/projects/video-analyzer/.venv/bin/python",
      "args": ["/Users/xianghaojing/projects/video-analyzer/server.py"]
    }
  }
}
```

> 建议给工具调用放宽超时（如 10 分钟）：`video_analyze` 是逐帧 VLM 推理，
> 耗时与帧数成正比（长视频传小 `max_frames` 快跑）。

**Claude Code**：

```bash
claude mcp add video-analyzer \
  -s user \
  -- /Users/xianghaojing/projects/video-analyzer/.venv/bin/python \
     /Users/xianghaojing/projects/video-analyzer/server.py
```

手动冒烟测试（在任意目录）：

```bash
/Users/xianghaojing/projects/video-analyzer/.venv/bin/python \
    /Users/xianghaojing/projects/video-analyzer/server.py
# 应静默等待 stdio；另开终端用任意 MCP 客户端连上它
```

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
- 12 个 MCP 端到端用例（真实 stdio 子进程 + 官方 MCP client；ffmpeg 现场生成测试视频）

## 目录结构

```
backend/               # FastAPI Web 应用
  main.py              # 入口（API 路由 + 前端静态托管）
  config.py            # 配置加载（config.yaml + 环境变量）
  routes/              # videos / analysis / clips 路由
  services/            # video_processor(抽帧) / ai_analyzer(VLM) /
                       # video_editor(ffmpeg剪辑) / report_generator
server.py              # MCP 服务器入口（stdio，任意 cwd 可启动）
mcp_server/            # MCP 服务器实现
  server.py            # 15 个 MCP 工具（9 视频分析 + 6 NLE 工程读写）
  library.py           # 视频库共享工具（解析/导入/防覆盖输出）
  fcp_xml.py           # FCPXML 构建/解析 + 官方 DTD 本地校验
  fcp_live.py          # FCP 推送（Launch Services）+ 库磁盘扫描
  jianying.py          # 剪映 Pro 草稿读写（加密/解密 + 全克隆 donor 写入）
  jy_crypto_shim.cpp   # 加解密 shim（dlopen 剪映 dylib 调 EncryptUtils）
  jianying_template.json # 新格式空草稿骨架（app 10.8 实测结构，无 donor 时回退）
  __main__.py          # python -m mcp_server（需在项目根启动）
frontend/              # 静态前端（index.html + css + js）
tests/                 # Web 端 18 例 + MCP 端到端 17 例
```
