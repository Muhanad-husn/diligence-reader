"""The room: risk notes in, one report out, with code placing every item.

risknotes.py reads each contract once and lists its terms as items, each with a tier, a kind,
one sentence and a quote code copied from the document's lines. This step turns the room's
items into the report the rest of the repository reads (write.HEADINGS, then the evidence).

The rule: code may repair or add, never delete. A model adds judgement on top and never sits
between an item and the report: it names items by number, code writes every citation and every
anchor, and nothing a model returns can delete an item. A counter checks on every build that
each item handed to a step comes out of it whole, and stops the run naming the step and the
items where one does not.

1. Prepare. Each item's quote is built again, whole, from its document's lines, and an item
   whose line is outside its document is cited to the document's first section.
2. Rank. The high and medium items are ranked together, room-wide, each given as
   `<n>. [<tier>; <kind>] <finding> (<amount>)` under its document's one sentence `what`. The
   model returns the order as item numbers. Code puts every item the reply leaves out or repeats
   after the ranked ones in its original order, and ignores unknown numbers; all three are
   counted. A rank prompt at the price step, or whose answer the reply room cannot hold, is
   ranked in parts and the parts' orders are interleaved by code. The report's findings are the
   first N of that one ranking, N the room's high items; every ranked item after them stands in
   the appendix in rank order under FURTHER_HEADING. Low items, and items of a tier the note did
   not name, go to Lesser issues in the appendix in document order.
3. Repair. Every finding is read with verify's number and certainty checks against its cited
   sections. One that fails goes back to the model once, with its contract text, to be written
   again. The sentence written back stands where it passes; otherwise the model's own finding
   stands, with its citation, and is counted. No finding is replaced by a quote.
4. Summary. One call over the top items of the findings order, numbered. It returns the four
   executive summary sentences, the three sentences on the most material issue and the themes,
   each with the item numbers it rests on, a recommendation and a calculation. Code cites each
   sentence from its items. A sentence that fails a check is cited to more of the given items of
   the same documents where they carry its figures, else goes back to the model once like a
   finding, else stands as written with its citation and is counted. None is replaced or
   dropped. A call that fails or returns nothing usable leaves code writing the sections from
   the top items' sentences.
5. Assembly by code. Every item is one numbered line of Findings ranked by materiality in the
   report, or of the further ranked findings or Lesser issues in the appendix, cited on every
   sentence. Incomplete copies are placed by their tier like any
   item, and their documents are named once more in a short list of documents to request from
   the seller. A citation names the section of the room that holds the item's line, the anchor
   ingest gives the block the line sits in, so the verifier resolves it; the item's own line
   anchor stands in the evidence. The evidence lists each item's quote under its line anchor.

`python -m rlm.room <room_dir> <run_dir>` runs risknotes on every text document of the room
(or --docs), then the room's calls, then the assembly, and writes run_dir/report.md,
appendix.md and room.json. --from-notes reuses a risknotes out_dir and makes only the room's
calls. One estimate for every call is printed first, and without --yes nothing is sent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import threading
from collections import Counter
from pathlib import Path

from rlm import risknotes
from rlm.amounts import AMOUNT, normalise_amount
from rlm.coverage import flat
from rlm.gateway import PHASE_CAPS, CapExceeded, Completion, Gateway, Ledger, NoReply, api_price, estimate_tokens, price, priced
from rlm.ingest import read_document
from rlm.sections import to_record
from rlm.verify import check_certainty, check_numbers, strip_citations
from rlm.write import (ABBREVIATIONS, BREAKDOWN_HEADING, CALCULATION, CITATION_TEXT, EVIDENCE_HEADING, HEADINGS,
                       LEFT_OUT_HEADING, RECOMMENDATION, REQUEST_HEADING, split_sentences)

DEFAULT_MODEL = risknotes.DEFAULT_MODEL
PHASE = risknotes.PHASE
NOTES_EFFORT = risknotes.DEFAULT_EFFORT
RANK_EFFORT = "medium"
# The summary is the one place judgement is concentrated: one call reads the top of the room
# and says what matters most, so it thinks at high effort.
SUMMARY_EFFORT = "high"
# A repair writes a sentence again against the text it rests on; it needs little thought.
REPAIR_EFFORT = "low"

# Haiku 5.5's price step, read here so a test can lower it for this step alone.
PROMPT_LIMIT = risknotes.PROMPT_LIMIT

# The reply cap holds thinking and the answer. An answer is planned to take at most this many
# of its tokens, so half the cap is left for thinking; a call whose answer is estimated past it
# is refused before it is sent.
ANSWER_LIMIT = risknotes.MAX_TOKENS // 2

# The tokens one item number takes in a rank answer, with its comma and space: up to four
# digits are two tokens, the separator one.
RANK_TOKENS_PER_ITEM = 3
ANSWER_OVERHEAD = 10

# The summary is given the top items until its prompt reaches this many tokens, well under the
# price step, and never fewer than SUMMARY_MIN items or all the high items.
SUMMARY_BUDGET = 40_000
SUMMARY_MIN = 40

# The tokens of the rank prompt per document, for the estimate before any note exists. Read off
# the saved notes of the KeySpan and Meadowbrook rooms (runs/unseen-1, runs/sealed-170/room-haiku)
# by characters over four times risknotes.INPUT_FACTOR: 2,569 and 1,650 a document, for 27.4
# and 16.6 high and medium items a document. The larger, rounded up.
RANK_TOKENS_PER_DOC = 2_600

# The tokens of the repair prompts per document, for the same estimate, read off the same notes:
# 3,330 and 2,710 a document, for 6.3 and 4.9 findings a document that fail a check.
REPAIR_TOKENS_PER_DOC = 3_400

# The reply tokens each call is estimated at for its thinking, the answer added. Not measured.
# The cap on the reply is risknotes.MAX_TOKENS.
RANK_OUTPUT_TOKENS = 8_000
REPAIR_OUTPUT_TOKENS = 2_000
SUMMARY_OUTPUT_TOKENS = 16_000

# The characters of contract text a repaired sentence is given: its cited sections, then its
# quote. The sentence itself is never cut.
REPAIR_CONTEXT = 6_000

FINDINGS, FURTHER, LESSER = "findings", "further", "lesser"

# The appendix heading of the ranked items past the report's findings, in rank order.
FURTHER_HEADING = "Further findings ranked by materiality"

# The model's sentences on what each kind of item means for the deal, read against the
# breakdown table.
THEMES_HEADING = "Themes across the room"
INCOMPLETE = "incomplete copy"

RANK_SYSTEM = """You advise a buyer acquiring the company whose data room this is. Below are the high and medium tier terms a reader found in the room's contracts, numbered, each with its tier and kind, under the document it comes from.

Order them by materiality for this buyer: first the term that makes the buyer pay, lose or settle the most because of the acquisition, last the least. Judge by money at stake, by what the deal itself triggers, and by what the buyer must settle before or at closing.

Answer with one JSON object and nothing else, holding every item number once:
{"order": [3, 1, 2]}"""

REPAIR_SYSTEM = """You check sentences a reader wrote about a buyer's acquisition against the contract text each one rests on. Each sentence below failed a check: a number in it does not stand in its contract text, or a word in it says more certainty than its contract text does.

