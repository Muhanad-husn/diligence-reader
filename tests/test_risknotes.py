"""The risk notes step: one contract, one call, a short answer that points at lines.

Every test here is free: the gateway is a fake, the ledger a temporary file, and the one real
document is read from the sealed room and never written.
"""

import json
import math
import re
from pathlib import Path

import pytest

from rlm import risknotes
from rlm.gateway import ClaudeCode, Completion, Gateway, NoReply, estimate_tokens
from rlm.ingest import read_text
from test_claude_code import FakeRunner, cli_reply
from test_phase2 import FakeTransport
from test_phase8_command import reply, write_ledger

SEALED_ROOM = Path("D:/RLM/runs/sealed-170/room")
SMALL = "2005-03-16_000095012405001591_k91388exv10w38.txt"
HAIKU_CODE = "claude-code/claude-haiku-5-5"


class FakeGateway:
    """Answers each call with the next of answers: a text, a Completion, or an exception to
    raise. counter, when given, is the route's free count of a prompt: counter(system, messages);
    without it the route has no counter and count_tokens answers None."""

    def __init__(self, answers, counter=None):
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.counter = counter
        self.counted: list[int] = []

    def count_tokens(self, model, system, messages):
        if self.counter is None:
            return None
        found = self.counter(system, messages)
        self.counted.append(found)
        return found

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
        self.calls.append({"model": model, "messages": [dict(m) for m in messages],
                           "max_tokens": max_tokens, "effort": effort, "redraw": redraw})
        answer = self.answers.pop(0) if self.answers else '{"what": "x", "items": []}'
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, Completion):
            return answer
        return Completion(text=answer, tokens_in=1000, tokens_out=100, seconds=0.5, model=model)


def real_count(factor):
    """A counter that finds a prompt at factor times its characters over four."""
    return lambda system, messages: int(
        (len(system) + sum(len(m["content"]) for m in messages)) / 4 * factor)


def item(line, end_line=None, finding="The lender may accelerate on a change of control.", **extra):
    found = {"line": line, "end_line": line if end_line is None else end_line, "tier": "high",
             "amount": "$5,000,000", "kind": "change of control", "finding": finding}
    found.update(extra)
    return found


def answer(*items, what="A loan agreement."):
    return json.dumps({"what": what, "items": list(items)})


def lines_of(count: int) -> list[str]:
    return [f"Section {n}. The   borrower shall\tpay ${n},000." for n in range(1, count + 1)]


# ---------------------------------------------------------------- line numbers


def test_line_prefixes_match_the_anchors_ingest_gives_a_real_room_document():
    path = SEALED_ROOM / SMALL
    if not path.exists():
        pytest.skip("the sealed room is not on this machine")
    lines = risknotes.read_lines(path)
    numbered = risknotes.numbered(lines, 1, len(lines)).split("\n")
    assert len(numbered) == len(lines)
    by_number = {int(re.match(r"L(\d+): ", row).group(1)): row for row in numbered}
    sections = read_text(path, SMALL)
    assert sections
    for section in sections:
        number = int(section.anchor.rsplit("#l", 1)[1])
        assert section.anchor == risknotes.anchor(SMALL, number)
        assert by_number[number] == f"L{number}: " + section.text.split("\n")[0]


# ---------------------------------------------------------------- one call, quotes built by code


def test_quote_and_anchor_are_built_from_the_documents_own_lines():
    lines = lines_of(10)
    gateway = FakeGateway([answer(item(3, 4))])
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high")

    assert len(gateway.calls) == 1
    assert gateway.calls[0]["max_tokens"] == risknotes.MAX_TOKENS >= 64000
    assert gateway.calls[0]["redraw"] is False
    user = gateway.calls[0]["messages"][-1]["content"]
    assert "L3: Section 3." in user and "L10: Section 10." in user
    [found] = note["items"]
    assert found["anchor"] == "a.txt#l3"
    assert found["quote"] == "Section 3. The borrower shall pay $3,000. Section 4. The borrower shall pay $4,000."
    assert found["unanchored"] is False
    assert note["what"] == "A loan agreement."
    assert note["usage"]["calls"] == 1
    assert note["usage"]["tokens_in"] == 1000 and note["usage"]["tokens_out"] == 100


def test_the_system_prompt_asks_for_pointers_not_quotes():
    system = risknotes.SYSTEM
    for word in ("line", "end_line", "tier", "amount", "kind", "finding", "what", "change"):
        assert word in system


