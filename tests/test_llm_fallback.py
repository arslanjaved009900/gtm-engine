"""The AI fallback (ChatGPT / DeepSeek): routing, the sticky switch, schemas per provider, retries, costs.
Every HTTP call is mocked: no network, no keys."""

import json

import anthropic
import httpx2 as httpx
import pytest

from gtm.config import Settings
from gtm.llm import ClaudeLLM, LLMError, OutOfCredit, is_out_of_credit
from gtm.llm_fallback import (NO_WEB_NOTE, PROVIDERS, FallbackLLM, OpenAICompatLLM, claude_failure,
                              fallback_cost, fallback_from_env, make_llm)
from gtm.schemas import Outcome

CREDIT_BODY = {"type": "error", "error": {"type": "invalid_request_error",
                                          "message": "Your credit balance is too low to access the Anthropic API."}}
GOOD = {"outcome": "Faster close", "evidence": "P1"}


def claude_msg(text):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 20}}


def chat(content, usage=None, finish="stop"):
    return {"id": "c1", "object": "chat.completion", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 1000, "completion_tokens": 500}}


class Claude:
    """A mocked Anthropic API: `answers` is a list of (status, body) served in order."""

    def __init__(self, answers):
        self.answers, self.sent = list(answers), []
        api = anthropic.Anthropic(api_key="test", base_url="https://api.test", max_retries=0,
                                  http_client=httpx.Client(transport=httpx.MockTransport(self.handler)))
        self.llm = ClaudeLLM(Settings(), client=api)

    def handler(self, request):
        self.sent.append(json.loads(request.content))
        status, body = self.answers.pop(0) if self.answers else (200, claude_msg(json.dumps(GOOD)))
        return httpx.Response(status, json=body)


class Compat:
    """A mocked OpenAI / DeepSeek chat-completions API."""

    def __init__(self, answers, provider="openai", model=None):
        self.answers, self.sent, self.paths = list(answers), [], []
        http = httpx.Client(transport=httpx.MockTransport(self.handler))
        self.llm = OpenAICompatLLM(PROVIDERS[provider], "sk-test", model, Settings(), http=http,
                                   sleep=lambda s: None)

    def handler(self, request):
        self.paths.append(request.url.path)
        assert request.headers["authorization"] == "Bearer sk-test"
        self.sent.append(json.loads(request.content) if request.content else None)
        status, body = self.answers.pop(0)
        return httpx.Response(status, json=body)


def pair(claude_answers, fb_answers, provider="openai"):
    c, f = Claude(claude_answers), Compat(fb_answers, provider)
    return FallbackLLM(c.llm, f.llm), c, f


# --------------------------------------------------------------------------- routing
def test_out_of_credit_goes_to_the_fallback_and_stays_there():
    llm, c, f = pair([(400, CREDIT_BODY)], [(200, chat(json.dumps(GOOD))), (200, chat(json.dumps(GOOD)))])
    assert llm.structured(system="S", prompt="p", schema=Outcome, effort="high") == Outcome(**GOOD)
    assert llm.structured(system="S", prompt="p", schema=Outcome, effort="high") == Outcome(**GOOD)
    assert len(c.sent) == 1 and len(f.sent) == 2            # Anthropic asked once, never again
    assert llm.claude_off == "credit" and not llm.out_of_credit
    assert llm.notices == ["Claude is out of credit; writing with ChatGPT (OpenAI) (gpt-4.1) instead"]


@pytest.mark.parametrize("status,body", [
    (401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}),
    (403, {"type": "error", "error": {"type": "permission_error", "message": "no"}}),
])
def test_a_refused_claude_key_goes_to_the_fallback_for_the_run(status, body):
    llm, c, f = pair([(status, body)], [(200, chat(json.dumps(GOOD)))] * 2)
    llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert len(c.sent) == 1 and len(f.sent) == 2 and llm.claude_off == "refused"
    assert "key was refused" in llm.notice


@pytest.mark.parametrize("status", [500, 529])
def test_an_overloaded_claude_uses_the_fallback_for_that_call_only(status):
    err = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    llm, c, f = pair([(status, err)], [(200, chat(json.dumps(GOOD)))])
    llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    llm.structured(system="S", prompt="p", schema=Outcome, effort="high")   # Claude answers this one
    assert len(c.sent) == 2 and len(f.sent) == 1 and llm.claude_off is None
    assert "busy or down" in llm.notice


