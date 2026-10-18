"""Risk notes: one contract, one call, a short answer that points at lines.

The note step of notes.py asks the model to copy every flag, figure and name with a verbatim
quote, so its reply is as long as the document. On the 70-contract sealed room it made 639
calls, read 7.4 times and wrote 4.1 times the room, and cost $1.82 against a $0.29 estimate.
This step asks a question whose answer is short by nature and lets code do the copying.

1. One contract, one call. The whole document goes in one call, each line prefixed `L<n>: `
   with the number ingest gives it, so `<doc>#l<n>` is the anchor of line n. Only a document
   whose prompt reaches PROMPT_LIMIT tokens, Haiku 5.5's price step, is split, at a block
   boundary (a blank line, where ingest starts a section), into the fewest parts under it.
   The prompt is counted, not guessed: Gateway.count_tokens asks the Anthropic count endpoint,
   which is free, before any paid call, and each part is counted again. A route with no
   counter (None) falls back to characters over four times INPUT_FACTOR.
2. The model is the buy-side reader of one contract and lists every term in one category of
   consequence: change of control, debt, default, termination or assignment, consent,
   indemnity, compensation, related party. Each item names its line, its last line, a tier,
   the amount as written, a kind and one sentence. It copies nothing.
3. Code builds each item's quote from the document's own lines and its anchor from the line.
   An item whose line is outside the document is asked about once more in the same
   conversation; if still outside, it is kept with its finding, marked unanchored and counted.
4. The reply cap is MAX_TOKENS and holds thinking plus the answer, which at high effort ran
   20K to 31K tokens a call. The call is made with redraw off so the gateway does not draw it
   a second time behind our back. A part whose call fails, cut off or not, is asked once more;
   a part that fails twice is an error for that part, named in failed_parts, and the parts
   after it are still read. Nothing is halved. The draws each document took are recorded.
5. Money: the estimate is printed before any call, and without --yes nothing else happens.
   With --yes the calls are one batch of the ledger, booked as one row under --phase, and the
   phase cap refuses before anything is sent.

`compare` reads a new run beside an old one, for the same documents, and makes no call.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rlm.gateway import (
    PHASE_CAPS,
    CapExceeded,
    Completion,
    Gateway,
    Ledger,
    NoReply,
    call_dollars,
    estimate_tokens,
    price,
    priced,
    stops_every_call,
)
from rlm.notes import note_name
from rlm.sections import line_anchor
from rlm.pick import CHECKLIST
from rlm.tree import checklist_text

DEFAULT_MODEL = "anthropic/claude-haiku-5-5"
# At high effort one 62K-token securities purchase agreement of the MRI room thought for about
# 60,000 tokens and ran out of its 64,000-token reply room with three thousand tokens of answer
# written (2026-10-16). Medium thinks less, and the answer here is a list read off the page.
DEFAULT_EFFORT = "medium"
PHASE = 9

# Haiku 5.5's price step: a prompt past this many tokens is priced at the higher rate.
PROMPT_LIMIT = 100_000

# The reply cap. It holds thinking plus the answer: on the five-contract test of 2026-10-15
# (runs/sealed-170/risknotes-test) a call wrote 20K to 31K tokens and one ran out of 32,000.
MAX_TOKENS = 64_000

# What a prompt really counts at, over characters / 4, for a route with no token counter.
# Measured on the same five contracts (the sealed room's 2002-10-01 k72119exv10w1, 2003-11-13
# k80662exv10w3, 2004-08-09 k86648exv10w6 and w7, 2004-11-18 k89889exv10w1): the real input
# tokens over prompt_tokens (system plus numbered document) were 1.37 to 1.48, mean 1.44, so 1.5.
# Against the document's characters / 4 alone, without the line numbers, they were 1.53 to 1.69.
INPUT_FACTOR = 1.5

# The output tokens a call writes, over the tokens of its prompt, measured on the same five
# contracts: 24,726, 20,377, 23,745, 20,277 and 29,790 (the last the second draw of a call whose
# first draw ran out at 32,000) over 87,163, 106,342, 79,818, 39,120 and 88,645 input tokens,
# 118,915 over 401,088 in all, 0.30. A small contract with many items sat at 0.52, a large one
# at 0.19, so this is a mean and not a bound; the cap check uses it as the estimate.
OUTPUT_FACTOR = 0.30

# Counting a prompt that did not fit is repeated at most this many times, each time with the
# ratio the last count found.
MAX_REPLANS = 8

# How far, in lines, an old finding may stand from a new item's line and still be covered.
NEAR = 5

# How many lines from an old anchor its quote is looked for in, when the room is given.
QUOTE_SEARCH = 60

WORKERS = 4

SYSTEM_TEMPLATE = """You are the buy-side diligence reader of one contract, for an acquisition of the company that is a party to it. Your job is coverage, not judging importance: a later step ranks what you list, and nothing you list is dropped.

