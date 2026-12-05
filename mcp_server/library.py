"""
视频库共享工具：视频解析、导入、剪辑目录、防覆盖输出路径。
Web 后端与 MCP 服务器共用，保证两边对"视频库"的理解一致。
"""
import json
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from backend.config import config, ROOT_DIR

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".m4v", ".mpg", ".mpeg"}
CLIPS_DIR_NAME = "_clips"


def resolve_upload_dir() -> Path:
    """解析视频库根目录（相对路径相对项目根），不存在则创建。"""
    p = Path(config.paths.upload_dir)
    if not p.is_absolute():
        p = ROOT_DIR / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def find_video_by_id(video_id: str) -> Optional[Path]:
    """递归查找视频文件（支持子文件夹；多个匹配时取路径字典序最小的，保证行为稳定）。"""
    upload_dir = resolve_upload_dir()
    matches = [
        f for f in upload_dir.rglob("*")
        if f.is_file() and f.stem == video_id and f.suffix.lower() in VIDEO_EXTENSIONS
    ]
    if not matches:
        return None
    return sorted(matches, key=lambda p: str(p))[0]


def resolve_video(ref: str) -> Path:
    """解析视频引用：先按 video_id 查库；查不到再按文件路径（相对路径相对 cwd）。

    路径形式的引用可用于"只读"操作（如 probe）；写操作（analyze/cut）建议先
    video_import 入库，产物统一落在库里。
    """
    if not ref:
        raise ValueError("video 参数为空")
    v = find_video_by_id(ref)
    if v:
        return v
    p = Path(ref).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    p = p.resolve()
    if not p.is_file() or p.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError(f"找不到视频: {ref}（既不是视频库中的 video_id，也不是存在的视频文件）")
    return p


def clips_dir_for(video: Path) -> Path:
    """视频对应的剪辑输出目录: <视频同目录>/_clips/<stem>/"""
    d = video.parent / CLIPS_DIR_NAME / video.stem
    d.mkdir(parents=True, exist_ok=True)
    return d


def analysis_paths(video: Path) -> tuple[Path, Path]:
    """分析结果文件: (json, md)，与 Web 端 run_analysis 的落盘位置一致。"""
    return (
        video.parent / f"{video.stem}_analysis.json",
        video.parent / f"{video.stem}_analysis.md",
    )


def unique_output_path(dest_dir: Path, name: str) -> Path:
    """防覆盖输出路径：同名文件已存在时，在扩展名前追加 _2/_3..."""
    stem, suffix = Path(name).stem, Path(name).suffix
    dest = dest_dir / name
    n = 2
    while dest.exists():
        dest = dest_dir / f"{stem}_{n}{suffix}"
        n += 1
    return dest


def import_video(source, folder: Optional[str] = None) -> Path:
    """把库外视频复制进视频库（源文件绝不动）。返回库内路径。

    folder: 库内相对子目录（禁止 .. 越权）。
    """
    src = Path(source).expanduser()
    if not src.is_absolute():
        src = (Path.cwd() / src).resolve()
    if not src.is_file() or src.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError(f"不是受支持的媒体文件（或不存在）: {src}")
    base = resolve_upload_dir()
    if folder:
        folder = folder.strip().strip("/")
        if not folder or ".." in folder:
            raise ValueError("非法文件夹路径")
        target_dir = (base / folder).resolve()
        if not str(target_dir).startswith(str(base.resolve())):
            raise ValueError("非法文件夹路径")
        target_dir.mkdir(parents=True, exist_ok=True)
    else:
        target_dir = base
    dest = unique_output_path(target_dir, src.name)
    shutil.copy2(src, dest)
    return dest


def probe_video(path: Path) -> dict:
    """ffprobe 获取视频元数据（同步）。"""
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {result.stderr[:300]}")
    data = json.loads(result.stdout)
    duration = float(data.get("format", {}).get("duration", 0))
    video_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "video"), None
    )
    audio_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None
    )
    resolution = fps = None
    if video_stream:
        w, h = video_stream.get("width"), video_stream.get("height")
        if w and h:
            resolution = f"{w}x{h}"
        fps_str = video_stream.get("r_frame_rate", "")
        if "/" in fps_str:
            num, den = fps_str.split("/")
            if float(den) != 0:
                fps = round(float(num) / float(den), 2)
    return {
        "path": str(path),
        "filename": path.name,
        "duration_seconds": round(duration, 2),
        "resolution": resolution,
        "fps": fps,
        "video_codec": (video_stream or {}).get("codec_name"),
        "audio_codec": (audio_stream or {}).get("codec_name"),
        "size_bytes": path.stat().st_size,
    }


def list_videos() -> list[dict]:
    """递归扫描视频库，返回全部视频信息（含分析/剪辑状态）。"""
    base = resolve_upload_dir()
    videos = []
    for f in sorted(base.rglob("*"), key=lambda p: str(p)):
        if not f.is_file() or f.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            meta = probe_video(f)
        except Exception:
            meta = {"duration_seconds": None, "resolution": None, "fps": None}
        has_analysis, _ = analysis_paths(f)
        clips_dir = f.parent / CLIPS_DIR_NAME / f.stem
        clip_count = len(list(clips_dir.glob("*.mp4"))) if clips_dir.is_dir() else 0
        videos.append({
            "id": f.stem,
            "filename": f.name,
            "path": str(f),
            "size_bytes": f.stat().st_size,
            "duration_seconds": meta.get("duration_seconds"),
            "resolution": meta.get("resolution"),
            "fps": meta.get("fps"),
            "has_analysis": has_analysis.is_file(),
            "clip_count": clip_count,
        })
    return videos
