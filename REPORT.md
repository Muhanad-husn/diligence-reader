# Deployment report: version 0.9.0

*18 October 2026. Repository Muhanad-husn/diligence-reader-private, branch `private/routes`, commit fb63ea0.*

*Kept as written. Since 2026-12-12 this code is in the public repository Muhanad-husn/diligence-reader and the private one is archived.*

## 0. What it is

The tool reads a data room, the set of contracts a buyer's team must go through before an
acquisition closes, and writes a findings report for the deal team. Version 0.9.0 is the levels
pipeline, run with `python -m rlm.levels`.

A model reads each contract once and writes one plain paragraph for it. A model then writes each
section of the report from those paragraphs, one section per buyer question, then the
recommendation, the opening section and a last check for what a buyer must know before signing.
Code never ranks, cuts or assembles what a model wrote. It turns the model's handles into
citations, checks each figure and certainty word against the source, asks back once, and lists
what is still missing in the appendix.

`diligence-reader run`, the web page and the Docker image run it by default. A run in the image
needs a paying route first: the founder's yes for the self-paid Anthropic API route, or the
Bedrock quotas.

## 1. The bar

Set in private issue #5:

- Every high-importance key fact is in the report body.
- At least 90 percent of all key facts are in the body.
- Every key fact is in the report or its appendix.

Where the scorer missed a fact stated in other words, the body was read.

## 2. Results

Seven real SEC-filed contract rooms, run one at a time. None was used to build the tool.

| Room | Result |
|---|---|
| Visteon | passed, 21 of 22 in the body |
| Scientific Industries | passed |
| Allis-Chalmers | passed by reading, after the final step (PR #11) |
| iPCS | passed after the opening section (PR #12): 12 of 12 high, 22 of 24 in the body |
| C&D Technologies | passed on its first run: 12 of 12 high, 24 of 25 in the body |
| TekInsight | passed on its first run: 13 of 13 high, 24 of 25 in the body |
| Eltrax | passed after PR #13: 11 of 11 high, 23 of 24 in the body |

Seven of seven pass the bar. Every room had all its facts in the report or appendix.

Two rooms failed on their first run, and each failure became a fix that every later room ran
with. iPCS missed Sprint's 20-year exclusive term; the opening section, "What does the business
rest on?", added in PR #12, fixed it. Eltrax named the Cereus 1.667 share exchange without its
figure; the last step now adds any figure the body mentions without giving (PR #13). C&D
Technologies and TekInsight then passed on their first run.

## 3. What changed to get here

The 0.8.0 pipeline held the practice samples, with a rubric of 100 out of 100 on Project Atlas.
It failed real rooms: Meadowbrook (#170) got 6 of 24 against a bar of 85 percent, and KeySpan
(private #1) got 13 of 22, 59 percent. The answer was private #5: the AI writes the report in
levels, and code only checks what it wrote.

## 4. Money

A room costs about $0.50 to $0.75 on Haiku 5.5. The whole build has spent $44.24 of the $50
ceiling, leaving $5.76, with no top-ups. The ledger refuses any call past the ceiling.

A rerun of a room passes `--from-notes <earlier run_dir>`, so saved notes are not paid again.
One rerun that left it out paid $0.72 again.

## 5. What still stands against it

- A run in the Docker image stops on `no-route` until the founder's yes or the Bedrock quotas.
- The report body runs 82 to 102 KB.
- The opening section repeats some debt points from question 2.
- Bedrock: the Claude 5.5 quota is at 0 on the AWS account. The request to AWS is open. A one-time Bedrock check, capped at $1, waits on it.

Recommendation: press AWS on the quotas. Bedrock is credit-funded, so the raise opens the image
with no self-paid spend.

## 6. Credit

The task, the Project Atlas room, its key and its rubric are John Adeojo's, from his published
RLM run. The rebuild would not exist without it.

The report of 10 September 2026 and every earlier result: [`archive/REPORT-2026-09-10.md`](archive/REPORT-2026-09-10.md).
