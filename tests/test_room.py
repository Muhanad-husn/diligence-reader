"""The room step: risk notes in, one report out, with code placing every item.

Every test here is free: the gateway is a fake, the ledger a temporary file, and the real risk
notes and rooms under D:/RLM/runs are read and never written.

The rule the room keeps: code may repair or add, never delete. Every item handed to a step comes
out of it whole, and the counter checks that on every build.
"""

import json
import re
from pathlib import Path

import pytest

from rlm import risknotes, room
from rlm.gateway import Completion, NoReply
from rlm.ingest import read_document
from rlm.sections import to_record
from rlm.verify import check_citations, narrative_blocks, strip_citations, trailing_citations
from rlm.write import BREAKDOWN_HEADING, HEADINGS, LEFT_OUT_HEADING, body_lines, citations, is_cited, split_sentences
from test_phase8_command import write_ledger

REAL = [
    pytest.param(Path("D:/RLM/runs/mri/risknotes-medium"), Path("D:/RLM/runs/mri/room"), id="mri"),
    pytest.param(Path("D:/RLM/runs/sealed-170/risknotes-test3"), Path("D:/RLM/runs/sealed-170/room"),
                 id="sealed-170"),
]

HAIKU = "claude-code/claude-haiku-5-5"
BAD_SENTENCE = "The buyer must pay 987654321 dollars at closing."


def numbers_in(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"^(\d+)\. ", text, re.M)]


def repair_entries(user: str) -> list[tuple[int, str]]:
    """The numbered sentences of a repair prompt."""
    return [(int(n), text) for n, text in re.findall(r"^(\d+)\. Sentence: (.*)$", user, re.M)]


def no_numbers(text: str) -> str:
    return re.sub(r"\$?\d[\d,.]*\d|\$?\d", "", text)


def repair_reply(user: str, fix=no_numbers) -> str:
    """A repair answer that writes each sentence again with fix applied: by default every number
    taken out, so a sentence that failed on a number passes."""
    return json.dumps({"fixes": [{"n": n, "text": fix(text)} for n, text in repair_entries(user)]})


def step_of(system: str) -> str:
    return {room.RANK_SYSTEM: "rank", room.REPAIR_SYSTEM: "repair"}.get(system, "summary")


class FakeGateway:
    """Answers the rank call with a shuffled partial order holding a bad number and a repeat,
    the repair call with every sentence written again without its numbers, and the summary call
    with four executive sentences, one of them carrying a number no cited item holds, three on
    the most material issue, a recommendation and a calculation. counter, when given, counts a
    prompt; without it the route has no counter."""

    def __init__(self, counter=None, fail=(), fix=no_numbers):
        self.calls: list[dict] = []
        self.counter = counter
        self.counted: list[int] = []
        self.fail = set(fail)
        self.fix = fix

    def count_tokens(self, model, system, messages):
        if self.counter is None:
            return None
        found = self.counter(system, messages)
        self.counted.append(found)
        return found

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
        self.calls.append({"model": model, "messages": [dict(m) for m in messages], "effort": effort,
                           "redraw": redraw, "max_tokens": max_tokens})
        system = messages[0]["content"]
        user = messages[-1]["content"]
        step = step_of(system)
        if step in self.fail:
            raise NoReply("no reply", tokens_in=10, tokens_out=0, seconds=0.1)
        numbers = numbers_in(user)
        if step == "repair":
            text = repair_reply(user, self.fix)
        elif step == "rank":
            # Reversed, the first one left out, a repeat and a number no item carries.
            order = list(reversed(numbers))[:-1]
            if order:
                order.insert(1, order[0])
            order.append(99999)
            text = __import__("json").dumps({"order": order})
        else:
            first = numbers[:4] or [1]
            sentences = [{"text": BAD_SENTENCE, "items": [first[0]]}]
            sentences += [{"text": "This item is material to the buyer.", "items": [n]} for n in first[1:4]]
            text = __import__("json").dumps({
                "executive_summary": sentences,
                "most_material": [{"text": "This term binds the buyer after closing.", "items": [first[0]]}],
                "themes": [{"text": BAD_SENTENCE, "items": [first[0]]}]
                + [{"text": "These terms bind the buyer after closing.", "items": first[1:3] or [first[0]]}],
                "recommendation": "Hold back $1,000,000 at signing.",
                "calculation": "",
            })
        return Completion(text=text, tokens_in=1000, tokens_out=100, seconds=0.5, model=model)


