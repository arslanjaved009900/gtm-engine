"""Checks the exact request ClaudeLLM sends, using a mocked HTTP transport (no network, no key)."""

import json

import anthropic
import httpx2 as httpx
import pytest

from gtm.config import Settings
from gtm.llm import ClaudeLLM, LLMError
from gtm.schemas import Outcome


def message(content, stop_reason="end_turn"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": content, "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 20}}


def make_llm(responses):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request, json.loads(request.content)))
        return httpx.Response(200, json=responses.pop(0))

    client = anthropic.Anthropic(api_key="test", base_url="https://api.test",
                                 http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return ClaudeLLM(Settings(), client=client), sent


def test_structured_request_shape():
    llm, sent = make_llm([message([{"type": "text", "text": json.dumps(
        {"outcome": "Faster close", "evidence": "P1"})}])])
    out = llm.structured(system="SYS", prompt="hi", schema=Outcome, effort="high")
    assert out == Outcome(outcome="Faster close", evidence="P1")
    request, body = sent[0]
    assert body["model"] == "claude-opus-5-5"
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"]["effort"] == "high"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_refusal_raises():
    llm, _ = make_llm([message([], stop_reason="refusal")])
    with pytest.raises(LLMError, match="declined"):
        llm.structured(system="S", prompt="p", schema=Outcome, effort="high")


def test_research_resumes_after_pause_turn():
    llm, sent = make_llm([
        message([{"type": "text", "text": "Looking..."}], stop_reason="pause_turn"),
        message([{"type": "text", "text": "Notes with sources."}]),
    ])
    assert llm.research(system="S", prompt="p", effort="high") == "Notes with sources."
    assert len(sent) == 2
    second = sent[1][1]
    assert second["messages"][-1]["role"] == "assistant"
    assert {t["name"] for t in second["tools"]} == {"web_search", "web_fetch"}


@pytest.mark.parametrize("schema_name", ["BusinessBrain", "GeneralICP", "CampaignICP", "Sequence", "Critique",
                                         "Assessments", "Personalization"])
def test_every_agent_schema_builds_a_strict_request(schema_name):
    import gtm.schemas as s
    llm, sent = make_llm([message([{"type": "text", "text": "{}"}])])
    with pytest.raises(Exception):   # "{}" won't validate; we only inspect the request that was sent
        llm.structured(system="S", prompt="p", schema=getattr(s, schema_name), effort="high")
    schema = sent[0][1]["output_config"]["format"]["schema"]

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node.get("additionalProperties") is False
                assert set(node.get("required", [])) == set(node.get("properties", {}))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(schema)
