"""`diligence-reader run <room> --out <run_dir>`: one command from a data room to a verified report.

By default the command runs the levels pipeline (`--write levels`, the default of every
defaults set in rlm.settings): the stages are notes, write and export. notes writes each
document of the room as text under run_dir/text/<room>, through ingest's reader for its format,
and runs rlm.risknotes on it into run_dir/notes on the notes model; write runs rlm.levels' build
(the paragraphs, the sections, the recommendation, the opening section and the gap step) on the
writer model; export writes Word, PDF and CSV from report.md and appendix.md. The group step
does not run. notes is done when notes/summary.json is there, write when report.md and
appendix.md are and room.json counts nothing lost, export as below. notes also writes
run_dir/sections.jsonl from the text, which the page opens a cited document from; each endnote
of report.md names its document and the lines its sections start at, which are those sections'
anchors. A run started again notes only the documents without a note, and the levels read back the paragraphs and replies they
saved, so nothing is paid twice. run.json names the stages of the run. The estimate is the
levels' own (rlm.levels.estimate_run), printed and confirmed as below. In the service the run is
priced on each funded route with that estimate, and every call goes through the
ServiceGateway; the notes are not sent as a batch.

`--write dossier` runs the earlier pipeline. Its stages run in order, each through its own
module: ingest, notes, map, dossier, write (one pass, which verifies its report and asks the
model once more where it fails), then export to Word, PDF and CSV. Where the room carries
key.json, recall is graded in code over the key's facts and written to grade.json, in either
pipeline; no rubric is scored and no subagent runs.

`--rank llm` or `--rank jev` runs the pick stage of rlm.pick in place of the map and the dossier:
the stages are ingest, notes, pick, write and export, the room is ranked against the acquisition
checklist for the deal `--deal` names, share by default, and the writer reads the chosen
documents' notes whole. pick is done when pick.json is there. Without `--rank` the run is the
one above and `--deal` changes nothing.

`--write tree` runs rlm.tree in place of the map and the dossier: the stages are ingest, notes,
tree, write and export, the room's notes are read in groups by a model that keeps the findings
a deal committee must see, and the writer reads those findings. tree is done when tree.json is
there. It does not go with `--rank`. `--write both` runs the map, the dossier and the tree,
and the writer reads the dossier digest followed by the tree's kept findings whose quote the
dossier digest does not hold. `--middle-model` names the group calls' model and
`--writer-model` the writer's, each defaulting to its module's DEFAULT_MODEL; either may be a
Claude Code model on the founder's subscription.

Before the first model call the command prints what the calls ahead will cost: the input tokens
counted by the gateway's counter and the dollars, then asks y/N. `--yes` answers for the user.
Anything but y stops the run as declined with nothing sent. The notes are priced on the counted
input of every note request the pass would send, scaled by the ratios sample 1's own note passes
billed (NOTES_BILLED_IN, NOTES_BILLED_OUT); the report is priced at its digest cap, the request
a full DIGEST_ROWS digest with the brief and the instructions would carry, and MAX_OUTPUT_TOKENS
back.

A stage whose artefact is already in the run folder is skipped, so a run started again after a
failure picks up at the stage that stopped and pays nothing twice for what it already has:
ingest is done when sections.jsonl and index.jsonl are there, notes when notes-summary.json is
there and noted a document, map when map.json is, dossier when dossier.md is, write when
verify.json reads passes true, and export when report.docx, report.pdf and evidence.csv are.
A report that failed the verifier is a stopped stage; running again writes it again, and pays.

run.json in the run folder is written at every stage boundary: the stage, the status (running,
done or failed), the error code (null when there is none), the documents noted, the dollars
spent, the version, the estimate and, where the room has a key, the recall. The dollars are
everything this run's own calls cost, carried across every start of it by run.json. Notes
copied in from an earlier run are not this run's spend.

Every failure exits non-zero and writes one code to run.json, from ERROR_CODES. The message
printed with it is the exception's, which names a status, a file or a model and never the key.

Money: a user's run spends the user's credits and books nothing. Without `--phase` no stage
reads or writes LEDGER.md and no cap applies; the dollars are counted by a Meter for run.json
alone. `--phase N` is for this build's own gate runs: the calls are booked to LEDGER.md under
phase N and refused past its cap, as every other phase's are.

The private service (RLM_SERVICE=1, rlm.settings.service_mode) runs a client's room: `--client`
names the client and is required. After ingest the run is priced on each route the service
configuration funds (rlm.routes), the route is chosen by its rule, every task is put on it, and
the stages call through rlm.service.ServiceGateway, which counts, caps and meters each call to
the client and never pays for one twice. The notes go through the Message Batches API where the
run is on the Anthropic API and the configuration says batch_notes. run.json names the client
and the route. Before a run takes Bedrock, the quotas of its 5.5 models are read (rlm.quotas);
a Bedrock whose quotas do not pass is not taken, and the run goes to the next route allowed, or
stops. A run with no funded route stops on no-route, a call past a cap on cap-reached, and a
call too large for the service on input-too-large, each before that call is sent.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from rlm import __version__
from rlm import dossier as dossier_stage
from rlm import export as export_stage
from rlm import ingest as ingest_stage
from rlm import levels as levels_stage
from rlm import map as map_stage
from rlm import models, quotas, routes, service, settings
from rlm import notes as notes_stage
from rlm import pick as pick_stage
from rlm import risknotes
from rlm import tree as tree_stage
from rlm import write as write_stage
from rlm.gateway import (
    PHASE_CAPS,
    CapExceeded,
    Gateway,
    Ledger,
    Meter,
    NoReply,
    ProviderError,
    estimate_tokens,
    price,
    register_listing,
)
from rlm.grade import measure_recall
from rlm.key import has_key, load_key, room_documents

# The stages in the order they run.
STAGES = ("ingest", "notes", "map", "dossier", "write", "export")

# The stages of a run given a ranker: pick stands where the map and the dossier stood.
PICK_STAGES = ("ingest", "notes", "pick", "write", "export")

# The stages of a run given the tree writer: tree stands where the map and the dossier stood.
TREE_STAGES = ("ingest", "notes", "tree", "write", "export")

# The stages of a run given both writers: the tree stands after the dossier.
BOTH_STAGES = ("ingest", "notes", "map", "dossier", "tree", "write", "export")

# The stages of a run of the levels pipeline.
LEVELS_STAGES = ("notes", "write", "export")

# The --write value that names the map and the dossier, which a setting names by leaving write empty.
DOSSIER = "dossier"

# The codes a failed run ends on, one per failure, each with its fix in the README.
ERROR_CODES = (
    "key-refused",
    "no-credits",
    "rate-limited",
    "empty-reply",
    "unreadable-file",
    "verify-failed",
    "declined",
    "unknown-model",
    "bad-settings",
    "no-route",
    "cap-reached",
    "input-too-large",
    "unexpected",
)

# The gateway statuses each code stands for. A 429 reaches here only after the gateway's own
# waits are spent.
STATUS_CODES = {401: "key-refused", 403: "key-refused", 402: "no-credits", 429: "rate-limited"}

# What one note request bills against what the gateway's counter counts for it. Sample 1's
# counted input is 202453 tokens over its 100 note requests, as notes.request_tokens counts them
# on the pinned sections.jsonl, and its three newest phase 2 rows of z-ai/glm-5.3-flash in
# LEDGER.md, from 2026-09-08 and the pass that re-asks, billed 576648, 560781 and 525705 tokens
# in and 430656, 413668 and 374396 tokens out: 554378 in and 406240 out on average. Billed input
# runs well above the counted input because a re-ask sends the document and the first reply
# again.
NOTES_BILLED_IN = 2.74
NOTES_BILLED_OUT = 2.01

# The tokens one digest row carries, by the gateway's counter: sample 1's pinned digest.md is
# 15611 tokens over its 193 rows.
DIGEST_ROW_TOKENS = 81

# The file the run's state is written to, in the run folder.
RUN_FILE = "run.json"


class Stopped(Exception):
    """A run that stops on one of ERROR_CODES, with the message printed beside the code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# What the group step reads and writes, as shares of what the estimate already counts. The notes