def real_count(factor=1.5):
    return lambda system, messages: int(
        (len(system) + sum(len(m["content"]) for m in messages)) / 4 * factor)


def room_sections(room_dir: Path, docs: list[str]) -> list[dict]:
    """The sections ingest gives the room's documents, read in memory."""
    found = []
    for doc in docs:
        sections, _, _ = read_document(room_dir / doc, doc)
        found += [to_record(section) for section in sections]
    return found


def build_from_notes(notes_dir: Path, room_dir: Path, run_dir: Path, gateway=None):
    ledger = write_ledger(run_dir.parent / "LEDGER.md")
    gateway = gateway or FakeGateway()
    code = room.main([str(room_dir), str(run_dir), "--from-notes", str(notes_dir), "--model", HAIKU,
                      "--yes"], gateway=gateway, ledger=ledger)
    assert code == 0
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    record = json.loads((run_dir / "room.json").read_text(encoding="utf-8"))
    return report, record, gateway


def all_items(notes_dir: Path) -> list[dict]:
    found = []
    for note in room.load_notes(notes_dir):
        for index, item in enumerate(note["items"]):
            found.append({**item, "doc": note["doc"], "id": room.item_id(note["doc"], index)})
    return found


def appendix(run_dir: Path) -> str:
    return (run_dir / "appendix.md").read_text(encoding="utf-8")


def section_text(report: str, heading: str) -> str:
    return dict(narrative_blocks(report)).get(heading, "")


def skip_absent(notes_dir: Path, room_dir: Path):
    if not notes_dir.is_dir() or not room_dir.is_dir():
        pytest.skip("the real risk notes or room are not on this machine")


def block(report: str, heading: str) -> str:
    return report.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


