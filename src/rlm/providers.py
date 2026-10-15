"""The two direct providers behind the gateway: the Anthropic API and Amazon Bedrock.

Gateway.complete sends an `anthropic/` id to AnthropicProvider and a `bedrock/` id to
BedrockProvider; nothing else calls them. Both send the Messages API body: the Anthropic API
through its SDK, Bedrock through boto3's bedrock-runtime InvokeModel under the inference
profile's id (`us.` by default, `global.` selectable), with Bedrock's anthropic_version in the
body. The mantle endpoint does not serve the 5.5 models to this account (issue #166). Each
draw is one request. It comes back as a Draw: the reply text, the tokens its usage reports split
as the provider splits them, why it stopped and the dollars it cost at the rates of rlm.models,
cache reads and writes, the batch discount and the Bedrock profile's premium included. The
gateway asks again once where a draw has no reply, as it does for OpenRouter.

The system message is the one fixed block of a request: the instructions that every call of a
stage repeats. It is sent as a cached block (cache_control), so a call after the first reads it
at the cache read rate. A provider caches a prefix only once it holds the model's minimum, 512
tokens on the 5.5 models; a shorter block is sent the same and is not cached, and costs nothing
extra.

A caller that may ask the same conversation again (the writer's re-ask after verify, a note's
re-ask) says so with reask. The first user message is then sent as a text block that carries a
cache breakpoint too, so the prefix of system and document is written by the first ask and read
by the second. A call sent once is not marked, since a cache write costs 1.25 times the input
rate, and a prompt under the model's minimum is not marked either.

A reply is the text blocks of the answer. Thinking blocks are not the reply, though their tokens
are billed as output and counted so. A 5.5 model refuses a temperature, so it is sent none, and
is asked for the effort its Claude Code twin runs at: Sonnet 5.5 medium, Haiku 5.5 low. Haiku
4.5 is asked at temperature zero. None is asked for JSON by a parameter, since the prompts ask
for it.

The Message Batches API serves notes on an anthropic/ id when the run asks for a batch; Bedrock
has no batch for the 5.5 models, so a Bedrock call is always live. A call sent as a batch waits in BatchQueue until no call has joined it for
`window` seconds, is then sent in one batch with every call that waited with it, and returns
when the batch has ended. The first asks of a whole pass of notes therefore go as one batch and
the re-asks as a second. A request the batch did not answer, errored, expired or canceled, is
not billed and is a draw with no reply.

A failure of either provider that carries an HTTP status is raised as ProviderError with the
status, which is what lets a refused key or an empty account stop the run on its code. Bedrock
with no key and no AWS credentials found is a refused key. The Bedrock key is read from
BEDROCK_API_KEY, else AWS_BEARER_TOKEN_BEDROCK, and never written anywhere.
"""

from __future__ import annotations

import itertools
import json
import os
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

from rlm import models
from rlm.gateway import ProviderError

# The seconds one Anthropic request or one Bedrock request may take.
TIMEOUT_SECONDS = 1800.0

# How long a batch call waits for others to join it, and how often a batch is polled.
BATCH_WINDOW_SECONDS = 5.0
BATCH_POLL_SECONDS = 30.0

# The Message Batches API takes 100000 requests and 256 MB a batch; a batch is cut well inside.
MAX_BATCH_REQUESTS = 5000
MAX_BATCH_BYTES = 200_000_000

# The stop a draw carries when it ran out of max_tokens.
CUT_OFF = "length"


@dataclass(frozen=True)
class Draw:
    """One request's answer: its text, its tokens as the provider splits them, why it stopped
    and what it cost."""

    text: str
    fresh: int
    cache_read: int
    cache_write: int
    tokens_out: int
    stop: str | None
    cost: float
    seconds: float


def provider_error(name: str, exc: Exception) -> Exception:
    """The ProviderError a failure of a provider stands for, or the failure itself where it
    carries no HTTP status.

    A credit balance too low is the account refusing every call whatever status it answers
    with, so it is read as 402.
    """
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    if not isinstance(status, int):
        return exc
    if "credit balance" in str(exc).lower():
        status = 402
    return ProviderError(status, f"{name} answered {status}: {exc}")


def split_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """The system text of a conversation and its other messages."""
    system = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
    return system, [message for message in messages if message["role"] != "system"]