Write each sentence again so that every number in it stands in its contract text as the text writes it and no word is more certain than the text. Keep what it says about the buyer, the parties and the figures the text carries. Write no citations, anchors or document names in brackets.

Answer with one JSON object and nothing else, holding every sentence number once:
{"fixes": [{"n": 1, "text": "..."}]}"""

SUMMARY_SYSTEM = """You advise a buyer acquiring the company whose data room this is. Below are the most material terms a reader found in the room's contracts, numbered in order of materiality, each with the document's own words.

Write:
- executive_summary: four sentences a deal lead reads first, on what the buyer pays, loses or must settle because of the acquisition.
- most_material: three sentences quantifying the most material issue.
- themes: one sentence for each of the four to six kinds in the breakdown that matter most to the buyer, saying what that kind of term means for the deal across the room. The table gives the counts; write no counts.
- recommendation: one line, a deal action with one dollar figure.
- calculation: one line `(<low> + <high>) / 2 = <mid>, rounded to <n>, range <low> to <high>`, using only amounts the items carry, or an empty string where the items carry no range.

Each sentence is {"text": "...", "items": [numbers of the items it rests on]}. Use only figures the cited items' words carry. Write no citations, anchors or document names in brackets; the reader adds the citations from the item numbers.

Answer with one JSON object and nothing else:
{"executive_summary": [{"text": "...", "items": [1]}], "most_material": [{"text": "...", "items": [1, 2]}], "themes": [{"text": "...", "items": [3, 7]}], "recommendation": "...", "calculation": "..."}"""

_LINE_ANCHOR = re.compile(r"#l(\d+)$")
_BRACKETS = str.maketrans("[]", "()")
_CITATION_RUN = re.compile(rf"(\S+)(?:\s*{CITATION_TEXT})+")
_STOPS = re.compile(r"[.!?]")


# ---------------------------------------------------------------- the counter


class LostItems(Exception):
    """A step handed back fewer items than it was given, or an item changed on its way."""

    def __init__(self, step: str, ids: list[str], kind: str = "lost"):
        self.step = step
        self.ids = list(ids)
        self.kind = kind
        shown = ", ".join(self.ids[:40]) + (" and more" if len(self.ids) > 40 else "")
        super().__init__(f"the {step} step {kind} {len(self.ids)} items: {shown}")


class ReplyCapTooSmall(ValueError):
    """A call whose answer the reply room cannot hold, refused before it is sent."""


def kept_losses(given: list[dict], returned: list[dict]) -> dict[str, list[str]]:
    """The ids of given items a step did not return, returned twice, or returned unasked."""
    wanted = [item["id"] for item in given]
    counts = Counter(item["id"] for item in returned)
    known = set(wanted)
    found = {"missing": [one for one in wanted if counts[one] == 0],
             "twice": [one for one in wanted if counts[one] > 1],
             "unknown": [one for one in counts if one not in known]}
    return {key: ids for key, ids in found.items() if ids}


LOSS_WORDS = {"missing": "lost", "cut": "cut", "failed_parts": "lost", "twice": "repeated",
              "unknown": "added unknown", "replaced": "replaced", "split": "split"}


def count_kept(step: str, given: list[dict], returned: list[dict]) -> None:
    """Raises LostItems naming the step where it did not return each given item exactly once."""
    for kind, ids in kept_losses(given, returned).items():
        raise LostItems(step, ids, LOSS_WORDS[kind])


def _words(text: str) -> str:
    return " ".join(_STOPS.sub(" ", flat(strip_citations(text))).split())


def placement_losses(items: dict[str, dict], placed: list[tuple[str, str]]) -> dict[str, list[str]]:
    """What the placed lines lost of the items, by class: an item not placed, placed twice, its
    sentence replaced (its words do not stand whole in its line), or split (a citation put in
    the middle of its line after an abbreviation, which cuts a sentence in two)."""
    counts = Counter(item_id for item_id, _ in placed)
    found: dict[str, list[str]] = {"missing": [one for one in items if counts[one] == 0],
                                   "twice": [one for one in items if counts[one] > 1],
                                   "replaced": [], "split": []}
    abbreviations = {word.rstrip(".") for word in ABBREVIATIONS}
    for item_id, line in placed:
        item = items.get(item_id)
        if item is None:
            continue
        if _words(sentence_of(item)) not in _words(line):
            found["replaced"].append(item_id)
        runs = list(_CITATION_RUN.finditer(line))
        if any(match.group(1).lower() in abbreviations for match in runs[:-1]):
            found["split"].append(item_id)
    return {key: ids for key, ids in found.items() if ids}


def quote_losses(items: list[dict], lines_of: dict[str, list[str]]) -> list[str]:
    """The ids of anchored items whose quote is not the whole of its lines in the document."""
    lost = []
    for item in items:
        lines = lines_of.get(item["doc"])
        if not anchored(item) or lines is None or not item.get("line") or item["line"] > len(lines):
            continue
        if item.get("quote") != risknotes.quote_of(lines, item["line"], item.get("end_line") or item["line"]):
            lost.append(item["id"])
    return lost


# ---------------------------------------------------------------- the notes


def item_id(doc: str, index: int) -> str:
    """The id of the index-th item of a document's note, which room.json lists items by."""
    return f"{doc}@{index}"


def load_notes(notes_dir: Path) -> list[dict]:
    """Every note of a risknotes out_dir, in document order (by name), summary.json left out."""
    notes = []
    for path in sorted(Path(notes_dir).glob("*.json")):
        if path.name == "summary.json":
            continue
        notes.append(json.loads(path.read_text(encoding="utf-8")))
    return sorted(notes, key=lambda note: note["doc"])


def room_items(notes: list[dict]) -> list[dict]:
    """Every item of every note, each with its id, document and the document's what, in
    document order: by document, then by line, an item with no line after the rest."""
    found = []
    for place, note in enumerate(notes):
        for index, item in enumerate(note.get("items") or []):
            found.append({**item, "id": item_id(note["doc"], index), "doc": note["doc"],
                          "what": note.get("what"), "_order": (place, item.get("line") or math.inf, index)})
    found.sort(key=lambda item: item["_order"])
    return found


def tier(item: dict) -> str:
    return str(item.get("tier") or "").strip().lower()


def anchored(item: dict) -> bool:
    """Says whether the item names a line inside its document."""
    return bool(item.get("anchor")) and not item.get("unanchored")


def is_incomplete(item: dict) -> bool:
    return str(item.get("kind") or "").strip().lower() == INCOMPLETE


def money(amount) -> float | None:
    """The largest dollar figure an item's amount writes, or None where it writes none."""
    if not amount:
        return None
    found = []
    for match in AMOUNT.finditer(str(amount)):
        if not match.group("currency"):
            continue
        value, _ = normalise_amount(match.group(0))
        found.append(value)
    return max(found) if found else None


def split(items: list[dict]) -> dict[str, list[dict]]:
    """The items as highs, mediums and lesser, each in document order, by tier alone."""
    found: dict[str, list[dict]] = {"high": [], "medium": [], LESSER: []}
    for item in items:
        found[tier(item) if tier(item) in ("high", "medium") else LESSER].append(item)
    return found


# ---------------------------------------------------------------- prompts and calls


def prompt_count(gateway, model: str, system: str, user: str) -> int:
    """The prompt's tokens: the gateway's free count, else characters over four times
    risknotes.INPUT_FACTOR."""
    counted = gateway.count_tokens(model, system, [{"role": "user", "content": user}])
    if counted is not None:
        return counted
    return math.ceil((estimate_tokens(system) + estimate_tokens(user)) * risknotes.INPUT_FACTOR)


