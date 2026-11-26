"""
逐帧 AI 分析管线：并发 + checkpoint，Web 端与 MCP 端共用。

- 并发：asyncio.Semaphore 限制在途 VLM 请求数（config analysis.max_concurrency，1=串行）
- checkpoint：每完成一帧增量落盘 <video>_analysis.ckpt.json（原子写，2 秒节流），
  中断（MCP 超时 / 进程退出 / LM Studio 崩溃）后下次运行自动从第一个未完成帧续跑
- 失败隔离：单帧失败不中断整体，记为 [分析失败]（与旧行为一致）

checkpoint 文件在最终报告（save_reports）落盘成功后由调用方删除；
报告没写成时 checkpoint 保留，下次续跑直接跳过已完成的帧。
"""
import asyncio
import json
import time
from pathlib import Path
from typing import Callable, Optional

# 检查点写盘节流间隔（秒）
_CHECKPOINT_INTERVAL = 2.0


async def analyze_frames(
    analyzer,
    frame_paths: list[Path],
    frame_interval: int,
    prompt_for: Callable[[int, int], str],
    max_concurrency: int = 1,
    checkpoint_path: Optional[Path] = None,
    prompt_key: str = "default",
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> list[dict]:
    """并发逐帧 AI 分析，按时间顺序返回帧描述列表。

    Args:
        analyzer: 任何带 async analyze_frame(frame_path, prompt) -> str 的对象
        frame_paths: 帧图片路径列表（按时间顺序）
        frame_interval: 抽帧间隔（秒），用于计算时间戳
        prompt_for: (分钟, 秒) -> 该帧的分析提示词
        max_concurrency: 最大并发 VLM 请求数（1 = 串行）
        checkpoint_path: 检查点文件路径；None 表示不启用 checkpoint
        prompt_key: 提示词版本标识，与 checkpoint 中记录不一致时丢弃重跑
        on_progress: 可选进度回调 (已完成数, 总数, 消息)

    Returns:
        [{frame_index, timestamp_seconds, timestamp_display, frame_path, description}, ...]
        按 frame_index 升序（与 frame_paths 顺序一致）。
    """
    total = len(frame_paths)
    results: list[Optional[dict]] = [None] * total
    start_index = 0

    # ---- 尝试从 checkpoint 续跑（只认连续的、从第 0 帧开始的完整前缀）----
    if checkpoint_path is not None and checkpoint_path.is_file():
        try:
            ck = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            descs = ck.get("descriptions")
            if (
                ck.get("frame_interval") == frame_interval
                and ck.get("prompt_key") == prompt_key
                and isinstance(descs, list)
                and 0 < len(descs) <= total
                and all(descs[i].get("frame_index") == i for i in range(len(descs)))
            ):
                for i, d in enumerate(descs):
                    results[i] = d
                start_index = len(descs)
        except (json.JSONDecodeError, OSError, AttributeError, TypeError, KeyError):
            start_index = 0  # checkpoint 损坏 → 从头重跑

    concurrency = max(1, int(max_concurrency))
    semaphore = asyncio.Semaphore(concurrency)
    state = {"done": start_index, "last_write": 0.0}
    ck_lock = asyncio.Lock()

    def _checkpoint_due(force: bool) -> bool:
        return force or (time.monotonic() - state["last_write"] >= _CHECKPOINT_INTERVAL)

    async def _save_checkpoint(force: bool = False) -> None:
        if checkpoint_path is None:
            return
        async with ck_lock:
            if not _checkpoint_due(force):
                return
            state["last_write"] = time.monotonic()
            prefix = []
            for d in results:
                if d is None:
                    break
                prefix.append(d)
            payload = {
                "frame_interval": frame_interval,
                "prompt_key": prompt_key,
                "descriptions": prefix,
            }
            data = json.dumps(payload, ensure_ascii=False, indent=2)

            def _write() -> None:
                tmp = checkpoint_path.with_name(checkpoint_path.name + ".tmp")
                tmp.write_text(data, encoding="utf-8")
                tmp.replace(checkpoint_path)

            await asyncio.to_thread(_write)

    async def _work(i: int) -> None:
        frame_path = frame_paths[i]
        timestamp = i * frame_interval
        minutes, seconds = int(timestamp // 60), int(timestamp % 60)
        async with semaphore:
            try:
                description = await analyzer.analyze_frame(
                    frame_path, prompt_for(minutes, seconds)
                )
            except Exception as e:
                description = f"[分析失败] {e}"
        results[i] = {
            "frame_index": i,
            "timestamp_seconds": timestamp,
            "timestamp_display": f"{minutes}:{seconds:02d}",
            "frame_path": str(frame_path.name),
            "description": description,
        }
        state["done"] += 1
        if on_progress:
            on_progress(state["done"], total, f"第 {i + 1} 帧完成 ({minutes}:{seconds:02d})")
        await _save_checkpoint(force=(state["done"] == total))

    if start_index > 0 and on_progress:
        on_progress(start_index, total, f"从检查点续跑，跳过前 {start_index} 帧")

    if start_index < total:
        await asyncio.gather(*(_work(i) for i in range(start_index, total)))

    return results
