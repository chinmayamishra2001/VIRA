"""Router settings: providers, the model catalogue and how prompts are rated, read from router.toml."""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping

LEVELS = ("simple", "moderate", "complex", "expert")
CATEGORIES = ("chat", "factual", "writing", "coding", "analysis", "maths", "planning", "other")
STRATEGIES = ("heuristic", "llm", "hybrid")
PREFERENCES = ("cost", "order")
PROVIDERS = ("anthropic", "openai", "gemini", "bedrock")
ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_CONFIG = Path(__file__).with_name("router.toml")


class ConfigError(ValueError):
    """router.toml, an environment variable or a tool argument has a value the router cannot use."""


@dataclass(frozen=True)
class Prices:
    """USD per million tokens. The long rates apply when the prompt has more than long_above tokens."""

    input: float
    output: float
    long_above: int | None = None
    long_input: float | None = None
    long_output: float | None = None

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        long = self.long_above is not None and input_tokens > self.long_above
        input_price = self.long_input if long and self.long_input is not None else self.input
        output_price = self.long_output if long and self.long_output is not None else self.output
        return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


@dataclass(frozen=True, eq=False)
class ModelSpec:
    name: str  # the alias used in tools and router.toml, e.g. "gpt-luna"
    provider: str
    model: str  # the provider's model ID
    levels: tuple[str, ...]
    max_tokens: int  # default and ceiling for the answer's length
    context_window: int
    effort: str | None = None
    good_at: tuple[str, ...] = ()
    prices: Prices | None = None
    server_fallback: bool = False  # Anthropic only: re-run a declined request on Anthropic's recommended model
    extra: Mapping[str, Any] = field(default_factory=dict)  # provider-specific request fields
    enabled: bool = True
    description: str = ""

    def cost(self, input_tokens: int, output_tokens: int) -> float | None:
        return None if self.prices is None else self.prices.cost(input_tokens, output_tokens)

    @property
    def blended_price(self) -> float:
        """Input plus output price per million tokens; unknown prices sort last."""
        return math.inf if self.prices is None else self.prices.input + self.prices.output

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider,
            "model": self.model,
            "enabled": self.enabled,
            "levels": list(self.levels),
            "good_at": list(self.good_at),
            "effort": self.effort,
            "max_tokens": self.max_tokens,
            "context_window": self.context_window,
            "price_per_million_tokens": (
                {"input": self.prices.input, "output": self.prices.output} if self.prices else "unknown"
            ),
            "use_for": self.description,
        }


@dataclass(frozen=True)
class ProviderSettings:
    name: str
    enabled: bool = True
    options: Mapping[str, Any] = field(default_factory=dict)  # region, profile, base_url, api_version...


# Returns (usable, reason) for a model; reason explains why it is not.
Usability = Callable[[ModelSpec], tuple[bool, str]]


@dataclass(frozen=True)
class Settings:
    strategy: str
    prefer: str
    failover: bool
    max_attempts: int
    hybrid_min_confidence: float
    classifier_max_chars: int
    classifier_models: tuple[str, ...]
    providers: Mapping[str, ProviderSettings]
    models: tuple[ModelSpec, ...]

    def model_by_name(self, name: str) -> ModelSpec | None:
        return next((spec for spec in self.models if spec.name == name), None)

    def is_on(self, spec: ModelSpec) -> bool:
        provider = self.providers.get(spec.provider)
        return spec.enabled and provider is not None and provider.enabled

    def find_model(self, name_or_id: str) -> ModelSpec:
        """An enabled model, by its name or its provider model ID (the first entry using that ID)."""
        key = name_or_id.strip().lower()
        for spec in self.models:
            if key in (spec.name.lower(), spec.model.lower()):
                if not self.is_on(spec):
                    raise ConfigError(f"'{spec.name}' is turned off in router.toml.")
                return spec
        names = ", ".join(spec.name for spec in self.models if self.is_on(spec))
        raise ConfigError(f"Unknown model '{name_or_id}'. Choose one of: {names}.")

    def rank(
        self,
        level: str,
        category: str = "other",
        *,
        prompt_tokens: int = 0,
        provider: str | None = None,
        usable: Usability = lambda spec: (True, ""),
    ) -> tuple[list[ModelSpec], dict[str, str]]:
        """Every usable model, best first, and why the others were skipped.

        Models for the prompt's level come first, then those for the levels above (nearest first), then
        those below, so a failover never drops to a weaker model while a stronger one is available. Within
        a level, models good at the prompt's category come first, then the cheapest (prefer = "cost") or
        the earliest in router.toml (prefer = "order").
        """
        index = LEVELS.index(level)
        order = [*range(index, len(LEVELS)), *range(index - 1, -1, -1)]
        position = {spec.name: i for i, spec in enumerate(self.models)}
        ranked: list[ModelSpec] = []
        skipped: dict[str, str] = {}
        seen: set[str] = set()
        for i in order:
            group = []
            for spec in self.models:
                if spec.name in seen or LEVELS[i] not in spec.levels or not self.is_on(spec):
                    continue
                if provider and spec.provider != provider:
                    continue
                seen.add(spec.name)
                ok, why = usable(spec)
                if not ok:
                    skipped[spec.name] = why
                elif prompt_tokens + 1000 > spec.context_window:
                    skipped[spec.name] = f"the prompt (~{prompt_tokens:,} tokens) is too long for its context window"
                else:
                    group.append(spec)
            if self.prefer == "cost":
                group.sort(key=lambda spec: (category not in spec.good_at, spec.blended_price, position[spec.name]))
            else:
                group.sort(key=lambda spec: (category not in spec.good_at, position[spec.name]))
            ranked.extend(group)
        return ranked, skipped


