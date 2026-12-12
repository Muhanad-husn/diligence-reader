"""The models a task may run on, by provider, and what a token of each costs.

A model id names its provider by its prefix. `claude-code/<model>` runs on headless Claude
Code. `bedrock/<model>` runs on Amazon Bedrock's bedrock-runtime through an inference profile.
`anthropic/<model>` runs on the Anthropic API when the id is one of ANTHROPIC_IDS. Every other
id is an OpenRouter id, which is checked against OpenRouter's own model list, so an
`anthropic/` id that ANTHROPIC_IDS does not carry is read as an OpenRouter id and refused there
when OpenRouter does not list it.

The two direct providers keep a small table each. An id outside the table is refused before any
call is made, so a misspelt id costs nothing. The same Claude has one id on each provider, and
route_model turns one into the other.

Prices are per million tokens, from Anthropic's pricing page read on 2026-10-10. Sonnet 5.5 is
$2 in and $10 out, a cache read $0.10, a twentieth of its input rate, and a five minute cache
write $2.50. Haiku 5.5 is $0.10 in and $0.50 out, a cache read $0.01 and a write $0.125, for a
prompt of up to 100,000 tokens counting its cache reads and writes; over that, every rate is five
times as much. The Message Batches API takes half off every rate and stacks with caching; it is
the Anthropic API's alone, since Bedrock has no batch for the 5.5 models (issue #166).

Bedrock (issue #166): region us-east-1, and the 5.5 models answer only through an inference
profile, `us.anthropic.claude-haiku-5-5` and `us.anthropic.claude-sonnet-5-5`, with `global.`
selectable. The same pricing page says a regional or multi-region endpoint carries a ten percent
premium over a global one for Claude 4.5 models and later, and Anthropic's Bedrock page names the
`us.` prefix a regional endpoint: a `us.` call is booked at Anthropic's rate times 1.10 and a
`global.` call at Anthropic's rate. The AWS bill is the authority.
"""

from __future__ import annotations

from dataclasses import dataclass

CLAUDE_CODE = "claude-code"
ANTHROPIC = "anthropic"
BEDROCK = "bedrock"
OPENROUTER = "openrouter"

# The two routes to Claude the service may take, as each model id's prefix names them.
ROUTES = (ANTHROPIC, BEDROCK)

# The region Bedrock calls go to when the configuration names none.
DEFAULT_REGION = "us-east-1"

# What the Message Batches API takes off every rate.
BATCH_DISCOUNT = 0.5

# The inference profiles a Bedrock call may go through, each with what it costs over Anthropic's
# rate: us. is a regional endpoint and carries the ten percent premium, global. carries none.
BEDROCK_PROFILES = {"us": 1.10, "global": 1.0}
DEFAULT_PROFILE = "us"


@dataclass(frozen=True)
class Rates:
    """Dollars per million tokens: input, output, cache read and a five minute cache write."""

    input: float
    output: float
    cache_read: float
    cache_write: float


@dataclass(frozen=True)
class Family:
    """What one Claude model is, whichever provider serves it.

    sampling says whether the model takes a temperature: the 5.5 models answer 400 to one.
    context is its window in tokens. cache_minimum is the shortest prompt it caches. effort is
    the effort it is asked to think at, the one its Claude Code twin runs at, or None where it
    takes none. long_rates are the rates of a prompt over long_threshold tokens, where the
    model has them.
    """

    rates: Rates
    context: int
    sampling: bool
    cache_minimum: int
    effort: str | None = None
    long_rates: Rates | None = None
    long_threshold: int | None = None


FAMILIES: dict[str, Family] = {
    "claude-haiku-5-5": Family(
        Rates(0.10, 0.50, 0.01, 0.125),
        1_000_000,
        False,
        512,
        effort="low",
        long_rates=Rates(0.50, 2.50, 0.05, 0.625),
        long_threshold=100_000,
    ),
    "claude-sonnet-5-5": Family(Rates(2.0, 10.0, 0.10, 2.50), 1_000_000, False, 512, effort="medium"),
}

# anthropic/<id> as the user types it: the family and the id the Anthropic API takes.
ANTHROPIC_IDS: dict[str, tuple[str, str]] = {
    "anthropic/claude-haiku-5-5": ("claude-haiku-5-5", "claude-haiku-5-5"),
    "anthropic/claude-sonnet-5-5": ("claude-sonnet-5-5", "claude-sonnet-5-5"),
}

# bedrock/<id> as the user types it: the family and the Bedrock model id, to which the inference
# profile's prefix is put in front.
BEDROCK_IDS: dict[str, tuple[str, str]] = {
    "bedrock/claude-haiku-5-5": ("claude-haiku-5-5", "anthropic.claude-haiku-5-5"),
    "bedrock/claude-sonnet-5-5": ("claude-sonnet-5-5", "anthropic.claude-sonnet-5-5"),
}