# of a room come to about this share of its documents' tokens, which is what the group calls
# read; a finding is about this many tokens of reply. Both are assumptions until a priced run of
# the sample rooms replaces them; the estimate is a ceiling to confirm, and what a run costs is
# counted from its own calls.
GROUP_BILLED_IN = 0.6
TOKENS_PER_FINDING = 120

# The calls a writer in full makes: the first sections and the lesser issues, each reading the digest.
FULL_WRITER_CALLS = 3


@dataclass(frozen=True)
class Estimate:
    """What the model calls ahead are expected to cost: counted input tokens and dollars, in all
    and for each task that is still to run, with the model each is priced at."""

    notes_tokens: int
    write_tokens: int
    dollars: float
    group_tokens: int = 0
    tasks: dict = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        return self.notes_tokens + self.group_tokens + self.write_tokens


def code_of(exc: BaseException) -> str:
    """The error code an exception stops a run on."""
    if isinstance(exc, Stopped):
        return exc.code
    if isinstance(exc, routes.RouteRefused):
        return "no-route"
    if isinstance(exc, CapExceeded):
        return "cap-reached"
    if isinstance(exc, service.InputTooLarge):
        return "input-too-large"
    if isinstance(exc, httpx.HTTPStatusError):
        return STATUS_CODES.get(exc.response.status_code, "unexpected")
    if isinstance(exc, ProviderError):
        return STATUS_CODES.get(exc.status, "unexpected")
    if isinstance(exc, NoReply):
        return "empty-reply"
    if isinstance(exc, ingest_stage.UnreadableFile):
        return "unreadable-file"
    return "unexpected"


