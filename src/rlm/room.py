"""The room: risk notes in, one report out, with code placing every item.

risknotes.py reads each contract once and lists its terms as items, each with a tier, a kind,
one sentence and a quote code copied from the document's lines. This step turns the room's
items into the report the rest of the repository reads (write.HEADINGS, then the evidence).

What must not be lost is placed by code. A model adds judgement on top and never sits between
an item and the report: it names items by number, code writes every citation and every anchor,
and nothing a model returns can delete an item.

1. Rank. One call, room-wide, over the high items only, each given as
   `<n>. [<kind>] <finding> (<amount>)` under its document's one sentence `what`. The model
   returns the order as item numbers. Code puts every high item the reply leaves out or repeats
   after the ranked ones in its original order, and ignores unknown numbers; all three are
   counted. A rank prompt at the price step is ranked in parts under it and the parts' orders
   are interleaved by code.
2. Order by code. Medium items follow the ranked highs, the largest dollar amount first and
   then document order. Low items, and items of a tier the note did not name, go to Lesser
   issues in document order. Incomplete copy items, and items with no line, go to Open items
   in document order whatever their tier.
3. Summary. One call over the top items of the findings order, numbered. It returns the four
   executive summary sentences and the three sentences on the most material issue, each with
   the item numbers it rests on, a recommendation and a calculation. Code writes each sentence
   with its items' citations and reads its numbers with verify's number check against those
   items' quotes and sections; a sentence that fails is replaced by the finding of its first
   item. A call that fails or returns nothing usable leaves code writing both sections from
   the top items' findings.
4. Assembly by code. Every item is one numbered line of Findings ranked by materiality, Lesser
   issues or Open items, cited on every sentence. A citation names the section of the room
   that holds the item's line, the anchor ingest gives the block the line sits in, so the
   verifier resolves it; the item's own line anchor stands in the evidence. The evidence
   lists each cited item's quote under its line anchor, document by document.

`python -m rlm.room <room_dir> <run_dir>` runs risknotes on every text document of the room
(or --docs), then the two calls, then the assembly, and writes run_dir/report.md and
run_dir/room.json. --from-notes reuses a risknotes out_dir and makes only the two calls. One
estimate for every call is printed first, and without --yes nothing is sent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

from rlm import risknotes
from rlm.amounts import AMOUNT, normalise_amount
from rlm.coverage import flat
from rlm.gateway import PHASE_CAPS, CapExceeded, Completion, Gateway, Ledger, NoReply, api_price, estimate_tokens, price, priced
from rlm.ingest import read_document
from rlm.sections import to_record
from rlm.verify import check_certainty, check_numbers, strip_citations
from rlm.write import (BREAKDOWN_HEADING, CALCULATION, EVIDENCE_HEADING, HEADINGS, LEFT_OUT_HEADING, RECOMMENDATION,
                       split_sentences)

DEFAULT_MODEL = risknotes.DEFAULT_MODEL
PHASE = risknotes.PHASE
NOTES_EFFORT = risknotes.DEFAULT_EFFORT
RANK_EFFORT = "medium"
# The summary is the one place judgement is concentrated: one call reads the top of the room
# and says what matters most, so it thinks at high effort.
SUMMARY_EFFORT = "high"

# Haiku 5.5's price step, read here so a test can lower it for this step alone.
PROMPT_LIMIT = risknotes.PROMPT_LIMIT

# The summary is given the top items until its prompt reaches this many tokens, well under the
# price step, and never fewer than SUMMARY_MIN items or all the high items.
SUMMARY_BUDGET = 40_000
SUMMARY_MIN = 40

# The tokens of a rank prompt per document, for the estimate before any note exists. Read off
# the ten notes of runs/mri/risknotes-medium and runs/sealed-170/risknotes-test3: 5.1 high
# items a document at 275 characters each and a `what` of 430 characters, about 460 tokens by
# characters over four, times risknotes.INPUT_FACTOR.
RANK_TOKENS_PER_DOC = 700

# The reply tokens each call is estimated at, thinking included. Not measured: no rank or
# summary call has been made yet. The cap on the reply is risknotes.MAX_TOKENS.
RANK_OUTPUT_TOKENS = 8_000
SUMMARY_OUTPUT_TOKENS = 16_000

FINDINGS, MEDIUM, LESSER, OPEN = "findings", "medium", "lesser", "open"

# The report carries the ranked highs; the appendix carries the mediums under this heading, then
# the lesser issues and the open items.
MEDIUM_HEADING = "Medium issues"

# The model's sentences on what each kind of item means for the deal, read against the
# breakdown table.
THEMES_HEADING = "Themes across the room"
INCOMPLETE = "incomplete copy"

RANK_SYSTEM = """You advise a buyer acquiring the company whose data room this is. Below are the high-tier terms a reader found in the room's contracts, numbered, each under the document it comes from.