# ---------------------------------------------------------------- invariants over real notes


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_every_item_is_placed_exactly_once(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    extra = appendix(tmp_path / "run")
    items = all_items(notes_dir)
    placed = [found for section in ("findings", "further", "lesser") for found in record["placed"][section]]
    assert sorted(placed) == sorted(found["id"] for found in items)
    highs = sum(1 for found in items if str(found["tier"]).strip().lower() == "high")
    listed = len(re.findall(r"^\d+\. ", section_text(report, HEADINGS[1]), re.M))
    assert listed == len(record["placed"]["findings"]) == highs
    assert record["placed"]["findings"] + record["placed"]["further"] == record["ranked"]
    for heading in room.FURTHER_HEADING, HEADINGS[3]:
        assert section_text(report, heading) == ""
        listed += len(re.findall(r"^\d+\. ", section_text(extra, heading), re.M))
    assert listed == len(items)
    evidence = report.split("\n## Evidence\n", 1)[1] + extra.split("\n## Evidence\n", 1)[1]
    anchored = [found for found in items if not found["unanchored"]]
    assert len(re.findall(r"^- ", evidence, re.M)) == len(anchored)
    for found in anchored:
        assert found["anchor"] in evidence
    assert record["counter"]["lost"] == 0


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_sections_follow_the_report_format(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    extra = appendix(tmp_path / "run")
    headings = [line[3:] for line in report.splitlines() if line.startswith("## ")]
    assert headings == [HEADINGS[0], BREAKDOWN_HEADING, room.THEMES_HEADING, HEADINGS[1], HEADINGS[2],
                        room.REQUEST_HEADING, LEFT_OUT_HEADING, HEADINGS[5]]
    assert [line[3:] for line in extra.splitlines() if line.startswith("## ")] ==         [room.FURTHER_HEADING, HEADINGS[3], HEADINGS[5]]
    left_out = block(report, LEFT_OUT_HEADING)
    assert (f"{record['sections']['further']} further ranked findings and {record['sections']['lesser']} "
            "lesser issues are listed in appendix.md") in left_out


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_breakdown_counts_every_item_by_kind_and_tier(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    items = {found["id"]: found for found in all_items(notes_dir)}
    want: dict[str, list[int]] = {}
    for found in items.values():
        tier = str(found.get("tier") or "").strip().lower()
        place = {"high": 0, "medium": 1}.get(tier, 2)
        want.setdefault((found.get("kind") or "unnamed").strip().lower(), [0] * 3)[place] += 1
    rows = {}
    for line in block(report, BREAKDOWN_HEADING).splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == 5 and cells[1].isdigit():
            rows[cells[0].lower()] = [int(cell) for cell in cells[1:]]
    total = rows.pop("all")
    assert {kind: counts[:3] for kind, counts in rows.items()} == want
    assert all(counts[3] == sum(counts[:3]) for counts in rows.values())
    assert total[3] == record["items"]


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_themes_are_cited_and_the_summary_call_sees_the_breakdown(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, gateway = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    themes = section_text(report, room.THEMES_HEADING)
    assert themes.strip()
    assert "These terms bind the buyer after closing [" in themes
    summary_user = [call["messages"][-1]["content"] for call in gateway.calls
                    if call["messages"][0]["content"] == room.SUMMARY_SYSTEM][0]
    assert block(report, BREAKDOWN_HEADING).strip() in summary_user


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_every_sentence_is_cited_and_every_citation_resolves(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, _, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    docs = [note["doc"] for note in room.load_notes(notes_dir)]
    sections = room_sections(room_dir, docs)
    for whole in report, appendix(tmp_path / "run"):
        for _, text in narrative_blocks(whole):
            for line in body_lines(text):
                for sentence in split_sentences(line):
                    assert is_cited(sentence), sentence
        assert check_citations(whole, sections, [{"docs": docs}]) == []


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_a_summary_sentence_that_fails_the_number_check_is_repaired_not_replaced(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    summary = section_text(report, HEADINGS[0])
    assert "987654321" not in report
    assert "The buyer must pay dollars at closing [" in summary
    assert record["summary"]["repaired"] >= 1
    assert "replaced" not in record["summary"]


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_rank_reply_cannot_lose_or_repeat_a_high_or_medium_item(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    _, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    ranked = [found["id"] for found in all_items(notes_dir)
              if str(found["tier"]).strip().lower() in ("high", "medium")]
    assert sorted(record["ranked"]) == sorted(ranked)
    assert record["rank"]["left_out"] == record["rank"]["parts"]
    assert record["rank"]["repeated"] == record["rank"]["parts"]
    assert record["rank"]["unknown"] == record["rank"]["parts"]


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_every_prompt_stays_under_the_price_step(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    gateway = FakeGateway(counter=real_count())
    build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    for call in gateway.calls:
        system = call["messages"][0]["content"]
        assert real_count()(system, call["messages"][1:]) < 100_000
    assert all(call["redraw"] is False for call in gateway.calls)
    efforts = {step_of(call["messages"][0]["content"]): call["effort"] for call in gateway.calls}
    assert efforts["rank"] == "medium" and efforts["summary"] == "high"


# ---------------------------------------------------------------- small rooms


def text_room(tmp_path: Path) -> Path:
    room_dir = tmp_path / "room"
    room_dir.mkdir()
    for name, count in (("a.txt", 12), ("b.txt", 8)):
        lines = []
        for n in range(1, count + 1):
            lines += [f"Clause {n}. The company shall pay ${n},000 on a change of control.", ""]
        (room_dir / name).write_text("\n".join(lines), encoding="utf-8")
    return room_dir


def note(doc, *items, what="A loan agreement."):
    built = []
    for raw in items:
        line = raw.get("line")
        built.append({"line": line, "end_line": line, "tier": raw.get("tier", "high"),
                      "amount": raw.get("amount"), "kind": raw.get("kind", "Debt"),
                      "finding": raw.get("finding", f"Clause at line {line} binds the buyer."),
                      "anchor": None if raw.get("unanchored") else f"{doc}#l{line}",
                      "quote": "" if raw.get("unanchored") else raw.get(
                          "quote", f"Clause {(line + 1) // 2}. The company shall pay ${(line + 1) // 2},000 "
                                   "on a change of control."),
                      "unanchored": bool(raw.get("unanchored"))})
    return {"doc": doc, "what": what, "items": built, "unanchored": sum(i["unanchored"] for i in built),
            "error": None}


def write_notes(tmp_path: Path, notes: list[dict]) -> Path:
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()
    for found in notes:
        (notes_dir / f"{found['doc']}.json").write_text(json.dumps(found), encoding="utf-8")
    (notes_dir / "summary.json").write_text("{}", encoding="utf-8")
    return notes_dir


def test_highs_and_mediums_are_ranked_together_and_the_body_keeps_as_many_as_there_are_highs(tmp_path):
    # Fix 1: a medium is ranked with the highs in one call. The body keeps the top of that one
    # ranking, as many items as the room has highs; the rest follow in the appendix in rank
    # order, before the lows.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt",
             {"line": 1, "tier": "medium", "finding": "A medium term binds the buyer."},
             {"line": 3, "tier": "high"},
             {"line": 7, "tier": "low", "finding": "A low term binds the buyer."}),
        note("b.txt", {"line": 1, "tier": "Medium"}, {"line": 3, "tier": None}),
    ])
    report, record, gateway = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    rank_calls = [call for call in gateway.calls if step_of(call["messages"][0]["content"]) == "rank"]
    assert len(rank_calls) == 1
    assert "A medium term binds the buyer" in rank_calls[0]["messages"][-1]["content"]
    assert sorted(record["ranked"]) == sorted(
        [room.item_id("a.txt", 0), room.item_id("a.txt", 1), room.item_id("b.txt", 0)])
    assert record["placed"]["findings"] == record["ranked"][:1]
    assert record["placed"]["further"] == record["ranked"][1:]
    assert record["placed"]["lesser"] == [room.item_id("a.txt", 2), room.item_id("b.txt", 1)]
    extra = appendix(tmp_path / "run")
    assert "A medium term binds the buyer [a.txt | a.txt#l1]." in         section_text(report, HEADINGS[1]) + section_text(extra, room.FURTHER_HEADING)
    assert "A low term binds the buyer" not in report
    assert "A low term binds the buyer [a.txt | a.txt#l7]." in section_text(extra, HEADINGS[3])
    assert extra.index(f"## {room.FURTHER_HEADING}") < extra.index(f"## {HEADINGS[3]}")


def test_the_ranked_items_past_the_body_stand_whole_in_rank_order_in_the_appendix(tmp_path):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt",
             {"line": 1, "tier": "medium", "finding": "First medium term binds the buyer."},
             {"line": 3, "tier": "high", "finding": "First high term binds the buyer."},
             {"line": 5, "tier": "medium", "finding": "Second medium term binds the buyer."},
             {"line": 7, "tier": "high", "finding": "Second high term binds the buyer."},
             {"line": 9, "tier": "medium", "finding": "Third medium term binds the buyer."}),
    ])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", CitingGateway([]))
    # The rank answer keeps the given order: document order.
    assert record["placed"]["findings"] == [room.item_id("a.txt", 0), room.item_id("a.txt", 1)]
    assert record["placed"]["further"] == [room.item_id("a.txt", 2), room.item_id("a.txt", 3),
                                           room.item_id("a.txt", 4)]
    further = section_text(appendix(tmp_path / "run"), room.FURTHER_HEADING)
    assert further.strip().splitlines() == [
        "1. Second medium term binds the buyer [a.txt | a.txt#l5].",
        "2. Second high term binds the buyer [a.txt | a.txt#l7].",
        "3. Third medium term binds the buyer [a.txt | a.txt#l9]."]
    assert "Second medium term" not in section_text(report, HEADINGS[1])
    assert record["counter"]["lost"] == 0


def test_an_incomplete_copy_is_placed_by_its_tier_and_named_in_the_documents_to_request(tmp_path):
    # Fix 5: an incomplete copy item of high tier is a ranked finding in the report, and its
    # document is named once in the short list of documents to request from the seller.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt",
             {"line": 9, "tier": "high", "kind": "incomplete copy", "finding": "Schedule A is missing."},
             {"line": 11, "tier": "low", "kind": "incomplete copy", "finding": "The copy is unsigned."},
             {"line": 3, "tier": "high"}, what="The credit agreement."),
        note("b.txt", {"line": 1, "tier": "high"}),
    ])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    assert room.item_id("a.txt", 0) in record["placed"]["findings"]
    assert room.item_id("a.txt", 1) in record["placed"]["lesser"]
    assert "Schedule A is missing [a.txt | a.txt#l9]." in section_text(report, HEADINGS[1])
    requests = block(report, room.REQUEST_HEADING)
    lines = [line for line in requests.splitlines() if line.startswith("- ")]
    assert len(lines) == 1 and "a.txt" in lines[0] and "The credit agreement" in lines[0]
    assert record["requests"] == ["a.txt"]
    assert HEADINGS[4] not in report + appendix(tmp_path / "run")