def read_json(path: Path) -> dict | None:
    """A JSON file's object, or None when the file is not there."""
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def stages_for(rank: str | None, write: str | None = None) -> tuple[str, ...]:
    """The stages a run takes: LEVELS_STAGES with the levels, TREE_STAGES with the tree writer,
    BOTH_STAGES with both writers, PICK_STAGES with a ranker, STAGES otherwise."""
    if write == settings.LEVELS:
        return LEVELS_STAGES
    if write == "tree":
        return TREE_STAGES
    if write in ("both", "both-tree-first"):
        return BOTH_STAGES
    return STAGES if rank is None else PICK_STAGES


def done(stage: str, run_dir: Path, write: str | None = None) -> bool:
    """Says whether a stage's artefact is already in the run folder; write names the way the run
    writes, whose notes and write leave their own artefacts in the levels."""
    if write == settings.LEVELS and stage in ("notes", "write"):
        return levels_done(stage, run_dir)
    if stage == "ingest":
        return (run_dir / "sections.jsonl").exists() and (run_dir / "index.jsonl").exists()
    if stage == "notes":
        summary = read_json(run_dir / "notes-summary.json")
        return bool(summary) and summary.get("noted", 0) > 0
    if stage == "map":
        return (run_dir / "map.json").exists()
    if stage == "dossier":
        return (run_dir / "dossier.md").exists()
    if stage == "pick":
        return (run_dir / pick_stage.PICK_FILE).exists()
    if stage == "tree":
        return (run_dir / tree_stage.TREE_FILE).exists()
    if stage == "write":
        record = read_json(run_dir / "verify.json")
        return bool(record) and record.get("passes") is True
    if stage == "export":
        return all((run_dir / name).exists() for name in ("report.docx", "report.pdf", "evidence.csv"))
    raise ValueError(f"no such stage: {stage}")


def levels_done(stage: str, run_dir: Path) -> bool:
    """Says whether a levels stage is done: the notes when notes/summary.json names a document,
    the write when report.md and appendix.md are there and room.json counts nothing lost."""
    if stage == "notes":
        summary = read_json(run_dir / "notes" / "summary.json")
        return bool(summary) and summary.get("documents", 0) > 0
    record = read_json(run_dir / "room.json")
    return (
        (run_dir / "report.md").exists()
        and (run_dir / levels_stage.APPENDIX).exists()
        and bool(record)
        and (record.get("counter") or {}).get("lost") == 0
    )


def estimate(
    room: Path,
    run_dir: Path,
    notes_left: bool,
    write_left: bool,
    chosen: settings.Settings | None = None,
    profile: str = models.DEFAULT_PROFILE,
) -> Estimate:
    """Prices the model stages still to run, each at its own model, from what ingest has written.

    The notes are every document of the room that has sections, counted the way the notes pass
    counts its own request, and billed at NOTES_BILLED_IN and NOTES_BILLED_OUT of that count. The
    group step, where the report is built on the tree, reads GROUP_BILLED_IN of the documents'
    tokens in groups the model's window allows and writes the findings it keeps. The report is the instructions and the room's brief plus the digest's
    rows of DIGEST_ROW_TOKENS, and the writer's reply cap back, as often as the writer calls:
    once, or FULL_WRITER_CALLS times for a writer in full. An OpenRouter model outside PRICES is
    priced at its listed rate and a Claude Code model at zero, a Bedrock model with its inference
    profile's premium. chosen is the settings, else the saved ones.
    """
    chosen = chosen if chosen is not None else settings.current()
    sections = notes_stage.read_sections(run_dir)
    room_tokens = sum(
        notes_stage.request_tokens(sections[doc])
        for doc in room_documents(room).values()
        if sections.get(doc)
    )
    tasks: dict[str, dict] = {}
    notes_tokens = 0
    if notes_left:
        notes_tokens = room_tokens
        tasks["notes"] = {
            "model": chosen.notes,
            "dollars": price(
                chosen.notes,
                round(notes_tokens * NOTES_BILLED_IN),
                round(notes_tokens * NOTES_BILLED_OUT),
                profile=profile,
            ),
        }
    group_tokens = 0
    findings = 0
    if chosen.write in settings.TREE_MODES:
        findings = tree_stage.FINDING_ROWS.get(chosen.group, write_stage.DIGEST_ROWS)
        if not done("tree", run_dir):
            system = tree_stage.instructions(room, len(room_documents(room)), findings)
            reads = round(room_tokens * GROUP_BILLED_IN)
            groups = max(1, math.ceil(reads / max(1, tree_stage.group_budget(chosen.group, system))))
            group_tokens = reads + groups * estimate_tokens(system)
            tasks["group"] = {
                "model": chosen.group,
                "dollars": price(
                    chosen.group,
                    group_tokens,
                    min(findings * TOKENS_PER_FINDING, groups * tree_stage.MAX_OUTPUT_TOKENS),
                    profile=profile,
                ),
            }
    write_tokens = 0
    if write_left:
        brief = write_stage.brief_path(room).read_text(encoding="utf-8")
        rows = write_stage.DIGEST_ROWS if chosen.write != "tree" else 0
        rows += findings
        write_tokens = estimate_tokens(write_stage.PROMPT + brief) + rows * DIGEST_ROW_TOKENS
        calls = FULL_WRITER_CALLS if write_stage.writes_in_full(chosen.writer) else 1
        tasks["writer"] = {
            "model": chosen.writer,
            "dollars": price(
                chosen.writer, write_tokens * calls, write_stage.reply_cap(chosen.writer), profile=profile
            ),
        }
    return Estimate(
        notes_tokens=notes_tokens,
        write_tokens=write_tokens,
        dollars=sum(task["dollars"] for task in tasks.values()),
        group_tokens=group_tokens,
        tasks=tasks,
    )


