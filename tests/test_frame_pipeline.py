"""
逐帧分析管线（frame_pipeline.analyze_frames）测试：并发上限 + checkpoint 续跑。

不需要真实 LM Studio：用假 analyzer 统计并发在途请求数 / 调用次数。
回归背景：旧实现逐帧串行 + 固定 0.5s 限速，10 分钟视频（600 帧）单次
MCP 调用必超时，且中断后全部从头重跑。
"""
import asyncio
import json
from pathlib import Path

from backend.services.frame_pipeline import analyze_frames


class TrackingAnalyzer:
    """记录并发峰值与调用次数的假分析器；可选给指定帧注入延迟。"""

    def __init__(self, delay_frames: dict[str, float] | None = None):
        self.delay_frames = delay_frames or {}
        self.in_flight = 0
        self.max_in_flight = 0
        self.calls = 0

    async def analyze_frame(self, frame_path, prompt):
        self.calls += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        delay = self.delay_frames.get(frame_path.name)
        if delay:
            await asyncio.sleep(delay)
        self.in_flight -= 1
        return f"desc-{frame_path.name}"


def _frames(tmp_path: Path, n: int) -> list[Path]:
    d = tmp_path / "frames"
    d.mkdir(exist_ok=True)
    paths = []
    for i in range(n):
        p = d / f"frame_{i:04d}.jpg"
        p.write_bytes(b"x")
        paths.append(p)
    return paths


def test_concurrency_limit_and_order(tmp_path):
    """并发不超过 max_concurrency，且结果严格按时间顺序对齐。"""
    analyzer = TrackingAnalyzer()
    paths = _frames(tmp_path, 8)

    async def run():
        return await analyze_frames(
            analyzer, paths, frame_interval=1,
            prompt_for=lambda m, s: f"p{m}:{s}",
            max_concurrency=3,
        )

    results = asyncio.run(run())

    assert len(results) == 8
    assert analyzer.max_in_flight <= 3
    assert analyzer.calls == 8
    for i, r in enumerate(results):
        assert r["frame_index"] == i
        assert r["timestamp_display"] == f"{i // 60}:{i % 60:02d}"
        assert r["description"] == f"desc-frame_{i:04d}.jpg"


def test_checkpoint_resume_after_interrupt(tmp_path):
    """模拟中断：第一次只跑完前 4 帧（进程被杀），第二次自动只补剩余 2 帧。"""
    paths = _frames(tmp_path, 6)
    ck = tmp_path / "v_analysis.ckpt.json"

    # 第 1 次：只分析前 4 帧后"中断"（不再继续），检查点应已落盘
    a1 = TrackingAnalyzer()
    r1 = asyncio.run(analyze_frames(
        a1, paths[:4], 1, lambda m, s: "p",
        max_concurrency=2, checkpoint_path=ck,
    ))
    assert len(r1) == 4
    assert ck.is_file()

    # 第 2 次：完整 6 帧列表 → 跳过前 4 帧，只调 2 次 AI
    a2 = TrackingAnalyzer()
    r2 = asyncio.run(analyze_frames(
        a2, paths, 1, lambda m, s: "p",
        max_concurrency=2, checkpoint_path=ck,
    ))
    assert a2.calls == 2
    assert len(r2) == 6
    for i, r in enumerate(r2):
        assert r["frame_index"] == i
        assert r["description"] == f"desc-frame_{i:04d}.jpg"
    # 检查点保留到调用方写完报告（由调用方删除）
    assert ck.is_file()

    # 第 3 次：检查点已完整 → 一次 AI 都不调
    a3 = TrackingAnalyzer()
    r3 = asyncio.run(analyze_frames(
        a3, paths, 1, lambda m, s: "p",
        max_concurrency=2, checkpoint_path=ck,
    ))
    assert a3.calls == 0
    assert [r["description"] for r in r3] == [r["description"] for r in r2]


def test_prompt_key_change_invalidates_checkpoint(tmp_path):
    """提示词（或帧间隔）变了 → 旧检查点作废，全部重跑。"""
    paths = _frames(tmp_path, 4)
    ck = tmp_path / "v_analysis.ckpt.json"

    a1 = TrackingAnalyzer()
    asyncio.run(analyze_frames(a1, paths, 1, lambda m, s: "p",
                               max_concurrency=2, checkpoint_path=ck,
                               prompt_key="default"))
    assert a1.calls == 4

    a2 = TrackingAnalyzer()
    asyncio.run(analyze_frames(a2, paths, 1, lambda m, s: "p",
                               max_concurrency=2, checkpoint_path=ck,
                               prompt_key="custom|别的提示词"))
    assert a2.calls == 4  # 全部重跑

    a3 = TrackingAnalyzer()
    asyncio.run(analyze_frames(a3, paths, 2, lambda m, s: "p",
                               max_concurrency=2, checkpoint_path=ck,
                               prompt_key="custom|别的提示词"))
    assert a3.calls == 4  # frame_interval 变了同样重跑


def test_corrupt_checkpoint_falls_back_to_full_rerun(tmp_path):
    """检查点文件损坏（非法 JSON）→ 不崩溃，从头重跑。"""
    paths = _frames(tmp_path, 3)
    ck = tmp_path / "v_analysis.ckpt.json"
    ck.write_text("{not valid json", encoding="utf-8")

    a = TrackingAnalyzer()
    results = asyncio.run(analyze_frames(
        a, paths, 1, lambda m, s: "p",
        max_concurrency=2, checkpoint_path=ck,
    ))
    assert a.calls == 3
    assert len(results) == 3


def test_out_of_order_completion_stays_consistent(tmp_path):
    """首帧故意慢（乱序完成）：结果仍按序，检查点始终是连续前缀。"""
    paths = _frames(tmp_path, 6)
    ck = tmp_path / "v_analysis.ckpt.json"
    analyzer = TrackingAnalyzer(delay_frames={"frame_0000.jpg": 0.05})

    results = asyncio.run(analyze_frames(
        analyzer, paths, 1, lambda m, s: "p",
        max_concurrency=3, checkpoint_path=ck,
    ))

    assert [r["frame_index"] for r in results] == list(range(6))
    for i, r in enumerate(results):
        assert r["description"] == f"desc-frame_{i:04d}.jpg"

    ck_data = json.loads(ck.read_text(encoding="utf-8"))
    descs = ck_data["descriptions"]
    assert [d["frame_index"] for d in descs] == list(range(6))
    assert ck_data["frame_interval"] == 1
    assert ck_data["prompt_key"] == "default"
