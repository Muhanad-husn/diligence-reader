"""The report in three levels: the model writes it, code checks it.

risknotes.py reads each contract whole and lists its terms as items. This step writes the report
from those notes in three levels, every word of the report written by a model. Code never ranks,
cuts or assembles what a model wrote; it turns handles into citations, checks, asks back once,
and lists what is still missing.

1. Level 1, per agreement. One paragraph an analyst writes on the agreement (what it is, what the
   sale does to it, the money, what survives closing, what is missing from the copy) and the
   numbers of the buyer's QUESTIONS it bears on. A fresh notes call returns both. For a saved
   note without them, one call per agreement writes them from the note's what and items. A
   paragraph is saved under run_dir/paragraphs and read back on a rerun with no call.
2. Level 2, per question. One writer call reads every agreement, each under a handle such as
   A07 with its document name and its level 1 paragraph, nothing more, and is told which
   agreements are tagged for the question. Where the agreement defines a short name for a party,
   as Adaptive Networks, Inc. ("ANI"), its block carries one more line, Defined names: Adaptive
   Networks, Inc. (ANI), read from the contract's own words, and the writers name a party in full
   the first time with its short name in brackets. It cites by handle alone, as [A07]. A room whose writer prompt passes
   GROUP_BUDGET tokens is cut into groups of agreements in document order, none over the budget
   unless one agreement alone is; each group gets a writer call and one merge call writes the
   section from the drafts.
3. Level 3. One call reads the sections and writes the recommendation line and the sentences on
   the most material issue. It runs only when all five questions run.
4. The gap step. After level 3, one writer call reads the sections as written, each sentence with
   its handles and lines, and every agreement's handle, document name and paragraph, and lists the
   points a buyer must know before signing that the sections lack, each as a line Q2: ..., or
   NONE. Each point's sentences are checked as a section's are; one still failing is dropped and
   counted, the rest are added to their section as its last paragraph. A point for the opening
   section is dropped and counted.
5. The opening section. Between level 3 and the gap step, one writer call reads every agreement's
   handle, document name and paragraph and writes what the business rests on: the agreements its
   revenue and operations depend on, how long each runs and renews, its exclusivity and how the
   company is paid, or NONE. Its sentences are checked as a gap point's are; one still failing is
   dropped and counted. It is printed after the summary under BASE_HEADING, keyed 0 among the
   sections, and is no question of the coverage or figure checks. It runs only when all five
   questions run.

Code checks only:
- Citations. `[A07]` becomes the citations of the sections of A07's document that carry the
  sentence's figures, the first carrying each figure, an item's section before any other; where
  the sentence has no figure, or no section carries one, the sections of all the document's
  items. `[A07 L31]`, where a model still writes it, becomes the citations of the section that
  holds line 31 and of every section an item on that line runs through. A sentence that cites no handle, an unknown handle or a line outside
  its document goes back once with the list of handles and lines; if still failing it stands
  with the citations that resolve, or none, and is counted. The checks read the full citations,
  [doc.txt | doc.txt#l95]. report.md prints each sentence with numbered endnotes, [3] or [3, 4]:
  one endnote is one handle with the lines its sections start at in that sentence, the same
  handle and lines anywhere in the report keep one number, and numbers run in order of first
  use. A last ## Notes section lists them, as 3. A01 doc.txt, lines 3, 7. The appendix keeps the
  full citations, and its headings, such as ### A01 doc.txt, are the key from handle to document.
- Handles in prose. A handle such as A07 belongs only inside a citation bracket. The words of
  each settled sentence are searched for one outside it; the count is kept on each section and
  in room.json's failures as handles_in_prose. Nothing is asked back for it.
- Numbers and certainty. A cited sentence is read with verify's checks against its cited
  sections. One that fails goes back once with its contract text (room.repair); if still failing
  it stands as written and is counted.
- Coverage. An agreement tagged for questions 1 to 4 and not cited in that section goes back to
  the writer once with its paragraph; what comes back is added to the section. For questions 1
  and 2 an agreement's figures are the numbers of 3 digits or more, or with a decimal point, in
  the amounts of its high and medium items. A tagged agreement with figures that the section
  cites but never in a paragraph whose words carry one of them goes back in the same one call
  per section, with its paragraph and its figures. One still not cited, one still cited without
  its figures, and an agreement no section cites, is listed under LEFT_OUT_HEADING in the
  appendix with its reason and counted.
- The counter. Every note item is one numbered line of the appendix, its finding whole, its
  quote whole in the evidence; every agreement is cited in the report or listed under Left out;
  every tagged agreement is cited in its section or listed under Left out for it, and in
  questions 1 and 2 every one with figures is cited with them or listed for it. A run where
  any of that fails raises room.LostItems naming the step, after the files are written.

`python -m rlm.levels <room_dir> <run_dir>` runs risknotes on the room's text documents (or
--docs) and the three levels, and writes run_dir/report.md, appendix.md and room.json.
--from-notes reuses a risknotes out_dir. --questions writes only the named questions and no
level 3. One estimate of every call is printed first, and without --yes nothing is sent.

`diligence-reader run` (rlm.cli) runs the same steps on a room of any format the command reads:
text_room first writes each document as the text risknotes reads, through ingest's reader for
its format, and estimate_run prices the calls still to make.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rlm import ingest, risknotes, room
from rlm.coverage import flat
from rlm.key import room_documents
from rlm.notes import note_name
from rlm.sections import to_record
from rlm.gateway import PHASE_CAPS, CapExceeded, Gateway, Ledger, api_price, estimate_tokens, price, priced
from rlm.risknotes import QUESTION_TAGS, QUESTIONS
from rlm.verify import days_of, sentence_numbers, source_numbers, strip_citations
from rlm.write import EVIDENCE_HEADING, HEADINGS, RECOMMENDATION, REQUEST_HEADING, split_sentences

DEFAULT_MODEL = risknotes.DEFAULT_MODEL
WRITER_MODEL = "anthropic/claude-haiku-5-5"
PHASE = risknotes.PHASE

PARAGRAPH_EFFORT = "low"
WRITER_EFFORT = "medium"
RECOMMEND_EFFORT = "high"
FIX_EFFORT = room.REPAIR_EFFORT

# The tokens one writer prompt may hold. A room past it is written by groups of agreements and a
# merge. Well under risknotes.PROMPT_LIMIT, Haiku 5.5's price step.
GROUP_BUDGET = 60_000

# The most words a section is asked to run to: the important points first, the rest in one short
# closing paragraph.
WRITER_WORDS = 900

# The questions whose tagged agreements must be cited in their section: a deal trigger, a debt, a
# guarantee or other exposure beyond the debt, a lasting commitment.
COVERED_QUESTIONS = (1, 2, 3, 4)

# The questions whose tagged agreements must also carry their own figures where they are cited: a
# deal trigger and a debt, where a figure folded into a group total never reaches the report.
FIGURE_QUESTIONS = (1, 2)

# The most agreements of the room that may carry a figure for it to be an agreement's own: a figure
# many agreements share, a threshold or a note amount, shows none of them was figured. An
# amendment and its original may share one.
OWN_FIGURE_LIMIT = 2

# The answer tokens a writer reply is planned at: a base, and this many for each agreement it must
# cover. Past room.ANSWER_LIMIT the call is refused before it is sent.
WRITER_ANSWER_BASE = 600
WRITER_ANSWER_PER_AGREEMENT = 120

# The reply tokens each call is estimated at, its thinking and its answer. Not measured.
PARAGRAPH_OUTPUT_TOKENS = 2_000
WRITER_OUTPUT_TOKENS = 12_000
FIX_OUTPUT_TOKENS = 4_000
RECOMMEND_OUTPUT_TOKENS = 16_000

# The tokens a paragraph is estimated at before it is written. Not measured.
PARAGRAPH_TOKENS = 250

# The characters of a document name, for the estimate of a room with no notes yet: the sealed
# rooms' names run to about 45.
FRESH_NAME = 45

# The answer tokens a fresh notes call writes for the paragraph and the questions, over its items.
NOTES_PARAGRAPH_TOKENS = 400

# The prompt tokens of a fix call (cite, repair, cover) and of one written section, for the
# estimate. Not measured.
FIX_INPUT_TOKENS = 8_000
SECTION_TOKENS = 3_000

# The folder of a run folder that holds the room's documents as text, under the room's own name.
TEXT_DIR = "text"

# The formats risknotes reads as they are; a document of any other format is read by ingest and
# written as text.
TEXT_SUFFIXES = (".txt", ".md")

SUMMARY_HEADING = HEADINGS[0]
LEFT_OUT_HEADING = "Left out of the report"
NOTES_HEADING = "Notes"
AGREEMENTS_HEADING = "Agreements"
APPENDIX = "appendix.md"

PARAGRAPH_SYSTEM = """You are the buy-side diligence reader of one contract, for an acquisition of the company that is a party to it. Below are what the contract is and the terms a reader listed from it, each under its lines with its tier, kind, finding and amount, and for the high and medium terms the contract's own words.

Write paragraph: the short paragraph an analyst writes on this agreement for the report: what the agreement is, what the sale of the company does to it, the money with its figures as the contract writes them, what survives closing, and what is missing from the copy. Use only figures the terms carry.

Give questions: the numbers of the buyer's questions this agreement bears on, from this list:
{questions}

Answer with one JSON object and nothing else:
{"paragraph": "...", "questions": [1, 2]}""".replace("{questions}", QUESTION_TAGS)

WRITER_SYSTEM = """You are a buy-side analyst writing one section of a diligence report for a buyer acquiring the company whose data room this is. The section answers one buyer question, given at the top. Below it are the room's agreements, or one group of them, each under a handle such as A07 with its document name, then a paragraph an analyst wrote on the agreement.

Write the section as an analyst would: group the agreements that raise the same point, add up and quantify the money where the figures allow, put the most important points first and give the rest briefly. Cover every agreement tagged for the question. Mention any other agreement only where it bears on the question.

Answer only the question at the top. The report has one section for each of these questions:
{questions}
Leave a matter that belongs to another of them to that question's section.

Keep the section to at most {words} words: the important points first, then one short closing paragraph that names the remaining agreements briefly.

Cite every sentence at its end with the handle of each agreement it rests on, as [A07], several as [A07; A12]. Use only figures the cited paragraphs carry, written as they carry them. Write no headings and no citation of another form.

