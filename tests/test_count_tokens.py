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


# ---------------------------------------------------------------- draws and no redraw


def reply_message(text, stop="end_turn", out=10):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)] if text is not None else [],
        usage=SimpleNamespace(input_tokens=100, output_tokens=out, cache_read_input_tokens=0,
                              cache_creation_input_tokens=0),
        stop_reason=stop,
    )


class DrawClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.drawn = 0
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **params):
        self.drawn += 1
        final = self.replies.pop(0)

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                return final

        return Stream()


def test_a_completion_records_its_draws():
    client = DrawClient([reply_message("", stop="max_tokens", out=64000), reply_message("{}")])
    gateway = Gateway(anthropic=AnthropicProvider(client=client), claude_code=object())
    done = gateway.complete(HAIKU, MESSAGES, max_tokens=64000)
    assert done.draws == 2 and client.drawn == 2


def test_with_redraw_off_a_cut_off_reply_is_one_draw_and_an_error_that_counts_it():
    from rlm.gateway import NoReply

    client = DrawClient([reply_message("part of an answer", stop="max_tokens", out=64000), reply_message("{}")])
    gateway = Gateway(anthropic=AnthropicProvider(client=client), claude_code=object())
    with pytest.raises(NoReply) as caught:
        gateway.complete(HAIKU, MESSAGES, max_tokens=64000, redraw=False)
    assert client.drawn == 1
    assert caught.value.draws == 1 and caught.value.cut_off is True
    assert caught.value.tokens_out == 64000


def test_with_redraw_off_a_whole_reply_is_returned_with_one_draw():
    client = DrawClient([reply_message("{}")])
    gateway = Gateway(anthropic=AnthropicProvider(client=client), claude_code=object())
    done = gateway.complete(HAIKU, MESSAGES, max_tokens=64000, redraw=False)
    assert done.draws == 1


def test_the_default_still_draws_a_second_time():
    from rlm.gateway import NoReply

    client = DrawClient([reply_message("", stop="max_tokens"), reply_message("", stop="max_tokens")])
    gateway = Gateway(anthropic=AnthropicProvider(client=client), claude_code=object())
    with pytest.raises(NoReply) as caught:
        gateway.complete(HAIKU, MESSAGES, max_tokens=100)
    assert client.drawn == 2 and caught.value.draws == 2
