import json
from types import SimpleNamespace

import pytest
from google.genai import errors

from app.llm import GeminiLLM, LLMError, inline_refs
from app.prompts import FilterVerdict, Profile, Research


class FakeModels:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(text=r, candidates=[SimpleNamespace(finish_reason="STOP")])


def _llm(replies, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    fake = SimpleNamespace(models=FakeModels(replies))
    llm = GeminiLLM(client=fake)
    llm.settings = llm.settings.model_copy(update={"gemini_min_interval_seconds": 0})
    return llm, fake.models


def test_inline_refs_removes_all_refs():
    for model in (Profile, Research):
        s = json.dumps(inline_refs(model.model_json_schema()))
        assert "$ref" not in s and "$defs" not in s


def test_gemini_parse_structured(monkeypatch):
    llm, models = _llm([json.dumps({"website_matches_company": True, "fit": True, "has_tech_product": True,
                                    "likely_needs_backend": True, "reason": "SaaS"})], monkeypatch)
    v = llm.parse(FilterVerdict, system="sys", content="text", fast=True)
    assert v.fit is True
    cfg = models.calls[0]["config"]
    assert cfg.response_mime_type == "application/json" and cfg.system_instruction == "sys"
    assert "fit" in cfg.response_json_schema["properties"]


def test_gemini_pdf_and_retry_on_429(monkeypatch):
    err = errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
    ok = json.dumps({"website_matches_company": True, "fit": False, "has_tech_product": False, "likely_needs_backend": False, "reason": "x"})
    llm, models = _llm([err, ok], monkeypatch)
    v = llm.parse(FilterVerdict, system="s", content="c", pdf=b"%PDF-1.4")
    assert v.fit is False and len(models.calls) == 2
    assert len(models.calls[1]["contents"]) == 2  # pdf part + text


def test_gemini_bad_output_raises(monkeypatch):
    llm, _ = _llm(["not json"], monkeypatch)
    with pytest.raises(LLMError):
        llm.parse(FilterVerdict, system="s", content="c")


def test_gemini_switches_model_on_503(monkeypatch):
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})
    ok = json.dumps({"website_matches_company": True, "fit": True, "has_tech_product": True,
                     "likely_needs_backend": True, "reason": "x"})
    llm, models = _llm([busy, ok], monkeypatch)
    llm.parse(FilterVerdict, system="s", content="c", fast=True)
    used = [c["model"] for c in models.calls]
    assert used[0] != used[1]  # moved to a different model instead of waiting
    assert models.calls[0]["config"].automatic_function_calling.disable is True


def _pool(replies_per_key, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    fakes = [SimpleNamespace(models=FakeModels(r)) for r in replies_per_key]
    llm = GeminiLLM(clients=fakes)
    llm.settings = llm.settings.model_copy(update={"gemini_min_interval_seconds": 0})
    return llm, [f.models for f in fakes]


OK_VERDICT = json.dumps({"website_matches_company": True, "fit": True, "has_tech_product": True,
                         "likely_needs_backend": True, "reason": "x"})
QUOTA = errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
BUSY = errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})


def test_gemini_pool_429_tries_next_key_same_model(monkeypatch):
    llm, (k1, k2) = _pool([[QUOTA], [OK_VERDICT]], monkeypatch)
    llm.parse(FilterVerdict, system="s", content="c", fast=True)
    assert len(k1.calls) == 1 and len(k2.calls) == 1
    assert k1.calls[0]["model"] == k2.calls[0]["model"]  # same model, other account's quota


def test_gemini_pool_resting_key_is_skipped(monkeypatch):
    llm, (k1, k2) = _pool([[QUOTA], [OK_VERDICT, OK_VERDICT]], monkeypatch)
    llm.parse(FilterVerdict, system="s", content="c", fast=True)
    llm.parse(FilterVerdict, system="s", content="c", fast=True)
    assert len(k1.calls) == 1 and len(k2.calls) == 2  # key 1 rests after its 429


def test_gemini_pool_spreads_load(monkeypatch):
    llm, keys = _pool([[OK_VERDICT] * 2 for _ in range(3)], monkeypatch)
    llm.settings = llm.settings.model_copy(update={"gemini_min_interval_seconds": 5})
    for _ in range(6):
        llm.parse(FilterVerdict, system="s", content="c", fast=True)
    assert [len(k.calls) for k in keys] == [2, 2, 2]


def test_gemini_pool_503_moves_to_next_model_not_key(monkeypatch):
    llm, (k1, k2) = _pool([[BUSY], [OK_VERDICT]], monkeypatch)
    llm.settings = llm.settings.model_copy(update={"gemini_min_interval_seconds": 5})
    llm.parse(FilterVerdict, system="s", content="c", fast=True)
    # 503 means the model is overloaded for everyone, so the next try is another model
    models = [c["model"] for c in k1.calls + k2.calls]
    assert len(models) == 2 and models[0] != models[1]


def test_gemini_keys_setting_merges_and_dedupes():
    from app.config import Settings

    s = Settings(gemini_api_key="a", gemini_api_keys=" b, a ,,c ")
    assert s.gemini_keys == ["a", "b", "c"]


