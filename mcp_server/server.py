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
from mcp.types import ToolAnnotations

from backend.config import config
from backend.services.ai_analyzer import AIAnalyzer
from backend.services.frame_pipeline import analyze_frames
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
        "注意: video_analyze 的耗时与帧数成正比（本地 VLM 逐帧推理，"
        "并发数 analysis.max_concurrency，中断后自动从检查点续跑），"
        "长视频建议先用较小的 max_frames 做快速分析。"
    ),
)


class ClipRange(BaseModel):
    """要剪辑的片段: start/end 单位秒。"""
    start: float
    end: float
    title: str = "片段"


class NleClip(BaseModel):
    """NLE 工程片段: 素材文件 + 素材内截取范围（秒）。

    video 可以是素材文件路径或视频库中的 video_id（按 stem 解析）。
    start/end 缺省为素材开头/结尾。
    """
    video: str
    start: float = 0
    end: float = 0
    name: str = ""


def _analyzer(model: str = "") -> AIAnalyzer:
    """构造 AI 分析器。model 空 = 用 config.yaml；换端点走 LM_STUDIO_URL 环境变量。"""
    return AIAnalyzer(
        base_url=config.lm_studio.base_url,
        api_key=config.lm_studio.api_key,
        model=model or config.lm_studio.model,
        timeout=config.lm_studio.timeout,
    )


def _ann(read_only: bool, open_world: bool) -> ToolAnnotations:
    """MCP ToolAnnotations（OpenAI 目录等要求工具显式声明行为语义）。

    destructiveHint 恒为 False：本项目所有工具都非破坏性——只新增文件/草稿、
    绝不覆盖或删除用户数据（同名自动加后缀或直接报错）。唯一的删除动作是
    video_analyze 清理自己产生的临时 checkpoint、抽帧类工具清理临时帧文件，
    均为用完即弃的中间产物，不构成破坏性更新。
    idempotentHint = read_only：只读工具重复调用无副作用；写入工具（导入/分析/
    导出/生成工程/生成草稿）重复调用会产生新文件或新草稿，不幂等。
    openWorldHint：仅调用/探测 LM Studio 后端的工具为 True。
    """
    return ToolAnnotations(
        readOnlyHint=read_only,
        destructiveHint=False,
        idempotentHint=read_only,
        openWorldHint=open_world,
    )


@mcp.tool(annotations=_ann(True, False))
async def video_list() -> dict:
    """列出视频库（data/uploads，含子文件夹）中的所有视频。

    每个视频返回: id（后续工具的引用键）、文件名、路径、大小、时长、分辨率、帧率、
    是否已分析（has_analysis）、已导出剪辑数（clip_count）。
    """
    videos = library.list_videos()
    return {"total": len(videos), "videos": videos, "upload_dir": str(library.resolve_upload_dir())}


@mcp.tool(annotations=_ann(True, False))
async def video_probe(video: str) -> dict:
    """探测视频元数据（时长/分辨率/帧率/编码/大小）。

    video: 视频库中的 video_id（见 video_list），或直接的文件路径。
    """
    path = library.resolve_video(video)
    return library.probe_video(path)


@mcp.tool(annotations=_ann(False, False))
async def video_import(source: str, folder: str = "") -> dict:
    """把视频库外的文件复制进视频库（源文件保持不动），返回 video_id。

    source: 本地文件路径。folder: 库内子目录（可选，如 "旅游/2026"）。
    同名文件自动加随机后缀，不覆盖。
    """
    dest = library.import_video(source, folder or None)
    return {"video_id": dest.stem, "path": str(dest), "size_bytes": dest.stat().st_size}


