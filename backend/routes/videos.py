"""
视频管理路由 - 支持编号、文件夹分类、批量导入
"""
import os
import re
import uuid
import shutil
import subprocess
import json
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, UploadFile, File, HTTPException, Query, Form
from pydantic import BaseModel

from backend.config import config, ROOT_DIR
from backend.routes.clips import CLIPS_DIR_NAME

router = APIRouter()

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".m4v", ".mpg", ".mpeg"}
COUNTER_FILE = "video_counter.json"


def resolve_upload_dir() -> Path:
    p = Path(config.paths.upload_dir)
    if not p.is_absolute():
        p = ROOT_DIR / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def _counter_path() -> Path:
    return resolve_upload_dir() / COUNTER_FILE


def _load_counter() -> int:
    p = _counter_path()
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8")).get("counter", 0)
    return 0


def _save_counter(n: int):
    _counter_path().write_text(json.dumps({"counter": n}))


def _next_number() -> str:
    n = _load_counter() + 1
    _save_counter(n)
    return f"VID{n:04d}"


def _unique_dest(target_dir: Path, name: str) -> Path:
    """生成不冲突的目标文件路径：目标已存在同名文件时，在扩展名前插入随机后缀，避免静默覆盖。"""
    dest = target_dir / name
    if not dest.exists():
        return dest
    stem, suffix = Path(name).stem, Path(name).suffix
    for _ in range(10):
        candidate = target_dir / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"
        if not candidate.exists():
            return candidate
    raise HTTPException(500, f"无法生成不冲突的文件名: {name}")


def _resolve_folder(folder: str) -> Path:
    """解析文件夹路径（相对路径，禁止 .. 越权）"""
    base = resolve_upload_dir()
    folder = folder.strip().strip("/")
    if not folder or folder == ".":
        return base
    if ".." in folder:
        raise HTTPException(400, "非法文件夹路径")
    p = (base / folder).resolve()
    if not str(p).startswith(str(base.resolve())):
        raise HTTPException(400, "非法文件夹路径")
    return p


class VideoInfo(BaseModel):
    id: str
    filename: str
    original_name: str
    video_number: str = ""
    folder: str = ""
    size_bytes: int
    duration_seconds: Optional[float] = None
    resolution: Optional[str] = None
    fps: Optional[float] = None
    has_analysis: bool = False


