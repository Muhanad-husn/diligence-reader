# RLM: the plan of record, deployment 0.9.0

Written 2026-10-18. This is the plan of record. It replaces `archive/PLAN-2026-10-16.md`, which
holds the full history, the bake-offs and the phase detail.

## 1. What is built

Deployment 0.9.0 (`pyproject.toml`). Built in the private repository `Muhanad-husn/diligence-reader-private`,
branch `private/routes` (last merge PR #15, 2026-10-18), and merged into the public repository
`Muhanad-husn/diligence-reader` on 2026-12-12. The private repository is archived; issue numbers
marked "private" refer to it.

The deployed pipeline is the levels pipeline. It runs as `python -m rlm.levels <room> <run_dir>`
(`src/rlm/levels.py`), on notes from `src/rlm/risknotes.py`.

1. Risk notes. Each contract is read whole, once. Its terms become items with a tier, a kind, one
   sentence and a quote copied from the document.
2. Level 1. One paragraph per agreement, the one an analyst would write: what it is, what the sale
   does to it, the money, what survives closing, what is missing. Each paragraph says which of the
   buyer's questions it bears on.
3. Level 2. One writer call per question. It reads every agreement's paragraph under a handle such
   as [A07] and writes the section. A large room is cut into groups and merged.
4. Level 3. The recommendation line and the most material issue.
5. An opening section, "What does the business rest on?".
6. The gap step. It lists what a buyer must know before signing that the sections lack, and adds
   it. It also adds a figure the body mentions without giving (PR #13).
7. Code checks. It turns handles into citations, checks numbers and certainty words, asks back
   once, and lists what is still missing in the appendix.

A rerun of a room passes `--from-notes <earlier run_dir>`, so saved notes are not paid for again.

**One repository.** The public and private split of 2026-10-09 ended on 2026-12-12 (founder): the
Anthropic API and Bedrock routes, the batch path and the client preset are now in the public
repository. Diligence Reader is not run as a hosted service. The licence stays Apache-2.0.

**The product runs it.** `diligence-reader run`, the web page and the Docker image run the levels
pipeline by default (stages notes, write, export). The 0.8.0 pipeline stays selectable with
`--write dossier`, `tree`, `both` or `both-tree-first`. The Docker image runs as the MergeSeat service, which pays only from a credit-funded route. Its
configuration, `deploy/service.json`, marks the Anthropic API route self-paid and Bedrock's 5.5
quotas unconfirmed, so a run in the image stops on `no-route` until one of two things happens:
the founder's yes (`allow_self_paid: true`) or AWS raising the Bedrock quotas.

## 2. The method

The model writes the report in levels. Code does not rank, cut or assemble what a model wrote.
Code turns handles into citations, checks numbers and certainty words, asks back once, and lists
what is still missing.

A fact an unseen room misses becomes a fix to the writer steps, and every later room runs with
it. Two examples:

- iPCS lost Sprint's 20-year exclusive term. The opening section put it back (PR #12).
- Eltrax named the Cereus 1.667 share exchange without its figure. The gap step added the figure
  (PR #13).

## 3. The gate

The gate is unseen real rooms, run one at a time, against the issue #5 bar:

- every high-importance key fact is in the report body;
- at least 90% of all key facts are in the report body;
- every key fact is in the report or its appendix.

Where the scorer missed a fact stated in other words, the body was read.

| Room | Result |
|---|---|
| Visteon | passed, 21 of 22 in body |
| Scientific Industries | passed |
| Allis-Chalmers | passed by reading, after the final step (PR #11) |
| iPCS | failed first, passed after the opening section (PR #12): 22 of 24 in body, 12 of 12 high |
| C&D Technologies | passed on its first run: 12 of 12 high, 24 of 25 in body |
| TekInsight | passed on its first run: 13 of 13 high, 24 of 25 in body |
| Eltrax | failed first, passed after PR #13: 11 of 11 high, 23 of 24 in body |

Seven of seven unseen rooms pass. Every room had all its facts in the report or the appendix.

**The three practice samples** (`atlas`, `northwind`, `northstar-dental`) are pytest fixtures only.
They get no model run (founder, 2026-10-11).

## 4. Status

One row per phase. Dollars are from `LEDGER.md`, 2026-10-18.

| Phase | Name | State | Dollars |
|---|---|---|---|
| 0 | Fixtures | done | 0.00 |
| 1 | Ingest | done | 0.00 |
| 2 | Notes | done | 2.62 |
| 3 | Map | done | 0.00 |
| 4 | Dossier | done | 0.00 |
| 5 | Report | done | 8.28 |
| 6 | Widen | done | 7.78 |
| 7 | Compare | done | 0.26 |
| 8 | Product | done | 12.79 |
| 9 | Real rooms | done 2026-10-17: seven of seven unseen rooms pass (private #5) | 12.50 |

Phase 9 had two early failures. #170, the sealed Meadowbrook room, scored 6 of 24 against a bar
of 85 percent. Private #1, the unseen KeySpan room, scored 13 of 22 in the body. Private #1 led
to #2 and then #5, and #5 passed all seven rooms.

The phase rows are rounded to the cent; the ledger total is $44.24.

Detail of every phase: `archive/PLAN-2026-10-16.md` section 4a.

## 5. Models

The levels pipeline uses one model on one route.

| Task | Model | Route |
|---|---|---|
| Risk notes (step 1) and every writer call (levels 1 to 3, opening section, gap step) | Haiku 5.5, `anthropic/claude-haiku-5-5` | Anthropic API key (`ANTHROPIC_API_KEY`) |

Pipeline model stages never run on the Claude Code subscription (founder, 2026-10-15).

The 0.8.0 pipeline, when chosen, keeps its presets: GLM 5.3 Flash for the notes and GLM 5.3 for
the writer on OpenRouter, or Haiku and Sonnet on Claude Code for development only. Detail is in
`archive/PLAN-2026-10-16.md` section 5.

## 6. Money

- Ceiling: $50 in total.
- Spent: $44.24. Left: $5.76.
- No top-ups. The ledger refuses any call that would go past the ceiling.
- `LEDGER.md` is the only record of spend. The code that makes a call writes its row; a row added
  by hand says so.
- The phase caps are enforced by `src/rlm/gateway.py`. The phase 9 cap is $14.50.
- A room costs about $0.50 to $0.75 on Haiku 5.5.

## 7. Open

a. A paying route for the image. The Anthropic API route is self-paid and waits on the founder's
   yes; Bedrock waits on b.
b. Bedrock quotas. Claude 5.5 quotas read 0 on the AWS account. The request to AWS is open. The
   one-time Bedrock check, capped at $1, waits on it.
c. Report length and repeated points. The report body runs 82 to 102 KB. The opening section
   repeats some debt points from question 2.

**Recommendation: settle (a) by (b).** Bedrock is credit-funded, so the quota raise opens the image
without any self-paid spend.

## 8. Decisions that still bind

- The licence is Apache-2.0.
- One public repository (founder, 2026-12-12). It replaces the public and private split of
  2026-10-09. Not run as a hosted service, so section 7 a and b are parked.
- Haiku 5.5 runs on the Anthropic API key, not the subscription (founder, 2026-10-15).
- The AI writes the report in levels. Code checks it and never ranks, cuts or assembles it.
- The three practice samples are retired from model runs (founder, 2026-10-11). Pytest only.
- No top-ups. The build finishes on the remaining balance.

Earlier decisions are in `archive/PLAN-2026-10-16.md`, section 10 and the archive notes.
