"""The Bedrock quota gate: no call to a 5.5 model until its quotas read above zero.

The account's 5.5 quotas were 0 on 2026-10-10 (issue #166), and every call fails until AWS
raises them. So before any Bedrock call, the service at the start of a run and rlm.bedrock_check
before its first call, the quotas are read from Service Quotas (service code `bedrock`): for each
model, the tokens per minute and the requests per minute of its inference profile. A `us.`
profile is a cross-region profile and reads the quotas named "Cross-region model inference ...";
a `global.` profile reads those named "Global cross-region model inference ...". Each must be
listed and above zero; a quota at zero, or one not listed, refuses, whatever anyone confirmed.

Reading Service Quotas needs IAM credentials signed with SigV4 (servicequotas:ListServiceQuotas).
A Bedrock API key cannot read them. Where no IAM credentials are found, or the read fails, the
gate passes only where the founder has confirmed the quotas himself: `--quotas-confirmed` on the
check, `bedrock_quotas_confirmed` in the service configuration. The quota names are matched the
way AWS names the quotas of earlier Claude models; a name AWS writes another way is not found,
and that refuses.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from rlm import models

# The name each 5.5 family carries in its Service Quotas quota names.
QUOTA_NAMES = {"claude-haiku-5-5": "Claude Haiku 5.5", "claude-sonnet-5-5": "Claude Sonnet 5.5"}

# The start of the quota names of each inference profile, lower case.
PROFILE_PREFIXES = {"us": "cross-region model inference", "global": "global cross-region model inference"}

# The two quotas each model needs above zero.
KINDS = ("tokens per minute", "requests per minute")


@dataclass
class Gate:
    """Whether Bedrock may be called, and the lines that say why."""

    ok: bool
    lines: list = field(default_factory=list)


def aws_session():
    """A boto3 session on the standard credential chain."""
    import boto3

    return boto3.Session()


def read_quotas(client) -> list[dict]:
    """Every quota of the bedrock service code, page by page."""
    found: list[dict] = []
    for page in client.get_paginator("list_service_quotas").paginate(ServiceCode="bedrock"):
        found.extend(page.get("Quotas") or [])
    return found


def default_reader(region: str) -> list[dict] | None:
    """The bedrock quotas through IAM credentials, or None where there are none to read with."""
    session = aws_session()
    if session.get_credentials() is None:
        return None
    return read_quotas(session.client("service-quotas", region_name=region))


def quota_values(rows: list[dict], model: str, profile: str) -> dict[str, float | None]:
    """Each kind of quota of a model on a profile: the highest value listed, None where none is."""
    name = QUOTA_NAMES[models.family_name(model)].lower()
    prefix = PROFILE_PREFIXES[profile]
    found: dict[str, float | None] = {kind: None for kind in KINDS}
    for row in rows:
        quota = str(row.get("QuotaName", "")).lower()
        if not quota.startswith(prefix) or name not in quota:
            continue
        for kind in KINDS:
            if kind in quota:
                value = float(row.get("Value") or 0.0)
                found[kind] = value if found[kind] is None else max(found[kind], value)
    return found


def gate(
    bedrock_models, profile: str, region: str, confirmed: bool, reader=None
) -> Gate:
    """Says whether the Bedrock models may be called. reader(region) gives the quota rows, None
    where they cannot be read, or raises; it is default_reader unless a test hands another."""
    reader = reader or default_reader
    wanted = sorted(set(bedrock_models))
    try:
        rows = reader(region)
        why = "no IAM credentials were found, and a Bedrock API key cannot read Service Quotas"
    except Exception as exc:
        rows = None
        why = f"Service Quotas could not be read: {type(exc).__name__}: {exc}"
    if rows is None:
        if confirmed:
            return Gate(True, [f"quotas: not read ({why}); the founder confirmed them, so the calls go ahead"])
        return Gate(False, [
            f"quotas: not read ({why}). No model call is made. Read them with IAM credentials, or, once AWS "
            "has raised them, pass --quotas-confirmed (bedrock_quotas_confirmed in the service configuration)"
        ])
    lines = []
    ok = True
    for model in wanted:
        values = quota_values(rows, model, profile)
        shown = ", ".join(
            f"{kind} {'not listed' if value is None else f'{value:g}'}" for kind, value in values.items()
        )
        passed = all(value is not None and value > 0 for value in values.values())
        verdict = "above zero" if passed else "zero or not listed, so no model call is made"
        lines.append(f"quotas: {QUOTA_NAMES[models.family_name(model)]} on {profile}.: {shown}; {verdict}")
        ok = ok and passed
    return Gate(ok, lines)