Name a party in full the first time the section names it, with its short name in brackets as the agreement's defined names give it, for example Adaptive Networks, Inc. (ANI), and by the short name after. A handle such as A07 goes only inside a citation bracket, never in the prose.

Answer with the section's prose only, its paragraphs separated by a blank line.""".replace(
    "{questions}", "\n".join(f"{number}. {question}" for number, question in enumerate(QUESTIONS, start=1))).replace(
    "{words}", str(WRITER_WORDS))

MERGE_SYSTEM = """You are a buy-side analyst finishing one section of a diligence report for a buyer acquiring the company whose data room this is. The section answers one buyer question, given at the top. The room's agreements were read in groups; below are the drafts written for each group, citing agreements by handle as [A07].

Merge the drafts into one section as an analyst would: group the agreements that raise the same point across drafts, add up and quantify the money where the figures allow, put the most important points first and give the rest briefly. Keep every agreement tagged for the question, and end every sentence with the citations it rests on, written as the drafts write them. Add no figure the drafts do not carry.

Name a party in full the first time the section names it, with its short name in brackets as the drafts and the agreements' defined names give it, for example Adaptive Networks, Inc. (ANI), and by the short name after. A handle such as A07 goes only inside a citation bracket, never in the prose.

Answer only the question at the top, and leave a matter that belongs to another buyer question to that question's section. Keep the section to at most {words} words: the important points first, then one short closing paragraph that names the remaining agreements briefly.

Answer with the section's prose only, its paragraphs separated by a blank line.""".replace("{words}", str(WRITER_WORDS))

REPAIR_SYSTEM = """You check sentences an analyst wrote about a buyer's acquisition against the contract text each one rests on. Each sentence below failed a check: a number in it does not stand in its contract text, or a word in it says more certainty than its contract text does.

Write each sentence again so that every number in it stands in its contract text as the text writes it and no word is more certain than the text. Where a number is wrong, put the number the text writes; where it is a figure the analyst worked out, such as a total or a sum of payments, drop it. Keep what the sentence says about the buyer, the parties and the figures the text carries. Do not write about what the text does not say: no words on a figure, a total or a term the text does not give. Write no citations, anchors or document names in brackets.

Answer with one JSON object and nothing else, holding every sentence number once:
{"fixes": [{"n": 1, "text": "..."}]}"""

COVER_SYSTEM = """You are a buy-side analyst writing one section of a diligence report for a buyer acquiring the company whose data room this is. The section, which answers the buyer question at the top, leaves out the agreements below or names them without their figures, and each of them bears on that question. Each is under its handle with the paragraph an analyst wrote on it, and where its figures are wanted, the figures its terms carry.

Write the sentences that add each of these agreements to the section, in the section's manner: what the agreement does on this question and its figures. Cite every sentence at its end with the handle of the agreement it rests on, as [A07]. Use only figures the cited paragraphs and figure lines carry, written as they carry them.

Name a party in full the first time the section names it, with its short name in brackets as the agreement's defined names give it, for example Adaptive Networks, Inc. (ANI), and by the short name after. A handle such as A07 goes only inside a citation bracket, never in the prose.

Answer with the sentences only, as prose."""

CITE_SYSTEM = """You check the citations of sentences an analyst wrote for a diligence report. Each sentence below cites an agreement handle or a line that does not exist, or cites nothing. The room's agreements are listed with their handles and documents.

Write each sentence again with the same words and a citation at its end to the agreement it rests on, as [A07], using only the handles listed.

Answer with one JSON object and nothing else, holding every sentence number once:
{"fixes": [{"n": 1, "text": "... [A07]."}]}"""

RECOMMEND_SYSTEM = """You advise a buyer acquiring the company whose data room this is. Below are the five sections of the diligence report, one per buyer question, each sentence citing the agreements it rests on as [A07].

Write:
- recommendation: one line, the deal action you recommend with the one dollar figure it rests on.
- most_material: two or three sentences naming the most material issue and quantifying it, each ending with the citations it rests on as the sections write them, as [A07].

Use only figures the sections carry. Name a party as the sections name it. A handle such as A07 goes only inside a citation bracket, never in the prose.

Answer with one JSON object and nothing else:
{"recommendation": "...", "most_material": "..."}"""

GAP_SYSTEM = """You are a buy-side analyst finishing a diligence report for a buyer acquiring the company whose data room this is. Below are the report's sections as written, one per buyer question, each sentence citing the agreements and lines it rests on, as [A07 L130]. After them are the room's agreements, each under its handle with its document name and the paragraph an analyst wrote on it.

List only the points a buyer must know before signing that the sections do not already state, such as a consent needed to assign the agreement or for a change of control, a default, a debt amount or its maturity, a guarantee, a non-compete or an exclusivity, a severance or change of control payment, how long a main agreement runs and how it renews, the price or share exchange of a merger or acquisition. Write nothing for a point the sections already state, even in other words. A point the sections mention without its figure is not yet stated: add the figure where an agreement's paragraph gives it, and otherwise leave the point as it is.

For each point write one or two sentences in the sections' manner. Name a party in full the first time, with its short name in brackets as the agreement's defined names give it. Cite every sentence at its end with the handles and lines it rests on, as the sections do, as [A07 L130] or [A07]. Use only figures the paragraphs and sections carry. A handle such as A07 goes only inside a citation bracket, never in the prose. For each agreement listed under "The agreements the sections cite without their figures", the reply adds a point stating the terms and figures of it a buyer must know, such as its amounts, term, prices and percentages, unless the sections already state them.

Put each point on its own line, starting with the number of the question whose section it belongs to:
Q2: ... [A07 L130].

If nothing is missing, answer with the one word NONE."""

# The heading of the report's opening section, which no buyer question asks: the agreements the
# business rests on. It is keyed 0 among the sections and is no question of the coverage checks.
BASE_HEADING = "What does the business rest on?"
BASE = 0

BASE_SYSTEM = """You are a buy-side analyst opening a diligence report for a buyer acquiring the company whose data room this is. Below are the room's agreements, each under its handle with its document name and the paragraph an analyst wrote on it.

Write the report's opening section, which answers: what does the business rest on? In one to three paragraphs, name the agreements the company's revenue and operations depend on, and for each say how long it runs and how it renews, any exclusivity it gives or takes, and how the company is paid under it. Use only facts the paragraphs carry, with their figures written as the paragraphs write them. Leave out an agreement the business does not rest on.

Cite every sentence at its end with the handles and lines it rests on, as [A07 L130] or [A07]. A handle such as A07 goes only inside a citation bracket, never in the prose. Name a party in full the first time, with its short name in brackets as the agreement's defined names give it, for example Adaptive Networks, Inc. (ANI), and by the short name after. Write plain prose, its paragraphs separated by a blank line, with no headings and no lists.

If no agreement is one the business rests on, answer with the one word NONE."""

_HANDLE_GROUP = re.compile(r"\[([^\[\]]*?\bA\d+\b[^\[\]]*?)\]")
_HANDLE = re.compile(r"\b(A\d+)\b(?:\s*,?\s*L\s?(\d+))?")
_LIST_MARK = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")
_GAP_LINE = re.compile(r"^\s*(?:[-*+]\s+)?\**Q(?:uestion)?\s*(\d+)\**\s*[:.)-]\s*(.+)$", re.I)


class LockedUsage(risknotes.Usage):
    """Usage that several threads may add to."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()

    def add(self, completion, batch) -> None:
        with self._lock:
            super().add(completion, batch)


# ---------------------------------------------------------------- the agreements


def load(notes_dir: Path, docs: list[str] | None = None) -> list[dict]:
    """The notes of a risknotes out_dir in document order, only docs where given."""
    notes = room.load_notes(notes_dir)
    if docs:
        wanted = set(docs)
        notes = [note for note in notes if note["doc"] in wanted]
    return notes


def note_paragraph(note: dict) -> dict | None:
    """The paragraph and questions a fresh notes call wrote, or None for a note without them."""
    paragraph = note.get("paragraph")
    if not isinstance(paragraph, str) or not paragraph.strip():
        return None
    return {"paragraph": paragraph.strip(), "questions": risknotes.as_questions(note.get("questions"))}


def handles(notes: list[dict]) -> dict[str, str]:
    """Each document's handle, A01 on, in document order."""
    width = max(2, len(str(len(notes))))
    return {note["doc"]: f"A{place:0{width}d}" for place, note in enumerate(notes, start=1)}


def agreements(notes: list[dict], items: list[dict]) -> list[dict]:
    """One entry per note in document order: its handle, document, what, prepared items and lines."""
    named = handles(notes)
    by_doc: dict[str, list[dict]] = {}
    for item in items:
        by_doc.setdefault(item["doc"], []).append(item)
    return [{"handle": named[note["doc"]], "doc": note["doc"], "what": flat(note.get("what") or ""),
             "note": note, "items": by_doc.get(note["doc"], []), "paragraph": None, "questions": [],
             "source": None, "names": []} for note in notes]


# ---------------------------------------------------------------- level 1


def paragraph_user(agreement: dict) -> str:
    """The paragraph prompt's user turn: the document, its what, and each item with its finding and
    amount, and the document's words under each high and medium item."""
    lines = [f"Contract: {agreement['doc']}", f"What it is: {agreement['what'] or 'no description'}", "",
             "Terms the reader listed:"]
    for item in agreement["items"]:
        where = f"L{item['line']} to L{item.get('end_line') or item['line']}" \
            if room.anchored(item) and item.get("line") else "No line"
        amount = flat(item.get("amount")) if item.get("amount") else "no amount"
        lines.append(f"{where} [{room.tier(item) or 'no tier'}; {flat(item.get('kind') or 'unnamed')}] "
                     f"{room.finding_text(item)} (amount: {amount})")
        if item.get("quote") and room.tier(item) in ("high", "medium"):
            lines.append(f'   Words: "{flat(item["quote"])}"')
    if not agreement["items"]:
        lines.append("None.")
    return "\n".join(lines)


def parse_paragraph(text: str | None) -> dict | None:
    """The paragraph and questions of a paragraph reply, or None where it holds no paragraph."""
    data = room.parse_json(text)
    if not isinstance(data, dict):
        return None
    paragraph = data.get("paragraph")
    if not isinstance(paragraph, str) or not paragraph.strip():
        return None
    return {"paragraph": flat(paragraph), "questions": risknotes.as_questions(data.get("questions"))}


