"""The service's calls: each one counted, capped, metered per client and never paid twice.

ServiceGateway stands where a stage takes a Gateway, for a run of the private service. Every
call it is handed goes through these steps, in order, before anything is sent:

1. Only Claude on a route serves it: an anthropic/ or bedrock/ id of rlm.models. A claude-code/
   id, which runs on the founder's subscription, and an OpenRouter id are refused.
2. Its input is counted, at CHARS_PER_TOKEN characters a token, which counts more tokens than
   the 5.5 tokenizer finds in contract text. A call over MAX_CALL_INPUT_TOKENS is refused as
   InputTooLarge, a NoReply that ran out of room, so the notes stage splits the piece in two
   and the call is never sent. Haiku 5.5 bills five times as much past 100,000 prompt tokens.
3. The call has a key: a hash of the client, the run, the model's family, the messages, the
   reply cap and whether JSON is asked for. The route is not in it, so a fallback is the same
   call. A call whose key is booked is not sent again: a reply is handed back from the run's
   own store at no cost, and a reply that was paid for nothing is raised again as NoReply. A
   call whose key is in flight elsewhere is refused.
4. Its worst case is priced: two draws of its counted input at the cache write rate, which is
   above the input rate, and its whole reply cap at the output rate, on the route's rates. The
   input count and that price are printed. If the client's spend, or everyone's, with every
   call in flight held at its own worst case, would pass the client's cap or the global cap,
   the call is refused with CapExceeded and nothing is sent.
5. The worst case is held in the meter, the call is sent, and on its return the hold becomes a
   row of what it really cost. A route that raises ProviderError billed nothing; its hold is
   released and the call goes to the next route allowed, if any. A call paid for no reply is
   booked and raised, and goes to no other route.

The meter is one JSON line per row in the file the configuration names, shared by every run of
the service: hold, book and release rows, each naming its client. A lock file next to it makes
the check of the caps and the hold one step across processes.
"""

from __future__ import annotations

import datetime
import hashlib
import json as jsonlib
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from rlm import models
from rlm.gateway import MAX_DRAWS, CapExceeded, Completion, Gateway, NoReply, ProviderError
from rlm.routes import RouteConfig, RouteRefused

# The input one call may carry, in tokens as count_input_tokens counts them.
MAX_CALL_INPUT_TOKENS = 100_000

# Characters a token, for the count above. The gateway's own estimate is four; contract text
# with numbers and defined terms runs nearer three, and Haiku 5.5's tokenizer counts about 30
# percent more tokens than the one before it, so three keeps the count from being under.
CHARS_PER_TOKEN = 3

# A lock file older than this is a process that died holding it.
STALE_LOCK_SECONDS = 120.0


class InputTooLarge(NoReply):
    """A call refused before it was sent because its input passes MAX_CALL_INPUT_TOKENS. It is
    a NoReply that ran out of room, with nothing paid, so a stage that splits a piece on that
    splits it."""

    def __init__(self, message: str):
        super().__init__(message, cut_off=True)


class CallInFlight(Exception):
    """The same call is being sent by another process or thread now."""


def count_input_tokens(messages: list[dict]) -> int:
    """The input tokens of a call's messages at CHARS_PER_TOKEN characters a token, rounded up."""
    return math.ceil(sum(len(message["content"]) for message in messages) / CHARS_PER_TOKEN)


def worst_case(
    model: str, tokens_in: int, max_tokens: int, batch: bool = False, profile: str = models.DEFAULT_PROFILE
) -> float:
    """The most one call can cost: MAX_DRAWS draws, each its input at the dearer of the input
    and the cache write rate and its whole reply cap at the output rate, at the rates of a
    prompt of that length, the batch discount and the Bedrock profile's premium applied."""
    rates = models.rates_for(model, tokens_in)
    one = (tokens_in * max(rates.input, rates.cache_write) + max_tokens * rates.output) / 1_000_000
    if batch:
        one *= 1 - models.BATCH_DISCOUNT
    return MAX_DRAWS * one * models.route_factor(model, profile)


def call_key(client: str, run: str, model: str, messages: list[dict], max_tokens: int, json: bool) -> str:
    """The key of one call: the same for the same call on either route, different for another
    client, run, model, message, reply cap or output kind."""
    body = jsonlib.dumps(
        [client, run, models.family_name(model), messages, max_tokens, json], sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]


