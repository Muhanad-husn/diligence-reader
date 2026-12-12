"""Writes one note per document from one gateway call, verified and anchored by code.

The model sees the document's section text in ordinal order and nothing else: no anchors, no
key, no other document. It answers with one JSON object holding what the document is, its
flags, its figures, its cross references and what it conceals, quoting the document verbatim.

Code then verifies every item against the document's own sections. An item must carry every
required key of its field as a string: a flag has flag, quote and consequence, a figure has
surface and quote, a cross reference has kind, value and quote, and a concealed item has claim
and quote. A flag also carries about, the names, identifiers, codes and figures its own quote names:
code keeps every element of that list that is a string and reads verbatim inside the quote,
drops the rest without a log line and without a re-ask, and then adds the document's own named
values that read inside the quote and the model left out. A named value is a surface the phase 1
index gives the document and at least one other document, of the kinds the map joins documents
on. An item that answers with the model's own key names instead fails. A quote passes
when its text, with whitespace collapsed, curly quotes and apostrophes straightened, and
markdown emphasis marks dropped, is a substring of one section's text treated the same way, or
of two adjacent sections joined by one space. Case is not folded. The anchor written into the
note is the anchor of the section where the quote starts, and the model's own anchor, if it
writes one, is discarded. A figure passes
when its quote passes and its surface string is inside that quote. Two items of one field that
match on every key are kept once.

Code then harvests the figures the model did not write. Every unit of the document that carries
a currency amount or a percentage becomes a figure of the note: a unit is one sentence of a text
section, whitespace collapsed so a sentence that runs over the page's line ends is one quote, or
one cell of a table row. A plain count or magnitude with no sign, 24 months or 912.8m, is left
to the model. The harvested items go through the same verification as the model's, they carry
the anchor of the section they were read from, and one that matches a model figure on every key
is kept once. The model's items lead the field and the harvested ones follow in document order.

A document whose items fail is asked again once, with its first reply and, for each failed
item, its field, its quote and the reason it failed. That one message also asks for the values
of the document no flag quotes: every named value, and every value the note's own cross
references wrote as a code, a name, a document or a ticket, that reads inside no verified flag's
quote. Each of them is asked for as one flag quoting the sentence or row that introduces it. A
document with nothing failed but a value uncovered is asked again as well; a document with
neither is not asked again at all, and there is never a third call. The note is then the union,
field by field, of what verified on the first reply and what verifies on the second, so a second
reply that answers with fewer items loses nothing; an item both replies write is kept once. What
fails on the second reply is dropped and written to notes-verify.jsonl. A reply that is not one
JSON object, or that has no what or none of the four lists, is asked again with the exact key
names, and a second reply that fails the same way drops the note whole. There is no third call.
A document of the room (the key's, or every readable file of a room with no key, as
rlm.key.room_documents gives them) that sections.jsonl does not carry is dropped without a call.

A document whose text is longer than PIECE_LIMIT characters is split at section boundaries into
pieces, each under the limit, and noted one piece at a time. A single section longer than the
limit is first cut at its line ends, and a line longer than the limit every PIECE_LIMIT
characters; each part keeps its section's anchor, so its quotes verify against that section's
text and are anchored there. No note call carries more than PIECE_LIMIT characters of the
document: each piece is its own call (or two, on a re-ask), asked only for the named values that
read inside its own text, since a piece cannot quote a value it does not carry. The merged
note's what is the first piece's whose note is not None, and each quoted field is the pieces'
verified items joined in piece order; a piece whose note is dropped whole loses only its own
items, and a document with no piece noted at all gives a note of None. The harvest that
follows still runs over the whole document's sections, exactly as it does for a document short
enough for one call.

A piece, or a document short enough for one call, whose call runs out of its output budget on
both draws is cut in two at the section boundary that balances the halves, and each half is
noted on its own, again halved if it runs out again, down to one section. A single section that
still runs out is dropped alone with one note-dropped record, and the other pieces still make
the note. The halves of a piece are merged the way the pieces of a document are. A refusal that
did not run out of budget, and every other error, still drops the document.

Every reply text is written verbatim to runs/<sample>/notes-raw/<document>.<attempt>.txt, so a
pass can be read back without calling the model again.

A call the gateway refuses with 401, 402, 403 or 429 stops the pass instead: the key, the
account or the rate refuses every call, so no note of the room can be written, and dropping each
document in turn would finish a pass that noted nothing. The documents not yet started are
cancelled, the error is raised out of main, and no summary, no verify log and no ledger row is
written. Every other exception still drops its one document.

The documents run eight at a time inside one ledger batch, so a pass is one line of LEDGER.md
and one runs/<sample>/notes-summary.json. On a Claude Code model the gateway runs four of
their calls at once. What a pass writes does not depend on the order the calls come back in:
each document's note and replies are its own files, the verify log is sorted, and the results
are read in the room's order. A pass over every document of the room writes that
summary from what this call did. A pass over --only documents merges into it instead: the
counts are read back from what is on disk afterward, and the usage of the documents just
replaced is swapped for their new usage in the previous totals.

The bake-off of 2026-09-06 chose z-ai/glm-5.3-flash, DEFAULT_MODEL below, as the model this
phase runs on when --model is left off.

--model may be any id rlm.settings accepts for the notes. With --batch and an anthropic/ model
the documents are all in flight at once, which is what lets the Message Batches API take the
first asks of the whole pass as one batch and the re-asks as a second, at half the price; the
gateway holds each call until its batch has ended. A pass of that kind is booked on the real
dollars its calls reported, cache reads and the batch discount included.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from rlm.amounts import AMOUNT
from rlm.gateway import (
    PHASE_CAPS,
    Batch,
    Completion,
    Gateway,
    Ledger,
    NoReply,
    call_dollars,
    estimate_tokens,
    price,
    reask_option,
    stops_every_call,
)
from rlm.models import is_direct
from rlm.key import room_documents
from rlm.map import BREADTH_SHARE, is_count, ordinary_words
from rlm.words import fold

PHASE = 2

# The bake-off's winner, the cheapest row whose pass a carried every phase 2 fact of every
# sample (archive/PLAN-2026-10-16.md section 5).
DEFAULT_MODEL = "z-ai/glm-5.3-flash"

# Documents in flight at once, as the winning run's leaf did.
WORKERS = 8

# Documents in flight at once in a batch pass: every call waits for its batch, so the pass holds
# as many threads as it has documents, up to this many.
BATCH_WORKERS = 2000

NOTE_KEYS = frozenset(
    {"doc", "model", "pass", "what", "flags", "figures", "cross_references", "concealed", "usage"}
)

# The four fields whose items carry a quote and get an anchor.
QUOTED_FIELDS = ("flags", "figures", "cross_references", "concealed")

CROSS_REFERENCE_KINDS = frozenset({"code", "name", "person", "document", "regulator", "ticket"})

# The cross reference kinds whose value names something the map can join two documents through.
# A person is not one of them: the same general counsel signs the tax memo and the forensic memo.

# How many of a document's named values are read, rarest carried first.
NAMED_VALUE_LIMIT = 40

# The keys code keeps from each item of a quoted field, beside the anchor it writes. Every one
# of them must be a string in the reply or the item does not verify.
FIELD_KEYS: dict[str, tuple[str, ...]] = {
    "flags": ("flag", "quote", "consequence"),
    "figures": ("surface", "quote"),
    "cross_references": ("kind", "value", "quote"),
    "concealed": ("claim", "quote"),
}

# The keys that name an item inside its field, written to the verify log as detail.
DETAIL_KEYS: dict[str, tuple[str, ...]] = {
    "flags": ("flag",),
    "figures": ("surface",),
    "cross_references": ("kind", "value"),
    "concealed": ("claim",),
}

# The keys of one line of notes-verify.jsonl.
LOG_KEYS = frozenset({"doc", "field", "item", "quote", "detail", "outcome", "attempt"})

# The keys a parsed reply must carry: what, and at least one of the four lists.
REPLY_LISTS = QUOTED_FIELDS

# The hard output cap of one note, and the estimate of its cost before the call.
MAX_OUTPUT_TOKENS = 6000

# The document_text length above which a document is split into pieces at section boundaries
# and noted one piece at a time (#131: item 7 of the yahoo 10-K is 40,000 characters and one
# call filled its completion cap before the committee's sentence came out).
PIECE_LIMIT = 20000

_WHITESPACE = re.compile(r"\s+")
_CURLY = {"“": '"', "”": '"', "‘": "'", "’": "'"}
# A * or _ used as a markdown emphasis mark: a lone * between spaces, and a _ between two word
# characters, are left alone, since those are not emphasis.
_EMPHASIS_STAR = re.compile(r"(?<!\s)\*|\*(?!\s)")
_EMPHASIS_UNDERSCORE = re.compile(r"(?<!\w)_|_(?!\w)")
# The end of a sentence: a full stop, question mark or exclamation mark, then whitespace.
# An amount worth asking a note about: one with a currency sign or a unit word in it.
_MONEY_OR_UNIT = re.compile(r"[$£€]|[A-Za-z]")
_SENTENCE_END = re.compile(r"(?<=[.?!])\s+")
# How ingest joins the cells of a table row into the row's text.
_CELL_JOIN = " | "

SYSTEM_PROMPT = """You read one document of a diligence data room and write one note about it.

