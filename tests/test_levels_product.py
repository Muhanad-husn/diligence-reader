"""The levels pipeline in the product: `diligence-reader run`, the local API and the image.

Every test here is free. The gateway is a fake that answers each step of risknotes and the levels
by its system prompt, the ledger is a temporary file, and the room is a small one written under
tmp_path in every format the command reads (text, markdown, CSV, a workbook, a mail message and
a PDF), one of them in a folder. ANTHROPIC_API_KEY is taken out of the environment, so nothing
can reach the Anthropic API. The page's own behaviour is driven by Playwright in
test_phase8_web.py.
"""

import csv
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

import openpyxl
import pypandoc
import pytest
import typst
from ag_ui.core import EventType
from fastapi.testclient import TestClient

import rlm
from app.events import Deriver
from app.main import create_app
from app.runner import LocalRunner
from app.runner_k8s import KubernetesRunner
from rlm import cli, export, levels, risknotes, room, settings
from rlm.gateway import CapExceeded, ProviderError
from test_levels import Fake, blocks_of, tagged_of
from test_phase8_command import write_ledger

HAIKU = "anthropic/claude-haiku-5-5"
SONNET = "anthropic/claude-sonnet-5-5"
PACKAGE_LEDGER = Path(rlm.__file__).resolve().parents[2] / "LEDGER.md"
TESTS = Path(__file__).resolve().parent
SRC = TESTS.parent / "src"
LEVELS_STEPS = [(kind, stage) for stage in ("notes", "write", "export") for kind in ("STEP_STARTED", "STEP_FINISHED")]

# The room's documents as the levels read them: a text or markdown file under its own name, any
# other format as its name with .txt after it.
DOCS = [
    "agreement.pdf.txt",
    "captable.xlsx.txt",
    "contracts/credit.txt",
    "lease.md",
    "notice.eml.txt",
    "schedule.csv.txt",
]

SENTENCE = "This agreement binds the buyer after closing"


