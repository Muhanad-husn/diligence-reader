"""The three levels built end to end over the saved notes of two real rooms, with a fake model.

Free: the gateway is a fake and the saved notes, rooms and keys are read and never written.
Skipped where they are absent. The fake writes a paragraph per agreement from its first term's
finding and tags it by its items' kinds, writes a section from the paragraphs, citing by handle, that skips every fourth tagged agreement it is given and puts a
wrong number in one sentence, covers only every other agreement it is sent back, and repairs a
sentence by taking its numbers out. So the re-ask, the repair and the Left out paths all run at
full size, and the counter reads every item.
"""

import json
import re
import threading
import time
from pathlib import Path

import pytest

from rlm import levels, room
from rlm.gateway import Completion
from rlm.risknotes import collapse, read_lines
from rlm.verify import strip_citations
from test_phase8_command import write_ledger

ROOMS = [
    pytest.param(Path("D:/RLM/runs/unseen-1/run/notes"), Path("D:/RLM/runs/unseen-1/room"),
                 Path("C:/Users/mou97/sealed-160/keyspan/keyspan-key.json"), id="keyspan"),
    pytest.param(Path("D:/RLM/runs/sealed-170/room-haiku/notes"), Path("D:/RLM/runs/sealed-170/room"),
                 Path("C:/Users/mou97/sealed-160/meadowbrook/meadowbrook-key.json"), id="meadowbrook"),
]

TIMEOUT_SECONDS = 900

# The most bytes a replayed report.md may run to with short citations: about 45 KB on KeySpan and
# 41 KB on Meadowbrook, from 60 KB and 53 KB with the full citations.
SIZE_LIMIT = 50_000

KIND_TAGS = (("change of control", 1), ("debt", 2), ("indemn", 3), ("guarant", 3), ("compet", 4),
             ("employment", 4), ("incomplete copy", 5))


def blocks_of(user: str) -> dict[str, str]:
    """The paragraph under each handle of a writer or cover prompt."""
    found: dict[str, str] = {}
    current = None
    for line in user.splitlines():
        head = re.match(r"^(A\d+) \| ", line)
        if head:
            current = head.group(1)
            found[current] = ""
            continue
        if current is not None and line.startswith("Paragraph: "):
            found[current] = line[len("Paragraph: "):]
    return found


def sentences(handles, blocks) -> list[str]:
    """One sentence per handle: its paragraph, brackets made round, cited by the handle alone."""
    found = []
    for handle in handles:
        words = (blocks.get(handle) or "This agreement bears on the question").rstrip(" .")
        found.append(f"{words.replace('[', '(').replace(']', ')')} [{handle}].")
    return found


def first_finding(user: str) -> str:
    """The finding of the first term a paragraph prompt lists, its amount cut."""
    match = re.search(r"^(?:L\d+ to L\d+|No line) \[[^\]]*\] (.*) \(amount: .*\)$", user, re.M)
    return match.group(1).rstrip(" .") if match else "no term is listed"