@mcp.tool(annotations=_ann(False, True))
async def video_analyze(
    video: str,
    frame_interval: int = 0,
    max_frames: int = 0,
    custom_prompt: str = "",
    force: bool = False,
    model: str = "",
) -> dict:
    """AI 逐帧分析视频: 抽帧 → VLM 逐帧画面描述 → 生成综合报告。

    video: video_id 或文件路径（路径引用时结果也写在该文件同目录）。
    frame_interval: 抽帧间隔秒数，0=用配置默认（1 秒）。
    max_frames: 最大帧数，0=用配置默认（600，约 10 分钟视频）；长视频建议调小快速分析。
    custom_prompt: 自定义逐帧分析提示词（默认中文详细描述画面）。
    force: 已存在分析缓存时是否强制重跑（默认 false，直接返回缓存，省时省算力）。
    model: 覆盖 config.yaml 的模型名（BYO 视觉端点：LM Studio 多模型按任务挑；
           指向云端 OpenAI 兼容 API 属用户显式选择，需先设 LM_STUDIO_URL 环境变量）。

    返回: 视频元数据、成功/失败帧数、综合摘要、报告文件路径、逐帧描述（截断到 200 字/条）。
    失败处理: LM Studio 不可达时快速报错；个别帧失败不中断，计入 failed 并在描述中标记。
    中断续跑: 逐帧分析并发执行（analysis.max_concurrency）且逐帧写检查点，
    中途超时/崩溃后再次调用自动从第一个未完成帧续跑，不从头重来。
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

    analyzer = _analyzer(model=model)
    conn = await analyzer.test_connection()
    if not conn.get("connected"):
        raise RuntimeError(
            f"LM Studio 不可达（{config.lm_studio.base_url}）: {conn.get('error', '未知错误')}。"
            "请先启动 LM Studio 并加载视觉多模态模型（如 LLaVA / Qwen2-VL），或用 ai_backend_check 诊断。"
            "不想用本地 VLM？可改用 video_show_frames 让 agent 直接看帧出概况。"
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

    def _prompt_for(minutes: int, seconds: int) -> str:
        if custom_prompt:
            return custom_prompt
        return (
            f"请详细描述这张视频截图的内容。时间戳: {minutes}分{seconds}秒。"
            "请描述：画面中的场景、人物/物体、动作、光线、色调、构图，"
            "以及任何值得注意的细节。用中文回答。"
        )

    # 并发逐帧分析 + checkpoint（中断后再次调用自动从第一个未完成帧续跑）
    frame_descriptions = await analyze_frames(
        analyzer,
        frame_paths,
        frame_interval=interval,
        prompt_for=_prompt_for,
        max_concurrency=config.analysis.max_concurrency,
        checkpoint_path=path.parent / f"{path.stem}_analysis.ckpt.json",
        prompt_key=f"custom|{custom_prompt}" if custom_prompt else "default",
    )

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
    # 报告已落盘 → 删除本次分析自己的临时 checkpoint（中间产物，非用户数据）。
    # 报告写失败时执行不到这行，checkpoint 保留以便下次续跑；工具注解
    # destructiveHint=False 即涵盖此清理（只删自己产生的临时文件）。
    (path.parent / f"{path.stem}_analysis.ckpt.json").unlink(missing_ok=True)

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


@mcp.tool(annotations=_ann(True, True))
async def video_suggest_highlights(video: str, count: int = 0, custom_prompt: str = "", model: str = "") -> dict:
    """让 AI 基于已有分析结果推荐精彩片段（时间段 + 标题）。

    前置: 该视频必须已 video_analyze（没有缓存会报错提示先分析）。
    count: 期望片段数（0=自动 5~8 个）。
    custom_prompt: 自定义选片标准（默认: 场景变化明显、内容丰富、画面精彩、有故事性）。
    model: 覆盖 config.yaml 的模型名（LM Studio 加载多个模型时按任务挑，如用纯文本模型选片更快）；空=用配置。

    长视频自动分级汇总: 帧描述超限时先按时间段分块压缩成场景级描述再选片，
    中间内容不丢失（scene_list 返回压缩后的场景列表供核对）。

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

    from mcp_server.highlight_selection import select_highlights
    analyzer = _analyzer(model=model)
    try:
        sel = await select_highlights(
            analyzer, valid_frames, duration,
            count=count, custom_prompt=custom_prompt,
        )
    except Exception as e:
        raise RuntimeError(f"AI 剪辑建议失败: {e}")

    result = {
        "video_id": path.stem,
        "duration": duration,
        "clips": sel["clips"],
        "total": len(sel["clips"]),
        "ai_response": sel["ai_response"],
        "stages": sel["stages"],
        "chunks": sel["chunks"],
    }
    if sel["scene_list"]:
        result["scene_list"] = sel["scene_list"]
    if not sel["clips"]:
        result["warning"] = "AI 回复中没解析出有效时间段，可看 ai_response 原文，或换 custom_prompt 重试。"
    return result


@mcp.tool(annotations=_ann(False, False))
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


@mcp.tool(annotations=_ann(True, False))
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