def item_line(number: int, item: dict) -> str:
    amount = flat(item.get("amount")) if item.get("amount") else "no amount"
    label = f"{tier(item) or 'no tier'}; {flat(item.get('kind') or 'unnamed')}"
    return f"{number}. [{label}] {flat(item.get('finding') or '')} ({amount})"


def rank_user(numbered: list[tuple[int, dict]]) -> str:
    """The rank prompt's user turn: each document's what once, then its numbered items."""
    lines = []
    doc = None
    for number, item in numbered:
        if item["doc"] != doc:
            doc = item["doc"]
            lines += ["", f"Document {doc}: {flat(item.get('what') or 'no description')}"]
        lines.append(item_line(number, item))
    return "\n".join(lines).strip()


def rank_answer_tokens(count: int) -> int:
    """The estimated tokens of a rank answer holding count item numbers."""
    return ANSWER_OVERHEAD + RANK_TOKENS_PER_ITEM * count


def cut_parts(numbered: list, system: str, user_of, answer_of, gateway, model: str) -> list[tuple[list, int]]:
    """The calls over numbered entries as (entries, counted prompt tokens): each prompt under
    PROMPT_LIMIT and each answer, answer_of(entries), at most ANSWER_LIMIT. The whole is counted
    first; past either line, the entries are cut in turn at the ratio of count to estimate, each
    part counted again, and the cut redone at the worst ratio while any part is at the limit.
    Raises ReplyCapTooSmall when one entry's answer alone passes ANSWER_LIMIT, and ValueError
    when one entry's prompt alone passes the price step."""
    if not numbered:
        return []
    for entry in numbered:
        if answer_of([entry]) > ANSWER_LIMIT:
            raise ReplyCapTooSmall(f"one entry's answer passes the reply room of {ANSWER_LIMIT} tokens")
    base = estimate_tokens(system)
    costs = [estimate_tokens(user_of([entry])) + 1 for entry in numbered]
    whole = prompt_count(gateway, model, system, user_of(numbered))
    if whole < PROMPT_LIMIT and answer_of(numbered) <= ANSWER_LIMIT:
        return [(numbered, whole)]
    ratio = whole / (base + sum(costs))
    found: list[tuple[list, int]] = []
    for _ in range(risknotes.MAX_REPLANS):
        cuts: list[list] = [[]]
        sizes: list[int] = [base]
        for entry, cost in zip(numbered, costs):
            if cuts[-1] and ((sizes[-1] + cost) * ratio >= PROMPT_LIMIT
                             or answer_of(cuts[-1] + [entry]) > ANSWER_LIMIT):
                cuts.append([])
                sizes.append(base)
            cuts[-1].append(entry)
            sizes[-1] += cost
        found = [(part, prompt_count(gateway, model, system, user_of(part))) for part in cuts]
        if all(tokens < PROMPT_LIMIT for _, tokens in found):
            return found
        if any(len(part) == 1 and tokens >= PROMPT_LIMIT for part, tokens in found):
            raise ValueError("one entry's prompt passes the price step")
        ratio = max(tokens / size for (_, tokens), size in zip(found, sizes)) * 1.01
    raise ValueError("the prompt could not be cut under the price step")


def rank_parts(numbered: list[tuple[int, dict]], gateway, model: str) -> list[tuple[list[tuple[int, dict]], int]]:
    """The rank calls as (numbered items, counted prompt tokens), each under PROMPT_LIMIT and
    each answer within ANSWER_LIMIT."""
    return cut_parts(numbered, RANK_SYSTEM, rank_user, lambda part: rank_answer_tokens(len(part)), gateway, model)


def call(gateway, model: str, effort: str, system: str, user: str, usage, batch,
         replies: Path | None = None, answer_tokens: int = 0) -> str | None:
    """One call with redraw off; its usage is booked. None where no reply came back. Raises
    ReplyCapTooSmall, before anything is sent, where answer_tokens passes ANSWER_LIMIT.

    Each reply is written under replies the moment it returns, keyed by the whole prompt, and a
    prompt already answered there is read back with no call: a run that dies after it has paid
    keeps what it paid for."""
    if answer_tokens > ANSWER_LIMIT:
        raise ReplyCapTooSmall(f"an answer of {answer_tokens} tokens passes the reply room of {ANSWER_LIMIT}")
    saved = None
    if replies is not None:
        key = hashlib.sha256(json.dumps([model, effort, system, user]).encode("utf-8")).hexdigest()
        saved = replies / f"{key[:32]}.json"
        if saved.is_file():
            return json.loads(saved.read_text(encoding="utf-8"))["text"]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    try:
        completion = gateway.complete(model, messages, max_tokens=risknotes.MAX_TOKENS, effort=effort,
                                      redraw=False)
    except NoReply as exc:
        usage.add(Completion("", exc.tokens_in, exc.tokens_out, exc.seconds, model, cost=exc.cost,
                             draws=exc.draws), batch)
        return None
    usage.add(completion, batch)
    if saved is not None and completion.text:
        # Written aside and moved into place, so a call running beside this one with the same
        # prompt never reads a half written reply.
        saved.parent.mkdir(parents=True, exist_ok=True)
        aside = saved.with_name(f"{saved.stem}.{threading.get_ident()}.tmp")
        aside.write_text(json.dumps({"model": model, "effort": effort, "text": completion.text},
                                    ensure_ascii=False), encoding="utf-8")
        try:
            os.replace(aside, saved)
        except PermissionError:
            # Windows refuses the move while a reader holds the reply another call saved first.
            aside.unlink(missing_ok=True)
    return completion.text


def parse_json(text: str | None):
    """The reply's JSON value, or None where it is not JSON. A reply of several objects is read
    as one, every key kept and the first value of a repeated key winning."""
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    values = []
    at = 0
    while True:
        start = min((found for found in (text.find("{", at), text.find("[", at)) if found >= 0), default=-1)
        if start < 0:
            break
        try:
            value, at = decoder.raw_decode(text, start)
        except ValueError:
            at = start + 1
            continue
        values.append(value)
    if not values:
        return None
    if not all(isinstance(value, dict) for value in values):
        return values[0]
    merged: dict = {}
    for value in values:
        for key, found in value.items():
            merged.setdefault(key, found)
    return merged


def reply_order(text: str | None) -> list:
    """The list of item numbers a rank reply holds: a bare list, or the list under "order"."""
    data = parse_json(text)
    if isinstance(data, dict):
        data = data.get("order")
    return data if isinstance(data, list) else []


def as_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def merge_order(reply: list, allowed) -> tuple[list[int], dict[str, int]]:
    """The full order of the allowed item numbers (an int n means 1 to n): the reply's own
    order, then every number it left out in the original order. Repeats and numbers outside
    allowed are skipped; all three are counted."""
    allowed = list(range(1, allowed + 1)) if isinstance(allowed, int) else list(allowed)
    known = set(allowed)
    order: list[int] = []
    seen: set[int] = set()
    counts = {"left_out": 0, "repeated": 0, "unknown": 0}
    for value in reply:
        number = as_number(value)
        if number is None or number not in known:
            counts["unknown"] += 1
        elif number in seen:
            counts["repeated"] += 1
        else:
            order.append(number)
            seen.add(number)
    missing = [number for number in allowed if number not in seen]
    counts["left_out"] = len(missing)
    return order + missing, counts


