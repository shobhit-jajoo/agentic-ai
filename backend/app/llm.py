"""Thin wrapper over the Anthropic SDK.

All structured calls use `messages.parse()` with a Pydantic schema (structured outputs),
so callers get validated objects. Server-side refusal fallbacks are on by default.
"""

import json
import logging
import re
from typing import TypeVar

import anthropic
from pydantic import BaseModel

from app.config import get_settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(RuntimeError):
    pass


class LLM:
    def __init__(self, client: anthropic.Anthropic | None = None):
        self._client = client
        self.settings = get_settings()

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic(max_retries=3)
        return self._client

    def _extra(self) -> dict:
        if self.settings.claude_fallbacks:
            return {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        return {}

    def parse(
        self,
        schema: type[T],
        *,
        system: str,
        content: str | list,
        fast: bool = False,
        effort: str = "medium",
        max_tokens: int = 8000,
    ) -> T:
        model = self.settings.claude_model_fast if fast else self.settings.claude_model
        try:
            resp = self.client.beta.messages.parse(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": content}],
                output_format=schema,
                output_config={"effort": effort},
                **self._extra(),
            )
        except anthropic.RateLimitError as e:
            raise LLMError(f"Claude rate limited: {e}") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"Claude API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError(f"Claude connection error: {e}") from e

        if resp.stop_reason == "refusal":
            raise LLMError("Claude declined this request")
        if resp.stop_reason == "max_tokens":
            raise LLMError("Claude output hit max_tokens")
        if resp.parsed_output is None:
            raise LLMError("Claude returned no parsable output")
        return resp.parsed_output

    def web_lookup(self, question: str, max_searches: int = 3) -> dict:
        """Use Claude's web search tool for facts we can't get from a page fetch
        (e.g. a company's website or founders). Returns the JSON object Claude wrote."""
        try:
            resp = self.client.messages.create(
                model=self.settings.claude_model_fast,
                max_tokens=4000,
                output_config={"effort": "low"},
                tools=[{"type": "web_search_20260318", "name": "web_search", "max_uses": max_searches}],
                messages=[{"role": "user", "content": question}],
            )
        except anthropic.APIError as e:
            raise LLMError(f"web lookup failed: {e}") from e
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return _first_json_object(text)


def _first_json_object(text: str) -> dict:
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = fence.group(1) if fence else None
    if candidate is None:
        start, end = text.find("{"), text.rfind("}")
        candidate = text[start : end + 1] if start != -1 and end > start else "{}"
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        log.warning("web_lookup: could not parse JSON from: %s", text[:300])
        return {}


_llm: LLM | None = None


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        _llm = LLM()
    return _llm


def set_llm(llm: LLM) -> None:
    """Tests inject a fake."""
    global _llm
    _llm = llm