def test_an_item_whose_line_is_outside_its_document_is_cited_to_the_document(tmp_path):
    # Fix 7: the item keeps its finding, is placed by its tier and carries a citation to its
    # document's first section.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt", {"line": 400, "tier": "high", "unanchored": True, "finding": "A term past the end."},
             {"line": 3, "tier": "high"}),
    ])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    assert room.item_id("a.txt", 0) in record["placed"]["findings"]
    line = next(line for line in section_text(report, HEADINGS[1]).splitlines() if "A term past the end" in line)
    assert citations(line) == [("a.txt", "a.txt#l1")]
    assert record["fixed_by_code"]["cited_to_document"] == 1


def test_a_finding_that_fails_a_check_is_asked_back_once_with_the_contract_text(tmp_path):
    # Fix 2: the finding goes back to the model once with its contract text; the sentence the
    # model writes back passes and stands in place of the first. No quote replaces it.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt",
             {"line": 1, "finding": "Clause 1 binds the buyer. The buyer would owe $77,000 at closing."},
             {"line": 5, "finding": "This clause binds the buyer."}),
    ])
    gateway = FakeGateway(fix=lambda text: text.replace("$77,000", "$1,000"))
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    repairs = [call for call in gateway.calls if step_of(call["messages"][0]["content"]) == "repair"]
    first = repairs[0]["messages"][-1]["content"]
    assert "The buyer would owe $77,000 at closing" in first
    assert "Clause 1. The company shall pay $1,000 on a change of control." in first
    assert "This clause binds the buyer" not in first
    findings = section_text(report, HEADINGS[1])
    assert "The buyer would owe $1,000 at closing [a.txt | a.txt#l1]." in findings
    assert "77,000" not in report and "The document reads" not in report
    assert record["fixed_by_code"]["repaired"] == 1 and record["fixed_by_code"]["kept_failing"] == 0