def interleave(orders: list[list[int]]) -> list[int]:
    """The parts' orders merged by taking each part's next item in turn."""
    found = []
    for place in range(max((len(order) for order in orders), default=0)):
        found += [order[place] for order in orders if place < len(order)]
    return found


def rank(items: list[dict], gateway, model: str, effort: str, usage, batch,
         replies: Path | None = None) -> tuple[list[dict], dict]:
    """The high and medium items in the model's order of materiality, with every left out item
    after the ranked ones by code, and the counts."""
    record = {"items": len(items), "calls": 0, "parts": 0, "left_out": 0, "repeated": 0, "unknown": 0}
    if not items:
        return [], record
    numbered = list(enumerate(items, start=1))
    parts = rank_parts(numbered, gateway, model)
    record["parts"] = len(parts)
    orders = []
    for part, _ in parts:
        text = call(gateway, model, effort, RANK_SYSTEM, rank_user(part), usage, batch, replies,
                    rank_answer_tokens(len(part)))
        record["calls"] += 1
        order, counts = merge_order(reply_order(text), [number for number, _ in part])
        for key, value in counts.items():
            record[key] += value
        orders.append(order)
    return [items[number - 1] for number in interleave(orders)], record


# ---------------------------------------------------------------- checks and repair


def item_citations(item: dict) -> list[str]:
    """The item's citations: one for each section its lines run through."""
    return [f"[{item['doc']} | {anchor}]" for anchor in item["cites"]]


def citation(item: dict) -> str:
    return " ".join(item_citations(item))


def clean(text) -> str:
    """Model text on one line, with any citation it wrote cut out and brackets made round."""
    return flat(strip_citations(str(text or ""))).translate(_BRACKETS).strip()


def cited(text: str, items: list[dict]) -> str:
    """The text with its items' citations before every full stop, split into sentences the way
    the verifier splits them, so every sentence is cited by code."""
    cites = " ".join(dict.fromkeys(one for item in items for one in item_citations(item)))
    body = clean(text) or "No finding was written for this item."
    if not cites:
        return body
    found = []
    for sentence in split_sentences(body):
        words = sentence.rstrip().rstrip(".!?").rstrip()
        if words:
            found.append(f"{words} {cites}.")
    return " ".join(found)


def finding_text(item: dict) -> str:
    finding = clean(item.get("finding"))
    if finding:
        return finding
    return f"A {clean(item.get('kind')) or 'unnamed'} term with no finding written"


def sentence_of(item: dict) -> str:
    """The sentence the item is placed with: its repaired finding, else its finding."""
    return item.get("sentence") or finding_text(item)


def evidence_records(items: list[dict], texts: dict[str, str]) -> list[dict]:
    """The records a sentence citing items is read against: each item's section and quote."""
    return [{"anchor": anchor, "text": texts.get(anchor, "") + " " + (item.get("quote") or "")}
            for item in items for anchor in item["cites"]]


def problems(heading: str, line: str, items: list[dict], texts: dict[str, str]) -> list[str]:
    """What verify's number and certainty checks find wrong with the line against its items."""
    report = f"## {heading}\n\n{line}\n"
    records = evidence_records(items, texts)
    return [found["reason"] for found in check_numbers(report, records) + check_certainty(report, records)]


def passes(heading: str, line: str, items: list[dict], texts: dict[str, str]) -> bool:
    """Says whether verify's number and certainty checks pass the line against its items: every
    number is in their sections and no word sits on a certainty rung above theirs."""
    return not problems(heading, line, items, texts)


def contract_text(items: list[dict], texts: dict[str, str]) -> str:
    """The text a repaired sentence is given: its items' cited sections, then their quotes."""
    parts = [texts.get(anchor, "") for item in items for anchor in item["cites"]]
    parts += [item.get("quote") or "" for item in items]
    return flat(" ".join(dict.fromkeys(part for part in parts if part)))[:REPAIR_CONTEXT]


def repair_user(numbered: list[tuple[int, dict]]) -> str:
    """The repair prompt's user turn: each sentence, what the check found, and its text."""
    lines = []
    for number, entry in numbered:
        lines += [f"{number}. Sentence: {flat(entry['text'])}",
                  f"   Check: {'; '.join(entry['problems'])}",
                  f'   Contract text: "{entry["context"]}"', ""]
    return "\n".join(lines).strip()


def repair_answer_tokens(part: list[tuple[int, dict]]) -> int:
    """The estimated tokens of a repair answer: each sentence written again, with its number."""
    return ANSWER_OVERHEAD + sum(2 * estimate_tokens(entry["text"]) + 10 for _, entry in part)


def repair_entry(text: str, items: list[dict], heading: str, texts: dict[str, str]) -> dict:
    """One sentence to repair, with what the checks found and its contract text."""
    return {"text": text, "items": items, "heading": heading,
            "problems": problems(heading, cited(text, items), items, texts),
            "context": contract_text(items, texts)}


def repair(entries: list[dict], gateway, model: str, usage, batch, texts: dict[str, str],
           replies: Path | None = None, system: str = REPAIR_SYSTEM) -> tuple[list[str], dict]:
    """Each entry of repair_entry asked back once under system, in as few calls as fit, with its contract
    text. The sentence written back where it passes the checks, else the entry's own text; one
    sentence for each entry, in order, and the counts."""
    record = {"given": len(entries), "calls": 0, "repaired": 0, "kept_failing": 0}
    if not entries:
        return [], record
    numbered = list(enumerate(entries, start=1))
    fixes: dict[int, str] = {}
    for part, _ in cut_parts(numbered, system, repair_user, repair_answer_tokens, gateway, model):
        text = call(gateway, model, REPAIR_EFFORT, system, repair_user(part), usage, batch, replies,
                    repair_answer_tokens(part))
        record["calls"] += 1
        data = parse_json(text)
        found = data.get("fixes") if isinstance(data, dict) else data
        allowed = {number for number, _ in part}
        for fix in found if isinstance(found, list) else []:
            number = as_number(fix.get("n")) if isinstance(fix, dict) else None
            if number in allowed and number not in fixes:
                fixes[number] = clean(fix.get("text"))
    sentences = []
    for number, entry in numbered:
        fixed = fixes.get(number)
        if fixed and passes(entry["heading"], cited(fixed, entry["items"]), entry["items"], texts):
            sentences.append(fixed)
            record["repaired"] += 1
        else:
            sentences.append(clean(entry["text"]))
            record["kept_failing"] += 1
    return sentences, record


def repair_findings(items: list[dict], heading_of, gateway, model: str, usage, batch, texts: dict[str, str],
                    replies: Path | None = None) -> tuple[dict, list[str]]:
    """Sets each item's sentence: its finding where it passes the checks, else the repair of
    it. An item with no citation has nothing to check against and keeps its finding. Returns
    the counts and the ids of the items whose finding still fails."""
    failing = []
    for item in items:
        item["sentence"] = finding_text(item)
        if item["cites"] and not passes(heading_of(item), cited(item["sentence"], [item]), [item], texts):
            failing.append(item)
    entries = [repair_entry(item["sentence"], [item], heading_of(item), texts) for item in failing]
    sentences, record = repair(entries, gateway, model, usage, batch, texts, replies)
    kept = []
    for item, sentence, entry in zip(failing, sentences, entries):
        item["sentence"] = sentence
        if sentence == clean(entry["text"]):
            kept.append(item["id"])
    return record, kept


