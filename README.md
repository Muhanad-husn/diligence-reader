# diligence-reader

Reads an acquisition data room and writes a findings report a deal team can act on. It reads
each contract whole, writes one plain paragraph per agreement, then writes the report by the
buyer's questions. Code checks the numbers and certainty words against the source, turns the
model's handles into citations, and lists what is still missing.

It is a rebuild of the recursive language model (RLM) run that John Adeojo published on his
Project Atlas data room ([brainqub3/claude_code_RLM](https://github.com/brainqub3/claude_code_RLM),
[brainqub3/synthetic-dataRoom](https://github.com/brainqub3/synthetic-dataRoom)).

## Deployment version 0.9.0, 2026-10-18

| | |
|---|---|
| **Repository** | Muhanad-husn/diligence-reader, `main`. Version 0.9.0 was built in a private repository (branch `private/routes`, last merge PR #15, 2026-10-18) and merged here on 2026-12-12. That repository is archived; issue numbers marked "private" refer to it. |
| **Status** | Open source, not run as a hosted service. The service layer (`deploy/service.json`) ships switched off. |
| **Pipeline** | The levels pipeline, run with `python -m rlm.levels`. |
| **Model** | Haiku 5.5 on the Anthropic API key, for the notes and the writer. |
| **Cost per room** | About $0.50 to $0.75. |
| **Total spend** | $44.24 of the $50 ceiling, $5.76 left. No top-ups. |

**The bar (issue #5).** Every high-importance key fact is in the report body. At least 90% of all
key facts are in the body. Every key fact is in the report or its appendix. Where the scorer
missed a fact stated in other words, the body was read.

**Seven unseen rooms.** Real SEC-filed contract rooms, each run one at a time.

| Room | Result |
|---|---|
| Visteon | Passed (21 of 22 in body) |
| Scientific Industries | Passed |
| Allis-Chalmers | Passed by reading, after the final step (PR #11) |
| iPCS | Failed first on Sprint's 20-year exclusive term. Passed after the opening section (PR #12): 22 of 24 in body, 12 of 12 high |
| C&D Technologies | Passed on its first run: 12 of 12 high, 24 of 25 in body |
| TekInsight | Passed on its first run: 13 of 13 high, 24 of 25 in body |
| Eltrax | Failed first on the Cereus 1.667 share exchange, mentioned without its figure. Passed after PR #13: 11 of 11 high, 23 of 24 in body |

Seven of seven pass the bar. Every room had all its facts in the report or the appendix.

## How it works

The levels pipeline is in `src/rlm/levels.py`. The notes come from `src/rlm/risknotes.py`.

| Step | Kind | What it does |
|---|---|---|
| 1. Risk notes | Model, one read per contract | Reads each contract whole, once. Its terms become items, each with a tier, a kind, one sentence and a quote copied from the document |
| 2. Level 1 | Model, one call per agreement | Writes one paragraph per agreement, as an analyst would: what it is, what the sale does to it, the money, what survives closing, what is missing. Names the buyer's questions it bears on |
| 3. Level 2 | Model, one call per question | Reads every agreement's paragraph under its handle, such as [A07], and writes the section. A large room is cut into groups and the groups are merged |
| 4. Level 3 | Model | Writes the recommendation line and the most material issue |
| 5. Opening section | Model | Writes "What does the business rest on?" |
| 6. Gap step | Model | Lists what a buyer must know before signing that the sections lack, and adds it. Adds any figure the body mentions without giving it (PR #13) |
| 7. Checks | Code | Turns handles into citations, checks numbers and certainty words, asks back once, and lists what is still missing in the appendix. Code never ranks, cuts or assembles what a model wrote |

## Run it

```
pip install -e ".[dev]"
export ANTHROPIC_API_KEY=...
python -m rlm.levels <room> <run_dir>
```

Set `ANTHROPIC_API_KEY` to the Anthropic API key. Python 3.13.

A rerun of a room passes the earlier run folder with `--from-notes`, so the saved notes are not
paid for again. One rerun that left the flag out paid $0.72 again.

```
python -m rlm.levels <room> <run_dir> --from-notes <earlier run_dir>
```

Tests run with `pytest -q`. Artefacts land under `runs/` and are never committed.

### The command, the web page and the image

All three run the levels pipeline by default, on Haiku 5.5 with `ANTHROPIC_API_KEY`; no
OpenRouter key is needed. The stages shown are notes, write and export. A room may hold PDF,
XLSX, CSV, TXT, EML, MBOX and markdown files, in folders.

- **Command:** `diligence-reader run <room> --out <folder>`. It prints the estimate and asks
  before the first call; `--yes` accepts it. Running the same command again resumes, and notes
  already written are not paid again. Without `--phase` nothing is booked to `LEDGER.md`.
- **Web page:** levels is the first and default way of writing the report under Models. Export
  gives Word and PDF with the appendix, and an evidence CSV with one row per cited line.
- **Image and Helm:** the image runs as the MergeSeat service, which pays only from a credit-funded route. Its
configuration, `deploy/service.json`, marks the Anthropic API route self-paid and Bedrock's 5.5
quotas unconfirmed, so a run in the image stops on `no-route` until one of two things happens:
the founder's yes (`allow_self_paid: true`) or AWS raising the Bedrock quotas. On Kubernetes the key
  reaches each Job only from a Secret named in the Helm values.

The 0.8.0 pipeline stays selectable: `--write dossier` (the map and the dossier), `tree`, `both`
or `both-tree-first`, with the models of each task set as before.

### When a run stops

`diligence-reader run` exits non-zero with one of these codes and writes the same code to `run.json` in the run folder. Running the same command
again resumes from the stage that stopped.

| Code | What to do |
|---|---|
| `key-refused` | OpenRouter refused the key (401 or 403). Check the key, or make a new one at openrouter.ai/keys. |
| `no-credits` | The key's account has no credits left (402). Add credits at openrouter.ai/settings/credits, then run again. |
| `unknown-model` | A model id is not one this tool can run; the message names it. Pick it again. Nothing was sent. |
| `bad-settings` | The model settings cannot be run (an empty field, or a way of writing the report that is none). Nothing was sent. |
| `rate-limited` | OpenRouter kept answering 429. Wait a few minutes, then run again. |
| `empty-reply` | A model returned nothing twice for the same request. Run again; the stage is retried. |
| `unreadable-file` | A document in the room could not be read. Remove or convert the file named in the message, then run again. |
| `verify-failed` | The report did not pass the verifier after its one rewrite. Run again to write it once more. |
| `cap-reached` | The run would pass its spending cap. Nothing past the cap was sent. |
| `no-route` | The image's service has no funded route to the model. See the image note above. |
| `declined` | The estimate was not confirmed. Run again and answer y, or pass --yes. |
| `unexpected` | Anything else. Open an issue with the run's run.json attached; it holds no document text and no key. |

## Known limits

- The report body runs 82 to 102 KB.
- The opening section repeats some debt points from question 2.
- A run in the Docker image stops on `no-route` until the founder's yes or the Bedrock quotas.
- A levels report's cited documents are text copies: a citation opens on the page at its line in the text copy, not at a PDF page or a sheet cell.
- Bedrock: Claude 5.5 quotas are at 0 on the AWS account. The request to AWS is open. A one-time Bedrock check, capped at $1, waits on it.

## History

Everything before 0.9.0 is in [archive/README.md](archive/README.md). In short:

- 0.8.0 (public, 2026-10-15): seven-stage pipeline, rubric 100/100 on Project Atlas. The build cost $18.95 for phases 0 to 7, 5 to 9 September 2026.
- Phase 8 product: web page, command, image and export, done 2026-10-04.
- Real rooms the 0.8.0 pipeline failed: the sealed Meadowbrook room (#170, 6 of 24 against a bar of 85 percent) and the unseen KeySpan room (private #1, 13 of 22 in the body). They led to this build.
- The three practice samples are retired from model runs (founder, 2026-10-11). They stay as pytest fixtures.

## See also

- [PLAN.md](PLAN.md): the plan of record
- [RULES.md](RULES.md): the one page of rules
- [REPORT.md](REPORT.md): the project report
- [LEDGER.md](LEDGER.md): every dollar spent
- [samples/README.md](samples/README.md): the samples and their keys
- [archive/README.md](archive/README.md): what came before 0.9.0

## Credit and licence

The task, the room, the key, the rubric and the winning shape are John Adeojo's. The rebuild
would not exist without a published run to measure against.

Code and documentation: Apache License 2.0, see [`LICENSE`](LICENSE). Third-party samples
keep their own licences, listed in [`NOTICE`](NOTICE).

Built by [MergeSeat](https://mergeseat.com), a one-person software shop whose line is that
machine output is only usable if you can check it and refuse it. The verifier stage is that
line as code: the checks step of the levels pipeline.
