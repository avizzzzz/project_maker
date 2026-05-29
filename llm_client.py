"""
统一的 LLM 调用接口。
所有 provider 都通过 OpenAI 兼容 SDK 访问，支持：
- 指数退避重试
- JSON 解析容错
- 流式输出
- 超时处理
- 多模态视觉输入
"""
import base64
import json
import re
import time
import logging
from pathlib import Path
from typing import Optional, Generator

from openai import OpenAI

from config import get_client_params, MAX_RETRIES, RETRY_DELAY, LLM_TIMEOUT

logger = logging.getLogger("llm_client")


def _extract_json_object(text: str) -> Optional[str]:
    """用括号计数法提取最外层 JSON 对象，处理嵌套结构。"""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None

# 图片 MIME 类型映射
_MIME_MAP = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


def _encode_image(image_path: str) -> str:
    """将图片文件编码为 base64 字符串，拒绝超大文件。"""
    path = Path(image_path)
    if not path.exists():
        raise FileNotFoundError(f"图片文件不存在: {image_path}")
    size_mb = path.stat().st_size / (1024 * 1024)
    if size_mb > 20:
        raise ValueError(f"图片文件过大 ({size_mb:.1f}MB)，限制 20MB")
    with open(image_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def _image_mime(ext: str) -> str:
    return _MIME_MAP.get(ext.lower(), "image/png")


def _create_client(provider: str) -> OpenAI:
    """创建 provider 对应的 OpenAI 客户端"""
    params = get_client_params(provider)
    return OpenAI(api_key=params["api_key"], base_url=params["base_url"])


def call_llm(
    provider: str,
    model: str,
    system_prompt: str,
    user_message: str,
    temperature: float = 0.3,
    max_tokens: int = 4096,
    stream: bool = False,
    images: Optional[list[str]] = None,
) -> str:
    """
    调用 LLM，带重试逻辑。支持多模态图片输入。

    Args:
        provider: 供应商标识 (deepseek, siliconflow, dashscope)
        model: 模型名称
        system_prompt: 系统提示词
        user_message: 用户消息
        temperature: 温度
        max_tokens: 最大输出 token
        stream: 是否流式输出
        images: 可选的图片路径列表（多模态输入）

    Returns:
        LLM 响应文本
    """
    client = _create_client(provider)

    # 构建用户消息内容（多模态 vs 纯文本）
    if images:
        user_content = [{"type": "text", "text": user_message}]
        for img_path in images:
            ext = Path(img_path).suffix
            data_uri = f"data:{_image_mime(ext)};base64,{_encode_image(img_path)}"
            user_content.append({
                "type": "image_url",
                "image_url": {"url": data_uri},
            })
    else:
        user_content = user_message

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            if stream:
                return _stream_call(client, model, messages, temperature, max_tokens)

            response = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=LLM_TIMEOUT,
            )
            return response.choices[0].message.content or ""

        except Exception as e:
            last_error = e
            logger.warning(f"API 调用失败 (attempt {attempt}/{MAX_RETRIES}): {e}")
            if attempt >= MAX_RETRIES:
                logger.error(f"API 调用最终失败，已重试 {MAX_RETRIES} 次")
                raise
            error_str = str(e)
            if "429" in error_str or "rate" in error_str.lower():
                wait = RETRY_DELAY ** attempt
                time.sleep(wait)
            elif "timeout" in error_str.lower():
                time.sleep(RETRY_DELAY)
            else:
                time.sleep(RETRY_DELAY)

    raise RuntimeError(f"API 调用失败（已重试{MAX_RETRIES}次）: {last_error}")


def _stream_call(client, model, messages, temperature, max_tokens) -> str:
    """流式调用，实时打印并返回完整文本"""
    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        stream=True,
        timeout=LLM_TIMEOUT,
    )

    full_text = []
    for chunk in stream:
        try:
            choices = getattr(chunk, "choices", None)
            if choices:
                delta = getattr(choices[0], "delta", None)
                if delta:
                    text = getattr(delta, "content", None)
                    if text:
                        print(text, end="", flush=True)
                        full_text.append(text)
        except (IndexError, AttributeError, TypeError):
            continue

    print()
    return "".join(full_text)


def extract_json(text: str) -> Optional[dict]:
    """
    从 LLM 响应中提取 JSON。
    容错处理：去除 markdown 代码块标记，尝试正则匹配。
    """
    if not text:
        return None

    # 去除 markdown 代码块
    cleaned = re.sub(r"```(?:json)?\s*", "", text)
    cleaned = cleaned.strip()

    # 尝试直接解析（只接受对象，拒绝数组/字符串/数字）
    try:
        result = json.loads(cleaned)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    # 尝试正则提取 JSON 对象（括号计数法，处理嵌套）
    match = _extract_json_object(cleaned)
    if match:
        try:
            return json.loads(match)
        except json.JSONDecodeError:
            pass

    return None


def check_status(text: str) -> bool:
    """
    检查 LLM 输出是否表示 READY 状态。
    兼容 Gradio 6 格式（content 为 list）和纯文本。
    """
    if not text:
        return False
    # 兼容 Gradio 6 格式：content 可能是 list[dict]
    if isinstance(text, list):
        text = " ".join(b.get("text", "") for b in text if isinstance(b, dict))
    if not isinstance(text, str):
        return False

    # 先检查 NEED_INFO（优先级最高，一旦明确表示需要信息就返回 False）
    normalized = text.upper().replace(" ", "").replace("\t", "")
    if "[STATUS:NEED_INFO]" in normalized:
        return False
    if '"is_ready":false' in text.lower().replace(" ", ""):
        return False

    # 再检查 READY
    if "[STATUS:READY]" in normalized:
        return True
    if '"is_ready":true' in text.lower().replace(" ", ""):
        return True

    # 无明确标识时，保守判断为需要补充信息
    return False