# ---------------------------------------------------------------- the summary


def kind_of(item: dict) -> str:
    return clean(item.get("kind")).lower() or "unnamed"


def breakdown(groups: dict[str, list[dict]]) -> str:
    """The room's items counted by kind and by tier, largest kind first, with a row for all."""
    columns = ("high", "medium", LESSER)
    counts: dict[str, list[int]] = {}
    for place, group in enumerate(columns):
        for item in groups[group]:
            counts.setdefault(kind_of(item), [0] * len(columns))[place] += 1
    rows = sorted(counts.items(), key=lambda row: (-sum(row[1]), row[0]))
    totals = [sum(found[place] for _, found in rows) for place in range(len(columns))]
    lines = ["| Kind | High | Medium | Lesser | Total |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for kind, found in rows + [("All", totals)]:
        lines.append(f"| {kind} | " + " | ".join(str(n) for n in found) + f" | {sum(found)} |")
    return "\n".join(lines)


def summary_user(top: list[dict], table: str = "") -> str:
    """The summary prompt's user turn: the room's breakdown, the documents' whats, then the
    numbered items with their words."""
    docs: dict[str, str] = {}
    for item in top:
        docs.setdefault(item["doc"], flat(item.get("what") or "no description"))
    lines = (["Breakdown of every item in the room:", table, ""] if table else []) + ["Documents:"] + [f"- {doc}: {what}" for doc, what in docs.items()] + ["", "Items:"]
    for number, item in enumerate(top, start=1):
        lines.append(item_line(number, item) + f" in {item['doc']}")
        lines.append(f'   Words: "{flat(item.get("quote") or "")}"')
    return "\n".join(lines)


def summary_top(pool: list[dict], highs: int, gateway, model: str, table: str = "") -> tuple[list[dict], int]:
    """The top items the summary is given and its counted prompt: the first SUMMARY_MIN or the
    first highs, whichever is more, and more while the estimate stays under SUMMARY_BUDGET; cut
    back while the count is at PROMPT_LIMIT."""
    budget = min(SUMMARY_BUDGET, PROMPT_LIMIT)
    least = min(len(pool), max(SUMMARY_MIN, highs))
    size = estimate_tokens(SUMMARY_SYSTEM) + estimate_tokens(summary_user(pool[:least], table))
    count = least
    while count < len(pool):
        size += estimate_tokens(summary_user(pool[count:count + 1])) + 1
        if size * risknotes.INPUT_FACTOR >= budget:
            break
        count += 1
    tokens = prompt_count(gateway, model, SUMMARY_SYSTEM, summary_user(pool[:count], table))
    while tokens >= PROMPT_LIMIT and count > 1:
        count = max(1, int(count * 0.9))
        tokens = prompt_count(gateway, model, SUMMARY_SYSTEM, summary_user(pool[:count], table))
    return pool[:count], tokens


def summary_slots(entries, top: list[dict], heading: str, want: int, texts: dict[str, str],
                  record: dict) -> list[dict]:
    """Up to want sentences of one summary section as {"text", "items", "heading", "pass"}, each
    with the items its numbers name. One that names no item rests on the top item at its place;
    one that fails a check is cited to more of the top items of its own documents where they
    carry what it lacks."""
    found = []
    entries = [entry for entry in entries if isinstance(entry, dict) and clean(entry.get("text"))] \
        if isinstance(entries, list) else []
    for place, entry in enumerate(entries[:want]):
        numbers = [as_number(value) for value in entry.get("items") or []] \
            if isinstance(entry.get("items"), list) else []
        items: list[dict] = []
        for number in numbers:
            if number is not None and 1 <= number <= len(top) and top[number - 1] not in items:
                items.append(top[number - 1])
        if not items:
            items = [top[min(place, len(top) - 1)]]
            record["cited_by_code"] += 1
        text = clean(entry["text"])
        if passes(heading, cited(text, items), items, texts):
            found.append({"text": text, "items": items, "heading": heading, "pass": True})
            continue
        more = recited(text, items, top, heading, texts)
        if more:
            found.append({"text": text, "items": more, "heading": heading, "pass": True})
            record["recited"] += 1
            continue
        found.append({"text": text, "items": items, "heading": heading, "pass": False})
    return found


def standin(items: list[dict], used: set[str], heading: str, texts: dict[str, str]) -> dict | None:
    """The first item not cited in the section yet whose sentence passes both checks whole."""
    for item in items:
        if item["id"] not in used and item.get("cites") and \
                passes(heading, cited(sentence_of(item), [item]), [item], texts):
            return item
    return None


def failures(heading: str, text: str, items: list[dict], texts: dict[str, str]) -> int:
    return len(problems(heading, cited(text, items), items, texts))


def recited(text: str, items: list[dict], top: list[dict], heading: str, texts: dict[str, str]) -> list[dict] | None:
    """The items a summary sentence rests on with the given items added whose sections carry
    what its own items lack, or None where no given item makes it pass. A model that names the
    wrong item for a figure its document holds keeps its sentence. Only the documents it named
    are searched: the same figure in another contract is a coincidence, not the source."""
    items = list(items)
    docs = {item["doc"] for item in items}
    left = failures(heading, text, items, texts)
    for item in top:
        if item in items or item["doc"] not in docs:
            continue
        found = failures(heading, text, items + [item], texts)
        if found < left:
            items, left = items + [item], found
        if not left:
            return items
    return None


def fallback(top: list[dict], want: int, heading: str, texts: dict[str, str]) -> list[str]:
    """A section the model gave nothing usable for: the sentences of the top items that pass
    whole, or the top items' own sentences where none does, so the section is never empty."""
    used: set[str] = set()
    found = []
    while len(found) < want:
        stand = standin(top, used, heading, texts)
        if not stand:
            break
        found.append(cited(sentence_of(stand), [stand]))
        used.add(stand["id"])
    return found or [cited(sentence_of(item), [item]) for item in top[:want]]


def summarise(top: list[dict], gateway, model: str, effort: str, usage, batch,
              texts: dict[str, str], replies: Path | None = None,
              table: str = "") -> tuple[dict, dict]:
    """The executive summary, the most material issue and the themes as lines, and the counts.
    Every sentence the model gave is written; none is replaced or dropped."""
    record = {"calls": 0, "items_given": len(top), "given": 0, "written": 0, "recited": 0, "repaired": 0,
              "kept_failing": 0, "cited_by_code": 0, "fallback": False, "recommendation": False,
              "calculation": "none"}
    sections = {"summary": [], "material": [], "themes": [], "recommendation": None, "calculation": None}
    if not top:
        return sections, record
    text = call(gateway, model, effort, SUMMARY_SYSTEM, summary_user(top, table), usage, batch, replies)
    record["calls"] = 1
    data = parse_json(text)
    if not isinstance(data, dict):
        data = {}
    wanted = {"summary": ("executive_summary", HEADINGS[0], 4), "material": ("most_material", HEADINGS[2], 3),
              "themes": ("themes", THEMES_HEADING, 6)}
    slots = {name: summary_slots(data.get(key), top, heading, want, texts, record)
             for name, (key, heading, want) in wanted.items()}
    record["given"] = sum(len(found) for found in slots.values())
    failing = [slot for found in slots.values() for slot in found if not slot["pass"]]
    entries = [repair_entry(slot["text"], slot["items"], slot["heading"], texts) for slot in failing]
    sentences, repaired = repair(entries, gateway, model, usage, batch, texts, replies)
    record["calls"] += repaired["calls"]
    record["repaired"] = repaired["repaired"]
    record["kept_failing"] = repaired["kept_failing"]
    for slot, sentence in zip(failing, sentences):
        slot["text"] = sentence
    for name, found in slots.items():
        sections[name] = [cited(slot["text"], slot["items"]) for slot in found]
    record["written"] = sum(len(sections[name]) for name in slots)
    if not sections["summary"] and not sections["material"]:
        record["fallback"] = True
    if not sections["summary"]:
        sections["summary"] = fallback(top, 4, HEADINGS[0], texts)
    if not sections["material"]:
        sections["material"] = fallback(top, 1, HEADINGS[2], texts)
    if not sections["themes"]:
        sections["themes"] = fallback(top, 3, THEMES_HEADING, texts)
    recommendation = clean(data.get("recommendation"))
    if recommendation:
        recommendation = re.sub(rf"^{RECOMMENDATION}\s*", "", recommendation)
        sections["recommendation"] = f"{RECOMMENDATION} {recommendation}"
        record["recommendation"] = True
    calculation = clean(data.get("calculation"))
    if calculation:
        line = f"{CALCULATION} " + re.sub(rf"^{CALCULATION}\s*", "", calculation)
        if passes(HEADINGS[2], " ".join(sections["material"]) + "\n" + line, top, texts):
            sections["calculation"] = line
            record["calculation"] = "kept"
        else:
            record["calculation"] = "left out: an operand is on no cited sentence"
    return sections, record


# ---------------------------------------------------------------- assembly


def room_sections(room_dir: Path, docs: list[str]) -> list[dict]:
    """The sections ingest gives each document of docs found in the room, read in memory."""
    found = []
    for doc in docs:
        path = Path(room_dir) / doc
        if not path.is_file():
            continue
        try:
            sections, _, _ = read_document(path, doc)
        except ValueError:
            continue
        found += [to_record(section) for section in sections]
    return found


def section_anchors(item: dict, starts: dict[str, list[tuple[int, str]]]) -> list[str]:
    """The anchors of the sections the item's lines run through: the block starting at or
    before its line, then each block starting after it up to its end line. A line before any
    block takes the document's first; a document with no line sections, the item's own anchor."""
    blocks = starts.get(item["doc"])
    if not blocks:
        return [item["anchor"]]
    line = item.get("line") or 0
    end = max(line, item.get("end_line") or line)
    found = [blocks[0][1]]
    for start, anchor in blocks:
        if start <= line:
            found = [anchor]
        elif start <= end:
            found.append(anchor)
        else:
            break
    return found


def numbered_lines(lines: list[str]) -> list[str]:
    return [f"{number}. {line}" for number, line in enumerate(lines, start=1)]


def placed_line(item: dict) -> str:
    """The item's sentence, cited on every sentence; an item with no section to cite says so."""
    if item["cites"]:
        return cited(sentence_of(item), [item])
    return f"{sentence_of(item).rstrip('.')}. Its document {item['doc']} is not in the room, so it carries no citation."


def evidence(items: list[dict]) -> list[str]:
    """Each anchored item's quote under its line anchor, document by document, in document order."""
    lines: list[str] = []
    doc = None
    for item in sorted((item for item in items if anchored(item)), key=lambda item: item["_order"]):
        if item["doc"] != doc:
            if doc is not None:
                lines.append("")
            doc = item["doc"]
            lines += [f"### {doc} | {flat(item.get('what') or 'no description')}", ""]
        lines.append(f'- {item["anchor"]} | "{flat(item.get("quote") or "")}" | {citation(item)}')
    return lines


def requests(placed: dict[str, list[dict]]) -> list[tuple[str, str, list[str]]]:
    """The documents with an incomplete copy item, in document order, each with its what and
    where its incomplete copy items stand: their finding and lesser issue numbers."""
    found: dict[str, tuple[str, list[str], tuple]] = {}
    for section, label in ((FINDINGS, "finding"), (FURTHER, "further finding"), (LESSER, "lesser issue")):
        for number, item in enumerate(placed[section], start=1):
            if is_incomplete(item):
                entry = found.setdefault(item["doc"], (flat(item.get("what") or "no description"), [], item["_order"]))
                entry[1].append(f"{label} {number}")
    return [(doc, what, where) for doc, (what, where, _) in sorted(found.items(), key=lambda row: row[1][2])]


APPENDIX = "appendix.md"


def assemble(placed: dict[str, list[dict]], summary: dict, table: str) -> tuple[str, str, list[tuple[str, str]]]:
    """The report, its appendix, and every placed line with its item's id. Every item is one
    numbered line in one of them: the top of the ranking in the report, the rest of the ranking
    and then the lesser issues in the appendix. The report carries the summary, the breakdown of every item, the themes, the
    findings, the most material issue and the documents to request from the seller, then names
    under Left out what the appendix holds. Each file carries the evidence of its own items."""
    lines = {section: [(item["id"], placed_line(item)) for item in placed[section]] for section in (FINDINGS, FURTHER, LESSER)}
    parts = [f"## {HEADINGS[0]}", ""]
    if summary["recommendation"]:
        parts += [summary["recommendation"], ""]
    if summary["summary"]:
        parts += [" ".join(summary["summary"]), ""]
    parts += [f"## {BREAKDOWN_HEADING}", "", table, ""]
    parts += [f"## {THEMES_HEADING}", ""]
    if summary["themes"]:
        parts += [" ".join(summary["themes"]), ""]
    parts += [f"## {HEADINGS[1]}", ""]
    parts += numbered_lines([line for _, line in lines[FINDINGS]]) + [""]
    parts += [f"## {HEADINGS[2]}", ""]
    if summary["material"]:
        parts += [" ".join(summary["material"]), ""]
    if summary["calculation"]:
        parts += [summary["calculation"], ""]
    asked = requests(placed)
    parts += [f"## {REQUEST_HEADING}", ""]
    if asked:
        parts += [f"- {doc}: {what.rstrip('.')}. A complete and signed copy, with what it relies on "
                  f"({', '.join(where)})." for doc, what, where in asked] + [""]
    else:
        parts += ["No document in the room is marked as an incomplete copy.", ""]
    parts += [f"## {LEFT_OUT_HEADING}", "", f"{len(placed[FURTHER])} further ranked findings and "
              f"{len(placed[LESSER])} lesser issues are listed in {APPENDIX}.", ""]
    parts += [f"## {EVIDENCE_HEADING}", ""] + evidence(placed[FINDINGS])
    extra = [f"## {FURTHER_HEADING}", ""]
    extra += numbered_lines([line for _, line in lines[FURTHER]]) + [""]
    extra += [f"## {HEADINGS[3]}", ""]
    extra += numbered_lines([line for _, line in lines[LESSER]]) + [""]
    extra += [f"## {EVIDENCE_HEADING}", ""] + evidence(placed[FURTHER] + placed[LESSER])
    return ("\n".join(parts).rstrip("\n") + "\n", "\n".join(extra).rstrip("\n") + "\n",
            lines[FINDINGS] + lines[FURTHER] + lines[LESSER])


def prepare(notes: list[dict], room_dir: Path):
    """The room's items with whole quotes and their citation anchors, split by tier, the section
    texts, each document's lines, and the counts of what code repaired."""
    items = room_items(notes)
    records = room_sections(room_dir, [note["doc"] for note in notes])
    starts: dict[str, list[tuple[int, str]]] = {}
    texts: dict[str, str] = {}
    for record in records:
        texts[record["anchor"]] = record["text"]
        match = _LINE_ANCHOR.search(record["anchor"])
        if match:
            starts.setdefault(record["doc"], []).append((int(match.group(1)), record["anchor"]))
    for blocks in starts.values():
        blocks.sort()
    lines_of: dict[str, list[str]] = {}
    for note in notes:
        path = Path(room_dir) / note["doc"]
        if path.is_file():
            lines_of[note["doc"]] = risknotes.read_lines(path)
    fixes = {"quotes_rebuilt": 0, "cited_to_document": 0}
    for item in items:
        lines = lines_of.get(item["doc"])
        if anchored(item) and lines is not None and item.get("line") and 1 <= item["line"] <= len(lines):
            end = min(max(item.get("end_line") or item["line"], item["line"]), len(lines))
            whole = risknotes.quote_of(lines, item["line"], end)
            if whole != item.get("quote"):
                item["quote"] = whole
                fixes["quotes_rebuilt"] += 1
            item["end_line"] = end
        if anchored(item):
            item["cites"] = section_anchors(item, starts)
        elif starts.get(item["doc"]):
            item["cites"] = [starts[item["doc"]][0][1]]
            fixes["cited_to_document"] += 1
        else:
            item["cites"] = []
    return items, split(items), texts, lines_of, fixes


def heading_for(lesser_ids: set[str]):
    """The heading an item's line is checked under: Lesser issues for a lesser item, else Findings."""
    return lambda item: HEADINGS[3] if item["id"] in lesser_ids else HEADINGS[1]


def body_size(groups: dict[str, list[dict]]) -> int:
    """How many of the ranked items the report's findings keep: as many as the room's highs."""
    return len(groups["high"])


def build(notes_dir: Path, room_dir: Path, run_dir: Path, gateway, batch, model: str,
          rank_effort: str, summary_effort: str) -> dict:
    """Ranks, repairs, summarises and assembles the room from a risknotes out_dir, writes
    report.md, appendix.md and room.json under run_dir, and returns the record. Raises LostItems
    after writing them where the counter finds a step that lost or changed an item."""
    notes = load_notes(notes_dir)
    items, groups, texts, lines_of, fixes = prepare(notes, room_dir)
    usage = risknotes.Usage()
    replies = run_dir / "replies"
    steps: dict[str, dict[str, list[str]]] = {}
    pool = [item for item in items if tier(item) in ("high", "medium")]
    ranked, rank_record = rank(pool, gateway, model, rank_effort, usage, batch, replies)
    steps["rank"] = kept_losses(pool, ranked)
    placed = {FINDINGS: ranked[:body_size(groups)], FURTHER: ranked[body_size(groups):], LESSER: groups[LESSER]}
    lesser_ids = {item["id"] for item in groups[LESSER]}
    repair_record, kept_failing = repair_findings(ranked + groups[LESSER], heading_for(lesser_ids), gateway, model,
                                                  usage, batch, texts, replies)
    table = breakdown(groups)
    top, _ = summary_top(ranked + placed[LESSER], len(groups["high"]), gateway, model, table)
    summary, summary_record = summarise(top, gateway, model, summary_effort, usage, batch, texts, replies, table)
    report, extra, lines = assemble(placed, summary, table)
    steps["place"] = placement_losses({item["id"]: item for item in items}, lines)
    cut = quote_losses(items, lines_of)
    if cut:
        steps["quotes"] = {"cut": cut}
    failed_parts = [f"{note['doc']} lines {first} to {last}" for note in notes
                    for first, last in note.get("failed_parts") or []]
    if failed_parts:
        steps["notes"] = {"failed_parts": failed_parts}
    steps = {step: found for step, found in steps.items() if found}
    ranked_ids = {item["id"] for item in ranked}
    losses = {
        "1_medium_not_ranked": sum(1 for item in groups["medium"] if item["id"] not in ranked_ids),
        "2_replaced_by_quote": len(steps.get("place", {}).get("replaced", [])),
        "3_split_at_abbreviation": len(steps.get("place", {}).get("split", [])),
        "4_quote_cut": len(cut),
        "5_incomplete_high_or_medium_not_ranked": sum(1 for item in groups[LESSER]
                                                       if is_incomplete(item) and tier(item) in ("high", "medium")),
        "6_note_parts_failed": len(failed_parts),
        "7_uncited": sum(1 for item in items if not item["cites"]),
        "8_summary_sentences_dropped": summary_record["given"] - summary_record["written"],
    }
    lost = sum(len(ids) for found in steps.values() for ids in found.values())
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "report.md").write_text(report, encoding="utf-8")
    (run_dir / APPENDIX).write_text(extra, encoding="utf-8")
    asked = requests(placed)
    record = {
        "model": model,
        "notes": str(notes_dir),
        "documents": len(notes),
        "items": len(items),
        "note_errors": {note["doc"]: note["error"] for note in notes if note.get("error")},
        "rank": {**rank_record, "effort": rank_effort},
        "repair": {**repair_record, "effort": REPAIR_EFFORT},
        "summary": {**summary_record, "effort": summary_effort},
        "sections": {"findings": len(placed[FINDINGS]), "further": len(placed[FURTHER]), "high": len(groups["high"]),
                     "medium": len(groups["medium"]), "lesser": len(placed[LESSER]), "requests": len(asked)},
        "fixed_by_code": {"rank_left_out": rank_record["left_out"], "rank_repeated": rank_record["repeated"],
                          "rank_unknown": rank_record["unknown"], **fixes,
                          "repaired": repair_record["repaired"], "kept_failing": repair_record["kept_failing"],
                          "summary_recited": summary_record["recited"],
                          "summary_repaired": summary_record["repaired"],
                          "summary_kept_failing": summary_record["kept_failing"],
                          "summary_cited_by_code": summary_record["cited_by_code"],
                          "summary_fallback": summary_record["fallback"]},
        "kept_failing": kept_failing,
        "losses": losses,
        "counter": {"items": len(items), "placed_report": len(placed[FINDINGS]),
                    "placed_appendix": len(placed[FURTHER]) + len(placed[LESSER]), "lost": lost, "steps": steps},
        "requests": [doc for doc, _, _ in asked],
        "report_tokens": estimate_tokens(report),
        "appendix_tokens": estimate_tokens(extra),
        "usage": usage.record(),
        "ranked": [item["id"] for item in ranked],
        "placed": {section: [item["id"] for item in found] for section, found in placed.items()},
    }
    (run_dir / "room.json").write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for step, found in steps.items():
        for kind, ids in found.items():
            raise LostItems(step, ids, LOSS_WORDS[kind])
    return record