def test_a_bad_answer_from_claude_is_not_sent_to_the_fallback():
    refusal = claude_msg("")
    refusal["stop_reason"] = "refusal"
    refusal["content"] = []
    llm, c, f = pair([(200, refusal)], [])
    with pytest.raises(LLMError, match="declined"):
        llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert f.sent == []


def test_both_out_means_out_of_credit_as_before():
    llm, c, f = pair([(400, CREDIT_BODY)], [(401, {"error": {"message": "Incorrect API key"}})])
    with pytest.raises(OutOfCredit) as e:
        llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert is_out_of_credit(e.value) and llm.out_of_credit
    with pytest.raises(OutOfCredit):                       # nothing is asked again
        llm.research(system="S", prompt="p", effort="high")
    assert len(c.sent) == 1 and len(f.sent) == 1 and llm.notices == []


def test_an_invalid_fallback_answer_is_a_task_error_not_out_of_credit():
    llm, _, f = pair([(400, CREDIT_BODY)], [(200, chat("nope")), (200, chat('{"outcome": 1}'))])
    with pytest.raises(LLMError) as e:
        llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert not is_out_of_credit(e.value) and not llm.out_of_credit and len(f.sent) == 2


def test_the_autopilot_switch_still_stops_every_call():
    llm, c, f = pair([], [])
    llm.out_of_credit = True
    with pytest.raises(OutOfCredit):
        llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert c.sent == [] and f.sent == []


# --------------------------------------------------------------------------- schemas per provider
def test_openai_gets_the_pydantic_schema_as_json_schema():
    f = Compat([(200, chat(json.dumps(GOOD)))])
    assert f.llm.structured(system="SYS", prompt="hi", schema=Outcome, effort="high") == Outcome(**GOOD)
    body = f.sent[0]
    assert f.paths == ["/v1/chat/completions"]
    assert body["model"] == "gpt-4.1" and body["messages"][0] == {"role": "system", "content": "SYS"}
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["name"] == "Outcome"
    assert fmt["json_schema"]["strict"] is False
    assert fmt["json_schema"]["schema"] == Outcome.model_json_schema()
    assert "reasoning_effort" not in body and body["max_completion_tokens"] == 16000


def test_openai_reasoning_models_get_the_effort():
    f = Compat([(200, chat(json.dumps(GOOD)))], model="gpt-5-mini")
    f.llm.structured(system="S", prompt="p", schema=Outcome, effort="max")
    assert f.sent[0]["reasoning_effort"] == "high"


def test_deepseek_uses_json_mode_with_the_schema_in_the_prompt():
    f = Compat([(200, chat("```json\n" + json.dumps(GOOD) + "\n```"))], provider="deepseek")
    assert f.llm.structured(system="SYS", prompt="p", schema=Outcome, effort="high") == Outcome(**GOOD)
    body = f.sent[0]
    assert f.paths == ["/chat/completions"] and body["model"] == "deepseek-chat"
    assert body["response_format"] == {"type": "json_object"}
    assert "JSON schema" in body["messages"][0]["content"] and '"outcome"' in body["messages"][0]["content"]
    assert body["max_tokens"] == 8192 and "reasoning_effort" not in body


def test_invalid_json_is_retried_once_with_the_error():
    f = Compat([(200, chat('{"outcome": "x"}')), (200, chat(json.dumps(GOOD)))])
    assert f.llm.structured(system="S", prompt="p", schema=Outcome, effort="high") == Outcome(**GOOD)
    retry = f.sent[1]["messages"]
    assert retry[-2] == {"role": "assistant", "content": '{"outcome": "x"}'}
    assert "did not validate" in retry[-1]["content"] and "evidence" in retry[-1]["content"]


def test_a_busy_fallback_is_retried_then_given_up():
    f = Compat([(503, {"error": {"message": "busy"}}), (200, chat(json.dumps(GOOD)))])
    assert f.llm.structured(system="S", prompt="p", schema=Outcome, effort="high") == Outcome(**GOOD)