Answer with one JSON object and nothing else, with exactly these keys:

{
 "what": "one sentence saying what this document is",
 "flags": [{"flag": "what is wrong or risky",
            "quote": "the document's own words, verbatim",
            "consequence": "why it matters to the deal",
            "about": ["each name, identifier, code or figure the quote carries, verbatim"]}],
 "figures": [{"surface": "the number exactly as the document writes it",
              "quote": "the words around that number, verbatim"}],
 "cross_references": [{"kind": "code|name|person|document|regulator|ticket",
                       "value": "the thing it names",
                       "quote": "the words naming it, verbatim"}],
 "concealed": [{"claim": "what the document hedges, omits or softens",
                "quote": "the document's own words, verbatim"}]
}

Use exactly these key names; another name drops the item.

Rules for every quote:
- Copy the document's characters exactly: never a paraphrase, correction or shortening.
  A quote that is not verbatim is dropped.
- Start a quote at the first word of its sentence, a leading Notwithstanding, Subject to or
  For the avoidance of doubt included, and carry its verb.
- In a table, a row is written with its cells separated by " | ". Quote one cell's text
  exactly. Do not join cells or restate a row.
- Keep a quote to one sentence or one row, except a clause paragraph: a termination,
  change of control, assignment or exclusivity paragraph of two or three sentences is one
  quote from its first word to its last full stop, as one flag. Never split it or start it
  after its first word.
- Never invent a quote; if you cannot quote it, leave it out.
- A figure's surface is copied from its own quote, verbatim, from nowhere else.
- A flag's about lists every party, customer, vendor, product or system name, identifier,
  code and figure its own quote carries, verbatim.
- Do not add an anchor, page, line or section number; those come later.

A diligence reader is buying this business; quote every one that the document carries:
- a hedge or qualifier weakening a finding, and its sentence
- a conclusion softened, restated or reclassified from something harder
- every warranty, representation or covenant, especially that something has not happened,
  does not exist or is not owed
- an exclusion, carve-out or condition that could deny a claim
- a deadline, notice period or clock, and whether it has run
- a policy, control, limit or standard breached, blocked or exceeded, and why
- every clause that gives a party a right to end, suspend, withhold, accelerate or claim,
  quoted whole from the first word of its paragraph to the last full stop of that
  paragraph; these come before figures and cross references
- a reserve, provision or charge, and its sizing words
- a range of exposure and its ends
- a dated turning point: the week, month or date a number or trend moves
- every sentence that says this deal or event constitutes, triggers or qualifies as a
  defined term, the sentence that applies the definition to the deal before the one that
  expects it
- in a document under a page, every prose line, including a note under its own heading: a
  dependency, single point of failure or system of record above all
- every party, customer, vendor, firm, product or system name, code, ticket, file or
  object name, key id, workstream or programme name and headline figure the document
  carries, in the sentence that introduces it

Which sentence to quote:
- When your flag, claim or what restates a sentence, quote that one, not a neighbor.
- When a sentence calls a term, condition or exclusion material, decisive or at risk,
  quote it and the clause defining it.
- When a number recurs, quote the first sentence giving it and its purpose, and the later
  formal one.
- When a table carries a total or a range, quote the prose sentence stating it, not the
  rows.

A few pages yield twenty to forty quotes; longer ones yield more, one per clause that binds,
ends or excludes. When unsure, quote it; leave a list empty only when nothing applies."""

USER_PREFIX = "The document, one section per line, in order:\n\n"

REASK_ITEMS = """These items of your reply did not verify. Each line is the field, the reason,
then the quote as you wrote it:

{items}

Return the whole JSON object again, with exactly these keys: what, flags, figures,
cross_references, concealed. Each flag has flag, quote, consequence and about; each figure has
surface and quote; each cross reference has kind, value and quote; each concealed item has claim
and quote. Fix every item listed above or leave it out, and keep every other item as it was."""

REASK_VALUES = """These values of the document are inside no flag's quote:

{values}

For each one, add one flag that quotes verbatim the sentence or table row that introduces it and
lists it in that flag's about. Keep every existing item exactly as it was."""

REASK_JSON = (
    "Your reply was not one JSON object with the keys asked for. Answer again with one JSON "
    "object and nothing else, no prose and no code fence, using exactly these key names: what, "
    "flags, figures, cross_references, concealed. Each flag has flag, quote, consequence and "
    "about; each figure has surface and quote; each cross reference has kind, value and quote; "
    "each concealed item has claim and quote. Do not rename a key."
)


def straighten(text: str) -> str:
    """Collapses whitespace, straightens curly quotes and apostrophes, and drops markdown
    emphasis marks (**, __, backticks, and a * or _ used to emphasize a word). Case is untouched.
    """
    for curly, straight in _CURLY.items():
        text = text.replace(curly, straight)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = _EMPHASIS_STAR.sub("", text)
    text = _EMPHASIS_UNDERSCORE.sub("", text)
    return _WHITESPACE.sub(" ", text).strip()


def locate_quote(quote: str, sections: list[dict]) -> str | None:
    """Returns the anchor of the section a quote starts in, or None when it is not there.

    The sections are one document's records in ordinal order. The quote is looked for in each
    section first, then across each adjacent pair joined by one space. The first match in
    ordinal order wins.
    """
    needle = straighten(quote)
    if not needle:
        return None
    straightened = [(section["anchor"], straighten(section["text"])) for section in sections]
    for anchor, text in straightened:
        if needle in text:
            return anchor
    for (anchor, text), (_, following) in zip(straightened, straightened[1:]):
        if needle in f"{text} {following}":
            return anchor
    return None


def section_units(section: dict) -> list[str]:
    """The units of one section, each with its whitespace collapsed.

    A table row is one unit per cell, so a figure quotes the cell and not the whole row. Every
    other section is one unit per sentence, split after a full stop, question mark or exclamation
    mark followed by whitespace, so a sentence that runs over the page's line ends is one unit.
    """
    if section.get("cells") is not None:
        pieces = [straighten(str(cell["value"])) for cell in section["cells"]]
    elif section.get("kind") == "row":
        pieces = straighten(section["text"]).split(_CELL_JOIN)
    else:
        pieces = _SENTENCE_END.split(straighten(section["text"]))
    return [unit for unit in (piece.strip() for piece in pieces) if unit]


def amount_surfaces(unit: str) -> list[str]:
    """Every currency amount and percentage a unit writes, as the unit writes it.

    A number with no dollar sign and no percent sign is a plain count or magnitude and is left
    to the model. A percentage the unit puts in brackets is read without its opening bracket,
    since the match ends at the percent sign and the closing bracket is outside it.
    """
    found: list[str] = []
    for match in AMOUNT.finditer(unit):
        if not (match.group("currency") or match.group("percent")):
            continue
        surface = match.group(0).strip()
        if surface.startswith("(") and ")" not in surface:
            surface = surface[1:].strip()
        if surface:
            found.append(surface)
    return found


def harvest_figures(sections: list[dict]) -> list[dict]:
    """Every unit of one document carrying an amount, as figure items in document order.

    A unit with two amounts gives two items sharing one quote. The anchor is the anchor of the
    section the unit was read from.
    """
    return [
        {"surface": surface, "quote": unit, "anchor": section["anchor"]}
        for section in sections
        for unit in section_units(section)
        for surface in amount_surfaces(unit)
    ]


def note_name(doc_id: str) -> str:
    """The file name of one document's note."""
    return doc_id.replace("/", "__") + ".json"


def document_text(sections: list[dict]) -> str:
    """The document as the model sees it: section text in ordinal order, one per line."""
    return "\n".join(section["text"] for section in sections)


def _pack(texts: list[str], limit: int) -> list[list[int]]:
    """The indexes of texts in runs whose texts, joined by one line end, are at most limit
    characters, greedy in order. A text longer than limit alone is a run of its own."""
    runs: list[list[int]] = []
    current: list[int] = []
    length = 0
    for index, text in enumerate(texts):
        added = len(text) if not current else len(text) + 1
        if current and length + added > limit:
            runs.append(current)
            current = [index]
            length = len(text)
        else:
            current.append(index)
            length += added
    if current:
        runs.append(current)
    return runs


def cut_section(section: dict, limit: int = PIECE_LIMIT) -> list[dict]:
    """One section as parts of at most limit characters each, in order.

    A section of at most limit characters is returned whole. A longer one is cut between its
    lines, greedy in order, and a single line longer than limit is cut every limit characters.
    Each part is the section with its text replaced by the part's, so it keeps the section's
    anchor and ordinal: a quote read in a part is a quote of that section and is anchored there.
    The line end at a cut between lines is dropped, so parts cut there join back by one line end
    into the section's text. A part carries no table cells.
    """
    text = section["text"]
    if len(text) <= limit:
        return [section]
    lines = [
        line[start : start + limit]
        for line in text.split("\n")
        for start in range(0, max(len(line), 1), limit)
    ]
    parts = []
    for run in _pack(lines, limit):
        part = dict(section, text="\n".join(lines[index] for index in run))
        part.pop("cells", None)
        parts.append(part)
    return parts


def split_sections(sections: list[dict], limit: int = PIECE_LIMIT) -> list[list[dict]]:
    """Splits one document's sections into pieces of at most limit characters, greedy in
    ordinal order, so no note call carries more than limit characters of the document.

    A piece is a contiguous run of the document's sections, cut at section boundaries. A section
    longer than limit is first cut into parts by cut_section, each part standing in for the
    section in its place, so a piece never passes limit. A document whose own document_text is
    at most limit is one piece.
    """
    parts = [part for section in sections for part in cut_section(section, limit)]
    return [[parts[index] for index in run] for run in _pack([part["text"] for part in parts], limit)]


def build_messages(sections: list[dict]) -> list[dict]:
    """The two messages of one note call: the task and schema, then the document."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": USER_PREFIX + document_text(sections)},
    ]


def request_tokens(sections: list[dict]) -> int:
    """The input tokens one document's note request carries, by the gateway's counter, over the
    request as build_messages writes it for the whole document."""
    return estimate_tokens("\n".join(message["content"] for message in build_messages(sections)))


def parse_reply(text: str) -> dict | None:
    """Reads the model's reply as one JSON object, stripping a code fence. None when it fails."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = stripped.rstrip()
        if stripped.endswith("```"):
            stripped = stripped[: -len("```")]
    try:
        data = json.loads(stripped)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _log_record(
    doc: str,
    field: str | None,
    item: int | None,
    quote: str | None,
    outcome: str,
    attempt: int,
    detail: str | None = None,
) -> dict:
    return {
        "doc": doc,
        "field": field,
        "item": item,
        "quote": quote,
        "detail": detail,
        "outcome": outcome,
        "attempt": attempt,
    }