# ---------------------------------------------------------------- the estimate


def calls_breakdown(notes_dir: Path, room_dir: Path, gateway, model: str) -> dict[str, dict]:
    """The calls, tokens in and tokens out of the rank, repair and summary steps over existing
    notes, their prompts counted where the route counts. The repair is sized on the findings
    that fail a check now; the summary on the notes' own order, with one repair call more."""
    items, groups, texts, _, _ = prepare(load_notes(notes_dir), room_dir)
    pool = [item for item in items if tier(item) in ("high", "medium")]
    found = {step: {"calls": 0, "tokens_in": 0, "tokens_out": 0} for step in ("rank", "repair", "summary")}
    for part, tokens in rank_parts(list(enumerate(pool, start=1)), gateway, model):
        found["rank"]["calls"] += 1
        found["rank"]["tokens_in"] += tokens
        found["rank"]["tokens_out"] += RANK_OUTPUT_TOKENS + rank_answer_tokens(len(part))
    head = heading_for({item["id"] for item in groups[LESSER]})
    entries = [repair_entry(finding_text(item), [item], head(item), texts) for item in pool + groups[LESSER]
               if item["cites"] and not passes(head(item), cited(finding_text(item), [item]), [item], texts)]
    for part, tokens in cut_parts(list(enumerate(entries, start=1)), REPAIR_SYSTEM, repair_user,
                                  repair_answer_tokens, gateway, model):
        found["repair"]["calls"] += 1
        found["repair"]["tokens_in"] += tokens
        found["repair"]["tokens_out"] += REPAIR_OUTPUT_TOKENS + repair_answer_tokens(part)
    order = groups["high"] + groups["medium"] + groups[LESSER]
    if order:
        _, tokens = summary_top(order, len(groups["high"]), gateway, model, breakdown(groups))
        found["summary"]["calls"] += 2
        found["summary"]["tokens_in"] += tokens + REPAIR_CONTEXT
        found["summary"]["tokens_out"] += SUMMARY_OUTPUT_TOKENS + REPAIR_OUTPUT_TOKENS
    return found