def load_settings(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> Settings:
    """Read router.toml (or LLM_ROUTER_CONFIG) and apply LLM_ROUTER_STRATEGY / LLM_ROUTER_PREFER if set."""
    env = os.environ if env is None else env
    path = Path(path or env.get("LLM_ROUTER_CONFIG") or DEFAULT_CONFIG)
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        raise ConfigError(f"Router config not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None

    router = data.get("router", {})
    strategy = _choice(env.get("LLM_ROUTER_STRATEGY") or router.get("strategy", "hybrid"), STRATEGIES, "strategy")
    prefer = _choice(env.get("LLM_ROUTER_PREFER") or router.get("prefer", "cost"), PREFERENCES, "prefer")

    confidence = float(router.get("hybrid_min_confidence", 0.6))
    if not 0 <= confidence <= 1:
        raise ConfigError("hybrid_min_confidence must be between 0 and 1.")
    max_chars = int(router.get("classifier_max_chars", 12000))
    if max_chars < 1000:
        raise ConfigError("classifier_max_chars must be at least 1000.")
    max_attempts = int(router.get("max_attempts", 3))
    if max_attempts < 1:
        raise ConfigError("max_attempts must be at least 1.")

    providers = {}
    for name, raw in data.get("providers", {}).items():
        if name not in PROVIDERS:
            raise ConfigError(f"Unknown provider '{name}' in {path}. Providers: {', '.join(PROVIDERS)}.")
        raw = dict(raw)
        providers[name] = ProviderSettings(name, bool(raw.pop("enabled", True)), raw)
    for name in PROVIDERS:
        providers.setdefault(name, ProviderSettings(name))

    models = tuple(_read_model(raw, path) for raw in data.get("models", []))
    if not models:
        raise ConfigError(f"{path} defines no [[models]].")
    names = [spec.name for spec in models]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ConfigError(f"Model names must be unique in {path}: {', '.join(duplicates)}.")

    classifier_models = tuple(str(name) for name in router.get("classifier_models", []))
    unknown = [name for name in classifier_models if name not in names]
    if unknown:
        raise ConfigError(f"classifier_models names unknown models: {', '.join(unknown)}.")

    settings = Settings(
        strategy=strategy,
        prefer=prefer,
        failover=bool(router.get("failover", True)),
        max_attempts=max_attempts,
        hybrid_min_confidence=confidence,
        classifier_max_chars=max_chars,
        classifier_models=classifier_models,
        providers=providers,
        models=models,
    )
    if not any(settings.is_on(spec) for spec in models):
        raise ConfigError(f"Every model in {path} is turned off.")
    return settings


def _choice(value: Any, allowed: tuple[str, ...], name: str) -> str:
    value = str(value).strip().lower()
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {', '.join(allowed)}, not '{value}'.")
    return value


def _read_model(raw: Mapping[str, Any], path: Path) -> ModelSpec:
    try:
        name = str(raw["name"])
        prices = raw.get("prices")
        spec = ModelSpec(
            name=name,
            provider=str(raw["provider"]),
            model=str(raw["model"]),
            levels=tuple(str(level) for level in raw["levels"]),
            max_tokens=int(raw["max_tokens"]),
            context_window=int(raw["context_window"]),
            effort=str(raw["effort"]) if raw.get("effort") else None,
            good_at=tuple(str(category) for category in raw.get("good_at", [])),
            prices=Prices(**prices) if prices else None,
            server_fallback=bool(raw.get("server_fallback", False)),
            extra=dict(raw.get("extra", {})),
            enabled=bool(raw.get("enabled", True)),
            description=str(raw.get("description", "")),
        )
    except KeyError as exc:
        raise ConfigError(f"A model in {path} is missing '{exc.args[0]}'.") from None
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"A model in {path} has an invalid value: {exc}") from None

    def fail(message: str) -> None:
        raise ConfigError(f"Model '{name}': {message}")

    if spec.provider not in PROVIDERS:
        fail(f"provider must be one of {', '.join(PROVIDERS)}.")
    if not spec.levels or any(level not in LEVELS for level in spec.levels):
        fail(f"levels must be chosen from {', '.join(LEVELS)}.")
    if any(category not in CATEGORIES for category in spec.good_at):
        fail(f"good_at must be chosen from {', '.join(CATEGORIES)}.")
    if spec.max_tokens < 1 or spec.context_window < 1000:
        fail("max_tokens must be at least 1 and context_window at least 1000.")
    if spec.provider == "anthropic" and spec.effort and spec.effort not in ANTHROPIC_EFFORTS:
        fail(f"effort must be one of {', '.join(ANTHROPIC_EFFORTS)}.")
    if spec.provider == "bedrock" and spec.effort:
        fail("Bedrock has no common effort setting; put model-specific fields in extra instead.")
    if spec.server_fallback and spec.provider != "anthropic":
        fail("server_fallback applies only to anthropic models.")
    if spec.prices and (spec.prices.input < 0 or spec.prices.output < 0):
        fail("prices cannot be negative.")
    return spec


def load_env_file(path: Path, env: MutableMapping[str, str] | None = None) -> None:
    """Copy KEY=VALUE lines from a .env file into the environment.

    Variables that are already set win, and empty values are skipped so a blank ANTHROPIC_API_KEY= line
    cannot hide credentials the SDKs would otherwise find.
    """
    env = os.environ if env is None else env
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key and value and key not in env:
            env[key] = value
