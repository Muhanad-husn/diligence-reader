"""`python -m rlm.room_costs`: what each test room would cost on each route, with no call made.

For each room it reads, and only reads, the latest run under --runs whose three tasks ran on
Claude Code (Haiku 5.5 notes, Sonnet 5.5 group step and writer): the tokens that run recorded for
the notes (notes-summary.json), the group step (tree.json) and the writer (write-summary.json).
It prices them on four routes at rlm.models' rates: Bedrock through the us. profile, Bedrock
through the global. profile, the Anthropic API live, and the Anthropic API with the notes in a
Message Batch. Bedrock has no batch for the 5.5 models, so both Bedrock rows are live.

What the projection assumes, each making it a ceiling rather than a forecast:
- Every input token is priced at the plain input rate; the cache reads a run would make are not
  counted as a saving.
- Claude Code's tokens include its own few hundred tokens a call, which a direct call does not send.
- The group step: the Claude Code run read its notes in groups of up to 100,000 tokens; the
  service reads them in groups of service_group_budget tokens, the size rlm.tree gives a direct
  model. The notes read are the same; each extra group sends the instructions once more, so the
  projection adds system_tokens per extra group. The output is kept as recorded.
- The writer: the Claude Code writer wrote in full over several calls; the service's writer on a
  direct model makes one call with a shorter reply cap, so the recorded writer tokens are an
  upper bound.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

from rlm import models
from rlm import tree as tree_stage
from rlm import write as write_stage
from rlm.gateway import estimate_tokens
from rlm.key import room_documents

ROOT = Path(__file__).resolve().parents[2]

# The three test rooms.
SAMPLES = ("atlas", "northwind", "northstar-dental")

# What a run's tasks must have run on to be read.
CLAUDE_NOTES = "claude-code/claude-haiku-5-5"
CLAUDE_SONNET = "claude-code/claude-sonnet-5-5"

# The routes priced, as the table names them: the prefix, the Bedrock profile, the notes batched.
ROUTES = {
    "bedrock us.": ("bedrock", "us", False),
    "bedrock global.": ("bedrock", "global", False),
    "anthropic": ("anthropic", "us", False),
    "anthropic, notes batched": ("anthropic", "us", True),
}


@dataclass
class Projection:
    """One room's recorded tokens, its group step at the service's sizing, and its dollars per route."""

    run: Path
    notes_in: int
    notes_out: int
    groups: int
    group_in: int
    group_out: int
    writer_in: int
    writer_out: int
    dollars: dict = field(default_factory=dict)


def read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def same_documents(run: Path, room: Path | None) -> bool:
    """Says whether a run read exactly the documents of a room, by its sections.jsonl."""
    if room is None or not (run / "sections.jsonl").exists():
        return False
    seen = set()
    for line in (run / "sections.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            seen.add(json.loads(line)["doc"])
    return seen == set(room_documents(room).values())


def latest_run(runs_root: Path, sample: str, room: Path | None = None) -> Path | None:
    """The run folder, one or two levels under runs_root, of the latest run of a room whose
    notes, group step and writer all ran on Claude Code; None where there is none. A run is the
    room's where its notes summary names the room, or, room given, where it read exactly the
    room's documents (a run of the stage commands names its run folder instead)."""
    found = []
    for state in list(Path(runs_root).glob("*/run.json")) + list(Path(runs_root).glob("*/*/run.json")):
        run = state.parent
        try:
            chosen = read(state).get("models") or {}
            summary = read(run / "notes-summary.json")
        except (OSError, ValueError):
            continue
        if (
            chosen.get("notes") == CLAUDE_NOTES
            and chosen.get("writer") == CLAUDE_SONNET
            and (run / "tree.json").exists()
            and (run / "write-summary.json").exists()
            and (summary.get("sample") == sample or same_documents(run, room))
        ):
            found.append((state.stat().st_mtime, run))
    return max(found)[1] if found else None


def service_group_budget(system_tokens: int) -> int:
    """The note tokens one group call carries on a direct model: rlm.tree's sizing for a model
    with the default window."""
    return int(tree_stage.DEFAULT_WINDOW * tree_stage.MARGIN) - system_tokens - tree_stage.MAX_OUTPUT_TOKENS


def system_tokens_of(room: Path) -> int:
    """The tokens of one group call's instructions for a room, by the repository's estimate."""
    findings = tree_stage.FINDING_ROWS.get("bedrock/claude-sonnet-5-5", write_stage.DIGEST_ROWS)
    return estimate_tokens(tree_stage.instructions(room, len(room_documents(room)), findings))


def project(run: Path, system_tokens: int) -> Projection:
    """A room's projection from one recorded run."""
    notes = read(run / "notes-summary.json")
    tree = read(run / "tree.json")
    writer = read(run / "write-summary.json")
    read_tokens = sum(int(group.get("tokens", 0)) for group in tree.get("groups") or [])
    groups = max(1, math.ceil(read_tokens / service_group_budget(system_tokens)))
    recorded_groups = max(1, len(tree.get("groups") or []))
    found = Projection(
        run=run,
        notes_in=int(notes["tokens_in"]),
        notes_out=int(notes["tokens_out"]),
        groups=groups,
        group_in=int(tree["tokens_in"]) + max(0, groups - recorded_groups) * system_tokens,
        group_out=int(tree["tokens_out"]),
        writer_in=int(writer["tokens_in"]),
        writer_out=int(writer["tokens_out"]),
    )
    for name, (prefix, profile, batch) in ROUTES.items():
        found.dollars[name] = (
            models.estimate(f"{prefix}/claude-haiku-5-5", found.notes_in, found.notes_out, batch=batch, profile=profile)
            + models.estimate(f"{prefix}/claude-sonnet-5-5", found.group_in, found.group_out, profile=profile)
            + models.estimate(f"{prefix}/claude-sonnet-5-5", found.writer_in, found.writer_out, profile=profile)
        )
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rlm.room_costs", description=__doc__.splitlines()[0])
    parser.add_argument("--runs", default="runs", help="the runs folder to read; nothing is written there")
    parser.add_argument("--samples", nargs="+", default=list(SAMPLES), help="the rooms")
    parser.add_argument("--rooms", default=str(ROOT / "samples"), help="the folder of the rooms' documents and briefs")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    print("| room | run read | notes in / out | group calls, in / out | writer in / out | " + " | ".join(ROUTES) + " |")
    print("|---" * (5 + len(ROUTES)) + "|")
    for sample in args.samples:
        room = Path(args.rooms) / sample
        run = latest_run(Path(args.runs), sample, room if room.is_dir() else None)
        if run is None:
            print(f"| {sample} | no Claude Code run recorded | " + " | ".join("" for _ in range(3 + len(ROUTES))) + " |")
            continue
        system = system_tokens_of(room) if (room / "brief.md").exists() else 0
        found = project(run, system)
        print(
            f"| {sample} | {run.relative_to(args.runs).as_posix()} | {found.notes_in:,} / {found.notes_out:,} | "
            f"{found.groups}, {found.group_in:,} / {found.group_out:,} | {found.writer_in:,} / {found.writer_out:,} | "
            + " | ".join(f"${found.dollars[name]:.2f}" for name in ROUTES)
            + " |"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