List every term of this contract that falls under any area of the acquisition checklist below, small ones included. The questions under each area say what a buyer looks for there.

Also list where the room's copy is incomplete: the copy is unsigned, blank or a draft, or it relies on a schedule, exhibit, definition or agreement that is not in this document.

THE CHECKLIST

{checklist}

The deal is the buyer's acquisition of the company whose data room this is. A transaction the document itself carries out or records, such as a past merger or acquisition, a share or option grant, or a financing, is not the deal: its own closing terms count only where they still bind the company or the buyer's acquisition triggers them.

The tier says what the term means for this buyer in this deal:
- high: the acquisition itself triggers the term, or the term puts a stated amount at stake for the buyer because of the deal.
- medium: a term specific to this contract that binds the buyer after closing without being triggered by the deal.
- low: a term that most contracts of this type carry in the same form, unless the deal triggers it.

Each line of the contract starts with its number, as L<n>: . For each term give:
- line: the number of the line where the term's decisive words stand
- end_line: the number of the last line of those words, the same line or a later one; cover the sentence that carries the term, not the whole section
- tier: high, medium or low, as defined above
- amount: the money figure as the contract writes it, or null
- kind: the checklist area the term falls under, or incomplete copy
- finding: one sentence naming the parties, the trigger and the figures as the contract writes them

Point at the lines; the reader copies the words from there, so write no quotes. Also give what: one sentence saying what the document is.

Also give paragraph: the short paragraph a buy-side analyst writes on this agreement for the report: what the agreement is, what the sale of the company does to it, the money with its figures as the contract writes them, what survives closing, and what is missing from the copy.

And give questions: the numbers of the buyer's questions this agreement bears on, from this list:
{questions}

Answer with one JSON object and nothing else:
{"what": "...", "paragraph": "...", "questions": [1, 2], "items": [{"line": 12, "end_line": 14, "tier": "high", "amount": "$1,000,000", "kind": "Debt and security", "finding": "..."}]}"""

# The buyer's questions an agreement is tagged with, each with what makes an agreement bear on
# it. The report is written one section per question.
QUESTIONS = (
    "What does the deal itself set off?",
    "What money do we take on, and when is it due?",
    "What are we on the hook for beyond the debt?",
    "What ties our hands after closing?",
    "What is missing from the room?",
)
QUESTION_TAGS = "\n".join(f"{number}. {question} {why}" for number, (question, why) in enumerate(zip(QUESTIONS, (
    "The agreement names a deal trigger: a change of control, a consent, an acceleration, a payment or a right "
    "that the sale of the company sets off.",
    "The agreement carries debt or another sum the buyer takes on, with when it is due.",
    "The agreement puts the buyer on the hook beyond the debt: a guarantee, an indemnity, a contingent or "
    "uncapped liability.",
    "The agreement carries a lasting commitment that binds the buyer after closing: a restrictive covenant, an "
    "exclusivity, a non-compete, a consent right, a long term or a payment that runs on.",
    "The room's copy is incomplete: unsigned, blank, a draft, or it relies on a schedule, exhibit or agreement "
    "that is not in it.",
)), start=1))

# The acquisition checklist is the list of what to cover, so the categories come from one
# written source and not from what any one room was found to miss.
SYSTEM = SYSTEM_TEMPLATE.replace("{checklist}", checklist_text()).replace("{questions}", QUESTION_TAGS)

REASK = """These items name a line outside the contract, which runs from L1 to L{last}:
{listed}
Give each of them again with the number of the line where its decisive words stand, in the \
same order, as one JSON object: {{"items": [...]}}, each item with line, end_line, tier, \
amount, kind and finding."""

# The fields the model writes for an item.
MODEL_FIELDS = ("line", "end_line", "tier", "amount", "kind", "finding")

_BLANK = re.compile(r"^\s*$")
_LINE_ANCHOR = re.compile(r"#l(\d+)$")


# ---------------------------------------------------------------- the document


def read_lines(path: Path) -> list[str]:
    """The document's lines, numbered from 1 the way ingest numbers them."""
    return Path(path).read_text(encoding="utf-8").split("\n")