Order them by materiality for this buyer: first the term that makes the buyer pay, lose or settle the most because of the acquisition, last the least. Judge by money at stake, by what the deal itself triggers, and by what the buyer must settle before or at closing.

Answer with one JSON object and nothing else, holding every item number once:
{"order": [3, 1, 2]}"""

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


def is_open(item: dict) -> bool:
    """An item for Open items: an incomplete copy of any tier, or an item with no line."""
    return bool(item.get("unanchored")) or not item.get("anchor") or \
        str(item.get("kind") or "").strip().lower() == INCOMPLETE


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
    """The items as highs to rank, mediums, lesser and open, each in document order."""
    found = {"high": [], "medium": [], LESSER: [], OPEN: []}
    for item in items:
        if is_open(item):
            found[OPEN].append(item)
        elif tier(item) in ("high", "medium"):
            found[tier(item)].append(item)
        else:
            found[LESSER].append(item)
    return found


def order_mediums(mediums: list[dict]) -> list[dict]:
    """Mediums by their largest dollar figure, largest first, then document order."""
    return sorted(mediums, key=lambda item: (money(item.get("amount")) is None,
                                             -(money(item.get("amount")) or 0), item["_order"]))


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
    return f"{number}. [{flat(item.get('kind') or 'unnamed')}] {flat(item.get('finding') or '')} ({amount})"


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


def rank_parts(numbered: list[tuple[int, dict]], gateway, model: str) -> list[tuple[list[tuple[int, dict]], int]]:
    """The rank calls as (numbered items, counted prompt tokens), each under PROMPT_LIMIT. The
    whole is counted first; past the limit, the items are cut in turn at the ratio of count to
    estimate, each part counted again, and the cut redone at the worst ratio while any part is
    at the limit. Raises ValueError when one item alone passes it."""
    def estimate(part):
        return estimate_tokens(RANK_SYSTEM) + estimate_tokens(rank_user(part))

    whole = prompt_count(gateway, model, RANK_SYSTEM, rank_user(numbered))
    if whole < PROMPT_LIMIT:
        return [(numbered, whole)]
    ratio = whole / estimate(numbered)
    found: list[tuple[list[tuple[int, dict]], int]] = []
    for _ in range(risknotes.MAX_REPLANS):
        cuts: list[list[tuple[int, dict]]] = [[]]
        for entry in numbered:
            if cuts[-1] and estimate(cuts[-1] + [entry]) * ratio >= PROMPT_LIMIT:
                cuts.append([])
            cuts[-1].append(entry)
        found = [(part, prompt_count(gateway, model, RANK_SYSTEM, rank_user(part))) for part in cuts]
        if all(tokens < PROMPT_LIMIT for _, tokens in found):
            return found
        if any(len(part) == 1 and tokens >= PROMPT_LIMIT for part, tokens in found):
            raise ValueError("one high item's rank prompt passes the price step")
        ratio = max(tokens / estimate(part) for part, tokens in found) * 1.01
    raise ValueError("the rank prompt could not be cut under the price step")


def call(gateway, model: str, effort: str, system: str, user: str, usage, batch,
         replies: Path | None = None) -> str | None:
    """One call with redraw off; its usage is booked. None where no reply came back.

    Each reply is written under replies the moment it returns, keyed by the whole prompt, and a
    prompt already answered there is read back with no call: a run that dies after it has paid
    keeps what it paid for."""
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
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(json.dumps({"model": model, "effort": effort, "text": completion.text},
                                    ensure_ascii=False), encoding="utf-8")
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
    counts = {"left_out": 0, "repeated": 0, "unknown": 0}
    for value in reply:
        number = as_number(value)
        if number is None or number not in known:
            counts["unknown"] += 1
        elif number in order:
            counts["repeated"] += 1
        else:
            order.append(number)
    missing = [number for number in allowed if number not in order]
    counts["left_out"] = len(missing)
    return order + missing, counts


def interleave(orders: list[list[int]]) -> list[int]:
    """The parts' orders merged by taking each part's next item in turn."""
    found = []
    for place in range(max((len(order) for order in orders), default=0)):
        found += [order[place] for order in orders if place < len(order)]
    return found


def rank(highs: list[dict], gateway, model: str, effort: str, usage, batch,
         replies: Path | None = None) -> tuple[list[dict], dict]:
    """The high items in the model's order of materiality, with every left out item after the
    ranked ones by code, and the counts."""
    record = {"items": len(highs), "calls": 0, "parts": 0, "left_out": 0, "repeated": 0, "unknown": 0}
    if not highs:
        return [], record
    numbered = list(enumerate(highs, start=1))
    parts = rank_parts(numbered, gateway, model)
    record["parts"] = len(parts)
    orders = []
    for part, _ in parts:
        text = call(gateway, model, effort, RANK_SYSTEM, rank_user(part), usage, batch, replies)
        record["calls"] += 1
        order, counts = merge_order(reply_order(text), [number for number, _ in part])
        for key, value in counts.items():
            record[key] += value
        orders.append(order)
    return [highs[number - 1] for number in interleave(orders)], record


# ---------------------------------------------------------------- the summary


def kind_of(item: dict) -> str:
    return clean(item.get("kind")).lower() or "unnamed"


def breakdown(groups: dict[str, list[dict]]) -> str:
    """The room's items counted by kind and by the section that holds them, largest kind first,
    with a row for all of them."""
    columns = ("high", "medium", LESSER, OPEN)
    counts: dict[str, list[int]] = {}
    for place, group in enumerate(columns):
        for item in groups[group]:
            counts.setdefault(kind_of(item), [0] * len(columns))[place] += 1
    rows = sorted(counts.items(), key=lambda row: (-sum(row[1]), row[0]))
    totals = [sum(found[place] for _, found in rows) for place in range(len(columns))]
    lines = ["| Kind | Findings | Medium | Lesser | Open | Total |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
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
    """The top items the summary is given and its counted prompt: the first SUMMARY_MIN or all
    the highs, whichever is more, and more while the estimate stays under SUMMARY_BUDGET; cut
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


