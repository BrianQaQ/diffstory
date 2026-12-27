"""Lightweight multi-provider LLM client built directly on `httpx`."""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from diffstory.config import LlmConfig

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_SECRET_SNIPPET_RE = re.compile(r"(?:Bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9_-]{8,})")


def _sanitize_url(url: str) -> str:
    """Strip credentials, query strings, and fragments before logging/embedding URLs in reports."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}{parts.path}"
    except ValueError:
        return "<redacted-url>"


def _sanitize_error_snippet(raw: str) -> str:
    cleaned = " ".join(raw[:240].split())
    return _SECRET_SNIPPET_RE.sub("<redacted>", cleaned)


class LlmProviderError(RuntimeError):
    """Raised when an LLM API call fails or returns an invalid payload."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LlmClient:
    """Supports OpenAI-compatible APIs, Anthropic Messages API, and local Ollama."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        http_client: httpx.Client | None = None,
        max_retries: int = 2,
    ) -> None:
        self.config = config
        self._external_client = http_client
        self._max_retries = max(0, max_retries)

    def complete(self, messages: list[dict[str, str]]) -> str:
        provider = self.config.provider.lower().strip()
        if provider == "openai":
            return self._call_openai(messages)
        if provider == "anthropic":
            return self._call_anthropic(messages)
        if provider == "ollama":
            return self._call_ollama(messages)
        raise LlmProviderError(f"Unsupported LLM provider: {self.config.provider}")

    def _post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        last_exc: LlmProviderError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                if self._external_client is not None:
                    resp = self._external_client.post(
                        url,
                        headers=headers,
                        json=payload,
                        timeout=self.config.timeout_seconds,
                    )
                else:
                    with httpx.Client(timeout=self.config.timeout_seconds) as client:
                        resp = client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                safe_url = _sanitize_url(url)
                last_exc = LlmProviderError(f"HTTP request to {safe_url} failed: {type(exc).__name__}")
                if attempt < self._max_retries:
                    if self._external_client is None:
                        time.sleep(0.5 * (2**attempt))
                    continue
                raise last_exc from exc

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                if self._external_client is None:
                    time.sleep(0.5 * (2**attempt))
                last_exc = LlmProviderError(
                    f"Provider returned HTTP {resp.status_code}: {_sanitize_error_snippet(resp.text)}",
                    status_code=resp.status_code,
                )
                continue

            if resp.status_code >= 400:
                snippet = _sanitize_error_snippet(resp.text)
                raise LlmProviderError(
                    f"Provider returned HTTP {resp.status_code}: {snippet}",
                    status_code=resp.status_code,
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise LlmProviderError("Provider returned non-JSON HTTP response") from exc

            if not isinstance(data, dict):
                raise LlmProviderError("Provider JSON payload was not an object")
            return data

        raise last_exc or LlmProviderError(f"HTTP request to {_sanitize_url(url)} failed")

    def _call_openai(self, messages: list[dict[str, str]]) -> str:
        if not self.config.api_key and not self.config.base_url:
            raise LlmProviderError("OPENAI_API_KEY is not set.")
        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        try:
            data = self._post_json(url, headers=headers, payload=payload)
        except LlmProviderError as exc:
            # Compatibility fallback for OpenAI-compatible gateways/vLLM rejecting `response_format`
            if exc.status_code in (400, 422):
                fallback_payload = {k: v for k, v in payload.items() if k != "response_format"}
                data = self._post_json(url, headers=headers, payload=fallback_payload)
            else:
                raise
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LlmProviderError("Malformed OpenAI chat completion response") from exc
        if not isinstance(content, str) or not content.strip():
            raise LlmProviderError("Empty OpenAI response content")
        return content

    def _call_anthropic(self, messages: list[dict[str, str]]) -> str:
        if not self.config.api_key:
            raise LlmProviderError("ANTHROPIC_API_KEY is not set.")
        base = (self.config.base_url or "https://api.anthropic.com/v1").rstrip("/")
        url = base if base.endswith("/messages") else f"{base}/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.config.api_key,
            "anthropic-version": "2023-06-01",
        }
        system_prompt = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        user_messages = [m for m in messages if m["role"] != "system"]
        payload: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": 4096,
            "temperature": 0.1,
            "system": system_prompt,
            "messages": user_messages,
        }
        data = self._post_json(url, headers=headers, payload=payload)
        try:
            blocks = data["content"]
            texts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
            content = "\n".join(texts).strip()
        except (KeyError, TypeError) as exc:
            raise LlmProviderError("Malformed Anthropic messages response") from exc
        if not content:
            raise LlmProviderError("Empty Anthropic response content")
        return content

    def _call_ollama(self, messages: list[dict[str, str]]) -> str:
        base = (self.config.base_url or "http://127.0.0.1:11434").rstrip("/")
        url = base if base.endswith("/api/chat") else f"{base}/api/chat"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
        }
        data = self._post_json(url, headers=headers, payload=payload)
        try:
            content = data["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise LlmProviderError("Malformed Ollama chat response") from exc
        if not isinstance(content, str) or not content.strip():
            raise LlmProviderError("Empty Ollama response content")
        return content