def anchor(doc: str, line: int) -> str:
    """The anchor of one line of a text document."""
    return line_anchor(doc, line)


def numbered(lines: list[str], first: int, last: int) -> str:
    """Lines first to last, 1-based and inclusive, each prefixed with `L<n>: `."""
    return "\n".join(f"L{n}: {lines[n - 1]}" for n in range(first, last + 1))


def header(doc: str, lines: list[str], first: int, last: int) -> str:
    """The head of a call's user turn: the document's name and the lines the call carries."""
    return f"Contract: {doc}\nLines L{first} to L{last} of L{len(lines)}.\n\n"


def user_message(doc: str, lines: list[str], first: int, last: int) -> str:
    """The user turn of one call: its head and the numbered lines."""
    return header(doc, lines, first, last) + numbered(lines, first, last)


def prompt_tokens(doc: str, lines: list[str], first: int, last: int) -> int:
    """The estimated tokens of the prompt that carries lines first to last: the system prompt's
    and the user turn's, each as estimate_tokens reads the string, counted without building it."""
    head = len(header(doc, lines, first, last))
    body = sum(len(f"L{n}: ") + len(lines[n - 1]) for n in range(first, last + 1)) + (last - first)
    return estimate_tokens(SYSTEM) + -(-(head + body) // 4)


def scaled(doc: str, lines: list[str], first: int, last: int, factor: float) -> int:
    """The prompt of lines first to last, estimated at factor times its characters over four."""
    return math.ceil(prompt_tokens(doc, lines, first, last) * factor)


def count_prompt(gateway, model: str, doc: str, lines: list[str], first: int, last: int) -> int | None:
    """The real tokens of the prompt that carries lines first to last: the gateway's free count
    of the system prompt and the user turn, or None where the route has no counter."""
    messages = [{"role": "user", "content": user_message(doc, lines, first, last)}]
    return gateway.count_tokens(model, SYSTEM, messages)


def block_starts(lines: list[str]) -> list[int]:
    """The 1-based numbers of the lines that start a block, as ingest sections the text."""
    starts = []
    previous_blank = True
    for number, line in enumerate(lines, start=1):
        blank = bool(_BLANK.match(line))
        if not blank and previous_blank:
            starts.append(number)
        previous_blank = blank
    return starts


def parts(doc: str, lines: list[str], limit: int = PROMPT_LIMIT, factor: float = 1.0) -> list[tuple[int, int]]:
    """The line ranges the document is sent in: the whole document when its prompt, estimated
    at factor times characters over four, is under limit, else the fewest ranges under it, each
    cut where a block starts. A single block over the limit is cut between lines."""
    def prompt_tokens(doc, lines, first, last):
        return scaled(doc, lines, first, last, factor)

    last = len(lines)
    if prompt_tokens(doc, lines, 1, last) < limit:
        return [(1, last)]
    cuts = [start for start in block_starts(lines) if start > 1]
    found = []
    first = 1
    while first <= last:
        # The furthest block start such that lines first..start-1 stay under the limit.
        end = None
        for start in cuts:
            if start <= first:
                continue
            if prompt_tokens(doc, lines, first, start - 1) < limit:
                end = start - 1
            else:
                break
        if prompt_tokens(doc, lines, first, last) < limit:
            end = last
        if end is None:
            end = first
            while end < last and prompt_tokens(doc, lines, first, end + 1) < limit:
                end += 1
        found.append((first, end))
        first = end + 1
    return found


def plan_parts(doc: str, lines: list[str], gateway, model: str,
               limit: int = PROMPT_LIMIT) -> list[tuple[int, int, int]]:
    """The calls of one document as (first line, last line, prompt tokens). The whole prompt is
    counted first; under limit it is one call. Past it, the ranges are cut at the ratio of the
    count to the estimate and each is counted again, and any range still at limit or over it
    sends the plan round again at the worst ratio found. A route with no counter is planned on
    the estimate times INPUT_FACTOR."""
    last = len(lines)
    whole = count_prompt(gateway, model, doc, lines, 1, last)
    if whole is None:
        return [(first, end, scaled(doc, lines, first, end, INPUT_FACTOR))
                for first, end in parts(doc, lines, limit, INPUT_FACTOR)]
    if whole < limit:
        return [(1, last, whole)]
    factor = whole / prompt_tokens(doc, lines, 1, last)
    found: list[tuple[int, int, int]] = []
    for _ in range(MAX_REPLANS):
        found = []
        worst = factor
        for first, end in parts(doc, lines, limit, factor):
            tokens = count_prompt(gateway, model, doc, lines, first, end)
            found.append((first, end, tokens))
            worst = max(worst, tokens / prompt_tokens(doc, lines, first, end))
        if all(tokens < limit for _, _, tokens in found):
            break
        factor = worst * 1.01
    return found


def plan_room(room: Path, docs: list[str], gateway, model: str) -> dict[str, list[tuple[int, int, int]]]:
    """The planned calls of every document of docs."""
    return {doc: plan_parts(doc, read_lines(room / doc), gateway, model) for doc in docs}


def totals(plans) -> tuple[int, int, int]:
    """The tokens in, tokens out and calls of planned calls: the counted or estimated prompts,
    and OUTPUT_FACTOR of each for the reply."""
    tokens_in = 0
    tokens_out = 0
    calls = 0
    for ranges in plans:
        for _, _, tokens in ranges:
            tokens_in += tokens
            tokens_out += round(tokens * OUTPUT_FACTOR)
            calls += 1
    return tokens_in, tokens_out, calls


# ---------------------------------------------------------------- one call


def collapse(text: str) -> str:
    """Text with every run of whitespace made one space."""
    return " ".join(text.split())


def quote_of(lines: list[str], line: int, end_line: int) -> str:
    """The document's own words on lines line to end_line, collapsed, whole."""
    return collapse(" ".join(lines[line - 1 : end_line]))


def as_line(value) -> int | None:
    """A line number the model wrote, as an int, or None where it wrote none."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"\s*L?\d+\s*", value):
        return int(value.strip().lstrip("L"))
    return None


def in_document(raw: dict, count: int) -> bool:
    """Says whether an item's line stands in a document of count lines."""
    line = as_line(raw.get("line")) if isinstance(raw, dict) else None
    return line is not None and 1 <= line <= count


def build_item(doc: str, lines: list[str], raw: dict) -> dict:
    """One item: the model's fields, and the quote and anchor code builds from its lines."""
    found = {field: raw.get(field) for field in MODEL_FIELDS}
    if not in_document(raw, len(lines)):
        return {**found, "anchor": None, "quote": "", "unanchored": True}
    line = as_line(raw.get("line"))
    end_line = as_line(raw.get("end_line"))
    end_line = line if end_line is None or end_line < line else min(end_line, len(lines))
    found.update(line=line, end_line=end_line)
    return {**found, "anchor": anchor(doc, line), "quote": quote_of(lines, line, end_line), "unanchored": False}


def as_questions(value) -> list[int]:
    """The question numbers a reply gave, 1 to 5, each once and in order; anything else left out."""
    found = set()
    for entry in value if isinstance(value, list) else []:
        number = as_line(entry)
        if number is not None and 1 <= number <= len(QUESTIONS):
            found.add(number)
    return sorted(found)


def parse_reply(text: str) -> dict:
    """The reply's JSON object: what, items, and the paragraph and questions where the reply has
    them. Raises ValueError when it is not one."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("the reply is not a JSON object")
    items = data.get("items")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("the reply's items is not a list")
    paragraph = data.get("paragraph")
    return {"what": data.get("what"), "items": [entry for entry in items if isinstance(entry, dict)],
            "paragraph": paragraph.strip() if isinstance(paragraph, str) and paragraph.strip() else None,
            "questions": as_questions(data.get("questions"))}


class Usage:
    """The calls, tokens, dollars and seconds one document took."""

    def __init__(self):
        self.calls = 0
        self.draws = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.dollars = 0.0
        self.seconds = 0.0

    def add(self, completion: Completion, batch) -> None:
        if batch is not None:
            batch.record(completion)
        self.calls += 1
        self.draws += completion.draws
        self.tokens_in += completion.tokens_in
        self.tokens_out += completion.tokens_out
        self.seconds += completion.seconds
        try:
            self.dollars += call_dollars(completion)
        except KeyError:
            pass

    def record(self) -> dict:
        return {"calls": self.calls, "draws": self.draws, "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "dollars": round(self.dollars, 6), "seconds": round(self.seconds, 3)}


def ask(gateway, model: str, effort: str, messages: list[dict], usage: Usage, batch) -> dict:
    """One call and its parsed reply. A NoReply is booked and raised again."""
    try:
        completion = gateway.complete(model, messages, max_tokens=MAX_TOKENS, effort=effort, redraw=False)
    except NoReply as exc:
        usage.add(Completion("", exc.tokens_in, exc.tokens_out, exc.seconds, model, cost=exc.cost,
                             draws=exc.draws), batch)
        raise
    usage.add(completion, batch)
    messages.append({"role": "assistant", "content": completion.text})
    return parse_reply(completion.text)


def ask_part(doc: str, lines: list[str], first: int, last: int, gateway, batch, model: str,
             effort: str, usage: Usage) -> tuple[dict, list[dict]]:
    """One part's call, and the re-ask of its items whose line is outside the document: the
    reply's what, paragraph and questions, and its items."""
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": user_message(doc, lines, first, last)}]
    reply = ask(gateway, model, effort, messages, usage, batch)
    items = reply["items"]
    bad = [index for index, raw in enumerate(items) if not in_document(raw, len(lines))]
    if bad:
        listed = "\n".join(
            f"- line {items[index].get('line')!r}: {items[index].get('finding')}" for index in bad
        )
        messages.append({"role": "user", "content": REASK.format(last=len(lines), listed=listed)})
        try:
            again = ask(gateway, model, effort, messages, usage, batch)["items"]
        except ValueError:
            again = []
        for index, raw in zip(bad, again):
            if in_document(raw, len(lines)):
                items[index] = raw
    return {key: reply[key] for key in ("what", "paragraph", "questions")}, items


# A part whose call fails is asked this many times in all.
PART_TRIES = 2


def ask_part_again(doc: str, lines: list[str], first: int, last: int, gateway, batch, model: str,
                   effort: str, usage: Usage) -> tuple[dict | None, list[dict] | None, str | None]:
    """One part's call, asked once more where it fails: its what, paragraph and questions and its
    items, or None and the reason the last try failed."""
    reason = None
    for _ in range(PART_TRIES):
        try:
            head, raw_items = ask_part(doc, lines, first, last, gateway, batch, model, effort, usage)
            return head, raw_items, None
        except NoReply as exc:
            reason = ("the reply was cut off at its cap" if exc.cut_off else "no reply") + f": {exc}"
        except ValueError as exc:
            reason = f"the reply is not the JSON asked for: {exc}"
        except Exception as exc:
            if stops_every_call(exc):
                raise
            reason = f"{type(exc).__name__}: {exc}"
    return None, None, reason


def note_document(doc: str, lines: list[str], gateway, batch, model: str, effort: str,
                  ranges: list[tuple[int, int, int]] | None = None) -> dict:
    """The risk note of one document: what it is, its paragraph and the questions it bears on
    (each part's paragraph joined, its questions together), its items, the unanchored count, any error,
    the parts that failed twice, the document's estimated tokens and the usage. ranges is the
    document's plan_parts, made here when not given."""
    usage = Usage()
    started = time.monotonic()
    whats: list[str] = []
    paragraphs: list[str] = []
    questions: set[int] = set()
    items: list[dict] = []
    errors: list[str] = []
    failed: list[list[int]] = []
    if ranges is None:
        ranges = plan_parts(doc, lines, gateway, model)
    for first, last, _ in ranges:
        head, raw_items, reason = ask_part_again(doc, lines, first, last, gateway, batch, model, effort, usage)
        if reason is not None:
            errors.append(f"lines {first} to {last}: {reason}")
            failed.append([first, last])
            continue
        what = head["what"]
        if isinstance(what, str) and what.strip():
            whats.append(what.strip())
        if head["paragraph"]:
            paragraphs.append(head["paragraph"])
        questions.update(head["questions"])
        items += [build_item(doc, lines, raw) for raw in raw_items]
    record = usage.record()
    if not record["seconds"]:
        record["seconds"] = round(time.monotonic() - started, 3)
    return {
        "doc": doc,
        "what": whats[0] if whats else None,
        "paragraph": " ".join(paragraphs) or None,
        "questions": sorted(questions),
        "items": items,
        "unanchored": sum(1 for found in items if found["unanchored"]),
        "error": "; ".join(errors) or None,
        "failed_parts": failed,
        "doc_tokens": estimate_tokens("\n".join(lines)),
        "parts": len(ranges),
        "prompt_tokens": sum(tokens for _, _, tokens in ranges),
        "usage": record,
    }


# ---------------------------------------------------------------- the run


def estimate(room: Path, docs: list[str], gateway, model: str) -> tuple[int, int, int]:
    """The tokens in, tokens out and calls of a run over docs: counted where the route counts."""
    return totals(plan_room(room, docs, gateway, model).values())


def run(room: Path, out_dir: Path, docs: list[str], gateway, ledger, phase: int, model: str,
        effort: str, workers: int = WORKERS, keep: bool = False) -> dict:
    """Notes every document of docs in one ledger batch and writes one JSON per document and
    summary.json under out_dir. Raises CapExceeded before anything is sent past the cap. With
    keep, a document whose note is already in out_dir is read back with no call, and the summary
    counts it with the rest; where every note is there, no batch is opened."""
    kept: dict[str, dict] = {}
    if keep:
        for doc in docs:
            path = out_dir / note_name(doc)
            if path.is_file():
                kept[doc] = json.loads(path.read_text(encoding="utf-8"))
    asked = [doc for doc in docs if doc not in kept]
    written_now: dict[str, dict] = {}
    if asked:
        plans = plan_room(room, asked, gateway, model)
        tokens_in, tokens_out, _ = totals(plans.values())
        with ledger.batch(f"{room.name}-risknotes", phase, model, tokens_in, tokens_out) as batch:
            out_dir.mkdir(parents=True, exist_ok=True)

            def one(doc: str) -> dict:
                note = note_document(doc, read_lines(room / doc), gateway, batch, model, effort, plans[doc])
                note.update(model=model, effort=effort)
                (out_dir / note_name(doc)).write_text(
                    json.dumps(note, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                return note

            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                written_now = dict(zip(asked, pool.map(one, asked)))
    out_dir.mkdir(parents=True, exist_ok=True)
    written = [kept[doc] if doc in kept else written_now[doc] for doc in docs]
    summary = {
        "model": model,
        "effort": effort,
        "phase": phase,
        "documents": len(written),
        "items": sum(len(note["items"]) for note in written),
        "unanchored": sum(note["unanchored"] for note in written),
        "errors": {note["doc"]: note["error"] for note in written if note["error"]},
        "calls": sum(note["usage"]["calls"] for note in written),
        "draws": sum(note["usage"]["draws"] for note in written),
        "tokens_in": sum(note["usage"]["tokens_in"] for note in written),
        "tokens_out": sum(note["usage"]["tokens_out"] for note in written),
        "dollars": round(sum(note["usage"]["dollars"] for note in written), 6),
        "seconds": round(sum(note["usage"]["seconds"] for note in written), 3),
        "doc_tokens": sum(note["doc_tokens"] for note in written),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


# ---------------------------------------------------------------- compare


def line_of(anchor_text: str) -> int | None:
    """The line an `<doc>#l<n>` anchor names, or None for another shape."""
    match = _LINE_ANCHOR.search(anchor_text or "")
    return int(match.group(1)) if match else None


def covered(line: int, items: list[dict], end: int | None = None) -> bool:
    """Says whether an old finding covering lines line..end (end is line when its quote's lines
    are not known) meets a new item: the item's lines overlap that span, or its line stands
    within NEAR of the old line."""
    last = end if end is not None else line
    for found in items:
        if found.get("unanchored") or found.get("line") is None:
            continue
        start, stop = found["line"], found.get("end_line") or found["line"]
        if start <= last and line <= stop or abs(line - start) <= NEAR:
            return True
    return False


def quote_end(lines: list[str], line: int, quote: str) -> int | None:
    """The last line of an old finding's quote read from line on, whitespace collapsed, or None
    when the quote does not stand there within QUOTE_SEARCH lines."""
    wanted = collapse(quote or "")
    if not wanted or not 1 <= line <= len(lines):
        return None
    text = ""
    for n in range(line, min(len(lines), line + QUOTE_SEARCH - 1) + 1):
        text = collapse(f"{text} {lines[n - 1]}")
        if wanted in text:
            return n
    return None


def old_tree_findings(old_run: Path) -> list[dict]:
    """Every finding the old run's tree kept, in file order."""
    path = old_run / "tree.json"
    if not path.exists():
        return []
    built = json.loads(path.read_text(encoding="utf-8"))
    return [finding for group in built.get("groups", []) for finding in group.get("findings", [])]


def compare(out_dir: Path, old_run: Path, room: Path | None = None) -> dict:
    """Reads the new risk notes beside the old run's notes and tree for the same documents,
    prints one block per document and the totals, and returns them. The old note's size is
    its JSON without usage; the new note's is what the model wrote, its items' own fields and
    what, since the quotes are built by code. With room, an old finding spans its quote's lines
    in the document, so a new item pointing further into the same clause covers it."""
    findings = old_tree_findings(old_run)
    rows = []
    for path in sorted(out_dir.glob("*.json")):
        if path.name == "summary.json":
            continue
        note = json.loads(path.read_text(encoding="utf-8"))
        doc = note["doc"]
        old_path = old_run / "notes" / note_name(doc)
        old_note = json.loads(old_path.read_text(encoding="utf-8")) if old_path.exists() else {}
        old_usage = old_note.get("usage") or {}
        written = {"what": note.get("what"),
                   "items": [{field: found.get(field) for field in MODEL_FIELDS} for found in note["items"]]}
        mine = [finding for finding in findings if finding.get("doc") == doc]
        doc_lines = read_lines(room / doc) if room is not None and (room / doc).exists() else None

        def is_covered(finding: dict) -> bool:
            line = line_of(finding.get("anchor"))
            if line is None:
                return False
            end = quote_end(doc_lines, line, finding.get("quote", "")) if doc_lines else None
            return covered(line, note["items"], end)

        missed = [finding for finding in mine if not is_covered(finding)]
        rows.append({
            "doc": doc,
            "doc_tokens": note.get("doc_tokens", 0),
            "old": {
                "note_tokens": estimate_tokens(json.dumps(
                    {k: v for k, v in old_note.items() if k != "usage"}, ensure_ascii=False)) if old_note else 0,
                "calls": old_usage.get("calls", 0),
                "tokens_in": old_usage.get("tokens_in", 0),
                "tokens_out": old_usage.get("tokens_out", 0),
            },
            "new": {
                "note_tokens": estimate_tokens(json.dumps(written, ensure_ascii=False)),
                "calls": note["usage"]["calls"],
                "tokens_in": note["usage"]["tokens_in"],
                "tokens_out": note["usage"]["tokens_out"],
            },
            "items": len(note["items"]),
            "unanchored": note.get("unanchored", 0),
            "error": note.get("error"),
            "old_findings": len(mine),
            "covered": len(mine) - len(missed),
            "uncovered": [{"anchor": f.get("anchor"), "finding": f.get("finding")} for f in missed],
        })
    totals = {"documents": len(rows), "doc_tokens": sum(r["doc_tokens"] for r in rows),
              "old_findings": sum(r["old_findings"] for r in rows), "covered": sum(r["covered"] for r in rows)}
    for side in ("old", "new"):
        totals[side] = {key: sum(r[side][key] for r in rows) for key in ("note_tokens", "calls", "tokens_in", "tokens_out")}
    for r in rows:
        print(f"{r['doc']}  ({r['doc_tokens']} document tokens)")
        for side in ("old", "new"):
            s = r[side]
            print(f"  {side}: note {s['note_tokens']} tokens, {s['calls']} calls, "
                  f"{s['tokens_in']} in, {s['tokens_out']} out")
        print(f"  new items {r['items']}, unanchored {r['unanchored']}" + (f", error: {r['error']}" if r["error"] else ""))
        print(f"  old tree findings covered: {r['covered']} of {r['old_findings']}")
        for f in r["uncovered"]:
            print(f"    not covered: {f['anchor']}: {f['finding']}")
    print(f"total: {totals['documents']} documents, {totals['doc_tokens']} document tokens")
    for side in ("old", "new"):
        s = totals[side]
        print(f"  {side}: notes {s['note_tokens']} tokens, {s['calls']} calls, {s['tokens_in']} in, {s['tokens_out']} out")
    print(f"  old tree findings covered: {totals['covered']} of {totals['old_findings']}")
    return {"documents": rows, "totals": totals}


# ---------------------------------------------------------------- the command


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m rlm.risknotes")
    parser.add_argument("room")
    parser.add_argument("out_dir")
    parser.add_argument("--docs", nargs="+", required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--effort", default=DEFAULT_EFFORT)
    parser.add_argument("--phase", type=int, default=PHASE)
    parser.add_argument("--workers", type=int, default=WORKERS)
    parser.add_argument("--yes", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str], gateway: Gateway | None = None, ledger=None) -> int:
    """Runs the step, or `compare <out_dir> <old_run_dir> [<room_dir>]`, from the command line."""
    if argv[:1] == ["compare"]:
        if len(argv) not in (3, 4):
            print("usage: python -m rlm.risknotes compare <out_dir> <old_run_dir> [<room_dir>]")
            return 2
        compare(Path(argv[1]), Path(argv[2]), Path(argv[3]) if len(argv) == 4 else None)
        return 0
    args = parse_args(argv)
    if args.phase not in PHASE_CAPS:
        print(f"no such phase in the caps: {args.phase}")
        return 2
    if not priced(args.model):
        print(f"no such model in the price table: {args.model}")
        return 2
    room = Path(args.room)
    missing = [doc for doc in args.docs if not (room / doc).is_file()]
    if missing:
        print("not in the room: " + ", ".join(missing))
        return 2
    if gateway is None:
        gateway = Gateway()
    tokens_in, tokens_out, calls = estimate(room, args.docs, gateway, args.model)
    print(f"estimate: {len(args.docs)} documents, {calls} calls, {tokens_in} tokens in, "
          f"{tokens_out} tokens out, ${price(args.model, tokens_in, tokens_out):.4f} on {args.model} "
          f"at {args.effort} effort, phase {args.phase}")
    if not args.yes:
        print("nothing sent; add --yes to run")
        return 0
    if ledger is None:
        ledger = Ledger(Path(__file__).resolve().parents[2] / "LEDGER.md")
    try:
        summary = run(room, Path(args.out_dir), args.docs, gateway, ledger, args.phase, args.model,
                      args.effort, args.workers)
    except CapExceeded as exc:
        print(f"refused: {exc}")
        return 1
    print(f"{summary['documents']} documents, {summary['items']} items, {summary['unanchored']} unanchored, "
          f"{len(summary['errors'])} errors, {summary['calls']} calls, {summary['tokens_in']} in, "
          f"{summary['tokens_out']} out, ${summary['dollars']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
