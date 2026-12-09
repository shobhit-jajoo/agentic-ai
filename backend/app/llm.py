"""LLM providers behind one interface.

    llm.parse(Schema, system=..., content="text", pdf=b"..."|None, fast=bool, effort="low|medium")
        -> validated Pydantic object (structured output)
    llm.web_lookup(question) -> dict parsed from a web-grounded answer

LLM_PROVIDER=gemini (default), groq, cerebras or anthropic. Callers never touch a provider SDK directly.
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
    """Google Gemini via the google-genai SDK. Free tier friendly: a pool of API keys (one per Google
    account), client-side pacing per key, and switching key/model on 429/5xx instead of waiting."""

    def __init__(self, client=None, clients=None):
        self.settings = get_settings()
        self._clients = list(clients) if clients is not None else ([client] if client is not None else None)
        self._lock = threading.Lock()
        self._next_free: list[float] = []  # per key: earliest monotonic time it may be called again
        self._rest_until: dict[tuple[int, str], float] = {}  # (key index, model) -> monotonic time
        self._search_unavailable = False

    @property
    def clients(self) -> list:
        if self._clients is None:
            from google import genai
            from google.genai import types

            keys = self.settings.gemini_keys
            if not keys:
                raise LLMError("GEMINI_API_KEY is not set in .env")
            # Our _generate() owns retries/backoff; the SDK's own retries would multiply the wait.
            opts = types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1))
            self._clients = [genai.Client(api_key=k, http_options=opts) for k in keys]
            if len(keys) > 1:
                log.info("Gemini: pooling %d API keys", len(keys))
        if len(self._next_free) != len(self._clients):
            self._next_free = [0.0] * len(self._clients)
        return self._clients

    def _acquire(self, model: str, skip: set[int]) -> int | None:
        """Pick the least busy key that isn't resting for this model, reserve its next slot, and wait
        for that slot (outside the lock, so other threads can use other keys meanwhile)."""
        n = len(self.clients)
        with self._lock:
            now = time.monotonic()
            ready = [i for i in range(n) if i not in skip and self._rest_until.get((i, model), 0.0) <= now]
            if not ready:
                return None
            i = min(ready, key=lambda k: self._next_free[k])
            start = max(now, self._next_free[i])
            self._next_free[i] = start + self.settings.gemini_min_interval_seconds
        if start > now:
            time.sleep(start - now)
        return i

    def _models_for(self, primary: str) -> list[str]:
        """Primary first, then the fallbacks. Each model has its own free quota and load."""
        return list(dict.fromkeys([primary, *self.settings.gemini_fallback_models]))

    def _generate(self, model: str, contents, config, attempts: int = 4):
        """429 (this key's quota) -> rest that key for this model and try the next key.
        5xx (the model is overloaded for everyone) -> try the next model.
        Back off only after every key and model failed."""
        from google.genai import errors

        if hasattr(config, "automatic_function_calling"):
            from google.genai import types

            config.automatic_function_calling = types.AutomaticFunctionCallingConfig(disable=True)
        models = self._models_for(model) if attempts > 1 else [model]
        many = len(self.clients) > 1
        delay, last_err = 20.0, None
        for round_ in range(attempts):
            for m in models:
                tried: set[int] = set()
                while (i := self._acquire(m, tried)) is not None:
                    tried.add(i)
                    try:
                        resp = self.clients[i].models.generate_content(model=m, contents=contents, config=config)
                        if m != model:
                            log.info("Gemini: used fallback model %s", m)
                        return resp
                    except errors.APIError as e:
                        if e.code not in (429, 500, 503, 504):
                            raise LLMError(f"Gemini API error {e.code}: {str(e)[:300]}") from e
                        last_err = e
                        if e.code == 429:
                            self._rest_until[(i, m)] = time.monotonic() + self.settings.gemini_key_rest_seconds
                            log.info("Gemini 429 on %s%s", m, f" with key #{i + 1}, trying next key" if many else "")
                            continue
                        log.info("Gemini %s on %s, trying next model", e.code, m)
                    except Exception as e:  # network errors
                        last_err = e
                        log.info("Gemini request error on %s: %s", m, e)
                    break
            if round_ < attempts - 1:
                log.info("Gemini: all keys and models busy, waiting %.0fs", delay)
                time.sleep(delay)
                delay = min(delay * 2, 120)
        code = getattr(last_err, "code", "")
        raise LLMError(f"Gemini API error {code}: {str(last_err)[:300]}") from last_err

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


# ======================================================================= Groq / Cerebras (OpenAI-compatible)


def _pdf_text(pdf: bytes) -> str:
    import io

    from pypdf import PdfReader

    try:
        return "\n".join((page.extract_text() or "") for page in PdfReader(io.BytesIO(pdf)).pages)
    except Exception as e:
        raise LLMError(f"Could not read text from the PDF: {e}") from e


class _Endpoint:
    def __init__(self, name: str, base_url: str, api_key: str, model: str, model_fast: str, extra: list[str]):
        self.name, self.base_url, self.api_key = name, base_url.rstrip("/"), api_key
        self.model, self.model_fast, self.extra = model, model_fast, extra
        self.last_call = 0.0

    def models_for(self, fast: bool) -> list[str]:
        first = [self.model_fast, self.model] if fast else [self.model, self.model_fast]
        return list(dict.fromkeys([*first, *self.extra]))


class OpenAICompatLLM:
    """Free OpenAI-compatible APIs (Groq, then Cerebras) over plain httpx.

    Every (provider, model) pair has its own free quota. A pair that returns 429/5xx is put on a cooldown
    (Retry-After when given) and skipped until it ends, so later calls go straight to one that works."""

    ENDPOINTS = {
        "groq": "https://api.groq.com/openai/v1",
        "cerebras": "https://api.cerebras.ai/v1",
    }

    def __init__(self, first: str = "groq", client=None):
        self.settings = get_settings()
        self._client = client
        self._lock = threading.Lock()
        self._cooldown: dict[tuple[str, str], float] = {}
        self._no_json_schema: set[tuple[str, str]] = set()
        s = self.settings
        configured = {
            "groq": (s.groq_api_key, s.groq_model, s.groq_model_fast, s.groq_extra_models),
            "cerebras": (s.cerebras_api_key, s.cerebras_model, s.cerebras_model_fast, s.cerebras_extra_models),
        }
        order = [first, *[n for n in self.ENDPOINTS if n != first]]
        self.endpoints = [
            _Endpoint(n, self.ENDPOINTS[n], configured[n][0], *configured[n][1:])
            for n in order if configured[n][0]
        ]

    @property
    def client(self):
        if self._client is None:
            import httpx

            self._client = httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))
        return self._client

    def _pace(self, ep: _Endpoint):
        with self._lock:
            wait = self.settings.openai_compat_min_interval_seconds - (time.monotonic() - ep.last_call)
            if wait > 0:
                time.sleep(wait)
            ep.last_call = time.monotonic()

    def _cool(self, key: tuple[str, str], seconds: float):
        with self._lock:
            self._cooldown[key] = time.monotonic() + seconds

    def _cooling(self, key: tuple[str, str]) -> float:
        return max(0.0, self._cooldown.get(key, 0.0) - time.monotonic())

    @staticmethod
    def _retry_after(resp) -> float:
        try:
            return min(float(resp.headers.get("retry-after", "")), 6 * 3600)
        except ValueError:
            return 60.0

    def _call(self, ep: _Endpoint, model: str, messages: list, schema: type[BaseModel], effort: str,
              max_tokens: int) -> str:
        """One request. Returns the message text, or raises _Retryable/LLMError."""
        body = {"model": model, "messages": messages, "max_completion_tokens": max(max_tokens * 2, 8192),
                "temperature": 0.3}
        if "gpt-oss" in model:
            body["reasoning_effort"] = effort if effort in ("low", "medium", "high") else "medium"
        key = (ep.name, model)
        if key in self._no_json_schema:
            body["response_format"] = {"type": "json_object"}
        else:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": schema.__name__, "strict": False, "schema": inline_refs(schema.model_json_schema())}}
        self._pace(ep)
        resp = self.client.post(f"{ep.base_url}/chat/completions", json=body,
                                headers={"Authorization": f"Bearer {ep.api_key}"})
        if resp.status_code == 200:
            choice = (resp.json().get("choices") or [{}])[0]
            if choice.get("finish_reason") == "length":
                raise _Retryable(f"{ep.name}/{model}: output hit the token limit")
            return (choice.get("message") or {}).get("content") or ""
        detail = resp.text[:300]
        if resp.status_code == 400 and key not in self._no_json_schema and (
                "response_format" in detail or "json_schema" in detail) and "json_validate_failed" not in detail:
            self._no_json_schema.add(key)  # model lacks JSON-schema mode: retry at once in plain JSON mode
            return self._call(ep, model, messages, schema, effort, max_tokens)
        if resp.status_code == 429:
            self._cool(key, self._retry_after(resp))
        elif resp.status_code >= 500:
            self._cool(key, 30.0)
        elif resp.status_code in (401, 403):
            log.warning("%s rejected the API key (HTTP %s); skipping it for this session", ep.name, resp.status_code)
            for m in ep.models_for(False):
                self._cool((ep.name, m), 24 * 3600)
        raise _Retryable(f"{ep.name}/{model} HTTP {resp.status_code}: {detail}")

    def parse(self, schema: type[T], *, system: str, content: str, pdf: bytes | None = None,
              fast: bool = False, effort: str = "medium", max_tokens: int = 8000) -> T:
        if not self.endpoints:
            raise LLMError("No free LLM key set: add GROQ_API_KEY (or CEREBRAS_API_KEY) to .env")
        if pdf:  # these APIs take no PDFs: send the text layer instead
            content = f"Resume text (extracted from the PDF):\n\n{_pdf_text(pdf)}\n\n{content}"
        schema_json = json.dumps(inline_refs(schema.model_json_schema()), separators=(",", ":"))
        messages = [
            {"role": "system", "content": f"{system}\n\nReply with only one JSON object that matches this JSON "
                                          f"schema (no prose, no code fences):\n{schema_json}"},
            {"role": "user", "content": content},
        ]
        effort = "low" if fast else effort
        last_err = "no model available"
        for round_ in range(3):
            soonest = None
            for ep in self.endpoints:
                for model in ep.models_for(fast):
                    wait = self._cooling((ep.name, model))
                    if wait:
                        soonest = wait if soonest is None else min(soonest, wait)
                        continue
                    try:
                        text = self._call(ep, model, messages, schema, effort, max_tokens)
                        result = self._validate(schema, text)
                    except _Retryable as e:
                        last_err = str(e)
                        log.info("LLM: %s; trying next model", last_err[:160])
                        continue
                    except Exception as e:  # network errors, bad output
                        last_err = f"{ep.name}/{model}: {e}"
                        log.info("LLM: %s; trying next model", last_err[:160])
                        continue
                    if (ep, model) != (self.endpoints[0], self.endpoints[0].models_for(fast)[0]):
                        log.info("LLM: used %s/%s", ep.name, model)
                    return result
            # everything failed or is cooling down: wait only for a short cooldown, never for a daily limit
            if round_ == 2 or soonest is None or soonest > 90:
                break
            log.info("LLM: all free models busy, waiting %.0fs", soonest)
            time.sleep(soonest + 0.5)
        raise LLMError(f"All free LLM models failed or are rate limited (last: {last_err[:300]})")

    @staticmethod
    def _validate(schema: type[T], text: str) -> T:
        try:
            return schema.model_validate_json(text)
        except Exception:
            data = _first_json_object(text)
            if not data:
                raise LLMError(f"output was not JSON for {schema.__name__}")
            return schema.model_validate(data)

    def web_lookup(self, question: str, max_searches: int = 3) -> dict:
        return {}  # no free web search on these APIs; the pipeline uses its free methods


class _Retryable(Exception):
    pass


class ChainLLM:
    """Try providers in order; the next one takes over when one fails (e.g. Groq, then Gemini)."""

    def __init__(self, providers: list):
        self.providers = providers

    def parse(self, schema: type[T], **kwargs) -> T:
        errors_ = []
        for p in self.providers:
            try:
                return p.parse(schema, **kwargs)
            except LLMError as e:
                errors_.append(f"{type(p).__name__}: {e}")
                log.info("LLM: %s failed, trying next provider", type(p).__name__)
        raise LLMError(" | ".join(errors_))

    def web_lookup(self, question: str, max_searches: int = 3) -> dict:
        for p in self.providers:
            try:
                result = p.web_lookup(question, max_searches)
            except LLMError:
                continue
            if result:
                return result
        return {}


# ======================================================================= factory

_llm = None


def get_llm():
    global _llm
    if _llm is None:
        settings = get_settings()
        provider = settings.llm_provider.lower()
        if provider == "gemini":
            _llm = GeminiLLM()
        elif provider in ("anthropic", "claude"):
            _llm = AnthropicLLM()
        elif provider in OpenAICompatLLM.ENDPOINTS:
            _llm = OpenAICompatLLM(first=provider)
            if settings.llm_fallback_to_gemini and settings.gemini_keys:
                _llm = ChainLLM([_llm, GeminiLLM()])
        else:
            raise LLMError(f"Unknown LLM_PROVIDER {provider!r} (use 'gemini', 'groq', 'cerebras' or 'anthropic')")
    return _llm


def set_llm(llm) -> None:
    """Tests inject a fake."""
    global _llm
    _llm = llm
