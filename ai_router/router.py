"""Decides which model answers a request, and fails over to the next one when a call fails.

From BQUBE-AI/llm-router-mcp, adapted for VIRA:
  - a request is a conversation (VIRA's messages: system / user / assistant), not a single prompt. The latest user
    message is what gets rated; the whole conversation counts towards each model's context window;
  - min_level / max_level let a caller keep the rating within bounds (VIRA's main chat carries tool instructions,
    so it never goes below "moderate");
  - json_mode asks for a JSON-only reply on every provider.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Mapping, Sequence

from .config import LEVELS, PROVIDERS, STRATEGIES, ConfigError, ModelSpec, Settings
from .heuristics import CHARS_PER_TOKEN, Analysis, analyse
from .providers.base import Completion, Provider, ProviderError, without_cache_points

logger = logging.getLogger(__name__)

ClassifierFn = Callable[[str], Awaitable[Any]]


class NoModelAvailable(RuntimeError):
    """No enabled model can take the request (missing credentials or SDKs, or the request is too long)."""


class AllAttemptsFailed(RuntimeError):
    def __init__(self, attempts: list[dict[str, str]]):
        self.attempts = attempts
        tried = "; ".join(f"{a['model']} ({a['provider']}): {a['error']}" for a in attempts)
        super().__init__(f"Every model tried failed. {tried}")


def to_turns(messages: Sequence[Mapping[str, Any]]) -> tuple[str | None, list[tuple[str, str]]]:
    """VIRA's messages -> (system text, turns). Turns alternate user/assistant and start with the user."""
    systems: list[str] = []
    turns: list[tuple[str, str]] = []
    for m in messages:
        role, text = m.get("role"), str(m.get("content") or "")
        if role == "system":
            if text.strip():
                systems.append(text)
            continue
        role = "assistant" if role in ("assistant", "model") else "user"
        if turns and turns[-1][0] == role:
            turns[-1] = (role, turns[-1][1] + "\n\n" + text)
        else:
            turns.append((role, text))
    if not turns:                                                  # only instructions: they are the request
        turns, systems = [("user", "\n\n".join(systems) or "Hello")], []
    if turns[0][0] == "assistant":
        turns.insert(0, ("user", "(The conversation continues.)"))
    return ("\n\n".join(systems) or None), turns


def latest_user_text(turns: Sequence[tuple[str, str]]) -> str:
    return next((text for role, text in reversed(turns) if role == "user"), turns[-1][1] if turns else "")


def _clamp(level: str, min_level: str | None, max_level: str | None) -> str:
    i = LEVELS.index(level)
    if min_level in LEVELS:
        i = max(i, LEVELS.index(min_level))
    if max_level in LEVELS:
        i = min(i, LEVELS.index(max_level))
    return LEVELS[i]


@dataclass(frozen=True)
class Decision:
    level: str
    category: str
    method: str  # "rules", "classifier" or "override"
    reason: str
    analysis: Analysis
    candidates: tuple[ModelSpec, ...]  # best first; failover walks down this list
    skipped: Mapping[str, str]  # model name -> why it could not be used
    label: Any = None

    @property
    def model(self) -> ModelSpec:
        return self.candidates[0]

    def as_dict(self, max_attempts: int | None = None) -> dict[str, Any]:
        backups = self.candidates[1:max_attempts] if max_attempts else self.candidates[1:]
        return {
            "model": self.model.name, "provider": self.model.provider, "model_id": self.model.model,
            "effort": self.model.effort, "level": self.level, "category": self.category, "decided_by": self.method,
            "why": self.reason, "failover_order": [f"{spec.name} ({spec.provider})" for spec in backups],
            "skipped": dict(self.skipped), "rules": self.analysis.as_dict(),
            "classifier": self.label.as_dict() if self.label is not None else None,
        }


@dataclass(frozen=True)
class Outcome:
    decision: Decision
    spec: ModelSpec  # the model that answered
    completion: Completion
    failed_attempts: tuple[dict[str, str], ...]


