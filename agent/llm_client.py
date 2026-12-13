import json
import threading
from typing import Any, Dict, Iterator, List, Optional

import requests
from fastapi import HTTPException

from .config import (
    LLM_PROVIDER,
    LLM_API_BASE,
    DEEPSEEK_API_KEY,
    LLM_MODEL,
    LLM_TIMEOUT,
    GENERATION_TEMPERATURE,
    GENERATION_TOP_P,
)

_request_lock = threading.Lock()


def clean_model_text(value: str) -> str:
    """Remove Markdown emphasis markers that should not be shown in the UI."""
    return value.replace("*", "")


def _request(messages: List[dict], stream: bool = False, tools: Optional[List[dict]] = None):
    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "temperature": GENERATION_TEMPERATURE,
        "top_p": GENERATION_TOP_P,
        "stream": stream,
    }
    if tools:
        payload.update(tools=tools, tool_choice="auto")
    url = f"{LLM_API_BASE}/chat/completions"
    if LLM_PROVIDER == "qwen-local":
        # Keep NAS documents and credentials away from external proxies and redirects.
        payload.update(chat_template_kwargs={"enable_thinking": False}, max_tokens=4096)
        with requests.Session() as session:
            session.trust_env = False
            return session.post(url, json=payload, timeout=LLM_TIMEOUT,
                                allow_redirects=False, stream=stream)
    if not DEEPSEEK_API_KEY:
        raise HTTPException(status_code=503, detail="缺少 DeepSeek API Key")
    return requests.post(url, json=payload, timeout=LLM_TIMEOUT, stream=stream,
                         headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"})


def create_chat_message(messages: List[dict], tools: Optional[List[dict]] = None) -> Dict[str, Any]:
    try:
        with _request_lock:
            response = _request(messages, tools=tools)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"{LLM_PROVIDER} API 请求失败: {exc}") from exc

    if response.status_code != 200:
        detail = response.text
        try:
            detail = response.json().get("error", {}).get("message", detail)
        except ValueError:
            pass
        raise HTTPException(status_code=response.status_code if response.status_code >= 400 else 502, detail=f"{LLM_PROVIDER} API 返回错误: {detail}")

    try:
        data = response.json()
        message = data["choices"][0]["message"]
        if isinstance(message.get("content"), str):
            message["content"] = clean_model_text(message["content"])
        return message
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"{LLM_PROVIDER} API 响应格式异常: {exc}") from exc


def create_chat_completion(messages: List[dict]) -> str:
    message = create_chat_message(messages)
    return (message.get("content") or "").strip()


def stream_chat_completion(messages: List[dict]) -> Iterator[str]:
    try:
        with _request(messages, stream=True) as response:
            if response.status_code != 200:
                raise HTTPException(
                    status_code=response.status_code if response.status_code >= 400 else 502,
                    detail=f"{LLM_PROVIDER} API 返回错误: {response.text}",
                )
            # SSE is UTF-8 even when the server omits the charset.
            response.encoding = "utf-8"
            for line in response.iter_lines(chunk_size=1, decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                    content = event["choices"][0].get("delta", {}).get("content")
                except (KeyError, IndexError, TypeError, ValueError):
                    continue
                if content:
                    cleaned = clean_model_text(content)
                    if cleaned:
                        yield cleaned
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"{LLM_PROVIDER} 流式请求失败: {exc}") from exc