def confirm(found: Estimate, yes: bool) -> None:
    """Prints the estimate and asks y/N, raising Stopped as declined on anything but y."""
    counted = [f"{found.notes_tokens} for the notes"]
    if "group" in found.tasks:
        counted.append(f"{found.group_tokens} for the group step")
    counted.append(f"{found.write_tokens} for the report")
    priced = "; ".join(
        f"{settings.TASK_NAMES[task]} {info['model']} ${info['dollars']:.2f}" for task, info in found.tasks.items()
    )
    print(
        f"estimate: {found.tokens} input tokens counted ({', '.join(counted)}), "
        f"about ${found.dollars:.2f} on {priced}"
    )
    if yes:
        return
    try:
        answer = input(f"Spend about ${found.dollars:.2f} on this run? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        raise Stopped("declined", "the estimate was not accepted; nothing was sent")


def grade_recall(sample_dir: Path, report_path: Path, run_dir: Path, name: str) -> dict:
    """Grades one report's recall over the key's facts in code and writes it to run_dir / name.

    The result has the shape rlm.grade.grade writes, with no rubric: the score is the recall.
    """
    key = load_key(sample_dir)
    recall, recalled, missed = measure_recall(key, report_path.read_text(encoding="utf-8"))
    result = {
        "sample": key.sample,
        "report": report_path.name,
        "recall": recall,
        "recalled": recalled,
        "missed": missed,
        "rubric": [],
        "score": recall,
        "model": "none",
        "seconds": 0.0,
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / name).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


class RunState:
    """run.json for one run folder: read once when the run starts, written at every boundary."""

    def __init__(self, run_dir: Path, meter: Meter):
        self.run_dir = run_dir
        self.meter = meter
        before = read_json(run_dir / RUN_FILE) or {}
        self.carried = float(before.get("dollars", 0.0))
        self.estimate = before.get("estimate")
        self.models = before.get("models")
        self.client = before.get("client")
        self.route = before.get("route")
        self.stage = "ingest"
        self.stages: tuple[str, ...] | None = None

    def write(self, status: str, code: str | None = None) -> None:
        """Writes run.json with this stage, this status and the counts read off the run folder."""
        summary = read_json(self.run_dir / "notes-summary.json") or {}
        noted = int(summary.get("noted", 0))
        if self.stages == LEVELS_STAGES:
            notes = self.run_dir / "notes"
            noted = sum(1 for path in notes.glob("*.json") if path.name != "summary.json") if notes.is_dir() else 0
        grade = read_json(self.run_dir / "grade.json")
        state = {
            "stage": self.stage,
            "status": status,
            "code": code,
            "documents_noted": noted,
            "dollars": round(self.carried + self.meter.dollars, 6),
            "estimate": self.estimate,
            "recall": grade["recall"] if grade else None,
            "models": self.models,
            "version": __version__,
        }
        if self.stages is not None:
            state["stages"] = list(self.stages)
        if self.client is not None:
            state["client"] = self.client
            state["route"] = self.route
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / RUN_FILE).write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def resolve_settings(args: argparse.Namespace) -> settings.Settings:
    """The models and the build of this run, from the first of these that names each field: a
    flag, the run's own settings file, the settings saved on this machine, the defaults. A
    ranker's run builds no tree, so the saved way of writing does not carry over to it."""
    found = settings.current()
    if args.settings:
        found = settings.from_dict(json.loads(Path(args.settings).read_text(encoding="utf-8")), found)
    flags = {
        "notes": args.notes_model,
        "group": args.middle_model,
        "writer": args.writer_model,
        "write": "" if args.write == DOSSIER else args.write,
    }
    flags = {name: value for name, value in flags.items() if value is not None}
    if args.rank is not None and "write" not in flags:
        flags["write"] = ""
    if flags:
        found = settings.from_dict(flags, found)
    return found


