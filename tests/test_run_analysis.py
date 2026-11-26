"""
run_analysis 分析主流程测试：mock 掉 VideoProcessor / AIAnalyzer，
不需要真实视频和 LM Studio，直接验证帧循环的容错行为。

回归背景：旧代码里 progress 在 try 块内赋值，第一帧分析失败时
except 分支引用 progress 会抛 NameError，导致整个分析任务死亡。
"""
import asyncio
import json

import pytest

from backend.routes import analysis as analysis_module
from backend.routes.analysis import AnalysisRequest, _active_jobs, run_analysis


class FakeProcessor:
    """假帧提取器：生成若干假帧文件。"""

    def __init__(self, video_path, output_dir, frame_count=3):
        self.video_path = video_path
        self.output_dir = output_dir
        self.frame_count = frame_count

    async def extract_frames(self, interval_seconds=1, max_frames=600, resize_to=1024):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        frames = []
        for i in range(self.frame_count):
            p = self.output_dir / f"frame_{i:04d}.jpg"
            p.write_bytes(b"fake-frame")
            frames.append(p)
        meta = {
            "filename": self.video_path.name,
            "duration": float(self.frame_count),
            "resolution": "320x240",
            "fps": 25.0,
            "size_bytes": 10,
            "frames_extracted": self.frame_count,
        }
        return frames, meta


class FakeAnalyzer:
    """假 AI 分析器：支持注入第一帧失败 / 全部帧失败。"""

    def __init__(self, base_url=None, api_key=None, model="fake-model", timeout=10,
                 fail_first=False, fail_all=False):
        self.model_name = model
        self.fail_first = fail_first
        self.fail_all = fail_all
        self._calls = 0

    async def analyze_frame(self, frame_path, prompt):
        self._calls += 1
        if self.fail_all or (self.fail_first and self._calls == 1):
            raise RuntimeError("simulated AI failure")
        return f"帧 {frame_path.name} 的描述"

    async def generate_summary(self, frame_descriptions, prompt):
        return "## 摘要\n测试摘要。"


@pytest.fixture
def fake_services(monkeypatch):
    """把 analysis 模块里的 VideoProcessor / AIAnalyzer 替换为假实现。"""
    state = {}

    def _processor(video_path, output_dir):
        return FakeProcessor(video_path, output_dir)

    def _analyzer(base_url=None, api_key=None, model="fake-model", timeout=10):
        return FakeAnalyzer(
            base_url=base_url, api_key=api_key, model=model, timeout=timeout,
            fail_first=state.get("fail_first", False),
            fail_all=state.get("fail_all", False),
        )

    monkeypatch.setattr(analysis_module, "VideoProcessor", _processor)
    monkeypatch.setattr(analysis_module, "AIAnalyzer", _analyzer)
    return state


def _run_job(video_path, output_dir, job_id, **req_kwargs):
    """注入任务状态并跑完整分析流程，返回最终任务状态。"""
    _active_jobs[job_id] = {"status": "starting", "progress": 0, "message": "", "detail": {}}
    req = AnalysisRequest(video_id=job_id, **req_kwargs)
    asyncio.run(run_analysis(video_path, req, output_dir))
    return _active_jobs[job_id]


def test_first_frame_failure_does_not_kill_job(tmp_path, fake_services):
    """回归：第一帧失败不应让整个任务死亡（旧代码此处 NameError → 任务 error）。"""
    fake_services["fail_first"] = True
    video = tmp_path / "firstfail.mp4"
    video.write_bytes(b"fake")
    output = tmp_path / "out"

    job = _run_job(video, output, "firstfail")

    assert job["status"] == "completed"
    data = json.loads((output / "firstfail_analysis.json").read_text(encoding="utf-8"))
    failed = [d for d in data["frame_descriptions"] if d["description"].startswith("[分析失败]")]
    assert len(failed) == 1  # 只有第一帧失败，其余帧正常分析


def test_all_frames_failure_still_completes(tmp_path, fake_services):
    """全部帧失败也应走完流程（报告里标记失败），而不是任务崩溃。"""
    fake_services["fail_all"] = True
    video = tmp_path / "allfail.mp4"
    video.write_bytes(b"fake")
    output = tmp_path / "out"

    job = _run_job(video, output, "allfail")

    assert job["status"] == "completed"
    assert job["detail"]["total_frames"] == 3
    data = json.loads((output / "allfail_analysis.json").read_text(encoding="utf-8"))
    assert all(d["description"].startswith("[分析失败]") for d in data["frame_descriptions"])


def test_happy_path_generates_reports(tmp_path, fake_services):
    """正常路径：生成 Markdown + JSON 报告。"""
    video = tmp_path / "happy.mp4"
    video.write_bytes(b"fake")
    output = tmp_path / "out"

    job = _run_job(video, output, "happy")

    assert job["status"] == "completed"
    assert job["detail"]["total_frames"] == 3
    assert (output / "happy_analysis.md").exists()
    assert (output / "happy_analysis.json").exists()