class BatchQueue:
    """Holds calls for the Message Batches API and sends them together.

    submit blocks until the call's batch has ended and returns the call's outcome. Calls are
    sent once none has joined for window seconds, cut into batches of at most max_requests calls
    and max_bytes of request, and every batch is polled until it has ended.
    """

    def __init__(self, client, window: float, poll: float, max_requests: int, max_bytes: int, sleep=time.sleep):
        self._client = client
        self.window = window
        self.poll = poll
        self.max_requests = max_requests
        self.max_bytes = max_bytes
        self._sleep = sleep
        self._cond = threading.Condition()
        self._queue: list[SimpleNamespace] = []
        self._last = 0.0
        self._flushing = False
        self._ids = itertools.count()

    def submit(self, params: dict) -> SimpleNamespace:
        """Sends one request in a batch and returns its outcome: type, and message when it succeeded."""
        held = SimpleNamespace(
            params=params, custom_id=f"r{next(self._ids)}", event=threading.Event(), outcome=None, error=None
        )
        with self._cond:
            self._queue.append(held)
            self._last = time.monotonic()
            if not self._flushing:
                self._flushing = True
                threading.Thread(target=self._flush, daemon=True).start()
            self._cond.notify_all()
        held.event.wait()
        if held.error is not None:
            raise held.error
        return held.outcome

    def _flush(self) -> None:
        while True:
            with self._cond:
                while True:
                    if not self._queue:
                        self._flushing = False
                        return
                    quiet = time.monotonic() - self._last
                    if quiet >= self.window:
                        waiting, self._queue = self._queue, []
                        break
                    self._cond.wait(self.window - quiet)
            self._send(waiting)

    def _chunks(self, waiting: list[SimpleNamespace]) -> list[list[SimpleNamespace]]:
        chunks: list[list[SimpleNamespace]] = [[]]
        size = 0
        for held in waiting:
            weight = len(repr(held.params))
            if chunks[-1] and (len(chunks[-1]) >= self.max_requests or size + weight > self.max_bytes):
                chunks.append([])
                size = 0
            chunks[-1].append(held)
            size += weight
        return chunks

    def _send(self, waiting: list[SimpleNamespace]) -> None:
        """Makes every waiting call's batches, polls them to their end and hands each call its outcome."""
        try:
            made = []
            for chunk in self._chunks(waiting):
                batch = self._client.messages.batches.create(
                    requests=[{"custom_id": held.custom_id, "params": held.params} for held in chunk]
                )
                made.append((batch.id, chunk))
            for batch_id, chunk in made:
                while self._client.messages.batches.retrieve(batch_id).processing_status != "ended":
                    self._sleep(self.poll)
                by_id = {held.custom_id: held for held in chunk}
                for result in self._client.messages.batches.results(batch_id):
                    held = by_id.pop(result.custom_id, None)
                    if held is not None:
                        held.outcome = result.result
                        held.event.set()
                for held in by_id.values():
                    held.outcome = SimpleNamespace(type="expired", message=None)
                    held.event.set()
        except Exception as exc:
            error = provider_error("anthropic", exc)
            for held in waiting:
                if not held.event.is_set():
                    held.error = error
                    held.event.set()




def cache_first_user(model: str, system: str, turns: list[dict]) -> list[dict]:
    """The turns with the content of the first user message as one cached text block, when it
    is a string and the system text and that message reach the model's cache minimum
    (estimated at four characters a token). Otherwise the turns as they are."""
    first = next((i for i, turn in enumerate(turns) if turn["role"] == "user"), None)
    if first is None or not isinstance(turns[first]["content"], str):
        return turns
    if (len(system) + len(turns[first]["content"])) / 4 < models.family_of(model).cache_minimum:
        return turns
    block = {"type": "text", "text": turns[first]["content"], "cache_control": {"type": "ephemeral"}}
    return [*turns[:first], {**turns[first], "content": [block]}, *turns[first + 1 :]]


