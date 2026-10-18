"""The model settings: one model per task, saved on this machine, checked before any call.

A run has three model tasks. Notes is one call per document. The group step is the tree's
calls, in which a model keeps the findings a committee must see group by group, and the writer
assembles the report. Settings hold one model id for each and how the report is built (write):
levels, the levels pipeline of rlm.levels on notes from rlm.risknotes; tree, both or
both-tree-first, the tree's ways; or empty, the map and the dossier. The group step runs only
where write names the tree.

Where the values come from, first to last: what the command line gives, the run's own settings
file, the file saved on this machine, the defaults. The defaults are LEVELS_DEFAULTS: the
levels pipeline with Haiku 5.5 on the Anthropic API for the notes and the writer, whether or not
Claude Code is on the machine, since the pipeline's model stages do not run on Claude Code by
default. OPEN_DEFAULTS and CLAUDE_CODE_DEFAULTS are the open models and the Claude Code models
of the earlier pipeline, still selectable.

A claude-code/ id runs on headless Claude Code, an anthropic/ or bedrock/ id of rlm.models on
the Anthropic API or Bedrock, and every other id is an OpenRouter id. validate refuses an id
before any call is made: a claude-code id Claude Code does not serve here, a direct id its
table does not hold, an OpenRouter id that the model list does not carry. The list is read by
the caller, since reading it is a request and a refusal must cost none.

The private service runs where RLM_SERVICE is 1, which the image sets. There, Claude Code is
never a choice, whether or not the claude command is on the machine: it runs on the founder's
subscription and is for building and testing only. Every task runs on Claude through a route,
and the defaults are SERVICE_DEFAULTS, the client preset; the route a run takes is rlm.routes'
choice, and on_route puts each task on it.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable

from rlm import models
from rlm.gateway import CLAUDE_CODE_MODELS, CLAUDE_CODE_PREFIX, OFF_GATEWAY, PRICES

TASKS = ("notes", "group", "writer")

# What each task is called to a person.
TASK_NAMES = {"notes": "notes", "group": "group step", "writer": "writer"}

# The ways the report is built that run the tree, and so the group step.
TREE_MODES = ("tree", "both", "both-tree-first")

# The levels pipeline: risk notes, then the report written in levels (rlm.levels).
LEVELS = "levels"

# Every way of writing a setting may name; an empty one is the map and the dossier.
WRITE_MODES = (LEVELS, *TREE_MODES)

# The model the levels pipeline runs its notes and its writer on.
LEVELS_MODEL = "anthropic/claude-haiku-5-5"

# The OpenRouter models a person is offered: the five of archive/PLAN-2026-10-16.md and Sonnet 5.5. Any other id
# OpenRouter lists may be typed in. The page offers the Anthropic API's ids before them.
OPEN_CHOICES = (
    "z-ai/glm-5.3-flash",
    "z-ai/glm-5.3",
    "deepseek/deepseek-v4-flash-0731",
    "deepseek/deepseek-v4-pro",
    "openai/gpt-5.6-luna",
    "anthropic/claude-sonnet-5.5",
)


class SettingsError(ValueError):
    """Settings that cannot be run; the message says which one and why."""


class UnknownModel(SettingsError):
    """A model id no provider of this tool serves; the message names it."""


@dataclass(frozen=True)
class Settings:
    """One model per task and how the run is built."""

    notes: str
    group: str
    writer: str
    write: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    def task(self, name: str) -> str:
        return getattr(self, name)


# The open models of today, the defaults of the open source repository. The stage modules name
# the same three as their own DEFAULT_MODEL, and a test holds the two together.
OPEN_DEFAULTS = Settings(notes="z-ai/glm-5.3-flash", group="z-ai/glm-5.3-flash", writer="z-ai/glm-5.3")

# Every task on Claude through Claude Code: Haiku 5.5 for the notes, Sonnet 5.5 for the two tasks
# that read the findings.
CLAUDE_CODE_DEFAULTS = Settings(
    notes="claude-code/claude-haiku-5-5",
    group="claude-code/claude-sonnet-5-5",
    writer="claude-code/claude-sonnet-5-5",
    write="both-tree-first",
)


# The defaults: the levels pipeline, Haiku 5.5 on the Anthropic API for the notes and the writer.
# The group step does not run in it; Sonnet 5.5 stands there for a person who turns to the tree.
LEVELS_DEFAULTS = Settings(
    notes=LEVELS_MODEL,
    group="anthropic/claude-sonnet-5-5",
    writer=LEVELS_MODEL,
    write=LEVELS,
)


# The client preset of the private service: the levels pipeline with Haiku 5.5 for the notes and
# the writer, on Bedrock until rlm.routes puts the run on its route.
SERVICE_DEFAULTS = Settings(
    notes="bedrock/claude-haiku-5-5",
    group="bedrock/claude-sonnet-5-5",
    writer="bedrock/claude-haiku-5-5",
    write=LEVELS,
)


def service_mode(env: dict | None = None) -> bool:
    """Says whether this process is the private service: RLM_SERVICE is 1, true or on."""
    env = os.environ if env is None else env
    return env.get("RLM_SERVICE", "").strip().lower() in ("1", "true", "on")


def on_route(settings: "Settings", route: str) -> "Settings":
    """The settings with the model of every task the run makes calls for on route; a task it
    makes none for, as the group step outside the tree, is left as it is. Raises KeyError for a
    used task that is not a direct model."""
    return replace(settings, **{task: models.route_model(settings.task(task), route) for task in used_tasks(settings)})


def claude_code_found(
    which: Callable[[str], str | None] | None = None, env: dict | None = None
) -> bool:
    """Says whether the claude command is on this machine and may be used. RLM_CLAUDE_CODE=off
    says it is not, and the service never uses it."""
    env = os.environ if env is None else env
    if service_mode(env) or env.get("RLM_CLAUDE_CODE", "").strip().lower() == "off":
        return False
    return (which or shutil.which)("claude") is not None


def default_settings(claude_code: bool | None = None) -> Settings:
    """The defaults: the client preset in the service, else LEVELS_DEFAULTS. claude_code, whether
    Claude Code is on the machine, does not change them."""
    if service_mode():
        return SERVICE_DEFAULTS
    return LEVELS_DEFAULTS


def settings_path(env: dict | None = None) -> Path:
    """The file the settings are saved in: RLM_SETTINGS, else ~/.diligence-reader/settings.json."""
    env = os.environ if env is None else env
    if env.get("RLM_SETTINGS"):
        return Path(env["RLM_SETTINGS"])
    return Path.home() / ".diligence-reader" / "settings.json"


def from_dict(data: dict, base: Settings) -> Settings:
    """The settings a dict names over a base: a field the dict leaves out keeps the base's."""
    fields = {}
    for name in ("notes", "group", "writer", "write"):
        if name in data:
            value = data[name]
            if value is not None and not isinstance(value, str):
                raise SettingsError(f"{name} must be text")
            fields[name] = value or None if name == "write" else value
    for name in ("notes", "group", "writer"):
        if name in fields and not (fields[name] or "").strip():
            raise SettingsError(f"{name} is empty")
        if name in fields:
            fields[name] = fields[name].strip()
    return replace(base, **fields)


