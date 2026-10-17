"""The report written in three levels: the model writes, code only checks.

Every test here is free: the gateway is a fake, the ledger a temporary file, and the room and
its notes are small synthetic files under tmp_path.

Level 1 is one paragraph per agreement and the buyer questions it bears on. Level 2 is one
section per buyer question, written from every paragraph. Level 3 is the recommendation. Code
turns the writer's handles into real citations, checks numbers and certainty, sends a failed
sentence or a skipped agreement back once, and lists what is still skipped. Nothing a model
returns can delete anything.
"""

import json
import re
from pathlib import Path

import pytest

from rlm import levels, risknotes, room
from rlm.gateway import Completion, NoReply
from rlm.write import RECOMMENDATION, citations
from test_phase8_command import write_ledger

HAIKU = "anthropic/claude-haiku-5-5"

DOCS = {
    "a.txt": ["CREDIT AGREEMENT", "", "The Lender makes a loan of $5,000,000 to Acme Inc.", "",
              "A Change of Control of Acme is an Event of Default.", "",
              "The loan is repayable on December 31, 2006."],
    "b.txt": ["GUARANTY", "", "Acme guarantees the obligations of its subsidiary up to $2,000,000.", "",
              "The guaranty survives the closing of any sale of Acme."],
    "c.txt": ["LEASE", "", "Acme leases the premises at $10,000 a month.", "",
              "Schedule A is not attached to this copy."],
    "d.txt": ["NONDISCLOSURE AGREEMENT", "", "Each party keeps the other's information confidential."],
}

RAW = {
    "a.txt": [{"line": 3, "end_line": 3, "tier": "medium", "amount": "$5,000,000", "kind": "Debt and security",
               "finding": "Acme owes the Lender a loan of $5,000,000."},
              {"line": 5, "end_line": 5, "tier": "high", "amount": None, "kind": "Change of control",
               "finding": "A Change of Control of Acme is an Event of Default under the loan."},
              {"line": 7, "end_line": 7, "tier": "medium", "amount": None, "kind": "Debt and security",
               "finding": "Acme must repay the loan on December 31, 2006."}],
    "b.txt": [{"line": 3, "end_line": 3, "tier": "high", "amount": "$2,000,000", "kind": "Indemnity",
               "finding": "Acme guarantees its subsidiary's obligations up to $2,000,000."},
              {"line": 5, "end_line": 5, "tier": "medium", "amount": None, "kind": "Indemnity",
               "finding": "The guaranty survives the closing of a sale of Acme."}],
    "c.txt": [{"line": 3, "end_line": 3, "tier": "medium", "amount": "$10,000", "kind": "Real property",
               "finding": "Acme pays rent of $10,000 a month."},
              {"line": 5, "end_line": 5, "tier": "low", "amount": None, "kind": "incomplete copy",
               "finding": "Schedule A of the lease is not attached."},
              {"line": 99, "end_line": 99, "tier": "low", "amount": None, "kind": "Real property",
               "finding": "The lease names a landlord consent."}],
    "d.txt": [{"line": 3, "end_line": 3, "tier": "low", "amount": None, "kind": "Confidentiality",
               "finding": "Each party must keep the other's information confidential."}],
}

TAGS = {"a.txt": [1, 2], "b.txt": [3], "c.txt": [4, 5], "d.txt": []}

# The sentence the fake writer writes for each agreement, citing it by handle alone.
FIGURES = {"a.txt": "Acme owes the Lender a loan of $5,000,000",
           "b.txt": "Acme guarantees its subsidiary's obligations up to $2,000,000",
           "c.txt": "Acme pays rent of $10,000 a month",
           "d.txt": "Each party keeps the other's information confidential"}


def make_room(base: Path, paragraphs: dict[str, dict] | None = None) -> tuple[Path, Path]:
    """A room of four text documents and a risknotes out_dir over them. paragraphs, when given,
    adds a paragraph and questions to those documents' notes, as a fresh notes call writes them."""
    room_dir = base / "room"
    notes_dir = base / "notes"
    room_dir.mkdir(parents=True)
    notes_dir.mkdir(parents=True)
    for doc, lines in DOCS.items():
        (room_dir / doc).write_text("\n".join(lines), encoding="utf-8")
        items = [risknotes.build_item(doc, lines, raw) for raw in RAW[doc]]
        note = {"doc": doc, "what": f"The {lines[0].lower()} of Acme.", "items": items,
                "unanchored": sum(1 for item in items if item["unanchored"]), "error": None}
        note.update((paragraphs or {}).get(doc, {}))
        (notes_dir / f"{doc}.json").write_text(json.dumps(note), encoding="utf-8")
    return room_dir, notes_dir


def blocks_of(user: str) -> dict[str, dict]:
    """The agreement blocks of a writer or cover prompt: handle to document, paragraph and lines."""
    found: dict[str, dict] = {}
    current = None
    for line in user.splitlines():
        head = re.match(r"^(A\d+) \| (.+)$", line)
        if head:
            current = found.setdefault(head.group(1), {"doc": head.group(2), "paragraph": "", "lines": []})
            continue
        if current is None:
            continue
        if line.startswith("Paragraph: "):
            current["paragraph"] = line[len("Paragraph: "):]
        item = re.match(r"^L(\d+): (.*)$", line)
        if item:
            current["lines"].append((int(item.group(1)), item.group(2)))
    return found


def tagged_of(user: str) -> list[str]:
    match = re.search(r"^Agreements tagged for this question[^:]*: (.*)$", user, re.M)
    if not match:
        return []
    return re.findall(r"A\d+", match.group(1))


def question_of(user: str) -> int:
    return int(re.search(r"^Question (\d)", user, re.M).group(1))


