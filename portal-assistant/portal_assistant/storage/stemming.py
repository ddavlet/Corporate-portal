"""Russian stemming for full-text search: another form of a word finds the same message."""
from __future__ import annotations

import re

import snowballstemmer

_WORD_RE = re.compile(r"\w+", re.UNICODE)
_stemmer = snowballstemmer.stemmer("russian")
# The stemmer keeps the vowel of the genitive plural: заявка gives "заявк", but заявок gives "заявок".
_FLEETING_VOWEL_RE = re.compile(r"(?<=[бвгджзйклмнпрстфхцчшщь])[ое]к$")


def _stems(text: str) -> list[str]:
    words = _WORD_RE.findall(text.lower().replace("ё", "е"))
    return [_FLEETING_VOWEL_RE.sub("к", stem) for stem in _stemmer.stemWords(words)]


def stem_text(text: str) -> str:
    return " ".join(_stems(text))


def fts_query(text: str) -> str:
    """FTS5 query: all words of `text`, each quoted so that user input is never query syntax."""
    return " ".join(f'"{stem}"' for stem in _stems(text))


def excerpt(text: str, query: str, limit: int) -> str:
    """At most `limit` characters of `text` around the first word of `query` in it."""
    if len(text) <= limit:
        return text
    wanted = set(_stems(query))
    found = (match.start() for match in _WORD_RE.finditer(text) if wanted.intersection(_stems(match[0])))
    position = next(found, 0) if wanted else 0
    size = limit - 2
    start = max(0, min(position - limit // 3, len(text) - size))
    end = start + size
    return f"{'…' if start else ''}{text[start:end]}{'…' if end < len(text) else ''}"
