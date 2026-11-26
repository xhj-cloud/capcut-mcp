"""
高光选片：单级 / 两级分级汇总。

短视频（帧描述 ≤ SINGLE_MAX_CHARS）：单级直选（行为与旧版一致）。
长视频：两级分级——
  1) 帧描述按连续时间段分块（每块 ≤ CHUNK_MAX_CHARS）
  2) 每块让 LLM 压缩成"场景级"一行描述（[m:ss-m:ss] ≤25字），并发执行
  3) 用全片紧凑的场景列表做最终选片

修复旧实现"超 6000 字只留头尾"的截断：10 分钟视频（~12 万字帧描述）
中间内容不再丢失，且送入选片的 token 量反而更小。
"""
import asyncio

from backend.services.video_editor import VideoEditor

# 单级直选的帧描述总长上限（字符）
SINGLE_MAX_CHARS = 6000
# 分级汇总时每个块的帧描述上限（字符）
CHUNK_MAX_CHARS = 4000
# 场景块汇总并发数（纯文本请求，本地 LLM 可承受）
CHUNK_CONCURRENCY = 2
# 单块汇总失败时的原始文本回退长度（字符）
FALLBACK_CHARS = 2500


def build_frame_lines(valid_frames: list[dict]) -> list[str]:
    """帧描述 → 逐行文本 [m:ss] 描述（截断到 200 字/条）。"""
    return [
        f"[{f['timestamp_display']}] {f['description'][:200]}"
        for f in valid_frames
    ]


def chunk_lines(lines: list[str], max_chars: int = CHUNK_MAX_CHARS) -> list[list[str]]:
    """按行切成连续块，每块拼接长度不超过 max_chars（块间时间连续）。"""
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_len = 0
    for ln in lines:
        if cur and cur_len + len(ln) + 1 > max_chars:
            chunks.append(cur)
            cur, cur_len = [], 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        chunks.append(cur)
    return chunks


async def _llm(analyzer, content: str, max_tokens: int) -> str:
    """一次纯文本 LLM 调用（analyzer 鸭子类型：_get_available_model + client）。"""
    response = await analyzer.client.chat.completions.create(
        model=await analyzer._get_available_model(),
        messages=[{"role": "user", "content": content}],
        max_tokens=max_tokens,
        temperature=0.5,
    )
    return response.choices[0].message.content.strip()


def _selection_prompt(duration: float, count: int, custom_prompt: str) -> str:
    if count and count > 0:
        range_text = f"正好 {count} 个"
    else:
        range_text = "5 到 8 个"
    return custom_prompt or (
        f"视频总时长约 {int(duration)} 秒。请根据以上帧/场景描述，识别出 {range_text} 值得剪辑的精彩片段。\n\n"
        "选择标准：场景变化明显、内容丰富、画面精彩、有故事性的片段。\n\n"
        "请严格按照以下格式输出（每行一个片段）：\n"
        "[开始时间-结束时间] 片段标题\n\n"
        "时间格式为 分:秒，例如：\n"
        "[0:30-1:45] 城市航拍全景\n"
        "[2:10-3:20] 人物特写对话\n\n"
        "注意：开始时间和结束时间不能超过视频总时长，每个片段至少2秒。"
    )


async def select_highlights(
    analyzer,
    valid_frames: list[dict],
    duration: float,
    count: int = 0,
    custom_prompt: str = "",
) -> dict:
    """基于逐帧描述选片，自动选择单级或分级两级汇总。

    Args:
        analyzer: 鸭子类型（_get_available_model + client.chat.completions）
        valid_frames: 分析成功的帧描述（按时间顺序）
        duration: 视频时长（秒）
        count: 期望片段数（0=自动 5~8 个）
        custom_prompt: 自定义选片标准

    Returns:
        {clips, ai_response, scene_list, stages: "single"|"hierarchical",
         chunks: 分级时的块数}
    """
    lines = build_frame_lines(valid_frames)
    text = "\n".join(lines)

    # ---- 单级直选（短视频路径，行为与旧版一致）----
    if len(text) <= SINGLE_MAX_CHARS:
        ai_response = await _llm(
            analyzer,
            f"以下是一个视频的逐秒帧描述：\n\n{text}\n\n"
            f"{_selection_prompt(duration, count, custom_prompt)}",
            max_tokens=800,
        )
        return {
            "clips": VideoEditor.parse_clip_suggestions(ai_response, duration),
            "ai_response": ai_response,
            "scene_list": "",
            "stages": "single",
            "chunks": 1,
        }

    # ---- 分级两级汇总（长视频路径）----
    chunks = chunk_lines(lines)
    semaphore = asyncio.Semaphore(CHUNK_CONCURRENCY)

    async def _summarize_chunk(idx: int, chunk: list[str]) -> str:
        first_ts = chunk[0].split("]")[0].lstrip("[")
        last_ts = chunk[-1].split("]")[0].lstrip("[")
        chunk_text = "\n".join(chunk)
        prompt = (
            f"以下是视频 {first_ts} ~ {last_ts} 时间段的逐秒帧描述：\n\n"
            f"{chunk_text}\n\n"
            f"请把这段时间浓缩成场景级描述，每个场景一行"
            "（场景=地点/主体/动作保持连续的片段）：\n"
            "[m:ss-m:ss] 场景简述（25字以内）\n"
            "只输出这些行，不要解释。"
        )
        async with semaphore:
            try:
                return await _llm(analyzer, prompt, max_tokens=1000)
            except Exception:
                # 单块失败不拖垮全片：回退为该块原始文本（截断）
                raw = "\n".join(chunk)
                if len(raw) > FALLBACK_CHARS:
                    raw = raw[:FALLBACK_CHARS] + "\n...(该段原始描述过长已截断)..."
                return f"[块{idx + 1} 汇总失败，以下为原始帧描述]\n{raw}"

    scene_blocks = await asyncio.gather(
        *(_summarize_chunk(i, c) for i, c in enumerate(chunks))
    )
    scene_text = "\n".join(scene_blocks)

    ai_response = await _llm(
        analyzer,
        f"以下是一个视频的场景级描述（按时间顺序）：\n\n{scene_text}\n\n"
        f"{_selection_prompt(duration, count, custom_prompt)}",
        max_tokens=800,
    )
    return {
        "clips": VideoEditor.parse_clip_suggestions(ai_response, duration),
        "ai_response": ai_response,
        "scene_list": scene_text,
        "stages": "hierarchical",
        "chunks": len(chunks),
    }
