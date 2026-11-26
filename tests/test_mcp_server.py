"""
MCP 服务器端到端测试：通过真实 stdio 协议启动 `python -m mcp_server` 子进程，
用官方 MCP client 调工具，验证协议路径 + 工具行为。

隔离方式：MCP 服务器跑在子进程里，看不到本进程的 monkeypatch，
所以生成一份临时 config.yaml（VIDEO_ANALYZER_CONFIG 指向），
把视频库指到临时目录，LM Studio 指向死端口（测快速失败）。

测试视频由 fixture 用 ffmpeg 现场生成（testsrc + 正弦音），不依赖外部素材。
video_analyze / video_suggest_highlights 的成功路径不在此测（依赖真实 LM Studio），
只测失败路径（后端不可达 / 缺分析结果时快速报错）。
"""
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable  # 测试跑在 .venv 里，用同一个解释器起服务器
SERVER_PY = ROOT / "server.py"  # 顶层入口（任意 cwd 可启动，与客户端配置一致）

DEAD_LM_URL = "http://127.0.0.1:1/v1"  # 死端口：连接立即被拒


def _make_test_video(dest: Path, seconds: int = 10) -> Path:
    """ffmpeg 生成测试视频（testsrc 画面 + 440Hz 正弦音）。"""
    if dest.exists():
        return dest
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=10",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(dest),
        ],
        check=True, capture_output=True, timeout=60,
    )
    return dest


@pytest.fixture(scope="module")
def mcp_env(tmp_path_factory) -> dict:
    """临时视频库 + 临时 config.yaml；返回要注入 MCP 子进程的环境变量。"""
    root = tmp_path_factory.mktemp("va-mcp")
    upload = root / "uploads"
    upload.mkdir()
    cfg = root / "config.yaml"
    cfg.write_text(
        f"""
lm_studio:
  base_url: "{DEAD_LM_URL}"
  api_key: "lm-studio"
  model: "dummy"
  timeout: 5
analysis:
  frame_interval: 2
  max_frames: 10
paths:
  upload_dir: "{upload}"
""",
        encoding="utf-8",
    )
    return {"VIDEO_ANALYZER_CONFIG": str(cfg)}


@pytest.fixture(scope="module")
def library_dir(mcp_env) -> Path:
    return Path(mcp_env["VIDEO_ANALYZER_CONFIG"]).parent / "uploads"


@pytest.fixture(scope="module")
def sample_video(library_dir, tmp_path_factory) -> Path:
    """库里常驻视频 sample.mp4（10 秒），直接落盘（不经 import 工具）。"""
    media = tmp_path_factory.mktemp("media")
    src = _make_test_video(media / "sample.mp4")
    dest = library_dir / "sample.mp4"
    if not dest.exists():
        shutil.copy2(src, dest)
    return dest


