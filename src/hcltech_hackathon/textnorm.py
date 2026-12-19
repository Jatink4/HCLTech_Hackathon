"""Text normalisation shared by the ticket history and new tickets.

Pipeline: lowercase -> phrase synonyms -> tokenise -> drop stopwords -> Snowball stem.
Word order is discarded downstream (unigram TF-IDF), so jumbled sentences match exactly.
"""

from __future__ import annotations

import re
from functools import lru_cache

import snowballstemmer
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS

# Phrase -> canonical phrase. Applied symmetrically to history and new tickets.
SYNONYMS: dict[str, str] = {
    "sign in": "login",
    "signin": "login",
    "log in": "login",
    "logging in": "login",
    "mfa": "2fa",
    "otp": "2fa",
    "billed": "charged",
    "double charged": "charged twice",
    "two charges": "charged twice",
    "two identical charges": "charged twice",
    "blank": "empty",
    "white space": "empty",
    "nothing": "empty",
    "spinner": "loading",
    "download": "export",
    "sluggish": "slow",
    "read-only": "viewer",
    "read only": "viewer",
}

STOPWORDS: frozenset[str] = frozenset(ENGLISH_STOP_WORDS) | {
    "customer", "customers", "our", "please", "hi", "hello", "thanks", "help", "issue", "problem",
    # contractions after apostrophes are removed ("can't" -> "cant")
    "cant", "its", "hasnt", "havent", "isnt", "arent", "doesnt", "dont", "didnt", "wont",
    "wasnt", "werent", "couldnt", "shouldnt", "wouldnt", "im", "ive", "youre", "theyre", "thats",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_APOSTROPHE_RE = re.compile(r"['\u2019]")
# Longest phrase first so "double charged" wins over "charged".
_SYN_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(SYNONYMS, key=len, reverse=True)) + r")\b"
)
_stemmer = snowballstemmer.stemmer("english")


@lru_cache(maxsize=8192)
def _stem(word: str) -> str:
    return _stemmer.stemWord(word)


def apply_synonyms(text: str) -> str:
    return _SYN_RE.sub(lambda m: SYNONYMS[m.group(1)], text)


def _words(text: str) -> list[str]:
    lowered = _APOSTROPHE_RE.sub("", text.lower())  # "customer's" -> "customers", "can't" -> "cant"
    return [w for w in _TOKEN_RE.findall(apply_synonyms(lowered))
            if len(w) > 1 and w not in STOPWORDS]


def normalize(text: str) -> str:
    """Return a space-separated string of stemmed, informative tokens."""
    return " ".join(_stem(w) for w in _words(text))


def stem_to_word(text: str) -> dict[str, str]:
    """Map each stem to the first readable word that produced it ("charg" -> "charged")."""
    out: dict[str, str] = {}
    for w in _words(text):
        out.setdefault(_stem(w), w)
    return out
