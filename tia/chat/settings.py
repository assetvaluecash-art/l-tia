"""The numbers that decide resolution and ranking, in one place so they can be tuned on the golden set (development/tests/golden/chat.yaml)."""
from __future__ import annotations

from dataclasses import dataclass, replace

# evidence statuses in the order of tia/graphquery.py's _RANK; a status this table does not know is scored like `unknown`
EVIDENCE = {"source_confirmed": 1.0, "contract_confirmed": 0.9, "corroborated": 0.8, "runtime_observed": 0.7,
            "inferred": 0.4, "unknown": 0.4, "stale": 0.2}


@dataclass(frozen=True)
class Settings:
    # ranking: score = w_match*match + w_evidence*evidence + w_closeness*closeness + w_intent*intent_fit
    w_match: float = 0.40
    w_evidence: float = 0.25
    w_closeness: float = 0.20
    w_intent: float = 0.15
    impact_off_fit: float = 0.0     # intent_fit of a row that is not an entry point, when the question asks what a change breaks
    # resolution
    margin: float = 0.05            # a candidate this close to the best one is an alternative, not a loser
    min_score: float = 0.50         # below this a name match is not answered
    min_f1: float = 0.34            # identifier-word matches weaker than this are not candidates at all
    precision_share: float = 0.7    # how much a word of the name that the question did not say costs (0: nothing, 1: in full)
    max_resolved: int = 3           # at most this many equally good components are answered; more means the user must choose
    max_alternatives: int = 5       # candidates listed but not answered
    # answers
    top_n: int = 5
    row_limit: int = 200            # rows asked of TIA per component (TIA's own default)
    flow_lines: int = 40            # lines of a flow shown per answer
    # the organisation's own words (configuration chat.vocabulary): ((word of the question, word of the code), ...)
    vocabulary: tuple = ()

    def __post_init__(self):
        total = self.w_match + self.w_evidence + self.w_closeness + self.w_intent
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"the four ranking weights must add up to 1 (they add up to {total:g})")
        if not 1 <= self.top_n <= 100:
            raise ValueError("top_n must be between 1 and 100")
        if isinstance(self.vocabulary, dict):
            object.__setattr__(self, "vocabulary", tuple(sorted(self.vocabulary.items())))

    def with_(self, **changes) -> "Settings":
        return replace(self, **{k: v for k, v in changes.items() if v is not None})