def evidence_records(items: list[dict], texts: dict[str, str]) -> list[dict]:
    """The records a sentence citing items is read against: each item's section and quote."""
    return [{"anchor": anchor, "text": texts.get(anchor, "") + " " + (item.get("quote") or "")}
            for item in items for anchor in item["cites"]]


def passes(heading: str, line: str, items: list[dict], texts: dict[str, str]) -> bool:
    """Says whether verify's number and certainty checks pass the line against its items: every
    number is in their sections and no word sits on a certainty rung above theirs."""
    report = f"## {heading}\n\n{line}\n"
    records = evidence_records(items, texts)
    return not check_numbers(report, records) and not check_certainty(report, records)


def placed_line(item: dict, heading: str, texts: dict[str, str], quoted: set) -> str:
    """The item's finding, cited. A sentence of it that fails the number or certainty check
    gives way to the item's quote, the document's own words, and the item's id goes in quoted;
    an item with no line in its document has nothing to check against and keeps its finding."""
    line = cited(finding_text(item), [item])
    if not item.get("cites") or passes(heading, line, [item], texts):
        return line
    quoted.add(item["id"])
    kept = [sentence for sentence in split_sentences(line) if passes(heading, sentence, [item], texts)]
    quote = clean(item.get("quote")).strip('"')
    if quote:
        reads = cited(f'The document reads: "{quote}"', [item])
        if passes(heading, reads, [item], texts):
            kept.append(reads)
    if not kept:
        kept.append(cited(f"A {clean(item.get('kind')) or 'unnamed'} term is at this line", [item]))
    return " ".join(kept)