def check_settings(found: settings.Settings, gateway: Gateway | None) -> None:
    """Refuses settings that cannot run before any model call: a model no provider serves or a
    way of writing that is none.

    An OpenRouter id the five models of PRICES do not vouch for is looked up in OpenRouter's own
    model list, which is free to read and needs no key; the list also gives its price and window.
    """
    listing = None
    if settings.needs_listing(found):
        lister = gateway if gateway is not None else Gateway()
        try:
            listing = lister.models()
        except httpx.HTTPError as exc:
            raise Stopped(
                "unexpected", f"OpenRouter's model list could not be read to check the models: {type(exc).__name__}"
            ) from exc
        register_listing(listing, lister.context_lengths)
    try:
        settings.validate(found, listing)
    except settings.UnknownModel as exc:
        raise Stopped("unknown-model", str(exc)) from exc
    except settings.SettingsError as exc:
        raise Stopped("bad-settings", str(exc)) from exc


def gateway_for(found: settings.Settings, gateway: Gateway | None, ranked: bool = False) -> Gateway:
    """The gateway of this run: the one given, else one on OPENROUTER_API_KEY.

    Raises Stopped as a refused key when a used task runs on OpenRouter, or the run has a ranker,
    whose calls are the pick stage's own on OpenRouter, and the key is not in the environment.
    """
    if gateway is None:
        if (settings.needs_key(found) or ranked) and not os.environ.get("OPENROUTER_API_KEY"):
            raise Stopped("key-refused", "OPENROUTER_API_KEY is not set")
        gateway = Gateway()
    return gateway


def route_estimates(
    room: Path, run_dir: Path, notes_left: bool, write_left: bool, chosen: settings.Settings, config: routes.RouteConfig
) -> dict[str, float]:
    """What the model calls ahead would cost on each route the configuration does not have off,
    the notes at the batch price where the run would send them as a batch."""
    found = {}
    for route, status in config.funding.items():
        if status == routes.OFF:
            continue
        priced = estimate(room, run_dir, notes_left, write_left, settings.on_route(chosen, route), config.bedrock_profile)
        found[route] = (batch_priced(priced) if batch_notes(config, route) else priced).dollars
    return found


def bedrock_gated(allowed: list[str], chosen: settings.Settings, config: routes.RouteConfig) -> list[str]:
    """The routes allowed, less Bedrock where its quotas do not pass the gate. Raises
    RouteRefused where none is left."""
    if models.BEDROCK not in allowed:
        return allowed
    on_bedrock = settings.on_route(chosen, models.BEDROCK)
    gate = quotas.gate(
        [on_bedrock.task(task) for task in settings.used_tasks(on_bedrock)],
        config.bedrock_profile,
        config.region,
        config.bedrock_quotas_confirmed,
    )
    for line in gate.lines:
        print(line)
    if gate.ok:
        return allowed
    left = [route for route in allowed if route != models.BEDROCK]
    if not left:
        raise routes.RouteRefused("Bedrock is the only route allowed and its quotas did not pass: " + "; ".join(gate.lines))
    return left


def batch_notes(config: routes.RouteConfig, route: str) -> bool:
    """Says whether a run on a route sends its notes as a batch."""
    return config.batch_notes and route == models.ANTHROPIC


def batch_priced(found: Estimate) -> Estimate:
    """An estimate with its notes at the Message Batches price."""
    if "notes" not in found.tasks:
        return found
    tasks = {name: dict(task) for name, task in found.tasks.items()}
    tasks["notes"]["dollars"] *= 1 - models.BATCH_DISCOUNT
    return Estimate(
        found.notes_tokens, found.write_tokens, sum(task["dollars"] for task in tasks.values()), found.group_tokens, tasks
    )


def levels_estimate(
    text_dir: Path, run_dir: Path, docs: list[str], chosen: settings.Settings, gateway
) -> Estimate:
    """What the levels calls still to make cost, in the shape confirm prints: the notes of the
    documents with none yet and their paragraph calls, and the writer, each at its model. The
    tokens are counted where the gateway counts."""
    notes_dir = run_dir / "notes"
    to_note = [doc for doc in docs if doc not in levels_stage.noted(notes_dir, docs)]
    found = levels_stage.estimate_run(
        text_dir, run_dir, notes_dir, docs, to_note, gateway, chosen.notes, chosen.writer, all_questions()
    )
    tasks = {}
    notes_tokens = found["notes"]["tokens_in"] + found["paragraphs"]["tokens_in"]
    if found["notes"]["calls"] or found["paragraphs"]["calls"]:
        tasks["notes"] = {"model": chosen.notes, "dollars": found["notes_dollars"]}
    tasks["writer"] = {"model": chosen.writer, "dollars": found["writer_dollars"]}
    return Estimate(
        notes_tokens=notes_tokens,
        write_tokens=found["writer"]["tokens_in"],
        dollars=found["dollars"],
        tasks=tasks,
    )