async def _clip_target(video: str, clip: str) -> tuple[Path, Path]:
    """解析 clip 参数 → (源视频, clip 文件)，校验 clip 必须在该视频的剪辑目录下。"""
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
    return path, target


async def _extract_frame(src: Path, at: float, out: Path, scale_w: int) -> None:
    """抽一帧到 out（宽 scale_w，高度等比），失败抛 RuntimeError。

    -ss 前置（输入 seek）：ffmpeg 默认 accurate_seek，从最近关键帧解码到
    目标点，对本地常规容器（mp4/mov/mkv）是帧精确且快的。
    """
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-ss", f"{at:.3f}", "-i", str(src),
        "-frames:v", "1", "-vf", f"scale={scale_w}:-2,format=yuvj420p",
        "-q:v", "4", "-y", str(out),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(f"抽帧失败 @ {at:.1f}s: {stderr.decode(errors='replace')[:300]}")


@mcp.tool(annotations=_ann(True, False))
async def video_clip_preview(video: str, clip: str, at_seconds: float = -1,
                             sheet: bool = False, samples: int = 6) -> list:
    """从已导出的剪辑片段抽帧返回图片，供 agent 目检成片效果。

    video: video_id。clip: 剪辑文件名（见 video_list_clips）或库内路径。
    sheet=False（默认）: 抽一帧，at_seconds 指定时刻（默认片段 1/3 处）。
    sheet=True: 均匀抽 samples 帧（默认 6，2~12）拼成一张接触印相纸，
    一次核对起止边界与整体内容——核对生成草稿的全套片段时比逐帧省 token。
    返回文字说明（含每格时间戳）+ 图片。
    """
    import math
    import shutil
    import tempfile

    path, target = await _clip_target(video, clip)
    dur = library.probe_video(target)["duration_seconds"]

    if not sheet:
        at = at_seconds if at_seconds >= 0 else min(max(dur / 3, 0.1), max(dur - 0.1, 0.1))
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            await _extract_frame(target, at, Path(tmp_path), 640)
            raw = Path(tmp_path).read_bytes()
        finally:
            Path(tmp_path).unlink(missing_ok=True)
        note = f"[{path.stem}] {target.name} @ {at:.1f}s（片段时长 {dur:.1f}s）"
        return [
            {"type": "text", "text": note},
            Image(data=raw, format="jpeg"),
        ]

    samples = max(2, min(12, int(samples)))
    # 采样点取每格中点（i+0.5）/N：避开首尾黑帧；末端钳制防 seek 越过 EOF
    times = [min(max(dur * (i + 0.5) / samples, 0.05), max(dur - 0.2, 0.05))
             for i in range(samples)]
    cols = 2 if samples <= 3 else (4 if samples >= 10 else 3)
    rows = math.ceil(samples / cols)

    tmpdir = Path(tempfile.mkdtemp(prefix="va_clip_"))
    try:
        for i, t in enumerate(times):
            await _extract_frame(target, t, tmpdir / f"f{i:03d}.jpg", 400)
        sheet_path = tmpdir / "sheet.jpg"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-start_number", "0",
            "-i", str(tmpdir / "f%03d.jpg"),
            "-filter_complex", f"tile={cols}x{rows}:padding=6:color=white",
            "-frames:v", "1", "-y", str(sheet_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        if proc.returncode != 0 or not sheet_path.is_file():
            raise RuntimeError(f"拼图失败: {stderr.decode(errors='replace')[:300]}")
        raw = sheet_path.read_bytes()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    note = (
        f"[{path.stem}] {target.name}（片段时长 {dur:.1f}s）接触印相纸：{cols}x{rows} 格，"
        f"自左向右、自上而下均匀取样\n"
        + "  ".join(f"图{i + 1}={t:.1f}s" for i, t in enumerate(times))
        + "\n起点应是片段开头画面、末格应接近片段结尾；与预期不符说明片段内容有问题。"
    )
    return [
        {"type": "text", "text": note},
        Image(data=raw, format="jpeg"),
    ]


@mcp.tool(annotations=_ann(True, False))
async def video_show_frames(video: str, start: float = 0, end: float = 0, count: int = 12, max_side: int = 768) -> list:
    """均匀抽帧返回图片，让 agent 用自己的视觉能力直接"看"视频出概况——不依赖 LM Studio。

    video: video_id 或文件路径。
    start/end: 时间段（秒）；end=0 表示整片。
    count: 抽帧数（默认 12，1~48；10 分钟视频 12 帧≈50 秒一帧的粗览）。
    max_side: 返回图片最大边长（像素，默认 768，控制 token 开销）。

    返回: 文字说明（含每帧时间戳）+ 按时间顺序的 N 张图片。
    多模态 agent 工作流: 看分镜图出概况/挑精彩段落 → video_cut / capcut_generate_draft /
    fcp_generate_project 直接出工程。想密看某段：带 start/end 再调一次即可。
    """
    path = library.resolve_video(video)
    info = library.probe_video(path)
    duration = info.get("duration_seconds") or 0
    if duration <= 0:
        raise ValueError(f"无法获取视频时长: {path}")

    count = max(1, min(48, int(count)))
    max_side = max(128, min(1568, int(max_side)))
    if end <= 0:
        end = duration
    if start < 0:
        start = 0
    if start >= end - 0.1:
        raise ValueError(f"时间段无效: start={start}s >= end={end}s（视频时长 {duration:.1f}s）")
    end = min(end, duration)

    if count == 1:
        times = [(start + end) / 2]
    else:
        times = [start + (end - start) * i / (count - 1) for i in range(count)]
    # 末端钳制 0.2s：seek 越过最后一帧时 ffmpeg 会 rc=0 但什么都不写（EOF 边界不可靠）
    times = [min(t, max(0.0, duration - 0.2)) for t in times]

    import tempfile
    note_lines = [
        f"[{path.stem}] 时长 {duration:.0f}s（{info.get('resolution', '?')} @ {info.get('fps', '?')}fps）"
        f"，区间 {start:.0f}~{end:.0f}s 均匀抽 {count} 帧",
        "  ".join(f"图{i + 1}={int(t // 60)}:{int(t % 60):02d}" for i, t in enumerate(times)),
        "想密看某段: 带 start/end 再调一次（如 start=180, end=240, count=12）。",
    ]

    # format=yuvj420p: 部分视频末帧的色度范围元数据缺失，mjpeg 编码器按严格标准会拒收
    scale = (f"scale='if(gt(iw,{max_side}),{max_side},iw)':'if(gt(ih,{max_side}),{max_side},ih)',"
             "format=yuvj420p")
    contents: list = [{"type": "text", "text": "\n".join(note_lines)}]
    tmpdir = Path(tempfile.mkdtemp(prefix="va_show_"))
    try:
        for i, t in enumerate(times):
            out = tmpdir / f"f{i}.jpg"
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
                "-frames:v", "1", "-vf", scale, "-q:v", "4", "-y", str(out),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
            if proc.returncode != 0 or not out.is_file():
                raise RuntimeError(f"第 {i + 1} 帧抽帧失败 @ {t:.1f}s: {stderr.decode(errors='replace')[:200]}")
            contents.append(Image(data=out.read_bytes(), format="jpeg"))
    finally:
        import shutil as _shutil
        _shutil.rmtree(tmpdir, ignore_errors=True)
    return contents


@mcp.tool(annotations=_ann(True, True))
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
        if not result["vision"].get("vision_supported"):
            result["hint"] = (
                "当前加载的是纯文本模型。三条出路：① 换视觉多模态模型（LLaVA / Qwen2-VL / Gemma 系）；"
                "② 用 video_show_frames 让 agent 直接看帧出概况（不需要 LM Studio）；"
                "③ 给 video_analyze 传 model 参数指定别的视觉端点。"
            )
    else:
        result["error"] = conn.get("error")
        result["hint"] = (
            "启动 LM Studio 并加载视觉多模态模型（如 LLaVA / Qwen2-VL），Server 端口 1234；"
            "或不依赖 LM Studio：用 video_show_frames 让 agent 直接看帧。"
        )
    return result


async def _bin_version(name: str) -> tuple[bool, str]:
    """探测可执行文件 → (是否可用, 版本首行/错误说明)。"""
    import shutil
    if shutil.which(name) is None:
        return False, "不在 PATH 中"
    try:
        proc = await asyncio.create_subprocess_exec(
            name, "-version",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        first = out.decode(errors="replace").strip().splitlines()
        return proc.returncode == 0, (first[0][:80] if first else f"exit={proc.returncode}")
    except Exception as exc:  # noqa: BLE001
        return False, f"探测失败: {exc}"


@mcp.tool(annotations=_ann(True, True))
async def system_doctor() -> dict:
    """系统体检：一次查全 ffmpeg / 视频库 / LM Studio / 剪映 / FCP / 素材目录。

    新环境部署或任何工具报「缺依赖」时先调它：每项能力给状态 + 修复指引（report 字段）。
    纯只读探测，不安装任何东西。
    """
    import os
    from mcp_server.fcp_xml import find_fcpxml_dtd
    from mcp_server.jianying import crypto_status, drafts_root, media_dir

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, fix: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail, "fix": fix})

    add("platform", True, f"{sys.platform} / Python {sys.version.split()[0]}")

    for tool in ("ffmpeg", "ffprobe"):
        ok, detail = await _bin_version(tool)
        add(tool, ok, detail,
            "" if ok else "macOS: brew install ffmpeg / Windows: winget install Gyan.FFmpeg / "
                          "Linux: apt install ffmpeg")

    try:
        up = library.resolve_upload_dir()
        vids = library.list_videos()
        add("video_library", up.is_dir(),
            f"{up}（{len(vids)} 个视频）",
            "" if up.is_dir() else "创建目录后用 video_import 导入视频")
    except Exception as exc:  # noqa: BLE001
        add("video_library", False, f"探测失败: {exc}"[:200])

    try:
        conn = await _analyzer().test_connection()
        if conn.get("connected"):
            add("lm_studio", True, f"已连接，模型 {conn.get('model')}")
        else:
            add("lm_studio", False, str(conn.get("error", "不可达"))[:200],
                "启动 LM Studio 并加载视觉多模态模型；或改用 video_show_frames（不依赖 LM Studio）")
    except Exception as exc:  # noqa: BLE001
        add("lm_studio", False, f"探测失败: {exc}"[:200])

    try:
        st = crypto_status()
        dr = drafts_root()
        drafts = sorted(p.name for p in dr.iterdir() if p.is_dir()) if dr.is_dir() else []
        if st["backend"] in ("dylib", "dll"):
            add("jianying", True,
                f"backend={st['backend']}，app 加密器就绪；草稿根 {dr}（{len(drafts)} 个草稿）",
                "" if drafts else "还没有真实草稿：在剪映里新建一个草稿（写入时的 donor 模板）")
        elif sys.platform in ("darwin", "win32"):
            fix = ("macOS: 安装剪映 Pro" if sys.platform == "darwin"
                   else "Windows: 安装剪映专业版后设置 JY_INSTALL_DIR（含 videoeditor.dll 的安装目录）")
            add("jianying", False,
                f"未检测到剪映（草稿根{'存在' if dr.is_dir() else '不存在'}）", fix)
        else:
            add("jianying", False, "Linux 无剪映桌面版", "capcut_* 工具不可用")
    except Exception as exc:  # noqa: BLE001
        add("jianying", False, f"探测失败: {exc}"[:200])

    try:
        dtd = find_fcpxml_dtd("1.14")
        add("fcp_xml", dtd is not None,
            str(dtd) if dtd else "未找到 FCPXML DTD",
            "" if dtd else "fcp_* 推送工具需要安装 Final Cut Pro（Mac 独占产品）")
    except Exception as exc:  # noqa: BLE001
        add("fcp_xml", False, f"探测失败: {exc}"[:200])

    try:
        md = media_dir()
        ok = md.parent.is_dir() and os.access(md.parent, os.W_OK)
        add("media_dir", ok, str(md), "" if ok else f"父目录不可写，无法自动建目录: {md}")
    except Exception as exc:  # noqa: BLE001
        add("media_dir", False, f"探测失败: {exc}"[:200])

    ok_count = sum(1 for c in checks if c["ok"])
    lines = [f"体检: {ok_count}/{len(checks)} 项通过"]
    for c in checks:
        mark = "✓" if c["ok"] else "✗"
        line = f"{mark} {c['name']}: {c['detail']}"
        if not c["ok"] and c["fix"]:
            line += f" → {c['fix']}"
        lines.append(line)
    return {"ok": ok_count == len(checks), "checks": checks, "report": "\n".join(lines)}


