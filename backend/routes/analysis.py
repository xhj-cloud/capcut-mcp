"""
视频分析路由
"""
import asyncio
import json
import shutil
import threading
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from backend.config import config, ROOT_DIR
from backend.services.video_processor import VideoProcessor
from backend.services.ai_analyzer import AIAnalyzer
from backend.services.report_generator import ReportGenerator

router = APIRouter()

# 全局分析任务追踪
_active_jobs: dict[str, dict] = {}
_active_tasks: dict[str, asyncio.Task] = {}  # 存储 asyncio Task 以便取消
_job_lock = threading.Lock()


class AnalysisRequest(BaseModel):
    video_id: str
    frame_interval: Optional[int] = None  # 覆盖配置中的帧间隔
    custom_prompt: Optional[str] = None    # 自定义分析提示词
    max_frames: Optional[int] = None       # 最大帧数


def resolve_upload_dir() -> Path:
    p = Path(config.paths.upload_dir)
    if not p.is_absolute():
        p = ROOT_DIR / p
    return p


def find_video_by_id(video_id: str) -> Optional[Path]:
    """递归查找视频文件（支持子文件夹；多个匹配时取路径字典序最小的，保证行为稳定）"""
    upload_dir = resolve_upload_dir()
    valid_ext = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".m4v", ".mpg", ".mpeg"}
    matches = [
        f for f in upload_dir.rglob("*")
        if f.is_file() and f.stem == video_id and f.suffix.lower() in valid_ext
    ]
    if not matches:
        return None
    return sorted(matches, key=lambda p: str(p))[0]


def resolve_report_dir(video_id: str) -> Path:
    """确定视频报告文件所在的目录。

    报告保存在视频同目录（见 run_analysis 的 output_dir = video_path.parent）。
    若视频文件已不存在（视频被删但报告残留），回退到整个上传库搜索。
    """
    video = find_video_by_id(video_id)
    if video:
        return video.parent
    return resolve_upload_dir()


