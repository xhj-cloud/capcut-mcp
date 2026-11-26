"""
视频剪辑服务 - 基于分析结果使用 ffmpeg 裁剪视频片段
"""
import asyncio
import json
import re
from pathlib import Path
from typing import Optional


class VideoEditor:
    """视频剪辑器"""

    def __init__(self, video_path: Path, output_dir: Path):
        self.video_path = video_path
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)

    async def extract_clip(
        self,
        start_seconds: float,
        end_seconds: float,
        output_name: str = "clip",
        re_encode: bool = True,
    ) -> Path:
        """
        从视频中裁剪片段

        Args:
            start_seconds: 开始时间(秒)
            end_seconds: 结束时间(秒)
            output_name: 输出文件名(不含扩展名)
            re_encode: 是否重新编码(True=精确但慢, False=快速但可能不准)

        Returns:
            裁剪后的视频文件路径
        """
        duration = end_seconds - start_seconds
        if duration <= 0:
            raise ValueError(f"无效的时间范围: {start_seconds}s - {end_seconds}s")

        # 清理文件名
        safe_name = re.sub(r'[\\/:*?"<>|]', '_', output_name)
        output_path = self.output_dir / f"{safe_name}.mp4"

        if re_encode:
            # 精确裁剪(重新编码, 质量好)
            cmd = [
                "ffmpeg",
                "-ss", str(start_seconds),     # 快速 seek
                "-i", str(self.video_path),
                "-t", str(duration),            # 持续时长
                "-c:v", "libx264",              # H.264 编码
                "-crf", "23",                   # 质量(越小越好, 18-28)
                "-preset", "fast",              # 编码速度
                "-c:a", "aac",                  # 音频编码
                "-b:a", "128k",
                "-y",
                str(output_path),
            ]
        else:
            # 快速裁剪(不重新编码, 可能关键帧不精确)
            cmd = [
                "ffmpeg",
                "-ss", str(start_seconds),
                "-i", str(self.video_path),
                "-t", str(duration),
                "-c", "copy",                   # 直接复制流
                "-avoid_negative_ts", "make_zero",
                "-y",
                str(output_path),
            ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600)

            if proc.returncode != 0:
                error_msg = stderr.decode("utf-8", errors="replace")
                raise RuntimeError(f"ffmpeg 裁剪失败: {error_msg[:300]}")

        except asyncio.TimeoutError:
            raise TimeoutError("视频裁剪超时")

        if not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError("裁剪输出文件为空")

        return output_path

    async def extract_multiple_clips(
        self,
        clips: list[dict],
    ) -> list[dict]:
        """
        批量裁剪多个片段

        Args:
            clips: [{"start": 1.0, "end": 5.0, "title": "片段标题"}, ...]

        Returns:
            [{"title": ..., "start": ..., "end": ..., "output": "path"}, ...]
        """
        results = []
        for i, clip in enumerate(clips):
            try:
                idx = f"{i + 1:02d}"
                name = f"clip_{idx}_{clip.get('title', 'segment')}"
                output = await self.extract_clip(
                    start_seconds=clip["start"],
                    end_seconds=clip["end"],
                    output_name=name,
                )
                results.append({
                    **clip,
                    "output": str(output),
                    "output_name": output.name,
                    "success": True,
                })
            except Exception as e:
                results.append({
                    **clip,
                    "output": None,
                    "error": str(e),
                    "success": False,
                })

        return results

    @staticmethod
    def parse_clip_suggestions(ai_response: str, total_duration: float) -> list[dict]:
        """
        解析 AI 返回的剪辑建议

        支持的格式:
        - [0:30-1:45] 标题
        - 片段1: 30秒到1分45秒 - 标题
        - 00:30 - 01:45: 标题
        """
        clips = []
        time_patterns = [
            # [1:30-2:45] 标题
            r'\[?(\d{1,3}:?\d{2})\s*[-–—至到]\s*(\d{1,3}:?\d{2})\]?\s*[：:]*\s*(.+)',
            # 片段N: 1分30秒到2分45秒 - 标题
            r'(\d+)\s*分\s*(\d+)\s*秒?\s*[-–—至到]\s*(\d+)\s*分\s*(\d+)\s*秒?\s*[-–—:：]*\s*(.+)',
        ]

        for line in ai_response.split('\n'):
            line = line.strip()
            if not line:
                continue

            start_s, end_s, title = None, None, ""

            # 尝试模式1: [MM:SS-MM:SS] title
            m = re.match(r'\[?(\d{1,3}):(\d{2})\s*[-–—至到]\s*(\d{1,3}):(\d{2})\]?\s*[：:]*\s*(.+)', line)
            if m:
                start_s = int(m.group(1)) * 60 + int(m.group(2))
                end_s = int(m.group(3)) * 60 + int(m.group(4))
                title = m.group(5).strip()
                clips.append({"start": start_s, "end": end_s, "title": title})
                continue

            # 尝试模式2: N分N秒到N分N秒
            m = re.match(r'.*?(\d+)\s*分\s*(\d+)\s*秒?\s*[-–—至到]\s*(\d+)\s*分\s*(\d+)\s*秒?\s*[-–—:：]*\s*(.+)', line)
            if m:
                start_s = int(m.group(1)) * 60 + int(m.group(2))
                end_s = int(m.group(3)) * 60 + int(m.group(4))
                title = m.group(5).strip()
                clips.append({"start": start_s, "end": end_s, "title": title})
                continue

            # 尝试模式3: 纯数字开始，如 "0:30 到 1:45 标题"
            m = re.match(r'(\d{1,3}):(\d{2})\s*[-–—至到]\s*(\d{1,3}):(\d{2})\s*[-–—:：]*\s*(.+)', line)
            if m:
                start_s = int(m.group(1)) * 60 + int(m.group(2))
                end_s = int(m.group(3)) * 60 + int(m.group(4))
                title = m.group(5).strip()
                clips.append({"start": start_s, "end": end_s, "title": title})
                continue

        # 过滤无效片段
        valid = []
        for c in clips:
            if 0 <= c["start"] < c["end"] <= total_duration and c["end"] - c["start"] >= 1:
                valid.append(c)

        return valid
