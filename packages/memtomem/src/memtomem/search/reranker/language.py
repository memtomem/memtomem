"""Which queries an English-only reranker is given."""

from __future__ import annotations

import unicodedata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from memtomem.config import RerankConfig

# Models whose publishers describe them as English. ``Xenova/ms-marco-MiniLM-L-6-v2``
# is the one measured here: on the bilingual v2 holdout it cut Korean nDCG@10 from
# 0.52 to 0.35, because it scores text it cannot read close to at random.
# fastembed looks its ids up case-insensitively, so those are listed in lower case.
_ENGLISH_ONLY: dict[str, frozenset[str]] = {
    "fastembed": frozenset(
        {
            "xenova/ms-marco-minilm-l-6-v2",
            "xenova/ms-marco-minilm-l-12-v2",
            "jinaai/jina-reranker-v1-tiny-en",
            "jinaai/jina-reranker-v1-turbo-en",
        }
    ),
    "local": frozenset(
        {"cross-encoder/ms-marco-MiniLM-L-6-v2", "cross-encoder/ms-marco-MiniLM-L-12-v2"}
    ),
    "cohere": frozenset({"rerank-english-v3.0"}),
}


def is_english_only(config: RerankConfig) -> bool:
    """Whether ``config`` names a reranker known to read English only."""
    provider = config.provider.lower()
    model = config.model.lower() if provider == "fastembed" else config.model
    return model in _ENGLISH_ONLY.get(provider, frozenset())


def _has_foreign_text(text: str) -> bool:
    """Whether ``text`` holds a word in a script other than Latin.

    A lone Greek letter is notation in an English query (``λ``, ``50 µs``), so
    Greek counts from two letters in a row. Any other script counts at once: one
    Hangul or Han character can be a word. Modifier letters (category ``Lm``) say
    nothing on their own: the apostrophe of ``donʼt`` can be one.
    """
    greek_run = 0
    for char in unicodedata.normalize("NFKC", text):
        is_letter = char.isalpha() and unicodedata.category(char) != "Lm"
        script = unicodedata.name(char, "").partition(" ")[0] if is_letter else ""
        greek_run = greek_run + 1 if script == "GREEK" else 0
        if greek_run >= 2 or script not in ("", "LATIN", "GREEK"):
            return True
    return False


def reranker_reads_query(config: RerankConfig, query: str) -> bool:
    """Whether the configured reranker can score ``query``.

    A model that is not known to be English-only is trusted with every query.
    """
    return not (is_english_only(config) and _has_foreign_text(query))