def summary_sentences(entries, top: list[dict], heading: str, want: int, texts: dict[str, str],
                      record: dict, quoted: set) -> list[str]:
    """Up to want sentences of one summary section, each cited by code from its item numbers;
    one that fails the number check, or names no item, is replaced by the finding of the first of
    its items, then of the top items, that passes whole and is not cited in the section yet."""
    found = []
    used: set[str] = set()
    entries = [entry for entry in entries if isinstance(entry, dict) and clean(entry.get("text"))] \
        if isinstance(entries, list) else []
    for place, entry in enumerate(entries[:want]):
        numbers = [as_number(value) for value in entry.get("items") or []] \
            if isinstance(entry.get("items"), list) else []
        items = [top[number - 1] for number in numbers if number is not None and 1 <= number <= len(top)]
        if items:
            line = cited(entry["text"], items)
            if passes(heading, line, items, texts):
                found.append(line)
                used.update(item["id"] for item in items)
                continue
            more = recited(entry["text"], items, top, heading, texts)
            if more:
                found.append(cited(entry["text"], more))
                used.update(item["id"] for item in more)
                record["recited"] += 1
                continue
        record["replaced"] += 1
        given = items or top[min(place, len(top) - 1):]
        stand = standin(given + top, used, heading, texts)
        if stand:
            found.append(cited(finding_text(stand), [stand]))
            used.add(stand["id"])
    return found


def standin(items: list[dict], used: set[str], heading: str, texts: dict[str, str]) -> dict | None:
    """The first item not cited in the section yet whose finding passes both checks whole. A
    clause quote stands in for a finding in the lists; in the summary it says nothing a reader
    can act on, so a sentence with no such item is left out."""
    for item in items:
        if item["id"] not in used and item.get("cites") and \
                passes(heading, cited(finding_text(item), [item]), [item], texts):
            return item
    return None


def failures(heading: str, text: str, items: list[dict], texts: dict[str, str]) -> int:
    report = f"## {heading}\n\n{cited(text, items)}\n"
    records = evidence_records(items, texts)
    return len(check_numbers(report, records)) + len(check_certainty(report, records))


def recited(text: str, items: list[dict], top: list[dict], heading: str, texts: dict[str, str]) -> list[dict] | None:
    """The items a summary sentence rests on with the given items added whose sections carry
    what its own items lack, or None where no given item makes it pass. A model that names the
    wrong item for a figure its document holds keeps its sentence; a figure no item of the
    documents it named holds does not. Only those documents are searched: the same figure in
    another contract is a coincidence, not the source."""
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


def fallback(top: list[dict], want: int, heading: str, texts: dict[str, str], quoted: set) -> list[str]:
    """A section the model gave nothing usable for: the findings of the top items that pass
    whole, or the top items' placed lines where none does, so the section is never empty."""
    used: set[str] = set()
    found = []
    while len(found) < want:
        stand = standin(top, used, heading, texts)
        if not stand:
            break
        found.append(cited(finding_text(stand), [stand]))
        used.add(stand["id"])
    return found or [placed_line(item, heading, texts, quoted) for item in top[:want]]


def summarise(top: list[dict], gateway, model: str, effort: str, usage, batch,
              texts: dict[str, str], quoted: set, replies: Path | None = None,
              table: str = "") -> tuple[dict, dict]:
    """The executive summary and the most material issue as lines, and the counts."""
    record = {"calls": 0, "items_given": len(top), "replaced": 0, "recited": 0, "fallback": False,
              "recommendation": False, "calculation": "none"}
    sections = {"summary": [], "material": [], "themes": [], "recommendation": None, "calculation": None}
    if not top:
        return sections, record
    text = call(gateway, model, effort, SUMMARY_SYSTEM, summary_user(top, table), usage, batch, replies)
    record["calls"] = 1
    data = parse_json(text)
    if not isinstance(data, dict):
        data = {}
    summary = summary_sentences(data.get("executive_summary"), top, HEADINGS[0], 4, texts, record, quoted)
    material = summary_sentences(data.get("most_material"), top, HEADINGS[2], 3, texts, record, quoted)
    if not summary and not material:
        record["fallback"] = True
    sections["summary"] = summary or fallback(top, 4, HEADINGS[0], texts, quoted)
    sections["material"] = material or fallback(top, 1, HEADINGS[2], texts, quoted)
    sections["themes"] = summary_sentences(data.get("themes"), top, THEMES_HEADING, 6, texts, record, quoted) \
        or fallback(top, 3, THEMES_HEADING, texts, quoted)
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