def saved_path(run_dir: Path, doc: str) -> Path:
    return run_dir / "paragraphs" / f"{doc}.json"


def saved_paragraph(run_dir: Path, doc: str) -> dict | None:
    path = saved_path(run_dir, doc)
    if not path.is_file():
        return None
    return parse_paragraph(path.read_text(encoding="utf-8"))


def to_ask(found: list[dict], run_dir: Path) -> list[dict]:
    """The agreements that need a paragraph call: no paragraph in the note and none saved."""
    return [agreement for agreement in found
            if note_paragraph(agreement["note"]) is None and saved_paragraph(run_dir, agreement["doc"]) is None]


def write_paragraphs(found: list[dict], run_dir: Path, gateway, model: str, usage, batch,
                     workers: int) -> dict:
    """Sets each agreement's paragraph and questions: from its note, else from a saved paragraph,
    else from one call, saved at once. A call that fails leaves the note's what standing as the
    paragraph with no question, unsaved, and counted."""
    record = {"from_notes": 0, "saved": 0, "called": 0, "failed": 0}
    asked = []
    for agreement in found:
        given = note_paragraph(agreement["note"])
        source = "notes"
        if given is None:
            given = saved_paragraph(run_dir, agreement["doc"])
            source = "saved"
        if given is None:
            asked.append(agreement)
            continue
        agreement.update(given, source=source)
        record["from_notes" if source == "notes" else "saved"] += 1

    def one(agreement: dict) -> None:
        text = room.call(gateway, model, PARAGRAPH_EFFORT, PARAGRAPH_SYSTEM, paragraph_user(agreement), usage, batch)
        given = parse_paragraph(text)
        if given is None:
            agreement.update(paragraph=agreement["what"] or "No paragraph was written for this agreement.",
                             questions=[], source="failed")
            return
        agreement.update(given, source="called")
        path = saved_path(run_dir, agreement["doc"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"doc": agreement["doc"], "model": model, **given}, ensure_ascii=False) + "\n",
                        encoding="utf-8")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(one, asked))
    record["called"] = sum(1 for agreement in asked if agreement["source"] == "called")
    record["failed"] = sum(1 for agreement in asked if agreement["source"] == "failed")
    return record


# ---------------------------------------------------------------- level 2: prompts


_DEFINED = re.compile(r"""\(\s*(?:the\s+|hereinafter\s+(?:referred\s+to\s+as\s+)?)?["\u201c']([A-Z][A-Z&]{1,7})["\u201d']\s*\)""")
_WORD = re.compile(r"[A-Z][A-Za-z&]*\.?")
_NAME_WINDOW = 160
_HANDLE_WORD = re.compile(r"\bA\d+\b")


def defined_names(text: str) -> list[tuple[str, str]]:
    """The (short name, full name) pairs a contract defines, in order of first definition. In the
    160 characters before a bracket such as ("ANI"), the nearest run of capitalised words whose
    initials are the short name ("&" counted as "A") is the full name, so a role word such as
    COMPANY, whose letters are no party's initials, never qualifies."""
    found: dict[str, str] = {}
    for match in _DEFINED.finditer(text):
        short = match.group(1)
        if short in found:
            continue
        window = " ".join(text[max(0, match.start() - _NAME_WINDOW):match.start()].split())
        words = list(_WORD.finditer(window))
        want = short.replace("&", "A")
        for end in range(len(words) - 1, len(want) - 2, -1):
            run = words[end - len(want) + 1:end + 1]
            joined = all(re.fullmatch(r"[ ,]*", window[before.end():after.start()])
                         for before, after in zip(run, run[1:]))
            if joined and "".join(word.group()[0] for word in run) == want:
                found[short] = window[run[0].start():run[-1].end()].strip(" ,")
                break
    return list(found.items())


def agreement_block(agreement: dict, paragraph: str | None = None) -> str:
    """One agreement as the writer reads it: its handle and document, its paragraph and, where the
    contract defines short names, a line of them."""
    block = (f"{agreement['handle']} | {agreement['doc']}\n"
             f"Paragraph: {flat(paragraph if paragraph is not None else agreement['paragraph'] or '')}")
    names = agreement.get("names")
    if names:
        block += "\nDefined names: " + "; ".join(f"{full} ({short})" for short, full in names)
    return block


def handles_in_prose(paragraphs: list[list[dict]]) -> int:
    """The handles written in the words of the sentences, outside their citation brackets."""
    return sum(len(_HANDLE_WORD.findall(sentence["text"])) for paragraph in paragraphs for sentence in paragraph)


def heading_of(question: int) -> str:
    """The heading of a section: a buyer question, or for 0 the opening section's."""
    return BASE_HEADING if question == BASE else QUESTIONS[question - 1]


def question_head(question: int, tagged: list[str]) -> str:
    listed = ", ".join(tagged) or "none"
    return (f"Question {question}: {heading_of(question)}\n\n"
            f"Agreements tagged for this question, which the section must cover: {listed}")


def writer_user(question: int, tagged: list[str], blocks: list[tuple[str, str]]) -> str:
    """A writer call's user turn: the question, the tagged agreements among blocks, and the blocks."""
    present = {handle for handle, _ in blocks}
    head = question_head(question, [handle for handle in tagged if handle in present])
    return head + "\n\n" + "\n\n".join(text for _, text in blocks)


def merge_user(question: int, tagged: list[str], drafts: list[str]) -> str:
    """The merge call's user turn: the question, the tagged agreements, then each group's draft."""
    parts = [question_head(question, tagged), ""]
    for number, draft in enumerate(drafts, start=1):
        parts += [f"Draft {number}:", draft.strip(), ""]
    return "\n".join(parts).rstrip()


def cover_user(question: int, written: str, blocks: list[tuple[str, str]],
               unfigured: list[tuple[str, str]] | None = None) -> str:
    """The cover call's user turn: the question, the section as written, then the agreements it
    leaves out and the agreements it names without their figures."""
    parts = [f"Question {question}: {heading_of(question)}", "",
             f"The section as written:\n{written.strip() or '(nothing was written)'}"]
    if blocks:
        parts += ["", "The agreements it leaves out:", "", "\n\n".join(text for _, text in blocks)]
    if unfigured:
        parts += ["", "The agreements it names without their figures:", "", "\n\n".join(text for _, text in unfigured)]
    return "\n".join(parts)


def figures(agreement: dict) -> list[str]:
    """The agreement's figures: the numbers in the amount of its high and medium items, read as
    verify reads a sentence, keeping those of at least 3 digits or with a decimal point."""
    found: list[str] = []
    for item in agreement["items"]:
        if room.tier(item) in ("high", "medium") and item.get("amount"):
            found += [number for number in sorted(sentence_numbers(flat(item["amount"])))
                      if (sum(ch.isdigit() for ch in number) >= 3 or "." in number) and number not in found]
    return found


def same_figure(number: str) -> str:
    """A figure read with its zero cents cut, so $300,000.00 in a term answers $300,000 in prose."""
    return re.sub(r"\.0+$", "", number)


def figured(handle: str, wanted: list[str], paragraphs: list[list[dict]]) -> bool:
    """Says whether some paragraph has a sentence citing the handle and words carrying one of
    the figures wanted."""
    wanted_set = {same_figure(number) for number in wanted}
    for paragraph in paragraphs:
        if any(handle == cited for sentence in paragraph for cited, _ in sentence["refs"]):
            words = " ".join(sentence["text"] for sentence in paragraph)
            if wanted_set & {same_figure(number) for number in sentence_numbers(words)}:
                return True
    return False


def wanted_figures(agreement: dict, found: list[dict]) -> list[str]:
    """The figures a paragraph citing the agreement must carry one of: its own figures, those that
    at most OWN_FIGURE_LIMIT agreements of the room carry, or all of its figures where it has none."""
    shared: dict[str, int] = {}
    for other in found:
        for number in {same_figure(number) for number in figures(other)}:
            shared[number] = shared.get(number, 0) + 1
    mine = figures(agreement)
    own = [number for number in mine if shared.get(same_figure(number), 0) <= OWN_FIGURE_LIMIT]
    return own or mine


def figure_block(agreement: dict, wanted: list[str]) -> str:
    """An agreement as a cover call reads it where its figures are wanted: its block and the
    amounts of its high and medium items that carry a wanted figure, as the notes write them."""
    amounts = [flat(item["amount"]) for item in agreement["items"]
               if room.tier(item) in ("high", "medium") and item.get("amount")
               and {same_figure(number) for number in sentence_numbers(flat(item["amount"]))}
               & {same_figure(number) for number in wanted}]
    return agreement_block(agreement) + "\nFigures: " + "; ".join(dict.fromkeys(amounts))


def answer_tokens(tagged: int) -> int:
    """The planned answer tokens of a writer, merge or cover reply that must cover tagged agreements."""
    return WRITER_ANSWER_BASE + WRITER_ANSWER_PER_AGREEMENT * tagged


def writer_groups(question: int, tagged: list[str], blocks: list[tuple[str, str]], gateway, model: str,
                  budget: int | None = None) -> list[tuple[list[str], int]]:
    """The writer calls of one question as (handles, counted prompt tokens), the blocks in
    document order, every block in exactly one group, and no group over budget unless it holds one
    block alone. The whole is counted first; past budget, the blocks are cut at the ratio of count
    to estimate, each group counted again, and the cut redone at the worst ratio while any group
    of two or more is over."""
    budget = GROUP_BUDGET if budget is None else budget
    if not blocks:
        return []

    def count(part: list[tuple[str, str]]) -> int:
        return room.prompt_count(gateway, model, WRITER_SYSTEM, writer_user(question, tagged, part))

    whole = count(blocks)
    if whole <= budget:
        return [([handle for handle, _ in blocks], whole)]
    base = estimate_tokens(WRITER_SYSTEM) + estimate_tokens(writer_user(question, tagged, []))
    costs = [estimate_tokens(text) + 3 for _, text in blocks]
    ratio = whole / (base + sum(costs))
    for _ in range(risknotes.MAX_REPLANS):
        cuts: list[list[tuple[str, str]]] = [[]]
        sizes = [base]
        for block, cost in zip(blocks, costs):
            if cuts[-1] and (sizes[-1] + cost) * ratio > budget:
                cuts.append([])
                sizes.append(base)
            cuts[-1].append(block)
            sizes[-1] += cost
        found = [(part, count(part)) for part in cuts]
        if all(tokens <= budget or len(part) == 1 for part, tokens in found):
            return [([handle for handle, _ in part], tokens) for part, tokens in found]
        ratio = max(tokens / size for (_, tokens), size in zip(found, sizes)) * 1.01
    raise ValueError("the writer prompt could not be cut under the group budget")