def calls_estimate(notes_dir: Path, room_dir: Path, gateway, model: str) -> tuple[int, int, int]:
    """The tokens in, tokens out and calls of the room's calls over existing notes."""
    found = calls_breakdown(notes_dir, room_dir, gateway, model)
    return (sum(row["tokens_in"] for row in found.values()), sum(row["tokens_out"] for row in found.values()),
            sum(row["calls"] for row in found.values()))


def room_docs(room_dir: Path) -> list[str]:
    """The text documents of a room, the ones risknotes reads, by name."""
    return sorted(path.name for path in Path(room_dir).iterdir()
                  if path.is_file() and path.suffix.lower() in (".txt", ".md"))


# ---------------------------------------------------------------- the command


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m rlm.room")
    parser.add_argument("room")
    parser.add_argument("run_dir")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--notes-effort", default=NOTES_EFFORT)
    parser.add_argument("--rank-effort", default=RANK_EFFORT)
    parser.add_argument("--summary-effort", default=SUMMARY_EFFORT)
    parser.add_argument("--phase", type=int, default=PHASE)
    parser.add_argument("--docs", nargs="+")
    parser.add_argument("--from-notes")
    parser.add_argument("--workers", type=int, default=risknotes.WORKERS)
    parser.add_argument("--yes", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str], gateway: Gateway | None = None, ledger=None) -> int:
    """Runs the room from the command line: the estimate, then with --yes the notes, the room's
    calls and the assembly. Exits 1 where a step lost an item, naming the step and the items."""
    args = parse_args(argv)
    if args.phase not in PHASE_CAPS:
        print(f"no such phase in the caps: {args.phase}")
        return 2
    if not priced(args.model):
        print(f"no such model in the price table: {args.model}")
        return 2
    room_dir = Path(args.room)
    run_dir = Path(args.run_dir)
    if gateway is None:
        gateway = Gateway()
    if args.from_notes:
        notes_dir = Path(args.from_notes)
        docs = [note["doc"] for note in load_notes(notes_dir)]
        notes_in = notes_out = notes_calls = 0
        rest_in, rest_out, rest_calls = calls_estimate(notes_dir, room_dir, gateway, args.model)
    else:
        notes_dir = run_dir / "notes"
        docs = args.docs or room_docs(room_dir)
        missing = [doc for doc in docs if not (room_dir / doc).is_file()]
        if missing:
            print("not in the room: " + ", ".join(missing))
            return 2
        notes_in, notes_out, notes_calls = risknotes.estimate(room_dir, docs, gateway, args.model)
        rank_in = math.ceil(len(docs) * RANK_TOKENS_PER_DOC)
        repair_in = math.ceil(len(docs) * REPAIR_TOKENS_PER_DOC)
        rank_calls = max(1, math.ceil(rank_in / PROMPT_LIMIT))
        repair_calls = max(1, math.ceil(repair_in / PROMPT_LIMIT))
        rest_in = rank_in + repair_in + SUMMARY_BUDGET + REPAIR_CONTEXT
        rest_calls = rank_calls + repair_calls + 2
        rest_out = (rank_calls * RANK_OUTPUT_TOKENS + repair_calls * REPAIR_OUTPUT_TOKENS
                    + SUMMARY_OUTPUT_TOKENS + REPAIR_OUTPUT_TOKENS)
    tokens_in, tokens_out = notes_in + rest_in, notes_out + rest_out
    print(f"estimate: {len(docs)} documents, {notes_calls + rest_calls} calls ({notes_calls} notes, "
          f"{rest_calls} rank, repair and summary), {tokens_in} tokens in, {tokens_out} tokens out, "
          f"${price(args.model, tokens_in, tokens_out):.4f} on {args.model} "
          f"(${api_price(args.model, tokens_in, tokens_out):.4f} at its API price), notes at {args.notes_effort}, "
          f"rank at {args.rank_effort}, repair at {REPAIR_EFFORT}, summary at {args.summary_effort} effort, "
          f"phase {args.phase}")
    if not args.yes:
        print("nothing sent; add --yes to run")
        return 0
    if ledger is None:
        ledger = Ledger(Path(__file__).resolve().parents[2] / "LEDGER.md")
    try:
        if not args.from_notes:
            risknotes.run(room_dir, notes_dir, docs, gateway, ledger, args.phase, args.model,
                          args.notes_effort, args.workers)
            rest_in, rest_out, _ = calls_estimate(notes_dir, room_dir, gateway, args.model)
        with ledger.batch(f"{room_dir.name}-room", args.phase, args.model, rest_in, rest_out) as batch:
            record = build(notes_dir, room_dir, run_dir, gateway, batch, args.model, args.rank_effort,
                           args.summary_effort)
    except CapExceeded as exc:
        print(f"refused: {exc}")
        return 1
    except ReplyCapTooSmall as exc:
        print(f"refused before sending: {exc}")
        return 1
    except LostItems as exc:
        print(f"stopped, items lost: {exc}. The report is written in {run_dir}; room.json names every loss.")
        return 1
    sections = record["sections"]
    print(f"{record['documents']} documents, {record['items']} items: findings {sections['findings']}, "
          f"lesser {sections['lesser']}, documents to request {sections['requests']}; "
          f"rank left out {record['rank']['left_out']}, findings repaired {record['fixed_by_code']['repaired']}, "
          f"kept failing {record['fixed_by_code']['kept_failing']}; nothing lost; "
          f"{record['usage']['calls']} calls, ${record['usage']['dollars']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