class Counted:
    """A gateway for an estimate: its free counts where the route gives one, else None, so a
    count the route refuses falls back to the estimate made without a counter."""

    def __init__(self, gateway):
        self.gateway = gateway

    def count_tokens(self, model: str, system: str, messages: list[dict]) -> int | None:
        try:
            return self.gateway.count_tokens(model, system, messages)
        except Exception:
            return None


def all_questions() -> list[int]:
    """Every buyer question, 1 to 5, which a run of the product writes."""
    return list(range(1, len(levels_stage.QUESTIONS) + 1))


def run_levels(
    args: argparse.Namespace,
    room: Path,
    run_dir: Path,
    chosen: settings.Settings,
    state: RunState,
    meter: Meter,
    gateway: Gateway | None,
    config: routes.RouteConfig | None,
    phase: int,
) -> None:
    """Runs the levels stages not yet done: the room as text, the notes, the write, the export.
    config is the service's configuration, None outside the service. Raises on a failure, as
    run does."""
    state.stages = LEVELS_STAGES
    state.stage = "notes"
    text_dir = run_dir / levels_stage.TEXT_DIR / room.name
    notes_dir = run_dir / "notes"
    docs = levels_stage.text_room(room, text_dir)
    # The page opens a cited document from sections.jsonl.
    levels_stage.write_sections(text_dir, docs, run_dir)
    notes_left = not done("notes", run_dir, settings.LEVELS)
    write_left = not done("write", run_dir, settings.LEVELS)
    allowed: list[str] = []
    if config is not None:
        inner = gateway if gateway is not None else Gateway()
        estimates = {}
        for route, status in config.funding.items():
            if status != routes.OFF:
                estimates[route] = levels_estimate(
                    text_dir, run_dir, docs, settings.on_route(chosen, route), Counted(inner)
                ).dollars
        allowed = bedrock_gated(routes.allowed(config, estimates), chosen, config)
        state.route = allowed[0]
        chosen = settings.on_route(chosen, state.route)
        state.models = chosen.to_dict()
        print(
            f"route: {state.route} for client {state.client}, of "
            + ", ".join(f"{route} ${dollars:.2f}" for route, dollars in estimates.items())
        )
        gateway = inner
    if notes_left or write_left:
        gateway = gateway_for(chosen, gateway)
        state.stage = "notes" if notes_left else "write"
        found = levels_estimate(text_dir, run_dir, docs, chosen, gateway)
        state.estimate = round(found.dollars, 6)
        state.write("running")
        confirm(found, args.yes)
    if config is not None:
        gateway.region = config.region
        gateway.profile = config.bedrock_profile
        gateway = service.ServiceGateway(
            gateway,
            client=state.client,
            run=run_dir.resolve().name,
            config=config,
            routes=allowed,
            replies=run_dir / "calls.jsonl",
        )

    state.stage = "notes"
    if notes_left:
        state.write("running")
        risknotes.run(
            text_dir, notes_dir, docs, gateway, meter, phase, chosen.notes, risknotes.DEFAULT_EFFORT, keep=True
        )
        if not done("notes", run_dir, settings.LEVELS):
            raise Stopped("empty-reply", "no document of the room was noted")

    state.stage = "write"
    if write_left:
        state.write("running")
        levels_stage.build(
            notes_dir, text_dir, run_dir, gateway, meter, phase, chosen.notes, chosen.writer, all_questions(), docs,
            risknotes.WORKERS, {"dollars": state.estimate},
        )
        if has_key(room):
            grade_recall(room, run_dir / "report.md", run_dir, "grade.json")

    state.stage = "export"
    if not done("export", run_dir):
        state.write("running")
        for path in export_stage.export(run_dir).values():
            print(path)


def service_settings(chosen: settings.Settings) -> None:
    """Refuses, in the service, settings whose tasks are not all Claude on a route."""
    for task in settings.used_tasks(chosen):
        model = chosen.task(task)
        if not models.known_direct(model):
            raise Stopped("bad-settings", settings.refusal(model, task))