# ---------------------------------------------------------------- level 2: sentences


def lines_of_text(text: str | None) -> list[list[str]]:
    """The prose of a reply as paragraphs of sentences: each non-empty line a paragraph, headings
    and list marks left off the line, nothing else taken out."""
    found = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        line = _LIST_MARK.sub("", line)
        sentences = [sentence.strip() for sentence in split_sentences(line) if sentence.strip()]
        if sentences:
            found.append(sentences)
    return found


class Room:
    """What a sentence is resolved and checked against: the agreements by handle, each document's
    lines and section starts, and the section texts."""

    def __init__(self, found: list[dict], texts: dict[str, str], lines_of: dict[str, list[str]]):
        self.by_handle = {agreement["handle"]: agreement for agreement in found}
        self.texts = texts
        self.lines_of = lines_of
        self._numbers: dict[str, tuple[set[str], set[str]]] = {}
        self.starts: dict[str, list[tuple[int, str]]] = {}
        for anchor in texts:
            doc, _, place = anchor.rpartition("#l")
            if place.isdigit():
                self.starts.setdefault(doc, []).append((int(place), anchor))
        for blocks in self.starts.values():
            blocks.sort()

    def line_count(self, doc: str) -> int:
        return len(self.lines_of.get(doc) or [])

    def ref_problem(self, handle: str, line: int | None) -> str | None:
        """Why a handle and line resolve to no section, or None where they do."""
        agreement = self.by_handle.get(handle)
        if agreement is None:
            return f"{handle} is no agreement of the room"
        doc = agreement["doc"]
        if not self.starts.get(doc):
            return f"{handle} ({doc}) has no section in the room"
        if line is not None and not 1 <= line <= self.line_count(doc):
            return f"L{line} is outside {handle}, which runs L1 to L{self.line_count(doc)}"
        return None

    def numbers_of(self, anchor: str) -> tuple[set[str], set[str]]:
        """The numbers and the days a section's text holds, read as verify reads a source."""
        if anchor not in self._numbers:
            text = self.texts.get(anchor, "")
            self._numbers[anchor] = (source_numbers(text), days_of(text))
        return self._numbers[anchor]

    def default_section(self, handle: str) -> str:
        """The one section a handle with no figure found is cited to: the section of the document's
        first high item, else of its first item, else the document's first section."""
        agreement = self.by_handle[handle]
        cited = [item for item in agreement["items"] if item.get("cites")]
        high = [item for item in cited if room.tier(item) == "high"]
        if high or cited:
            return (high or cited)[0]["cites"][0]
        return self.starts[agreement["doc"]][0][1]

    def figure_sections(self, handle: str, words: str) -> list[str]:
        """The sections of a handle's document that carry the sentence's figures: for each figure
        and each day the first section carrying it, the sections of the document's items searched
        before the rest, each section once, in document order."""
        agreement = self.by_handle[handle]
        doc = agreement["doc"]
        own = list(dict.fromkeys(anchor for item in agreement["items"] for anchor in item.get("cites") or []))
        order = own + [anchor for _, anchor in self.starts[doc] if anchor not in own]
        found: set[str] = set()
        figures = [(number, 0) for number in sorted(sentence_numbers(words))]
        figures += [(day, 1) for day in sorted(days_of(strip_citations(words)))]
        for figure, place in figures:
            for anchor in order:
                if figure in self.numbers_of(anchor)[place]:
                    found.add(anchor)
                    break
        return [anchor for _, anchor in self.starts[doc] if anchor in found]

    def cite_item(self, handle: str, line: int | None, words: str = "") -> dict:
        """The citing entry of one handle and line: its document and the anchors of the sections
        the sentence is cited to, which are the sections it renders and the sections the checks
        read. One section for the handle (the one holding the line, else default_section where no
        figure is found) and one for each distinct section carrying one of the sentence's figures."""
        agreement = self.by_handle[handle]
        doc = agreement["doc"]
        figures = self.figure_sections(handle, words)
        if line is not None:
            held = room.section_anchors({"doc": doc, "line": line, "end_line": line, "anchor": None}, self.starts)[:1]
            cites = held + [anchor for anchor in figures if anchor not in held]
        else:
            cites = figures or [self.default_section(handle)]
        return {"id": handle if line is None else f"{handle} L{line}", "doc": doc, "cites": cites, "quote": ""}

    def contract_items(self, sentence: dict) -> list[dict]:
        """What a sentence sent back for repair is given as its contract text: for each handle it
        cites, the sections it is cited to, then the sections of all the document's items."""
        found = []
        for entry, (handle, _) in zip(sentence["items"], sentence["refs"]):
            own = [anchor for item in self.by_handle[handle]["items"] for anchor in item.get("cites") or []]
            found.append({**entry, "cites": list(dict.fromkeys(entry["cites"] + own))})
        return found

    def resolve(self, raw: str) -> dict:
        """One sentence the writer wrote: its words without handle brackets, the handles and lines
        it cites, the ones that resolve as citing entries, and what is wrong with the rest."""
        refs: list[tuple[str, int | None]] = []
        for group in _HANDLE_GROUP.finditer(raw):
            for match in _HANDLE.finditer(group.group(1)):
                refs.append((match.group(1), int(match.group(2)) if match.group(2) else None))
        words = room.clean(_HANDLE_GROUP.sub(" ", raw)).rstrip(" .!?;,") or "No words were written for this sentence"
        good, bad = [], []
        for handle, line in dict.fromkeys(refs):
            problem = self.ref_problem(handle, line)
            if problem:
                bad.append(problem)
            else:
                good.append((handle, line))
        if not refs:
            bad.append("the sentence cites no agreement")
        return {"raw": raw, "text": words, "refs": good, "bad": bad,
                "items": [self.cite_item(handle, line, words) for handle, line in good]}


def handle_form(sentence: dict) -> str:
    """A sentence with its resolving citations in handle form, as a model reads it back."""
    if not sentence["refs"]:
        return sentence["text"] + "."
    cites = "; ".join(handle if line is None else f"{handle} L{line}" for handle, line in sentence["refs"])
    return f"{sentence['text']} [{cites}]."


def rendered(sentence: dict) -> str:
    """A sentence as the checks read it: its words and the repository citations of its handles."""
    if sentence["items"]:
        return room.cited(sentence["text"], sentence["items"])
    return sentence["text"] + "."


def line_label(anchor: str) -> str:
    """A section's short label: L95 for doc#l95, else the anchor's part after #."""
    _, mark, place = anchor.rpartition("#l")
    if mark and place.isdigit():
        return f"L{place}"
    return anchor.rpartition("#")[2] or anchor


class Endnotes:
    """The numbered sources of report.md. An endnote is one handle with the lines cited for it in
    a sentence; the same pair keeps its number wherever it recurs, and numbers run from 1 in the
    order the report first uses them."""

    def __init__(self, docs: dict[str, str]):
        self.docs = docs
        self.numbers: dict[tuple[str, tuple[str, ...]], int] = {}

    def number(self, handle: str, lines: list[str]) -> int:
        return self.numbers.setdefault((handle, tuple(lines)), len(self.numbers) + 1)

    def lines(self) -> list[str]:
        """The Notes section's lines in number order: 3. A01 doc.txt, lines 3, 7."""
        out = []
        for (handle, lines), n in self.numbers.items():
            where = f"{handle} {self.docs[handle]}" if handle in self.docs else handle
            out.append(f"{n}. {where}, lines {', '.join(lines)}" if lines else f"{n}. {where}")
        return out


def short(sentence: dict, notes: Endnotes) -> str:
    """A sentence as report.md prints it: its words and one marker at its end, [3] or [3, 4], one
    number per handle it cites in the order it cites them, the lines of the handle being those of
    its items' sections. The Notes section is the key from number to document and lines."""
    body = room.clean(sentence["text"]).rstrip(" .!?") or sentence["text"]
    if not sentence["items"]:
        return body + "."
    sections: dict[str, list[str]] = {}
    for entry, (handle, _) in zip(sentence["items"], sentence["refs"]):
        found = sections.setdefault(handle, [])
        for cite in entry["cites"]:
            label = line_label(cite)
            label = label[1:] if label[1:].isdigit() else label
            if label not in found:
                found.append(label)
    marks = ", ".join(str(notes.number(handle, labels)) for handle, labels in sections.items())
    return f"{body} [{marks}]."


def cite_user(numbered: list[tuple[int, dict]], index: Room) -> str:
    """The cite call's user turn: the room's handles with their documents, then each sentence and why
    its citation fails."""
    lines = ["The room's agreements:"]
    for handle, agreement in index.by_handle.items():
        lines.append(f"- {handle} | {agreement['doc']}")
    lines.append("")
    for number, sentence in numbered:
        lines += [f"{number}. Sentence: {flat(sentence['raw'])}", f"   Check: {'; '.join(sentence['bad'])}", ""]
    return "\n".join(lines).strip()


