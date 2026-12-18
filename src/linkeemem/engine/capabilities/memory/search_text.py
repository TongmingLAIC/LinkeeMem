# Derived from DataMind (Apache-2.0); modified by LinkeeMem.
"""Text keys for memory search: index terms, query terms and the exact-match key.

Chinese has no spaces, so whitespace splitting turns a whole sentence into one
token and almost nothing matches. Terms here are lower-cased latin/digit words
plus, for CJK runs, every single character and every pair of adjacent
characters. Queries use the pairs (or the single character when the run is one
character long), which keeps short queries working without letting a single
common character match everything. This is the same idea as the CJK bigram
analyzers in Elasticsearch and Lucene, and needs no dictionary.
"""
from __future__ import annotations

import hashlib
import re

_WORD = re.compile(r"[0-9a-z]+")
# CJK Unified Ideographs, Extension A and compatibility ideographs.
_CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
_TRAILING_PUNCTUATION = "。．.！!？?；;，,、 "


def normalize_content(text: str) -> str:
    """Case-folded text with whitespace collapsed and trailing punctuation removed."""
    return " ".join(text.split()).casefold().rstrip(_TRAILING_PUNCTUATION)


def content_key(text: str) -> str:
    """Stable key for exact-duplicate lookup; empty when the text has no content."""
    normalized = normalize_content(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


def index_terms(text: str, vocabulary: tuple | list = ()) -> str:
    """Space-separated terms stored with a memory and indexed by FTS5."""
    from linkeemem.terms import matches

    matched = matches(text, vocabulary)
    lowered = " ".join([text, *(row["term"] for row in matched)]).casefold()
    terms = _WORD.findall(lowered)
    for run in _CJK.findall(lowered):
        terms.extend(run)
        terms.extend(run[i:i + 2] for i in range(len(run) - 1))
    terms.extend(row["term"].casefold() for row in matched)
    return " ".join(terms)


def query_terms(text: str, vocabulary: tuple | list = ()) -> list[str]:
    """Distinct terms to search for, in first-seen order."""
    from linkeemem.terms import matches

    matched = matches(text, vocabulary)
    lowered = " ".join([text, *(row["term"] for row in matched)]).casefold()
    terms = _WORD.findall(lowered)
    for run in _CJK.findall(lowered):
        if len(run) == 1:
            terms.append(run)
        else:
            terms.extend(run[i:i + 2] for i in range(len(run) - 1))
    terms.extend(row["term"].casefold() for row in matched)
    return list(dict.fromkeys(terms))


def fts_match(terms: list[str]) -> str:
    """An FTS5 MATCH expression that finds rows containing any of the terms."""
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
