"""
高光选片（highlight_selection）测试：单级直选 / 两级分级汇总 / 块失败回退。

用假 analyzer（鸭子类型）模拟 LLM 响应，不依赖 LM Studio。
回归背景：旧实现把超 6000 字的帧描述截成"头 4000 + 尾 2000"，
10 分钟视频的中间内容对选片 AI 完全不可见。
"""
import asyncio
import types

from mcp_server.highlight_selection import (
    CHUNK_MAX_CHARS,
    SINGLE_MAX_CHARS,
    chunk_lines,
    select_highlights,
)


class FakeLLM:
    """模拟 analyzer：按提示词内容区分"块汇总"与"选片"，返回固定响应。"""

    def __init__(self, fail_chunks: int = 0):
        self.calls = 0
        self.prompts: list[str] = []
        self.fail_chunks = fail_chunks

    @staticmethod
    def _resp(text: str):
        """模拟 OpenAI 响应对象。"""
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(
                message=types.SimpleNamespace(content=text))]
        )

    async def _create(self, model, messages, max_tokens, temperature):
        self.calls += 1
        content = messages[0]["content"]
        self.prompts.append(content)
        if "每个场景一行" in content:  # 阶段 1：块汇总
            if self.fail_chunks:
                self.fail_chunks -= 1
                raise RuntimeError("simulated chunk failure")
            return self._resp("[0:00-0:10] 场景A\n[0:10-0:20] 场景B")
        # 阶段 2 选片 / 单级直选
        return self._resp("[0:05-0:15] 高光测试")

    @property
    def client(self):
        return types.SimpleNamespace(
            chat=types.SimpleNamespace(
                completions=types.SimpleNamespace(create=self._create)
            )
        )

    async def _get_available_model(self):
        return "fake"


def _frames(n: int, desc_len: int = 100) -> list[dict]:
    return [
        {"timestamp_display": f"0:{i:02d}" if i < 60 else f"1:{i - 60:02d}",
         "description": "y" * desc_len}
        for i in range(n)
    ]


def test_chunk_lines_invariants():
    """每块拼接长度 ≤ 上限；块拼接还原 = 原列表；小输入单块；空输入空块。"""
    lines = [f"[0:{i % 60:02d}] " + "x" * 50 for i in range(100)]
    chunks = chunk_lines(lines, max_chars=CHUNK_MAX_CHARS)
    assert all(len("\n".join(c)) <= CHUNK_MAX_CHARS for c in chunks)
    assert [l for c in chunks for l in c] == lines
    assert chunk_lines(["a", "b"], max_chars=4000) == [["a", "b"]]
    assert chunk_lines([], max_chars=4000) == []


def test_single_stage_short_video():
    """帧描述未超限 → 单级直选，只调一次 LLM，无 scene_list。"""
    assert SINGLE_MAX_CHARS == 6000
    fake = FakeLLM()
    frames = _frames(10)  # ~1100 字 < 6000
    r = asyncio.run(select_highlights(fake, frames, duration=100, count=2))
    assert r["stages"] == "single"
    assert r["chunks"] == 1
    assert fake.calls == 1
    assert r["scene_list"] == ""
    assert r["clips"][0] == {"start": 5, "end": 15, "title": "高光测试"}
    assert "正好 2 个" in fake.prompts[-1]


def test_hierarchical_long_video():
    """帧描述超限 → 分级两级：块汇总（并发）+ 最终选片 = chunks+1 次调用。"""
    fake = FakeLLM()
    frames = _frames(200)  # ~21000 字 > 6000
    r = asyncio.run(select_highlights(fake, frames, duration=200, count=3))
    assert r["stages"] == "hierarchical"
    assert r["chunks"] >= 2
    assert fake.calls == r["chunks"] + 1
    assert "场景A" in r["scene_list"]
    assert r["clips"][0]["title"] == "高光测试"
    # 最终选片的 prompt 用的是场景列表而非原始帧描述
    final_prompt = fake.prompts[-1]
    assert "场景级描述" in final_prompt
    assert "正好 3 个" in final_prompt
    assert "y" * 100 not in final_prompt  # 原始长描述没被整段塞进去


def test_chunk_failure_falls_back_to_raw():
    """单块汇总失败 → 该块回退为原始帧描述（截断），整体选片仍完成。"""
    fake = FakeLLM(fail_chunks=1)
    frames = _frames(200)
    r = asyncio.run(select_highlights(fake, frames, duration=200))
    assert r["stages"] == "hierarchical"
    assert "汇总失败" in r["scene_list"]
    assert "y" * 100 in r["scene_list"]  # 回退的原始文本
    assert r["clips"], "块失败不应拖垮整体选片"


def test_custom_prompt_overrides_default():
    fake = FakeLLM()
    frames = _frames(10)
    r = asyncio.run(select_highlights(
        fake, frames, duration=60,
        custom_prompt="只选有掌声的片段，输出 2 个",
    ))
    assert r["clips"]
    assert "只选有掌声的片段" in fake.prompts[-1]