class ReplayGateway:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.wrong = False

    def count_tokens(self, model, system, messages):
        return None

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
        system, user = messages[0]["content"], messages[-1]["content"]
        with self.lock:
            self.calls.append({"system": system, "chars": len(user), "max_tokens": max_tokens})
        if system == levels.PARAGRAPH_SYSTEM:
            lowered = user.lower()
            tags = sorted({tag for word, tag in KIND_TAGS if word in lowered})
            doc = re.search(r"^Contract: (.+)$", user, re.M).group(1)
            text = _json({"paragraph": f"In {doc}, {first_finding(user)}.", "questions": tags})
        elif system == levels.WRITER_SYSTEM:
            tagged = re.findall(r"A\d+", re.search(r"^Agreements tagged for this question[^:]*: (.*)$",
                                                   user, re.M).group(1))
            keep = [handle for place, handle in enumerate(tagged) if place % 4 != 3]
            found = sentences(keep, blocks_of(user))
            with self.lock:
                if not self.wrong and keep:
                    self.wrong = True
                    found.append(f"The buyer pays 987654321 dollars at closing [{keep[0]}].")
            text = " ".join(found)
        elif system == levels.MERGE_SYSTEM:
            text = "\n\n".join(part.strip() for part in re.split(r"^Draft \d+:$", user, flags=re.M)[1:])
        elif system == levels.COVER_SYSTEM:
            handles = list(blocks_of(user))
            text = " ".join(sentences(handles[::2], blocks_of(user)))
        elif system in (getattr(levels, "GAP_SYSTEM", None), getattr(levels, "BASE_SYSTEM", None)):
            text = "NONE"
        elif system in (levels.CITE_SYSTEM, levels.REPAIR_SYSTEM):
            fix = (lambda t: t) if system == levels.CITE_SYSTEM else \
                (lambda t: re.sub(r"\$?\d[\d,.]*\d|\$?\d", "", t))
            text = _json({"fixes": [{"n": int(n), "text": fix(t)}
                                    for n, t in re.findall(r"^(\d+)\. Sentence: (.*)$", user, re.M)]})
        else:
            first = re.search(r"\[(A\d+)(?: L\d+)?\]", user)
            text = _json({"recommendation": "Hold back part of the price until the lenders waive.",
                          "most_material": f"The most material issue is the bank facility [{first.group(1)}]."
                          if first else ""})
        return Completion(text=text, tokens_in=1000, tokens_out=100, seconds=0.0, model=model)


def _json(value) -> str:
    return json.dumps(value)


def hit(match: dict, text: str) -> bool:
    return all(term in text for term in match["all"]) and (not match["any"] or any(term in text for term in match["any"]))