class Router:
    def __init__(self, settings: Settings, providers: Mapping[str, Provider], classifier: ClassifierFn | None = None):
        self.settings = settings
        self.providers = providers
        self._classifier = classifier

    @property
    def classifier(self) -> ClassifierFn | None:
        return self._classifier

    def _get_classifier(self) -> ClassifierFn:
        if self._classifier is None:
            from .classifier import Classifier
            self._classifier = Classifier(self.settings, self.providers)
        return self._classifier

    def usable(self, spec: ModelSpec) -> tuple[bool, str]:
        provider = self.providers.get(spec.provider)
        if provider is None:
            return False, f"no adapter for provider '{spec.provider}'"
        return provider.status()

    async def decide(self, prompt: str, *, prompt_tokens: int | None = None, model: str | None = None,
                     provider: str | None = None, strategy: str | None = None,
                     min_level: str | None = None, max_level: str | None = None,
                     allowed: set[str] | None = None, blocked: set[str] | None = None) -> Decision:
        analysis = analyse(prompt)
        if prompt_tokens is not None:                              # the whole conversation, for context windows
            analysis = replace(analysis, estimated_tokens=max(prompt_tokens, analysis.estimated_tokens))
        if provider:
            provider = provider.strip().lower()
            if provider not in PROVIDERS:
                raise ConfigError(f"Unknown provider '{provider}'. Choose one of: {', '.join(PROVIDERS)}.")
            if not self.settings.providers[provider].enabled:
                raise ConfigError(f"The {provider} provider is turned off in router.toml.")
        if model:
            spec = self.settings.find_model(model)
            ready, why = self.usable(spec)
            if not ready:
                raise NoModelAvailable(f"{spec.name} can't be used: {why}.")
            return Decision(analysis.level, analysis.category, "override", f"The caller chose {spec.name}.", analysis, (spec,), {})

        strategy = (strategy or self.settings.strategy).strip().lower()
        if strategy not in STRATEGIES:
            raise ConfigError(f"strategy must be one of {', '.join(STRATEGIES)}, not '{strategy}'.")
        level, category, method, reason, label = analysis.level, analysis.category, "rules", analysis.summary(), None
        unsure = analysis.confidence < self.settings.hybrid_min_confidence
        if strategy == "llm" or (strategy == "hybrid" and unsure):
            try:
                label = await self._get_classifier()(prompt)
            except Exception as exc:  # a classifier failure must never block the answer
                logger.warning("Classifier failed, so the rules decide: %s", exc)
                reason = f"{reason} The classifier failed ({exc}), so the rules decided."
                label = None
            else:
                level, category, method = label.level, label.category, "classifier"
                reason = f"{label.model or 'The classifier'} rated it {label.level} ({label.category}): {label.reason}"
        bounded = _clamp(level, min_level, max_level)
        if bounded != level:
            reason = f"{reason} VIRA kept it at {bounded} for this kind of request."
            level = bounded
        def usable(spec: ModelSpec) -> tuple[bool, str]:          # VIRA: providers this person may use (Roles and permissions)
            if allowed is not None and spec.provider not in allowed:
                return False, "not enabled for this person in Roles and permissions"
            if blocked and spec.name in blocked:                   # VIRA: the model is limited to other people (AI models)
                return False, "limited to other people in AI models"
            return self.usable(spec)
        ranked, skipped = self.settings.rank(level, category, prompt_tokens=analysis.estimated_tokens,
                                             provider=provider, usable=usable)
        if not ranked:
            where = f" from {provider}" if provider else ""
            details = "; ".join(f"{name}: {why}" for name, why in skipped.items()) or "every model is turned off"
            raise NoModelAvailable(f"No model{where} can take this request ({details}).")
        return Decision(level, category, method, reason, analysis, tuple(ranked), skipped, label)

    async def run(self, messages: Sequence[Mapping[str, Any]], *, model: str | None = None, provider: str | None = None,
                  max_tokens: int | None = None, json_mode: bool = False,
                  min_level: str | None = None, max_level: str | None = None, allowed: set[str] | None = None,
                  blocked: set[str] | None = None) -> Outcome:
        """Route the conversation and answer it, moving down the ranking when a model fails.

        A model the caller named is never swapped for another. A refusal is returned as it is: it is not an error,
        so it is never retried on another model or provider.
        """
        system, turns = to_turns(messages)
        total_chars = len(system or "") + sum(len(text) for _, text in turns)
        decision = await self.decide(latest_user_text(turns), prompt_tokens=-(-total_chars // CHARS_PER_TOKEN),
                                     model=model, provider=provider, min_level=min_level, max_level=max_level, allowed=allowed,
                                     blocked=blocked)
        limit = 1 if model or not self.settings.failover else self.settings.max_attempts
        failed: list[dict[str, str]] = []
        for spec in decision.candidates[:limit]:
            cap = min(max_tokens, spec.max_tokens) if max_tokens else spec.max_tokens
            handler = self.providers[spec.provider]
            sent = system if handler.caches_prompts else without_cache_points(system)   # other providers get the plain text
            try:
                completion = await handler.complete(spec, turns, system=sent, max_tokens=cap, json_mode=json_mode)
            except ProviderError as exc:
                logger.warning("%s (%s) failed: %s", spec.name, spec.provider, exc)
                failed.append({"model": spec.name, "provider": spec.provider, "error": str(exc)})
                continue
            return Outcome(decision, spec, completion, tuple(failed))
        raise AllAttemptsFailed(failed)
