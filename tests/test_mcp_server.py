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
import tempfile
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

from mcp_server.fcp_xml import find_fcpxml_dtd
from mcp_server.jianying import find_dylib, find_videoeditor_dll

# 两个 NLE 用例依赖本机安装的 NLE app（macOS）；缺失时自动跳过（如 CI Linux runner），
# 装了 app 的机器（本机 Mac）照常全量执行。
needs_fcp_dtd = pytest.mark.skipif(
    find_fcpxml_dtd("1.14") is None,
    reason="需要 FCP 应用包内的 FCPXML DTD v1.14（Final Cut Pro 已安装）",
)
needs_jianying = pytest.mark.skipif(
    find_dylib() is None and find_videoeditor_dll() is None,
    reason="需要剪映（macOS: libvideoeditor.dylib 或 JY_DYLIB / "
           "Windows: videoeditor.dll 或 JY_INSTALL_DIR）",
)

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
  upload_dir: "{upload.as_posix()}"
""",
        encoding="utf-8",
    )
    # XDG_CACHE_HOME 不在 MCP SDK 默认继承列表里，须显式注入；
    # 指向测试专属临时目录，避免与用户真实 ~/.cache 共享（shim 编译产物
    # 与 .jy_*.tmp 固定文件名，并发跑会互踩）。
    return {"VIDEO_ANALYZER_CONFIG": str(cfg),
            "XDG_CACHE_HOME": str(root / "cache")}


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

    用顶层 server.py 入口 + 非项目根 cwd（系统临时目录），与真实客户端配置一致，
    顺带覆盖"任意目录启动"路径。跨平台：Windows 无 /tmp，用 gettempdir()。
    """
    env = dict(get_default_environment())
    if extra_env:
        env.update(extra_env)
    params = StdioServerParameters(
        command=PYTHON, args=[str(SERVER_PY)], cwd=tempfile.gettempdir(), env=env,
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


def test_system_doctor(mcp_env):
    """system_doctor 一次体检：结构完整、关键项齐全、纯只读。"""

    async def go(session):
        return await session.call_tool("system_doctor", {})

    d = _text_payload(_run(_with_session(go, mcp_env)))
    assert isinstance(d["ok"], bool)
    assert isinstance(d["report"], str) and "体检" in d["report"]
    names = {c["name"] for c in d["checks"]}
    assert {"platform", "ffmpeg", "ffprobe", "video_library",
            "lm_studio", "jianying", "fcp_xml", "media_dir"} <= names
    for c in d["checks"]:
        assert isinstance(c["ok"], bool) and c["detail"]
        assert "fix" in c


def test_list_tools(mcp_env):
    async def go(session):
        tools = await session.list_tools()
        return {t.name for t in tools.tools}

    names = _run(_with_session(go, mcp_env))
    expected = {
        "video_list", "video_probe", "video_import", "video_analyze",
        "video_suggest_highlights", "video_cut", "video_list_clips",
        "video_clip_preview", "video_show_frames", "ai_backend_check",
        "system_doctor",
    }
    assert expected <= names, f"缺少工具: {expected - names}"


def test_tool_annotations(mcp_env):
    """所有工具必须带 MCP 行为注解（OpenAI 目录等要求 readOnly/destructive/
    idempotent/openWorld 四个 hint）。

    四个 hint 均不得为 None；本项目不变量：绝不破坏性覆盖/删除用户数据
    （destructiveHint 恒 False——video_analyze 只在报告落盘后删自己的临时
    checkpoint）；调用/探测 LM Studio 后端的工具声明 openWorld。
    """
    async def go(session):
        tools = await session.list_tools()
        return {t.name: t.annotations for t in tools.tools}

    anns = _run(_with_session(go, mcp_env))
    assert anns, "list_tools 没返回工具"
    for name, a in anns.items():
        assert a is not None, f"工具 {name} 缺 annotations"
        for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert getattr(a, hint) is not None, f"工具 {name} 的 {hint} 未设置"
        assert a.destructiveHint is False, f"{name} 应为非破坏性"
    # 语义抽查：只读/写入、是否依赖 AI 后端
    assert anns["video_list"].readOnlyHint is True
    assert anns["video_import"].readOnlyHint is False
    assert anns["video_analyze"].readOnlyHint is False
    assert anns["video_analyze"].openWorldHint is True
    assert anns["system_doctor"].readOnlyHint is True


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


def test_clip_preview_sheet(mcp_env, sample_video):
    """sheet=True 返回一张接触印相纸（N 帧拼图）+ 每格时间戳说明。"""

    async def go(session):
        await session.call_tool("video_cut", {
            "video": "sample",
            "clips": [{"start": 1, "end": 4, "title": "拼图"}],
        })
        return await session.call_tool("video_clip_preview", {
            "video": "sample", "clip": "clip_01_拼图.mp4",
            "sheet": True, "samples": 6,
        })

    result = _run(_with_session(go, mcp_env))
    assert not result.isError, result.content
    texts = [c for c in result.content if c.type == "text"]
    images = [c for c in result.content if c.type == "image"]
    assert len(images) == 1, f"应返回 1 张拼图，实际 {len(images)}"
    assert images[0].mimeType == "image/jpeg"
    assert "接触印相纸" in texts[0].text
    assert "图6" in texts[0].text  # 6 格时间戳清单


def test_video_show_frames_returns_images(mcp_env, sample_video):
    """video_show_frames 抽帧返回图片 + 时间戳说明（不依赖 LM Studio）。"""

    async def go(session):
        return await session.call_tool("video_show_frames", {
            "video": "sample", "count": 4,
        })

    result = _run(_with_session(go, mcp_env))
    assert not result.isError, result.content
    texts = [c for c in result.content if c.type == "text"]
    images = [c for c in result.content if c.type == "image"]
    assert len(texts) == 1
    assert len(images) == 4, f"应返回 4 张图片，实际 {len(images)}"
    assert "图4" in texts[0].text  # 时间戳清单
    assert all(c.data for c in images)
    assert all(c.mimeType == "image/jpeg" for c in images)

    # 无效时间段要快速报错
    async def go2(session):
        return await session.call_tool("video_show_frames", {
            "video": "sample", "start": 9, "end": 2,
        })

    r2 = _run(_with_session(go2, mcp_env))
    assert r2.isError
    assert "时间段无效" in r2.content[0].text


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


# ======================================================================
# NLE 工程读写工具（FCP + 剪映）
# ======================================================================

def test_list_tools_includes_nle(mcp_env):
    async def go(session):
        tools = await session.list_tools()
        return {t.name for t in tools.tools}

    names = _run(_with_session(go, mcp_env))
    expected = {
        "fcp_list_libraries", "fcp_read_project", "fcp_generate_project",
        "capcut_list_drafts", "capcut_read_draft", "capcut_generate_draft",
    }
    assert expected <= names, f"缺少工具: {expected - names}"


def test_fcp_list_libraries_empty_root(mcp_env, tmp_path):
    """fcp_list_libraries 扫空目录 → 空列表（不依赖 FCP 运行）。"""
    empty = tmp_path / "libs"
    empty.mkdir()

    async def go(session):
        return await session.call_tool("fcp_list_libraries", {"roots": [str(empty)]})

    d = _text_payload(_run(_with_session(go, mcp_env)))
    assert d["libraries"] == []


@needs_fcp_dtd
def test_fcp_generate_dry_run_and_read(mcp_env, sample_video):
    """fcp_generate_project dry_run 产出 DTD 合规 FCPXML；fcp_read_project 能回读。"""

    async def go(session):
        gen = await session.call_tool("fcp_generate_project", {
            "clips": [{"video": str(sample_video), "start": 1.0, "end": 5.0,
                       "name": "高光片段"}],
            "project_name": "e2e测试工程",
            "event_name": "e2e测试事件",
            "dry_run": True,
        })
        return gen

    gen = _text_payload(_run(_with_session(go, mcp_env)))
    assert gen["ok"], gen
    assert gen["dry_run"] is True
    assert gen["dtd_validation"] == "ok"
    assert gen["clips_placed"] == 1
    assert abs(gen["timeline_duration_s"] - 4.0) < 0.05
    xml_path = gen["fcpxml"]
    assert Path(xml_path).is_file()

    async def go2(session):
        return await session.call_tool("fcp_read_project", {"xml_path": xml_path})

    rd = _text_payload(_run(_with_session(go2, mcp_env)))
    assert rd["project"] == "e2e测试工程"
    assert rd["event"] == "e2e测试事件"
    assert len(rd["clips"]) == 1
    c = rd["clips"][0]
    assert c["media_path"].endswith("sample.mp4")
    assert abs(c["source_in_s"] - 1.0) < 0.05
    assert abs(c["timeline_duration_s"] - 4.0) < 0.05


@needs_jianying
def test_capcut_generate_and_read(mcp_env, sample_video, tmp_path_factory):
    """capcut_generate_draft 生成新草稿并登记；capcut_read_draft/list 能回读。"""
    root = tmp_path_factory.mktemp("capcut-root")
    (root / "root_meta_info.json").write_text(
        '{"all_draft_store": []}', encoding="utf-8")
    env = dict(mcp_env)
    env["CAPCUT_DRAFTS_ROOT"] = str(root)

    async def go(session):
        gen = await session.call_tool("capcut_generate_draft", {
            "name": "e2e剪映草稿",
            "clips": [{"video": str(sample_video), "start": 2.0, "end": 6.0,
                       "name": "高光"}],
            "fps": 30, "width": 320, "height": 240,
        })
        return gen

    gen = _text_payload(_run(_with_session(go, env)))
    assert gen["ok"], gen
    assert gen["clips_placed"] == 1
    assert abs(gen["duration_s"] - 4.0) < 0.05
    assert gen["registered"] is True
    draft_dir = Path(gen["draft_path"])
    assert (draft_dir / "Timelines" / "project.json").is_file()
    meta = json.loads((root / "root_meta_info.json").read_text(encoding="utf-8"))
    assert any(e["draft_name"] == "e2e剪映草稿"
               for e in meta["all_draft_store"])

    async def go2(session):
        rd = await session.call_tool("capcut_read_draft",
                                     {"draft": "e2e剪映草稿"})
        ls = await session.call_tool("capcut_list_drafts", {})
        return rd, ls

    rd, ls = _run(_with_session(go2, env))
    rd = _text_payload(rd)
    assert rd["format"] == "new"
    assert abs(rd["duration_s"] - 4.0) < 0.05
    assert len(rd["clips"]) == 1
    c = rd["clips"][0]
    assert c["media_path"].endswith("sample.mp4")
    assert abs(c["source_in_s"] - 2.0) < 0.001
    assert abs(c["timeline_start_s"]) < 0.001
    ls = _text_payload(ls)
    assert len(ls["drafts"]) == 1
    assert ls["drafts"][0]["name"] == "e2e剪映草稿"


def test_nle_generate_rejects_missing_media(mcp_env, tmp_path):
    """两个生成工具对不存在的素材都要明确报错。"""

    async def go(session):
        r1 = await session.call_tool("fcp_generate_project", {
            "clips": [{"video": str(tmp_path / "nope.mp4"), "start": 0, "end": 1}],
            "project_name": "x", "dry_run": True,
        })
        r2 = await session.call_tool("capcut_generate_draft", {
            "name": "x",
            "clips": [{"video": str(tmp_path / "nope.mp4"), "start": 0, "end": 1}],
        })
        return r1, r2

    r1, r2 = _run(_with_session(go, mcp_env))
    assert r1.isError or "ok" in str(r1.content) and '"ok": false' in str(r1.content)
    assert r2.isError or '"ok": false' in str(r2.content)
