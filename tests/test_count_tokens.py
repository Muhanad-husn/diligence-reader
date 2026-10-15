"""Gateway.count_tokens: the free token count of a prompt, from the Anthropic Messages
count_tokens endpoint. Every test is free: the client is a fake and nothing is sent."""

from types import SimpleNamespace

import pytest

from rlm.gateway import Gateway, ProviderError
from rlm.providers import AnthropicProvider, BedrockProvider

HAIKU = "anthropic/claude-haiku-5-5"
BEDROCK_HAIKU = "bedrock/claude-haiku-5-5"
CODE_HAIKU = "claude-code/claude-haiku-5-5"
MESSAGES = [{"role": "user", "content": "USER WORDS"}]


class CountingClient:
    """Stands in for anthropic.Anthropic: count_tokens records its call and answers input_tokens."""

    def __init__(self, tokens=106_342, error=None):
        self.tokens = tokens
        self.error = error
        self.counted: list[dict] = []
        self.messages = SimpleNamespace(count_tokens=self._count, stream=self._no_stream)

    def _count(self, **params):
        self.counted.append(params)
        if self.error:
            raise self.error
        return SimpleNamespace(input_tokens=self.tokens)

    def _no_stream(self, **params):
        raise AssertionError("counting is not a model call")


def test_an_anthropic_model_is_counted_by_the_endpoint_and_nothing_is_drawn():
    client = CountingClient()
    gateway = Gateway(anthropic=AnthropicProvider(client=client), claude_code=object())
    assert gateway.count_tokens(HAIKU, "SYSTEM WORDS", MESSAGES) == 106_342
    [params] = client.counted
    assert params["model"] == "claude-haiku-5-5"
    assert params["system"] == "SYSTEM WORDS"
    assert params["messages"] == [{"role": "user", "content": "USER WORDS"}]
    assert "max_tokens" not in params


def test_an_empty_system_is_left_out_of_the_count_request():
    client = CountingClient()
    gateway = Gateway(anthropic=AnthropicProvider(client=client), claude_code=object())
    gateway.count_tokens(HAIKU, "", MESSAGES)
    assert "system" not in client.counted[0]


def test_a_route_with_no_counter_answers_none(monkeypatch):
    gateway = Gateway(api_key="k", claude_code=object(), anthropic=AnthropicProvider(client=CountingClient()))
    assert gateway.count_tokens(CODE_HAIKU, "s", MESSAGES) is None
    assert gateway.count_tokens("z-ai/glm-5.3-flash", "s", MESSAGES) is None


def test_bedrock_has_no_counter_of_the_same_shape_and_answers_none():
    client = SimpleNamespace(invoke_model=lambda **kw: (_ for _ in ()).throw(AssertionError("not a call")))
    gateway = Gateway(bedrock=BedrockProvider(client=client), claude_code=object())
    assert gateway.count_tokens(BEDROCK_HAIKU, "s", MESSAGES) is None


def test_a_refused_key_in_the_count_stops_the_run_like_any_call():
    class Refused(Exception):
        status_code = 401

    gateway = Gateway(anthropic=AnthropicProvider(client=CountingClient(error=Refused("bad key"))),
                      claude_code=object())
    with pytest.raises(ProviderError) as caught:
        gateway.count_tokens(HAIKU, "s", MESSAGES)
    assert caught.value.status == 401
