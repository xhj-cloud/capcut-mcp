"""
video-analyzer MCP 服务器
把「VLM 逐帧内容理解 → AI 高光选片 → ffmpeg 导出剪辑」暴露为 MCP 工具，
供 DSH / Claude Code 等 agent 直接调用。全部本地运行，视频不上传。

启动:  python -m mcp_server   (stdio)
"""
import asyncio
import json
import sys
from pathlib import Path

# 保证从任意 cwd 启动都能 import backend
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import BaseModel
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image

from backend.config import config
from backend.services.ai_analyzer import AIAnalyzer
from backend.services.report_generator import ReportGenerator
from backend.services.video_editor import VideoEditor
from backend.services.video_processor import VideoProcessor
from mcp_server import library

mcp = FastMCP(
    "video-analyzer",
    instructions=(
        "本地视频 AI 分析 + 智能剪辑工具集（VLM 逐帧理解 → AI 高光选片 → ffmpeg 导出），"
        "全部在本机运行，视频不上传。"
        "推荐工作流: video_list/video_probe 了解素材 → video_import 把库外文件入库 → "
        "video_analyze 逐帧 AI 分析（已有缓存时直接返回缓存，force=true 才重跑）→ "
        "video_suggest_highlights 让 AI 推荐精彩片段 → video_cut 导出片段 → "
        "video_clip_preview 抽帧目检成片。"
        "注意: video_analyze 的耗时与帧数成正比（本地 VLM 逐帧推理），"
        "长视频建议先用较小的 max_frames 做快速分析。"
    ),
)


class ClipRange(BaseModel):
    """要剪辑的片段: start/end 单位秒。"""
    start: float
    end: float
    title: str = "片段"


def _analyzer() -> AIAnalyzer:
    return AIAnalyzer(
        base_url=config.lm_studio.base_url,
        api_key=config.lm_studio.api_key,
        model=config.lm_studio.model,
        timeout=config.lm_studio.timeout,
    )


@mcp.tool()
async def video_list() -> dict:
    """列出视频库（data/uploads，含子文件夹）中的所有视频。

    每个视频返回: id（后续工具的引用键）、文件名、路径、大小、时长、分辨率、帧率、
    是否已分析（has_analysis）、已导出剪辑数（clip_count）。
    """
    videos = library.list_videos()
    return {"total": len(videos), "videos": videos, "upload_dir": str(library.resolve_upload_dir())}


@mcp.tool()
async def video_probe(video: str) -> dict:
    """探测视频元数据（时长/分辨率/帧率/编码/大小）。

    video: 视频库中的 video_id（见 video_list），或直接的文件路径。
    """
    path = library.resolve_video(video)
    return library.probe_video(path)


@mcp.tool()
async def video_import(source: str, folder: str = "") -> dict:
    """把视频库外的文件复制进视频库（源文件保持不动），返回 video_id。

    source: 本地文件路径。folder: 库内子目录（可选，如 "旅游/2026"）。
    同名文件自动加随机后缀，不覆盖。
    """
    dest = library.import_video(source, folder or None)
    return {"video_id": dest.stem, "path": str(dest), "size_bytes": dest.stat().st_size}


