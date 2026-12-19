"""Similar-ticket search: normalised unigram TF-IDF + cosine similarity.

Levels (thresholds from Settings):
  strong    score >= strong_match_min    -> very likely the same problem; reuse the fix
  possible  score >= possible_match_min  -> related; the agent must check the root cause
  none      otherwise                    -> no close match; closest tickets are still shown
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Literal

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from .schemas import KBTicket
from .textnorm import normalize, stem_to_word

Level = Literal["strong", "possible", "none"]
MAX_SHARED_TERMS = 6


@dataclass(frozen=True)
class ScoredTicket:
    ticket: KBTicket
    score: float
    shared_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class MatchResult:
    top: tuple[ScoredTicket, ...]

    @property
    def best(self) -> ScoredTicket | None:
        return self.top[0] if self.top else None

    @property
    def top_score(self) -> float:
        return self.top[0].score if self.top else 0.0


def ticket_text(subject: str, description: str) -> str:
    # Symptoms only: resolutions and tags are not indexed (new tickets describe symptoms).
    return f"{subject} {description}"


class TfidfIndex:
    """Immutable index over a snapshot of history tickets."""

    def __init__(self, tickets: list[KBTicket]) -> None:
        self.tickets: tuple[KBTicket, ...] = tuple(tickets)
        self._vec = TfidfVectorizer(
            ngram_range=(1, 1), sublinear_tf=True, lowercase=False,
            token_pattern=r"\S+",  # noqa: S106  (a regex, not a password)
        )
        docs = [normalize(ticket_text(t.subject, t.description)) for t in self.tickets]
        self._doc_terms = [set(d.split()) for d in docs]
        if any(docs):
            self._matrix = self._vec.fit_transform(docs)
            self._idf = dict(zip(self._vec.get_feature_names_out(), self._vec.idf_, strict=True))
        else:
            self._matrix, self._idf = None, {}

    def __len__(self) -> int:
        return len(self.tickets)

    def search(self, subject: str, description: str, k: int = 3) -> MatchResult:
        if self._matrix is None:
            return MatchResult(top=())
        text = ticket_text(subject, description)
        q_norm = normalize(text)
        q = self._vec.transform([q_norm])
        scores = np.asarray((self._matrix @ q.T).todense()).ravel()  # rows are L2-normalised
        order = sorted(range(len(scores)), key=lambda i: (-scores[i], self.tickets[i].ticket_id))
        readable = stem_to_word(text)
        q_terms = set(q_norm.split())
        top = []
        for i in order[:k]:
            if scores[i] <= 0:
                break
            shared = sorted(q_terms & self._doc_terms[i], key=lambda s: (-self._idf.get(s, 0), s))
            terms = tuple(readable.get(s, s) for s in shared[:MAX_SHARED_TERMS])
            top.append(ScoredTicket(self.tickets[i], round(float(scores[i]), 4), terms))
        return MatchResult(top=tuple(top))


class Matcher:
    """Thread-safe holder: readers take the current snapshot, rebuilds swap it atomically."""

    def __init__(self, tickets: list[KBTicket], strong_min: float, possible_min: float) -> None:
        self.strong_min = strong_min
        self.possible_min = possible_min
        self._lock = threading.Lock()
        self._index = TfidfIndex(tickets)

    @property
    def size(self) -> int:
        return len(self._index)

    def rebuild(self, tickets: list[KBTicket]) -> None:
        new_index = TfidfIndex(tickets)  # build outside the lock; swap is a single assignment
        with self._lock:
            self._index = new_index

    def match(self, subject: str, description: str, k: int = 3) -> MatchResult:
        return self._index.search(subject, description, k)

    def level(self, score: float) -> Level:
        if score >= self.strong_min:
            return "strong"
        if score >= self.possible_min:
            return "possible"
        return "none"
