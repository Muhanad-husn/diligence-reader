"""The room built end to end over the saved notes of two real rooms, with a fake model.

Free: the gateway is a fake and the saved notes and rooms under D:/RLM/runs are read and never
written. Skipped where they are absent. The fake ranks in the given order, writes every sentence
it is asked to repair back unchanged, and builds its summary sentences from the items' findings,
so the build runs every step at full size and the counter reads every item.
"""

import json
import re
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from rlm import room
from rlm.gateway import Completion
from rlm.risknotes import collapse, read_lines
from test_phase8_command import write_ledger

ROOMS = [
    pytest.param(Path("D:/RLM/runs/unseen-1/run/notes"), Path("D:/RLM/runs/unseen-1/room"), id="keyspan"),
    pytest.param(Path("D:/RLM/runs/sealed-170/room-haiku/notes"), Path("D:/RLM/runs/sealed-170/room"),
                 id="meadowbrook"),
]

# A full-size replay finishes in minutes. A hang at full size has happened before.
TIMEOUT_SECONDS = 900


class ReplayGateway:
    """Deterministic replies: the rank order as given, repairs unchanged, a summary of the
    first items' findings."""

    def __init__(self):
        self.calls = []

    def count_tokens(self, model, system, messages):
        return None

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True):
        system, user = messages[0]["content"], messages[-1]["content"]
        self.calls.append({"system": system, "chars": len(user), "max_tokens": max_tokens})
        numbers = [int(n) for n in re.findall(r"^(\d+)\. ", user, re.M)]
        if system == room.RANK_SYSTEM:
            text = _json({"order": numbers})
        elif system == room.REPAIR_SYSTEM:
            text = _json({"fixes": [{"n": int(n), "text": t}
                                    for n, t in re.findall(r"^(\d+)\. Sentence: (.*)$", user, re.M)]})
        else:
            findings = re.findall(r"^(\d+)\. \[[^\]]*\] (.*) \(", user, re.M)
            entries = [{"text": text, "items": [int(n)]} for n, text in findings[:7]]
            text = _json({"executive_summary": entries[:4], "most_material": entries[4:7],
                          "themes": entries[:3], "recommendation": "Hold back part of the price.",
                          "calculation": ""})
        return Completion(text=text, tokens_in=1000, tokens_out=100, seconds=0.0, model=model)


def _json(value) -> str:
    return json.dumps(value)


@pytest.mark.parametrize("notes_dir,room_dir", ROOMS)
def test_a_full_room_replay_loses_nothing(notes_dir, room_dir, tmp_path):
    if not notes_dir.is_dir() or not room_dir.is_dir():
        pytest.skip("the saved notes or room are not on this machine")
    run_dir = tmp_path / "run"
    gateway = ReplayGateway()
    outcome = {}

    def build():
        try:
            outcome["code"] = room.main(
                [str(room_dir), str(run_dir), "--from-notes", str(notes_dir), "--model",
                 "claude-code/claude-haiku-5-5", "--yes"],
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
    extra = (run_dir / room.APPENDIX).read_text(encoding="utf-8")
    notes = room.load_notes(notes_dir)
    ids = [room.item_id(note["doc"], index) for note in notes for index in range(len(note.get("items") or []))]

    placed = Counter(found for section in record["placed"].values() for found in section)
    assert set(placed) == set(ids) and set(placed.values()) == {1}
    highs = sum(1 for note in notes for found in note.get("items") or []
                if str(found.get("tier") or "").strip().lower() == "high")
    assert len(record["placed"]["findings"]) == highs
    assert record["placed"]["findings"] + record["placed"]["further"] == record["ranked"]
    assert record["counter"]["lost"] == 0
    assert all(count == 0 for count in record["losses"].values()), record["losses"]
    assert "The document reads" not in report + extra

    # Every anchored item's quote stands whole in the evidence: the document's own lines.
    evidence = report.split("\n## Evidence\n", 1)[1] + extra.split("\n## Evidence\n", 1)[1]
    for note in notes[:10]:
        lines = read_lines(room_dir / note["doc"])
        for found in note.get("items") or []:
            if found.get("anchor"):
                assert collapse(" ".join(lines[found["line"] - 1:found["end_line"]])) in evidence

    for call in gateway.calls:
        assert call["max_tokens"] == room.risknotes.MAX_TOKENS
    print(f"\n{notes_dir.parent.parent.name}: {len(ids)} items, report body {len(record['placed']['findings'])}, "
          f"appendix ranked {len(record['placed']['further'])}, appendix low {len(record['placed']['lesser'])}, "
          f"lost {record['counter']['lost']}, report.md {(run_dir / 'report.md').stat().st_size / 1024:.0f} KB, "
          f"requests {len(record['requests'])}, "
          f"calls {len(gateway.calls)}, {seconds:.0f} s, fixed {record['fixed_by_code']}")