class MeterBook:
    """The service's meter: one JSON line per row, every row naming its client.

    A hold row holds a call's worst case while it is in flight; a book row says what the call
    cost, with its tokens, and ends the hold; a release row ends a hold that billed nothing.
    What a client spent is its book rows and its open holds.
    """

    _locks: dict[Path, threading.RLock] = {}
    _locks_lock = threading.Lock()

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        with MeterBook._locks_lock:
            self._thread_lock = MeterBook._locks.setdefault(self.path.resolve(), threading.RLock())
        self._depth = threading.local()

    @contextmanager
    def locked(self):
        """Holds the meter across threads and processes."""
        with self._thread_lock:
            depth = getattr(self._depth, "value", 0)
            if depth == 0:
                self._acquire_file()
            self._depth.value = depth + 1
            try:
                yield
            finally:
                self._depth.value -= 1
                if self._depth.value == 0:
                    self.lock_path.unlink(missing_ok=True)

    def _acquire_file(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 60.0
        while True:
            try:
                handle = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(handle, str(os.getpid()).encode("ascii"))
                os.close(handle)
                return
            except FileExistsError:
                try:
                    if time.time() - self.lock_path.stat().st_mtime > STALE_LOCK_SECONDS:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                if time.monotonic() > deadline:
                    raise TimeoutError(f"the meter {self.path} stayed locked by {self.lock_path}")
                time.sleep(0.01)

    def rows(self) -> list[dict]:
        """Every row of the meter, in file order, read under the lock so no row is half written."""
        with self.locked():
            if not self.path.exists():
                return []
            text = self.path.read_text(encoding="utf-8")
        return [jsonlib.loads(line) for line in text.splitlines() if line.strip()]

    def _append(self, row: dict) -> dict:
        row = {"time": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), **row}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(jsonlib.dumps(row, sort_keys=True) + "\n")
        return row

    @staticmethod
    def _open_holds(rows: list[dict]) -> list[dict]:
        ended = {row["hold"] for row in rows if row["kind"] in ("book", "release")}
        return [row for row in rows if row["kind"] == "hold" and row["hold"] not in ended]

    def spent(self, client: str | None = None, rows: list[dict] | None = None) -> float:
        """The dollars booked, and held for calls in flight, for one client or for all."""
        rows = self.rows() if rows is None else rows
        mine = (lambda row: True) if client is None else (lambda row: row["client"] == client)
        booked = sum(row["dollars"] for row in rows if row["kind"] == "book" and mine(row))
        held = sum(row["dollars"] for row in self._open_holds(rows) if mine(row))
        return booked + held

    def booked(self, call: str) -> dict | None:
        """The book row of a call, or None where it was never booked."""
        return next((row for row in self.rows() if row["kind"] == "book" and row["call"] == call), None)

    def in_flight(self, call: str) -> bool:
        """Says whether a call has a hold no book or release has ended."""
        return any(row["call"] == call for row in self._open_holds(self.rows()))

    def hold(self, client: str, run: str, call: str, route: str, model: str, dollars: float, caps) -> str:
        """Holds a call's worst case, or raises CapExceeded where it would pass the client's cap
        or the global cap with everything booked and held, and CallInFlight where the same call
        is held already. The checks and the hold are one step."""
        with self.locked():
            rows = self.rows()
            if any(row["call"] == call for row in self._open_holds(rows)):
                raise CallInFlight(f"the call {call} is being sent now; it is not sent twice")
            mine = self.spent(client, rows)
            cap = caps.of(client)
            if mine + dollars > cap:
                raise CapExceeded(
                    f"client {client} has ${mine:.6f} booked and held against its ${cap:.2f} cap, and this call "
                    f"could cost ${dollars:.6f}; it was not sent"
                )
            everyone = self.spent(None, rows)
            if everyone + dollars > caps.global_cap:
                raise CapExceeded(
                    f"the service has ${everyone:.6f} booked and held against its ${caps.global_cap:.2f} global cap, "
                    f"and this call could cost ${dollars:.6f}; it was not sent"
                )
            hold = uuid.uuid4().hex
            self._append({
                "kind": "hold", "hold": hold, "client": client, "run": run, "call": call, "route": route,
                "model": model, "dollars": dollars,
            })
            return hold

    def book(self, hold: dict, completion_or_error, outcome: str) -> dict:
        """Ends a hold with what the call cost: its tokens and dollars as the provider reported them."""
        found = completion_or_error
        with self.locked():
            return self._append({
                **{name: hold[name] for name in ("client", "run", "call", "route", "model")},
                "kind": "book",
                "hold": hold["hold"],
                "outcome": outcome,
                "tokens_in": int(getattr(found, "tokens_in", 0) or 0),
                "tokens_out": int(getattr(found, "tokens_out", 0) or 0),
                "cache_read": int(getattr(found, "cache_read", 0) or 0),
                "cache_write": int(getattr(found, "cache_write", 0) or 0),
                "dollars": float(getattr(found, "cost", 0.0) or 0.0),
                "cut_off": bool(getattr(found, "cut_off", False)),
            })

    def release(self, hold: dict, reason: str) -> dict:
        """Ends a hold that billed nothing."""
        with self.locked():
            return self._append({
                **{name: hold[name] for name in ("client", "run", "call", "route", "model")},
                "kind": "release",
                "hold": hold["hold"],
                "reason": reason[:300],
                "dollars": 0.0,
            })