def run_earlier(
    args: argparse.Namespace,
    room: Path,
    run_dir: Path,
    chosen: settings.Settings,
    state: RunState,
    meter: Meter,
    gateway: Gateway | None,
    config: routes.RouteConfig | None,
    phase: str,
    stage_argv: list[str],
) -> None:
    """Runs the stages of the earlier pipeline not yet done: ingest, notes, then the map and the
    dossier, the tree or the pick, then the write and the export. config is the service's
    configuration, None outside the service. Raises on a failure, as run does."""
    in_service = config is not None
    if not done("ingest", run_dir):
        state.write("running")
        print(ingest_stage.coverage_line(ingest_stage.ingest(room, run_dir)))

    notes_left = not done("notes", run_dir)
    write_left = not done("write", run_dir)
    if in_service:
        estimates = route_estimates(room, run_dir, notes_left, write_left, chosen, config)
        allowed = bedrock_gated(routes.allowed(config, estimates), chosen, config)
        state.route = allowed[0]
        chosen = settings.on_route(chosen, state.route)
        state.models = chosen.to_dict()
        print(
            f"route: {state.route} for client {state.client}, of "
            + ", ".join(f"{route} ${dollars:.2f}" for route, dollars in estimates.items())
        )
    if notes_left or write_left:
        state.stage = "notes" if notes_left else "write"
        found = estimate(
            room, run_dir, notes_left, write_left, chosen,
            config.bedrock_profile if in_service else models.DEFAULT_PROFILE,
        )
        if in_service and batch_notes(config, state.route):
            found = batch_priced(found)
        state.estimate = round(found.dollars, 6)
        state.write("running")
        confirm(found, args.yes)
        gateway = gateway_for(chosen, gateway, args.rank is not None)
    if in_service:
        inner = gateway if gateway is not None else Gateway()
        inner.region = config.region
        inner.profile = config.bedrock_profile
        gateway = service.ServiceGateway(
            inner,
            client=state.client,
            run=run_dir.resolve().name,
            config=config,
            routes=allowed,
            replies=run_dir / "calls.jsonl",
        )

    mode = chosen.write
    state.stage = "notes"
    if notes_left:
        state.write("running")
        notes_argv = [*stage_argv, "--model", chosen.notes]
        if in_service and batch_notes(config, state.route):
            notes_argv.append("--batch")
        if notes_stage.main(notes_argv, gateway=gateway, ledger=meter) != 0:
            raise Stopped("unexpected", "the notes pass did not start")
        if not done("notes", run_dir):
            raise Stopped("empty-reply", "no document of the room was noted")

    if mode == "tree":
        state.stage = "tree"
        if not done("tree", run_dir):
            state.write("running")
            tree_argv = [str(room), str(run_dir), "--phase", phase, "--model", chosen.group]
            if tree_stage.main(tree_argv, gateway=gateway, ledger=meter) != 0:
                raise Stopped("unexpected", "the tree did not run")
    elif args.rank is None:
        state.stage = "map"
        if not done("map", run_dir):
            state.write("running")
            if map_stage.main([str(room), str(run_dir)]) != 0:
                raise Stopped("unexpected", "the map did not run")

        state.stage = "dossier"
        if not done("dossier", run_dir):
            state.write("running")
            if dossier_stage.main([str(room), str(run_dir)]) != 0:
                raise Stopped("unexpected", "the dossier did not run")

        if mode in ("both", "both-tree-first"):
            state.stage = "tree"
            if not done("tree", run_dir):
                state.write("running")
                tree_argv = [str(room), str(run_dir), "--phase", phase, "--model", chosen.group]
                if tree_stage.main(tree_argv, gateway=gateway, ledger=meter) != 0:
                    raise Stopped("unexpected", "the tree did not run")
    else:
        state.stage = "pick"
        if not done("pick", run_dir):
            state.write("running")
            pick_argv = [str(room), str(run_dir), "--arm", args.rank, "--deal", args.deal, "--phase", phase]
            if pick_stage.main(pick_argv, gateway=gateway, ledger=meter) != 0:
                raise Stopped("unexpected", "the pick did not run")

    state.stage = "write"
    if write_left:
        state.write("running")
        grader = grade_recall if has_key(room) else None
        write_argv = [
            *stage_argv, "--model", chosen.writer, "--models-line", settings.models_line(chosen)
        ]
        if mode == "tree":
            write_argv.append("--tree")
        elif mode in ("both", "both-tree-first"):
            write_argv.append("--both")
            if mode == "both-tree-first":
                write_argv.append("--tree-first")
        elif args.rank is not None:
            write_argv.append("--pick")
        if write_stage.main(write_argv, gateway=gateway, ledger=meter, grader=grader) != 0:
            raise Stopped("unexpected", "the write did not start")
        if not done("write", run_dir):
            raise Stopped("verify-failed", "the report failed the verifier after its one re-ask")

    state.stage = "export"
    if not done("export", run_dir):
        state.write("running")
        for path in export_stage.export(run_dir).values():
            print(path)


