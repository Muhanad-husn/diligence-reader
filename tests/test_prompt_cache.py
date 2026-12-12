"""Prompt caching on the anthropic/ provider: the user content of a call that may be asked
again is cached, a call sent once is not, and the ledger row books the cache reads and writes
beside the dollars they cost (issue #167, item 3). No call is made; the client is a fake."""

from __future__ import annotations

from pathlib import Path

import pytest

from rlm import models
from rlm.gateway import Completion, Ledger
from rlm.notes import note_and_write
from rlm.write import paid_call
from test_phase8_command import write_ledger
from test_providers import HAIKU, FakeAnthropic, gateway_with, message

EPHEMERAL = {"type": "ephemeral"}
# Well past the 512 tokens a 5.5 model caches (about four characters a token).
LONG_SYSTEM = "You are a careful reader. " * 120
LONG_USER = "Clause text that the writer reads. " * 120
LONG = [{"role": "system", "content": LONG_SYSTEM}, {"role": "user", "content": LONG_USER}]


def ask_again(messages):
    return [*messages, {"role": "assistant", "content": "FIRST"}, {"role": "user", "content": "FIX IT"}]


# ---------------------------------------------------------------- the request body


def test_a_call_that_may_be_asked_again_caches_its_first_user_message():
    client = FakeAnthropic()
    gateway_with(client).complete(HAIKU, LONG, max_tokens=100, reask=True)
    sent = client.calls[0]["messages"]
    assert sent == [{"role": "user", "content": [{"type": "text", "text": LONG_USER, "cache_control": EPHEMERAL}]}]
    assert client.calls[0]["system"][0]["cache_control"] == EPHEMERAL


def test_the_ask_again_carries_the_same_cached_block_and_leaves_the_later_turns_plain():
    client = FakeAnthropic()
    gateway_with(client).complete(HAIKU, LONG, max_tokens=100, reask=True)
    gateway_with(client).complete(HAIKU, ask_again(LONG), max_tokens=100, reask=True)
    first, second = client.calls[0]["messages"][0], client.calls[1]["messages"][0]
    assert first == second
    assert client.calls[1]["messages"][1:] == [
        {"role": "assistant", "content": "FIRST"},
        {"role": "user", "content": "FIX IT"},
    ]


def test_a_call_sent_once_caches_no_user_content():
    client = FakeAnthropic()
    gateway_with(client).complete(HAIKU, LONG, max_tokens=100)
    assert client.calls[0]["messages"] == [{"role": "user", "content": LONG_USER}]


def test_a_prompt_under_the_cache_minimum_is_sent_plain_even_when_it_may_be_asked_again():
    client = FakeAnthropic()
    short = [{"role": "system", "content": "SYSTEM WORDS"}, {"role": "user", "content": "USER WORDS"}]
    gateway_with(client).complete(HAIKU, short, max_tokens=100, reask=True)
    assert client.calls[0]["messages"] == [{"role": "user", "content": "USER WORDS"}]


# ---------------------------------------------------------------- who says it may be asked again


class Recorder:
    """A gateway that records the keywords of each call and answers prose."""

    def __init__(self):
        self.kwargs = []

    def complete(self, model, messages, max_tokens, **kwargs):
        self.kwargs.append(kwargs)
        return Completion("prose", 10, 5, 0.1, model)


class Booking:
    def record(self, completion):
        return completion


def test_the_writer_call_says_it_may_be_asked_again_on_a_direct_model():
    gateway = Recorder()
    paid_call(Booking(), gateway, HAIKU, LONG, reask=True)
    assert gateway.kwargs[0].get("reask") is True


def test_the_note_call_says_it_may_be_asked_again_on_a_direct_model(tmp_path):
    gateway = Recorder()
    note_and_write(
        "DR-001", "The clause.", [{"id": 1, "text": "The clause."}], HAIKU, "a", tmp_path, gateway, Booking()
    )
    assert gateway.kwargs and all(kwargs.get("reask") is True for kwargs in gateway.kwargs)


def test_a_model_off_the_direct_providers_is_sent_no_reask_keyword(tmp_path):
    gateway = Recorder()
    note_and_write(
        "DR-001", "The clause.", [{"id": 1, "text": "The clause."}], "deepseek/deepseek-v4-flash-0731",
        "a", tmp_path, gateway, Booking(),
    )
    assert gateway.kwargs and all("reask" not in kwargs for kwargs in gateway.kwargs)


# ---------------------------------------------------------------- the ledger row


def test_a_ledger_row_books_the_cache_reads_and_writes_and_the_dollars_they_cost(tmp_path):
    ledger = write_ledger(tmp_path / "LEDGER.md")
    client = FakeAnthropic(lambda params, index: message("{}", fresh=1000, out=500, read=4000, write=2000))
    completion = gateway_with(client).complete(HAIKU, LONG, max_tokens=100, reask=True)
    with ledger.batch("room", 8, HAIKU, 7000, 500) as batch:
        batch.record(completion)
    row = ledger.rows()[-1]
    assert (row["tokens_in"], row["tokens_out"]) == (7000, 500)
    assert (row["cache_read"], row["cache_write"]) == (4000, 2000)
    assert row["dollars"] == pytest.approx(models.cost(HAIKU, 1000, 500, cache_read=4000, cache_write=2000), abs=1e-4)
    assert row["dollars"] == pytest.approx(0.00064, abs=1e-4)


def test_a_row_with_no_cache_is_written_as_before_and_old_rows_read_as_no_cache(tmp_path):
    ledger = write_ledger(tmp_path / "LEDGER.md")
    ledger.append("room", 8, HAIKU, 100, 20, dollars=0.01)
    last = (tmp_path / "LEDGER.md").read_text(encoding="utf-8").splitlines()[-1]
    assert last.endswith("| 100 | 20 | 0.0100 | 49.9900 |")
    assert [(row["cache_read"], row["cache_write"]) for row in ledger.rows()] == [(0, 0), (0, 0)]


def test_the_rows_of_a_ledger_keep_their_balance_across_rows_with_and_without_cache(tmp_path):
    ledger = write_ledger(tmp_path / "LEDGER.md")
    ledger.append("room", 8, HAIKU, 100, 20, dollars=0.01, cache_read=50, cache_write=10)
    ledger.append("room", 8, HAIKU, 100, 20, dollars=0.02)
    assert ledger.balance() == pytest.approx(49.97)
    assert ledger.spent(8) == pytest.approx(0.03)