@pytest.fixture(autouse=True)
def no_anthropic_key(monkeypatch):
    """No test here can reach the Anthropic API, even on a machine that holds the key."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("RLM_PHASE", raising=False)


def make_room(base: Path) -> Path:
    """A room of six documents, one per format the command reads, one of them in a folder."""
    room_dir = base / "room"
    (room_dir / "contracts").mkdir(parents=True)
    (room_dir / "contracts" / "credit.txt").write_text(
        "CREDIT AGREEMENT\n\nThe Lender lends to Acme.\n\nA change of control of Acme is a default.\n",
        encoding="utf-8")
    (room_dir / "lease.md").write_text("# Lease\n\nAcme leases its premises from the Landlord.\n", encoding="utf-8")
    (room_dir / "schedule.csv").write_text("party,term\nSupplier,until the sale\n", encoding="utf-8")
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Cap table"
    sheet.append(["holder", "class"])
    sheet.append(["Founder", "common"])
    book.save(room_dir / "captable.xlsx")
    (room_dir / "notice.eml").write_bytes(
        b"From: seller@example.com\r\nTo: buyer@example.com\r\nSubject: Consent\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nThe landlord must consent to an assignment.\r\n")
    (room_dir / "agreement.pdf").write_bytes(typst.compile(
        b"= Supply Agreement\n\nThe Supplier sells parts to Acme.\n\nA change of control of Acme ends this agreement.\n"))
    return room_dir


class LevelsFake(Fake):
    """test_levels' fake, which also answers a risk note call: one item on the document's first
    line, a paragraph, and question 4. Every writer, cover and recommendation sentence cites its
    agreements by handle. fail names a step whose every call raises the exception given."""

    def __init__(self, fail=None, **handlers):
        super().__init__(**handlers)
        self.fail = dict(fail or {})
        self.handlers.setdefault("risknote", self.risknote)
        self.handlers["writer"] = handlers.get("writer", self.cite_tagged)
        self.handlers["cover"] = handlers.get("cover", self.cite_blocks)
        self.handlers["recommend"] = handlers.get("recommend", lambda user: json.dumps({
            "recommendation": "Proceed, subject to the consents.",
            "most_material": f"{SENTENCE} [A01]."}))

    def step(self, system: str) -> str:
        if system == risknotes.SYSTEM:
            return "risknote"
        return super().step(system)

    def complete(self, model, messages, max_tokens, json=True, effort=None, redraw=True, **rest):
        step = self.step(messages[0]["content"])
        if step in self.fail:
            self.calls.append({"step": step, "user": messages[-1]["content"], "model": model})
            raise self.fail[step]
        return super().complete(model, messages, max_tokens, json=json, effort=effort, redraw=redraw)

    @staticmethod
    def risknote(user: str) -> str:
        doc = re.search(r"^Contract: (.+)$", user, re.M).group(1)
        line = next(int(n) for n, text in re.findall(r"^L(\d+): (.*)$", user, re.M) if text.strip())
        return json.dumps({
            "what": f"A document of the room, {doc}.",
            "paragraph": "This agreement binds the buyer after closing.",
            "questions": [4],
            "items": [{"line": line, "end_line": line, "tier": "medium", "amount": None,
                       "kind": "Lasting commitment", "finding": "The agreement binds the company after closing."}],
        })

    @staticmethod
    def cite_tagged(user: str) -> str:
        return " ".join(f"{SENTENCE} [{handle}]." for handle in tagged_of(user))

    @staticmethod
    def cite_blocks(user: str) -> str:
        return " ".join(f"{SENTENCE} [{handle}]." for handle in blocks_of(user))

    def notes_asked(self) -> list[str]:
        return sorted(re.search(r"^Contract: (.+)$", call["user"], re.M).group(1) for call in self.of("risknote"))


def run_json(run_dir: Path) -> dict:
    return json.loads((run_dir / "run.json").read_text(encoding="utf-8"))


def run(room_dir: Path, run_dir: Path, gateway, *extra, ledger=None, yes=True) -> int:
    argv = ["run", str(room_dir), "--out", str(run_dir), *(["--yes"] if yes else []), *extra]
    return cli.main(argv, gateway=gateway, ledger=ledger)


# ---------------------------------------------------------------- 1. levels is a way of writing, and the default


def test_levels_is_the_default_way_of_writing_in_every_defaults_set(monkeypatch):
    for found in (settings.default_settings(claude_code=False), settings.default_settings(claude_code=True)):
        assert found.write == "levels"
        assert (found.notes, found.writer) == (HAIKU, HAIKU)
        assert settings.needs_key(found) is False
    monkeypatch.setenv("RLM_SERVICE", "1")
    assert settings.default_settings().write == "levels"
    assert settings.used_tasks(settings.default_settings()) == ("notes", "writer")


def test_levels_is_named_on_the_command_in_a_settings_file_and_the_old_modes_stay(tmp_path):
    assert cli.parse_args(["run", "room", "--write", "levels"]).write == "levels"
    settings.validate(settings.from_dict({"write": "levels"}, settings.OPEN_DEFAULTS))
    for mode in ("tree", "both", "both-tree-first"):
        assert cli.resolve_settings(cli.parse_args(["run", "room", "--write", mode])).write == mode
    assert cli.resolve_settings(cli.parse_args(["run", "room", "--write", "dossier"])).write is None
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"write": "levels"}), encoding="utf-8")
    assert cli.resolve_settings(cli.parse_args(["run", "room", "--settings", str(path)])).write == "levels"
    assert cli.resolve_settings(cli.parse_args(["run", "room"])).write == "levels"
    with pytest.raises(settings.SettingsError):
        settings.validate(settings.from_dict({"write": "everything"}, settings.OPEN_DEFAULTS))


# ---------------------------------------------------------------- 2. and 3. the stages and the room


def test_the_stages_of_a_levels_run_are_notes_write_and_export():
    assert cli.stages_for(None, "levels") == ("notes", "write", "export")
    assert cli.stages_for(None, None) == cli.STAGES


def test_a_levels_run_reads_every_format_and_folder_and_writes_the_report(tmp_path):
    room_dir = make_room(tmp_path)
    run_dir = tmp_path / "run"
    gateway = LevelsFake()

    assert run(room_dir, run_dir, gateway) == 0

    state = run_json(run_dir)
    assert (state["status"], state["stage"], state["code"]) == ("done", "export", None)
    assert state["stages"] == ["notes", "write", "export"]
    assert state["documents_noted"] == len(DOCS)
    assert state["models"]["write"] == "levels"
    assert gateway.notes_asked() == DOCS
    pdf = next(call["user"] for call in gateway.of("risknote") if "Contract: agreement.pdf.txt" in call["user"])
    assert "change of control of Acme ends this agreement" in pdf
    workbook = next(call["user"] for call in gateway.of("risknote") if "Contract: captable.xlsx.txt" in call["user"])
    assert "Founder | common" in workbook
    assert {call["model"] for call in gateway.calls} == {HAIKU}
    for name in ("report.md", "appendix.md", "room.json", "report.docx", "report.pdf", "evidence.csv"):
        assert (run_dir / name).exists(), name
    assert (run_dir / "notes" / "summary.json").exists()
    for name in ("index.jsonl", "map.json", "dossier.md", "verify.json"):
        assert not (run_dir / name).exists(), name
    record = json.loads((run_dir / "room.json").read_text(encoding="utf-8"))
    assert record["counter"]["lost"] == 0
    assert record["documents"] == len(DOCS)


def test_a_file_no_reader_can_read_stops_on_unreadable_file_before_any_call(tmp_path):
    room_dir = make_room(tmp_path)
    (room_dir / "broken.pdf").write_bytes(b"this is not a pdf")
    run_dir = tmp_path / "run"
    gateway = LevelsFake()

    assert run(room_dir, run_dir, gateway) == 1

    state = run_json(run_dir)
    assert (state["status"], state["code"]) == ("failed", "unreadable-file")
    assert gateway.calls == []


# ---------------------------------------------------------------- 4. the models


def test_the_notes_and_the_writer_run_on_their_own_models_and_the_group_model_is_not_asked(tmp_path):
    run_dir = tmp_path / "run"
    gateway = LevelsFake()

    code = run(make_room(tmp_path), run_dir, gateway, "--notes-model", HAIKU, "--writer-model", SONNET,
               "--middle-model", "no-such/model")

    assert code == 0
    assert {call["model"] for call in gateway.of("risknote")} == {HAIKU}
    assert {call["model"] for call in gateway.of("writer")} == {SONNET}
    assert {call["model"] for call in gateway.of("recommend")} == {SONNET}
    assert run_json(run_dir)["models"]["writer"] == SONNET


def test_an_unknown_model_is_refused_before_any_call(tmp_path):
    run_dir = tmp_path / "run"
    gateway = LevelsFake()

    assert run(make_room(tmp_path), run_dir, gateway, "--writer-model", "bedrock/claude-nope-9") == 1

    assert run_json(run_dir)["code"] == "unknown-model"
    assert gateway.calls == []


# ---------------------------------------------------------------- 5. the estimate


def test_the_estimate_is_printed_before_the_first_call_and_priced_by_the_levels(tmp_path, capsys):
    run_dir = tmp_path / "run"
    gateway = LevelsFake()
    printed_before = []
    original = gateway.complete

    def first_call(*args, **kwargs):
        if not printed_before:
            printed_before.append(capsys.readouterr().out)
        return original(*args, **kwargs)

    gateway.complete = first_call

    assert run(make_room(tmp_path), run_dir, gateway) == 0

    out = printed_before[0]
    assert re.search(r"estimate: \d+ input tokens counted", out)
    assert "$" in out
    state = run_json(run_dir)
    assert state["estimate"] > 0
    found = levels.estimate_run(run_dir / levels.TEXT_DIR / "room", run_dir, run_dir / "notes", DOCS, DOCS, LevelsFake(),
                                HAIKU, HAIKU, list(range(1, 6)))
    assert state["estimate"] == pytest.approx(found["dollars"])


def test_answering_no_declines_and_sends_nothing(tmp_path, monkeypatch):
    run_dir = tmp_path / "run"
    gateway = LevelsFake()
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "n")

    assert run(make_room(tmp_path), run_dir, gateway, yes=False) == 1

    assert asked and "[y/N]" in asked[0]
    assert gateway.calls == []
    state = run_json(run_dir)
    assert (state["status"], state["code"]) == ("failed", "declined")
    assert not (run_dir / "notes" / "summary.json").exists()


# ---------------------------------------------------------------- 6. the money


def test_without_phase_nothing_is_booked_and_the_dollars_are_counted(tmp_path):
    run_dir = tmp_path / "run"
    before = PACKAGE_LEDGER.read_bytes()

    assert run(make_room(tmp_path), run_dir, LevelsFake()) == 0

    assert PACKAGE_LEDGER.read_bytes() == before
    assert run_json(run_dir)["dollars"] > 0


def test_with_phase_the_calls_are_booked_under_that_phase(tmp_path):
    run_dir = tmp_path / "run"
    ledger = write_ledger(tmp_path / "LEDGER.md")

    assert run(make_room(tmp_path), run_dir, LevelsFake(), "--phase", "9", ledger=ledger) == 0

    booked = ledger.rows()[1:]
    assert booked and {row["phase"] for row in booked} == {"9"}
    assert {row["model"] for row in booked} == {HAIKU}
    assert run_json(run_dir)["dollars"] == pytest.approx(sum(row["dollars"] for row in booked), abs=1e-3)


def test_with_phase_a_call_past_the_cap_is_refused_and_nothing_is_sent(tmp_path):
    run_dir = tmp_path / "run"
    ledger = write_ledger(tmp_path / "LEDGER.md")
    ledger.append("spent", 9, HAIKU, 0, 0, dollars=14.50)
    gateway = LevelsFake()

    assert run(make_room(tmp_path), run_dir, gateway, "--phase", "9", ledger=ledger) == 1

    assert run_json(run_dir)["code"] == "cap-reached"
    assert gateway.calls == []


def test_in_the_service_the_levels_call_through_the_service_gateway(tmp_path, monkeypatch):
    from test_service_routes import config_file

    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(config_file(tmp_path, {"bedrock": "off", "anthropic": "credits"})))
    run_dir = tmp_path / "run"
    gateway = LevelsFake()

    assert run(make_room(tmp_path), run_dir, gateway, "--client", "acme") == 0

    state = run_json(run_dir)
    assert (state["route"], state["client"]) == ("anthropic", "acme")
    assert state["models"]["notes"] == HAIKU
    rows = [json.loads(line) for line in (tmp_path / "meter.jsonl").read_text(encoding="utf-8").splitlines()]
    books = [row for row in rows if row["kind"] == "book"]
    assert len(books) == len(gateway.calls)
    assert all(row["client"] == "acme" for row in rows)


# ---------------------------------------------------------------- 7. resume


def test_a_run_stopped_at_the_writer_resumes_without_paying_for_the_notes_again(tmp_path):
    room_dir = make_room(tmp_path)
    run_dir = tmp_path / "run"
    first = LevelsFake(fail={"writer": ProviderError(401, "refused")})

    assert run(room_dir, run_dir, first) == 1
    state = run_json(run_dir)
    assert (state["stage"], state["code"]) == ("write", "key-refused")
    assert cli.done("notes", run_dir, "levels")
    assert not cli.done("write", run_dir, "levels")
    spent = state["dollars"]

    again = LevelsFake()
    assert run(room_dir, run_dir, again) == 0
    assert again.of("risknote") == []
    assert again.of("writer")
    assert run_json(run_dir)["dollars"] > spent
    assert cli.done("write", run_dir, "levels") and cli.done("export", run_dir, "levels")


def test_a_run_stopped_in_the_notes_notes_only_the_documents_without_one(tmp_path):
    room_dir = make_room(tmp_path)
    run_dir = tmp_path / "run"
    assert run(room_dir, run_dir, LevelsFake()) == 0
    for name in ("summary.json", "lease.md.json"):
        (run_dir / "notes" / name).unlink()
    for name in ("report.md", "report.docx"):
        (run_dir / name).unlink()

    again = LevelsFake()
    assert run(room_dir, run_dir, again) == 0

    assert again.notes_asked() == ["lease.md"]
    assert run_json(run_dir)["documents_noted"] == len(DOCS)


def test_a_finished_run_started_again_sends_nothing(tmp_path):
    room_dir = make_room(tmp_path)
    run_dir = tmp_path / "run"
    assert run(room_dir, run_dir, LevelsFake()) == 0

    again = LevelsFake()
    assert run(room_dir, run_dir, again) == 0
    assert again.calls == []


def test_the_done_markers_read_a_levels_run_folder(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "notes").mkdir(parents=True)
    assert not cli.done("notes", run_dir, "levels")
    (run_dir / "notes" / "summary.json").write_text(json.dumps({"documents": 2}), encoding="utf-8")
    assert cli.done("notes", run_dir, "levels")
    (run_dir / "report.md").write_text("## A\n", encoding="utf-8")
    (run_dir / "appendix.md").write_text("## Agreements\n", encoding="utf-8")
    (run_dir / "room.json").write_text(json.dumps({"counter": {"lost": 1}}), encoding="utf-8")
    assert not cli.done("write", run_dir, "levels")
    (run_dir / "room.json").write_text(json.dumps({"counter": {"lost": 0}}), encoding="utf-8")
    assert cli.done("write", run_dir, "levels")
    assert not cli.done("export", run_dir, "levels")


# ---------------------------------------------------------------- 8. the error codes


@pytest.mark.parametrize("status, code", [(401, "key-refused"), (403, "key-refused"), (402, "no-credits"),
                                          (429, "rate-limited")])
def test_a_provider_refusal_stops_on_its_code(tmp_path, status, code):
    run_dir = tmp_path / "run"

    assert run(make_room(tmp_path), run_dir, LevelsFake(fail={"risknote": ProviderError(status, "no")})) == 1

    state = run_json(run_dir)
    assert (state["status"], state["stage"], state["code"]) == ("failed", "notes", code)


@pytest.mark.parametrize("raised, code", [
    (CapExceeded("past the cap"), "cap-reached"),
    (room.ReplyCapTooSmall("an answer of 9 tokens passes the reply room"), "unexpected"),
    (room.LostItems("place", ["a@1"], "lost"), "unexpected"),
])
def test_a_levels_failure_maps_onto_the_error_codes(tmp_path, monkeypatch, capsys, raised, code):
    def build(*args, **kwargs):
        raise raised

    monkeypatch.setattr(levels, "build", build)
    run_dir = tmp_path / "run"

    assert run(make_room(tmp_path), run_dir, LevelsFake()) == 1

    state = run_json(run_dir)
    assert (state["stage"], state["code"]) == ("write", code)
    out = capsys.readouterr().out
    assert f"error: {code}: " in out
    assert str(raised) in out


# ---------------------------------------------------------------- 9. the export


def test_the_export_of_a_levels_run_carries_the_appendix_and_its_evidence(tmp_path):
    run_dir = tmp_path / "run"
    assert run(make_room(tmp_path), run_dir, LevelsFake()) == 0

    appendix = (run_dir / "appendix.md").read_text(encoding="utf-8")
    lines = [line for line in appendix.splitlines() if line.startswith("- ") and " | \"" in line]
    with (run_dir / "evidence.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == export.CSV_HEADER
    assert len(rows) - 1 == len(lines) == len(DOCS)
    assert {row[0] for row in rows[1:]} == set(DOCS)
    by_doc = {row[0]: row for row in rows[1:]}
    assert by_doc["contracts/credit.txt"][2] == "CREDIT AGREEMENT"
    assert "contracts/credit.txt#l1" in by_doc["contracts/credit.txt"][3]
    text = pypandoc.convert_file(str(run_dir / "report.docx"), "plain")
    assert "Appendix" in text and "Agreements" in text and "CREDIT AGREEMENT" in text


def test_the_export_of_a_report_with_its_own_evidence_section_is_unchanged(tmp_path):
    (tmp_path / "report.md").write_text('## Evidence\n\n### a.md\n\n- 2024 | "a line" | [a.md | a.md#l1]\n',
                                        encoding="utf-8")
    (tmp_path / "appendix.md").write_text("## Agreements\n\n- x | \"other\" | [b.md | b.md#l2]\n", encoding="utf-8")
    assert export.evidence_rows_of(tmp_path) == [["a.md", "2024", "a line", "a.md | a.md#l1"]]


# ---------------------------------------------------------------- 10. the progress events and the API


def test_the_events_of_a_levels_run_name_only_its_stages():
    deriver = Deriver("r1")
    stages = ["notes", "write", "export"]
    found = []
    for stage in stages:
        found += deriver.feed({"stage": stage, "status": "running", "stages": stages}, 0, "running")
    found += deriver.feed({"stage": "export", "status": "done", "stages": stages, "dollars": 0.1}, 0, "exited")

    pairs = [(event.type.value, event.step_name) for event in found
             if event.type in (EventType.STEP_STARTED, EventType.STEP_FINISHED)]
    assert pairs == LEVELS_STEPS
    assert found[-1].type == EventType.RUN_FINISHED


CHILD = """import sys