# ======================================================================
# NLE 工程读写：AI 剪辑只产出工程文件，不渲染最终视频
# ======================================================================

from mcp_server import fcp_xml, fcp_live, jianying  # noqa: E402


def _parse_resolution(res: str | None) -> tuple[int, int]:
    """'1920x1080' → (1920, 1080)；解析失败回退默认 1080p。"""
    if res and "x" in res:
        try:
            w, h = res.lower().split("x", 1)
            return int(w), int(h)
        except ValueError:
            pass
    return 1920, 1080


@mcp.tool(annotations=_ann(True, False))
async def fcp_list_libraries(roots: list[str] = []) -> dict:
    """扫描磁盘上的 Final Cut Pro 库（.fcpbundle），列出事件与项目。

    不依赖 FCP 运行、不需要任何授权。roots 缺省扫 ~/Movies、~/Desktop、~/Documents。
    """
    return {"libraries": fcp_live.list_fcp_libraries(roots or None)}


@mcp.tool(annotations=_ann(True, False))
async def fcp_read_project(xml_path: str) -> dict:
    """解析 FCP 导出的 FCPXML 工程文件 → 归一化时间线。

    用法: 在 FCP 里 文件→导出→XML，然后传该 .fcpxml 路径。
    返回 clips: 每个片段的素材路径 + 源 in/out + 时间线位置（秒）。
    可与 video_suggest_highlights 组合: 读工程拿素材 → 分析 → 重新生成。
    """
    from mcp_server.fcp_xml import parse_fcpxml
    return parse_fcpxml(xml_path)