class ReplyStore:
    """The replies of one run's calls by key, one JSON line each, in the run's own folder."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def get(self, call: str) -> str | None:
        """The reply of a call, or None where the store has none."""
        with self._lock:
            if not self.path.exists():
                return None
            text = self.path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.strip():
                row = jsonlib.loads(line)
                if row["call"] == call:
                    return row["text"]
        return None

    def put(self, call: str, text: str) -> None:
        """Keeps the reply of a call."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(jsonlib.dumps({"call": call, "text": text}, ensure_ascii=False) + "\n")


class ServiceGateway:
    """A Gateway for one client's run of the service: the steps of this module around each call.

    inner is the Gateway that sends to the providers. routes are the routes the run may take, in
    the order rlm.routes.allowed gives them. replies is the run's reply store.
    """

    def __init__(
        self,
        inner: Gateway,
        client: str,
        run: str,
        config: RouteConfig,
        routes: list[str],
        replies: Path,
        book: MeterBook | None = None,
    ):
        self.inner = inner
        self.client = client
        self.run = run
        self.config = config
        self.routes = list(routes)
        self.book = book or MeterBook(config.meter)
        self.replies = ReplyStore(replies)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def complete(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int,
        json: bool = True,
        batch: bool = False,
        reask: bool = False,
        effort: str | None = None,
        redraw: bool = True,
    ) -> Completion:
        """One call, through the steps of this module; reask, effort and redraw are passed on to
        the route's provider as Gateway.complete takes them. Raises RouteRefused for a model the
        service does not serve, InputTooLarge, CapExceeded, CallInFlight, NoReply, or the
        ProviderError of the last route tried."""
        if not models.is_direct(model) or not models.known_direct(model):
            raise RouteRefused(
                f"{model} is not served by the service, which runs Claude on the Anthropic API or Bedrock only"
            )
        tokens = count_input_tokens(messages)
        if tokens > MAX_CALL_INPUT_TOKENS:
            raise InputTooLarge(
                f"the call to {model} carries {tokens} input tokens, past the {MAX_CALL_INPUT_TOKENS} a call may carry"
            )
        key = call_key(self.client, self.run, model, messages, max_tokens, json)
        done = self.book.booked(key)
        if done is not None:
            return self._again(done)
        if self.book.in_flight(key):
            raise CallInFlight(f"the call {key} is being sent now; it is not sent twice")
        failure: ProviderError | None = None
        for route in self.routes:
            try:
                sent = models.route_model(model, route)
            except KeyError:
                continue
            on_batch = batch and route == models.ANTHROPIC
            worst = worst_case(sent, tokens, max_tokens, on_batch, self.config.bedrock_profile)
            print(f"call: {tokens} input tokens counted, up to ${worst:.6f} on {sent} for {self.client}")
            hold_id = self.book.hold(self.client, self.run, key, route, sent, worst, self.config.caps)
            hold = {"hold": hold_id, "client": self.client, "run": self.run, "call": key, "route": route, "model": sent}
            try:
                completion = self.inner.complete(
                    sent, messages, max_tokens, json=json, batch=on_batch, reask=reask, effort=effort, redraw=redraw
                )
            except ProviderError as exc:
                self.book.release(hold, str(exc))
                failure = exc
                continue
            except NoReply as exc:
                self.book.book(hold, exc, "no-reply")
                raise
            except BaseException as exc:
                self.book.release(hold, f"{type(exc).__name__}: {exc}")
                raise
            self.replies.put(key, completion.text)
            self.book.book(hold, completion, "reply")
            return completion
        if failure is not None:
            raise failure
        raise RouteRefused(f"no route the run may take carries {model}")

    def _again(self, done: dict) -> Completion:
        """A call already booked: its reply at no cost, or its NoReply again."""
        if done["outcome"] != "reply":
            raise NoReply(
                f"{done['model']} returned no reply to this call before, and it is not sent again",
                cut_off=bool(done.get("cut_off")),
            )
        text = self.replies.get(done["call"])
        if text is None:
            raise CallInFlight(f"the call {done['call']} was booked but its reply is not in this run's store")
        return Completion(text=text, tokens_in=0, tokens_out=0, seconds=0.0, model=done["model"], cost=0.0)