async def _with_session(coro_factory, extra_env: dict | None = None):
    """起一个 MCP 会话，执行 coro_factory(session)，返回其结果。

    用顶层 server.py 入口 + 非项目根 cwd（/tmp 级别），与真实客户端配置一致，
    顺带覆盖"任意目录启动"路径。
    """
    env = dict(get_default_environment())
    if extra_env:
        env.update(extra_env)
    params = StdioServerParameters(
        command=PYTHON, args=[str(SERVER_PY)], cwd="/tmp", env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await coro_factory(session)


def _run(coro):
    return asyncio.run(coro)


def _text_payload(result) -> dict:
    """把工具返回的 text content 解析成 dict。"""
    assert not result.isError, f"工具报错: {result.content}"
    texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    assert texts, "工具没有返回文本"
    return json.loads(texts[0])


def test_list_tools(mcp_env):
    async def go(session):
        tools = await session.list_tools()
        return {t.name for t in tools.tools}

    names = _run(_with_session(go, mcp_env))
    expected = {
        "video_list", "video_probe", "video_import", "video_analyze",
        "video_suggest_highlights", "video_cut", "video_list_clips",
        "video_clip_preview", "ai_backend_check",
    }
    assert expected <= names, f"缺少工具: {expected - names}"


def test_video_list_empty(mcp_env):
    """空库（sample_video fixture 未触发前）应返回空列表。"""

    async def go(session):
        return await session.call_tool("video_list", {})

    data = _text_payload(_run(_with_session(go, mcp_env)))
    assert data["total"] == 0 and data["videos"] == []


def test_video_import(mcp_env, tmp_path):
    """video_import 把库外文件复制入库，源文件不动。"""
    src = _make_test_video(tmp_path / "imported.mp4", seconds=5)

    async def go(session):
        return await session.call_tool("video_import", {"source": str(src)})

    data = _text_payload(_run(_with_session(go, mcp_env)))
    assert data["video_id"] == "imported"
    assert Path(data["path"]).exists()
    assert src.exists()  # 源文件保持不动
    assert src.stat().st_size == data["size_bytes"]


def test_video_probe_by_id_and_path(mcp_env, sample_video):
    async def go(session):
        by_id = await session.call_tool("video_probe", {"video": "sample"})
        by_path = await session.call_tool("video_probe", {"video": str(sample_video)})
        return by_id, by_path

    by_id, by_path = _run(_with_session(go, mcp_env))
    d1, d2 = _text_payload(by_id), _text_payload(by_path)
    for d in (d1, d2):
        assert 9.5 <= d["duration_seconds"] <= 10.5
        assert d["resolution"] == "320x240"
        assert d["video_codec"] == "h264"
        assert d["audio_codec"] == "aac"


def test_video_cut_no_overwrite_and_list(mcp_env, sample_video):
    async def go(session):
        cut1 = await session.call_tool("video_cut", {
            "video": "sample",
            "clips": [{"start": 2, "end": 5, "title": "测试片段"}],
        })
        cut2 = await session.call_tool("video_cut", {
            "video": "sample",
            "clips": [{"start": 2, "end": 5, "title": "测试片段"}],
        })
        listed = await session.call_tool("video_list_clips", {"video": "sample"})
        return cut1, cut2, listed

    cut1, cut2, listed = _run(_with_session(go, mcp_env))
    d1, d2, dl = _text_payload(cut1), _text_payload(cut2), _text_payload(listed)

    out1 = Path(d1["clips"][0]["output"])
    out2 = Path(d2["clips"][0]["output"])
    assert out1.name == "clip_01_测试片段.mp4"
    assert out1.exists() and out1.stat().st_size > 0
    # 第二次相同剪辑：不覆盖，追加 _2
    assert out2.name == "clip_01_测试片段_2.mp4"
    assert out2.exists() and out2.stat().st_size > 0
    # 列表里两个都在（imported.mp4 的剪辑不算），且时长约 3 秒
    assert len(dl["clips"]) == 2
    for c in dl["clips"]:
        assert 2.5 <= c["duration_seconds"] <= 3.5


def test_video_cut_fast_mode(mcp_env, sample_video):
    """fast=true 走 -c copy，不重编码。"""

    async def go(session):
        return await session.call_tool("video_cut", {
            "video": "sample",
            "clips": [{"start": 3, "end": 7, "title": "快速"}],
            "fast": True,
        })

    d = _text_payload(_run(_with_session(go, mcp_env)))
    out = Path(d["clips"][0]["output"])
    assert out.exists() and out.stat().st_size > 0


def test_video_cut_rejects_bad_range(mcp_env, sample_video):
    async def go(session):
        return await session.call_tool("video_cut", {
            "video": "sample",
            "clips": [{"start": 8, "end": 999, "title": "越界"}],
        })

    result = _run(_with_session(go, mcp_env))
    assert result.isError
    assert "超过视频时长" in str(result.content)


def test_clip_preview_returns_image(mcp_env, sample_video):
    async def go(session):
        await session.call_tool("video_cut", {
            "video": "sample",
            "clips": [{"start": 1, "end": 4, "title": "预览"}],
        })
        return await session.call_tool(
            "video_clip_preview", {"video": "sample", "clip": "clip_01_预览.mp4"}
        )

    result = _run(_with_session(go, mcp_env))
    assert not result.isError, result.content
    types = [c.type for c in result.content]
    assert "image" in types, f"应返回图片内容，实际: {types}"


def test_analyze_fails_fast_without_lmstudio(mcp_env, sample_video):
    """LM Studio 指向死端口：video_analyze 应快速报错而不是逐帧超时。"""

    async def go(session):
        return await session.call_tool("video_analyze", {"video": "sample"})

    result = _run(_with_session(go, mcp_env))
    assert result.isError
    assert "LM Studio" in str(result.content)


def test_suggest_requires_analysis(mcp_env, sample_video):
    async def go(session):
        return await session.call_tool("video_suggest_highlights", {"video": "sample"})

    result = _run(_with_session(go, mcp_env))
    assert result.isError
    assert "video_analyze" in str(result.content)


def test_ai_backend_check_reports_down(mcp_env):
    async def go(session):
        return await session.call_tool("ai_backend_check", {})

    d = _text_payload(_run(_with_session(go, mcp_env)))
    assert d["connected"] is False
    assert "LM Studio" in d["hint"]


def test_probe_unknown_video(mcp_env):
    async def go(session):
        return await session.call_tool("video_probe", {"video": "no_such_video"})

    result = _run(_with_session(go, mcp_env))
    assert result.isError
    assert "找不到视频" in str(result.content)