@mcp.tool(annotations=_ann(False, False))
async def fcp_generate_project(
    clips: list[NleClip],
    project_name: str,
    event_name: str = "AI 自动剪辑",
    library_path: str = "",
    fps: float = 0,
    width: int = 0,
    height: int = 0,
    copy_assets: bool = True,
    dry_run: bool = False,
    wait_timeout: float = 90,
) -> dict:
    """【FCP 回写核心】把选好的片段生成为 Final Cut Pro 工程（只产工程，不渲染视频）。

    clips: [{video: 素材文件路径, start: 素材内起点秒, end: 素材内终点秒, name?: 片段名}]
    按给定顺序拼成一条时间线。fps/width/height 缺省从第一个素材 ffprobe 探测。
    library_path: 目标库路径（如 ~/Movies/AI剪辑.fcpbundle；不存在则 FCP 自动创建）。
    copy_assets: true=FCP 把素材复制进库（默认，源文件可移动）；false=原地链接。
    dry_run: true 只生成 FCPXML 文件不推送。
    推送走 Launch Services（open -b com.apple.FinalCutApp），导入后轮询磁盘验证。
    """
    from mcp_server.fcp_xml import FcpxmlBuilder, validate_fcpxml
    from mcp_server.fcp_live import fcp_available, push_fcpxml
    from mcp_server.library import resolve_video
    import tempfile

    ok, why = fcp_available()
    if not ok and not dry_run:
        return {"ok": False, "error": why}

    # 第一个素材探测画布参数
    probe = None
    for c in clips:
        v = resolve_video(c.video)
        if v is not None:
            probe = v
            break
    if probe is None:
        return {"ok": False, "error": f"找不到素材: {clips[0].video if clips else ''}"}
    info = library.probe_video(probe)
    fps = fps or info.get("fps") or 25
    if width == 0 or height == 0:
        w, h = _parse_resolution(info.get("resolution"))
        width = width or w
        height = height or h

    b = FcpxmlBuilder(fps=fps, width=width, height=height)
    offset = 0.0
    placed = []
    for c in clips:
        v = resolve_video(c.video)
        if v is None:
            return {"ok": False, "error": f"素材不存在: {c.video}"}
        vinfo = library.probe_video(v)
        dur_media = vinfo.get("duration_seconds") or 0
        start = max(0.0, c.start or 0)
        end = c.end or dur_media
        if end > dur_media + 0.5:
            end = dur_media
        if end <= start:
            return {"ok": False,
                    "error": f"片段 {c.name or v.name}: start={start} >= end={end}"}
        aid = b.add_asset(v, duration=dur_media)
        b.add_clip(aid, offset=offset, start=start, duration=end - start,
                   name=c.name or v.name)
        placed.append({"name": c.name or v.name, "media": str(v),
                       "in": start, "out": end, "at": offset})
        offset += end - start
    if not placed:
        return {"ok": False, "error": "clips 为空"}

    xml = b.build(event_name=event_name, project_name=project_name,
                  library_location=library_path or None, copy_assets=copy_assets)
    ok_v, vmsg = validate_fcpxml(xml)
    if not ok_v:
        return {"ok": False, "error": f"FCPXML 未通过官方 DTD 校验:\n{vmsg}"}

    out_dir = Path(tempfile.gettempdir()) / "video-analyzer-fcp"
    out_dir.mkdir(exist_ok=True)
    fcpxml_path = out_dir / f"{project_name}.fcpxml"
    fcpxml_path.write_text(xml, encoding="utf-8")
    result = {"ok": True, "fcpxml": str(fcpxml_path),
              "dtd_validation": vmsg, "clips_placed": len(placed),
              "timeline_duration_s": round(offset, 3), "clips": placed}
    if dry_run:
        result["dry_run"] = True
        return result

    push = fcp_live.push_fcpxml(fcpxml_path, wait_timeout=wait_timeout)
    result["push"] = push
    result["ok"] = push.get("verified", False)
    if push.get("verified"):
        result["library"] = push.get("library")
        result["hint"] = f"已导入 FCP: 库 {push.get('library')} / 事件 {event_name} / 工程 {project_name}"
    else:
        result["hint"] = push.get("reason", "导入未确认")
    return result


