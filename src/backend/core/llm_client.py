"""Lightweight OpenAI-compatible chat + tool-calling client using stdlib HTTP."""

from __future__ import annotations

import json
import os
from typing import Any, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .types import ChatMessage, LLMToolResponse, ToolCallRequest, ToolSpec


class OpenAIToolClient:
    """Minimal OpenAI Chat Completions client supporting function tools & JSON mode."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_seconds: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._api_key = api_key
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_env(cls) -> "OpenAIToolClient":
        base_url = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
        model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
        api_key = os.environ.get("LLM_API_KEY", "")
        return cls(base_url=base_url, model=model, api_key=api_key)

    def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        json_mode: bool = False,
        temperature: float = 0.0,
    ) -> LLMToolResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [m.to_openai_dict() for m in messages],
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = [t.to_openai_tool() for t in tools]
            payload["tool_choice"] = "auto"
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        req = Request(
            url=f"{self.base_url}/chat/completions",
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8")
        except (HTTPError, URLError, TimeoutError) as exc:
            raise RuntimeError(f"LLM request failed: {exc}") from None

        data = json.loads(raw)
        choice = data["choices"][0]["message"]
        content = choice.get("content") or ""
        raw_calls = choice.get("tool_calls") or []
        calls: list[ToolCallRequest] = []
        for idx, tc in enumerate(raw_calls):
            fn = tc.get("function") or {}
            arg_text = fn.get("arguments") or "{}"
            try:
                parsed_args = json.loads(arg_text) if isinstance(arg_text, str) else dict(arg_text)
            except json.JSONDecodeError:
                parsed_args = {}
            calls.append(
                ToolCallRequest(
                    call_id=str(tc.get("id") or f"call_{idx}"),
                    name=str(fn.get("name") or ""),
                    arguments=parsed_args if isinstance(parsed_args, dict) else {},
                )
            )
        usage = data.get("usage") or {}
        return LLMToolResponse(
            content=str(content),
            tool_calls=tuple(calls),
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
        )