def get_video_metadata(filepath: Path) -> dict:
    try:
        cmd = [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", str(filepath),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=30)
        data = json.loads(result.stdout)
        duration = float(data.get("format", {}).get("duration", 0))
        video_stream = None
        for s in data.get("streams", []):
            if s.get("codec_type") == "video":
                video_stream = s
                break
        resolution = None
        fps = None
        if video_stream:
            w = video_stream.get("width")
            h = video_stream.get("height")
            if w and h:
                resolution = f"{w}x{h}"
            fps_str = video_stream.get("r_frame_rate", "")
            if "/" in fps_str:
                num, den = fps_str.split("/")
                if float(den) != 0:
                    fps = round(float(num) / float(den), 2)
        return {"duration": round(duration, 2), "resolution": resolution, "fps": fps}
    except Exception:
        return {"duration": None, "resolution": None, "fps": None}


def _parse_video_number(filename: str) -> str:
    m = re.match(r"^(VID\d{4})_", filename)
    return m.group(1) if m else ""


def _list_videos_recursive(base: Path, folder_rel: str = "") -> list[dict]:
    """递归扫描视频，返回带 folder 字段的字典列表"""
    videos = []
    try:
        for entry in sorted(base.iterdir(), key=lambda e: e.name):
            if entry.is_dir() and not entry.name.startswith("_") and not entry.name.startswith("."):
                sub_rel = f"{folder_rel}/{entry.name}" if folder_rel else entry.name
                videos.extend(_list_videos_recursive(entry, sub_rel))
            elif entry.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
                stat = entry.stat()
                meta = get_video_metadata(entry)
                has_analysis = (entry.parent / f"{entry.stem}_analysis.md").exists()
                videos.append({
                    "id": entry.stem,
                    "filename": entry.name,
                    "original_name": entry.name,
                    "video_number": _parse_video_number(entry.name),
                    "folder": folder_rel,
                    "size_bytes": stat.st_size,
                    "duration_seconds": meta.get("duration"),
                    "resolution": meta.get("resolution"),
                    "fps": meta.get("fps"),
                    "has_analysis": has_analysis,
                    "_path": entry,
                })
    except PermissionError:
        pass
    return videos


def _find_video_anywhere(video_id: str) -> Optional[Path]:
    """递归查找视频；多个匹配（同名 stem）时取路径字典序最小的，保证行为稳定"""
    base = resolve_upload_dir()
    matches = [
        entry for entry in base.rglob("*")
        if entry.is_file() and entry.stem == video_id and entry.suffix.lower() in VIDEO_EXTENSIONS
    ]
    if not matches:
        return None
    return sorted(matches, key=lambda p: str(p))[0]


# ==================== API ====================

@router.get("/folders")
async def list_folders():
    """列出所有文件夹及视频数量"""
    base = resolve_upload_dir()
    folders = {}
    all_videos = _list_videos_recursive(base)

    for v in all_videos:
        f = v["folder"] or "(根目录)"
        folders[f] = folders.get(f, 0) + 1

    return {"folders": [{"name": k, "count": v} for k, v in sorted(folders.items())]}


@router.post("/folders")
async def create_folder(name: str = Form(...)):
    """创建文件夹"""
    p = _resolve_folder(name)
    p.mkdir(parents=True, exist_ok=True)
    return {"success": True, "folder": name}


@router.delete("/folders/{folder_name:path}")
async def delete_folder(folder_name: str):
    """删除空文件夹"""
    p = _resolve_folder(folder_name)
    if p == resolve_upload_dir():
        raise HTTPException(400, "不能删除根目录")
    try:
        p.rmdir()
        return {"success": True}
    except OSError:
        raise HTTPException(400, "文件夹不为空，请先删除或移走其中的视频")


@router.get("")
async def list_videos(
    folder: Optional[str] = Query(None, description="文件夹路径"),
    search: Optional[str] = Query(None, description="搜索文件名"),
):
    """列出视频（支持按文件夹筛选和搜索）"""
    all_videos = _list_videos_recursive(resolve_upload_dir())

    if folder:
        folder = folder.strip("/")
        all_videos = [v for v in all_videos if v["folder"] == folder]

    if search:
        all_videos = [v for v in all_videos if search.lower() in v["filename"].lower()]

    # 去掉内部字段
    for v in all_videos:
        v.pop("_path", None)

    return {"videos": all_videos, "total": len(all_videos)}


@router.post("/upload")
async def upload_video(
    file: UploadFile = File(...),
    folder: str = Form(""),
    auto_number: bool = Form(True),
):
    """上传视频到指定文件夹，自动编号"""
    ext = Path(file.filename).suffix.lower()
    if ext not in VIDEO_EXTENSIONS:
        raise HTTPException(400, f"不支持的文件格式: {ext}")

    target_dir = _resolve_folder(folder) if folder else resolve_upload_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    # 自动编号
    number_prefix = ""
    if auto_number:
        number_prefix = f"{_next_number()}_"

    safe_name = f"{number_prefix}{uuid.uuid4().hex[:8]}_{file.filename}"
    dest_path = target_dir / safe_name

    try:
        with open(dest_path, "wb") as buffer:
            while chunk := await file.read(1024 * 1024):
                buffer.write(chunk)
    except Exception as e:
        if dest_path.exists():
            dest_path.unlink()
        raise HTTPException(500, f"文件保存失败: {e}")

    meta = get_video_metadata(dest_path)
    folder_display = folder or ""

    return {
        "success": True,
        "video": VideoInfo(
            id=dest_path.stem,
            filename=safe_name,
            original_name=file.filename,
            video_number=number_prefix.rstrip("_"),
            folder=folder_display,
            size_bytes=dest_path.stat().st_size,
            duration_seconds=meta.get("duration"),
            resolution=meta.get("resolution"),
            fps=meta.get("fps"),
        ).model_dump(),
    }


@router.post("/import-folder")
async def import_from_server_folder(
    source_path: str = Form(...),
    target_folder: str = Form(""),
    auto_number: bool = Form(True),
):
    """从服务器指定路径导入视频文件到项目文件夹"""
    src = Path(source_path)
    if not src.exists():
        raise HTTPException(400, f"源路径不存在: {source_path}")
    if not src.is_dir():
        raise HTTPException(400, f"源路径不是文件夹: {source_path}")

    target_dir = _resolve_folder(target_folder) if target_folder else resolve_upload_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    imported = []
    for f in src.iterdir():
        if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS:
            number_prefix = ""
            if auto_number:
                number_prefix = f"{_next_number()}_"
            dest = _unique_dest(target_dir, f"{number_prefix}{f.name}")
            shutil.copy2(f, dest)
            imported.append(dest.name)

        elif f.is_dir() and not f.name.startswith("."):
            # 递归子目录
            sub_folder = f"{target_folder}/{f.name}" if target_folder else f.name
            sub_dir = _resolve_folder(sub_folder)
            sub_dir.mkdir(parents=True, exist_ok=True)
            for vf in f.iterdir():
                if vf.is_file() and vf.suffix.lower() in VIDEO_EXTENSIONS:
                    number_prefix = ""
                    if auto_number:
                        number_prefix = f"{_next_number()}_"
                    dest = _unique_dest(sub_dir, f"{number_prefix}{vf.name}")
                    shutil.copy2(vf, dest)
                    imported.append(f"{sub_folder}/{dest.name}")

    return {"success": True, "imported": len(imported), "files": imported}


@router.get("/{video_id}")
async def get_video_info(video_id: str):
    f = _find_video_anywhere(video_id)
    if not f:
        raise HTTPException(404, "视频不存在")

    stat = f.stat()
    meta = get_video_metadata(f)
    base = resolve_upload_dir()
    folder = str(f.parent.relative_to(base)) if f.parent != base else ""

    return VideoInfo(
        id=f.stem,
        filename=f.name,
        original_name=f.name,
        video_number=_parse_video_number(f.name),
        folder=folder,
        size_bytes=stat.st_size,
        duration_seconds=meta.get("duration"),
        resolution=meta.get("resolution"),
        fps=meta.get("fps"),
    ).model_dump()


@router.put("/{video_id}/move")
async def move_video(video_id: str, target_folder: str = Form("")):
    """移动视频到指定文件夹"""
    src = _find_video_anywhere(video_id)
    if not src:
        raise HTTPException(404, "视频不存在")

    target_dir = _resolve_folder(target_folder) if target_folder else resolve_upload_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    dest = target_dir / src.name
    # 移动视频和分析文件
    shutil.move(str(src), str(dest))
    for suffix in ["_analysis.md", "_analysis.json"]:
        related = src.parent / f"{src.stem}{suffix}"
        if related.exists():
            shutil.move(str(related), str(target_dir / related.name))
    frames_dir = src.parent / f"{src.stem}_frames"
    if frames_dir.exists():
        shutil.move(str(frames_dir), str(target_dir / frames_dir.name))
    # 移动剪辑输出目录（_clips/<stem>/），避免剪辑文件被孤儿化
    clips_src = src.parent / CLIPS_DIR_NAME / src.stem
    if clips_src.exists():
        clips_dest = target_dir / CLIPS_DIR_NAME / src.stem
        clips_dest.parent.mkdir(parents=True, exist_ok=True)
        if clips_dest.exists():
            # 目标已有同名剪辑目录：逐文件合并，同名文件加随机后缀
            for f in clips_src.iterdir():
                if f.is_file():
                    dest_f = _unique_dest(clips_dest, f.name)
                    shutil.move(str(f), str(dest_f))
            clips_src.rmdir()
        else:
            shutil.move(str(clips_src), str(clips_dest))

    return {"success": True, "moved_to": target_folder or "(根目录)"}


@router.delete("/{video_id}")
async def delete_video(video_id: str):
    f = _find_video_anywhere(video_id)
    if not f:
        raise HTTPException(404, "视频不存在")

    # 删除视频
    f.unlink()
    # 删除关联文件
    for pattern in [f"{f.stem}_analysis.md", f"{f.stem}_analysis.json"]:
        p = f.parent / pattern
        if p.exists():
            p.unlink()
    frames_dir = f.parent / f"{f.stem}_frames"
    if frames_dir.exists():
        shutil.rmtree(frames_dir, ignore_errors=True)
    # 删除剪辑输出目录（_clips/<stem>/）
    clips_dir = f.parent / CLIPS_DIR_NAME / f.stem
    if clips_dir.exists():
        shutil.rmtree(clips_dir, ignore_errors=True)

    return {"success": True, "message": f"视频 {f.name} 已删除"}
