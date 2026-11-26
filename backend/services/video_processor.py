"""
视频处理服务 - 使用 ffmpeg 提取帧
"""
import asyncio
import json
import subprocess
from pathlib import Path
from typing import Optional


class VideoProcessor:
    """视频帧提取器"""

    def __init__(self, video_path: Path, output_dir: Path):
        self.video_path = video_path
        self.output_dir = output_dir

    async def get_metadata(self) -> dict:
        """获取视频元数据"""
        try:
            cmd = [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(self.video_path),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            data = json.loads(stdout)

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

            return {
                "filename": self.video_path.name,
                "duration": round(duration, 2),
                "resolution": resolution,
                "fps": fps,
                "size_bytes": self.video_path.stat().st_size,
            }
        except Exception as e:
            return {
                "filename": self.video_path.name,
                "duration": 0,
                "resolution": None,
                "fps": None,
                "size_bytes": self.video_path.stat().st_size,
                "error": str(e),
            }

    async def extract_frames(
        self,
        interval_seconds: int = 1,
        max_frames: int = 600,
        resize_to: int = 1024,
    ) -> tuple[list[Path], dict]:
        """
        从视频中每隔 interval_seconds 秒提取一帧

        Args:
            interval_seconds: 帧间隔(秒)
            max_frames: 最大帧数限制
            resize_to: 帧图片最大边长

        Returns:
            (frame_paths, video_metadata)
        """
        video_meta = await self.get_metadata()
        duration = video_meta.get("duration", 0)

        if duration <= 0:
            raise ValueError(f"无法获取视频时长: {self.video_path}")

        # 创建帧输出目录
        frames_dir = self.output_dir / f"{self.video_path.stem}_frames"
        frames_dir.mkdir(parents=True, exist_ok=True)

        # 计算帧数
        total_frames = min(int(duration / interval_seconds), max_frames)

        if total_frames <= 0:
            return [], video_meta

        # 使用 ffmpeg 提取帧
        # -vf fps=1/{interval} 每 interval 秒一帧
        # -vf scale 缩放至指定尺寸
        vf_filter = f"fps=1/{interval_seconds}"
        if resize_to > 0:
            vf_filter += f",scale='min({resize_to},iw)':'min({resize_to},ih)':force_original_aspect_ratio=decrease"

        output_pattern = str(frames_dir / f"frame_%04d.jpg")

        cmd = [
            "ffmpeg",
            "-i", str(self.video_path),
            "-vf", vf_filter,
            "-q:v", "3",           # JPEG 质量 (2-5, 越小质量越好)
            "-frames:v", str(total_frames),
            "-threads", "0",       # 自动线程数
            "-y",                  # 覆盖已有文件
            output_pattern,
        ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)

            if proc.returncode != 0:
                error_msg = stderr.decode("utf-8", errors="replace")
                raise RuntimeError(f"ffmpeg 提取帧失败 (code={proc.returncode}): {error_msg[:500]}")

        except asyncio.TimeoutError:
            raise TimeoutError("ffmpeg 提取帧超时，请检查视频文件是否正常")

        # 收集生成的帧文件
        frame_paths = sorted(frames_dir.glob("frame_*.jpg"))
        actual_count = len(frame_paths)

        return frame_paths, {**video_meta, "frames_extracted": actual_count}


async def test_extraction():
    """测试用"""
    import sys
    p = VideoProcessor(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("test.mp4"), Path("./output"))
    frames, meta = await p.extract_frames(interval_seconds=2, max_frames=5)
    print(f"提取了 {len(frames)} 帧")
    print(f"元数据: {meta}")