@mcp.tool()
async def video_analyze(
    video: str,
    frame_interval: int = 0,
    max_frames: int = 0,
    custom_prompt: str = "",
    force: bool = False,
) -> dict:
    """AI 逐帧分析视频: 抽帧 → VLM 逐帧画面描述 → 生成综合报告。

    video: video_id 或文件路径（路径引用时结果也写在该文件同目录）。
    frame_interval: 抽帧间隔秒数，0=用配置默认（1 秒）。
    max_frames: 最大帧数，0=用配置默认（600，约 10 分钟视频）；长视频建议调小快速分析。
    custom_prompt: 自定义逐帧分析提示词（默认中文详细描述画面）。
    force: 已存在分析缓存时是否强制重跑（默认 false，直接返回缓存，省时省算力）。

    返回: 视频元数据、成功/失败帧数、综合摘要、报告文件路径、逐帧描述（截断到 200 字/条）。
    失败处理: LM Studio 不可达时快速报错；个别帧失败不中断，计入 failed 并在描述中标记。
    """
    path = library.resolve_video(video)
    json_path, md_path = library.analysis_paths(path)

    if json_path.is_file() and not force:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        frames = data.get("frame_descriptions", [])
        ok = [f for f in frames if not f["description"].startswith("[分析失败]")]
        return {
            "video_id": path.stem,
            "path": str(path),
            "from_cache": True,
            "video": data.get("analysis_info", {}).get("video", {}),
            "summary": data.get("summary", ""),
            "frames_total": len(frames),
            "frames_ok": len(ok),
            "frames_failed": len(frames) - len(ok),
            "reports": [json_path.name, md_path.name] if md_path.is_file() else [json_path.name],
            "descriptions": [
                {"time": f["timestamp_display"], "text": f["description"][:200]}
                for f in frames
            ],
        }

    analyzer = _analyzer()
    conn = await analyzer.test_connection()
    if not conn.get("connected"):
        raise RuntimeError(
            f"LM Studio 不可达（{config.lm_studio.base_url}）: {conn.get('error', '未知错误')}。"
            "请先启动 LM Studio 并加载视觉多模态模型（如 LLaVA / Qwen2-VL），或用 ai_backend_check 诊断。"
        )

    interval = frame_interval or config.analysis.frame_interval
    limit = max_frames or config.analysis.max_frames

    processor = VideoProcessor(path, path.parent)
    frame_paths, video_meta = await processor.extract_frames(
        interval_seconds=interval, max_frames=limit,
        resize_to=config.analysis.resize_frame_to,
    )
    total_frames = len(frame_paths)
    if total_frames == 0:
        raise RuntimeError(f"未能从视频中提取到任何帧: {path}")

    if custom_prompt:
        prompt = custom_prompt
    else:
        prompt = (
            "请详细描述这张视频截图的内容。时间戳: {m}分{s}秒。"
            "请描述：画面中的场景、人物/物体、动作、光线、色调、构图，"
            "以及任何值得注意的细节。用中文回答。"
        )

    frame_descriptions = []
    for i, frame_path in enumerate(frame_paths):
        timestamp = i * interval
        minutes, seconds = int(timestamp // 60), int(timestamp % 60)
        try:
            description = await analyzer.analyze_frame(frame_path, prompt.format(m=minutes, s=seconds))
            status_desc = description
        except Exception as e:
            status_desc = f"[分析失败] {e}"
        frame_descriptions.append({
            "frame_index": i,
            "timestamp_seconds": timestamp,
            "timestamp_display": f"{minutes}:{seconds:02d}",
            "frame_path": str(frame_path.name),
            "description": status_desc,
        })
        await asyncio.sleep(0.5)  # 限速，避免打满本地 LLM

    ok = [f for f in frame_descriptions if not f["description"].startswith("[分析失败]")]

    final_prompt = custom_prompt or (
        "基于以上所有帧的描述，请总结这个视频的完整内容：\n"
        "1. 视频的主题和类型\n"
        "2. 关键场景和情节发展\n"
        "3. 主要人物/物体/元素\n"
        "4. 整体色调和风格\n"
        "5. 视频的亮点和特色\n"
        "请用中文生成一份结构清晰的视频分析报告。"
    )
    try:
        summary = await analyzer.generate_summary(frame_descriptions, final_prompt)
    except Exception as e:
        summary = f"[摘要生成失败] {e}（逐帧描述已保存，可重试或用 video_suggest_highlights）"

    generator = ReportGenerator()
    generator.save_reports(
        output_dir=path.parent,
        video_meta=video_meta,
        frame_descriptions=frame_descriptions,
        summary=summary,
        config={"frame_interval": interval, "model": analyzer.model_name},
    )

    return {
        "video_id": path.stem,
        "path": str(path),
        "from_cache": False,
        "video": video_meta,
        "summary": summary,
        "frames_total": total_frames,
        "frames_ok": len(ok),
        "frames_failed": total_frames - len(ok),
        "reports": [json_path.name, md_path.name],
        "descriptions": [
            {"time": f["timestamp_display"], "text": f["description"][:200]}
            for f in frame_descriptions
        ],
    }


@mcp.tool()
async def video_suggest_highlights(video: str, count: int = 0, custom_prompt: str = "") -> dict:
    """让 AI 基于已有分析结果推荐精彩片段（时间段 + 标题）。

    前置: 该视频必须已 video_analyze（没有缓存会报错提示先分析）。
    count: 期望片段数（0=按帧数自动，5~8 个）。
    custom_prompt: 自定义选片标准（默认: 场景变化明显、内容丰富、画面精彩、有故事性）。

    返回: clips=[{start, end, title}]（秒），以及 AI 原始回复 ai_response 供人工核对。
    拿到建议后直接传给 video_cut 导出。
    """
    path = library.resolve_video(video)
    json_path, _ = library.analysis_paths(path)
    if not json_path.is_file():
        raise ValueError(f"视频 {path.stem} 还没有分析结果，请先调用 video_analyze。")

    analysis = json.loads(json_path.read_text(encoding="utf-8"))
    frames = analysis.get("frame_descriptions", [])
    duration = analysis.get("analysis_info", {}).get("video", {}).get("duration", 0)

    valid_frames = [f for f in frames if not f["description"].startswith("[分析失败]")]
    if not valid_frames:
        raise ValueError(f"视频 {path.stem} 的所有帧分析都失败了，请重新 video_analyze（检查 LM Studio 是否加载了视觉模型）。")

    descriptions_text = "\n".join(
        f"[{f['timestamp_display']}] {f['description'][:200]}" for f in valid_frames
    )
    if len(descriptions_text) > 6000:
        descriptions_text = descriptions_text[:4000] + "\n...(中间省略)...\n" + descriptions_text[-2000:]

    if count and count > 0:
        range_text = f"正好 {count} 个"
    else:
        range_text = f"{min(5, len(valid_frames) // 10)} 到 {min(8, len(valid_frames) // 6)} 个"

    prompt = custom_prompt or (
        f"视频总时长约 {int(duration)} 秒。请根据以上逐秒帧描述，识别出 {range_text} 值得剪辑的精彩片段。\n\n"
        "选择标准：场景变化明显、内容丰富、画面精彩、有故事性的片段。\n\n"
        "请严格按照以下格式输出（每行一个片段）：\n"
        "[开始时间-结束时间] 片段标题\n\n"
        "时间格式为 分:秒，例如：\n"
        "[0:30-1:45] 城市航拍全景\n"
        "[2:10-3:20] 人物特写对话\n\n"
        "注意：开始时间和结束时间不能超过视频总时长，每个片段至少2秒。"
    )

    analyzer = _analyzer()
    try:
        ai_response = await analyzer.client.chat.completions.create(
            model=await analyzer._get_available_model(),
            messages=[{
                "role": "user",
                "content": f"以下是一个视频的逐秒帧描述：\n\n{descriptions_text}\n\n{prompt}",
            }],
            max_tokens=800,
            temperature=0.5,
        )
        ai_text = ai_response.choices[0].message.content.strip()
    except Exception as e:
        raise RuntimeError(f"AI 剪辑建议失败: {e}")

    clips = VideoEditor.parse_clip_suggestions(ai_text, duration)
    result = {
        "video_id": path.stem,
        "duration": duration,
        "clips": clips,
        "total": len(clips),
        "ai_response": ai_text,
    }
    if not clips:
        result["warning"] = "AI 回复中没解析出有效时间段，可看 ai_response 原文，或换 custom_prompt 重试。"
    return result


@mcp.tool()
async def video_cut(video: str, clips: list[ClipRange], fast: bool = False) -> dict:
    """按时间段从视频导出片段（ffmpeg）。

    video: video_id 或文件路径。
    clips: [{start, end, title}]，单位秒；建议直接用 video_suggest_highlights 的结果。
    fast: true=不重编码直接复制流（秒级完成，切点可能不准到关键帧）；
          false=重编码（精确切点，较慢，默认）。
    输出到 <视频同目录>/_clips/<video_id>/，同名自动加 _2/_3 后缀，绝不覆盖。

    返回每个片段: 输出路径、大小、实测时长。
    """
    path = library.resolve_video(video)
    duration = library.probe_video(path)["duration_seconds"]
    if duration <= 0:
        raise ValueError(f"无法获取视频时长: {path}")

    clips_dir = library.clips_dir_for(path)
    editor = VideoEditor(path, clips_dir)

    import re as _re

    results = []
    for i, c in enumerate(clips):
        title = (c.title or f"片段{i+1}").strip()
        if not (0 <= c.start < c.end):
            raise ValueError(f"片段 {i+1} 时间范围无效: {c.start}s - {c.end}s")
        if c.end > duration + 0.5:
            raise ValueError(f"片段 {i+1} 结束时间 {c.end}s 超过视频时长 {duration}s")
        # VideoEditor.extract_clip 内部固定写 clip 名 + ffmpeg -y，
        # 这里在调用前把已占用的名字让位（_2/_3...），保证绝不覆盖已有剪辑。
        safe_title = _re.sub(r'[\\/:*?"<>|]', '_', title)
        base_name = f"clip_{i+1:02d}_{safe_title}"
        name, n = base_name, 2
        while (clips_dir / f"{name}.mp4").exists():
            name = f"{base_name}_{n}"
            n += 1
        out = await editor.extract_clip(
            start_seconds=c.start, end_seconds=c.end,
            output_name=name, re_encode=not fast,
        )
        results.append({
            "start": c.start,
            "end": c.end,
            "title": title,
            "output": str(out),
            "size_bytes": out.stat().st_size,
        })

    return {
        "video_id": path.stem,
        "output_dir": str(clips_dir),
        "clips": results,
        "success_count": len(results),
        "total": len(results),
    }


@mcp.tool()
async def video_list_clips(video: str) -> dict:
    """列出某视频已导出的全部剪辑片段（文件名、大小、时长）。"""
    path = library.resolve_video(video)
    clips_dir = path.parent / library.CLIPS_DIR_NAME / path.stem
    if not clips_dir.is_dir():
        return {"video_id": path.stem, "clips": []}
    clips = []
    for f in sorted(clips_dir.glob("*.mp4")):
        try:
            dur = library.probe_video(f)["duration_seconds"]
        except Exception:
            dur = None
        clips.append({
            "filename": f.name,
            "path": str(f),
            "size_bytes": f.stat().st_size,
            "duration_seconds": dur,
        })
    return {"video_id": path.stem, "output_dir": str(clips_dir), "clips": clips}


@mcp.tool()
async def video_clip_preview(video: str, clip: str, at_seconds: float = -1) -> list:
    """从已导出的剪辑片段抽一帧返回图片，供 agent 目检成片效果。

    video: video_id。clip: 剪辑文件名（见 video_list_clips）或库内路径。
    at_seconds: 取该时刻的帧（默认取片段 1/3 处）。
    返回文字说明 + 图片。
    """
    path = library.resolve_video(video)
    clips_dir = path.parent / library.CLIPS_DIR_NAME / path.stem
    target = Path(clip)
    if not target.is_absolute():
        target = clips_dir / clip
    target = target.resolve()
    if not str(target).startswith(str(clips_dir.resolve())):
        raise ValueError(f"clip 必须是 {clips_dir} 下的文件: {clip}")
    if not target.is_file():
        raise ValueError(f"剪辑文件不存在: {clip}（先用 video_list_clips 查看）")

    dur = library.probe_video(target)["duration_seconds"]
    at = at_seconds if at_seconds >= 0 else min(max(dur / 3, 0.1), max(dur - 0.1, 0.1))

    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp_path = tmp.name
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-ss", str(at), "-i", str(target),
        "-frames:v", "1", "-q:v", "3", "-y", tmp_path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
    if proc.returncode != 0 or not Path(tmp_path).is_file():
        raise RuntimeError(f"抽帧失败: {stderr.decode(errors='replace')[:300]}")

    raw = Path(tmp_path).read_bytes()
    Path(tmp_path).unlink(missing_ok=True)
    note = f"[{path.stem}] {target.name} @ {at:.1f}s（片段时长 {dur}s）"
    return [
        {"type": "text", "text": note},
        Image(data=raw, format="jpeg"),
    ]


@mcp.tool()
async def ai_backend_check() -> dict:
    """诊断 AI 后端（LM Studio）: 连接状态 + 当前模型是否支持视觉识别。

    video_analyze 报错时先用它定位: LM Studio 没启动 / 没加载视觉多模态模型。
    """
    analyzer = _analyzer()
    conn = await analyzer.test_connection()
    result = {
        "base_url": config.lm_studio.base_url,
        "configured_model": config.lm_studio.model,
        "connected": conn.get("connected", False),
        "model": conn.get("model"),
    }
    if conn.get("connected"):
        result["vision"] = await analyzer.check_vision_capability()
    else:
        result["error"] = conn.get("error")
        result["hint"] = "启动 LM Studio 并加载视觉多模态模型（如 LLaVA / Qwen2-VL），Server 端口 1234。"
    return result