def plain(finding: str) -> str:
    """A finding with its parenthesised amount cut, as one sentence without its stop."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", finding).rstrip(".")


def cover_sentences(handles, blocks) -> str:
    found = []
    for handle in handles:
        block = blocks.get(handle)
        if block:
            found.append(f"{FIGURES[block['doc']]} [{handle}].")
    return " ".join(found)


def strip_numbers(text: str) -> str:
    return re.sub(r"\$?\d[\d,.]*\d|\$?\d", "", text)


class Fake:
    """Answers each level by its system prompt. Each handler takes the user turn and returns the
    reply text; a handler may raise NoReply. counter, when given, counts a prompt."""

    def __init__(self, counter=None, **handlers):
        self.calls: list[dict] = []
        self.counter = counter
        self.handlers = {
            "paragraph": self.paragraph, "writer": self.writer, "merge": self.merge, "cover": self.cover,
            "cite": lambda user: json.dumps({"fixes": [{"n": int(n), "text": t} for n, t in
                                                        re.findall(r"^(\d+)\. Sentence: (.*)$", user, re.M)]}),
            "repair": lambda user: json.dumps({"fixes": [{"n": int(n), "text": strip_numbers(t)} for n, t in
                                                          re.findall(r"^(\d+)\. Sentence: (.*)$", user, re.M)]}),
            "recommend": lambda user: json.dumps({
                "recommendation": "Hold back $5,000,000 of the price until the Lender waives the default.",
                "most_material": "Acme owes the Lender a loan of $5,000,000 [A01 L3]."}),
            "gap": lambda user: "NONE",
            "base": lambda user: "NONE",
        }
        self.handlers.update(handlers)

    def step(self, system: str) -> str:
        return {levels.PARAGRAPH_SYSTEM: "paragraph", levels.WRITER_SYSTEM: "writer",
                levels.MERGE_SYSTEM: "merge", levels.COVER_SYSTEM: "cover", levels.CITE_SYSTEM: "cite",
                levels.REPAIR_SYSTEM: "repair", levels.RECOMMEND_SYSTEM: "recommend",
                getattr(levels, "GAP_SYSTEM", "no gap step"): "gap",
                getattr(levels, "BASE_SYSTEM", "no base step"): "base"}[system]

    def count_tokens(self, model, system, messages):
        if self.counter is None:
            return None
        return self.counter(system, messages)

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
        system, user = messages[0]["content"], messages[-1]["content"]
        step = self.step(system)
        self.calls.append({"step": step, "user": user, "model": model, "max_tokens": max_tokens,
                           "redraw": redraw, "effort": effort})
        text = self.handlers[step](user)
        return Completion(text=text, tokens_in=1000, tokens_out=100, seconds=0.0, model=model)

    def of(self, step: str) -> list[dict]:
        return [call for call in self.calls if call["step"] == step]

    @staticmethod
    def paragraph(user: str) -> str:
        doc = re.search(r"^Contract: (.+)$", user, re.M).group(1)
        return json.dumps({"paragraph": f"Paragraph for {doc}: the deal and the money it carries.",
                           "questions": TAGS[doc]})

    @staticmethod
    def writer(user: str) -> str:
        return cover_sentences(tagged_of(user), blocks_of(user))

    @staticmethod
    def merge(user: str) -> str:
        return "\n\n".join(part.strip() for part in re.split(r"^Draft \d+:$", user, flags=re.M)[1:]
                           if part.strip())

    @staticmethod
    def cover(user: str) -> str:
        blocks = blocks_of(user)
        return cover_sentences(list(blocks), blocks)


def run(base: Path, gateway, *extra, paragraphs=None, yes=True) -> tuple[int, Path]:
    room_dir, notes_dir = make_room(base, paragraphs)
    run_dir = base / "run"
    argv = [str(room_dir), str(run_dir), "--from-notes", str(notes_dir), "--model", HAIKU,
            "--writer-model", HAIKU, *extra]
    if yes:
        argv.append("--yes")
    code = levels.main(argv, gateway=gateway, ledger=write_ledger(base / "LEDGER.md"))
    return code, run_dir


def outputs(run_dir: Path) -> tuple[str, str, dict]:
    return ((run_dir / "report.md").read_text(encoding="utf-8"),
            (run_dir / "appendix.md").read_text(encoding="utf-8"),
            json.loads((run_dir / "room.json").read_text(encoding="utf-8")))


def endnotes(report: str) -> dict[int, str]:
    """The Notes section of report.md as number to the text after it: A01 a.txt, lines 3, 7."""
    block = report.split(f"\n## {levels.NOTES_HEADING}\n", 1)[1]
    return {int(n): rest for n, rest in re.findall(r"^(\d+)\. (.+)$", block, re.M)}


def expanded(report: str) -> str:
    """The body with each endnote marker put back as the old short bracket, [1, 2] to
    [A01 L3, L7; A03 L3], so a test can say which sources a sentence rests on."""
    notes = endnotes(report)
    head, mark, tail = report.partition(f"\n## {levels.NOTES_HEADING}\n")

    def put(match):
        parts = []
        for n in re.split(r",\s*", match.group(1)):
            handle, _, rest = notes[int(n)].partition(" ")
            lines = rest.partition(", lines ")[2]
            parts.append(handle + (" " + ", ".join(f"L{x}" for x in re.split(r",\s*", lines)) if lines else ""))
        return "[" + "; ".join(parts) + "]"
    return re.sub(r"\[(\d+(?:,\s*\d+)*)\]", put, head) + mark + tail


def raw_body(report: str) -> str:
    """report.md up to its Notes section."""
    return report.split(f"\n## {levels.NOTES_HEADING}\n", 1)[0]


def section(report: str, heading: str) -> str:
    """A body section with its endnote markers put back as short brackets (see expanded)."""
    return ("\n" + expanded(report)).split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


def raw_section(report: str, heading: str) -> str:
    return ("\n" + report).split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


def left_out_block(appendix: str) -> str:
    return appendix.split(f"\n## {levels.LEFT_OUT_HEADING}\n", 1)[1].split("\n## ", 1)[0]


def room_anchors(room_dir: Path) -> set[str]:
    return {record["anchor"] for record in room.room_sections(room_dir, sorted(DOCS))}


# ---------------------------------------------------------------- the estimate


def test_the_estimate_is_printed_and_nothing_is_sent_without_yes(tmp_path, capsys):
    gateway = Fake(paragraph=lambda user: (_ for _ in ()).throw(AssertionError("nothing may be sent")))
    code, run_dir = run(tmp_path, gateway, yes=False)
    out = capsys.readouterr().out
    assert code == 0
    assert gateway.calls == []
    assert "estimate:" in out and "$" in out
    assert "tokens in" in out
    assert "nothing sent" in out
    assert not (run_dir / "report.md").exists()


# ---------------------------------------------------------------- level 1


def test_level_one_is_skipped_for_a_note_with_a_paragraph_and_for_a_saved_paragraph(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "paragraphs").mkdir(parents=True)
    (run_dir / "paragraphs" / "b.txt.json").write_text(
        json.dumps({"doc": "b.txt", "paragraph": "Saved paragraph of the guaranty.", "questions": [3]}),
        encoding="utf-8")
    gateway = Fake()
    code, _ = run(tmp_path, gateway, paragraphs={"a.txt": {"paragraph": "Paragraph the notes call wrote.",
                                                            "questions": [1, 2]}})
    assert code == 0
    asked = [re.search(r"^Contract: (.+)$", call["user"], re.M).group(1) for call in gateway.of("paragraph")]
    assert sorted(asked) == ["c.txt", "d.txt"]
    _, appendix, record = outputs(run_dir)
    assert "Paragraph the notes call wrote." in appendix
    assert "Saved paragraph of the guaranty." in appendix
    assert record["paragraphs"]["a.txt"]["questions"] == [1, 2]
    assert json.loads((run_dir / "paragraphs" / "c.txt.json").read_text(encoding="utf-8"))["questions"] == [4, 5]

    # A second run over the same run_dir makes no paragraph call at all.
    again = Fake()
    code = levels.main([str(tmp_path / "room"), str(run_dir), "--from-notes", str(tmp_path / "notes"),
                        "--model", HAIKU, "--writer-model", HAIKU, "--yes"],
                       gateway=again, ledger=write_ledger(tmp_path / "LEDGER2.md"))
    assert code == 0
    assert again.of("paragraph") == []


def test_a_paragraph_prompt_carries_the_notes_what_findings_amounts_and_quotes(tmp_path):
    gateway = Fake()
    run(tmp_path, gateway)
    user = next(call["user"] for call in gateway.of("paragraph") if "Contract: a.txt" in call["user"])
    assert "The credit agreement of Acme." in user
    assert "Acme owes the Lender a loan of $5,000,000." in user
    assert "The Lender makes a loan of $5,000,000 to Acme Inc." in user


def test_an_unparseable_paragraph_reply_loses_nothing(tmp_path):
    gateway = Fake(paragraph=lambda user: "not json at all")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, appendix, record = outputs(run_dir)
    for doc in DOCS:
        assert f"### " in appendix and doc in appendix
    assert record["counter"]["lost"] == 0
    assert record["failures"]["paragraphs_failed"] == len(DOCS)
    # A failed paragraph is not saved, so a rerun asks again.
    assert not (run_dir / "paragraphs" / "a.txt.json").exists()


# ---------------------------------------------------------------- level 2


def test_the_writer_receives_every_paragraph_and_every_item(tmp_path):
    gateway = Fake()
    code, _ = run(tmp_path, gateway)
    assert code == 0
    writers = gateway.of("writer")
    assert sorted(question_of(call["user"]) for call in writers) == [1, 2, 3, 4, 5]
    for call in writers:
        blocks = blocks_of(call["user"])
        assert [block["doc"] for block in blocks.values()] == sorted(DOCS)
        for doc in DOCS:
            assert f"Paragraph for {doc}" in call["user"]
        assert not re.search(r"^L\d+:", call["user"], re.M)
        assert "Acme owes the Lender a loan of $5,000,000" not in call["user"]
    first = next(call for call in writers if question_of(call["user"]) == 2)
    assert tagged_of(first["user"]) == ["A01"]


def test_handles_become_short_citations_to_real_sections(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, appendix, record = outputs(run_dir)
    anchors = room_anchors(tmp_path / "room")
    docs = {handle: doc for handle, doc in re.findall(r"^### (A\d+) (\S+)$", appendix, re.M)}
    body = section(report, levels.QUESTIONS[1])
    found = re.findall(r"\[(A\d+) L(\d+)\]", body)
    assert found
    for handle, line in found:
        assert f"{docs[handle]}#l{line}" in anchors
    assert ("A01", "3") in found
    assert record["sections"]["2"]["cited"] == ["A01"]


def test_one_handle_one_section_is_one_short_bracket_and_the_full_form_stays_in_the_appendix(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, appendix, _ = outputs(run_dir)
    assert "Acme owes the Lender a loan of $5,000,000 [A01 L3]." in section(report, levels.QUESTIONS[1])
    assert citations(report) == []
    assert "[a.txt | a.txt#l3]" not in report
    # The appendix keeps the full citations and whole quotes in its evidence.
    assert '"The Lender makes a loan of $5,000,000 to Acme Inc." | [a.txt | a.txt#l3]' in appendix
    assert "### A01 a.txt" in appendix


def test_an_unknown_handle_is_asked_once_then_stands_uncited_and_counted(tmp_path):
    def writer(user):
        return Fake.writer(user) + " The room also holds a side letter [A99 L4]."
    gateway = Fake(writer=writer)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, record = outputs(run_dir)
    assert len(gateway.of("cite")) == 1
    assert "side letter" in gateway.of("cite")[0]["user"]
    assert "The room also holds a side letter." in section(report, levels.QUESTIONS[1])
    assert record["failures"]["uncited"] == 1


def test_an_unknown_line_is_a_citation_failure_and_a_good_fix_is_kept(tmp_path):
    def writer(user):
        return "Acme owes the Lender a loan of $5,000,000 [A01 L400]."
    def cite(user):
        return json.dumps({"fixes": [{"n": 1, "text": "Acme owes the Lender a loan of $5,000,000 [A01 L3]."}]})
    gateway = Fake(writer=writer, cite=cite)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, record = outputs(run_dir)
    assert "Acme owes the Lender a loan of $5,000,000 [A01 L3]." in section(report, levels.QUESTIONS[1])
    assert record["failures"]["uncited"] == 0
    assert record["sections"]["2"]["cite_fixed"] == 1


def test_a_wrong_number_is_sent_back_once_with_the_contract_text(tmp_path):
    def writer(user):
        return "The Lender lent Acme 987654321 dollars [A01 L3]."
    gateway = Fake(writer=writer)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    repairs = gateway.of("repair")
    assert len(repairs) == 1
    assert "The Lender makes a loan of $5,000,000 to Acme Inc." in repairs[0]["user"]
    report, _, record = outputs(run_dir)
    assert "987654321" not in report
    assert record["failures"]["kept_failing"] == 0
    assert record["sections"]["2"]["repaired"] == 1


def test_a_sentence_still_failing_after_its_one_repair_stands_and_is_counted(tmp_path):
    def writer(user):
        return "The Lender lent Acme 987654321 dollars [A01 L3]."
    gateway = Fake(writer=writer, repair=lambda user: json.dumps({"fixes": [{"n": 1, "text": "It is 987654321."}]}))
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, record = outputs(run_dir)
    assert len(gateway.of("repair")) == 1
    assert "The Lender lent Acme 987654321 dollars [A01 L3]." in expanded(report)
    assert record["failures"]["kept_failing"] == 1


def test_a_tagged_agreement_the_writer_skips_is_asked_once_with_its_paragraph(tmp_path):
    def writer(user):
        return "Acme owes nothing more here." if question_of(user) == 3 else Fake.writer(user)
    gateway = Fake(writer=writer, cover=lambda user: "")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    covers = [call for call in gateway.of("cover") if question_of(call["user"]) == 3]
    assert len(covers) == 1
    assert "Paragraph for b.txt" in covers[0]["user"]
    assert list(blocks_of(covers[0]["user"])) == ["A02"]
    report, appendix, record = outputs(run_dir)
    left = left_out_block(appendix)
    assert "b.txt" in left
    assert any(entry["handle"] == "A02" and 3 in entry["questions"] for entry in record["left_out"])
    assert record["sections"]["3"]["coverage_reasked"] == ["A02"]


def test_a_cover_reply_that_writes_the_agreement_puts_it_in_the_report(tmp_path):
    def writer(user):
        return "Acme owes nothing more here." if question_of(user) == 3 else Fake.writer(user)
    gateway = Fake(writer=writer)
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, appendix, record = outputs(run_dir)
    assert "[A02 L3]" in section(report, levels.QUESTIONS[2])
    assert not any(entry["handle"] == "A02" and 3 in entry["questions"] for entry in record["left_out"])
    # The writer's own sentence is kept: the cover adds and never replaces.
    assert "Acme owes nothing more here." in section(report, levels.QUESTIONS[2])


def test_an_agreement_no_section_cites_is_listed_in_left_out(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    _, appendix, record = outputs(run_dir)
    # d.txt is tagged for no question and no writer cites it.
    assert "d.txt" in left_out_block(appendix)
    assert any(entry["handle"] == "A04" and entry["questions"] == [] for entry in record["left_out"])


# ---------------------------------------------------------------- large rooms


def test_writer_groups_keep_every_agreement_once_in_order_under_the_budget():
    gateway = Fake(counter=lambda system, messages: (len(system) + sum(len(m["content"]) for m in messages)) // 4)
    blocks = [(f"A{n:02d}", f"A{n:02d} | doc{n}.txt\nParagraph: " + "word " * (50 + 13 * n)) for n in range(1, 21)]
    budget = 1200
    groups = levels.writer_groups(2, ["A03", "A07"], blocks, gateway, HAIKU, budget)
    assert len(groups) > 1
    handles = [handle for group, _ in groups for handle in group]
    assert handles == [handle for handle, _ in blocks]
    for group, tokens in groups:
        assert tokens <= budget
        assert tokens == gateway.count_tokens(HAIKU, levels.WRITER_SYSTEM, [
            {"role": "user", "content": levels.writer_user(2, ["A03", "A07"], [b for b in blocks if b[0] in group])}])


def test_a_room_over_the_budget_is_written_by_groups_then_merged(tmp_path, monkeypatch):
    counter = lambda system, messages: (len(system) + sum(len(m["content"]) for m in messages)) // 4
    monkeypatch.setattr(levels, "GROUP_BUDGET", counter(levels.WRITER_SYSTEM, [{"content": ""}]) + 60)
    gateway = Fake(counter=counter)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    writers = gateway.of("writer")
    assert len(writers) > 1
    seen = [handle for call in writers for handle in blocks_of(call["user"])]
    assert sorted(seen) == ["A01", "A02", "A03", "A04"] and len(seen) == 4
    for call in writers:
        assert counter(levels.WRITER_SYSTEM, [{"content": call["user"]}]) <= levels.GROUP_BUDGET
    merges = gateway.of("merge")
    assert len(merges) == 1
    report, _, record = outputs(run_dir)
    assert "[A01 L3]" in section(report, levels.QUESTIONS[1])
    assert record["sections"]["2"]["groups"] == len(writers)


# ---------------------------------------------------------------- nothing is deleted


def test_no_reply_anywhere_loses_nothing(tmp_path):
    def none(user):
        raise NoReply("no reply", tokens_in=10, tokens_out=0, seconds=0.1)
    gateway = Fake(paragraph=none, writer=none, merge=none, cover=none, cite=none, repair=none, recommend=none)
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, appendix, record = outputs(run_dir)
    assert record["counter"]["lost"] == 0
    for doc, raws in RAW.items():
        for raw in raws:
            assert appendix.count(raw["finding"].rstrip(".")) == 1, raw["finding"]
    assert {entry["handle"] for entry in record["left_out"]} == {"A01", "A02", "A03", "A04"}


def test_every_note_item_is_in_the_appendix_exactly_once_with_its_quote(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    _, appendix, record = outputs(run_dir)
    for doc, raws in RAW.items():
        for raw in raws:
            assert appendix.count(raw["finding"].rstrip(".")) == 1, raw["finding"]
            if raw["line"] <= len(DOCS[doc]):
                assert f'"{DOCS[doc][raw["line"] - 1]}"' in appendix
    assert record["counter"] == {**record["counter"], "items": 9, "placed_appendix": 9, "lost": 0}
    assert "c.txt" in appendix.split(f"## {levels.REQUEST_HEADING}", 1)[1]


def test_every_call_has_the_full_reply_cap_and_redraw_off(tmp_path):
    gateway = Fake()
    run(tmp_path, gateway)
    assert gateway.calls
    for call in gateway.calls:
        assert call["max_tokens"] == risknotes.MAX_TOKENS
        assert call["redraw"] is False


# ---------------------------------------------------------------- level 3


def test_the_recommendation_line_heads_the_report(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, _, record = outputs(run_dir)
    assert len(gateway.of("recommend")) == 1
    recommend = gateway.of("recommend")[0]["user"]
    for question in levels.QUESTIONS:
        assert question in recommend
    top = section(report, levels.SUMMARY_HEADING)
    assert any(line.startswith(f"{RECOMMENDATION} Hold back $5,000,000") for line in top.splitlines())
    assert "[A01 L3]" in top
    headings = [line[3:] for line in report.splitlines() if line.startswith("## ")]
    assert headings == [levels.SUMMARY_HEADING, *levels.QUESTIONS, levels.NOTES_HEADING]
    assert record["recommendation"] is True


def test_questions_two_runs_only_question_two_and_no_level_three(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    assert [question_of(call["user"]) for call in gateway.of("writer")] == [2]
    assert gateway.of("recommend") == []
    report, _, record = outputs(run_dir)
    headings = [line[3:] for line in report.splitlines() if line.startswith("## ")]
    assert headings == [levels.QUESTIONS[1], levels.NOTES_HEADING]
    assert RECOMMENDATION not in report
    assert record["questions"] == [2]


# ---------------------------------------------------------------- the notes call


def test_risknotes_keeps_a_paragraph_and_questions_when_the_reply_has_them():
    reply = risknotes.parse_reply(json.dumps({"what": "A loan.", "paragraph": "A loan the sale defaults.",
                                              "questions": [1, 2], "items": []}))
    assert reply["paragraph"] == "A loan the sale defaults."
    assert reply["questions"] == [1, 2]
    old = risknotes.parse_reply(json.dumps({"what": "A loan.", "items": []}))
    assert old["what"] == "A loan."
    assert old.get("paragraph") is None


def test_a_fresh_note_carries_its_paragraph_and_questions():
    class One:
        def count_tokens(self, model, system, messages):
            return 100

        def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
            return Completion(text=__import__("json").dumps(
                {"what": "A loan.", "paragraph": "A loan the sale defaults.", "questions": [1, "2", 9],
                 "items": [{"line": 1, "end_line": 1, "tier": "high", "amount": None, "kind": "Debt",
                            "finding": "A loan."}]}), tokens_in=10, tokens_out=10, seconds=0.0, model=model)

    note = risknotes.note_document("a.txt", ["A loan of $5."], One(), None, HAIKU, "low")
    assert note["paragraph"] == "A loan the sale defaults."
    assert note["questions"] == [1, 2]
    assert "paragraph" in risknotes.SYSTEM and "questions" in risknotes.SYSTEM


def test_old_notes_without_paragraph_fields_still_load(tmp_path):
    _, notes_dir = make_room(tmp_path)
    notes = levels.load(notes_dir)
    assert [note["doc"] for note in notes] == sorted(DOCS)
    assert all(levels.note_paragraph(note) is None for note in notes)


# ---------------------------------------------------------------- the writer reads paragraphs


def test_no_writer_merge_or_cover_prompt_holds_item_lines(tmp_path, monkeypatch):
    counter = lambda system, messages: (len(system) + sum(len(m["content"]) for m in messages)) // 4
    monkeypatch.setattr(levels, "GROUP_BUDGET", counter(levels.WRITER_SYSTEM, [{"content": ""}]) + 60)
    def writer(user):
        return "Acme owes nothing more here." if question_of(user) == 3 else Fake.writer(user)
    gateway = Fake(counter=counter, writer=writer)
    code, _ = run(tmp_path, gateway)
    assert code == 0
    for step in ("writer", "merge", "cover"):
        assert gateway.of(step), step
        for call in gateway.of(step):
            assert not re.search(r"^(L\d+|No line):", call["user"], re.M), step


def test_a_seventy_agreement_room_under_the_budget_is_one_writer_call_per_question(tmp_path):
    room_dir, notes_dir = tmp_path / "room", tmp_path / "notes"
    room_dir.mkdir()
    notes_dir.mkdir()
    for n in range(1, 71):
        doc = f"doc{n:02d}.txt"
        lines = [f"AGREEMENT {n}", "", f"Acme owes party {n} the sum of ${n},000.", "",
                 "This agreement binds Acme after closing. " * 30]
        (room_dir / doc).write_text("\n".join(lines), encoding="utf-8")
        items = [risknotes.build_item(doc, lines, {"line": 3, "end_line": 3, "tier": "high", "amount": f"${n},000",
                                                   "kind": "Debt", "finding": f"Acme owes party {n} ${n},000."}),
                 risknotes.build_item(doc, lines, {"line": 5, "end_line": 5, "tier": "medium", "amount": None,
                                                   "kind": "Covenant", "finding": "The agreement binds Acme. " * 20})]
        note = {"doc": doc, "what": f"Agreement {n}.", "items": items, "unanchored": 0, "error": None,
                "paragraph": f"Agreement {n} has Acme owe party {n} ${n},000 that the sale does not touch. " * 12,
                "questions": [2] if n % 3 else [2, 4]}
        (notes_dir / f"{doc}.json").write_text(json.dumps(note), encoding="utf-8")
    counter = lambda system, messages: (len(system) + sum(len(m["content"]) for m in messages)) // 4
    gateway = Fake(counter=counter, writer=lambda user: " ".join(
        f"The agreement is in the room [{handle}]." for handle in tagged_of(user)), cover=lambda user: "")
    code = levels.main([str(room_dir), str(tmp_path / "run"), "--from-notes", str(notes_dir), "--model", HAIKU,
                        "--writer-model", HAIKU, "--yes"], gateway=gateway, ledger=write_ledger(tmp_path / "L.md"))
    assert code == 0
    writers = gateway.of("writer")
    assert sorted(question_of(call["user"]) for call in writers) == [1, 2, 3, 4, 5]
    assert gateway.of("merge") == []
    for call in writers:
        assert len(blocks_of(call["user"])) == 70
        tokens = counter(levels.WRITER_SYSTEM, [{"content": call["user"]}])
        assert 10_000 <= tokens <= 25_000, tokens


def test_a_handle_alone_resolves_to_the_section_carrying_the_sentence_figures(tmp_path):
    def writer(user):
        return ("The loan is repayable on December 31, 2006 [A01]. Acme owes the Lender $5,000,000 [A01]. "
                "A sale of Acme is a default under the loan [A01]. The loan is 987654321 dollars [A01].")
    gateway = Fake(writer=writer, repair=lambda user: json.dumps({"fixes": []}))
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, record = outputs(run_dir)
    body = section(report, levels.QUESTIONS[1])
    assert "The loan is repayable on December 31, 2006 [A01 L7]." in body
    assert "Acme owes the Lender $5,000,000 [A01 L3]." in body
    # No figure: one citation, the section of the document's first high item.
    assert "A sale of Acme is a default under the loan [A01 L5]." in body
    # A figure no section carries: the same one citation, and the repair is asked once.
    assert "The loan is 987654321 dollars [A01 L5]." in body
    assert len(gateway.of("repair")) == 1
    assert "The Lender makes a loan of $5,000,000 to Acme Inc." in gateway.of("repair")[0]["user"]
    assert record["failures"]["kept_failing"] == 1


def test_a_paragraph_prompt_quotes_only_high_and_medium_items(tmp_path):
    gateway = Fake()
    run(tmp_path, gateway)
    user = next(call["user"] for call in gateway.of("paragraph") if "Contract: c.txt" in call["user"])
    assert '"Acme leases the premises at $10,000 a month."' in user
    assert "Schedule A of the lease is not attached." in user
    assert '"Schedule A is not attached to this copy."' not in user


# ---------------------------------------------------------------- one citation per handle


def test_two_figures_in_two_sections_of_one_document_render_two_citations(tmp_path):
    gateway = Fake(writer=lambda user: "Acme owes the Lender $5,000,000, repayable on December 31, 2006 [A01].")
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, _ = outputs(run_dir)
    assert ("Acme owes the Lender $5,000,000, repayable on December 31, 2006 [A01 L3, L7]."
            in section(report, levels.QUESTIONS[1]))


def test_a_handle_with_no_figure_renders_one_citation_and_falls_back_past_high_items(tmp_path):
    gateway = Fake(writer=lambda user: "Acme keeps a lease [A03]. Each party keeps a secret [A04]. "
                                       "A sale of Acme is a default [A01; A03].")
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    body = section(outputs(run_dir)[0], levels.QUESTIONS[1])
    # c.txt has no high item: its first item's section.
    assert "Acme keeps a lease [A03 L3]." in body
    assert "Each party keeps a secret [A04 L3]." in body
    assert "A sale of Acme is a default [A01 L5; A03 L3]." in body


# ---------------------------------------------------------------- the prompts


def test_the_writer_prompt_names_the_other_questions_and_the_word_limit():
    for question in levels.QUESTIONS:
        assert question in levels.WRITER_SYSTEM
    assert f"{levels.WRITER_WORDS} words" in levels.WRITER_SYSTEM
    assert f"{levels.WRITER_WORDS} words" in levels.MERGE_SYSTEM
    assert "only" in levels.WRITER_SYSTEM


def test_the_repair_prompt_fixes_or_drops_a_figure_and_writes_nothing_about_what_the_text_lacks(tmp_path):
    assert levels.REPAIR_SYSTEM != room.REPAIR_SYSTEM
    assert "does not say" in levels.REPAIR_SYSTEM
    assert "drop" in levels.REPAIR_SYSTEM
    gateway = Fake(writer=lambda user: "The Lender lent Acme 987654321 dollars [A01 L3].")
    code, _ = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    assert len(gateway.of("repair")) == 1


# ---------------------------------------------------------------- the figure check


def no_figure_for_a01(user):
    """A writer that cites A01 for question 2 without its $5,000,000, and the fake writer elsewhere."""
    if question_of(user) == 2:
        return "Acme has a loan from the Lender [A01]."
    return Fake.writer(user)


def test_figure_questions_are_one_and_two():
    assert levels.FIGURE_QUESTIONS == (1, 2)
    assert "without their figures" in levels.COVER_SYSTEM


def test_an_agreement_cited_without_its_figure_goes_back_and_a_reply_with_it_clears_left_out(tmp_path):
    gateway = Fake(writer=no_figure_for_a01)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    covers = gateway.of("cover")
    assert len(covers) == 1
    assert list(blocks_of(covers[0]["user"])) == ["A01"]
    assert "Paragraph for a.txt" in covers[0]["user"]
    report, appendix, record = outputs(run_dir)
    body = section(report, levels.QUESTIONS[1])
    # The cover adds and never replaces.
    assert "Acme has a loan from the Lender [A01 L5]." in body
    assert "Acme owes the Lender a loan of $5,000,000 [A01 L3]." in body
    assert record["sections"]["2"]["figure_reasked"] == ["A01"]
    assert record["sections"]["2"]["unfigured"] == []
    assert "A01" not in [entry["handle"] for entry in record["left_out"]]
    assert "a.txt" not in left_out_block(appendix)
    assert all(entry["unfigured"] == [] for entry in record["left_out"])


def test_a_cover_reply_without_the_figure_leaves_the_agreement_listed_without_its_figures(tmp_path):
    gateway = Fake(writer=no_figure_for_a01, cover=lambda user: "")
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    assert len(gateway.of("cover")) == 1
    _, appendix, record = outputs(run_dir)
    assert record["sections"]["2"]["figure_reasked"] == ["A01"]
    assert record["sections"]["2"]["unfigured"] == ["A01"]
    entry = next(entry for entry in record["left_out"] if entry["handle"] == "A01")
    assert entry["unfigured"] == [2]
    assert entry["questions"] == []
    lines = [line for line in left_out_block(appendix).splitlines() if line.startswith("- A01 ")]
    assert len(lines) == 1
    assert "cited in question 2 without its figures" in lines[0]
    assert record["counter"]["lost"] == 0


def test_an_agreement_whose_items_carry_no_amount_is_never_sent_back_for_figures(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway, "--questions", "2",
                        paragraphs={"d.txt": {"paragraph": "The nondisclosure agreement.", "questions": [2]}})
    assert code == 0
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["tagged"] == ["A01", "A04"]
    assert record["sections"]["2"]["cited"] == ["A01", "A04"]
    assert gateway.of("cover") == []
    assert record["sections"]["2"]["figure_reasked"] == []
    assert record["sections"]["2"]["unfigured"] == []


def test_question_three_is_never_figure_checked(tmp_path):
    def writer(user):
        return "Acme gives a guaranty for its subsidiary [A02]." if question_of(user) == 3 else Fake.writer(user)
    gateway = Fake(writer=writer)
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    assert [call for call in gateway.of("cover") if question_of(call["user"]) == 3] == []
    _, _, record = outputs(run_dir)
    assert record["sections"]["3"]["figure_reasked"] == []
    assert record["sections"]["3"]["unfigured"] == []
    assert not any(entry["handle"] == "A02" for entry in record["left_out"])


def test_an_uncited_and_an_unfigured_agreement_go_back_in_one_cover_call(tmp_path):
    gateway = Fake(writer=no_figure_for_a01)
    code, run_dir = run(tmp_path, gateway, "--questions", "2",
                        paragraphs={"c.txt": {"paragraph": "The lease of the premises.", "questions": [2]}})
    assert code == 0
    covers = gateway.of("cover")
    assert len(covers) == 1
    assert sorted(blocks_of(covers[0]["user"])) == ["A01", "A03"]
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["coverage_reasked"] == ["A03"]
    assert record["sections"]["2"]["figure_reasked"] == ["A01"]
    assert record["sections"]["2"]["left_out"] == []
    assert record["sections"]["2"]["unfigured"] == []

# ---------------------------------------------------------------- defined names and handles in prose

ANI_LINE = 'Adaptive Networks, Inc., a Delaware corporation ("ANI") is the Lender.'


def test_defined_names_pairs_a_short_name_with_the_full_name_before_it():
    assert levels.defined_names(ANI_LINE) == [("ANI", "Adaptive Networks, Inc.")]
    assert levels.defined_names('This is made by New Visual Corporation (the "NVC") and others.') == \
        [("NVC", "New Visual Corporation")]


def test_a_role_word_is_never_a_defined_name():
    assert levels.defined_names('Acme Holdings Inc. (the "COMPANY") and Bob Lee (the "MAKER").') == []


def test_defined_names_reads_hereinafter_and_curly_quotes_in_order_and_once():
    text = ('Zeta Omega Partners (hereinafter referred to as "ZOP") and Blue River Capital '
            '(\u201cBRC\u201d) agree. Zeta Omega Partners (hereinafter "ZOP") again.')
    assert levels.defined_names(text) == [("ZOP", "Zeta Omega Partners"), ("BRC", "Blue River Capital")]
    assert levels.defined_names("") == []


def with_ani(monkeypatch):
    monkeypatch.setitem(DOCS, "a.txt", DOCS["a.txt"] + ["", ANI_LINE])


def test_a_writer_prompt_holds_the_defined_names_line_only_for_an_agreement_that_defines_one(tmp_path, monkeypatch):
    with_ani(monkeypatch)
    gateway = Fake()
    code, _ = run(tmp_path, gateway)
    assert code == 0
    for call in gateway.of("writer"):
        user = call["user"]
        assert "A01 | a.txt\nParagraph: " in user
        assert user.count("Defined names: Adaptive Networks, Inc. (ANI)") == 1
        a01 = user.split("A01 | a.txt\n", 1)[1].split("\n\n", 1)[0]
        assert "Defined names: Adaptive Networks, Inc. (ANI)" in a01
        for other in ("A02 | b.txt", "A03 | c.txt", "A04 | d.txt"):
            assert "Defined names" not in user.split(other + "\n", 1)[1].split("\n\n", 1)[0]


def test_no_defined_names_line_in_a_room_that_defines_none(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    assert all("Defined names" not in call["user"] for call in gateway.calls)
    _, _, record = outputs(run_dir)
    assert all(entry["names"] == [] for entry in record["paragraphs"].values())


def test_room_json_paragraphs_carry_the_names(tmp_path, monkeypatch):
    with_ani(monkeypatch)
    code, run_dir = run(tmp_path, Fake())
    assert code == 0
    _, _, record = outputs(run_dir)
    assert record["paragraphs"]["a.txt"]["names"] == [["ANI", "Adaptive Networks, Inc."]]
    assert record["paragraphs"]["b.txt"]["names"] == []


def test_the_agreement_block_lists_several_names_and_none_for_an_agreement_without():
    base = {"handle": "A07", "doc": "x.txt", "paragraph": "P."}
    assert levels.agreement_block({**base, "names": [["ANI", "Adaptive Networks, Inc."],
                                                     ["NVC", "New Visual Corporation"]]}).endswith(
        "\nDefined names: Adaptive Networks, Inc. (ANI); New Visual Corporation (NVC)")
    assert "Defined names" not in levels.agreement_block({**base, "names": []})
    assert "Defined names" not in levels.agreement_block(base)


def test_the_writer_merge_and_cover_prompts_ask_for_the_full_name_first_and_no_handle_in_prose():
    for system in (levels.WRITER_SYSTEM, levels.MERGE_SYSTEM, levels.COVER_SYSTEM):
        assert "in full the first time" in system
        assert "Adaptive Networks, Inc. (ANI)" in system
        assert "only inside a citation bracket, never in the prose" in system
    assert "only inside a citation bracket, never in the prose" in levels.RECOMMEND_SYSTEM


def test_a_handle_in_the_prose_is_counted_in_its_section_and_in_failures(tmp_path):
    def writer(user):
        return "Acme owes the Lender a loan of $5,000,000 under A02 [A01 L3]."
    code, run_dir = run(tmp_path, Fake(writer=writer), "--questions", "2")
    assert code == 0
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["handles_in_prose"] == 1
    assert record["failures"]["handles_in_prose"] == 1


def test_a_handle_only_inside_a_citation_bracket_counts_zero(tmp_path):
    code, run_dir = run(tmp_path, Fake())
    assert code == 0
    _, _, record = outputs(run_dir)
    assert all(entry["handles_in_prose"] == 0 for entry in record["sections"].values())
    assert record["level_3"]["handles_in_prose"] == 0
    assert record["failures"]["handles_in_prose"] == 0


# ---------------------------------------------------------------- an agreement's own figures

FEE = "$100,000"


def share_fee(monkeypatch, sharers: list[str], own_for_a01: bool = True) -> None:
    """Gives each document in sharers a medium item carrying the fee, so that many agreements carry
    one figure. A01 keeps its own $5,000,000 loan where own_for_a01 is true, and loses its amount
    where it is not."""
    docs = {doc: list(lines) for doc, lines in DOCS.items()}
    raw = {doc: [dict(item) for item in items] for doc, items in RAW.items()}
    docs["a.txt"][6] = f"The loan is repayable on December 31, 2006, with a fee of {FEE}."
    docs["b.txt"][2] = f"Acme guarantees the obligations of its subsidiary up to $2,000,000 and pays {FEE}."
    docs["d.txt"][2] = f"Each party keeps the other's information confidential and pays {FEE}."
    raw["a.txt"][2]["amount"] = FEE
    raw["b.txt"][0]["amount"] = f"$2,000,000 and {FEE}"
    raw["d.txt"][0].update({"tier": "medium", "amount": FEE})
    if not own_for_a01:
        raw["a.txt"][0]["amount"] = None
    for doc in ("a.txt", "b.txt", "d.txt"):
        if doc != "a.txt" and doc not in sharers:
            raw[doc] = [dict(item) for item in RAW[doc]]
            docs[doc] = list(DOCS[doc])
    monkeypatch.setitem(globals(), "DOCS", docs)
    monkeypatch.setitem(globals(), "RAW", raw)


def agreement_with(handle: str, *amounts: str) -> dict:
    items = [{"tier": "medium", "amount": amount, "finding": "x"} for amount in amounts]
    return {"handle": handle, "items": items, "questions": [2]}


def fee_writer(user):
    return f"Acme owes a fee of {FEE} on the loan [A01]." if question_of(user) == 2 else Fake.writer(user)


def test_a_figure_three_agreements_share_is_not_an_own_figure():
    found = [agreement_with("A01", "$5,000,000", FEE), agreement_with("A02", FEE), agreement_with("A03", FEE)]
    assert levels.OWN_FIGURE_LIMIT == 2
    assert levels.wanted_figures(found[0], found) == ["5000000"]


def test_a_figure_two_agreements_share_is_still_own_and_zero_cents_are_the_same_figure():
    found = [agreement_with("A01", "$5,000,000", FEE), agreement_with("A02", "$100,000.00")]
    assert levels.wanted_figures(found[0], found) == ["5000000", "100000"]
    assert levels.wanted_figures(found[1], found) == ["100000.00"]


def test_an_agreement_with_no_own_figure_wants_all_its_figures():
    found = [agreement_with("A01", FEE), agreement_with("A02", FEE), agreement_with("A03", FEE)]
    assert levels.wanted_figures(found[0], found) == ["100000"]
    assert levels.wanted_figures(agreement_with("A09"), found) == []


def test_citing_only_a_shared_figure_goes_back_with_the_own_figure_on_the_figures_line(tmp_path, monkeypatch):
    share_fee(monkeypatch, ["b.txt", "d.txt"])
    gateway = Fake(writer=fee_writer)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    covers = gateway.of("cover")
    assert len(covers) == 1
    figures_line = next(line for line in covers[0]["user"].splitlines() if line.startswith("Figures: "))
    assert "$5,000,000" in figures_line
    assert FEE not in figures_line
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["figure_reasked"] == ["A01"]
    assert record["sections"]["2"]["figured"] == ["A01"]
    assert record["sections"]["2"]["unfigured"] == []


def test_citing_the_own_figure_is_enough(tmp_path, monkeypatch):
    share_fee(monkeypatch, ["b.txt", "d.txt"])
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    assert gateway.of("cover") == []
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["figure_reasked"] == []
    assert record["sections"]["2"]["figured"] == ["A01"]


def test_a_figure_shared_by_exactly_two_agreements_is_own_so_citing_it_is_enough(tmp_path, monkeypatch):
    share_fee(monkeypatch, ["b.txt"])
    gateway = Fake(writer=fee_writer)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    assert gateway.of("cover") == []
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["figure_reasked"] == []
    assert record["sections"]["2"]["figured"] == ["A01"]


def test_an_agreement_with_only_shared_figures_is_figured_by_any_of_them(tmp_path, monkeypatch):
    share_fee(monkeypatch, ["b.txt", "d.txt"], own_for_a01=False)
    gateway = Fake(writer=fee_writer)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    assert gateway.of("cover") == []
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["figured"] == ["A01"]
    assert record["sections"]["2"]["unfigured"] == []


def test_the_counter_agrees_with_the_section_under_the_own_figure_rule(tmp_path, monkeypatch):
    share_fee(monkeypatch, ["b.txt", "d.txt"])
    gateway = Fake(writer=fee_writer, cover=lambda user: "")
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["unfigured"] == ["A01"]
    assert record["counter"]["lost"] == 0
    found = [agreement_with("A01", "$5,000,000", FEE), agreement_with("A02", FEE), agreement_with("A03", FEE)]
    for other in found[1:]:
        other["questions"] = []
    records = {2: {"cited": ["A01"], "figured": [], "unfigured": []}}
    everyone = {"A01", "A02", "A03"}
    assert levels.coverage_losses(found, records, everyone, []) == ["A01 question 2 figures"]
    records[2]["unfigured"] = ["A01"]
    left_out = [{"handle": "A01", "questions": [], "unfigured": [2]}]
    assert levels.coverage_losses(found, records, everyone, left_out) == []


# ---------------------------------------------------------------- numbered endnotes


def test_a_body_sentence_ends_with_a_numbered_marker_and_the_notes_name_its_source(tmp_path):
    gateway = Fake(writer=lambda user: "Acme owes the Lender a loan of $5,000,000 [A01 L3].")
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, _ = outputs(run_dir)
    assert "Acme owes the Lender a loan of $5,000,000 [1]." in raw_section(report, levels.QUESTIONS[1])
    assert endnotes(report) == {1: "A01 a.txt, lines 3"}
    assert not re.search(r"A\d+ L\d+", raw_body(report))


def test_the_same_handle_and_lines_reuse_one_number_and_a_sentence_on_two_sources_lists_both(tmp_path):
    def writer(user):
        return ("Acme owes the Lender a loan of $5,000,000 [A01 L3]. "
                "A sale of Acme is a default [A01 L5; A03 L3]. "
                "The loan is a debt of $5,000,000 [A01 L3].")
    gateway = Fake(writer=writer)
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, _ = outputs(run_dir)
    body = raw_section(report, levels.QUESTIONS[1])
    assert "Acme owes the Lender a loan of $5,000,000 [1]." in body
    assert "A sale of Acme is a default [2, 3]." in body
    assert "The loan is a debt of $5,000,000 [1]." in body
    assert endnotes(report) == {1: "A01 a.txt, lines 3", 2: "A01 a.txt, lines 5", 3: "A03 c.txt, lines 3"}


def test_one_handle_with_two_lines_is_one_endnote(tmp_path):
    gateway = Fake(writer=lambda user: "Acme owes the Lender $5,000,000, repayable on December 31, 2006 [A01].")
    code, run_dir = run(tmp_path, gateway, "--questions", "2")
    assert code == 0
    report, _, _ = outputs(run_dir)
    assert "repayable on December 31, 2006 [1]." in raw_section(report, levels.QUESTIONS[1])
    assert endnotes(report) == {1: "A01 a.txt, lines 3, 7"}


def test_numbers_run_through_the_summary_first_then_the_sections_and_notes_come_last(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, appendix, _ = outputs(run_dir)
    notes = endnotes(report)
    assert list(notes) == list(range(1, len(notes) + 1))
    # The summary comes first, so its source is number 1.
    assert "[1]" in raw_section(report, levels.SUMMARY_HEADING)
    assert notes[1] == "A01 a.txt, lines 3"
    # Each marker's first appearance in the body is the next unused number.
    seen = []
    for group in re.findall(r"\[(\d+(?:, \d+)*)\]", raw_body(report)):
        for n in map(int, group.split(", ")):
            if n not in seen:
                seen.append(n)
    assert seen == list(range(1, len(notes) + 1))
    # Notes is the last section, after every question section and after any Left out heading.
    headings = [line[3:] for line in report.splitlines() if line.startswith("## ")]
    assert headings[-1] == levels.NOTES_HEADING
    assert report.rfind("\n## Left out") < report.rfind("\n## " + levels.NOTES_HEADING)
    # Each line names the handle and the appendix's document name for it.
    docs = dict(re.findall(r"^### (A\d+) (\S+)$", appendix, re.M))
    for text in notes.values():
        handle, doc = text.split(",")[0].split(" ")
        assert docs[handle] == doc


def test_a_scorer_that_cuts_the_report_at_left_out_still_gets_the_whole_body(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, _, _ = outputs(run_dir)
    cut = report.split("\n## Left out", 1)[0]
    assert levels.QUESTIONS[-1] in cut
    assert re.search(r"A\d+ L\d+", raw_body(report)) is None


# ---------------------------------------------------------------- the gap step


GAP_SENTENCE = "Schedule A of the lease is not attached to this copy"


def test_a_gap_reply_lands_as_the_last_paragraph_of_its_section_with_an_endnote(tmp_path):
    gateway = Fake(gap=lambda user: f"Q2: {GAP_SENTENCE} [A03 L5].")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    gaps = gateway.of("gap")
    assert len(gaps) == 1
    assert gaps[0]["model"] == HAIKU and gaps[0]["effort"] == levels.WRITER_EFFORT
    report, _, record = outputs(run_dir)
    body = section(report, levels.QUESTIONS[1]).strip()
    assert body.split("\n\n")[-1] == f"{GAP_SENTENCE} [A03 L5]."
    assert re.search(re.escape(GAP_SENTENCE) + r" \[\d+\]\.$", raw_section(report, levels.QUESTIONS[1]).strip())
    assert "A03 c.txt, lines 5" in endnotes(report).values()
    assert "A03" in record["sections"]["2"]["cited"]
    assert record["gap"]["calls"] >= 1
    assert record["gap"]["added"] == {"2": 1}
    assert record["gap"]["dropped"] == 0 and record["gap"]["empty"] is False
    assert record["counter"]["lost"] == 0


def test_a_none_gap_reply_changes_nothing(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    assert len(gateway.of("gap")) == 1
    report, _, record = outputs(run_dir)
    assert section(report, levels.QUESTIONS[1]).strip() == "Acme owes the Lender a loan of $5,000,000 [A01 L3]."
    assert record["gap"]["empty"] is True
    assert record["gap"]["added"] == {} and record["gap"]["dropped"] == 0
    assert record["sections"]["2"]["cited"] == ["A01"]


def test_a_gap_sentence_citing_no_agreement_goes_through_the_cite_call_and_is_dropped(tmp_path):
    gateway = Fake(gap=lambda user: "Q2: The landlord must consent to a sale of Acme [A99 L4].")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    assert any("landlord must consent" in call["user"] for call in gateway.of("cite"))
    report, _, record = outputs(run_dir)
    assert "landlord must consent" not in report
    assert "A99" not in report
    assert record["gap"]["added"] == {}
    assert record["gap"]["dropped"] == 1


def test_a_gap_sentence_whose_citation_is_repaired_is_printed(tmp_path):
    def cite(user):
        return json.dumps({"fixes": [{"n": int(n), "text": f"{GAP_SENTENCE} [A03 L5]."}
                                     for n in re.findall(r"^(\d+)\. Sentence: ", user, re.M)]})
    gateway = Fake(gap=lambda user: f"Q2: {GAP_SENTENCE} [A99 L4].", cite=cite)
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, _, record = outputs(run_dir)
    assert f"{GAP_SENTENCE} [A03 L5]." in section(report, levels.QUESTIONS[1])
    assert "A99" not in report
    assert record["gap"]["added"] == {"2": 1}


def test_the_gap_prompt_holds_the_sections_and_paragraphs_and_no_appendix_lines(tmp_path):
    gateway = Fake()
    code, _ = run(tmp_path, gateway)
    assert code == 0
    user = gateway.of("gap")[0]["user"]
    # The sections as written, each sentence with its handle and lines.
    assert "Acme owes the Lender a loan of $5,000,000 [A01 L3]." in user
    for question in levels.QUESTIONS:
        assert question in user
    # Every agreement's handle, document and paragraph.
    blocks = blocks_of(user)
    assert [block["doc"] for block in blocks.values()] == sorted(DOCS)
    for doc in DOCS:
        assert f"Paragraph for {doc}: the deal and the money it carries." in user
    # No item line or quote of the appendix.
    assert "[medium; Debt and security]" not in user
    assert "The Lender makes a loan of $5,000,000 to Acme Inc." not in user
    assert "Schedule A of the lease is not attached." not in user
    assert "### " not in user


UNFIGURED_HEADING = "The agreements the sections cite without their figures:"


def test_the_gap_prompt_lists_the_figure_blocks_it_is_given_and_omits_the_heading_otherwise():
    found = [{"handle": "A01", "doc": "a.txt", "paragraph": "A paragraph.", "questions": [1], "names": []}]
    sections = {1: [[]]}
    plain_user = levels.gap_user(sections, found)
    assert UNFIGURED_HEADING not in plain_user
    assert levels.gap_user(sections, found, []) == plain_user
    given = levels.gap_user(sections, found, ["BLOCK ONE\nFigures: $5", "BLOCK TWO\nFigures: $7"])
    assert given.startswith(plain_user)
    assert given.endswith(f"{UNFIGURED_HEADING}\n\nBLOCK ONE\nFigures: $5\n\nBLOCK TWO\nFigures: $7")


def test_the_gap_system_asks_for_the_terms_of_agreements_cited_without_their_figures():
    assert UNFIGURED_HEADING.rstrip(":") in levels.GAP_SYSTEM
    assert "terms and figures" in levels.GAP_SYSTEM


def test_the_gap_call_is_handed_the_figure_block_of_an_agreement_cited_without_its_figures(tmp_path):
    gateway = Fake(writer=no_figure_for_a01, cover=lambda user: "")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    _, _, record = outputs(run_dir)
    assert record["sections"]["2"]["unfigured"] == ["A01"]
    assert record["gap"]["unfigured_given"] == 1
    user = gateway.of("gap")[0]["user"]
    assert UNFIGURED_HEADING in user
    tail = user.split(UNFIGURED_HEADING, 1)[1]
    assert list(blocks_of(tail)) == ["A01"]
    assert "Figures: " in tail


def test_the_gap_call_lists_no_figure_blocks_when_every_agreement_is_figured(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    assert UNFIGURED_HEADING not in gateway.of("gap")[0]["user"]
    _, _, record = outputs(run_dir)
    assert record["gap"]["unfigured_given"] == 0


def test_the_gap_call_is_replayed_from_saved_replies_at_no_cost(tmp_path):
    gateway = Fake(gap=lambda user: f"Q2: {GAP_SENTENCE} [A03 L5].")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    first, _, _ = outputs(run_dir)
    assert len(gateway.of("gap")) == 1
    assert GAP_SENTENCE in first
    again = Fake(gap=lambda user: (_ for _ in ()).throw(AssertionError("the gap call must replay")))
    code = levels.main([str(tmp_path / "room"), str(run_dir), "--from-notes", str(tmp_path / "notes"),
                        "--model", HAIKU, "--writer-model", HAIKU, "--yes"],
                       gateway=again, ledger=write_ledger(tmp_path / "LEDGER2.md"))
    assert code == 0
    assert again.of("gap") == []
    report, _, record = outputs(run_dir)
    assert report == first
    assert record["dollars"] == 0


def test_the_writer_estimate_counts_the_gap_call():
    found = [{"handle": "A01", "doc": "a.txt", "paragraph": "A paragraph.", "questions": [1], "names": []}]

    class Counter:
        def count_tokens(self, model, system, messages):
            return None
    _, _, five = levels.writer_estimate(found, [1, 2, 3, 4, 5], Counter(), HAIKU)
    _, _, one = levels.writer_estimate(found, [1], Counter(), HAIKU)
    # Five writer calls and three fix calls a question, the recommendation and its fix, the gap
    # call with its cite and repair calls, and the base call with its cite and repair calls.
    assert five == 5 * 4 + 2 + 3 + 3
    assert one == 4
    assert levels.fresh_writer_estimate(1, [1, 2, 3, 4, 5])[2] == 5 * 4 + 2 + 3 + 3


# ---------------------------------------------------------------- what the business rests on


BASE_HEADING = "What does the business rest on?"
BASE_SENTENCE = "Acme leases the premises at $10,000 a month"


def base_reply(user):
    return f"{BASE_SENTENCE} [A03 L3]."


def test_a_base_reply_opens_the_report_under_its_heading_with_endnotes(tmp_path):
    gateway = Fake(base=base_reply)
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    bases = gateway.of("base")
    assert len(bases) == 1
    assert bases[0]["model"] == HAIKU and bases[0]["effort"] == levels.WRITER_EFFORT
    report, _, record = outputs(run_dir)
    headings = [line[3:] for line in report.splitlines() if line.startswith("## ")]
    assert headings == [levels.SUMMARY_HEADING, BASE_HEADING, *levels.QUESTIONS, levels.NOTES_HEADING]
    assert section(report, BASE_HEADING).strip() == f"{BASE_SENTENCE} [A03 L3]."
    # The summary's source is number 1, the opening section's the next.
    assert raw_section(report, BASE_HEADING).strip() == f"{BASE_SENTENCE} [2]."
    assert endnotes(report)[2] == "A03 c.txt, lines 3"
    assert record["base"]["added"] == 1
    assert record["base"]["cited"] == ["A03"]
    assert record["base"]["dropped"] == 0 and record["base"]["empty"] is False
    assert record["base"]["calls"] >= 1
    # The opening section is no question: no coverage or figure record is kept for it.
    assert "0" not in record["sections"]
    assert record["counter"]["lost"] == 0


def test_the_base_prompt_holds_every_paragraph_and_no_appendix_lines(tmp_path):
    gateway = Fake()
    code, _ = run(tmp_path, gateway)
    assert code == 0
    user = gateway.of("base")[0]["user"]
    blocks = blocks_of(user)
    assert [block["doc"] for block in blocks.values()] == sorted(DOCS)
    for doc in DOCS:
        assert f"Paragraph for {doc}: the deal and the money it carries." in user
    assert "[medium; Debt and security]" not in user
    assert "The Lender makes a loan of $5,000,000 to Acme Inc." not in user
    assert "Schedule A of the lease is not attached." not in user
    assert "### " not in user


def test_the_base_system_asks_for_term_renewal_exclusivity_and_payment():
    system = levels.BASE_SYSTEM
    for words in ("revenue", "renew", "exclusiv", "paid", "NONE", "[A07 L130]"):
        assert words in system


def test_a_none_base_reply_writes_no_opening_section_and_changes_nothing(tmp_path):
    gateway = Fake()
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    assert len(gateway.of("base")) == 1
    assert gateway.of("cite") == []
    report, _, record = outputs(run_dir)
    assert BASE_HEADING not in report
    headings = [line[3:] for line in report.splitlines() if line.startswith("## ")]
    assert headings == [levels.SUMMARY_HEADING, *levels.QUESTIONS, levels.NOTES_HEADING]
    assert section(report, levels.QUESTIONS[1]).strip() == "Acme owes the Lender a loan of $5,000,000 [A01 L3]."
    assert record["base"]["empty"] is True
    assert record["base"]["added"] == 0 and record["base"]["dropped"] == 0


def test_a_base_sentence_citing_no_agreement_goes_through_the_cite_call_and_is_dropped(tmp_path):
    gateway = Fake(base=lambda user: "Acme is the exclusive manager of the network in its area.")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    assert any("exclusive manager" in call["user"] for call in gateway.of("cite"))
    report, _, record = outputs(run_dir)
    assert "exclusive manager" not in report
    assert BASE_HEADING not in report
    assert record["base"]["added"] == 0
    assert record["base"]["dropped"] == 1
    assert record["base"]["uncited"] == 1


def test_the_gap_prompt_shows_the_opening_section_under_its_heading(tmp_path):
    gateway = Fake(base=base_reply)
    code, _ = run(tmp_path, gateway)
    assert code == 0
    user = gateway.of("gap")[0]["user"]
    assert BASE_HEADING in user
    opening = user.split(BASE_HEADING, 1)[1].split("Question 1:", 1)[0]
    assert f"{BASE_SENTENCE} [A03 L3]." in opening


def test_a_gap_point_for_the_opening_section_is_dropped_and_counted(tmp_path):
    gateway = Fake(base=base_reply, gap=lambda user: "Q0: Acme pays rent of $10,000 a month [A03 L3].")
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    report, _, record = outputs(run_dir)
    assert section(report, BASE_HEADING).strip() == f"{BASE_SENTENCE} [A03 L3]."
    assert record["gap"]["added"] == {}
    assert record["gap"]["dropped"] == 1


def test_with_some_questions_no_base_call_is_made(tmp_path):
    gateway = Fake(base=base_reply)
    code, run_dir = run(tmp_path, gateway, "--questions", "2,4")
    assert code == 0
    assert gateway.of("base") == []
    report, _, record = outputs(run_dir)
    assert BASE_HEADING not in report
    assert record.get("base") is None


def test_the_writer_estimate_counts_the_base_call(monkeypatch):
    found = [{"handle": "A01", "doc": "a.txt", "paragraph": "A paragraph.", "questions": [1], "names": []}]

    class Counter:
        def count_tokens(self, model, system, messages):
            return None
    before_in, before_out, before_calls = levels.writer_estimate(found, [1, 2, 3, 4, 5], Counter(), HAIKU)
    fresh_before = levels.fresh_writer_estimate(1, [1, 2, 3, 4, 5])
    monkeypatch.setattr(levels, "BASE_SYSTEM", getattr(levels, "BASE_SYSTEM", "") + " word" * 4000,
                        raising=False)
    after_in, after_out, after_calls = levels.writer_estimate(found, [1, 2, 3, 4, 5], Counter(), HAIKU)
    # The base prompt is in the tokens in, once.
    grown = after_in - before_in
    assert 0 < grown and grown == levels.estimate_tokens(levels.BASE_SYSTEM) - levels.estimate_tokens(
        levels.BASE_SYSTEM[:-len(" word" * 4000)])
    assert after_out == before_out and after_calls == before_calls == 5 * 4 + 2 + 3 + 3
    assert levels.fresh_writer_estimate(1, [1, 2, 3, 4, 5])[0] > fresh_before[0]
    # A subset of questions makes no base call.
    _, _, some = levels.writer_estimate(found, [1, 2], Counter(), HAIKU)
    assert some == 2 * 4


def test_the_base_call_is_replayed_from_saved_replies_at_no_cost(tmp_path):
    gateway = Fake(base=base_reply)
    code, run_dir = run(tmp_path, gateway)
    assert code == 0
    first, _, _ = outputs(run_dir)
    assert len(gateway.of("base")) == 1
    assert BASE_SENTENCE in first
    again = Fake(base=lambda user: (_ for _ in ()).throw(AssertionError("the base call must replay")))
    code = levels.main([str(tmp_path / "room"), str(run_dir), "--from-notes", str(tmp_path / "notes"),
                        "--model", HAIKU, "--writer-model", HAIKU, "--yes"],
                       gateway=again, ledger=write_ledger(tmp_path / "LEDGER2.md"))
    assert code == 0
    assert again.of("base") == []
    report, _, record = outputs(run_dir)
    assert report == first
    assert record["dollars"] == 0
