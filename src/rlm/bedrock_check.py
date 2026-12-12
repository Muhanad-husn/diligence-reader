"""`python -m rlm.bedrock_check`: one small real call per Bedrock model id, under a $1 cap.

The check the founder runs once AWS has raised the account's 5.5 quotas (issue #166). It first
reads the quotas (rlm.quotas) and makes no model call unless each model's quotas read above
zero, or, where a Bedrock API key alone cannot read them, unless --quotas-confirmed says the
founder has seen them raised. It then sends one minimal call to each id of
rlm.models.BEDROCK_IDS through the service's own path (rlm.service.ServiceGateway on the Bedrock
route alone), so each call is counted, printed with its input tokens and its worst case before
it is sent, capped, and booked to the meter as client CLIENT. The cap is the meter's total for
that client across every run of the check, $1 unless --cap says less; a call that could pass it
is refused before it is sent. It reports, per id, ok or fail and what the meter booked for the
call from the usage Bedrock reported. The AWS bill is the authority on the price.

The key: BEDROCK_API_KEY, else AWS_BEARER_TOKEN_BEDROCK, from the environment or from the
gitignored file --env-file names (D:\\RLM\\.env on the founder's machine). The file's AWS and
Bedrock variables are read into this process alone; the file is not changed and no value is
printed or written. IAM credentials (AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or AWS_PROFILE)
also work, and are what reading the quotas needs. The calls go to bedrock-runtime in --region,
us-east-1 by default, through the --profile inference profile, us by default or global.

Exit 0 when every id answered, 1 when one did not, 2 when the quota gate made no call at all.
"""

from __future__ import annotations

import argparse
import datetime
import os
import sys
from pathlib import Path

from rlm import models, quotas
from rlm.gateway import CapExceeded, Gateway
from rlm.routes import Caps, RouteConfig
from rlm.service import MeterBook, ServiceGateway, count_input_tokens, worst_case

# The client the check's calls are booked to.
CLIENT = "bedrock-check"

# The most the check may spend, in all, across every run of it on one meter.
DEFAULT_CAP = 1.0

# The meter the check books to when --meter names none.
DEFAULT_METER = Path("runs") / "bedrock-check" / "meter.jsonl"

# The one message each call carries, and its reply cap: room for a short thought and one word.
MESSAGES = [{"role": "user", "content": "Reply with the one word: ok"}]
MAX_TOKENS = 256

# The variables an env file may hand this process: the Bedrock key and AWS credentials only.
ENV_NAMES = (
    "BEDROCK_API_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m rlm.bedrock_check", description=__doc__.splitlines()[0])
    parser.add_argument("--region", default=models.DEFAULT_REGION, help="the AWS region of the calls, us-east-1 by default")
    parser.add_argument(
        "--profile", default=models.DEFAULT_PROFILE, choices=sorted(models.BEDROCK_PROFILES),
        help="the inference profile, us by default",
    )
    parser.add_argument("--meter", default=str(DEFAULT_METER), help="the meter file the calls are booked to")
    parser.add_argument("--cap", type=float, default=DEFAULT_CAP, help="the most the check may spend, at most $1")
    parser.add_argument("--env-file", default=None, help="a gitignored file holding BEDROCK_API_KEY, read and never changed")
    parser.add_argument(
        "--quotas-confirmed", action="store_true",
        help="the founder has seen the 5.5 quotas raised; needed where a Bedrock API key alone cannot read them",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.cap <= DEFAULT_CAP:
        parser.error(f"--cap is between 0 and {DEFAULT_CAP}")
    return args


def read_env_file(path: Path) -> list[str]:
    """Sets, in this process alone, each ENV_NAMES variable the file holds and the environment
    lacks. Returns the names set, never the values."""
    loaded = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        if name in ENV_NAMES and value and not os.environ.get(name):
            os.environ[name] = value
            loaded.append(name)
    return loaded


def main(argv: list[str] | None = None, gateway: Gateway | None = None, reader=None) -> int:
    """Runs the check; a test hands it a gateway on a fake Bedrock client and a quota reader."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.env_file:
        loaded = read_env_file(Path(args.env_file))
        print(f"read from {args.env_file}: {', '.join(loaded) if loaded else 'nothing new'}")
    gate = quotas.gate(list(models.BEDROCK_IDS), args.profile, args.region, args.quotas_confirmed, reader)
    for line in gate.lines:
        print(line)
    if not gate.ok:
        print("no model call was made")
        return 2
    meter = Path(args.meter)
    config = RouteConfig(
        funding={models.BEDROCK: "credits"},
        allow_self_paid=False,
        region=args.region,
        batch_notes=False,
        caps=Caps(global_cap=args.cap, default_client=args.cap),
        meter=meter,
        bedrock_profile=args.profile,
        bedrock_quotas_confirmed=args.quotas_confirmed,
    )
    inner = gateway if gateway is not None else Gateway(api_key="", region=args.region, profile=args.profile)
    run = "check-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    book = MeterBook(meter)
    service = ServiceGateway(
        inner, client=CLIENT, run=run, config=config, routes=[models.BEDROCK],
        replies=meter.parent / f"{run}-calls.jsonl", book=book,
    )
    tokens = count_input_tokens(MESSAGES)
    results: list[tuple[str, str, str, float]] = []
    for model in models.BEDROCK_IDS:
        sent = models.bedrock_model_id(model, args.profile)
        worst = worst_case(model, tokens, MAX_TOKENS, profile=args.profile)
        print(
            f"{model} ({sent} in {args.region}): {tokens} input tokens counted, up to ${worst:.6f}; "
            f"${book.spent(CLIENT):.6f} of the ${args.cap:.2f} cap spent"
        )
        try:
            completion = service.complete(model, MESSAGES, MAX_TOKENS, json=False)
        except CapExceeded as exc:
            print(f"{model} refused: {exc}")
            results.append((model, sent, "refused", 0.0))
            continue
        except Exception as exc:
            print(f"{model} fail: {type(exc).__name__}: {exc}")
            results.append((model, sent, "fail", 0.0))
            continue
        dollars = completion.cost or 0.0
        print(
            f"{model} ok: {completion.tokens_in} in, {completion.tokens_out} out, ${dollars:.6f} metered, "
            f"reply {completion.text.strip()[:40]!r}"
        )
        results.append((model, sent, "ok", dollars))
    print()
    print("| model | Bedrock id | result | metered price |")
    print("|---|---|---|---|")
    for model, sent, outcome, dollars in results:
        print(f"| {model} | {sent} | {outcome} | ${dollars:.6f} |")
    print(f"spent by the check on {meter}: ${book.spent(CLIENT):.6f} of ${args.cap:.2f}")
    return 0 if all(outcome == "ok" for _, _, outcome, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