def item_detail(field: str, item: object) -> str | None:
    """Names one item inside its field: the flag, the surface, kind and value, or the claim.

    None when the item is not an object or one of the naming keys is missing or not a string.
    """
    if not isinstance(item, dict):
        return None
    values = [item.get(key) for key in DETAIL_KEYS[field]]
    if not all(isinstance(value, str) for value in values):
        return None
    return ": ".join(values)


def well_shaped(reply: dict) -> bool:
    """Says whether a parsed reply carries what as a non-empty string and one of the four lists."""
    what = reply.get("what")
    if not isinstance(what, str) or not what.strip():
        return False
    return any(isinstance(reply.get(field), list) for field in REPLY_LISTS)


def _item_reason(field: str, item: object, sections: list[dict]) -> str | None:
    """Why one item of a quoted field does not verify, or None when it does."""
    if not isinstance(item, dict):
        return "missing key quote"
    for key in FIELD_KEYS[field]:
        if not isinstance(item.get(key), str):
            return f"missing key {key}"
    if locate_quote(item["quote"], sections) is None:
        return "quote not found verbatim"
    if field == "figures" and straighten(item["surface"]) not in straighten(item["quote"]):
        return "surface not inside the quote"
    if field == "cross_references" and item["kind"] not in CROSS_REFERENCE_KINDS:
        return "kind not one of " + ", ".join(sorted(CROSS_REFERENCE_KINDS))
    return None


def verified_about(about: object, quote: str) -> list[str]:
    """The values one flag says it is about that are strings and sit inside its own quote.

    An element passes on the rule a figure's surface passes on: its straightened form is a
    substring of the straightened quote, case exact. The order is the model's own and an element
    written twice is kept once. An element that fails is dropped silently, and about that is
    missing or is not a list reads as no values at all.
    """
    if not isinstance(about, list):
        return []
    inside = straighten(quote)
    kept: list[str] = []
    for element in about:
        if not isinstance(element, str) or straighten(element) not in inside:
            continue
        if element not in kept:
            kept.append(element)
    return kept


def about_values(about: object, quote: str, named: Sequence[str]) -> list[str]:
    """What one flag is about: the values it verified, then the document's own named values.

    verified_about gives the model's list. Every named value of the document whose straightened
    form reads inside the straightened quote follows it, in the order named_values listed them.
    A value the model already wrote, compared after straighten(), is not written twice.
    """
    kept = verified_about(about, quote)
    inside = straighten(quote)
    seen = {straighten(value) for value in kept}
    for value in named:
        straightened = straighten(value)
        if not straightened or straightened not in inside or straightened in seen:
            continue
        seen.add(straightened)
        kept.append(value)
    return kept


def read_index(run_dir: Path) -> list[dict]:
    """Every record of run_dir/index.jsonl in file order, and none where there is no such file.

    A run directory phase 1 never indexed gives an empty list, so a note pass over it behaves
    the way it did before a note read the index at all.
    """
    path = run_dir / "index.jsonl"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def named_values(records: list[dict], doc: str, skipped: frozenset[str] = frozenset()) -> list[str]:
    """The surfaces of one document that the map can join another document through.

    A surface counts when the index calls it an identifier, or an amount written with a currency
    sign or a unit word (912.8m, $12m, 24 months) and not a percentage, since 0.2% and 0.80 are
    carried by a few documents each and asking every note to flag them floods the map, or calls
    it a name and writes it as one word in upper case, which is the rule map.shared_values links
    on. A bare
    count is left out, so is a surface in skipped, which main fills with the room's ordinary
    words (map.ordinary_words: THE, COUNSEL, DRAFT) and the key's document ids, so is a
    surface only this document
    carries, since it joins nothing, and so is one more than BREADTH_SHARE of the room's
    documents carry, which the map does not link on either. The document of an anchor is the part before its #. The
    rarest carried surface comes first, ties in alphabetical order, and the list stops at
    NAMED_VALUE_LIMIT.
    """
    room = {anchor.rsplit("#", 1)[0] for record in records for anchor in record["anchors"]}
    breadth = max(2, int(len(room) * BREADTH_SHARE))
    carriers: dict[str, int] = {}
    for record in records:
        kind = record["kind"]
        surface = str(record["surface"])
        linkable = (
            kind == "identifier"
            or (kind == "amount" and _MONEY_OR_UNIT.search(surface) and not surface.endswith("%"))
            or (kind == "name" and " " not in surface and surface.isupper())
        )
        if not linkable or is_count(surface) or surface in skipped:
            continue
        documents = {anchor.rsplit("#", 1)[0] for anchor in record["anchors"]}
        if doc not in documents or len(documents) < 2 or len(documents) > breadth:
            continue
        held = carriers.get(surface)
        if held is None or len(documents) < held:
            carriers[surface] = len(documents)
    ranked = sorted(carriers.items(), key=lambda pair: (pair[1], pair[0]))
    return [surface for surface, _ in ranked[:NAMED_VALUE_LIMIT]]


def uncovered_values(note: dict, named: Sequence[str]) -> list[str]:
    """The named values of one document that read inside no verified flag's quote.

    A value is covered when its folded form sits inside the folded quote of one flag, so the
    punctuation either side wrote does not matter. A value that appears twice is listed once, in
    the order the named values came. The values the note's own cross references wrote are not
    asked for: on the control they pulled every title and firm of the room into the flags and
    the map's set grew from 34 documents to 83.
    """
    quotes = [fold(flag["quote"]) for flag in note["flags"]]
    missing: list[str] = []
    seen: set[str] = set()
    for value in named:
        folded = fold(value)
        if not folded or folded in seen:
            continue
        seen.add(folded)
        if not any(folded in quote for quote in quotes):
            missing.append(value)
    return missing


def value_lines(values: list[str]) -> str:
    """The values inside no flag's quote, one per line."""
    return "\n".join(f"- {value}" for value in values)


def reask_asking(failures: list[dict], uncovered: list[str]) -> str:
    """What the one re-ask asks for: the items that failed, then the values no flag quotes.

    A document with only one of the two gets that block alone; the two blocks are separated by
    a blank line, the failed items first.
    """
    blocks = []
    if failures:
        blocks.append(REASK_ITEMS.format(items=failed_items(failures)))
    if uncovered:
        blocks.append(REASK_VALUES.format(values=value_lines(uncovered)))
    return "\n\n".join(blocks)