@mcp.tool(annotations=_ann(True, False))
async def capcut_list_drafts() -> dict:
    """列出本机剪映的草稿，含时长/轨道/片段数。
    macOS: ~/Movies/JianyingPro；Windows: %LOCALAPPDATA%\\JianyingPro（均需已安装剪映）。"""
    return {"drafts": jianying.list_drafts()}


@mcp.tool(annotations=_ann(True, False))
async def capcut_read_draft(draft: str) -> dict:
    """读取剪映草稿（名称或路径）→ 归一化时间线。

    返回 clips: 每个片段的素材路径 + 源 in/out + 时间线位置（秒）。
    与 fcp_read_project 输出结构一致，AI 可统一处理两种 NLE。
    """
    from mcp_server.jianying import read_draft
    return read_draft(draft)


@mcp.tool(annotations=_ann(False, False))
async def capcut_generate_draft(
    name: str,
    clips: list[NleClip],
    fps: float = 30,
    width: int = 1920,
    height: int = 1080,
    cover_image: str = "",
) -> dict:
    """【剪映回写核心】把选好的片段生成为新的剪映 Pro 草稿（只产草稿，不渲染视频）。

    clips: [{video: 素材文件路径, start: 素材内起点秒, end: 素材内终点秒, name?: 片段名}]
    按顺序拼成主轨。草稿直接写入剪映草稿目录并登记注册表，打开剪映即可见
    （草稿加密文件由剪映 app 自带的加密器重新加密）。
    macOS 剪映是沙盒应用：素材不在 ~/Movies 时自动复制到 ~/Movies/JianYing-AI-素材/；
    Windows 无沙盒限制。需已安装剪映（macOS 剪映 Pro / Windows 剪映专业版，
    Windows 可设 JY_INSTALL_DIR 指安装目录）。cover_image: 可选封面图路径。
    """
    from mcp_server.library import resolve_video
    import tempfile

    norm = []
    for c in clips:
        v = resolve_video(c.video)
        if v is None:
            return {"ok": False, "error": f"素材不存在: {c.video}"}
        vinfo = library.probe_video(v)
        dur_media = vinfo.get("duration_seconds") or 0
        start = max(0.0, c.start or 0)
        end = c.end or dur_media
        if end > dur_media + 0.5:
            end = dur_media
        if end <= start:
            return {"ok": False,
                    "error": f"片段 {c.name or v.name}: start={start} >= end={end}"}
        norm.append({"media_path": str(v), "in_s": start, "out_s": end,
                     "media_duration_s": dur_media})
    if not norm:
        return {"ok": False, "error": "clips 为空"}

    cover = None
    if not cover_image:
        first = norm[0]["media_path"]
        cover = Path(tempfile.gettempdir()) / f"capcut_cover_{Path(first).stem}.jpg"
        import subprocess
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", str(norm[0]["in_s"] + 0.1),
             "-i", first, "-frames:v", "1", "-vf", "scale=640:-2", str(cover)],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
        if r.returncode == 0:
            cover = str(cover)
        else:
            cover = None
    elif Path(cover_image).is_file():
        cover = cover_image

    from mcp_server.jianying import generate_draft
    r = generate_draft(name=name, clips=norm, fps=fps, width=width,
                       height=height, cover_image=cover)
    r["ok"] = True
    r["hint"] = f"草稿已生成: {r['draft_path']}（打开剪映 Pro 查看；草稿 JSON 为非官方格式，请以 app 打开为准）"
    return r