def request(
    model: str, model_id: str, messages: list[dict], max_tokens: int, reask: bool = False,
    effort: str | None = None,
) -> dict:
    """The Messages API body of one request: the model id, the cap, the cached system block,
    the other messages (the first user message cached where reask says the call may be asked
    again), and the temperature or the effort its family takes. effort, when given, is asked
    for in place of the family's effort."""
    system, turns = split_messages(messages)
    if reask:
        turns = cache_first_user(model, system, turns)
    params = {
        "model": model_id,
        "max_tokens": max_tokens,
        "messages": [{"role": turn["role"], "content": turn["content"]} for turn in turns],
    }
    if system:
        params["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    family = models.family_of(model)
    if family.sampling:
        params["temperature"] = 0
    if effort is not None or family.effort is not None:
        params["output_config"] = {"effort": effort or family.effort}
    return params


def no_credentials(exc: Exception) -> bool:
    """Says whether a failure is the AWS credential chain finding no credentials."""
    return "NoCredentials" in type(exc).__name__


class MessagesProvider:
    """Draws from a Messages API client. A subclass says how its client is built and which id
    its requests carry. The client is injectable so a test can fake it."""

    name = ""
    profile = models.DEFAULT_PROFILE

    def __init__(self, client=None):
        self._client = client
        self._built = threading.Lock()

    def build(self):
        """The real client, built on first use."""
        raise NotImplementedError

    def model_id(self, model: str) -> str:
        """The id the provider takes for a model."""
        raise NotImplementedError

    def client(self):
        """The client, built on first use."""
        with self._built:
            if self._client is None:
                self._client = self.build()
            return self._client

    def request(
        self, model: str, messages: list[dict], max_tokens: int, reask: bool = False, effort: str | None = None
    ) -> dict:
        """The body of one request under this provider's model id."""
        return request(model, self.model_id(model), messages, max_tokens, reask, effort)

    def submit(self, params: dict, batch: bool):
        """The reply message of one live request."""
        with self.client().messages.stream(**params) as stream:
            return stream.get_final_message()

    def count_tokens(self, model: str, system: str, messages: list[dict]) -> int | None:
        """The tokens of a prompt, counted free. None where the provider has no counter of this
        shape."""
        return None

    def draw(
        self, model: str, messages: list[dict], max_tokens: int, batch: bool = False, reask: bool = False,
        effort: str | None = None,
    ) -> Draw:
        """One request, live or in a batch, and its answer. effort, when given, overrides the
        family's effort."""
        params = self.request(model, messages, max_tokens, reask, effort)
        started = time.monotonic()
        try:
            reply = self.submit(params, batch)
        except ProviderError:
            raise
        except Exception as exc:
            if no_credentials(exc):
                raise ProviderError(401, f"{self.name}: no AWS credentials were found: {exc}") from exc
            raise provider_error(self.name, exc) from exc
        if isinstance(reply, Draw):
            return Draw(reply.text, 0, 0, 0, 0, reply.stop, 0.0, time.monotonic() - started)
        usage = reply.usage
        fresh = int(getattr(usage, "input_tokens", 0) or 0)
        read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        written = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        out = int(getattr(usage, "output_tokens", 0) or 0)
        text = "".join(block.text or "" for block in reply.content if getattr(block, "type", None) == "text")
        stop = reply.stop_reason
        return Draw(
            text=text,
            fresh=fresh,
            cache_read=read,
            cache_write=written,
            tokens_out=out,
            stop=CUT_OFF if stop == "max_tokens" else stop,
            cost=models.cost(model, fresh, out, read, written, batch=batch, profile=self.profile),
            seconds=time.monotonic() - started,
        )


class AnthropicProvider(MessagesProvider):
    """Draws from the Anthropic API, live or through the Message Batches API. Without a client
    the SDK's client is built on first use, with the key given or ANTHROPIC_API_KEY."""

    name = "anthropic"

    def __init__(
        self,
        client=None,
        api_key: str | None = None,
        window: float = BATCH_WINDOW_SECONDS,
        poll: float = BATCH_POLL_SECONDS,
        max_requests: int = MAX_BATCH_REQUESTS,
        max_bytes: int = MAX_BATCH_BYTES,
        sleep=time.sleep,
    ):
        super().__init__(client)
        self._api_key = api_key
        self._queue: BatchQueue | None = None
        self._queue_settings = (window, poll, max_requests, max_bytes, sleep)

    def build(self):
        """The Anthropic client. Raises ProviderError 401 with no key."""
        key = self._api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise ProviderError(401, "ANTHROPIC_API_KEY is not set")
        import anthropic

        return anthropic.Anthropic(api_key=key, timeout=TIMEOUT_SECONDS, max_retries=3)

    def model_id(self, model: str) -> str:
        return models.anthropic_model_id(model)

    def count_tokens(self, model: str, system: str, messages: list[dict]) -> int:
        """The input tokens of a system text and turns, from the Messages count_tokens endpoint.
        It is free and draws nothing. A failure with an HTTP status is a ProviderError."""
        params = {
            "model": self.model_id(model),
            "messages": [{"role": turn["role"], "content": turn["content"]}
                         for turn in messages if turn["role"] != "system"],
        }
        if system:
            params["system"] = system
        try:
            return int(self.client().messages.count_tokens(**params).input_tokens)
        except ProviderError:
            raise
        except Exception as exc:
            raise provider_error(self.name, exc) from exc

    def queue(self) -> BatchQueue:
        """The batch queue of this provider's client, made on first use."""
        client = self.client()
        with self._built:
            if self._queue is None:
                window, poll, max_requests, max_bytes, sleep = self._queue_settings
                self._queue = BatchQueue(client, window, poll, max_requests, max_bytes, sleep)
            return self._queue

    def submit(self, params: dict, batch: bool):
        """The reply of one request, live or in a batch; a request the batch did not answer is
        a Draw with no reply and its outcome as its stop."""
        if not batch:
            return super().submit(params, batch)
        outcome = self.queue().submit(params)
        if outcome.type != "succeeded":
            return Draw("", 0, 0, 0, 0, outcome.type, 0.0, 0.0)
        return outcome.message


def bedrock_bearer(env: dict | None = None) -> str | None:
    """The Bedrock API key: BEDROCK_API_KEY, where the founder keeps it, else
    AWS_BEARER_TOKEN_BEDROCK, the name boto3 reads. None where neither is set."""
    env = os.environ if env is None else env
    for name in ("BEDROCK_API_KEY", "AWS_BEARER_TOKEN_BEDROCK"):
        value = (env.get(name) or "").strip()
        if value:
            return value
    return None


# The key of a Bedrock request that carries its profile id beside the body, never in it.
MODEL_ID = "_model_id"


class BedrockProvider(MessagesProvider):
    """Draws from Amazon Bedrock through boto3's bedrock-runtime client: one InvokeModel call per
    draw, the Messages API body with Bedrock's anthropic_version, the model id the inference
    profile's id in region. The Bedrock API key (bedrock_bearer) is handed to boto3 through
    AWS_BEARER_TOKEN_BEDROCK in this process; without one, boto3's standard credential chain
    signs the call. Bedrock has no batches for the 5.5 models, so every call is live."""

    name = "bedrock"

    # The anthropic_version a Messages API body on bedrock-runtime carries.
    ANTHROPIC_VERSION = "bedrock-2023-05-31"

    def __init__(self, client=None, region: str = models.DEFAULT_REGION, profile: str = models.DEFAULT_PROFILE):
        super().__init__(client)
        self.region = region
        self.profile = models.check_profile(profile)

    def client_kwargs(self) -> dict:
        """What the bedrock-runtime client is built with."""
        return {"service_name": "bedrock-runtime", "region_name": self.region}

    def build(self):
        """The bedrock-runtime client of the region, with the Bedrock API key where there is one."""
        import boto3
        from botocore.config import Config

        bearer = bedrock_bearer()
        if bearer and not os.environ.get("AWS_BEARER_TOKEN_BEDROCK"):
            os.environ["AWS_BEARER_TOKEN_BEDROCK"] = bearer
        return boto3.client(
            **self.client_kwargs(),
            config=Config(read_timeout=TIMEOUT_SECONDS, connect_timeout=30, retries={"max_attempts": 4, "mode": "standard"}),
        )

    def model_id(self, model: str) -> str:
        return models.bedrock_model_id(model, self.profile)

    def request(
        self, model: str, messages: list[dict], max_tokens: int, reask: bool = False, effort: str | None = None
    ) -> dict:
        """The InvokeModel call: the Messages API body without its model, with anthropic_version,
        and the profile id it goes to under MODEL_ID."""
        body = request(model, self.model_id(model), messages, max_tokens, reask, effort)
        model_id = body.pop("model")
        return {MODEL_ID: model_id, "anthropic_version": self.ANTHROPIC_VERSION, **body}

    def submit(self, params: dict, batch: bool):
        """One InvokeModel call and its reply, read into the shape of an Anthropic message."""
        body = dict(params)
        model_id = body.pop(MODEL_ID)
        response = self.client().invoke_model(
            modelId=model_id,
            body=json.dumps(body),
            contentType="application/json",
            accept="application/json",
        )
        body = json.loads(response["body"].read())
        usage = body.get("usage") or {}
        return SimpleNamespace(
            content=[SimpleNamespace(type=block.get("type"), text=block.get("text")) for block in body.get("content") or []],
            usage=SimpleNamespace(
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                cache_read_input_tokens=usage.get("cache_read_input_tokens", 0),
                cache_creation_input_tokens=usage.get("cache_creation_input_tokens", 0),
            ),
            stop_reason=body.get("stop_reason"),
        )