def test_a_finding_still_failing_after_the_one_reask_is_kept_with_its_citation_and_counted(tmp_path):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt", {"line": 1, "finding": "The buyer would owe $77,000 at closing."},
             {"line": 3, "tier": "low", "finding": "The company may pay on a change of control."}),
    ])
    gateway = FakeGateway(fix=lambda text: text)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    repairs = [call for call in gateway.calls if step_of(call["messages"][0]["content"]) == "repair"
               and "77,000" in call["messages"][-1]["content"]]
    assert len(repairs) == 1
    assert "The buyer would owe $77,000 at closing [a.txt | a.txt#l1]." in section_text(report, HEADINGS[1])
    assert "The company may pay on a change of control [a.txt | a.txt#l3]." in \
        section_text(appendix(tmp_path / "run"), HEADINGS[3])
    assert "The document reads" not in report + appendix(tmp_path / "run")
    assert record["fixed_by_code"]["kept_failing"] == 2


def test_an_abbreviation_full_stop_does_not_cut_a_finding_in_two(tmp_path):
    # Fix 3: Cdn. ends no sentence, so the finding is one cited sentence.
    assert split_sentences("A facility of up to Cdn. $5,000 binds the buyer.") == \
        ["A facility of up to Cdn. $5,000 binds the buyer."]
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt", {"line": 9, "finding": "A facility of up to Cdn. $5,000 binds the buyer."})])
    report, _, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    assert "A facility of up to Cdn. $5,000 binds the buyer [a.txt | a.txt#l9]." in section_text(report, HEADINGS[1])


def test_a_quote_is_never_cut(tmp_path):
    # Fix 4: risknotes builds the whole quote, and the room rebuilds a quote an older note cut.
    lines = ["word " * 400]
    assert risknotes.quote_of(lines, 1, 1) == ("word " * 400).strip()
    room_dir = tmp_path / "room"
    room_dir.mkdir()
    long_line = "The company shall pay $5,000 on a change of control " + "and more words " * 80
    (room_dir / "a.txt").write_text(long_line.strip() + "\n", encoding="utf-8")
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1, "quote": long_line[:597] + "..."})])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    assert long_line.strip() in report.split("\n## Evidence\n", 1)[1]
    assert record["fixed_by_code"]["quotes_rebuilt"] == 1