async def run_analysis(video_path: Path, req: AnalysisRequest, output_dir: Path):
    """执行分析流程（在后台线程中运行）"""
    job_id = req.video_id

    def update_status(status: str, progress: float = 0, message: str = "", detail: dict = None):
        with _job_lock:
            if job_id in _active_jobs:
                _active_jobs[job_id].update({
                    "status": status,
                    "progress": progress,
                    "message": message,
                    "detail": detail or {},
                })

    try:
        update_status("extracting", 0, "正在提取视频帧...")

        # Step 1: 提取视频帧
        processor = VideoProcessor(video_path, output_dir)
        frame_interval = req.frame_interval or config.analysis.frame_interval
        max_frames = req.max_frames or config.analysis.max_frames

        frame_paths, video_meta = await processor.extract_frames(
            interval_seconds=frame_interval,
            max_frames=max_frames,
            resize_to=config.analysis.resize_frame_to,
        )

        total_frames = len(frame_paths)
        update_status("extracting", 10, f"已提取 {total_frames} 帧")

        if total_frames == 0:
            update_status("error", 0, "未能提取到任何视频帧")
            return

        # Step 2: AI 分析每一帧
        analyzer = AIAnalyzer(
            base_url=config.lm_studio.base_url,
            api_key=config.lm_studio.api_key,
            model=config.lm_studio.model,
            timeout=config.lm_studio.timeout,
        )

        frame_descriptions = []
        for i, frame_path in enumerate(frame_paths):
            timestamp = i * frame_interval
            minutes = int(timestamp // 60)
            seconds = int(timestamp % 60)
            # 进度先于 try 赋值，确保第一帧失败时 except 分支不会 NameError
            progress = 10 + (i + 1) / total_frames * 60  # 10% ~ 70%

            # 构建提示词
            if req.custom_prompt:
                prompt = req.custom_prompt
            else:
                prompt = (
                    f"请详细描述这张视频截图的内容。时间戳: {minutes}分{seconds}秒。"
                    f"请描述：画面中的场景、人物/物体、动作、光线、色调、构图，"
                    f"以及任何值得注意的细节。用中文回答。"
                )

            try:
                description = await analyzer.analyze_frame(frame_path, prompt)
                frame_descriptions.append({
                    "frame_index": i,
                    "timestamp_seconds": i * frame_interval,
                    "timestamp_display": f"{minutes}:{seconds:02d}",
                    "frame_path": str(frame_path.name),
                    "description": description,
                })

                update_status(
                    "analyzing", progress,
                    f"正在分析第 {i+1}/{total_frames} 帧 ({minutes}:{seconds:02d})",
                )

                # 避免请求过快
                await asyncio.sleep(0.5)

            except Exception as e:
                frame_descriptions.append({
                    "frame_index": i,
                    "timestamp_seconds": i * frame_interval,
                    "timestamp_display": f"{minutes}:{seconds:02d}",
                    "frame_path": str(frame_path.name),
                    "description": f"[分析失败] {str(e)}",
                })
                update_status(
                    "analyzing", progress,
                    f"第 {i+1} 帧分析失败: {e}",
                )

        # Step 3: 生成综合报告
        update_status("summarizing", 75, "正在生成综合摘要...")

        final_prompt = req.custom_prompt or (
            "基于以上所有帧的描述，请总结这个视频的完整内容：\n"
            "1. 视频的主题和类型\n"
            "2. 关键场景和情节发展\n"
            "3. 主要人物/物体/元素\n"
            "4. 整体色调和风格\n"
            "5. 视频的亮点和特色\n"
            "请用中文生成一份结构清晰的视频分析报告。"
        )

        summary = await analyzer.generate_summary(frame_descriptions, final_prompt)
        update_status("summarizing", 90, "正在生成报告文件...")

        # Step 4: 保存报告
        generator = ReportGenerator()
        report_paths = generator.save_reports(
            output_dir=output_dir,
            video_meta=video_meta,
            frame_descriptions=frame_descriptions,
            summary=summary,
            config={
                "frame_interval": frame_interval,
                "model": analyzer.model_name,
            },
        )

        update_status("completed", 100, "分析完成", {
            "total_frames": total_frames,
            "frame_interval": frame_interval,
            "video_duration": video_meta.get("duration", 0),
            "reports": [str(p.name) for p in report_paths],
        })

    except asyncio.CancelledError:
        update_status("cancelled", 0, "分析已被用户取消")
    except Exception as e:
        update_status("error", 0, f"分析失败: {str(e)}")


@router.post("/start")
async def start_analysis(req: AnalysisRequest):
    """启动视频分析"""
    video_path = find_video_by_id(req.video_id)
    if not video_path:
        raise HTTPException(404, f"视频不存在: {req.video_id}")

    # 检查是否已有分析任务在运行
    with _job_lock:
        if req.video_id in _active_jobs and _active_jobs[req.video_id]["status"] not in ("completed", "error"):
            raise HTTPException(409, "该视频的分析任务已在运行中")

    # 启动前检测模型是否支持视觉
    from backend.services.ai_analyzer import AIAnalyzer
    analyzer = AIAnalyzer(
        base_url=config.lm_studio.base_url,
        api_key=config.lm_studio.api_key,
        model=config.lm_studio.model,
        timeout=config.lm_studio.timeout,
    )
    vision_check = await analyzer.check_vision_capability()
    if not vision_check.get("vision_supported"):
        raise HTTPException(
            400,
            f"当前模型 {vision_check.get('model')} 不支持视觉识别，请先在 LM Studio 中加载视觉多模态模型"
            f"（如 LLaVA、Qwen2-VL、Gemma-3 等），然后修改 config.yaml 中的 model 并重启服务。"
            f" 模型回复: {vision_check.get('test_response', vision_check.get('error', ''))}"
        )

    with _job_lock:
        _active_jobs[req.video_id] = {
            "status": "starting",
            "progress": 0,
            "message": "正在启动...",
            "detail": {},
        }

    output_dir = video_path.parent

    # 在后台启动分析，保存 Task 引用以便取消
    task = asyncio.create_task(run_analysis(video_path, req, output_dir))
    _active_tasks[req.video_id] = task

    return {
        "success": True,
        "job_id": req.video_id,
        "message": "分析任务已启动",
    }


@router.get("/status/{video_id}")
async def get_analysis_status(video_id: str):
    """查询分析任务状态"""
    with _job_lock:
        job = _active_jobs.get(video_id)

    if not job:
        # 检查是否有已保存的分析报告（报告在视频同目录，支持子文件夹）
        base = resolve_report_dir(video_id)
        report_files = [p for p in base.rglob(f"{video_id}_analysis.*") if p.is_file()]
        if report_files:
            return {
                "status": "completed",
                "progress": 100,
                "message": "分析报告存在",
                "detail": {"reports": [f.name for f in report_files]},
            }
        return {"status": "not_started", "progress": 0, "message": "未找到分析任务"}

    return job


@router.get("/results/{video_id}")
async def get_analysis_results(video_id: str):
    """获取分析结果（报告在视频同目录，支持子文件夹）"""
    base = resolve_report_dir(video_id)

    result = {"video_id": video_id, "markdown": None, "json_data": None}

    md_files = [p for p in base.rglob(f"{video_id}_analysis.md") if p.is_file()]
    json_files = [p for p in base.rglob(f"{video_id}_analysis.json") if p.is_file()]

    if md_files:
        result["markdown"] = md_files[0].read_text(encoding="utf-8")

    if json_files:
        result["json_data"] = json.loads(json_files[0].read_text(encoding="utf-8"))

    if result["markdown"] is None and result["json_data"] is None:
        raise HTTPException(404, "未找到分析报告")

    return result


@router.delete("/results/{video_id}")
async def delete_analysis_results(video_id: str):
    """删除分析报告（不删除视频文件；报告在视频同目录，支持子文件夹）"""
    base = resolve_report_dir(video_id)

    deleted = []
    for pattern in [f"{video_id}_analysis.md", f"{video_id}_analysis.json"]:
        for p in base.rglob(pattern):
            if p.is_file():
                p.unlink()
                deleted.append(p.name)

    # 同时删除提取的帧文件夹
    for frames_dir in [d for d in base.rglob(f"{video_id}_frames") if d.is_dir()]:
        shutil.rmtree(frames_dir, ignore_errors=True)
        deleted.append(frames_dir.name + "/")

    # 清除任务状态
    with _job_lock:
        _active_jobs.pop(video_id, None)
        _active_tasks.pop(video_id, None)

    return {"success": True, "deleted": deleted}


@router.websocket("/ws/{video_id}")
async def analysis_websocket(ws: WebSocket, video_id: str):
    """WebSocket 实时推送分析进度"""
    await ws.accept()

    try:
        while True:
            with _job_lock:
                job = _active_jobs.get(video_id, {"status": "unknown", "progress": 0, "message": ""})

            await ws.send_json(job)

            if job.get("status") in ("completed", "error"):
                await ws.close()
                break

            await asyncio.sleep(1)

    except WebSocketDisconnect:
        pass
    except Exception:
        pass


@router.get("/test-connection")
async def test_lm_studio_connection():
    """测试 LM Studio 连接和模型可用性"""
    from backend.services.ai_analyzer import AIAnalyzer

    analyzer = AIAnalyzer(
        base_url=config.lm_studio.base_url,
        api_key=config.lm_studio.api_key,
        model=config.lm_studio.model,
        timeout=config.lm_studio.timeout,
    )

    result = await analyzer.test_connection()
    result["base_url"] = config.lm_studio.base_url
    return result


@router.post("/cancel/{video_id}")
async def cancel_analysis(video_id: str):
    """取消正在运行的分析任务"""
    task = _active_tasks.pop(video_id, None)
    if task and not task.done():
        task.cancel()
        with _job_lock:
            _active_jobs[video_id] = {
                "status": "cancelled",
                "progress": 0,
                "message": "分析已取消",
                "detail": {},
            }
        return {"success": True, "message": "分析任务已取消"}
    return {"success": False, "message": "没有找到运行中的分析任务"}
