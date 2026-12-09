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