def test_a_summary_sentence_still_failing_after_the_reask_is_kept_and_counted(tmp_path):
    # Fix 8: neither replaced nor dropped.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1}, {"line": 5})])
    gateway = CitingGateway(["The buyer pays $7,777 on a change of control."], fix=lambda text: text)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    summary = section_text(report, HEADINGS[0])
    assert "The buyer pays $7,777 on a change of control [a.txt | a.txt#l1]." in summary
    assert record["summary"]["kept_failing"] == 1


def test_a_failed_rank_and_a_failed_summary_still_place_everything(tmp_path):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt", {"line": 1}, {"line": 3}, {"line": 5, "tier": "medium"}),
        note("b.txt", {"line": 1}),
    ])
    gateway = FakeGateway(fail={"rank", "summary"})
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    assert record["ranked"] == [room.item_id("a.txt", 0), room.item_id("a.txt", 1), room.item_id("a.txt", 2),
                                room.item_id("b.txt", 0)]
    assert record["rank"]["left_out"] == 4
    assert record["summary"]["fallback"] is True
    summary = section_text(report, HEADINGS[0])
    assert "Clause at line 1 binds the buyer" in summary
    for _, text in narrative_blocks(report):
        for line in body_lines(text):
            assert all(is_cited(sentence) for sentence in split_sentences(line))


def test_merge_order_puts_left_out_items_last_and_counts():
    order, counts = room.merge_order([3, 3, 1, 7, "x"], 4)
    assert order == [3, 1, 2, 4]
    assert counts == {"left_out": 2, "repeated": 1, "unknown": 2}


def test_items_past_the_price_step_are_ranked_in_parts_and_interleaved(tmp_path, monkeypatch):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt", *[{"line": n, "finding": "A long high finding about consent. " * 20} for n in range(1, 24, 2)]),
        note("b.txt", *[{"line": n, "finding": "Another long high finding on debt. " * 20} for n in range(1, 16, 2)]),
    ])
    monkeypatch.setattr(room, "PROMPT_LIMIT", 4000)
    gateway = FakeGateway(counter=real_count())
    _, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    rank_calls = [call for call in gateway.calls if call["messages"][0]["content"] == room.RANK_SYSTEM]
    assert len(rank_calls) >= 2
    for call in rank_calls:
        assert real_count()(call["messages"][0]["content"], call["messages"][1:]) < 4000
    assert record["rank"]["calls"] == len(rank_calls)
    assert len(record["ranked"]) == 20 and len(set(record["ranked"])) == 20


def test_a_rank_whose_answer_passes_the_reply_room_is_cut_into_parts(tmp_path, monkeypatch):
    # The reply cap holds thinking and the answer: a part whose order cannot fit is cut again.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", *[{"line": n, "finding": "This clause binds the buyer."}
                                                       for n in range(1, 24, 2)])])
    monkeypatch.setattr(room, "ANSWER_LIMIT", 25)
    gateway = CitingGateway([])
    _, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    rank_calls = [call for call in gateway.calls if call["messages"][0]["content"] == room.RANK_SYSTEM]
    assert len(rank_calls) >= 2
    for call in rank_calls:
        assert room.rank_answer_tokens(len(numbers_in(call["messages"][-1]["content"]))) <= 25
    assert len(record["ranked"]) == 12


def test_a_call_whose_reply_cap_cannot_hold_its_answer_is_refused_before_sending():
    gateway = FakeGateway()
    with pytest.raises(room.ReplyCapTooSmall):
        room.call(gateway, HAIKU, "medium", room.RANK_SYSTEM, "1. x", risknotes.Usage(), None,
                  answer_tokens=room.ANSWER_LIMIT + 1)
    assert gateway.calls == []


def test_the_counter_names_the_step_and_the_lost_ids():
    given = [{"id": "a.txt@0"}, {"id": "a.txt@1"}, {"id": "b.txt@0"}]
    room.count_kept("rank", given, list(reversed(given)))
    with pytest.raises(room.LostItems) as caught:
        room.count_kept("rank", given, given[:1] + given[:1])
    assert caught.value.step == "rank"
    assert caught.value.ids == ["a.txt@1", "b.txt@0"]
    assert "rank" in str(caught.value) and "a.txt@1" in str(caught.value)