def run(args: argparse.Namespace, gateway: Gateway | None, ledger: Ledger | None) -> int:
    """Runs every stage not yet done on one room into one run folder; 0 when the run is done."""
    room = Path(args.room)
    run_dir = Path(args.out) if args.out else Path("runs") / room.name
    if args.phase is not None and args.phase not in PHASE_CAPS:
        print(f"no such phase in the caps: {args.phase}")
        return 2
    if not room.is_dir():
        print(f"no room at {room}")
        return 2
    if args.write is not None and args.rank is not None:
        print(f"--write {args.write} does not go with --rank")
        return 2
    if args.phase is not None and ledger is None:
        ledger = Ledger(Path(__file__).resolve().parents[2] / "LEDGER.md")
    meter = Meter(ledger if args.phase is not None else None)
    # A stage module asks for a phase to book to; without --phase the meter books nothing and
    # caps nothing, so the phase it is handed is only a name.
    phase = str(args.phase if args.phase is not None else 8)
    stage_argv = [str(room), str(run_dir), "--phase", phase]

    state = RunState(run_dir, meter)
    in_service = settings.service_mode()
    config = None
    try:
        try:
            chosen = resolve_settings(args)
        except (settings.SettingsError, OSError, ValueError) as exc:
            raise Stopped("bad-settings", str(exc)) from exc
        state.models = chosen.to_dict()
        state.stage = "ingest"
        if chosen.write == settings.LEVELS:
            state.stages = LEVELS_STAGES
            state.stage = LEVELS_STAGES[0]
        if in_service:
            if not (args.client or "").strip():
                raise Stopped("bad-settings", "a run of the service names its client with --client")
            state.client = args.client.strip()
            config = routes.load_config()
        check_settings(chosen, gateway)
        if in_service:
            service_settings(chosen)

        if chosen.write == settings.LEVELS:
            run_levels(args, room, run_dir, chosen, state, meter, gateway, config, int(phase))
        else:
            run_earlier(args, room, run_dir, chosen, state, meter, gateway, config, phase, stage_argv)
    except Exception as exc:
        code = code_of(exc)
        state.write("failed", code)
        detail = f"{type(exc).__name__}: {exc}" if code == "unexpected" else str(exc)
        print(f"error: {code}: {detail}")
        return 1

    state.write("done")
    grade = read_json(run_dir / "grade.json")
    recall = f", recall {grade['recall']:g}" if grade else ""
    print(
        f"done: {run_dir}, ${state.carried + meter.dollars:.4f} spent against an estimate of "
        f"${(state.estimate or 0.0):.4f}{recall}"
    )
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Reads the command line."""
    parser = argparse.ArgumentParser(
        prog="diligence-reader",
        description="Reads a data room and writes a cited, verified findings report.",
    )
    parser.add_argument("--version", action="version", version=f"diligence-reader {__version__}")
    commands = parser.add_subparsers(dest="command")
    runner = commands.add_parser("run", help="run every stage not yet done on one room")
    runner.add_argument("room", help="the folder holding the room's documents")
    runner.add_argument(
        "--out", default=None, help="the run folder, runs/<room> under the current folder by default"
    )
    runner.add_argument("--yes", action="store_true", help="accept the estimate without asking")
    runner.add_argument(
        "--phase",
        type=int,
        default=None,
        help="book the calls to LEDGER.md under this phase and its cap; for this build's own runs",
    )
    runner.add_argument(
        "--rank",
        choices=pick_stage.ARMS,
        default=None,
        help="rank the room against the acquisition checklist with this ranker, in place of the map",
    )
    runner.add_argument(
        "--deal",
        choices=pick_stage.DEALS,
        default="share",
        help="the deal type the checklist is asked for; it matters only with --rank",
    )
    runner.add_argument(
        "--write",
        choices=(settings.LEVELS, "tree", "both", "both-tree-first", DOSSIER),
        default=None,
        help="levels, the default: risk notes, then one paragraph per agreement and one section per "
        "buyer question; tree: models read the notes in groups and keep what the report reads, in "
        "place of the map; both: the report reads the dossier digest and the tree's findings it "
        "lacks; both-tree-first: the same, the tree's findings first; dossier: the map and the dossier",
    )
    runner.add_argument(
        "--notes-model",
        dest="notes_model",
        default=None,
        help="the model of the notes: an anthropic/ or bedrock/ id, an OpenRouter id or "
        "claude-code/<model>; the saved or default model when left off",
    )
    runner.add_argument(
        "--middle-model",
        dest="middle_model",
        default=None,
        help="the model of the group step, which runs with --write tree or both and not in the levels; "
        "same choices as --notes-model",
    )
    runner.add_argument(
        "--writer-model",
        dest="writer_model",
        default=None,
        help="the model of the writer; same choices as --notes-model",
    )
    runner.add_argument(
        "--settings",
        default=None,
        help="a JSON file of model settings for this run, laid over the saved settings",
    )
    runner.add_argument(
        "--client",
        default=None,
        help="the client a run of the private service is metered and capped to; required there",
    )
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
    return args


def main(
    argv: list[str] | None = None,
    gateway: Gateway | None = None,
    ledger: Ledger | None = None,
) -> int:
    """The console script. A test hands it a gateway on a fake transport and a ledger of its own."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.command is None:
        return 2
    return run(args, gateway, ledger)


if __name__ == "__main__":
    sys.exit(main())