def test_a_bad_line_is_asked_once_more_then_kept_unanchored_and_counted():
    lines = lines_of(10)
    gateway = FakeGateway([answer(item(2), item(999, finding="Lost line.")),
                           json.dumps({"items": [item(999, finding="Lost line.")]})])
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high")

    assert len(gateway.calls) == 2
    second = gateway.calls[1]["messages"]
    assert [m["role"] for m in second][-2:] == ["assistant", "user"]
    assert "999" in second[-1]["content"]
    assert len(note["items"]) == 2
    kept = [i for i in note["items"] if i["unanchored"]]
    assert len(kept) == 1 and kept[0]["finding"] == "Lost line." and kept[0]["anchor"] is None
    assert note["unanchored"] == 1
    assert note["usage"]["calls"] == 2


def test_a_bad_line_put_right_on_the_reask_is_anchored():
    lines = lines_of(10)
    gateway = FakeGateway([answer(item(0)), json.dumps({"items": [item(7)]})])
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high")
    [found] = note["items"]
    assert found["anchor"] == "a.txt#l7" and not found["unanchored"]
    assert note["unanchored"] == 0


def test_a_reply_cut_off_is_asked_once_more_then_an_error_for_that_part_and_never_halved():
    lines = lines_of(10)
    cut = NoReply("cut", tokens_in=5000, tokens_out=32000, cut_off=True)
    gateway = FakeGateway([cut, cut])
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high")
    assert len(gateway.calls) == 2
    assert gateway.calls[0]["messages"] == gateway.calls[1]["messages"]
    assert "cut off" in note["error"]
    assert note["items"] == []
    assert note["usage"]["tokens_out"] == 64000
    assert note["failed_parts"] == [[1, 10]]


def test_a_failed_part_is_retried_and_its_items_kept():
    # Fix 6: a part whose call fails is asked once more, and a reply on the retry is kept.
    lines = lines_of(10)
    gateway = FakeGateway([NoReply("none", tokens_in=10, tokens_out=0), answer(item(3)), answer(item(8))])
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high",
                                   ranges=[(1, 5, 100), (6, 10, 100)])
    assert len(gateway.calls) == 3
    assert [found["anchor"] for found in note["items"]] == ["a.txt#l3", "a.txt#l8"]
    assert note["error"] is None and note["failed_parts"] == []


def test_a_part_that_fails_twice_does_not_drop_the_rest_of_the_contract():
    lines = lines_of(10)
    gateway = FakeGateway(["not json", "still not json", answer(item(8))])
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high",
                                   ranges=[(1, 5, 100), (6, 10, 100)])
    assert len(gateway.calls) == 3
    assert [found["anchor"] for found in note["items"]] == ["a.txt#l8"]
    assert "lines 1 to 5" in note["error"]
    assert note["failed_parts"] == [[1, 5]]


# ---------------------------------------------------------------- the 100K line


def big_document(blocks: int, lines_per_block: int, width: int) -> list[str]:
    out = []
    for b in range(blocks):
        out += [f"{b:05d} " + "x" * width for _ in range(lines_per_block)]
        out.append("")
    return out


def test_a_document_under_the_line_is_never_split():
    lines = big_document(30, 40, 300)  # about 92,000 tokens
    assert risknotes.prompt_tokens("a.txt", lines, 1, len(lines)) < risknotes.PROMPT_LIMIT
    assert risknotes.parts("a.txt", lines) == [(1, len(lines))]