def settle(raws: list[list[str]], heading: str, index: Room, gateway, model: str, usage, batch,
           replies: Path | None, record: dict) -> list[list[dict]]:
    """The paragraphs of sentences resolved and checked, each failure asked back once: a citation
    that does not resolve in one cite call, a number or certainty word in one repair call. Every
    sentence comes back, in its place."""
    paragraphs = [[index.resolve(raw) for raw in paragraph] for paragraph in raws]
    flat_list = [sentence for paragraph in paragraphs for sentence in paragraph]
    failing = [sentence for sentence in flat_list if sentence["bad"]]
    if failing:
        numbered = list(enumerate(failing, start=1))
        text = room.call(gateway, model, FIX_EFFORT, CITE_SYSTEM, cite_user(numbered, index), usage, batch,
                         replies, room.ANSWER_OVERHEAD + sum(2 * estimate_tokens(s["raw"]) + 10 for s in failing))
        record["calls"] += 1
        data = room.parse_json(text)
        fixes = data.get("fixes") if isinstance(data, dict) else data
        given: dict[int, str] = {}
        for fix in fixes if isinstance(fixes, list) else []:
            number = room.as_number(fix.get("n")) if isinstance(fix, dict) else None
            if number is not None and number not in given and isinstance(fix.get("text"), str):
                given[number] = fix["text"]
        for number, sentence in numbered:
            again = index.resolve(given[number]) if number in given else None
            if again is not None and not again["bad"]:
                sentence.update(again)
                record["cite_fixed"] += 1
            else:
                record["citation_failed"] += 1
                if not sentence["items"]:
                    record["uncited"] += 1
    checked = [sentence for sentence in flat_list if sentence["items"]
               and not room.passes(heading, rendered(sentence), sentence["items"], index.texts)]
    if checked:
        entries = []
        for sentence in checked:
            given = index.contract_items(sentence)
            entries.append({"text": sentence["text"], "items": given, "heading": heading,
                            "problems": room.problems(heading, rendered(sentence), sentence["items"], index.texts),
                            "context": room.contract_text(given, index.texts)})
        written, repaired = room.repair(entries, gateway, model, usage, batch, index.texts, replies, REPAIR_SYSTEM)
        record["calls"] += repaired["calls"]
        for sentence, text in zip(checked, written):
            text = text.rstrip(" .!?")
            items = [index.cite_item(handle, line, text) for handle, line in sentence["refs"]] if text else []
            again = {**sentence, "text": text, "items": items}
            if text and text != sentence["text"] and room.passes(heading, rendered(again), items, index.texts):
                sentence.update(text=text, items=items)
                record["repaired"] += 1
            else:
                record["kept_failing"] += 1
    return paragraphs


def cited_handles(paragraphs: list[list[dict]]) -> set[str]:
    return {handle for paragraph in paragraphs for sentence in paragraph for handle, _ in sentence["refs"]}


def section_record() -> dict:
    return {"tagged": [], "groups": 0, "calls": 0, "writer_failed": False, "merge_failed": False,
            "cite_fixed": 0, "citation_failed": 0, "uncited": 0, "repaired": 0, "kept_failing": 0,
            "coverage_reasked": [], "figure_reasked": [], "left_out": [], "figured": [], "unfigured": [],
            "cited": [], "handles_in_prose": 0}


def write_section(question: int, found: list[dict], index: Room, gateway, model: str, usage, batch,
                  replies: Path | None) -> tuple[list[list[dict]], dict]:
    """One question's section: written whole or by groups and a merge, its sentences resolved and
    checked, its skipped tagged agreements asked back once and the answer added. Returns its
    paragraphs of sentences and its record."""
    record = section_record()
    heading = heading_of(question)
    tagged = [agreement["handle"] for agreement in found if question in agreement["questions"]]
    record["tagged"] = tagged
    blocks = [(agreement["handle"], agreement_block(agreement)) for agreement in found]
    groups = writer_groups(question, tagged, blocks, gateway, model)
    record["groups"] = len(groups)
    by_handle = dict(blocks)
    drafts = []
    for handles_of_group, _ in groups:
        part = [(handle, by_handle[handle]) for handle in handles_of_group]
        inside = [handle for handle in tagged if handle in set(handles_of_group)]
        text = room.call(gateway, model, WRITER_EFFORT, WRITER_SYSTEM, writer_user(question, tagged, part),
                         usage, batch, replies, answer_tokens(len(inside)))
        record["calls"] += 1
        if text and text.strip():
            drafts.append(text)
    if len(groups) > 1 and drafts:
        text = room.call(gateway, model, WRITER_EFFORT, MERGE_SYSTEM, merge_user(question, tagged, drafts),
                         usage, batch, replies, answer_tokens(len(tagged)))
        record["calls"] += 1
        if not text or not lines_of_text(text):
            record["merge_failed"] = True
            text = "\n\n".join(drafts)
    else:
        text = drafts[0] if drafts else ""
    if not lines_of_text(text):
        record["writer_failed"] = True
    paragraphs = settle(lines_of_text(text), heading, index, gateway, model, usage, batch, replies, record)
    wanted = section_wanted(question, tagged, found, index)

    def block(handle: str) -> str:
        return figure_block(index.by_handle[handle], wanted[handle]) if handle in wanted else by_handle[handle]

    if question in COVERED_QUESTIONS:
        cited = cited_handles(paragraphs)
        missing = [handle for handle in tagged if handle not in cited]
        bare = [handle for handle in tagged if handle in cited and handle in wanted
                and not figured(handle, wanted[handle], paragraphs)]
        if missing or bare:
            record["coverage_reasked"] = missing
            record["figure_reasked"] = bare
            written = "\n".join(" ".join(handle_form(sentence) for sentence in paragraph) for paragraph in paragraphs)
            user = cover_user(question, written, [(handle, block(handle)) for handle in missing],
                              [(handle, block(handle)) for handle in bare])
            text = room.call(gateway, model, WRITER_EFFORT, COVER_SYSTEM, user, usage, batch, replies,
                             answer_tokens(len(missing) + len(bare)))
            record["calls"] += 1
            paragraphs += settle(lines_of_text(text), heading, index, gateway, model, usage, batch, replies, record)
    close_record(question, record, paragraphs, wanted)
    return paragraphs, record


def close_record(question: int, record: dict, paragraphs: list[list[dict]], wanted: dict[str, list[str]]) -> None:
    """Sets a section record's cited agreements and handles in prose from its paragraphs, and for a
    covered question the tagged agreements left out, figured and unfigured."""
    tagged = record["tagged"]
    if question in COVERED_QUESTIONS:
        cited = cited_handles(paragraphs)
        record["left_out"] = [handle for handle in tagged if handle not in cited]
        record["figured"] = [handle for handle in tagged if handle in wanted and handle in cited
                             and figured(handle, wanted[handle], paragraphs)]
        record["unfigured"] = [handle for handle in tagged if handle in wanted and handle in cited
                               and handle not in record["figured"]]
    record["cited"] = sorted(cited_handles(paragraphs))
    record["handles_in_prose"] = handles_in_prose(paragraphs)


def section_wanted(question: int, tagged: list[str], found: list[dict], index: Room) -> dict[str, list[str]]:
    """The figures each tagged agreement of a figure question must be cited with, for those with any."""
    if question not in FIGURE_QUESTIONS:
        return {}
    wanted = {handle: wanted_figures(index.by_handle[handle], found) for handle in tagged}
    return {handle: figures_of for handle, figures_of in wanted.items() if figures_of}


def section_text(paragraphs: list[list[dict]], question: int, notes: Endnotes) -> str:
    """A section's prose: each paragraph's sentences with their citations, as the model wrote them."""
    lines = [" ".join(short(sentence, notes) for sentence in paragraph) for paragraph in paragraphs if paragraph]
    if not lines:
        return ("No section was written for this question; the agreements it bears on are listed under "
                f"{LEFT_OUT_HEADING} in {APPENDIX}.")
    return "\n\n".join(lines)


# ---------------------------------------------------------------- level 3


def recommend_user(sections: dict[int, list[list[dict]]]) -> str:
    parts = []
    for question, paragraphs in sorted(sections.items()):
        parts += [f"## {heading_of(question)}", ""]
        parts += [" ".join(handle_form(sentence) for sentence in paragraph) for paragraph in paragraphs] or \
            ["Nothing was written for this question."]
        parts.append("")
    return "\n".join(parts).strip()


def recommend(sections: dict[int, list[list[dict]]], index: Room, gateway, model: str, usage, batch,
              replies: Path | None) -> tuple[str | None, list[list[dict]], dict]:
    """The recommendation line, the sentences on the most material issue resolved and checked like
    a section's, and the record."""
    record = {**section_record(), "recommendation": False}
    text = room.call(gateway, model, RECOMMEND_EFFORT, RECOMMEND_SYSTEM, recommend_user(sections), usage, batch,
                     replies)
    record["calls"] += 1
    data = room.parse_json(text)
    if not isinstance(data, dict):
        data = {}
    line = room.clean(data.get("recommendation"))
    if line:
        line = f"{RECOMMENDATION} " + re.sub(rf"^{RECOMMENDATION}\s*", "", line)
        record["recommendation"] = True
    material = data.get("most_material")
    if isinstance(material, list):
        material = " ".join(str(part.get("text") if isinstance(part, dict) else part) for part in material)
    paragraphs = settle(lines_of_text(material if isinstance(material, str) else ""), SUMMARY_HEADING, index,
                        gateway, model, usage, batch, replies, record)
    record["cited"] = sorted(cited_handles(paragraphs))
    record["handles_in_prose"] = handles_in_prose(paragraphs)
    return line or None, paragraphs, record


# ---------------------------------------------------------------- the gap step


def line_form(sentence: dict) -> str:
    """A sentence with each handle it cites and the lines its sections start at, as [A01 L3, L7; A03 L5]."""
    if not sentence["items"]:
        return sentence["text"] + "."
    parts = []
    for entry, (handle, _) in zip(sentence["items"], sentence["refs"]):
        labels = list(dict.fromkeys(line_label(cite) for cite in entry["cites"]))
        parts.append(f"{handle} {', '.join(labels)}" if labels else handle)
    return f"{sentence['text']} [{'; '.join(parts)}]."


def gap_user(sections: dict[int, list[list[dict]]], found: list[dict], unfigured: list[str] | None = None) -> str:
    """The gap call's user turn: each section as written under its question, then every agreement's
    handle, document and paragraph, then, where given, the figure blocks of the agreements the
    sections cite without their figures. No item line or quote."""
    parts = ["The report's sections:", ""]
    for question, paragraphs in sorted(sections.items()):
        parts += [BASE_HEADING if question == BASE else f"Question {question}: {heading_of(question)}", ""]
        parts += [" ".join(line_form(sentence) for sentence in paragraph) for paragraph in paragraphs if paragraph] \
            or ["Nothing was written for this question."]
        parts.append("")
    parts += ["The room's agreements:", "", "\n\n".join(agreement_block(agreement) for agreement in found)]
    if unfigured:
        parts += ["", "The agreements the sections cite without their figures:", "", "\n\n".join(unfigured)]
    return "\n".join(parts)