def test_a_step_that_loses_an_item_fails_the_run_loudly(tmp_path, monkeypatch, capsys):
    # The counter runs on every build: a rank that drops an item stops the run with a nonzero
    # exit naming the step and the item, after the report is on disk.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1}, {"line": 3})])
    real_rank = room.rank

    def lossy(items, *args, **kwargs):
        ranked, record = real_rank(items, *args, **kwargs)
        return ranked[1:], record

    monkeypatch.setattr(room, "rank", lossy)
    run_dir = tmp_path / "run"
    code = room.main([str(room_dir), str(run_dir), "--from-notes", str(notes_dir), "--model", HAIKU, "--yes"],
                     gateway=FakeGateway(), ledger=write_ledger(tmp_path / "LEDGER.md"))
    printed = capsys.readouterr().out
    assert code == 1
    assert "rank" in printed and "a.txt@" in printed and "lost" in printed
    assert (run_dir / "report.md").is_file()


def test_the_counter_finds_a_finding_replaced_or_cut_in_the_placed_lines():
    item = {"id": "a.txt@0", "doc": "a.txt", "cites": ["a.txt#l1"], "sentence": "A facility of up to Cdn. $5 binds."}
    whole = room.cited(item["sentence"], [item])
    assert room.placement_losses({"a.txt@0": item}, [("a.txt@0", whole)]) == {}
    cut = "A facility of up to Cdn [a.txt | a.txt#l1]. $5 binds [a.txt | a.txt#l1]."
    assert room.placement_losses({"a.txt@0": item}, [("a.txt@0", cut)]) == {"split": ["a.txt@0"]}
    quoted = 'The document reads: "Clause 1." [a.txt | a.txt#l1].'
    assert room.placement_losses({"a.txt@0": item}, [("a.txt@0", quoted)]) == {"replaced": ["a.txt@0"]}
    assert room.placement_losses({"a.txt@0": item}, []) == {"missing": ["a.txt@0"]}
    assert room.placement_losses({"a.txt@0": item}, [("a.txt@0", whole)] * 2) == {"twice": ["a.txt@0"]}


def test_without_yes_one_estimate_is_printed_and_nothing_is_sent(tmp_path, capsys):
    room_dir = text_room(tmp_path)
    ledger = write_ledger(tmp_path / "LEDGER.md")
    before = ledger.path.read_text(encoding="utf-8")
    gateway = FakeGateway()
    run_dir = tmp_path / "run"
    code = room.main([str(room_dir), str(run_dir), "--model", HAIKU], gateway=gateway, ledger=ledger)
    printed = capsys.readouterr().out
    assert code == 0
    assert printed.count("estimate:") == 1 and "tokens in" in printed and "$" in printed
    assert "nothing sent" in printed
    assert gateway.calls == []
    assert not run_dir.exists()
    assert ledger.path.read_text(encoding="utf-8") == before


def test_from_notes_without_yes_sends_nothing(tmp_path, capsys):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1})])
    gateway = FakeGateway()
    code = room.main([str(room_dir), str(tmp_path / "run"), "--from-notes", str(notes_dir), "--model", HAIKU],
                     gateway=gateway, ledger=write_ledger(tmp_path / "LEDGER.md"))
    assert code == 0 and gateway.calls == []
    assert "estimate:" in capsys.readouterr().out


def test_the_defaults():
    args = room.parse_args(["r", "o"])
    assert args.model == "anthropic/claude-haiku-5-5"
    assert args.rank_effort == "medium" and args.summary_effort == "high"
    assert args.notes_effort == "medium" and args.phase == 9


def test_an_item_whose_lines_run_through_two_sections_cites_both(tmp_path):
    room_dir = text_room(tmp_path)
    found = note("a.txt", {"line": 3})
    found["items"][0]["end_line"] = 5
    notes_dir = write_notes(tmp_path, [found])
    report, _, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    line = section_text(report, HEADINGS[1]).strip()
    assert citations(line) == [("a.txt", "a.txt#l3"), ("a.txt", "a.txt#l5")]