def load_settings(path: Path | None = None) -> Settings | None:
    """The saved settings over the defaults, or None where nothing usable is saved."""
    path = Path(path) if path is not None else settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return from_dict(data, default_settings())
    except (OSError, ValueError):
        return None


def save_settings(settings: Settings, path: Path | None = None) -> Path:
    """Saves the settings to the local file and returns its path."""
    path = Path(path) if path is not None else settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def current(path: Path | None = None) -> Settings:
    """The saved settings, else the defaults."""
    return load_settings(path) or default_settings()


def used_tasks(settings: Settings) -> tuple[str, ...]:
    """The tasks a run makes calls for: the group step only where the report is built on the tree."""
    return tuple(task for task in TASKS if task != "group" or settings.write in TREE_MODES)


def on_claude_code(model: str) -> bool:
    """Says whether an id names a model of headless Claude Code, not one of OpenRouter."""
    return model.startswith(CLAUDE_CODE_PREFIX)


def on_open_router(model: str) -> bool:
    """Says whether an id is an OpenRouter id: neither Claude Code's nor a direct one."""
    return not on_claude_code(model) and not models.is_direct(model)


def needs_key(settings: Settings) -> bool:
    """Says whether a used task runs on OpenRouter, and so the run needs an OpenRouter key."""
    return any(on_open_router(settings.task(task)) for task in used_tasks(settings))


def needs_listing(settings: Settings) -> bool:
    """Says whether checking the settings needs OpenRouter's model list: an OpenRouter id the
    five models of PRICES do not already vouch for."""
    return any(
        on_open_router(settings.task(task)) and settings.task(task) not in PRICES
        for task in used_tasks(settings)
    )


def refusal(model: str, task: str) -> str:
    """Why an id was refused, naming it."""
    name = TASK_NAMES[task]
    if on_claude_code(model):
        return f"{model} (the {name}) is not a Claude Code model here; the choices are {', '.join(sorted(CLAUDE_CODE_MODELS))}"
    if models.is_direct(model):
        return f"{model} (the {name}) is not a model of its route here; the choices are {', '.join(models.DIRECT_CHOICES)}"
    if service_mode():
        return f"{model} (the {name}) is not served by the service, which runs Claude on the Anthropic API or Bedrock only"
    return f"{model} (the {name}) is not a model OpenRouter lists"


def validate(
    settings: Settings,
    listing: dict | None = None,
    require_claude_code: bool = False,
) -> None:
    """Raises SettingsError, an UnknownModel where an id is the fault, unless every setting can run.

    listing is OpenRouter's model list as ids to rates, read by the caller; without it an
    OpenRouter id is known only if PRICES holds it. require_claude_code refuses a claude-code
    id when the claude command is not on this machine. In the service a claude-code id is
    refused whatever the machine holds, and so is an OpenRouter id.
    """
    if settings.write is not None and settings.write not in WRITE_MODES:
        raise SettingsError(f"write is one of {', '.join(WRITE_MODES)} or empty, not {settings.write}")
    service = service_mode()
    for task in used_tasks(settings):
        model = settings.task(task)
        if service and on_claude_code(model):
            raise SettingsError(
                f"{model} (the {TASK_NAMES[task]}) runs on Claude Code, which the service never runs; "
                f"the choices are {', '.join(models.DIRECT_CHOICES)}"
            )
        if models.is_direct(model):
            known = models.known_direct(model)
        elif service:
            known = False
        elif on_claude_code(model):
            known = model in CLAUDE_CODE_MODELS
            if known and require_claude_code and not claude_code_found():
                raise SettingsError(f"{model} (the {TASK_NAMES[task]}) needs Claude Code, which is not on this machine")
        else:
            known = model in PRICES and model not in OFF_GATEWAY
            known = known or (listing is not None and model in listing)
        if not known:
            raise UnknownModel(refusal(model, task))


def models_line(settings: Settings) -> str:
    """The one line a report opens with: the model of each task."""
    group = settings.group if "group" in used_tasks(settings) else "not run"
    return f"Models: notes {settings.notes}, group step {group}, writer {settings.writer}."
