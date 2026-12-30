"""Rule-based prompt rating: free, instant and deterministic.

Each prompt starts at a base score. Signals found in it move the score up (signs of hard reasoning, code,
length, many requirements) or down (greetings, look-ups, rewording). The score maps to a level. The
confidence combines how far the score sits from the nearest level boundary with how much evidence there was;
in hybrid mode a low confidence hands the prompt to the classifier model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import LEVELS

BASE_SCORE = 0.30
BOUNDARIES = (0.25, 0.50, 0.75)  # simple | moderate | complex | expert
_FLAGS = re.IGNORECASE | re.MULTILINE


def _rules(*rules: tuple[str, str, float]) -> tuple[tuple[str, re.Pattern[str], float], ...]:
    return tuple((name, re.compile(pattern, _FLAGS), weight) for name, pattern, weight in rules)


KEYWORD_RULES = _rules(
    # Signs of deep reasoning
    ("proof or derivation", r"\b(prove|proof|theorem|lemma|derive|derivation)\b", 0.30),
    ("system design", r"\b(system design|architect\w*|design(ing)? (a|an|the|our|my)\b[^.?!\n]{0,60}"
                      r"\b(system|service|platform|database|schema|api|gateway|cache|queue|pipeline|limiter))\b", 0.25),
    ("concurrency or distributed systems",
     r"\b(race conditions?|deadlocks?|concurren\w+|thread[- ]safe\w*|distributed|consensus|replication)\b", 0.25),
    ("security analysis", r"\b(threat model\w*|vulnerabilit\w+|security (review|audit)|exploit\w*|cve-\d+)\b", 0.20),
    ("trade-offs", r"\b(trade[- ]?offs?|pros and cons|compare and contrast)\b", 0.15),
    ("algorithms or optimisation", r"\b(algorithm\w*|time complexity|big[- ]o|dynamic programming|optimi[sz]\w+)\b", 0.15),
    ("maths", r"\b(integral|derivative|eigen\w*|matri(x|ces)|probabilit\w+|statistic\w*|equations?)\b|[∑∫∂√≠≤≥]", 0.15),
    ("in-depth analysis", r"\b(in[- ]depth|comprehensive|thorough(ly)?|rigorous(ly)?|step[- ]by[- ]step|root cause)\b", 0.15),
    ("migration or refactoring", r"\b(migrat\w+|refactor\w*|re-?architect\w*|scalab\w+)\b", 0.15),
    ("planning", r"\b(strateg(y|ies)|roadmap|multi[- ]step|plan out)\b", 0.10),
    # Everyday work
    ("coding", r"\b(function|class|method|bug|exception|stack ?trace|compil\w+|regex|sql|endpoint|unit tests?|script"
               r"|python|javascript|typescript|java)\b", 0.10),
    ("debugging", r"\b(debug\w*|traceback|error message|doesn'?t work|not working|crash\w*)\b", 0.08),
    ("analysis", r"\b(analy[sz]\w+|evaluat\w+|explain why|assess\w*|critique|review)\b", 0.10),
    ("long-form writing", r"\b(write|draft|compose)\b[^.?!]*\b(essay|article|report|proposal|documentation|blog|story|chapter)\b", 0.08),
    ("summarising", r"\bsummar\w+", 0.05),
    # Signs of a quick answer
    ("small talk", r"^\s*(hi|hello|hey|thanks|thank you|good (morning|afternoon|evening))\b", -0.15),
    ("look-up question", r"^\s*(what|who|when|where) (is|are|was|were)\b", -0.10),
    ("definition", r"\b(define|definition of|meaning of|synonyms?|antonyms?|spell(ing)?)\b", -0.10),
    ("translation", r"\btranslat\w+", -0.10),
    ("rewording", r"\b(rephrase|reword|paraphrase|proofread|fix (the |my )?(typo|grammar|spelling)s?)\b", -0.15),
    ("short-answer format", r"\b(yes or no|true or false|in one (word|sentence)|one-word)\b", -0.10),
)

# Which category each signal points to. The category with the most weight behind it wins.
CATEGORY_OF_SIGNAL = {
    "proof or derivation": "maths",
    "maths": "maths",
    "system design": "planning",
    "planning": "planning",
    "migration or refactoring": "planning",
    "concurrency or distributed systems": "coding",
    "algorithms or optimisation": "coding",
    "coding": "coding",
    "debugging": "coding",
    "contains code": "coding",
    "large amount of code": "coding",
    "security analysis": "analysis",
    "trade-offs": "analysis",
    "in-depth analysis": "analysis",
    "analysis": "analysis",
    "summarising": "analysis",
    "long-form writing": "writing",
    "translation": "writing",
    "rewording": "writing",
    "small talk": "chat",
    "look-up question": "factual",
    "definition": "factual",
}
CHARS_PER_TOKEN = 3  # deliberately low, so context-window checks err on the safe side

CODE_FENCE = re.compile(r"```.*?(```|\Z)", re.DOTALL)
CODE_LINE = re.compile(
    r"^\s*(def |class |import |from \S+ import |function |const |let |var |public |private |return "
    r"|#include|select .+ from|insert into|for \(|if \(|while \(|[{}]\s*$)",
    _FLAGS,
)
LIST_ITEM = re.compile(r"^\s*(\d+[.)]|[-*•])\s+\S", re.MULTILINE)
CONSTRAINT = re.compile(
    r"\b(must|must not|should not|never|edge cases?|production|robust|backwards?[- ]compatib\w+|without breaking)\b",
    _FLAGS,
)


@dataclass(frozen=True)
class Analysis:
    level: str
    score: float  # 0 (trivial) to 1 (hardest)
    confidence: float  # 0 to 1: how sure the rules are about the level
    signals: tuple[str, ...]
    category: str = "other"
    estimated_tokens: int = 0

    def summary(self) -> str:
        found = ", ".join(self.signals) if self.signals else "no strong signals"
        return (f"Rules scored {self.score:.2f} -> {self.level}, {self.category} "
                f"(confidence {self.confidence:.2f}): {found}.")

    def as_dict(self) -> dict:
        return {
            "level": self.level,
            "category": self.category,
            "score": self.score,
            "confidence": self.confidence,
            "estimated_tokens": self.estimated_tokens,
            "signals": list(self.signals),
        }


def analyse(prompt: str) -> Analysis:
    text = prompt.strip()
    score = BASE_SCORE
    signals: list[str] = []
    category_weight: dict[str, float] = {}

    def add(name: str, weight: float) -> None:
        nonlocal score
        score += weight
        signals.append(f"{name} {weight:+.2f}")
        category = CATEGORY_OF_SIGNAL.get(name)
        if category:
            category_weight[category] = category_weight.get(category, 0.0) + abs(weight)

    # Length counts prose only: a short question with a pasted code block is not a long request.
    words = len(CODE_FENCE.sub(" ", text).split())
    if words < 12:
        add("very short", -0.10)
    elif words > 1500:
        add("document-sized prompt", 0.22)
    elif words > 300:
        add("very long prompt", 0.15)
    elif words > 60:
        add("long prompt", 0.08)

    code_lines = sum(1 for line in text.splitlines() if CODE_LINE.match(line))
    if "```" in text or code_lines >= 3:
        add("contains code", 0.10)
        if code_lines > 80:
            add("large amount of code", 0.10)

    items = len(LIST_ITEM.findall(text))
    if items >= 6:
        add("many listed requirements", 0.15)
    elif items >= 3:
        add("several listed requirements", 0.08)

    if text.count("?") >= 3:
        add("several questions", 0.08)
    if len(CONSTRAINT.findall(text)) >= 2:
        add("strict constraints", 0.08)

    for name, pattern, weight in KEYWORD_RULES:
        if pattern.search(text):
            add(name, weight)

    score = min(1.0, max(0.0, score))
    level = LEVELS[sum(score >= boundary for boundary in BOUNDARIES)]
    margin = min(1.0, min(abs(score - boundary) for boundary in BOUNDARIES) / 0.125)
    evidence = min(1.0, len(signals) / 3)
    confidence = round(0.6 * margin + 0.4 * evidence, 2)
    # Ties go to the category whose signal was found first.
    category = max(category_weight, key=category_weight.get) if category_weight else "other"
    tokens = -(-len(prompt) // CHARS_PER_TOKEN)
    return Analysis(level, round(score, 3), confidence, tuple(signals), category, tokens)
