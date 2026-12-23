"""Russian stemming for full-text search: another form of a word finds the same message."""
from __future__ import annotations

import re

import snowballstemmer

_WORD_RE = re.compile(r"\w+", re.UNICODE)
_stemmer = snowballstemmer.stemmer("russian")


def _stems(text: str) -> list[str]:
    words = _WORD_RE.findall(text.lower().replace("ё", "е"))
    return _stemmer.stemWords(words)


def stem_text(text: str) -> str:
    return " ".join(_stems(text))


def fts_query(text: str) -> str:
    """FTS5 query: all words of `text`, each quoted so that user input is never query syntax."""
    return " ".join(f'"{stem}"' for stem in _stems(text))