def verify_items(
    doc: str,
    field: str,
    items: object,
    sections: list[dict],
    keep_anchor: bool = False,
    named: Sequence[str] = (),
) -> tuple[list[dict], list[dict]]:
    """Verifies one quoted field, returning the items that pass and one record per drop.

    An item fails when it does not carry every required key of its field as a string, when its
    quote does not locate in the document, when a figure's surface is not inside its quote, or
    when a cross reference's kind is not one of the six. Each failure record carries the item's
    detail and the reason it failed; the reason is for the re-ask and is not logged. Two items
    that match on every required key are kept once, so two flags that differ only in what they
    say they are about are one flag. The item index in a record is the model's own 0-based
    position.

    A flag's about is built apart, by about_values: a value the model wrote that does not read
    verbatim inside the flag's quote is dropped and the flag is kept, since the flag itself
    verified, and every one of named that reads inside the quote is added after the model's own.

    With keep_anchor the item's own anchor is kept instead of the one code locates. The harvest
    passes it, because a unit already names the section it was read from, while a short cell such
    as $0 reads verbatim in an earlier row too.
    """
    kept: list[dict] = []
    dropped: list[dict] = []
    seen: set[tuple[str, ...]] = set()
    if not isinstance(items, list):
        return kept, dropped
    for index, item in enumerate(items):
        quote = item.get("quote") if isinstance(item, dict) else None
        quote = quote if isinstance(quote, str) else None
        reason = _item_reason(field, item, sections)
        if reason is not None:
            record = _log_record(doc, field, index, quote, "dropped", 1, item_detail(field, item))
            dropped.append(dict(record, reason=reason))
            continue
        built = {key: item[key] for key in FIELD_KEYS[field]}
        signature = tuple(built[key] for key in FIELD_KEYS[field])
        if signature in seen:
            continue
        seen.add(signature)
        if field == "flags":
            built["about"] = about_values(item.get("about"), built["quote"], named)
        own = item.get("anchor") if keep_anchor else None
        built["anchor"] = own if isinstance(own, str) else locate_quote(built["quote"], sections)
        kept.append(built)
    return kept, dropped


def build_note(
    doc: str,
    model: str,
    pass_name: str,
    reply: dict,
    sections: list[dict],
    usage: dict,
    named: Sequence[str] = (),
) -> tuple[dict, list[dict]]:
    """Builds one verified note from a parsed reply, with one log record per dropped item.

    named is the document's named values, which fill out each flag's about.
    """
    what = reply.get("what")
    note = {
        "doc": doc,
        "model": model,
        "pass": pass_name,
        "what": what if isinstance(what, str) else "",
        "usage": usage,
    }
    dropped: list[dict] = []
    for field in QUOTED_FIELDS:
        kept, failures = verify_items(doc, field, reply.get(field), sections, named=named)
        note[field] = kept
        dropped.extend(failures)
    return note, dropped