def test_a_document_over_the_line_is_split_at_section_boundaries_into_the_fewest_parts():
    lines = big_document(60, 40, 300)  # about 185,000 tokens
    whole = risknotes.prompt_tokens("a.txt", lines, 1, len(lines))
    assert whole == estimate_tokens(risknotes.SYSTEM) + estimate_tokens(
        risknotes.user_message("a.txt", lines, 1, len(lines)))
    assert whole > risknotes.PROMPT_LIMIT
    found = risknotes.parts("a.txt", lines)
    assert len(found) == -(-whole // risknotes.PROMPT_LIMIT) == 2
    assert found[0][0] == 1 and found[-1][1] == len(lines)
    for (_, last), (first, _) in zip(found, found[1:]):
        assert first == last + 1
        assert lines[first - 2] == ""  # each later part starts on a block after a blank line
    for first, last in found:
        assert risknotes.prompt_tokens("a.txt", lines, first, last) < risknotes.PROMPT_LIMIT


def test_each_part_is_its_own_call_with_the_documents_own_line_numbers():
    lines = big_document(60, 40, 300)
    found = risknotes.parts("a.txt", lines)
    gateway = FakeGateway([answer(item(5)), answer(item(found[1][0] + 2))], counter=real_count(1.0))
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high")
    assert len(gateway.calls) == 2
    assert f"L{found[1][0]}: " in gateway.calls[1]["messages"][-1]["content"]
    assert [i["anchor"] for i in note["items"]] == ["a.txt#l5", f"a.txt#l{found[1][0] + 2}"]


def test_the_factors_are_the_measured_ones():
    assert 1.4 <= risknotes.INPUT_FACTOR <= 1.7
    assert 0.25 <= risknotes.OUTPUT_FACTOR <= 0.4
    assert risknotes.MAX_TOKENS >= 64000


def test_a_66k_estimated_document_the_endpoint_counts_at_106k_is_split_on_the_real_count():
    lines = big_document(30, 40, 205)
    estimated = risknotes.prompt_tokens("a.txt", lines, 1, len(lines))
    # The system prompt asks for the paragraph and the questions too, which adds about 300 tokens.
    assert 65_000 <= estimated <= 68_000
    # With no counter the measured factor scales the estimate, and the split follows that scaled
    # estimate against the price step.
    scaled = estimated * risknotes.INPUT_FACTOR
    expected = 1 if scaled < risknotes.PROMPT_LIMIT else 2
    assert len(risknotes.plan_parts("a.txt", lines, FakeGateway([]), HAIKU_CODE)) == expected
    # The endpoint counts it at 106K, past the 100,000-token step: split, and each part counted.
    gateway = FakeGateway([], counter=real_count(106_342 / 65_966))
    found = risknotes.plan_parts("a.txt", lines, gateway, HAIKU_CODE)
    assert len(found) == 2
    assert found[0][0] == 1 and found[-1][1] == len(lines)
    assert all(tokens < risknotes.PROMPT_LIMIT for _, _, tokens in found)
    assert [tokens for _, _, tokens in found] == gateway.counted[-2:]
    for (_, last, _), (first, _, _) in zip(found, found[1:]):
        assert first == last + 1 and lines[first - 2] == ""


def test_a_document_the_endpoint_counts_under_the_step_is_one_part_and_one_count():
    lines = big_document(30, 40, 205)
    gateway = FakeGateway([], counter=real_count(1.2))
    assert risknotes.plan_parts("a.txt", lines, gateway, HAIKU_CODE) == [(1, len(lines), gateway.counted[0])]
    assert len(gateway.counted) == 1


def test_a_part_the_endpoint_counts_over_the_step_is_cut_again():
    lines = big_document(60, 40, 300)
    uniform = real_count(1.5)

    def denser_later(system, messages):
        # A part that starts at line 1 counts at 1.5, any later part at 2.4 (1.6 times that).
        first = "\nL1: " in messages[0]["content"]
        return uniform(system, messages) if first else int(uniform(system, messages) * 1.6)

    found = risknotes.plan_parts("a.txt", lines, FakeGateway([], counter=denser_later), HAIKU_CODE)
    assert len(found) >= 4
    assert all(tokens < risknotes.PROMPT_LIMIT for _, _, tokens in found)


def test_without_a_counter_the_estimate_uses_both_measured_factors():
    lines = big_document(2, 4, 100)
    gateway = FakeGateway([])
    [(first, last, tokens)] = risknotes.plan_parts("a.txt", lines, gateway, HAIKU_CODE)
    raw = risknotes.prompt_tokens("a.txt", lines, 1, len(lines))
    assert tokens == math.ceil(raw * risknotes.INPUT_FACTOR) > raw
    tokens_in, tokens_out, calls = risknotes.totals([[(first, last, tokens)]])
    assert (tokens_in, calls) == (tokens, 1)
    assert tokens_out == round(tokens * risknotes.OUTPUT_FACTOR)


def test_with_a_counter_the_printed_estimate_is_the_count(tmp_path, capsys):
    room = small_room(tmp_path)
    gateway = FakeGateway([AssertionError("nothing may be sent")], counter=lambda system, messages: 5000)
    code = risknotes.main([str(room), str(tmp_path / "out"), "--docs", "a.txt", "b.txt", "--model", HAIKU_CODE],
                          gateway=gateway, ledger=write_ledger(tmp_path / "LEDGER.md"))
    assert code == 0 and gateway.calls == []
    assert "10000 tokens in" in capsys.readouterr().out
    assert len(gateway.counted) == 2


def test_a_cut_off_reply_is_never_redrawn_by_the_gateway_and_its_draws_are_recorded():
    lines = lines_of(10)
    cut = NoReply("cut", tokens_in=5000, tokens_out=64000, cut_off=True, draws=1)
    gateway = FakeGateway([cut, cut])
    note = risknotes.note_document("a.txt", lines, gateway, None, HAIKU_CODE, "high")
    assert len(gateway.calls) == 2 and all(call["redraw"] is False for call in gateway.calls)
    assert "cut off" in note["error"]
    assert note["usage"]["draws"] == 2 and note["usage"]["calls"] == 2


def test_draws_are_summed_in_the_usage_and_the_summary(tmp_path):
    lines = lines_of(10)
    done = Completion(text=answer(item(2)), tokens_in=3000, tokens_out=200, seconds=1.0,
                      model=HAIKU_CODE, draws=2)
    note = risknotes.note_document("a.txt", lines, FakeGateway([done]), None, HAIKU_CODE, "high")
    assert note["usage"]["draws"] == 2 and note["usage"]["calls"] == 1
    room = small_room(tmp_path)
    summary = risknotes.run(room, tmp_path / "out", ["a.txt", "b.txt"],
                            FakeGateway([answer(item(2)), answer(item(3))]),
                            write_ledger(tmp_path / "LEDGER.md"), 9, HAIKU_CODE, "high", workers=1)
    assert summary["draws"] == 2


def test_the_prompt_covers_every_checklist_area_and_the_incomplete_copy():
    """The categories come from the acquisition checklist, not from what one room missed."""
    from rlm.tree import checklist_text

    system = risknotes.SYSTEM
    assert checklist_text() in system
    for line in risknotes.CHECKLIST.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            assert line[3:].strip() in system, line
    lowered = system.lower()
    for word in ("unsigned", "blank", "draft", "schedule", "exhibit", "definition", "incomplete copy"):
        assert word in lowered, word
    assert "not judging importance" in lowered


# ---------------------------------------------------------------- the gateway


def test_the_public_gateway_has_no_counter_for_open_router_or_claude_code():
    gateway = Gateway(api_key="k", claude_code=ClaudeCode(runner=FakeRunner(lambda a, s: cli_reply("{}")), pause=0.0))
    messages = [{"role": "user", "content": "u"}]
    assert gateway.count_tokens("z-ai/glm-5.3-flash", "s", messages) is None
    assert gateway.count_tokens(HAIKU_CODE, "s", messages) is None


def test_open_router_with_redraw_off_is_one_draw_and_a_cut_off_raises_with_its_draws():
    cut = reply("part", tokens_out=900)
    cut["choices"][0]["finish_reason"] = "length"
    transport = FakeTransport([cut, reply('{"a": 1}')])
    gateway = Gateway(api_key="k", transport=transport)
    with pytest.raises(NoReply) as caught:
        gateway.complete("z-ai/glm-5.3-flash", [{"role": "user", "content": "u"}], max_tokens=100, redraw=False)
    assert len(transport.requests) == 1
    assert caught.value.draws == 1 and caught.value.cut_off is True


def test_open_router_by_default_draws_twice_and_a_completion_records_its_draws():
    cut = reply("part", tokens_out=900)
    cut["choices"][0]["finish_reason"] = "length"
    transport = FakeTransport([cut, reply('{"a": 1}')])
    gateway = Gateway(api_key="k", transport=transport)
    done = gateway.complete("z-ai/glm-5.3-flash", [{"role": "user", "content": "u"}], max_tokens=100)
    assert done.draws == 2 and len(transport.requests) == 2


# ---------------------------------------------------------------- the command and money


def small_room(tmp_path: Path) -> Path:
    room = tmp_path / "room"
    room.mkdir()
    (room / "a.txt").write_text("\n".join(lines_of(10)), encoding="utf-8")
    (room / "b.txt").write_text("\n".join(lines_of(5)), encoding="utf-8")
    return room


def test_without_yes_the_estimate_is_printed_and_nothing_is_sent(tmp_path, capsys):
    room = small_room(tmp_path)
    ledger = write_ledger(tmp_path / "LEDGER.md")
    before = ledger.path.read_text(encoding="utf-8")
    gateway = FakeGateway([AssertionError("nothing may be sent")])
    out = tmp_path / "out"
    code = risknotes.main([str(room), str(out), "--docs", "a.txt", "b.txt", "--model", HAIKU_CODE],
                          gateway=gateway, ledger=ledger)
    printed = capsys.readouterr().out
    assert code == 0
    assert "estimate" in printed and "tokens in" in printed and "$" in printed
    assert gateway.calls == []
    assert not out.exists() or not any(out.iterdir())
    assert ledger.path.read_text(encoding="utf-8") == before


def test_with_yes_one_json_per_document_a_summary_and_one_ledger_row(tmp_path, capsys):
    room = small_room(tmp_path)
    ledger = write_ledger(tmp_path / "LEDGER.md")
    gateway = FakeGateway([answer(item(2)), answer(item(4))])
    out = tmp_path / "out"
    code = risknotes.main([str(room), str(out), "--docs", "a.txt", "b.txt", "--model", HAIKU_CODE,
                           "--effort", "medium", "--phase", "9", "--yes", "--workers", "1"],
                          gateway=gateway, ledger=ledger)
    assert code == 0
    assert all(call["effort"] == "medium" for call in gateway.calls)
    for doc in ("a.txt", "b.txt"):
        note = json.loads((out / f"{doc}.json").read_text(encoding="utf-8"))
        assert note["doc"] == doc and note["items"] and note["doc_tokens"] > 0
        assert set(note["usage"]) >= {"calls", "tokens_in", "tokens_out", "dollars", "seconds"}
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["documents"] == 2 and summary["calls"] == 2 and summary["items"] == 2
    rows = ledger.rows()
    assert len(rows) == 2 and rows[-1]["phase"] == "9" and rows[-1]["model"] == HAIKU_CODE
    assert rows[-1]["tokens_in"] == 2000


def test_the_default_model_and_effort():
    assert risknotes.DEFAULT_MODEL == "anthropic/claude-haiku-5-5"
    assert risknotes.DEFAULT_EFFORT == "medium"
    args = risknotes.parse_args(["r", "o", "--docs", "a.txt"])
    assert args.model == risknotes.DEFAULT_MODEL and args.effort == "medium"


def test_past_the_phase_cap_nothing_is_sent(tmp_path, capsys, monkeypatch):
    room = small_room(tmp_path)
    ledger = write_ledger(tmp_path / "LEDGER.md")
    monkeypatch.setitem(risknotes.PHASE_CAPS, 9, 0.0)
    gateway = FakeGateway([AssertionError("nothing may be sent")])
    code = risknotes.main([str(room), str(tmp_path / "out"), "--docs", "a.txt", "--model",
                           "deepseek/deepseek-v4-flash-0731", "--phase", "9", "--yes"],
                          gateway=gateway, ledger=ledger)
    assert code == 1
    assert gateway.calls == []
    assert len(ledger.rows()) == 1


# ---------------------------------------------------------------- the per-call effort


def test_an_effort_given_to_complete_reaches_claude_code_and_none_keeps_the_default():
    runner = FakeRunner(lambda args, stdin: cli_reply('{"a": 1}', model="claude-haiku-5-5"))
    gateway = Gateway(api_key="k", rate_limit_waits=(), claude_code=ClaudeCode(runner=runner, pause=0.0))
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    gateway.complete(HAIKU_CODE, messages, max_tokens=100, effort="high")
    gateway.complete(HAIKU_CODE, messages, max_tokens=100)
    first, second = (call["args"] for call in runner.calls)
    assert first[first.index("--effort") + 1] == "high"
    assert second[second.index("--effort") + 1] == "low"


def test_an_effort_given_to_complete_reaches_open_router_reasoning():
    transport = FakeTransport([reply('{"a": 1}'), reply('{"a": 1}')])
    gateway = Gateway(api_key="k", transport=transport)
    messages = [{"role": "user", "content": "u"}]
    gateway.complete("z-ai/glm-5.3-flash", messages, max_tokens=100, effort="high")
    gateway.complete("z-ai/glm-5.3-flash", messages, max_tokens=100)
    first, second = (json.loads(r.content) for r in transport.requests)
    assert first["reasoning"] == {"effort": "high"}
    assert second["reasoning"] == {"effort": "low"}


# ---------------------------------------------------------------- compare


def test_compare_counts_old_tree_findings_covered_by_new_items(tmp_path, capsys):
    old = tmp_path / "old"
    (old / "notes").mkdir(parents=True)
    findings = [
        {"doc": "a.txt", "finding": "inside the range", "anchor": "a.txt#l10"},
        {"doc": "a.txt", "finding": "near the line", "anchor": "a.txt#l50"},
        {"doc": "a.txt", "finding": "far away bonus", "anchor": "a.txt#l200"},
        {"doc": "z.txt", "finding": "another document", "anchor": "z.txt#l1"},
    ]
    (old / "tree.json").write_text(json.dumps({"groups": [{"findings": findings}]}), encoding="utf-8")
    (old / "notes" / "a.txt.json").write_text(json.dumps(
        {"doc": "a.txt", "what": "w", "flags": [{"quote": "q" * 4000}],
         "usage": {"calls": 9, "tokens_in": 90000, "tokens_out": 40000, "dollars": 0.1, "seconds": 5}}),
        encoding="utf-8")
    new = tmp_path / "new"
    new.mkdir()
    note = {"doc": "a.txt", "what": "w", "doc_tokens": 5000, "unanchored": 0, "error": None,
            "items": [dict(item(8, 12), anchor="a.txt#l8", quote="x", unanchored=False),
                      dict(item(45, 45), anchor="a.txt#l45", quote="y", unanchored=False),
                      dict(item(200), anchor=None, quote="", unanchored=True)],
            "usage": {"calls": 1, "tokens_in": 6000, "tokens_out": 500, "dollars": 0.0, "seconds": 3}}
    (new / "a.txt.json").write_text(json.dumps(note), encoding="utf-8")
    (new / "summary.json").write_text("{}", encoding="utf-8")

    result = risknotes.compare(new, old)
    printed = capsys.readouterr().out
    [row] = result["documents"]
    assert row["doc"] == "a.txt"
    assert row["old_findings"] == 3 and row["covered"] == 2
    assert [f["finding"] for f in row["uncovered"]] == ["far away bonus"]
    assert row["old"]["calls"] == 9 and row["new"]["calls"] == 1
    assert row["old"]["note_tokens"] > row["new"]["note_tokens"]
    assert row["doc_tokens"] == 5000
    assert result["totals"]["covered"] == 2 and result["totals"]["old_findings"] == 3
    assert "far away bonus" in printed


def test_compare_with_the_room_covers_an_old_finding_whose_quote_runs_onto_the_new_items_line(tmp_path):
    """An old anchor names the first line of its quote; a new item names the line of the decisive
    words, which can stand further into the same clause. With the room, the old finding's span
    is its quote's lines, and a new item inside that span covers it."""
    room = tmp_path / "room"
    room.mkdir()
    lines = [f"filler line {n}" for n in range(1, 41)]
    lines[9:20] = [f"clause words part {n}" for n in range(11)]
    (room / "a.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    quote = " ".join(f"clause words part {n}" for n in range(11))
    old = tmp_path / "old"
    (old / "notes").mkdir(parents=True)
    (old / "tree.json").write_text(json.dumps({"groups": [{"findings": [
        {"doc": "a.txt", "finding": "a long clause", "anchor": "a.txt#l10", "quote": quote}]}]}),
        encoding="utf-8")
    new = tmp_path / "new"
    new.mkdir()
    note = {"doc": "a.txt", "what": "w", "doc_tokens": 100, "unanchored": 0, "error": None,
            "items": [dict(item(18, 18), anchor="a.txt#l18", quote="x", unanchored=False)],
            "usage": {"calls": 1, "tokens_in": 10, "tokens_out": 5, "dollars": 0.0, "seconds": 1}}
    (new / "a.txt.json").write_text(json.dumps(note), encoding="utf-8")

    assert risknotes.compare(new, old)["totals"]["covered"] == 0
    assert risknotes.compare(new, old, room=room)["totals"]["covered"] == 1


def test_compare_is_a_command(tmp_path, capsys):
    old = tmp_path / "old"
    old.mkdir()
    (old / "tree.json").write_text(json.dumps({"groups": []}), encoding="utf-8")
    new = tmp_path / "new"
    new.mkdir()
    assert risknotes.main(["compare", str(new), str(old)]) == 0