# The direct ids a person may be offered, one per model and route.
DIRECT_CHOICES = (
    "bedrock/claude-haiku-5-5",
    "bedrock/claude-sonnet-5-5",
    "anthropic/claude-haiku-5-5",
    "anthropic/claude-sonnet-5-5",
)


def provider_of(model: str) -> str:
    """The provider a model id names: claude-code, bedrock, anthropic or openrouter."""
    if model.startswith("claude-code/"):
        return CLAUDE_CODE
    if model.startswith("bedrock/"):
        return BEDROCK
    if model in ANTHROPIC_IDS:
        return ANTHROPIC
    return OPENROUTER


def is_direct(model: str) -> bool:
    """Says whether a model is served by the Anthropic API or Bedrock."""
    return provider_of(model) in ROUTES


def known_direct(model: str) -> bool:
    """Says whether a direct model id is in its provider's table."""
    return model in ANTHROPIC_IDS or model in BEDROCK_IDS


def family_name(model: str) -> str:
    """The family a direct model belongs to. Raises KeyError for an id outside both tables."""
    table = ANTHROPIC_IDS if model in ANTHROPIC_IDS else BEDROCK_IDS
    return table[model][0]


def family_of(model: str) -> Family:
    """The Family of a direct model. Raises KeyError for an id outside both tables."""
    return FAMILIES[family_name(model)]


def route_model(model: str, route: str) -> str:
    """The id of the same Claude on a route: bedrock/<family> or anthropic/<family>. Raises
    KeyError for an id outside both tables or a family the route does not carry."""
    target = f"{route}/{family_name(model)}"
    if not known_direct(target):
        raise KeyError(target)
    return target


def anthropic_model_id(model: str) -> str:
    """The id the Anthropic API takes for an anthropic/ id. Raises KeyError for an unknown one."""
    return ANTHROPIC_IDS[model][1]


def check_profile(profile: str) -> str:
    """The profile, or ValueError where it is not one of BEDROCK_PROFILES."""
    if profile not in BEDROCK_PROFILES:
        raise ValueError(f"a Bedrock inference profile is one of {', '.join(BEDROCK_PROFILES)}, not {profile!r}")
    return profile


def bedrock_model_id(model: str, profile: str = DEFAULT_PROFILE) -> str:
    """The inference profile id bedrock-runtime takes for a bedrock/ id. Raises KeyError for an
    unknown id and ValueError for an unknown profile."""
    return f"{check_profile(profile)}.{BEDROCK_IDS[model][1]}"


def route_factor(model: str, profile: str = DEFAULT_PROFILE) -> float:
    """What a model's rates are multiplied by: the profile's premium on Bedrock, one elsewhere."""
    return BEDROCK_PROFILES[check_profile(profile)] if provider_of(model) == BEDROCK else 1.0


def rates_for(model: str, prompt: int) -> Rates:
    """The rates of a direct model for a prompt of so many tokens, cache reads and writes counted."""
    family = family_of(model)
    if family.long_rates is not None and family.long_threshold is not None and prompt > family.long_threshold:
        return family.long_rates
    return family.rates


def cost(
    model: str,
    fresh: int,
    output: int,
    cache_read: int = 0,
    cache_write: int = 0,
    batch: bool = False,
    profile: str = DEFAULT_PROFILE,
) -> float:
    """The dollars one direct call cost, from the tokens its usage reports.

    fresh is the input tokens that were neither read from the cache nor written to it. The
    prompt's length, all three counted, picks the rates. The batch discount takes half off every
    rate and a Bedrock call carries its inference profile's premium.
    """
    rates = rates_for(model, fresh + cache_read + cache_write)
    dollars = (
        fresh * rates.input
        + output * rates.output
        + cache_read * rates.cache_read
        + cache_write * rates.cache_write
    ) / 1_000_000
    if batch:
        dollars *= 1 - BATCH_DISCOUNT
    return dollars * route_factor(model, profile)


def estimate(
    model: str,
    tokens_in: int,
    tokens_out: int,
    batch: bool = False,
    profile: str = DEFAULT_PROFILE,
) -> float:
    """The dollars an estimate of tokens costs on a direct model, every input token at the
    plain input rate: the cache is a saving the estimate does not count on.

    The tokens are a whole pass's, many calls together, so the rates are those of one call's
    prompt at or under the long prompt threshold, which the service holds every call to.
    """
    rates = family_of(model).rates
    dollars = (tokens_in * rates.input + tokens_out * rates.output) / 1_000_000
    if batch:
        dollars *= 1 - BATCH_DISCOUNT
    return dollars * route_factor(model, profile)
