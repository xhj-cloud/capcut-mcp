"""
AI 分析服务 - 调用 LM Studio 的 OpenAI 兼容 API
"""
import base64
import asyncio
from pathlib import Path
from typing import Optional

from openai import AsyncOpenAI


class AIAnalyzer:
    """LM Studio AI 分析器"""

    def __init__(
        self,
        base_url: str = "http://localhost:1234/v1",
        api_key: str = "lm-studio",
        model: str = "auto",
        timeout: int = 120,
    ):
        self.base_url = base_url.rstrip("/")
        self.model_name = model
        self.timeout = timeout

        self.client = AsyncOpenAI(
            base_url=self.base_url,
            api_key=api_key,
            timeout=float(timeout),
        )
        self._model_cache: Optional[str] = None

    async def _get_available_model(self) -> str:
        """获取可用模型名称（auto 模式解析一次后缓存，逐帧分析不必每帧查一次 /models）"""
        if self.model_name != "auto":
            return self.model_name
        if self._model_cache is not None:
            return self._model_cache
        try:
            models = await self.client.models.list()
            if models.data:
                self._model_cache = models.data[0].id
                return self._model_cache
        except Exception:
            pass
        self._model_cache = "local-model"  # fallback
        return self._model_cache

    @staticmethod
    def _encode_image(image_path: Path) -> str:
        """将图片编码为 base64 data URL"""
        with open(image_path, "rb") as f:
            image_data = base64.b64encode(f.read()).decode("utf-8")
        # 根据文件扩展名确定 MIME 类型
        ext = image_path.suffix.lower()
        mime_map = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp", ".bmp": "bmp"}
        mime = mime_map.get(ext, "jpeg")
        return f"data:image/{mime};base64,{image_data}"

    async def analyze_frame(self, frame_path: Path, prompt: str) -> str:
        """
        分析单帧图片

        Args:
            frame_path: 帧图片路径
            prompt: 分析提示词

        Returns:
            AI 生成的描述文本
        """
        model = await self._get_available_model()
        image_url = self._encode_image(frame_path)

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            }
        ]

        try:
            response = await self.client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=500,
                temperature=0.5,
            )
            content = response.choices[0].message.content.strip()

            # 检测模型是否真的处理了图片（空白或明显不懂图片的回复）
            if not content:
                raise RuntimeError("模型返回了空内容，可能不支持视觉识别。请在 LM Studio 中加载视觉多模态模型（如 LLaVA、Qwen2-VL）。")
            if "无法" in content and ("图片" in content or "图像" in content or "画面" in content) and len(content) < 50:
                raise RuntimeError(f"模型无法识别图片内容，请使用视觉多模态模型。回复: {content}")

            return content
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"AI 分析失败: {e}")

    async def generate_summary(self, frame_descriptions: list[dict], prompt: str) -> str:
        """
        基于所有帧描述生成综合摘要

        Args:
            frame_descriptions: 所有帧的描述列表
            prompt: 摘要提示词

        Returns:
            综合摘要文本
        """
        model = await self._get_available_model()

        # 构建帧描述上下文
        descriptions_text = "\n\n---\n\n".join([
            f"[{d['timestamp_display']}] {d['description']}"
            for d in frame_descriptions
            if not d["description"].startswith("[分析失败]")
        ])

        if not descriptions_text.strip():
            return "## 分析摘要\n\n所有帧分析均失败，无法生成摘要。请检查 LM Studio 是否正确加载了视觉模型。"

        # 截断过长的上下文（保留前 8000 字符 + 末尾 2000）
        max_context = 8000
        if len(descriptions_text) > max_context + 2000:
            descriptions_text = descriptions_text[:max_context] + "\n\n... (中间省略) ...\n\n" + descriptions_text[-2000:]

        messages = [
            {
                "role": "user",
                "content": (
                    f"以下是对一个视频各时间点截图的描述：\n\n"
                    f"{descriptions_text}\n\n"
                    f"{prompt}"
                ),
            }
        ]

        try:
            response = await self.client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=2000,
                temperature=0.5,
            )
            return response.choices[0].message.content.strip()
        except Exception as e:
            raise RuntimeError(f"摘要生成失败: {e}")

    async def check_vision_capability(self) -> dict:
        """
        检测当前模型是否支持视觉识别。
        发送一张 1x1 纯色测试图给模型，看它能否描述。
        """
        import io
        from PIL import Image

        # 生成一张 32x32 的红色测试图
        img = Image.new("RGB", (32, 32), color=(255, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        test_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

        model = await self._get_available_model()
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "请用中文描述这张图片的颜色和内容，只需要简短一句话。"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{test_b64}"}},
                ],
            }
        ]

        try:
            response = await self.client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=100,
                temperature=0,
            )
            content = response.choices[0].message.content.strip()
            # 如果回复中提到了"红色"、"红"、"red"或描述性内容，说明模型能识别图片
            has_vision = any(word in content.lower() for word in ["红", "red", "图片", "图像", "颜色", "纯色", "色块"])
            return {
                "vision_supported": has_vision,
                "model": model,
                "test_response": content,
            }
        except Exception as e:
            return {
                "vision_supported": False,
                "model": model,
                "error": str(e),
            }

    async def test_connection(self) -> dict:
        """测试 LM Studio 连接"""
        try:
            model = await self._get_available_model()
            response = await self.client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Hello, respond with 'OK'."}],
                max_tokens=10,
            )
            return {
                "connected": True,
                "model": model,
                "response": response.choices[0].message.content.strip(),
            }
        except Exception as e:
            return {
                "connected": False,
                "model": self.model_name,
                "error": str(e),
            }