@pytest.mark.parametrize("notes_dir,room_dir,key_path", ROOMS)
def test_a_full_room_in_three_levels_loses_nothing(notes_dir, room_dir, key_path, tmp_path):
    if not notes_dir.is_dir() or not room_dir.is_dir() or not key_path.is_file():
        pytest.skip("the saved notes, room or key are not on this machine")
    run_dir = tmp_path / "run"
    gateway = ReplayGateway()
    outcome = {}

    def build():
        try:
            outcome["code"] = levels.main(
                [str(room_dir), str(run_dir), "--from-notes", str(notes_dir), "--model",
                 "anthropic/claude-haiku-5-5", "--yes"],
                gateway=gateway, ledger=write_ledger(tmp_path / "LEDGER.md"))
        except BaseException as exc:  # carried to the test thread
            outcome["error"] = exc

    started = time.monotonic()
    worker = threading.Thread(target=build, daemon=True)
    worker.start()
    worker.join(TIMEOUT_SECONDS)
    assert not worker.is_alive(), f"the replay ran past {TIMEOUT_SECONDS} seconds"
    if "error" in outcome:
        raise outcome["error"]
    assert outcome["code"] == 0
    seconds = time.monotonic() - started

    record = json.loads((run_dir / "room.json").read_text(encoding="utf-8"))
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    extra = (run_dir / "appendix.md").read_text(encoding="utf-8")
    notes = room.load_notes(notes_dir)
    items = [(note["doc"], found) for note in notes for found in note.get("items") or []]

    assert record["counter"]["lost"] == 0
    assert record["counter"]["items"] == record["counter"]["placed_appendix"] == len(items)

    # Every note item is one numbered line of the appendix, its finding's words whole once the
    # citations code puts before each full stop are read out.
    def words(text: str) -> str:
        return " ".join(re.sub(r"[.!?]", " ", strip_citations(text)).split())

    numbered = words("\n".join(line for line in extra.splitlines() if re.match(r"^\d+\. ", line)))
    for doc, found in items:
        assert words(room.finding_text(found)) in numbered, (doc, found.get("line"))

    # Every anchored item's whole quote stands in the appendix's evidence.
    for note in notes:
        lines = read_lines(room_dir / note["doc"])
        for found in note.get("items") or []:
            if found.get("anchor") and not found.get("unanchored"):
                quote = collapse(" ".join(lines[found["line"] - 1:found["end_line"]]))
                assert f'"{quote}"' in extra, (note["doc"], found["line"])

    # Every tagged agreement is cited in its section or listed under Left out.
    left = {(entry["handle"], question) for entry in record["left_out"] for question in entry["questions"]}
    tagged = 0
    for doc, paragraph in record["paragraphs"].items():
        for question in paragraph["questions"]:
            if question > 4:
                continue
            tagged += 1
            assert paragraph["handle"] in record["sections"][str(question)]["cited"] or \
                (paragraph["handle"], question) in left, (doc, question)
    reasked = sum(len(found["coverage_reasked"]) for found in record["sections"].values())
    assert reasked > 0 and record["left_out"]
    # Every tagged agreement with figures in questions 1 and 2 is figured or listed for it.
    figure_reasked = sum(len(record["sections"][q]["figure_reasked"]) for q in ("1", "2"))
    bare = {(entry["handle"], question) for entry in record["left_out"] for question in entry["unfigured"]}
    for q in ("1", "2"):
        for handle in record["sections"][q]["unfigured"]:
            assert (handle, int(q)) in bare, (handle, q)
    assert figure_reasked > 0
    assert sum(found["repaired"] for found in record["sections"].values()) > 0

    # Every key fact stands in the report or the appendix: its document cited, and its quote or
    # its match terms in the words.
    key = json.loads(key_path.read_text(encoding="utf-8"))
    both = report + "\n" + extra
    lowered = collapse(both).lower()
    body = collapse(report).lower()
    in_body = 0
    for fact in key:
        assert any(f"[{doc} |" in both for doc in fact["docs"]), fact["id"]
        quote = collapse(fact.get("quote") or "").lower()
        assert (quote and quote in lowered) or hit(fact["match"], lowered), fact["id"]
        if (quote and quote in body) or hit(fact["match"], body):
            in_body += 1

    # The report prints short citations only, one bracket per sentence; the appendix keeps the
    # full ones. At most one section per handle a sentence names, plus one per figure carrying
    # section, counted as handle sections in the bracket.
    from rlm.verify import narrative_blocks
    from rlm.write import body_lines, citations, split_sentences
    assert citations(report) == []
    # The body cites by endnote markers; put each back as its short bracket to count the sources.
    notes = {int(n): rest for n, rest in re.findall(r"^(\d+)\. (.+)$", report.partition("\n## Notes\n")[2], re.M)}
    def put(match):
        return "[" + "; ".join(notes[int(n)].replace(", lines ", " L", 1).replace(", ", ", L")
                               if ", lines " in notes[int(n)] else notes[int(n)].split(" ")[0]
                               for n in re.split(r",\s*", match.group(1))) + "]"
    report_short = re.sub(r"\[(\d+(?:,\s*\d+)*)\]", put, report.partition("\n## Notes\n")[0])
    assert len(report.encode("utf-8")) < SIZE_LIMIT, len(report.encode("utf-8"))
    most = 0
    for _, text in narrative_blocks(report_short):
        for line in body_lines(text):
            for sentence in split_sentences(line):
                count = 0
                for group in re.findall(r"\[(A\d+[^\[\]]*)\]", sentence):
                    for part in group.split(";"):
                        count += max(1, len(re.findall(r"\bL\d+\b", part)))
                most = max(most, count)
    assert 0 < most <= 6, most

    for call in gateway.calls:
        assert call["max_tokens"] == room.risknotes.MAX_TOKENS
    print(f"\n{key_path.stem}: {len(items)} items, {len(notes)} agreements, {tagged} tagged (questions 1 to 4), "
          f"re-asked {reasked}, figures re-asked {figure_reasked}, unfigured {len(bare)}, left out {len(record['left_out'])}, key facts {len(key)}: in the report "
          f"{in_body}, only in the appendix {len(key) - in_body}, calls {len(gateway.calls)}, "
          f"report {len(report.encode('utf-8'))} bytes, {seconds:.0f} s")