def unfigured_blocks(questions: list[int], records: dict[int, dict], found: list[dict], index: Room) -> list[str]:
    """The figure blocks of the agreements the sections cite without their figures, in question
    order, each once, with the figures wanted by the first question that flagged it."""
    blocks: dict[str, str] = {}
    for question in sorted(questions):
        flagged = [handle for handle in records[question]["unfigured"] if handle not in blocks]
        if not flagged:
            continue
        wanted = section_wanted(question, records[question]["tagged"], found, index)
        for handle in flagged:
            blocks[handle] = figure_block(index.by_handle[handle], wanted[handle])
    return list(blocks.values())


def parse_gap(text: str | None) -> list[tuple[int, str]]:
    """The points of a gap reply as (question, sentences), one per line that starts Q2:. A reply of
    NONE, or with no such line, holds none."""
    found = []
    for line in (text or "").splitlines():
        match = _GAP_LINE.match(line)
        if match and match.group(2).strip():
            found.append((int(match.group(1)), match.group(2).strip()))
    return found


def fill_gaps(sections: dict[int, list[list[dict]]], found: list[dict], index: Room, gateway, model: str, usage,
              batch, replies: Path | None, unfigured: list[str] | None = None) -> dict:
    """One call reads the written sections and the agreements' paragraphs and names the points a
    buyer must know that the sections lack. Each point's sentences are resolved and checked as a
    section's are; those still uncited or failing are dropped and counted, the rest are added to
    their question's section as its last paragraph. Returns the record."""
    record = {"calls": 0, "cite_fixed": 0, "citation_failed": 0, "uncited": 0, "repaired": 0, "kept_failing": 0,
              "empty": False, "added": {}, "dropped": 0, "unfigured_given": len(unfigured or [])}
    text = room.call(gateway, model, WRITER_EFFORT, GAP_SYSTEM, gap_user(sections, found, unfigured), usage, batch, replies)
    record["calls"] += 1
    points = parse_gap(text)
    record["empty"] = not points
    for question, words in points:
        raw = [sentence.strip() for sentence in split_sentences(words) if sentence.strip()]
        if question == BASE or question not in sections:
            record["dropped"] += len(raw)
            continue
        heading = heading_of(question)
        for paragraph in settle([raw], heading, index, gateway, model, usage, batch, replies, record):
            kept = checked_sentences(paragraph, heading, index)
            record["dropped"] += len(paragraph) - len(kept)
            if kept:
                sections[question].append(kept)
                record["added"][str(question)] = record["added"].get(str(question), 0) + len(kept)
    return record


def checked_sentences(paragraph: list[dict], heading: str, index: Room) -> list[dict]:
    """The sentences of a settled paragraph that cite an agreement and pass the checks."""
    return [sentence for sentence in paragraph if sentence["items"]
            and room.passes(heading, rendered(sentence), sentence["items"], index.texts)]


# ---------------------------------------------------------------- what the business rests on


def base_user(found: list[dict]) -> str:
    """The base call's user turn: every agreement's handle, document and paragraph. No item line or quote."""
    return "The room's agreements:\n\n" + "\n\n".join(agreement_block(agreement) for agreement in found)


def write_base(found: list[dict], index: Room, gateway, model: str, usage, batch,
               replies: Path | None) -> tuple[list[list[dict]], dict]:
    """One call reads every agreement's paragraph and writes the opening section on the agreements
    the business rests on, or NONE. Its sentences are resolved and checked as a gap point's are;
    those still uncited or failing are dropped and counted. Returns the kept paragraphs and the record."""
    record = {"calls": 0, "cite_fixed": 0, "citation_failed": 0, "uncited": 0, "repaired": 0, "kept_failing": 0,
              "empty": False, "added": 0, "dropped": 0, "cited": [], "handles_in_prose": 0}
    text = room.call(gateway, model, WRITER_EFFORT, BASE_SYSTEM, base_user(found), usage, batch, replies)
    record["calls"] += 1
    none = not text or re.fullmatch(r"\W*NONE\W*", text.strip(), re.I)
    raws = [] if none else lines_of_text(text)
    record["empty"] = not raws
    paragraphs = []
    for paragraph in settle(raws, BASE_HEADING, index, gateway, model, usage, batch, replies, record):
        kept = checked_sentences(paragraph, BASE_HEADING, index)
        record["dropped"] += len(paragraph) - len(kept)
        if kept:
            paragraphs.append(kept)
    record["added"] = sum(len(paragraph) for paragraph in paragraphs)
    record["cited"] = sorted(cited_handles(paragraphs))
    record["handles_in_prose"] = handles_in_prose(paragraphs)
    return paragraphs, record


# ---------------------------------------------------------------- the appendix


def appendix_requests(found: list[dict]) -> list[tuple[str, str, list[str]]]:
    """The documents with an incomplete copy item, in document order, with their what and the
    numbers of those items in the appendix."""
    asked = []
    for agreement in found:
        numbers = [f"item {number}" for number, item in enumerate(agreement["items"], start=1)
                   if room.is_incomplete(item)]
        if numbers:
            asked.append((agreement["doc"], agreement["what"] or "no description", numbers))
    return asked


def left_out_line(entry: dict, found: dict[str, dict]) -> str:
    agreement = found[entry["handle"]]
    reasons = []
    if entry["questions"]:
        named = "; ".join(f"question {q}, {heading_of(q)}" for q in entry["questions"])
        reasons.append(f"tagged for {named}, and not cited there after one request to the writer")
    if entry.get("unfigured"):
        reasons.append(f"cited in {' and '.join(f'question {q}' for q in entry['unfigured'])} without its figures")
    why = "; ".join(reasons) or "cited in no section of the report"
    return f"- {entry['handle']} {agreement['doc']}: {why}. {flat(agreement['paragraph'] or '')}"


def appendix(found: list[dict], left_out: list[dict]) -> tuple[str, list[tuple[str, str]]]:
    """The appendix and every placed item line with its item's id: per agreement in document
    order its paragraph, every item as one numbered line with its citation, and the evidence of
    its anchored items; then the agreements left out of the report; then the documents to request."""
    parts = [f"## {AGREEMENTS_HEADING}", ""]
    placed: list[tuple[str, str]] = []
    for agreement in found:
        parts += [f"### {agreement['handle']} {agreement['doc']}", "", flat(agreement["paragraph"] or ""), ""]
        lines = [(item["id"], room.placed_line(item)) for item in agreement["items"]]
        placed += lines
        parts += room.numbered_lines([line for _, line in lines]) or ["No term was listed for this agreement."]
        parts.append("")
        evidence = [f'- {item["anchor"]} | "{flat(item.get("quote") or "")}" | {room.citation(item)}'
                    for item in agreement["items"] if room.anchored(item)]
        if evidence:
            parts += [f"{EVIDENCE_HEADING}:", ""] + evidence + [""]
    by_handle = {agreement["handle"]: agreement for agreement in found}
    parts += [f"## {LEFT_OUT_HEADING}", ""]
    parts += [left_out_line(entry, by_handle) for entry in left_out] or ["Every agreement is cited in the report."]
    parts.append("")
    asked = appendix_requests(found)
    parts += [f"## {REQUEST_HEADING}", ""]
    parts += [f"- {doc}: {what.rstrip('.')}. A complete and signed copy, with what it relies on "
              f"({', '.join(where)})." for doc, what, where in asked] or \
        ["No document in the room is marked as an incomplete copy."]
    return "\n".join(parts).rstrip("\n") + "\n", placed


def report(questions: list[int], sections: dict[int, list[list[dict]]], line: str | None,
           material: list[list[dict]] | None, docs: dict[str, str] | None = None) -> str:
    """report.md: the summary, then the opening section where one was written, then the sections,
    then ## Notes with the endnotes the body used."""
    notes = Endnotes(docs or {})
    parts: list[str] = []
    if material is not None:
        parts += [f"## {SUMMARY_HEADING}", ""]
        if line:
            parts += [line, ""]
        parts += [" ".join(short(sentence, notes) for sentence in paragraph) for paragraph in material if paragraph]
        parts.append("")
    if sections.get(BASE):
        parts += [f"## {BASE_HEADING}", "", section_text(sections[BASE], BASE, notes), ""]
    for question in questions:
        parts += [f"## {heading_of(question)}", "", section_text(sections[question], question, notes), ""]
    if notes.numbers:
        parts += [f"## {NOTES_HEADING}", "", *notes.lines(), ""]
    return "\n".join(parts).rstrip("\n") + "\n"


# ---------------------------------------------------------------- the build


def left_out_entries(found: list[dict], records: dict[int, dict], cited_anywhere: set[str]) -> list[dict]:
    """Each agreement the report leaves out, in document order: the questions it is tagged for and
    not cited in, or none where no section cites it at all."""
    entries = []
    for agreement in found:
        handle = agreement["handle"]
        missed = [question for question, record in records.items() if handle in record["left_out"]]
        bare = [question for question, record in records.items() if handle in record["unfigured"]]
        if missed or bare or handle not in cited_anywhere:
            entries.append({"handle": handle, "doc": agreement["doc"], "questions": missed, "unfigured": bare})
    return entries


def coverage_losses(found: list[dict], records: dict[int, dict], cited_anywhere: set[str],
                    left_out: list[dict]) -> list[str]:
    """The agreements neither cited nor left out, the tagged ones neither cited in their section
    nor left out for it, and the tagged ones with figures in a figure question neither figured in
    its section nor left out for it."""
    listed = {entry["handle"]: set(entry["questions"]) for entry in left_out}
    bare = {entry["handle"]: set(entry.get("unfigured") or []) for entry in left_out}
    lost = []
    for agreement in found:
        handle = agreement["handle"]
        if handle not in cited_anywhere and handle not in listed:
            lost.append(handle)
        for question, record in records.items():
            if question not in COVERED_QUESTIONS or question not in agreement["questions"]:
                continue
            if handle not in record["cited"] and question not in listed.get(handle, set()):
                lost.append(f"{handle} question {question}")
            elif question in FIGURE_QUESTIONS and wanted_figures(agreement, found) and handle in record["cited"] \
                    and handle not in record["figured"] and question not in bare.get(handle, set()):
                lost.append(f"{handle} question {question} figures")
    return lost


