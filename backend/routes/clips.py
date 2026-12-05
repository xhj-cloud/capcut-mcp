"""
智能剪辑路由 - AI 识别精彩片段 + ffmpeg 裁剪导出
"""
import asyncio
import json
import shutil
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.config import config, ROOT_DIR
from backend.services.ai_analyzer import AIAnalyzer
from backend.services.video_editor import VideoEditor
from backend.routes.analysis import find_video_by_id

router = APIRouter()

CLIPS_DIR_NAME = "_clips"


class ClipSuggestion(BaseModel):
    start: float
    end: float
    title: str


class ClipRequest(BaseModel):
    video_id: str
    custom_prompt: Optional[str] = None


class ClipExtractRequest(BaseModel):
    video_id: str
    clips: list[ClipSuggestion]


def _get_clips_dir(video_id: str) -> Path:
    """获取视频的剪辑输出目录"""
    video = find_video_by_id(video_id)
    if not video:
        raise HTTPException(404, f"视频不存在: {video_id}")
    clips_dir = video.parent / CLIPS_DIR_NAME / video.stem
    clips_dir.mkdir(parents=True, exist_ok=True)
    return clips_dir


@router.post("/suggest")
async def suggest_clips(req: ClipRequest):
    """
    AI 分析帧描述，自动推荐可剪辑的精彩片段
    """
    video = find_video_by_id(req.video_id)
    if not video:
        raise HTTPException(404, f"视频不存在: {req.video_id}")

    # 读取已有的帧分析结果
    json_path = video.parent / f"{video.stem}_analysis.json"
    if not json_path.exists():
        raise HTTPException(400, "请先完成视频分析，才能使用智能剪辑功能")

    analysis = json.loads(json_path.read_text(encoding="utf-8"))
    frames = analysis.get("frame_descriptions", [])
    duration = analysis.get("analysis_info", {}).get("video", {}).get("duration", 0)

    if not frames:
        raise HTTPException(400, "分析数据为空，请重新分析视频")

    # 筛选成功分析的帧描述
    valid_frames = [
        f for f in frames
        if not f["description"].startswith("[分析失败]")
    ]
    if not valid_frames:
        raise HTTPException(400, "所有帧分析均失败，无法生成剪辑建议")

    # 构建 AI 提示词
    descriptions_text = "\n".join([
        f"[{f['timestamp_display']}] {f['description'][:200]}"
        for f in valid_frames
    ])

    # 截断上下文
    if len(descriptions_text) > 6000:
        descriptions_text = descriptions_text[:4000] + "\n...(中间省略)...\n" + descriptions_text[-2000:]

    prompt = req.custom_prompt or (
        f"视频总时长约 {int(duration)} 秒。请根据以上逐秒帧描述，识别出 {min(5, len(valid_frames) // 10)} 到 {min(8, len(valid_frames) // 6)} 个值得剪辑的精彩片段。\n\n"
        "选择标准：场景变化明显、内容丰富、画面精彩、有故事性的片段。\n\n"
        "请严格按照以下格式输出（每行一个片段）：\n"
        "[开始时间-结束时间] 片段标题\n\n"
        "时间格式为 分:秒，例如：\n"
        "[0:30-1:45] 城市航拍全景\n"
        "[2:10-3:20] 人物特写对话\n\n"
        "注意：开始时间和结束时间不能超过视频总时长，每个片段至少2秒。"
    )

    analyzer = AIAnalyzer(
        base_url=config.lm_studio.base_url,
        api_key=config.lm_studio.api_key,
        model=config.lm_studio.model,
        timeout=config.lm_studio.timeout,
    )

    # 调用 AI
    try:
        ai_response = await analyzer.client.chat.completions.create(
            model=await analyzer._get_available_model(),
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"以下是一个视频的逐秒帧描述：\n\n{descriptions_text}\n\n{prompt}"
                    ),
                }
            ],
            max_tokens=800,
            temperature=0.5,
        )
        ai_text = ai_response.choices[0].message.content.strip()
    except Exception as e:
        raise HTTPException(500, f"AI 剪辑建议失败: {e}")

    # 解析 AI 回复
    clips = VideoEditor.parse_clip_suggestions(ai_text, duration)

    return {
        "video_id": req.video_id,
        "duration": duration,
        "ai_response": ai_text,
        "clips": clips,
        "total": len(clips),
    }


@router.post("/extract")
async def extract_clips(req: ClipExtractRequest):
    """根据指定的片段列表裁剪视频"""
    video = find_video_by_id(req.video_id)
    if not video:
        raise HTTPException(404, f"视频不存在: {req.video_id}")

    clips_dir = _get_clips_dir(req.video_id)
    editor = VideoEditor(video, clips_dir)

    clips_data = [c.model_dump() for c in req.clips]
    results = await editor.extract_multiple_clips(clips_data)

    success_count = sum(1 for r in results if r["success"])
    return {
        "video_id": req.video_id,
        "output_dir": str(clips_dir),
        "clips": results,
        "success_count": success_count,
        "total": len(results),
    }


@router.get("/list/{video_id}")
async def list_clips(video_id: str):
    """列出已导出的剪辑片段"""
    video = find_video_by_id(video_id)
    if not video:
        raise HTTPException(404, f"视频不存在: {video_id}")

    clips_dir = video.parent / CLIPS_DIR_NAME / video.stem
    if not clips_dir.exists():
        return {"video_id": video_id, "clips": []}

    clips = []
    for f in sorted(clips_dir.glob("*.mp4")):
        stat = f.stat()
        # 尝试获取片段时长
        try:
            import subprocess
            result = subprocess.run([
                "ffprobe", "-v", "quiet", "-show_format",
                "-print_format", "json", str(f),
            ], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10)
            d = json.loads(result.stdout)
            dur = round(float(d.get("format", {}).get("duration", 0)), 1)
        except Exception:
            dur = 0

        clips.append({
            "filename": f.name,
            "size_bytes": stat.st_size,
            "duration_seconds": dur,
            "download_url": f"/api/clips/download/{video_id}/{f.name}",
        })

    return {"video_id": video_id, "output_dir": str(clips_dir), "clips": clips}


@router.get("/download/{video_id}/{filename}")
async def download_clip(video_id: str, filename: str):
    """下载剪辑片段"""
    from fastapi.responses import FileResponse

    video = find_video_by_id(video_id)
    if not video:
        raise HTTPException(404, "视频不存在")

    filepath = video.parent / CLIPS_DIR_NAME / video.stem / filename
    if not filepath.exists():
        raise HTTPException(404, "剪辑文件不存在")

    return FileResponse(str(filepath), media_type="video/mp4", filename=filename)


@router.delete("/{video_id}")
async def delete_all_clips(video_id: str):
    """删除视频的所有剪辑"""
    video = find_video_by_id(video_id)
    if not video:
        raise HTTPException(404, "视频不存在")

    clips_dir = video.parent / CLIPS_DIR_NAME / video.stem
    if clips_dir.exists():
        shutil.rmtree(clips_dir, ignore_errors=True)

    return {"success": True, "message": "剪辑已全部删除"}
