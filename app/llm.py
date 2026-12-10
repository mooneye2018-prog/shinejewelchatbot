"""Streaming chat completions from Groq (OpenAI-compatible API)."""
import json
from collections.abc import Iterator

import httpx

from .config import get_settings

settings = get_settings()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


class LLMError(RuntimeError):
    pass


def stream_chat(messages: list[dict]) -> Iterator[str]:
    """Yield text chunks as Groq produces them."""
    if not settings.groq_api_key:
        raise LLMError("GROQ_API_KEY is not set")
    body = {"model": settings.groq_model, "messages": messages, "stream": True, "temperature": 0.4}
    headers = {"Authorization": f"Bearer {settings.groq_api_key}"}
    with httpx.Client(timeout=httpx.Timeout(60, connect=10)) as client:
        with client.stream("POST", GROQ_URL, json=body, headers=headers) as resp:
            if resp.status_code != 200:
                resp.read()
                raise LLMError(f"Groq error {resp.status_code}: {resp.text[:300]}")
            for line in resp.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    delta = json.loads(data)["choices"][0]["delta"].get("content")
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue
                if delta:
                    yield delta


# Tests replace this to avoid calling Groq.
chat_streamer = stream_chat
