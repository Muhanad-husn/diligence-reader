"""The room step: risk notes in, one report out, with code placing every item.

Every test here is free: the gateway is a fake, the ledger a temporary file, and the real risk
notes and rooms under D:/RLM/runs are read and never written.
"""

import json
import re
from pathlib import Path

import pytest

from rlm import room
from rlm.gateway import Completion, NoReply
from rlm.ingest import read_document
from rlm.sections import to_record
from rlm.verify import check_certainty, check_citations, check_numbers, narrative_blocks, trailing_citations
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


class FakeGateway:
    """Answers the rank call with a shuffled partial order holding a bad number and a repeat,
    and the summary call with four executive sentences, one of them carrying a number no cited
    item holds, three on the most material issue, a recommendation and a calculation. counter,
    when given, counts a prompt; without it the route has no counter."""

    def __init__(self, counter=None, fail=()):
        self.calls: list[dict] = []
        self.counter = counter
        self.counted: list[int] = []
        self.fail = set(fail)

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
        step = "rank" if system == room.RANK_SYSTEM else "summary"
        if step in self.fail:
            raise NoReply("no reply", tokens_in=10, tokens_out=0, seconds=0.1)
        numbers = numbers_in(user)
        if step == "rank":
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


# ---------------------------------------------------------------- invariants over real notes


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_every_item_is_placed_exactly_once(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    extra = appendix(tmp_path / "run")
    items = all_items(notes_dir)
    placed = [found for section in ("findings", "medium", "lesser", "open") for found in record["placed"][section]]
    assert sorted(placed) == sorted(found["id"] for found in items)
    listed = len(re.findall(r"^\d+\. ", section_text(report, HEADINGS[1]), re.M))
    assert listed == record["sections"]["ranked_highs"]
    for heading in room.MEDIUM_HEADING, HEADINGS[3], HEADINGS[4]:
        assert section_text(report, heading) == ""
        listed += len(re.findall(r"^\d+\. ", section_text(extra, heading), re.M))
    assert listed == len(items)
    evidence = report.split("\n## Evidence\n", 1)[1] + extra.split("\n## Evidence\n", 1)[1]
    anchored = [found for found in items if not found["unanchored"]]
    assert len(re.findall(r"^- ", evidence, re.M)) == len(anchored)
    for found in anchored:
        assert found["anchor"] in evidence


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_sections_follow_the_report_format(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    extra = appendix(tmp_path / "run")
    headings = [line[3:] for line in report.splitlines() if line.startswith("## ")]
    assert headings == [HEADINGS[0], BREAKDOWN_HEADING, room.THEMES_HEADING, HEADINGS[1], HEADINGS[2],
                        LEFT_OUT_HEADING, HEADINGS[5]]
    assert [line[3:] for line in extra.splitlines() if line.startswith("## ")] == \
        [room.MEDIUM_HEADING, *HEADINGS[3:]]
    left_out = block(report, LEFT_OUT_HEADING)
    sections = record["sections"]
    assert (f"{sections['mediums']} medium issues, {sections['lesser']} lesser issues and "
            f"{sections['open']} open items are listed in appendix.md") in left_out


def block(report: str, heading: str) -> str:
    return report.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_breakdown_counts_every_item_by_kind_and_section(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    kinds = {found["id"]: (found.get("kind") or "unnamed").strip().lower() for found in all_items(notes_dir)}
    columns = ("findings", "medium", "lesser", "open")
    want: dict[str, list[int]] = {}
    for place, section in enumerate(columns):
        for found in record["placed"][section]:
            want.setdefault(kinds[found], [0] * 4)[place] += 1
    rows = {}
    for line in block(report, BREAKDOWN_HEADING).splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == 6 and cells[1].isdigit():
            rows[cells[0].lower()] = [int(cell) for cell in cells[1:]]
    total = rows.pop("all")
    assert {kind: counts[:4] for kind, counts in rows.items()} == want
    assert all(counts[4] == sum(counts[:4]) for counts in rows.values())
    assert total == [sum(counts[place] for counts in rows.values()) for place in range(5)]
    assert total[4] == record["items"]
    assert list(rows) == sorted(rows, key=lambda kind: (-rows[kind][4], kind))


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_themes_are_cited_and_the_summary_call_sees_the_breakdown(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, gateway = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    themes = section_text(report, room.THEMES_HEADING)
    assert themes.strip()
    assert BAD_SENTENCE not in themes
    assert "These terms bind the buyer after closing [" in themes
    summary_user = [call["messages"][-1]["content"] for call in gateway.calls
                    if call["messages"][0]["content"] == room.SUMMARY_SYSTEM][0]
    assert block(report, BREAKDOWN_HEADING).strip() in summary_user


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_every_number_and_certainty_word_is_in_the_cited_sections(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    sections = room_sections(room_dir, [note["doc"] for note in room.load_notes(notes_dir)])
    for text in report, appendix(tmp_path / "run"):
        assert check_numbers(text, sections) == []
        assert check_certainty(text, sections) == []
    assert record["fixed_by_code"]["quoted"] >= 1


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
def test_a_summary_sentence_that_fails_the_number_check_is_replaced_not_dropped(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    summary = section_text(report, HEADINGS[0])
    assert "987654321" not in report
    assert len([s for line in body_lines(summary) for s in split_sentences(line)]) >= 4
    assert record["summary"]["replaced"] >= 1
    first = record["ranked"][0]
    finding = room.flat(next(found for found in all_items(notes_dir) if found["id"] == first)["finding"])
    assert split_sentences(finding)[0].rstrip(".") in summary


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_the_rank_reply_cannot_lose_or_repeat_a_high_item(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    _, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    highs = [found["id"] for found in all_items(notes_dir)
             if found["tier"] == "high" and found["kind"] != "incomplete copy" and not found["unanchored"]]
    assert sorted(record["ranked"]) == sorted(highs)
    assert record["rank"]["left_out"] == 1 and record["rank"]["repeated"] == 1
    assert record["rank"]["unknown"] == 1


@pytest.mark.parametrize("notes_dir,room_dir", REAL)
def test_every_prompt_stays_under_the_price_step(notes_dir, room_dir, tmp_path):
    skip_absent(notes_dir, room_dir)
    gateway = FakeGateway(counter=real_count())
    build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    assert len(gateway.calls) == 2
    for call in gateway.calls:
        system = call["messages"][0]["content"]
        assert real_count()(system, call["messages"][1:]) < 100_000
    assert [call["effort"] for call in gateway.calls] == ["medium", "high"]
    assert all(call["redraw"] is False for call in gateway.calls)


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
                      "quote": "" if raw.get("unanchored") else f"Clause {(line + 1) // 2}. The company shall pay",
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


def test_mediums_by_amount_then_document_order_lows_and_open_items(tmp_path):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt",
             {"line": 1, "tier": "medium", "amount": "$5,000"},
             {"line": 3, "tier": "medium", "amount": None},
             {"line": 5, "tier": "medium", "amount": "up to $9,000 a year"},
             {"line": 7, "tier": "low"},
             {"line": 9, "tier": "high", "kind": "incomplete copy", "finding": "Schedule A is missing."},
             {"line": 400, "tier": "high", "unanchored": True, "finding": "A term past the end."}),
        note("b.txt", {"line": 1, "tier": "low"}, {"line": 3, "tier": "high"}),
    ])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    assert record["placed"]["findings"] == [room.item_id("b.txt", 1)]
    assert record["placed"]["medium"] == [room.item_id("a.txt", 2), room.item_id("a.txt", 0),
                                          room.item_id("a.txt", 1)]
    assert record["placed"]["lesser"] == [room.item_id("a.txt", 3), room.item_id("b.txt", 0)]
    assert record["placed"]["open"] == [room.item_id("a.txt", 4), room.item_id("a.txt", 5)]
    open_items = section_text(appendix(tmp_path / "run"), HEADINGS[4])
    assert "Schedule A is missing [a.txt | a.txt#l9]." in open_items and "A term past the end." in open_items
    unanchored_line = next(line for line in open_items.splitlines() if "A term past the end." in line)
    assert not citations(unanchored_line) and "no line" in unanchored_line


def test_a_failed_rank_and_a_failed_summary_still_place_everything(tmp_path):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt", {"line": 1}, {"line": 3}, {"line": 5, "tier": "medium"}),
        note("b.txt", {"line": 1}),
    ])
    gateway = FakeGateway(fail={"rank", "summary"})
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    assert record["ranked"] == [room.item_id("a.txt", 0), room.item_id("a.txt", 1), room.item_id("b.txt", 0)]
    assert record["rank"]["left_out"] == 3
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


def test_highs_past_the_price_step_are_ranked_in_parts_and_interleaved(tmp_path, monkeypatch):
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


def test_a_finding_sentence_that_fails_a_check_gives_way_to_the_quote(tmp_path):
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [
        note("a.txt",
             {"line": 1, "finding": "Clause 1 binds the buyer. The buyer would owe $77,000 at closing."},
             {"line": 3, "finding": "The company may pay on a change of control.", "tier": "low"},
             {"line": 5, "finding": "This clause binds the buyer."}),
    ])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run")
    findings = section_text(report, HEADINGS[1])
    extra = appendix(tmp_path / "run")
    lesser = section_text(extra, HEADINGS[3])
    assert "77,000" not in report + extra and "may pay" not in report + extra
    assert "Clause 1 binds the buyer [a.txt | a.txt#l1]." in findings
    assert '"Clause 1. The company shall pay' in findings
    assert '"Clause 2. The company shall pay' in lesser
    assert "This clause binds the buyer [a.txt | a.txt#l5]." in findings
    assert record["fixed_by_code"]["quoted"] == 2
    sections = room_sections(room_dir, ["a.txt"])
    for text in report, extra:
        assert check_numbers(text, sections) == [] and check_certainty(text, sections) == []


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
    run_dir = tmp_path / "run"
    build_from_notes(notes_dir, room_dir, run_dir, FakeGateway(fail={"summary"}))
    second = FakeGateway()
    build_from_notes(notes_dir, room_dir, run_dir, second)
    assert [room.RANK_SYSTEM == call["messages"][0]["content"] for call in second.calls] == [False]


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

    def __init__(self, sentences):
        super().__init__()
        self.sentences = sentences

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
        self.calls.append({"messages": [dict(m) for m in messages]})
        if messages[0]["content"] == room.RANK_SYSTEM:
            text = __import__("json").dumps({"order": numbers_in(messages[-1]["content"])})
        else:
            text = __import__("json").dumps({
                "executive_summary": [{"text": text, "items": [1]} for text in self.sentences],
                "most_material": [], "themes": [], "recommendation": "", "calculation": ""})
        return Completion(text=text, tokens_in=1000, tokens_out=100, seconds=0.5, model=model)


def test_a_summary_figure_another_given_item_carries_is_cited_to_that_item(tmp_path):
    # The model names item 1 for a figure that only item 2's clause carries: code adds item 2's
    # citation and keeps the sentence. A figure no given item carries is still replaced.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1}, {"line": 5})])
    gateway = CitingGateway(["The buyer pays $3,000 on a change of control.",
                             "The buyer pays $7,777 on a change of control."])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    summary = section_text(report, HEADINGS[0])
    assert "The buyer pays $3,000 on a change of control [a.txt | a.txt#l1] [a.txt | a.txt#l5]." in summary
    assert "7,777" not in report
    assert record["fixed_by_code"]["summary_replaced"] == 1
    assert record["fixed_by_code"]["summary_recited"] == 1


def test_a_summary_figure_is_not_cited_to_a_document_the_sentence_did_not_name(tmp_path):
    # The same figure in another contract is a coincidence, not the source: the sentence names
    # a.txt, so b.txt's clause cannot be added to carry its figure.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt", {"line": 1}), note("b.txt", {"line": 5})])
    gateway = CitingGateway(["The buyer pays $3,000 on a change of control."])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    assert "3,000 on a change of control [" not in section_text(report, HEADINGS[0])
    assert record["fixed_by_code"]["summary_recited"] == 0
    assert record["fixed_by_code"]["summary_replaced"] == 1


def test_a_failed_summary_sentence_gives_way_to_a_finding_that_passes_not_a_quote(tmp_path):
    # The sentence's own item has a finding that fails a check too, so its stand-in is the next
    # given item whose finding passes whole. A clause quote in the summary is not a summary.
    room_dir = text_room(tmp_path)
    notes_dir = write_notes(tmp_path, [note("a.txt",
                                            {"line": 1, "finding": "The buyer would owe $77,000 at closing."},
                                            {"line": 5, "finding": "This clause binds the buyer."})])
    gateway = CitingGateway(["The buyer pays $7,777 on a change of control."])
    report, record, _ = build_from_notes(notes_dir, room_dir, tmp_path / "run", gateway)
    summary = section_text(report, HEADINGS[0])
    assert "This clause binds the buyer [a.txt | a.txt#l5]." in summary
    assert "The document reads" not in summary and "7,777" not in summary
    assert record["fixed_by_code"]["summary_replaced"] == 1