def test_a_line_of_many_citations_and_more_words_is_read_at_once():
    # A placed line may carry a run of citations in the middle and words after it. The reader
    # of the citations at the end must not try every way to split that run.
    run = " ".join(["[ a.txt | a.txt#l5 ]"] * 40)
    assert trailing_citations(f"Text {run} and more words") == []
    assert len(trailing_citations(f"Text {run}.")) == 40
    assert trailing_citations("Text [a.txt#l5] and [b.txt | b.txt#l9] .") == [("b.txt", "b.txt#l9")]


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_a_paid_reply_is_on_disk_at_once_and_a_rerun_does_not_pay_for_it_again(notes_dir, room_dir, tmp_path):
    # A run that dies after its calls keeps every reply it paid for; the rerun reads them back
    # and builds the same report without a call.
    skip_absent(notes_dir, room_dir)
    run_dir = tmp_path / "run"
    report, _, first = build_from_notes(notes_dir, room_dir, run_dir)
    assert first.calls
    assert len(list((run_dir / "replies").glob("*.json"))) == len(first.calls)
    (run_dir / "report.md").unlink()
    (run_dir / "room.json").unlink()
    (run_dir / "appendix.md").unlink()
    again, record, second = build_from_notes(notes_dir, room_dir, run_dir)
    assert second.calls == []
    assert again == report
    assert record["usage"]["calls"] == 0


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_a_call_with_no_reply_is_not_saved_and_is_asked_again(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    run_dir = tmp_path / "run"
    build_from_notes(notes_dir, room_dir, run_dir, FakeGateway(fail={"summary"}))
    second = FakeGateway()
    build_from_notes(notes_dir, room_dir, run_dir, second)
    steps = [step_of(call["messages"][0]["content"]) for call in second.calls]
    assert "summary" in steps and "rank" not in steps


def test_a_reply_of_several_json_objects_is_read_whole():
    # A model may split its answer into two objects; every key of every object is kept, the
    # first value of a repeated key wins.
    assert room.parse_json('{"a": 1, "b": [2]}\n\n{"b": [9], "c": "x"}') == {"a": 1, "b": [2], "c": "x"}
    assert room.parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert room.parse_json('{"order": [3, 1]}') == {"order": [3, 1]}
    assert room.parse_json("[1, 2]") == [1, 2]
    assert room.parse_json("no json here") is None


class CitingGateway(FakeGateway):
    """Ranks in the given order and answers the summary with sentences that each name item 1."""

    def __init__(self, sentences, fix=no_numbers):
        super().__init__(fix=fix)
        self.sentences = sentences

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
        self.calls.append({"messages": [dict(m) for m in messages]})
        step = step_of(messages[0]["content"])
        if step == "rank":
            text = __import__("json").dumps({"order": numbers_in(messages[-1]["content"])})
        elif step == "repair":
            text = repair_reply(messages[-1]["content"], self.fix)
        else:
            text = __import__("json").dumps({
                "executive_summary": [{"text": text, "items": [1]} for text in self.sentences],
                "most_material": [], "themes": [], "recommendation": "", "calculation": ""})
        return Completion(text=text, tokens_in=1000, tokens_out=100, seconds=0.5, model=model)


def test_a_summary_figure_another_given_item_carries_is_cited_to_that_item(tmp_path):
    # The model names item 1 for a figure that only item 2's clause carries: code adds item 2's
    # citation and keeps the sentence, with no call.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1}, {"line": 5})])
    gateway = CitingGateway(["The buyer pays $3,000 on a change of control."])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    summary = section_text(report, HEADINGS[0])
    assert "The buyer pays $3,000 on a change of control [a.txt | a.txt#l1] [a.txt | a.txt#l5]." in summary
    assert record["fixed_by_code"]["summary_recited"] == 1


def test_a_summary_figure_is_not_cited_to_a_document_the_sentence_did_not_name(tmp_path):
    # The same figure in another contract is a coincidence, not the source: the sentence names
    # a.txt, so b.txt's clause cannot be added to carry its figure. It goes back to the model.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1}), note("b.txt", {"line": 5})])
    gateway = CitingGateway(["The buyer pays $3,000 on a change of control."])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    assert "3,000 on a change of control [" not in section_text(report, HEADINGS[0])
    assert "The buyer pays on a change of control [a.txt | a.txt#l1]." in section_text(report, HEADINGS[0])
    assert record["fixed_by_code"]["summary_recited"] == 0
    assert record["fixed_by_code"]["summary_repaired"] == 1
