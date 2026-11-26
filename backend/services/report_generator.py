"""
报告生成服务
生成 Markdown 和 JSON 格式的分析报告
"""
import json
from pathlib import Path
from datetime import datetime


class ReportGenerator:
    """分析报告生成器"""

    def save_reports(
        self,
        output_dir: Path,
        video_meta: dict,
        frame_descriptions: list[dict],
        summary: str,
        config: dict,
    ) -> list[Path]:
        """
        生成并保存分析报告

        Args:
            output_dir: 输出目录
            video_meta: 视频元数据
            frame_descriptions: 帧描述列表
            summary: 综合摘要
            config: 分析配置

        Returns:
            生成的文件路径列表
        """
        stem = Path(video_meta.get("filename", "unknown")).stem

        report_data = {
            "analysis_info": {
                "generated_at": datetime.now().isoformat(),
                "video": video_meta,
                "config": config,
                "total_frames_analyzed": len(frame_descriptions),
                "successful_analyses": sum(
                    1 for d in frame_descriptions
                    if not d["description"].startswith("[分析失败]")
                ),
            },
            "frame_descriptions": frame_descriptions,
            "summary": summary,
        }

        # 保存 JSON 报告
        json_path = output_dir / f"{stem}_analysis.json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(report_data, f, ensure_ascii=False, indent=2)

        # 保存 Markdown 报告
        md_path = output_dir / f"{stem}_analysis.md"
        md_content = self._generate_markdown(report_data)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md_content)

        return [json_path, md_path]

    def _generate_markdown(self, data: dict) -> str:
        """生成 Markdown 格式报告"""
        info = data["analysis_info"]
        video = info["video"]
        summary = data["summary"]
        frames = data["frame_descriptions"]

        duration = video.get("duration", 0)
        duration_str = f"{int(duration // 60)}分{int(duration % 60)}秒" if duration else "未知"

        lines = [
            f"# 视频分析报告: {video.get('filename', 'Unknown')}",
            "",
            f"**生成时间**: {info['generated_at']}",
            "",
            "## 视频信息",
            "",
            f"| 属性 | 值 |",
            f"|------|----|",
            f"| 文件名 | {video.get('filename', '-')} |",
            f"| 时长 | {duration_str} ({duration}秒) |",
            f"| 分辨率 | {video.get('resolution', '-')} |",
            f"| FPS | {video.get('fps', '-')} |",
            f"| 文件大小 | {self._format_size(video.get('size_bytes', 0))} |",
            "",
            "## 分析配置",
            "",
            f"| 参数 | 值 |",
            f"|------|----|",
            f"| 帧间隔 | {info['config'].get('frame_interval', '-')}秒 |",
            f"| AI 模型 | {info['config'].get('model', '-')} |",
            f"| 分析帧数 | {info['total_frames_analyzed']} |",
            f"| 成功分析 | {info['successful_analyses']} |",
            "",
            "---",
            "",
            "## 综合摘要",
            "",
            summary,
            "",
            "---",
            "",
            "## 逐帧详细分析",
            "",
        ]

        # 按时间顺序列出每帧分析
        for f in frames:
            ts = f.get("timestamp_display", "??:??")
            desc = f.get("description", "无描述")
            lines.append(f"### [{ts}] 帧 #{f.get('frame_index', '?')}")
            lines.append("")
            lines.append(desc)
            lines.append("")

        return "\n".join(lines)

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        """格式化文件大小"""
        for unit in ["B", "KB", "MB", "GB"]:
            if size_bytes < 1024:
                return f"{size_bytes:.1f} {unit}"
            size_bytes /= 1024
        return f"{size_bytes:.1f} TB"
