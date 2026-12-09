"""LLM providers behind one interface.

    llm.parse(Schema, system=..., content="text", pdf=b"..."|None, fast=bool, effort="low|medium")
        -> validated Pydantic object (structured output)
    llm.web_lookup(question) -> dict parsed from a web-grounded answer

LLM_PROVIDER=gemini (default) or anthropic. Callers never touch a provider SDK directly.
"""

import base64
import copy
import json
import logging
import re
import threading
import time
from typing import TypeVar

from pydantic import BaseModel

from app.config import get_settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    pass


def _first_json_object(text: str) -> dict:
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    candidate = fence.group(1) if fence else None
    if candidate is None:
        start, end = (text or "").find("{"), (text or "").rfind("}")
        candidate = text[start : end + 1] if start != -1 and end > start else "{}"
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        log.warning("web_lookup: could not parse JSON from: %s", (text or "")[:300])
        return {}


def inline_refs(schema: dict) -> dict:
    """Pydantic emits $defs/$ref; inline them so any JSON-schema consumer accepts it."""
    schema = copy.deepcopy(schema)
    defs = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(copy.deepcopy(defs[node["$ref"].split("/")[-1]]))
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


# ======================================================================= Gemini


class GeminiLLM:
    """Google Gemini via the google-genai SDK. Free tier friendly: client-side pacing + 429 backoff."""

    def __init__(self, client=None):
        self._client = client
        self.settings = get_settings()
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._search_unavailable = False

    @property
    def client(self):
        if self._client is None:
            from google import genai

            if not self.settings.gemini_api_key:
                raise LLMError("GEMINI_API_KEY is not set in .env")
            from google.genai import types

            # Our _generate() owns retries/backoff; the SDK's own retries would multiply the wait.
            self._client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)),
            )
        return self._client

    def _pace(self):
        """Stay under the free tier's requests-per-minute limit."""
        with self._lock:
            wait = self.settings.gemini_min_interval_seconds - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def _generate(self, model: str, contents, config, attempts: int = 5):
        from google.genai import errors

        delay = 15.0
        for attempt in range(attempts):
            self._pace()
            try:
                return self.client.models.generate_content(model=model, contents=contents, config=config)
            except errors.APIError as e:
                retryable = e.code in (429, 500, 503, 504)
                if not retryable or attempt == attempts - 1:
                    raise LLMError(f"Gemini API error {e.code}: {str(e)[:300]}") from e
                log.info("Gemini %s, retrying in %.0fs", e.code, delay)
                time.sleep(delay)
                delay = min(delay * 2, 120)
            except Exception as e:  # network errors
                if attempt == attempts - 1:
                    raise LLMError(f"Gemini request failed: {e}") from e
                time.sleep(delay)
        raise LLMError("Gemini request failed")

    def parse(self, schema: type[T], *, system: str, content: str, pdf: bytes | None = None,
              fast: bool = False, effort: str = "medium", max_tokens: int = 8000) -> T:
        from google.genai import types

        model = self.settings.gemini_model_fast if fast else self.settings.gemini_model
        contents = [types.Part.from_bytes(data=pdf, mime_type="application/pdf"), content] if pdf else content
        config = types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_json_schema=inline_refs(schema.model_json_schema()),
            # thinking tokens share this budget on thinking models, so leave headroom
            max_output_tokens=max(max_tokens * 2, 8192),
        )
        resp = self._generate(model, contents, config)
        cand = (resp.candidates or [None])[0]
        reason = str(getattr(cand, "finish_reason", "") or "")
        if "SAFETY" in reason or "PROHIBITED" in reason or "BLOCKLIST" in reason:
            raise LLMError(f"Gemini blocked the response ({reason})")
        if "MAX_TOKENS" in reason:
            raise LLMError("Gemini output hit the token limit")
        text = resp.text
        if not text:
            raise LLMError(f"Gemini returned no text (finish_reason={reason or 'unknown'})")
        try:
            return schema.model_validate_json(text)
        except Exception as e:
            raise LLMError(f"Gemini output did not match {schema.__name__}: {e}") from e

    def web_lookup(self, question: str, max_searches: int = 3) -> dict:
        """Grounded with Google Search. Structured output isn't combined with search, so we ask for
        JSON in the text and parse it."""
        from google.genai import types

        if self._search_unavailable:
            return {}
        config = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
        try:
            resp = self._generate(self.settings.gemini_model, question, config, attempts=1)
        except LLMError as e:
            if "429" in str(e):  # search grounding isn't included in many free plans
                log.info("Gemini Google Search grounding unavailable on this plan; using free methods only")
                self._search_unavailable = True
                return {}
            raise
        return _first_json_object(resp.text or "")


# ======================================================================= Anthropic


class AnthropicLLM:
    """Claude via the Anthropic SDK (structured outputs + server-side refusal fallbacks)."""

    FALLBACK_BETA = "server-side-fallback-2026-07-01"

    def __init__(self, client=None):
        self._client = client
        self.settings = get_settings()

    @property
    def client(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(max_retries=3)
        return self._client

    def parse(self, schema: type[T], *, system: str, content: str, pdf: bytes | None = None,
              fast: bool = False, effort: str = "medium", max_tokens: int = 8000) -> T:
        import anthropic

        model = self.settings.claude_model_fast if fast else self.settings.claude_model
        user_content: str | list = content
        if pdf:
            user_content = [
                {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                "data": base64.standard_b64encode(pdf).decode()}},
                {"type": "text", "text": content},
            ]
        extra = {"betas": [self.FALLBACK_BETA], "fallbacks": "default"} if self.settings.claude_fallbacks else {}
        try:
            resp = self.client.beta.messages.parse(
                model=model, max_tokens=max_tokens, system=system,
                messages=[{"role": "user", "content": user_content}],
                output_format=schema, output_config={"effort": effort}, **extra,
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
        import anthropic

        try:
            resp = self.client.messages.create(
                model=self.settings.claude_model_fast, max_tokens=4000, output_config={"effort": "low"},
                tools=[{"type": "web_search_20260318", "name": "web_search", "max_uses": max_searches}],
                messages=[{"role": "user", "content": question}],
            )
        except anthropic.APIError as e:
            raise LLMError(f"web lookup failed: {e}") from e
        return _first_json_object("".join(b.text for b in resp.content if getattr(b, "type", "") == "text"))


# ======================================================================= factory

_llm = None


def get_llm():
    global _llm
    if _llm is None:
        provider = get_settings().llm_provider.lower()
        if provider == "gemini":
            _llm = GeminiLLM()
        elif provider in ("anthropic", "claude"):
            _llm = AnthropicLLM()
        else:
            raise LLMError(f"Unknown LLM_PROVIDER {provider!r} (use 'gemini' or 'anthropic')")
    return _llm


def set_llm(llm) -> None:
    """Tests inject a fake."""
    global _llm
    _llm = llm