# ---------------------------------------------------------------- Groq / Cerebras (OpenAI-compatible)

import httpx  # noqa: E402

from app.llm import ChainLLM, OpenAICompatLLM  # noqa: E402

VERDICT = {"website_matches_company": True, "fit": True, "has_tech_product": True,
           "likely_needs_backend": True, "reason": "SaaS"}


def _ok(payload, finish="stop"):
    return httpx.Response(200, json={"choices": [{"finish_reason": finish,
                                                  "message": {"content": json.dumps(payload)}}]})


def _compat(handler, monkeypatch, cerebras=True):
    monkeypatch.setattr("time.sleep", lambda s: None)
    calls = []

    def record(request):
        calls.append({"host": request.url.host, "auth": request.headers["authorization"],
                      "body": json.loads(request.content)})
        return handler(request, len(calls))

    llm = OpenAICompatLLM.__new__(OpenAICompatLLM)
    from app.config import get_settings
    llm.settings = get_settings().model_copy(update={
        "groq_api_key": "gk", "cerebras_api_key": "ck" if cerebras else None,
        "openai_compat_min_interval_seconds": 0})
    monkeypatch.setattr("app.llm.get_settings", lambda: llm.settings)
    llm.__init__(first="groq", client=httpx.Client(transport=httpx.MockTransport(record)))
    return llm, calls


def test_compat_parse_sends_schema_and_validates(monkeypatch):
    llm, calls = _compat(lambda req, n: _ok(VERDICT), monkeypatch)
    v = llm.parse(FilterVerdict, system="sys", content="text", fast=True)
    assert v.fit is True
    c = calls[0]
    assert c["host"] == "api.groq.com" and c["auth"] == "Bearer gk"
    assert c["body"]["model"] == "openai/gpt-oss-20b" and c["body"]["reasoning_effort"] == "low"
    assert c["body"]["response_format"]["type"] == "json_schema"
    assert "fit" in c["body"]["response_format"]["json_schema"]["schema"]["properties"]
    assert c["body"]["messages"][0]["content"].startswith("sys")


def test_compat_429_cools_model_and_next_call_skips_it(monkeypatch):
    def handler(req, n):
        if n == 1:
            return httpx.Response(429, headers={"retry-after": "600"}, json={"error": "rate"})
        return _ok(VERDICT)

    llm, calls = _compat(handler, monkeypatch)
    llm.parse(FilterVerdict, system="s", content="c")
    llm.parse(FilterVerdict, system="s", content="c")
    models = [c["body"]["model"] for c in calls]
    assert models == ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "openai/gpt-oss-20b"]


def test_compat_falls_through_to_cerebras(monkeypatch):
    def handler(req, n):
        if req.url.host == "api.groq.com":
            return httpx.Response(503, text="over capacity")
        return _ok(VERDICT)

    llm, calls = _compat(handler, monkeypatch)
    llm.parse(FilterVerdict, system="s", content="c")
    assert calls[-1]["host"] == "api.cerebras.ai" and calls[-1]["auth"] == "Bearer ck"


def test_compat_retries_without_json_schema_when_unsupported(monkeypatch):
    def handler(req, n):
        if json.loads(req.content)["response_format"]["type"] == "json_schema":
            return httpx.Response(400, text='{"error":"response_format json_schema is not supported"}')
        return _ok(VERDICT)

    llm, calls = _compat(handler, monkeypatch)
    llm.parse(FilterVerdict, system="s", content="c")
    assert [c["body"]["response_format"]["type"] for c in calls] == ["json_schema", "json_object"]
    assert calls[0]["body"]["model"] == calls[1]["body"]["model"]


def test_compat_pdf_sent_as_text(monkeypatch):
    monkeypatch.setattr("app.llm._pdf_text", lambda pdf: "ASHA DEV RESUME")
    llm, calls = _compat(lambda req, n: _ok(VERDICT), monkeypatch)
    llm.parse(FilterVerdict, system="s", content="extract", pdf=b"%PDF-1.4")
    user = calls[0]["body"]["messages"][1]["content"]
    assert "ASHA DEV RESUME" in user and "extract" in user


def test_compat_all_fail_raises(monkeypatch):
    llm, _ = _compat(lambda req, n: httpx.Response(429, headers={"retry-after": "86400"}), monkeypatch,
                     cerebras=False)
    with pytest.raises(LLMError):
        llm.parse(FilterVerdict, system="s", content="c")


def test_compat_without_keys_raises(monkeypatch):
    llm, _ = _compat(lambda req, n: _ok(VERDICT), monkeypatch)
    llm.endpoints = []
    with pytest.raises(LLMError, match="GROQ_API_KEY"):
        llm.parse(FilterVerdict, system="s", content="c")


def test_chain_uses_next_provider():
    class Broken:
        def parse(self, schema, **kw):
            raise LLMError("down")

    class Works:
        def parse(self, schema, **kw):
            return schema.model_validate(VERDICT)

    assert ChainLLM([Broken(), Works()]).parse(FilterVerdict, system="s", content="c").fit is True
