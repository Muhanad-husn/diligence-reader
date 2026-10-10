"""Which route to Claude a service run takes: the Anthropic API or Claude in Amazon Bedrock.

Each run takes the route that is funded that day. A route is funded by credits, paid by the
founder himself, or off, and that is configuration, never code: the service reads it from the
JSON file RLM_SERVICE_CONFIG names. The rule, in order:

1. A credit-funded route first. Where both are, the cheaper of the two for this run, by the
   run's own estimate on each.
2. A self-paid route only where the configuration carries the founder's yes, allow_self_paid,
   which is off unless the file says true, and only after every credit route.
3. A route that is off is never taken. With nothing left, the run is refused before any call.

The routes allowed, in that order, are also the fallbacks: a call a route refuses goes to the
next one allowed, never to one the rule leaves out.

The same file holds the caps in dollars, per client and in all, which rlm.service enforces
before each call; the meter file every call is booked to; the Bedrock region and inference
profile (us or global); whether the founder has confirmed the Bedrock quotas where a Bedrock
API key alone cannot read them (rlm.quotas); and whether the notes go through the Message
Batches API when the run is on the Anthropic API.

    {
      "funding": {"bedrock": "credits", "anthropic": "self"},
      "allow_self_paid": false,
      "region": "us-east-1",
      "bedrock_profile": "us",
      "bedrock_quotas_confirmed": false,
      "batch_notes": true,
      "caps": {"global": 200.0, "default_client": 25.0, "clients": {"acme": 50.0}},
      "meter": "/app/runs/meter.jsonl"
    }
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from rlm import models

CREDITS = "credits"
SELF = "self"
OFF = "off"
FUNDING = (CREDITS, SELF, OFF)

# The environment variable that names the service's configuration file.
CONFIG_ENV = "RLM_SERVICE_CONFIG"


class RouteRefused(Exception):
    """No route may carry the run or the call; the message says why. Every later call would be
    refused the same way, so it stops the pass."""

    stops_every_call = True


@dataclass(frozen=True)
class Caps:
    """Dollar caps: in all, for a client the file does not name, and for each client it does."""

    global_cap: float
    default_client: float
    clients: dict = field(default_factory=dict)

    def of(self, client: str) -> float:
        """The cap of one client."""
        return float(self.clients.get(client, self.default_client))


@dataclass(frozen=True)
class RouteConfig:
    """The service's configuration as rlm.routes and rlm.service read it."""

    funding: dict
    allow_self_paid: bool
    region: str
    batch_notes: bool
    caps: Caps
    meter: Path
    bedrock_profile: str = models.DEFAULT_PROFILE
    bedrock_quotas_confirmed: bool = False


def _cap(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise RouteRefused(f"the cap {name} is a number of dollars of zero or more, not {value!r}")
    return float(value)


def parse_config(data: object, base: Path | None = None) -> RouteConfig:
    """The configuration a JSON object holds. Raises RouteRefused for anything it cannot use."""
    if not isinstance(data, dict):
        raise RouteRefused("the service configuration is one JSON object")
    funding = data.get("funding")
    if not isinstance(funding, dict) or not funding:
        raise RouteRefused("the service configuration names no route's funding")
    for route, status in funding.items():
        if route not in models.ROUTES:
            raise RouteRefused(f"{route} is not a route; the routes are {', '.join(models.ROUTES)}")
        if status not in FUNDING:
            raise RouteRefused(f"the funding of {route} is one of {', '.join(FUNDING)}, not {status!r}")
    allow = data.get("allow_self_paid", False)
    if not isinstance(allow, bool):
        raise RouteRefused("allow_self_paid is true or false")
    batch_notes = data.get("batch_notes", False)
    if not isinstance(batch_notes, bool):
        raise RouteRefused("batch_notes is true or false")
    region = data.get("region", models.DEFAULT_REGION)
    if not isinstance(region, str) or not region.strip():
        raise RouteRefused("region is the name of an AWS region")
    profile = data.get("bedrock_profile", models.DEFAULT_PROFILE)
    if profile not in models.BEDROCK_PROFILES:
        raise RouteRefused(f"bedrock_profile is one of {', '.join(models.BEDROCK_PROFILES)}, not {profile!r}")
    confirmed = data.get("bedrock_quotas_confirmed", False)
    if not isinstance(confirmed, bool):
        raise RouteRefused("bedrock_quotas_confirmed is true or false")
    caps = data.get("caps", {})
    if not isinstance(caps, dict):
        raise RouteRefused("caps is one JSON object")
    clients = caps.get("clients", {})
    if not isinstance(clients, dict):
        raise RouteRefused("caps.clients is one JSON object of client to dollars")
    found_caps = Caps(
        global_cap=_cap(caps.get("global", 0.0), "global"),
        default_client=_cap(caps.get("default_client", 0.0), "default_client"),
        clients={str(client): _cap(value, str(client)) for client, value in clients.items()},
    )
    meter = data.get("meter")
    if not isinstance(meter, str) or not meter.strip():
        raise RouteRefused("meter is the path of the meter file")
    meter_path = Path(meter)
    if not meter_path.is_absolute() and base is not None:
        meter_path = base / meter_path
    return RouteConfig(
        funding={route: funding[route] for route in funding},
        allow_self_paid=allow,
        region=region.strip(),
        batch_notes=batch_notes,
        caps=found_caps,
        meter=meter_path,
        bedrock_profile=profile,
        bedrock_quotas_confirmed=confirmed,
    )


def load_config(path: Path | None = None, env: dict | None = None) -> RouteConfig:
    """The configuration in path, else in the file RLM_SERVICE_CONFIG names. Raises RouteRefused
    where there is none or it cannot be read, so a service with no configuration runs nothing.
    A relative meter path is read from the configuration file's folder."""
    env = os.environ if env is None else env
    if path is None:
        named = env.get(CONFIG_ENV, "").strip()
        if not named:
            raise RouteRefused(f"{CONFIG_ENV} names no service configuration, so no route is funded")
        path = Path(named)
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RouteRefused(f"the service configuration {path} could not be read: {type(exc).__name__}") from exc
    return parse_config(data, path.parent)


def allowed(config: RouteConfig, estimates: dict) -> list[str]:
    """The routes a run may take, the one it takes first and its fallbacks after: every credit
    route by its estimate for the run, cheapest first, then every self-paid route the same way
    where the founder said yes. A tie keeps the order the configuration lists the routes in.
    Raises RouteRefused when none is left."""
    order = list(config.funding)

    def ranked(status: str) -> list[str]:
        found = [route for route in order if config.funding[route] == status]
        return sorted(found, key=lambda route: (estimates.get(route, float("inf")), order.index(route)))

    routes = ranked(CREDITS)
    if config.allow_self_paid:
        routes += ranked(SELF)
    if not routes:
        self_paid = [route for route in order if config.funding[route] == SELF]
        if self_paid:
            raise RouteRefused(
                f"no route is funded by credits, and {', '.join(self_paid)} is self-paid, which runs only "
                "with the founder's yes (allow_self_paid)"
            )
        raise RouteRefused("every route is off")
    return routes


def choose(config: RouteConfig, estimates: dict) -> str:
    """The route a run takes. Raises RouteRefused when none may carry it."""
    return allowed(config, estimates)[0]