def open_line(item: dict, texts: dict[str, str], quoted: set) -> str:
    if item.get("anchor"):
        return placed_line(item, HEADINGS[4], texts, quoted)
    return (f"{finding_text(item).rstrip('.')}. It has no line in {item['doc']}: the note named one "
            "outside the document, so it carries no citation.")


def evidence(items: list[dict]) -> list[str]:
    """Each cited item's quote under its line anchor, document by document, in document order."""
    lines: list[str] = []
    doc = None
    for item in sorted((item for item in items if item.get("anchor")), key=lambda item: item["_order"]):
        if item["doc"] != doc:
            if doc is not None:
                lines.append("")
            doc = item["doc"]
            lines += [f"### {doc} | {flat(item.get('what') or 'no description')}", ""]
        lines.append(f'- {item["anchor"]} | "{flat(item.get("quote") or "")}" | {citation(item)}')
    return lines


APPENDIX = "appendix.md"


def assemble(groups: dict[str, list[dict]], summary: dict, texts: dict[str, str], quoted: set,
             table: str) -> tuple[str, str]:
    """The report and its appendix, every item one numbered line in one of them. The report
    carries the summary, the breakdown of every item, the themes, the ranked findings and the
    most material issue, then names under Left out what the appendix holds: the medium issues,
    the lesser issues and the open items. Each file carries the evidence of its own items."""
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
    parts += numbered_lines([placed_line(item, HEADINGS[1], texts, quoted) for item in groups[FINDINGS]]) + [""]
    parts += [f"## {HEADINGS[2]}", ""]
    if summary["material"]:
        parts += [" ".join(summary["material"]), ""]
    if summary["calculation"]:
        parts += [summary["calculation"], ""]
    parts += [f"## {LEFT_OUT_HEADING}", "",
              f"{len(groups[MEDIUM])} medium issues, {len(groups[LESSER])} lesser issues and "
              f"{len(groups[OPEN])} open items are listed in {APPENDIX}.", ""]
    parts += [f"## {EVIDENCE_HEADING}", ""] + evidence(groups[FINDINGS])
    extra = [f"## {MEDIUM_HEADING}", ""]
    extra += numbered_lines([placed_line(item, MEDIUM_HEADING, texts, quoted) for item in groups[MEDIUM]]) + [""]
    extra += [f"## {HEADINGS[3]}", ""]
    extra += numbered_lines([placed_line(item, HEADINGS[3], texts, quoted) for item in groups[LESSER]]) + [""]
    extra += [f"## {HEADINGS[4]}", ""]
    extra += numbered_lines([open_line(item, texts, quoted) for item in groups[OPEN]]) + [""]
    extra += [f"## {EVIDENCE_HEADING}", ""] + evidence(groups[MEDIUM] + groups[LESSER] + groups[OPEN])
    return "\n".join(parts).rstrip("\n") + "\n", "\n".join(extra).rstrip("\n") + "\n"


def prepare(notes: list[dict], room_dir: Path) -> tuple[list[dict], dict[str, list[dict]], dict[str, str]]:
    """The room's items with their citation anchors, split for placing, and the section texts."""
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
    for item in items:
        item["cites"] = section_anchors(item, starts) if item.get("anchor") else []
    return items, split(items), texts