sys.path[:0] = [{tests!r}, {src!r}, {root!r}]

from rlm import cli
from test_levels_product import LevelsFake

sys.exit(cli.main(sys.argv[1:], gateway=LevelsFake()))
"""


@pytest.fixture
def levels_api(tmp_path):
    """A test client on an app whose LocalRunner starts the command on the fake gateway."""
    script = tmp_path / "child.py"
    script.write_text(CHILD.format(tests=str(TESTS), src=str(SRC), root=str(TESTS.parent)), encoding="utf-8")
    runner = LocalRunner([sys.executable, str(script)])
    app = create_app(runner=runner, runs_root=tmp_path / "runs", web_dir=tmp_path / "noweb")
    app.state.gateway = LevelsFake
    with TestClient(app) as client:
        client.runs = tmp_path / "runs"
        yield client
    for run_id in list(runner.processes):
        runner.cancel(run_id)


def room_files(room_dir: Path) -> list:
    return [("files", (f"room/{path.relative_to(room_dir).as_posix()}", path.read_bytes(), "application/octet-stream"))
            for path in sorted(room_dir.rglob("*")) if path.is_file()]


def test_the_page_settings_offer_levels_and_the_anthropic_ids_and_need_no_openrouter_key(levels_api):
    found = levels_api.get("/api/settings").json()

    assert found["settings"]["write"] == "levels"
    assert found["defaults"]["write"] == "levels"
    assert {HAIKU, SONNET} <= set(found["choices"])
    assert found["needs_key"] is False


def test_a_levels_upload_runs_end_to_end_without_an_openrouter_key(levels_api, tmp_path):
    from test_phase8_api import read_events, steps

    response = levels_api.post("/runs", files=room_files(make_room(tmp_path)),
                               data={"models": json.dumps({"write": "levels"})})
    assert response.status_code == 201, response.text
    run_id = response.json()["id"]

    estimate = levels_api.get(f"/runs/{run_id}/estimate")
    assert estimate.status_code == 200, estimate.text
    found = estimate.json()
    assert found["dollars"] > 0 and found["tokens"] == found["notes_tokens"] + found["write_tokens"]
    assert (found["notes_model"], found["write_model"], found["group_model"]) == (HAIKU, HAIKU, None)
    assert found["providers"] == ["anthropic"]
    assert levels_api.post(f"/runs/{run_id}/confirm").status_code == 202

    events = read_events(levels_api, run_id)

    assert events[-1]["type"] == "RUN_FINISHED", events[-1]
    assert steps(events) == LEVELS_STEPS
    run_dir = levels_api.runs / run_id
    assert run_json(run_dir)["status"] == "done"
    assert levels_api.get(f"/runs/{run_id}/report").status_code == 200
    for fmt in ("md", "docx", "pdf", "csv"):
        assert levels_api.get(f"/runs/{run_id}/export/{fmt}").status_code == 200, fmt


def test_the_page_offers_levels_first_and_by_default():
    html = (TESTS.parent / "web" / "index.html").read_text(encoding="utf-8")
    select = html.split('id="write-mode"', 1)[1].split("</select>", 1)[0]
    options = re.findall(r'<option value="([^"]*)"', select)
    assert options[0] == "levels"
    assert re.search(r'<option value="levels"[^>]*selected', select)
    assert set(options) == {"levels", "", "tree", "both", "both-tree-first"}


# ---------------------------------------------------------------- 11. the image and the cluster


def test_the_local_runners_child_inherits_the_anthropic_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-INHERITED")
    seen = tmp_path / "seen.txt"
    probe = f"import os, pathlib; pathlib.Path({str(seen)!r}).write_text(os.environ.get('ANTHROPIC_API_KEY', ''))"
    runner = LocalRunner([sys.executable, "-c", probe])
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    runner.start("a1", tmp_path / "room", run_dir, "")
    runner.processes["a1"].wait(timeout=60)

    assert seen.read_text() == "sk-ant-test-INHERITED"


def k8s_runner(tmp_path, **kwargs):
    from test_phase8_package import API_URL, MOUNTS, NAMESPACE, VOLUMES, FakeCluster

    account = tmp_path / "serviceaccount"
    account.mkdir(parents=True, exist_ok=True)
    (account / "token").write_text("sa-token-1", encoding="utf-8")
    (account / "namespace").write_text(NAMESPACE, encoding="utf-8")
    cluster = FakeCluster()
    runner = KubernetesRunner(server="https://kubernetes.test", account_dir=account, image="diligence-reader:dev",
                              volumes=VOLUMES, volume_mounts=MOUNTS, api_url=API_URL, transport=cluster, poll=0.01,
                              **kwargs)
    return runner, cluster


def job_env(cluster) -> list[dict]:
    (container,) = cluster.created[0]["spec"]["template"]["spec"]["containers"]
    return container["env"]


def test_a_job_takes_the_anthropic_key_only_from_a_secret_reference(tmp_path, monkeypatch):
    runner, cluster = k8s_runner(tmp_path, anthropic_secret="dr-keys")
    try:
        runner.start("j1", tmp_path / "j1" / "j1", tmp_path / "j1", "")
    finally:
        runner.close()

    env = job_env(cluster)
    entry = next(item for item in env if item["name"] == "ANTHROPIC_API_KEY")
    assert entry == {"name": "ANTHROPIC_API_KEY",
                     "valueFrom": {"secretKeyRef": {"name": "dr-keys", "key": "ANTHROPIC_API_KEY"}}}
    assert "value" not in entry


def test_the_secret_is_named_by_the_environment_and_left_out_when_not_named(tmp_path, monkeypatch):
    monkeypatch.setenv("RLM_K8S_ANTHROPIC_SECRET", "from-env")
    monkeypatch.setenv("RLM_K8S_ANTHROPIC_SECRET_KEY", "anthropic")
    runner, cluster = k8s_runner(tmp_path / "a")
    try:
        runner.start("j2", tmp_path / "j2" / "j2", tmp_path / "j2", "")
    finally:
        runner.close()
    entry = next(item for item in job_env(cluster) if item["name"] == "ANTHROPIC_API_KEY")
    assert entry["valueFrom"]["secretKeyRef"] == {"name": "from-env", "key": "anthropic"}

    monkeypatch.delenv("RLM_K8S_ANTHROPIC_SECRET")
    runner, cluster = k8s_runner(tmp_path / "b")
    try:
        runner.start("j3", tmp_path / "j3" / "j3", tmp_path / "j3", "")
    finally:
        runner.close()
    assert "ANTHROPIC_API_KEY" not in [item["name"] for item in job_env(cluster)]


def test_the_chart_names_the_anthropic_secret_in_its_values_and_holds_no_key():
    values = (TESTS.parent / "deploy" / "helm" / "diligence-reader" / "values.yaml").read_text(encoding="utf-8")
    assert re.search(r"^anthropicKey:\n  secretName: \"\"\n  secretKey: ANTHROPIC_API_KEY$", values, re.M)
    assert "sk-ant" not in values


def test_the_chart_hands_the_secret_reference_to_the_api_and_its_jobs():
    from test_phase8_package import HELM, of_kind, rendered

    if HELM is None:
        pytest.skip("helm is not installed")
    (deployment,) = of_kind(rendered("--set", "anthropicKey.secretName=dr-keys"), "Deployment")
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    env = {entry["name"]: entry for entry in container["env"]}
    assert env["RLM_K8S_ANTHROPIC_SECRET"]["value"] == "dr-keys"
    assert env["RLM_K8S_ANTHROPIC_SECRET_KEY"]["value"] == "ANTHROPIC_API_KEY"
    assert env["ANTHROPIC_API_KEY"] == {
        "name": "ANTHROPIC_API_KEY", "valueFrom": {"secretKeyRef": {"name": "dr-keys", "key": "ANTHROPIC_API_KEY"}}}
    (plain,) = of_kind(rendered(), "Deployment")
    names = [entry["name"] for entry in plain["spec"]["template"]["spec"]["containers"][0]["env"]]
    assert "ANTHROPIC_API_KEY" not in names and "RLM_K8S_ANTHROPIC_SECRET" not in names


# ---------------------------------------------------------------- the page opens a levels citation's source

# The Notes line of a levels report, as web/endnotes.js reads it: 3. A01 doc.txt, lines 3, 7.
NOTE_LINE = re.compile(r"^(\d+)\. (A\d+) (.+?)(?:, lines (.+))?$")


def endnote_anchors(report: str) -> dict[int, tuple[str, list[str]]]:
    """Each endnote of report.md as its document and the line anchors of its sections."""
    notes = report.split(f"\n## {levels.NOTES_HEADING}\n", 1)[1]
    found = {}
    for line in notes.splitlines():
        match = NOTE_LINE.match(line.strip())
        if match:
            doc = match.group(3)
            lines = [part.strip() for part in (match.group(4) or "").split(",") if part.strip()]
            found[int(match.group(1))] = (doc, [f"{doc}#l{number}" for number in lines])
    return found


def test_a_levels_run_writes_the_sections_its_endnotes_resolve_to(tmp_path):
    run_dir = tmp_path / "run"
    assert run(make_room(tmp_path), run_dir, LevelsFake()) == 0

    rows = [json.loads(line) for line in (run_dir / "sections.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {row["doc"] for row in rows} == set(DOCS)
    by_anchor = {row["anchor"]: row for row in rows}
    found = endnote_anchors((run_dir / "report.md").read_text(encoding="utf-8"))
    assert found
    for doc, anchors in found.values():
        assert anchors
        for anchor in anchors:
            assert by_anchor[anchor]["doc"] == doc


def test_through_the_api_a_levels_endnote_opens_the_text_it_cites(levels_api, tmp_path):
    from test_phase8_api import read_events

    room_dir = make_room(tmp_path)
    run_id = levels_api.post("/runs", files=room_files(room_dir)).json()["id"]
    assert levels_api.get(f"/runs/{run_id}/estimate").status_code == 200
    assert levels_api.post(f"/runs/{run_id}/confirm").status_code == 202
    assert read_events(levels_api, run_id)[-1]["type"] == "RUN_FINISHED"

    report = levels_api.get(f"/runs/{run_id}/report").text
    found = endnote_anchors(report)
    credit = next(anchors for doc, anchors in found.values() if doc == "contracts/credit.txt")
    # The page sends the anchor encoded, as encodeURIComponent writes it.
    section = levels_api.get(f"/runs/{run_id}/sections/{quote(credit[0], safe='/')}")
    assert section.status_code == 200
    assert section.json()["doc"] == "contracts/credit.txt"
    assert section.json()["text"] == "CREDIT AGREEMENT"
    document = levels_api.get(f"/runs/{run_id}/documents/contracts/credit.txt")
    assert document.status_code == 200
    assert credit[0] in [row["anchor"] for row in document.json()["sections"]]


ENDNOTE_PROBE = """
const fs = require("fs");
const vm = require("vm");
const context = {};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
const report = fs.readFileSync(process.argv[3], "utf8");
const found = context.DiligenceEndnotes.link(report, (n, note) => "<" + note.doc + "|" + note.anchor + ">");
process.stdout.write(JSON.stringify({notes: context.DiligenceEndnotes.parse(report), body: found}));
"""


def test_the_page_turns_each_endnote_marker_into_a_link_to_its_document_and_line(tmp_path):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    report = tmp_path / "report.md"
    report.write_text(
        "## What does the deal itself set off?\n\nA default follows a sale [1, 2]. The lease runs on [2].\n\n"
        f"## {levels.NOTES_HEADING}\n\n1. A01 contracts/credit.txt, lines 1, 5\n2. A02 lease.md, lines 3\n",
        encoding="utf-8")
    probe = tmp_path / "probe.js"
    probe.write_text(ENDNOTE_PROBE, encoding="utf-8")

    done = subprocess.run([node, str(probe), str(TESTS.parent / "web" / "endnotes.js"), str(report)],
                          capture_output=True, text=True, timeout=60)

    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert found["notes"]["1"] == {"doc": "contracts/credit.txt", "anchor": "contracts/credit.txt#l1"}
    assert found["notes"]["2"] == {"doc": "lease.md", "anchor": "lease.md#l3"}
    assert "sale [<contracts/credit.txt|contracts/credit.txt#l1>, <lease.md|lease.md#l3>]." in found["body"]
    assert "runs on [<lease.md|lease.md#l3>]." in found["body"]
    assert "1. A01 contracts/credit.txt, lines 1, 5" in found["body"]


def test_the_page_loads_the_endnote_reader_before_its_script():
    html = (TESTS.parent / "web" / "index.html").read_text(encoding="utf-8")
    assert html.index('src="endnotes.js"') < html.index('src="app.js"')
    assert "DiligenceEndnotes" in (TESTS.parent / "web" / "app.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------- the group model in the service's routing


def test_in_the_service_an_unused_group_model_is_not_routed(tmp_path, monkeypatch):
    from test_service_routes import config_file

    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(config_file(tmp_path, {"bedrock": "off", "anthropic": "credits"})))
    run_dir = tmp_path / "run"

    assert run(make_room(tmp_path), run_dir, LevelsFake(), "--client", "acme", "--middle-model", "no-such/model") == 0

    state = run_json(run_dir)
    assert state["status"] == "done" and state["estimate"] > 0
    assert state["models"]["notes"] == HAIKU


def test_routing_settings_moves_the_used_tasks_alone():
    chosen = settings.Settings(notes="bedrock/claude-haiku-5-5", group="no-such/model",
                               writer="bedrock/claude-haiku-5-5", write="levels")
    found = settings.on_route(chosen, "anthropic")
    assert (found.notes, found.group, found.writer) == (HAIKU, "no-such/model", HAIKU)