def build(notes_dir: Path, room_dir: Path, run_dir: Path, gateway, ledger, phase: int, model: str,
          writer_model: str, questions: list[int], docs: list[str] | None, workers: int,
          estimates: dict) -> dict:
    """The three levels over a risknotes out_dir: writes report.md, appendix.md and room.json
    under run_dir and returns the record. Raises room.LostItems after writing them where the
    counter finds an item or an agreement lost."""
    notes = load(notes_dir, docs)
    items, _, texts, lines_of, fixes = room.prepare(notes, room_dir)
    found = agreements(notes, items)
    for agreement in found:
        agreement["names"] = defined_names("\n".join(lines_of.get(agreement["doc"]) or []))
    index = Room(found, texts, lines_of)
    replies = run_dir / "replies"
    run_dir.mkdir(parents=True, exist_ok=True)
    paragraph_usage, writer_usage = LockedUsage(), LockedUsage()
    asked = to_ask(found, run_dir)
    tokens_in, tokens_out = paragraph_estimate(asked, gateway, model)
    if asked:
        with ledger.batch(f"{room_dir.name}-paragraphs", phase, model, tokens_in, tokens_out) as batch:
            paragraph_record = write_paragraphs(found, run_dir, gateway, model, paragraph_usage, batch, workers)
    else:
        paragraph_record = write_paragraphs(found, run_dir, gateway, model, paragraph_usage, None, workers)
    sections: dict[int, list[list[dict]]] = {}
    records: dict[int, dict] = {}
    line, material, top, gap, base = None, None, None, None, None
    tokens_in, tokens_out, _ = writer_estimate(found, questions, gateway, writer_model)
    with ledger.batch(f"{room_dir.name}-levels", phase, writer_model, tokens_in, tokens_out) as batch:
        with ThreadPoolExecutor(max_workers=max(1, len(questions))) as pool:
            written = list(pool.map(lambda q: write_section(q, found, index, gateway, writer_model, writer_usage,
                                                            batch, replies), questions))
        for question, (paragraphs, record) in zip(questions, written):
            sections[question] = paragraphs
            records[question] = record
        if sorted(questions) == list(range(1, len(QUESTIONS) + 1)):
            line, material, top = recommend(sections, index, gateway, writer_model, writer_usage, batch, replies)
            opening, base = write_base(found, index, gateway, writer_model, writer_usage, batch, replies)
            if opening:
                sections[BASE] = opening
            gap = fill_gaps(sections, found, index, gateway, writer_model, writer_usage, batch, replies,
                            unfigured_blocks(questions, records, found, index))
            for question in map(int, gap["added"]):
                tagged = records[question]["tagged"]
                close_record(question, records[question], sections[question],
                             section_wanted(question, tagged, found, index))
    cited_anywhere = set().union(*(set(record["cited"]) for record in records.values())) if records else set()
    if top:
        cited_anywhere |= set(top["cited"])
    if base:
        cited_anywhere |= set(base["cited"])
    left_out = left_out_entries(found, records, cited_anywhere)
    body = report(questions, sections, line, material, {a["handle"]: a["doc"] for a in found})
    extra, placed = appendix(found, left_out)
    steps: dict[str, dict[str, list[str]]] = {}
    steps["place"] = room.placement_losses({item["id"]: item for item in items}, placed)
    cut = room.quote_losses(items, lines_of)
    if cut:
        steps["quotes"] = {"cut": cut}
    lost_agreements = coverage_losses(found, records, cited_anywhere, left_out)
    if lost_agreements:
        steps["coverage"] = {"missing": lost_agreements}
    steps = {step: kinds for step, kinds in steps.items() if kinds}
    lost = sum(len(ids) for kinds in steps.values() for ids in kinds.values())
    (run_dir / "report.md").write_text(body, encoding="utf-8")
    (run_dir / APPENDIX).write_text(extra, encoding="utf-8")
    all_records = list(records.values()) + ([top] if top else [])
    usage = {"paragraphs": paragraph_usage.record(), "writer": writer_usage.record()}
    record = {
        "model": model,
        "writer_model": writer_model,
        "notes": str(notes_dir),
        "documents": len(notes),
        "items": len(items),
        "questions": questions,
        "paragraphs": {agreement["doc"]: {"handle": agreement["handle"], "paragraph": agreement["paragraph"],
                                          "questions": agreement["questions"], "source": agreement["source"],
                                          "names": [list(pair) for pair in agreement["names"]]}
                       for agreement in found},
        "tags": {str(question): [agreement["handle"] for agreement in found if question in agreement["questions"]]
                 for question in range(1, len(QUESTIONS) + 1)},
        "level_1": paragraph_record,
        "sections": {str(question): record for question, record in records.items()},
        "level_3": top,
        "gap": gap,
        "base": base,
        "recommendation": bool(top and top["recommendation"]),
        "left_out": left_out,
        "failures": {"paragraphs_failed": paragraph_record["failed"],
                     "uncited": sum(found_record["uncited"] for found_record in all_records),
                     "citation_failed": sum(found_record["citation_failed"] for found_record in all_records),
                     "kept_failing": sum(found_record["kept_failing"] for found_record in all_records),
                     "handles_in_prose": sum(found_record["handles_in_prose"] for found_record in all_records),
                     "writer_failed": sum(1 for found_record in records.values() if found_record["writer_failed"]),
                     "merge_failed": sum(1 for found_record in records.values() if found_record["merge_failed"])},
        "fixed_by_code": fixes,
        "counter": {"items": len(items), "placed_appendix": len(placed), "agreements": len(found),
                    "cited": len(cited_anywhere), "left_out": len(left_out), "lost": lost, "steps": steps},
        "requests": [doc for doc, _, _ in appendix_requests(found)],
        "estimates": estimates,
        "usage": usage,
        "calls": usage["paragraphs"]["calls"] + usage["writer"]["calls"],
        "dollars": round(usage["paragraphs"]["dollars"] + usage["writer"]["dollars"], 6),
        "report_tokens": estimate_tokens(body),
        "appendix_tokens": estimate_tokens(extra),
    }
    (run_dir / "room.json").write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for step, kinds in steps.items():
        for kind, ids in kinds.items():
            raise room.LostItems(step, ids, room.LOSS_WORDS.get(kind, "lost"))
    return record


# ---------------------------------------------------------------- the estimate


def paragraph_estimate(asked: list[dict], gateway, model: str) -> tuple[int, int]:
    """The tokens in and out of the paragraph calls, their prompts counted where the route counts."""
    tokens_in = sum(room.prompt_count(gateway, model, PARAGRAPH_SYSTEM, paragraph_user(agreement))
                    for agreement in asked)
    return tokens_in, PARAGRAPH_OUTPUT_TOKENS * len(asked)


def placeholder(agreement: dict) -> str:
    """The paragraph a writer prompt is sized with before the paragraph is written."""
    return agreement["paragraph"] or "word " * math.ceil(PARAGRAPH_TOKENS * 4 / 5)


def writer_estimate(found: list[dict], questions: list[int], gateway, model: str) -> tuple[int, int, int]:
    """The tokens in, tokens out and calls of level 2 and level 3: each question's writer groups
    counted where the route counts, a merge where there are groups, one cite, one repair and one
    cover call, and where all five questions run the recommendation with its fix call, and the gap
    call and the base call, each with its cite and repair calls."""
    tokens_in = tokens_out = calls = 0
    for question in questions:
        tagged = [agreement["handle"] for agreement in found if question in agreement["questions"]]
        blocks = [(agreement["handle"], agreement_block(agreement, placeholder(agreement))) for agreement in found]
        groups = writer_groups(question, tagged, blocks, gateway, model)
        tokens_in += sum(tokens for _, tokens in groups)
        calls += len(groups)
        if len(groups) > 1:
            tokens_in += len(groups) * SECTION_TOKENS + estimate_tokens(MERGE_SYSTEM)
            calls += 1
        tokens_out += (len(groups) + (len(groups) > 1)) * WRITER_OUTPUT_TOKENS
        tokens_in += 3 * FIX_INPUT_TOKENS
        tokens_out += 3 * FIX_OUTPUT_TOKENS
        calls += 3
    if sorted(questions) == list(range(1, len(QUESTIONS) + 1)):
        tokens_in += estimate_tokens(RECOMMEND_SYSTEM) + len(QUESTIONS) * SECTION_TOKENS + FIX_INPUT_TOKENS
        tokens_out += RECOMMEND_OUTPUT_TOKENS + FIX_OUTPUT_TOKENS
        calls += 2
        block_tokens = sum(estimate_tokens(agreement_block(agreement, placeholder(agreement))) + 1 for agreement in found)
        tokens_in += gap_estimate(block_tokens) + base_estimate(block_tokens)
        tokens_out += 2 * (WRITER_OUTPUT_TOKENS + 2 * FIX_OUTPUT_TOKENS)
        calls += 6
    return tokens_in, tokens_out, calls


def gap_estimate(blocks: int) -> int:
    """The tokens in of the gap call and its cite and repair calls, given its agreement blocks' tokens."""
    return estimate_tokens(GAP_SYSTEM) + len(QUESTIONS) * SECTION_TOKENS + blocks + 2 * FIX_INPUT_TOKENS


def base_estimate(blocks: int) -> int:
    """The tokens in of the base call and its cite and repair calls, given its agreement blocks' tokens."""
    return estimate_tokens(BASE_SYSTEM) + blocks + 2 * FIX_INPUT_TOKENS


def fresh_writer_estimate(documents: int, questions: list[int]) -> tuple[int, int, int]:
    """The level 2 and 3 estimate of a room with no notes yet: each document's block a handle, a
    document name of FRESH_NAME characters and a paragraph of PARAGRAPH_TOKENS, at
    risknotes.INPUT_FACTOR."""
    block = agreement_block({"handle": "A00", "doc": "x" * FRESH_NAME, "paragraph": None},
                            placeholder({"paragraph": None}))
    whole = math.ceil((estimate_tokens(WRITER_SYSTEM) + documents * (estimate_tokens(block) + 1))
                      * risknotes.INPUT_FACTOR)
    groups = max(1, math.ceil(whole / GROUP_BUDGET))
    tokens_in = tokens_out = calls = 0
    for _ in questions:
        tokens_in += whole + (groups * SECTION_TOKENS if groups > 1 else 0) + 3 * FIX_INPUT_TOKENS
        calls += groups + (groups > 1) + 3
        tokens_out += (groups + (groups > 1)) * WRITER_OUTPUT_TOKENS + 3 * FIX_OUTPUT_TOKENS
    if sorted(questions) == list(range(1, len(QUESTIONS) + 1)):
        tokens_in += len(QUESTIONS) * SECTION_TOKENS + FIX_INPUT_TOKENS
        tokens_out += RECOMMEND_OUTPUT_TOKENS + FIX_OUTPUT_TOKENS
        calls += 2
        block_tokens = documents * (estimate_tokens(block) + 1)
        tokens_in += math.ceil((gap_estimate(block_tokens) + base_estimate(block_tokens)) * risknotes.INPUT_FACTOR)
        tokens_out += 2 * (WRITER_OUTPUT_TOKENS + 2 * FIX_OUTPUT_TOKENS)
        calls += 6
    return tokens_in, tokens_out, calls