# --------------------------------------------------------------------------- research
def test_research_on_the_fallback_says_no_web_search_was_done():
    llm, c, f = pair([(400, CREDIT_BODY)], [(200, chat("Acme sells widgets. NOTHING FOUND on news."))])
    text = llm.research(system="RS", prompt="Research Acme", effort="medium", task="account_research")
    assert text.startswith(NO_WEB_NOTE.format(label="ChatGPT (OpenAI)", model="gpt-4.1"))
    assert "NOTHING FOUND" in text                       # the researcher's marker still reads
    body = f.sent[0]
    assert "tools" not in body and "response_format" not in body
    assert "no web search" in body["messages"][0]["content"]


# --------------------------------------------------------------------------- costs
def test_costs_count_both_providers():
    llm, c, f = pair([(400, CREDIT_BODY)], [(200, chat(json.dumps(GOOD), usage={
        "prompt_tokens": 1_000_000, "completion_tokens": 1_000_000, "prompt_tokens_details": {"cached_tokens": 0}}))])
    llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert llm.cost_usd == pytest.approx(10.0)            # gpt-4.1: $2 in + $8 out per million
    assert llm.cost_by_task["Outcome/gpt-4.1"] == pytest.approx(10.0)


def test_deepseek_cache_hits_are_cheaper_and_prices_can_be_overridden(monkeypatch):
    p = PROVIDERS["deepseek"]
    usage = {"prompt_tokens": 1_000_000, "prompt_cache_hit_tokens": 1_000_000, "completion_tokens": 0}
    assert fallback_cost(usage, "deepseek-chat", p) == pytest.approx(0.028)
    monkeypatch.setenv("GTM_LLM_FALLBACK_PRICES", '{"deepseek-chat": [1, 2, 0.5]}')
    assert fallback_cost(usage, "deepseek-chat", p) == pytest.approx(0.5)
    assert fallback_cost({"prompt_tokens": 1_000_000}, "some-new-model", p) == pytest.approx(1.0)


def test_autopilot_budget_sees_fallback_spend():
    from gtm.jobs import _claude_items
    llm, _, _ = pair([(400, CREDIT_BODY)], [(200, chat(json.dumps(GOOD)))])
    llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    items = _claude_items(llm)
    assert set(items) == {"gpt-4.1"} and items["gpt-4.1"] == pytest.approx(llm.cost_usd)


# --------------------------------------------------------------------------- configuration
@pytest.fixture
def clean_env(monkeypatch):
    for k in ("GTM_LLM_FALLBACK", "GTM_LLM_FALLBACK_MODEL", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
              "GTM_LLM_FALLBACK_ACME", "DEEPSEEK_API_KEY_ACME"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_no_fallback_configured_is_plain_claude(clean_env):
    claude = Claude([]).llm
    assert make_llm(Settings(), "acme", claude=claude) is claude
    clean_env.setenv("GTM_LLM_FALLBACK", "openai")          # chosen but no key: still plain Claude
    assert make_llm(Settings(), "acme", claude=claude) is claude


def test_the_fallback_is_read_per_client(clean_env):
    clean_env.setenv("GTM_LLM_FALLBACK", "openai")
    clean_env.setenv("OPENAI_API_KEY", "sk-1")
    clean_env.setenv("GTM_LLM_FALLBACK_ACME", "deepseek")
    clean_env.setenv("DEEPSEEK_API_KEY_ACME", "sk-2")
    clean_env.setenv("GTM_LLM_FALLBACK_MODEL", "deepseek-reasoner")
    fb = fallback_from_env(Settings(), "acme")
    assert fb.provider.name == "deepseek" and fb.model == "deepseek-reasoner"
    other = fallback_from_env(Settings(), "other")
    assert other.provider.name == "openai"
    wrapped = make_llm(Settings(), "acme", claude=Claude([]).llm)
    assert isinstance(wrapped, FallbackLLM)


def test_claude_failure_kinds():
    assert claude_failure(OutOfCredit()) == "credit"
    assert claude_failure(ValueError("x")) is None


def test_key_check_lists_models(monkeypatch):
    f = Compat([(200, {"data": [{"id": "gpt-4.1"}]})])
    assert f.llm.check() == "accepted by ChatGPT (OpenAI); gpt-4.1 available"
    assert f.paths == ["/v1/models"]
    bad = Compat([(401, {"error": {"message": "bad"}})], provider="deepseek")
    with pytest.raises(Exception, match="key refused by DeepSeek"):
        bad.llm.check()