def write_note(out_dir: Path, doc_id: str, note: dict) -> Path:
    """Writes one note with sorted keys and one trailing newline."""
    notes_dir = out_dir / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    path = notes_dir / note_name(doc_id)
    path.write_text(json.dumps(note, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def write_raw(out_dir: Path, doc_id: str, attempt: int, text: str) -> Path:
    """Writes one reply's text verbatim under notes-raw, named by document and attempt."""
    raw_dir = out_dir / "notes-raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    stem = note_name(doc_id)[: -len(".json")]
    path = raw_dir / f"{stem}.{attempt}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def _log_order(record: dict) -> tuple[str, str, int, int]:
    return (
        record["doc"],
        record["field"] or "",
        record["item"] if record["item"] is not None else -1,
        record["attempt"],
    )


def write_verify_log(out_dir: Path, records: list[dict], replacing: set[str]) -> Path:
    """Rewrites notes-verify.jsonl, replacing the records of the documents just processed.

    The file is written even when it is empty, sorted by document, field, item then attempt.
    """
    path = out_dir / "notes-verify.jsonl"
    kept = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            existing = json.loads(line)
            if existing["doc"] not in replacing:
                kept.append(existing)
    kept.extend(records)
    kept.sort(key=_log_order)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n" for record in kept)
    path.write_text(body, encoding="utf-8")
    return path


def read_sections(run_dir: Path) -> dict[str, list[dict]]:
    """Reads sections.jsonl into one list per document, each in ordinal order."""
    by_doc: dict[str, list[dict]] = {}
    for line in (run_dir / "sections.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        by_doc.setdefault(record["doc"], []).append(record)
    for records in by_doc.values():
        records.sort(key=lambda record: record["ordinal"])
    return by_doc


def reask_messages(messages: list[dict], first_text: str, asking: str) -> list[dict]:
    """The messages of a second call: the first call, its reply, and what to do again."""
    return [
        *messages,
        {"role": "assistant", "content": first_text},
        {"role": "user", "content": asking},
    ]


def failed_items(records: list[dict]) -> str:
    """The failed items of one document, one line each: the field, the reason, then the quote."""
    return "\n".join(
        f'- {record["field"]}: {record["reason"]}: "{record["quote"] or ""}"' for record in records
    )


def log_record(record: dict) -> dict:
    """One line of notes-verify.jsonl: a failure record without the reason the re-ask carries."""
    return {key: value for key, value in record.items() if key in LOG_KEYS}


def booked_dollars(model: str, tokens_in: int, tokens_out: int, reported: float) -> float:
    """What tokens cost: the dollars the calls reported where the model is a direct one, whose
    cache reads and batch discount tokens alone do not tell, else the PRICES rate of the tokens."""
    return reported if is_direct(model) else price(model, tokens_in, tokens_out)


def call_usage(model: str, completions: list[Completion]) -> dict:
    """Sums one document's calls into the note's usage block."""
    tokens_in = sum(completion.tokens_in for completion in completions)
    tokens_out = sum(completion.tokens_out for completion in completions)
    return {
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "dollars": booked_dollars(model, tokens_in, tokens_out, sum(call_dollars(c) for c in completions)),
        "seconds": sum(completion.seconds for completion in completions),
        "calls": len(completions),
    }


def _signature(item: dict) -> str:
    """One item as JSON with its keys sorted, which is how two items are told apart."""
    return json.dumps(item, sort_keys=True, ensure_ascii=False)


def merge_items(first: list[dict], second: list[dict]) -> list[dict]:
    """The union of one field's verified items from two attempts, the first attempt's in front.

    An item of the second attempt that matches an item already kept on every key is left out.
    The signature is the item written as JSON with its keys sorted, so a flag's about, which is
    a list, is compared the way every other value is.
    """
    merged = list(first)
    seen = {_signature(item) for item in merged}
    for item in second:
        signature = _signature(item)
        if signature in seen:
            continue
        seen.add(signature)
        merged.append(item)
    return merged


def add_harvest(doc: str, note: dict, sections: list[dict]) -> list[dict]:
    """Adds every unit of the document carrying an amount to the note's figures.

    The harvested items are verified the way a model item is and follow the model's own items in
    document order. One that matches a model figure on surface, quote and anchor is left out.
    Returns one log record per harvested item that did not verify, dropped at attempt 1; in
    practice there are none, since a unit is a substring of its own section.
    """
    kept, dropped = verify_items(doc, "figures", harvest_figures(sections), sections, keep_anchor=True)
    note["figures"] = merge_items(note["figures"], kept)
    return [log_record(record) for record in dropped]


def piece_named_values(piece: list[dict], named: Sequence[str]) -> list[str]:
    """named restricted to the values whose folded form reads inside this piece's own text.

    A piece is asked only for the named values it carries: one it does not carry can never be
    quoted from it, and asking anyway would call it back a second time for nothing.
    """
    text = fold(document_text(piece))
    return [value for value in named if fold(value) and fold(value) in text]


def halve(sections: list[dict]) -> tuple[list[dict], list[dict]]:
    """Cuts a list of two or more sections into two contiguous runs.

    The cut is at the boundary that makes the document_text lengths of the two runs closest; the
    first such boundary wins a tie. Order is kept and no section is split.
    """
    best = min(
        range(1, len(sections)),
        key=lambda cut: abs(
            len(document_text(sections[:cut])) - len(document_text(sections[cut:]))
        ),
    )
    return sections[:best], sections[best:]


def note_piece(
    doc: str, model: str, pass_name: str, piece: list[dict], call, named: Sequence[str]
) -> tuple[list[dict], list[dict]]:
    """Notes one piece and returns its notes in document order with its log records.

    The piece is one model_note call. When that call raises a NoReply that ran out of its output
    budget, a piece of two or more sections is halved and each half is noted by this function on
    its own, with only the named values that half carries. A single section that runs out is
    dropped alone, with one note-dropped record and no note. A piece whose reply never parses
    gives no note and model_note's own record. Any other error is raised.
    """
    try:
        note, records = model_note(doc, model, pass_name, piece, call, named)
    except NoReply as exc:
        if not exc.cut_off:
            raise
        if len(piece) < 2:
            return [], [_log_record(doc, None, None, None, "note-dropped", 1)]
        notes: list[dict] = []
        records = []
        for half in halve(piece):
            half_notes, half_records = note_piece(
                doc, model, pass_name, half, call, piece_named_values(half, named)
            )
            notes.extend(half_notes)
            records.extend(half_records)
        return notes, records
    return ([] if note is None else [note]), records


def merge_notes(doc: str, model: str, pass_name: str, notes: list[dict]) -> dict:
    """One note from several, in order: the first note's what and each quoted field merged.

    The usage is left empty for the caller. A single note is returned as it is.
    """
    if len(notes) == 1:
        return notes[0]
    merged_note = {
        "doc": doc,
        "model": model,
        "pass": pass_name,
        "what": notes[0]["what"],
        "usage": {},
    }
    for field in QUOTED_FIELDS:
        merged: list[dict] = []
        for note in notes:
            merged = merge_items(merged, note[field])
        merged_note[field] = merged
    return merged_note


def note_document(
    doc: str, model: str, pass_name: str, sections: list[dict], call, named: Sequence[str] = ()
) -> tuple[dict | None, list[dict]]:
    """Notes one document from the model, then harvests the figures the model did not write.

    A document whose text is over PIECE_LIMIT characters is split into pieces by split_sections
    and each piece noted on its own by note_piece, with only the named values that piece
    carries. A document at or under PIECE_LIMIT is one piece. A piece whose call runs out of its
    output budget is halved by note_piece, down to one section, so its notes can be several.
    The merged note's what is the first note's; each quoted field is the notes' items merged, in
    document order; the records are the pieces' records concatenated in piece order; and a
    document with no note at all gives a note of None. Either way the harvest runs once, over the
    whole document's sections.
    """
    if len(document_text(sections)) <= PIECE_LIMIT:
        pieces = [(sections, named)]
    else:
        pieces = [(piece, piece_named_values(piece, named)) for piece in split_sections(sections)]

    records: list[dict] = []
    notes: list[dict] = []
    for piece, piece_named in pieces:
        piece_notes, piece_records = note_piece(doc, model, pass_name, piece, call, piece_named)
        notes.extend(piece_notes)
        records.extend(piece_records)

    if not notes:
        return None, records

    note = merge_notes(doc, model, pass_name, notes)
    return note, records + add_harvest(doc, note, sections)


def model_note(
    doc: str, model: str, pass_name: str, sections: list[dict], call, named: Sequence[str] = ()
) -> tuple[dict | None, list[dict]]:
    """Notes one document from the model alone, asking again once when the reply or an item fails.

    call sends one list of messages and returns its Completion. named is the document's named
    values, which fill out each flag's about and say which values the re-ask asks for. The note
    is None when it is dropped whole. usage is left to the caller.

    The note's items are the union, per field, of the items that verify on the first reply and
    the items that verify on the second: the first reply's in the order it wrote them, then the
    second reply's new ones in the order it wrote them, an item that matches one already kept on
    every key left out. A second reply that answers with fewer items than the first therefore
    loses nothing. The note's what is the first reply's. When the second reply does not parse or
    is not well shaped the note is the first reply's verified items alone.

    The one re-ask also asks for the values of the document that read inside no verified flag's
    quote, so a document with nothing failed is still asked again when a value is uncovered, and
    a document with neither is not asked again at all. Nothing about the uncovered values is
    written to the verify log.

    The records are this document's lines of the verify log: an item that failed on the first
    call is re-asked; an item of the second reply that fails is dropped at attempt 2, and when
    the second reply does not parse the first call's failures are what is dropped at attempt 2.
    A reply that twice fails to parse or to carry the keys asked for is one note-dropped record.
    """
    messages = build_messages(sections)
    first = call(messages)
    parsed = parse_reply(first.text)

    if parsed is None or not well_shaped(parsed):
        second = call(reask_messages(messages, first.text, REASK_JSON))
        parsed = parse_reply(second.text)
        if parsed is None or not well_shaped(parsed):
            return None, [_log_record(doc, None, None, None, "note-dropped", 2)]
        note, failures = build_note(doc, model, pass_name, parsed, sections, {}, named)
        return note, [log_record(dict(record, outcome="dropped", attempt=2)) for record in failures]

    note, failures = build_note(doc, model, pass_name, parsed, sections, {}, named)
    uncovered = uncovered_values(note, named)
    if not failures and not uncovered:
        return note, []

    records = [log_record(dict(record, outcome="re-asked", attempt=1)) for record in failures]
    asking = reask_asking(failures, uncovered)
    second = call(reask_messages(messages, first.text, asking))
    answered = parse_reply(second.text)
    if answered is None or not well_shaped(answered):
        records.extend(log_record(dict(record, outcome="dropped", attempt=2)) for record in failures)
        return note, records
    second_note, again = build_note(doc, model, pass_name, answered, sections, {}, named)
    for field in QUOTED_FIELDS:
        note[field] = merge_items(note[field], second_note[field])
    records.extend(log_record(dict(record, outcome="dropped", attempt=2)) for record in again)
    return note, records


def note_and_write(
    doc_id: str,
    doc: str,
    sections: list[dict],
    model: str,
    pass_name: str,
    out_dir: Path,
    gateway: Gateway,
    batch: Batch,
    named: Sequence[str] = (),
    max_output_tokens: int = MAX_OUTPUT_TOKENS,
    batch_calls: bool = False,
) -> tuple[str, dict | None, list[dict]]:
    """Notes one document, prices its calls, keeps each reply and writes the note.

    Runs in one pool thread. Every reply text is written to notes-raw before it is read, so a
    pass can be tuned from what the model actually said. A call that raises drops this document
    whole so the pool and the batch finish: the exception is caught, printed, and logged as
    note-dropped at attempt 1. A gateway status that refuses every call is raised instead, so
    the pass stops. A reply that never parses is not an exception; it is also printed and
    logged, so nothing here is silent.
    """
    completions: list[Completion] = []

    def call(messages: list[dict]) -> Completion:
        try:
            options = reask_option(model)
            if batch_calls:
                completion = gateway.complete(model, messages, max_tokens=max_output_tokens, batch=True, **options)
            else:
                completion = gateway.complete(model, messages, max_tokens=max_output_tokens, **options)
        except NoReply as exc:
            # The draws that ran out were paid though they gave no text, so they are booked
            # before the error goes on to the caller that halves the piece.
            paid = Completion(
                text="",
                tokens_in=exc.tokens_in,
                tokens_out=exc.tokens_out,
                seconds=exc.seconds,
                model=model,
                cost=exc.cost,
            )
            batch.record(paid)
            completions.append(paid)
            raise
        batch.record(completion)
        completions.append(completion)
        write_raw(out_dir, doc_id, len(completions), completion.text)
        return completion

    try:
        note, records = note_document(doc, model, pass_name, sections, call, named)
    except Exception as exc:
        if stops_every_call(exc):
            raise
        print(f"{doc_id}: note dropped, {type(exc).__name__}: {exc}")
        return doc_id, None, [_log_record(doc, None, None, None, "note-dropped", 1)]

    if note is None:
        print(f"{doc_id}: note dropped, the reply did not parse")
    else:
        note["usage"] = call_usage(model, completions)
        write_note(out_dir, doc_id, note)
    return doc_id, note, records


def read_note(out_dir: Path, doc_id: str) -> dict | None:
    """Reads one document's note from disk, or None when it has not been written there."""
    path = out_dir / "notes" / note_name(doc_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def notes_on_disk(out_dir: Path) -> list[dict]:
    """Every note under out_dir/notes, parsed, in no particular order."""
    return [json.loads(path.read_text(encoding="utf-8")) for path in (out_dir / "notes").glob("*.json")]


def counts_from_disk(out_dir: Path, documents: int) -> dict:
    """documents, noted, dropped and verified, counted from the notes actually on disk.

    noted is the number of note files; dropped is documents minus noted; verified is the sum,
    over every note on disk, of its kept quoted items.
    """
    notes = notes_on_disk(out_dir)
    noted = len(notes)
    verified = sum(len(note[field]) for note in notes for field in QUOTED_FIELDS)
    return {"documents": documents, "noted": noted, "dropped": documents - noted, "verified": verified}


def verify_counts_from_disk(out_dir: Path) -> dict:
    """re_asked and dropped_items, counted from the merged notes-verify.jsonl on disk."""
    path = out_dir / "notes-verify.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {
        "re_asked": sum(1 for record in records if record["outcome"] == "re-asked"),
        "dropped_items": sum(1 for record in records if record["outcome"] == "dropped"),
    }


def write_summary(out_dir: Path, summary: dict) -> Path:
    """Writes notes-summary.json with sorted keys and one trailing newline."""
    path = out_dir / "notes-summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def summary_line(summary: dict) -> str:
    """The one line a pass prints when it ends."""
    return (
        f"pass {summary['pass']} on {summary['sample']}: documents {summary['documents']}, "
        f"noted {summary['noted']}, notes dropped {summary['dropped']}, "
        f"quotes verified {summary['verified']}, quotes re-asked {summary['re_asked']}, "
        f"quotes dropped {summary['dropped_items']}, {summary['tokens_in']} tokens in, "
        f"{summary['tokens_out']} tokens out, ${summary['dollars']:.4f}, "
        f"{summary['seconds']:.1f} seconds"
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Reads the command line of one note run."""
    parser = argparse.ArgumentParser(prog="python -m rlm.notes")
    parser.add_argument("sample_dir")
    parser.add_argument("run_dir")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        help="a document id or its path in the sample, repeatable; without it every document "
        "is noted",
    )
    parser.add_argument("--pass", dest="pass_name", default="a", choices=["a", "b"])
    parser.add_argument(
        "--phase",
        type=int,
        default=PHASE,
        help="the phase the ledger books this run to, so that a phase 6 variant pays out "
        "of phase 6's cap",
    )
    parser.add_argument("--out", default=None)
    parser.add_argument(
        "--batch",
        action="store_true",
        help="send the notes through the Message Batches API at half price; needs an anthropic/ model",
    )
    parser.add_argument(
        "--max-output-tokens",
        dest="max_output_tokens",
        type=int,
        default=MAX_OUTPUT_TOKENS,
        help="the completion cap of one call, raised for a section the model cannot note "
        "under the default",
    )
    return parser.parse_args(argv)


def main(argv: list[str], gateway: Gateway | None = None, ledger: Ledger | None = None) -> int:
    """Notes the chosen documents of one sample and writes the notes, the log and the summary.

    Without --only the summary is written from this call alone. With --only it is merged into
    whatever is on disk: the counts are read back from the notes and the verify log after this
    call writes them, and the token totals fold this call's usage into the previous summary's,
    minus the usage the replaced documents carried before.
    """
    args = parse_args(argv)
    if args.phase not in PHASE_CAPS:
        print(f"no such phase in the caps: {args.phase}")
        return 2
    sample_dir = Path(args.sample_dir)
    run_dir = Path(args.run_dir)
    out_dir = Path(args.out) if args.out else run_dir

    room = room_documents(sample_dir)
    ids_by_path = {path: doc_id for doc_id, path in room.items()}
    if not args.only:
        chosen = list(room.items())
    else:
        wanted = set()
        for only in args.only:
            if only in room:
                wanted.add(only)
            elif only in ids_by_path:
                wanted.add(ids_by_path[only])
            else:
                print(f"no such document in the key: {only}")
                return 2
        chosen = [(doc_id, doc) for doc_id, doc in room.items() if doc_id in wanted]

    sections_by_doc = read_sections(run_dir)
    prompts = [(doc_id, doc) for doc_id, doc in chosen if sections_by_doc.get(doc)]
    missing = [(doc_id, doc) for doc_id, doc in chosen if not sections_by_doc.get(doc)]

    # The phase 1 index is read once for the whole pass; without it every document's named
    # values are empty and the pass runs the way it did before.
    index = read_index(run_dir)
    # The room's ordinary words and its own document ids are not values of a matter: the data
    # room index names every document, and a note that quoted every row of it seeded the map
    # there, with 89 documents in the set.
    skipped = frozenset(
        ordinary_words([section for sections in sections_by_doc.values() for section in sections])
    ) | frozenset(room)
    named_by_doc = {doc: named_values(index, doc, skipped) for _, doc in prompts}

    if gateway is None:
        gateway = Gateway()
    if ledger is None:
        ledger = Ledger(Path(__file__).resolve().parents[2] / "LEDGER.md")

    estimated_in = sum(request_tokens(sections_by_doc[doc]) for _, doc in prompts)
    estimated_out = args.max_output_tokens * len(prompts)

    # A partial pass merges into what a prior pass wrote, so the usage of the documents this
    # call is about to replace is read before note_and_write overwrites their note files.
    previous_summary = None
    replaced_tokens_in = replaced_tokens_out = 0
    replaced_dollars = 0.0
    if args.only:
        summary_path = out_dir / "notes-summary.json"
        if summary_path.exists():
            previous_summary = json.loads(summary_path.read_text(encoding="utf-8"))
        for doc_id, _ in prompts:
            old_note = read_note(out_dir, doc_id)
            if old_note is not None:
                usage = old_note["usage"]
                replaced_tokens_in += usage.get("tokens_in", 0)
                replaced_tokens_out += usage.get("tokens_out", 0)
                replaced_dollars += usage.get("dollars", 0.0)

    records = [_log_record(doc, None, None, None, "note-dropped", 1) for _, doc in missing]
    for doc_id, _ in missing:
        print(f"{doc_id}: note dropped, the document has no sections")

    started = time.monotonic()
    with ledger.batch(
        sample_dir.name, args.phase, args.model, tokens_in=estimated_in, tokens_out=estimated_out
    ) as batch:
        workers = max(1, min(len(prompts), BATCH_WORKERS)) if args.batch else WORKERS
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    note_and_write,
                    doc_id,
                    doc,
                    sections_by_doc[doc],
                    args.model,
                    args.pass_name,
                    out_dir,
                    gateway,
                    batch,
                    named_by_doc[doc],
                    args.max_output_tokens,
                    args.batch,
                )
                for doc_id, doc in prompts
            ]
            try:
                results = [future.result() for future in futures]
            except BaseException:
                # A refused key or an empty account fails every document the same way, so the
                # documents not yet started are not sent at all.
                for future in futures:
                    future.cancel()
                raise
    seconds = time.monotonic() - started

    noted = 0
    dropped = len(missing)
    verified = 0
    for doc_id, note, doc_records in results:
        records.extend(doc_records)
        if note is None:
            dropped += 1
            continue
        noted += 1
        kept = sum(len(note[field]) for field in QUOTED_FIELDS)
        verified += kept
        failed = sum(1 for record in doc_records if record["outcome"] == "dropped")
        print(f"{doc_id}: {kept} items kept, {failed} dropped")

    write_verify_log(out_dir, records, {doc for _, doc in chosen})

    if args.only:
        # documents, noted, dropped and verified come from what is on disk now, not from the
        # documents this call asked, the way write_verify_log merges into the log on disk
        # rather than replacing it. tokens_in and tokens_out fold this call's usage into the
        # previous summary's totals, minus the usage of the documents just replaced; with no
        # previous summary there is nothing to fold into, so this call's own totals stand.
        disk_counts = counts_from_disk(out_dir, len(room))
        verify_counts = verify_counts_from_disk(out_dir)
        if previous_summary is None:
            tokens_in, tokens_out = batch.tokens_in, batch.tokens_out
        else:
            tokens_in = previous_summary["tokens_in"] - replaced_tokens_in + batch.tokens_in
            tokens_out = previous_summary["tokens_out"] - replaced_tokens_out + batch.tokens_out
        summary = {
            "documents": disk_counts["documents"],
            "noted": disk_counts["noted"],
            "dropped": disk_counts["dropped"],
            "verified": disk_counts["verified"],
            "re_asked": verify_counts["re_asked"],
            "dropped_items": verify_counts["dropped_items"],
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "dollars": booked_dollars(
                args.model,
                tokens_in,
                tokens_out,
                (previous_summary["dollars"] - replaced_dollars if previous_summary else 0.0) + batch.dollars,
            ),
            "seconds": seconds,
            "model": args.model,
            "pass": args.pass_name,
            "sample": sample_dir.name,
        }
    else:
        summary = {
            "documents": len(chosen),
            "noted": noted,
            "dropped": dropped,
            "verified": verified,
            "re_asked": sum(1 for record in records if record["outcome"] == "re-asked"),
            "dropped_items": sum(1 for record in records if record["outcome"] == "dropped"),
            "tokens_in": batch.tokens_in,
            "tokens_out": batch.tokens_out,
            "dollars": booked_dollars(args.model, batch.tokens_in, batch.tokens_out, batch.dollars),
            "seconds": seconds,
            "model": args.model,
            "pass": args.pass_name,
            "sample": sample_dir.name,
        }
    write_summary(out_dir, summary)
    print(summary_line(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