def build(notes_dir: Path, room_dir: Path, run_dir: Path, gateway, batch, model: str,
          rank_effort: str, summary_effort: str) -> dict:
    """Ranks, summarises and assembles the room from a risknotes out_dir, writes report.md,
    appendix.md and room.json under run_dir, and returns the record."""
    notes = load_notes(notes_dir)
    items, groups, texts = prepare(notes, room_dir)
    usage = risknotes.Usage()
    ranked, rank_record = rank(groups["high"], gateway, model, rank_effort, usage, batch, run_dir / "replies")
    placed = {FINDINGS: ranked, MEDIUM: order_mediums(groups["medium"]), LESSER: groups[LESSER],
              OPEN: groups[OPEN]}
    pool = placed[FINDINGS] + placed[MEDIUM] + placed[LESSER] + [item for item in placed[OPEN] if item.get("anchor")]
    table = breakdown(groups)
    top, _ = summary_top(pool, len(ranked), gateway, model, table)
    quoted: set = set()
    summary, summary_record = summarise(top, gateway, model, summary_effort, usage, batch, texts, quoted,
                                        run_dir / "replies", table)
    report, extra = assemble(placed, summary, texts, quoted, table)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "report.md").write_text(report, encoding="utf-8")
    (run_dir / APPENDIX).write_text(extra, encoding="utf-8")
    record = {
        "model": model,
        "notes": str(notes_dir),
        "documents": len(notes),
        "items": len(items),
        "note_errors": {note["doc"]: note["error"] for note in notes if note.get("error")},
        "rank": {**rank_record, "effort": rank_effort},
        "summary": {**summary_record, "effort": summary_effort},
        "sections": {"findings": len(placed[FINDINGS]), "ranked_highs": len(ranked),
                     "mediums": len(groups["medium"]), "lesser": len(placed[LESSER]),
                     "open": len(placed[OPEN]),
                     "unanchored": sum(1 for item in placed[OPEN] if not item.get("anchor"))},
        "fixed_by_code": {"rank_left_out": rank_record["left_out"], "rank_repeated": rank_record["repeated"],
                          "rank_unknown": rank_record["unknown"], "summary_replaced": summary_record["replaced"],
                          "summary_recited": summary_record["recited"],
                          "summary_fallback": summary_record["fallback"], "quoted": len(quoted)},
        "report_tokens": estimate_tokens(report),
        "appendix_tokens": estimate_tokens(extra),
        "usage": usage.record(),
        "ranked": [item["id"] for item in ranked],
        "placed": {section: [item["id"] for item in found] for section, found in placed.items()},
    }
    (run_dir / "room.json").write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return record


# ---------------------------------------------------------------- the estimate


def calls_estimate(notes_dir: Path, room_dir: Path, gateway, model: str) -> tuple[int, int, int]:
    """The tokens in, tokens out and calls of the rank and summary calls over existing notes,
    their prompts counted where the route counts. The summary is sized on the notes' own order."""
    _, groups, _ = prepare(load_notes(notes_dir), room_dir)
    highs = groups["high"]
    tokens_in = tokens_out = calls = 0
    if highs:
        for _, tokens in rank_parts(list(enumerate(highs, start=1)), gateway, model):
            tokens_in += tokens
            tokens_out += RANK_OUTPUT_TOKENS
            calls += 1
    pool = highs + order_mediums(groups["medium"]) + groups[LESSER] + \
        [item for item in groups[OPEN] if item.get("anchor")]
    if pool:
        _, tokens = summary_top(pool, len(highs), gateway, model, breakdown(groups))
        tokens_in += tokens
        tokens_out += SUMMARY_OUTPUT_TOKENS
        calls += 1
    return tokens_in, tokens_out, calls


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
    """Runs the room from the command line: the estimate, then with --yes the notes, the two
    calls and the assembly."""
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
        rest_in = math.ceil(len(docs) * RANK_TOKENS_PER_DOC)
        rest_calls = max(1, math.ceil(rest_in / PROMPT_LIMIT))
        rest_out = rest_calls * RANK_OUTPUT_TOKENS + SUMMARY_OUTPUT_TOKENS
        rest_in += SUMMARY_BUDGET
        rest_calls += 1
    tokens_in, tokens_out = notes_in + rest_in, notes_out + rest_out
    print(f"estimate: {len(docs)} documents, {notes_calls + rest_calls} calls ({notes_calls} notes, "
          f"{rest_calls} rank and summary), {tokens_in} tokens in, {tokens_out} tokens out, "
          f"${price(args.model, tokens_in, tokens_out):.4f} on {args.model} "
          f"(${api_price(args.model, tokens_in, tokens_out):.4f} at its API price), notes at {args.notes_effort}, "
          f"rank at {args.rank_effort}, summary at {args.summary_effort} effort, phase {args.phase}")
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
    sections = record["sections"]
    print(f"{record['documents']} documents, {record['items']} items: findings {sections['findings']}, "
          f"lesser {sections['lesser']}, open {sections['open']}; rank left out {record['rank']['left_out']}, "
          f"summary replaced {record['summary']['replaced']}; {record['usage']['calls']} calls, "
          f"${record['usage']['dollars']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