def estimate_run(room_dir: Path, run_dir: Path, notes_dir: Path, docs: list[str] | None, to_note: list[str],
                 gateway, model: str, writer_model: str, questions: list[int]) -> dict:
    """The calls, tokens and dollars of a run still to make. With documents to_note, those notes
    are counted the way risknotes counts them, with the paragraph a fresh note writes, and the
    writer is estimated for a room of len(docs) documents with no notes yet. With none, the
    notes in notes_dir (docs only, where given) are read, and the paragraph calls they still
    need and the writer are counted on them."""
    if to_note:
        notes_in, notes_out, notes_calls = risknotes.estimate(room_dir, to_note, gateway, model)
        notes_out += NOTES_PARAGRAPH_TOKENS * len(to_note)
        para_in = para_out = para_calls = 0
        documents = len(docs) if docs else len(to_note)
        write_in, write_out, write_calls = fresh_writer_estimate(documents, questions)
    else:
        notes = load(notes_dir, docs)
        items, _, _, _, _ = room.prepare(notes, room_dir)
        found = agreements(notes, items)
        for agreement in found:
            given = note_paragraph(agreement["note"]) or saved_paragraph(run_dir, agreement["doc"])
            if given:
                agreement.update(given)
        asked = to_ask(found, run_dir)
        notes_in = notes_out = notes_calls = 0
        para_in, para_out = paragraph_estimate(asked, gateway, model)
        para_calls = len(asked)
        write_in, write_out, write_calls = writer_estimate(found, questions, gateway, writer_model)
        documents = len(notes)
    first = price(model, notes_in + para_in, notes_out + para_out)
    second = price(writer_model, write_in, write_out)
    return {"notes": {"calls": notes_calls, "tokens_in": notes_in, "tokens_out": notes_out},
            "paragraphs": {"calls": para_calls, "tokens_in": para_in, "tokens_out": para_out},
            "writer": {"calls": write_calls, "tokens_in": write_in, "tokens_out": write_out},
            "documents": documents,
            "notes_dollars": round(first, 6),
            "writer_dollars": round(second, 6),
            "dollars": round(first + second, 6)}


# ---------------------------------------------------------------- the room as text


def text_name(relative: str) -> str:
    """The name a document of the room has as text: its own where risknotes reads its format,
    else its name with .txt after it."""
    return relative if Path(relative).suffix.lower() in TEXT_SUFFIXES else f"{relative}.txt"


def text_of(path: Path, relative: str) -> str:
    """A document as text: every section ingest's reader gives it, in order, one block each,
    blocks separated by a blank line. Raises ingest.UnreadableFile where the reader fails."""
    try:
        sections, _, _ = ingest.read_document(path, relative)
    except Exception as exc:
        raise ingest.UnreadableFile(f"{relative}: {type(exc).__name__}: {exc}") from exc
    return "\n\n".join(section.text.strip("\n") for section in sections if section.text.strip()) + "\n"


def text_room(room_dir: Path, out_dir: Path) -> list[str]:
    """Writes the room's documents under out_dir as the text risknotes and the levels read, and
    returns their names, sorted. The documents are rlm.key.room_documents', in any folder of the
    room. A text or markdown document is read by ingest's reader, so a file it cannot read stops
    here too, and is copied byte for byte under its own path; any other is written as text_of it
    under text_name. A document already written is not read again, so a run started again reads
    nothing twice. Raises ingest.UnreadableFile naming the first file a reader cannot read."""
    room_dir, out_dir = Path(room_dir), Path(out_dir)
    names = []
    for relative in sorted(room_documents(room_dir).values()):
        source = room_dir / relative
        name = text_name(relative)
        target = out_dir / name
        names.append(name)
        if target.is_file():
            continue
        if name == relative:
            text_of(source, relative)
            data = source.read_bytes()
        else:
            data = text_of(source, relative).encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        aside = target.with_name(target.name + ".part")
        aside.write_bytes(data)
        aside.replace(target)
    return sorted(names)


def write_sections(text_dir: Path, docs: list[str], run_dir: Path) -> int:
    """Writes run_dir/sections.jsonl from the room as text: every section ingest's text reader
    gives each document of docs, with the anchors the citations of the report resolve to, so the
    page opens a cited document. Returns the sections written."""
    records = []
    for doc in docs:
        sections, _, _ = ingest.read_document(Path(text_dir) / doc, doc)
        records += [to_record(section) for section in sections]
    records.sort(key=lambda record: (record["doc"], record["ordinal"]))
    ingest.write_records(run_dir, records)
    return len(records)


def noted(notes_dir: Path, docs: list[str]) -> list[str]:
    """The documents of docs whose note is in notes_dir."""
    return [doc for doc in docs if (Path(notes_dir) / note_name(doc)).is_file()]


# ---------------------------------------------------------------- the command


def parse_questions(text: str | None) -> list[int] | None:
    if not text:
        return list(range(1, len(QUESTIONS) + 1))
    found = []
    for part in text.split(","):
        part = part.strip()
        if not part.isdigit() or not 1 <= int(part) <= len(QUESTIONS):
            return None
        if int(part) not in found:
            found.append(int(part))
    return sorted(found)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m rlm.levels")
    parser.add_argument("room")
    parser.add_argument("run_dir")
    parser.add_argument("--from-notes")
    parser.add_argument("--docs", nargs="+")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--writer-model", default=WRITER_MODEL)
    parser.add_argument("--questions")
    parser.add_argument("--notes-effort", default=risknotes.DEFAULT_EFFORT)
    parser.add_argument("--phase", type=int, default=PHASE)
    parser.add_argument("--workers", type=int, default=risknotes.WORKERS)
    parser.add_argument("--yes", action="store_true")
    return parser.parse_args(argv)


def dollars(model: str, tokens_in: int, tokens_out: int) -> str:
    return f"${price(model, tokens_in, tokens_out):.4f} on {model} (${api_price(model, tokens_in, tokens_out):.4f} at its API price)"


def main(argv: list[str], gateway: Gateway | None = None, ledger=None) -> int:
    """Runs the three levels from the command line: the estimate, then with --yes the notes where
    none are given, the paragraphs, the sections and the recommendation. Exits 1 where the counter
    finds anything lost, naming the step."""
    args = parse_args(argv)
    if args.phase not in PHASE_CAPS:
        print(f"no such phase in the caps: {args.phase}")
        return 2
    for model in (args.model, args.writer_model):
        if not priced(model):
            print(f"no such model in the price table: {model}")
            return 2
    questions = parse_questions(args.questions)
    if questions is None:
        print(f"--questions takes numbers from 1 to {len(QUESTIONS)}, separated by commas")
        return 2
    room_dir, run_dir = Path(args.room), Path(args.run_dir)
    if gateway is None:
        gateway = Gateway()
    if args.from_notes:
        notes_dir = Path(args.from_notes)
        found = estimate_run(room_dir, run_dir, notes_dir, args.docs, [], gateway, args.model, args.writer_model,
                             questions)
    else:
        notes_dir = run_dir / "notes"
        docs = args.docs or room.room_docs(room_dir)
        missing = [doc for doc in docs if not (room_dir / doc).is_file()]
        if missing:
            print("not in the room: " + ", ".join(missing))
            return 2
        found = estimate_run(room_dir, run_dir, notes_dir, docs, docs, gateway, args.model, args.writer_model,
                             questions)
    notes_calls, notes_in, notes_out = (found["notes"][key] for key in ("calls", "tokens_in", "tokens_out"))
    para_calls, para_in, para_out = (found["paragraphs"][key] for key in ("calls", "tokens_in", "tokens_out"))
    write_calls, write_in, write_out = (found["writer"][key] for key in ("calls", "tokens_in", "tokens_out"))
    documents = found["documents"]
    first = price(args.model, notes_in + para_in, notes_out + para_out)
    second = price(args.writer_model, write_in, write_out)
    estimates = {key: found[key] for key in ("notes", "paragraphs", "writer", "dollars")}
    print(f"estimate: {documents} documents, questions {','.join(map(str, questions))}, "
          f"{notes_calls + para_calls + write_calls} calls; notes {notes_calls} calls and paragraphs {para_calls} "
          f"calls, {notes_in + para_in} tokens in, {notes_out + para_out} tokens out, "
          f"{dollars(args.model, notes_in + para_in, notes_out + para_out)}; sections"
          f"{' and recommendation' if len(questions) == len(QUESTIONS) else ''} {write_calls} calls, "
          f"{write_in} tokens in, {write_out} tokens out, {dollars(args.writer_model, write_in, write_out)}; "
          f"total ${first + second:.4f}, phase {args.phase}")
    if not args.yes:
        print("nothing sent; add --yes to run")
        return 0
    if ledger is None:
        ledger = Ledger(Path(__file__).resolve().parents[2] / "LEDGER.md")
    try:
        if not args.from_notes:
            risknotes.run(room_dir, notes_dir, docs, gateway, ledger, args.phase, args.model,
                          args.notes_effort, args.workers)
        record = build(notes_dir, room_dir, run_dir, gateway, ledger, args.phase, args.model, args.writer_model,
                       questions, args.docs, args.workers, estimates)
    except CapExceeded as exc:
        print(f"refused: {exc}")
        return 1
    except room.ReplyCapTooSmall as exc:
        print(f"refused before sending: {exc}")
        return 1
    except room.LostItems as exc:
        print(f"stopped, items lost: {exc}. The report is written in {run_dir}; room.json names every loss.")
        return 1
    failures = record["failures"]
    print(f"{record['documents']} documents, {record['items']} items, questions "
          f"{','.join(map(str, questions))}: cited {record['counter']['cited']} agreements, left out "
          f"{record['counter']['left_out']}, uncited sentences {failures['uncited']}, kept failing "
          f"{failures['kept_failing']}, paragraphs failed {failures['paragraphs_failed']}; nothing lost; "
          f"{record['calls']} calls, ${record['dollars']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
