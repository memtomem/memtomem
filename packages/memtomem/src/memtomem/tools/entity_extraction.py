"""Entity extraction from unstructured text — regex + heuristic approach.

When an LLM provider is available, ``extract_entities_with_llm`` tries the
LLM first for higher-quality extraction (especially person names and
decisions), falls back to the regex heuristic, and reports whether it did.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from memtomem.errors import LLMError

if TYPE_CHECKING:
    from memtomem.llm.base import LLMProvider

logger = logging.getLogger(__name__)

# ASCII A–Z only — deliberately the same folding SQLite's ``NOCASE`` collation
# and ``lower()`` apply, which is where entity matching actually happens
# (``chunk_entities``). Python's ``str.lower()`` would fold ``É``→``é`` while
# SQLite would not, so a Python-side fold makes the entity-match boost's own
# fingerprint claim two indexes equivalent that in fact rank differently. One
# folding contract, defined here, used by every side that compares entity
# values. Non-ASCII entity values therefore match case-sensitively; lifting
# that needs a normalized stored column, not a wider fold on one side.
_ASCII_CASE_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def fold_entity_value(value: str) -> str:
    """Fold an entity value for comparison, matching SQLite ``NOCASE``."""
    return value.translate(_ASCII_CASE_FOLD)


_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_MONTHS_PATTERN = "|".join(_MONTHS)

_KNOWN_TECH = {
    "python",
    "javascript",
    "typescript",
    "rust",
    "golang",
    "java",
    "ruby",
    "swift",
    "kotlin",
    "react",
    "vue",
    "angular",
    "nextjs",
    "django",
    "flask",
    "fastapi",
    "express",
    "docker",
    "kubernetes",
    "k8s",
    "terraform",
    "aws",
    "gcp",
    "azure",
    "postgresql",
    "mysql",
    "sqlite",
    "mongodb",
    "redis",
    "elasticsearch",
    "graphql",
    "grpc",
    "rest",
    "kafka",
    "rabbitmq",
    "nginx",
    "linux",
    "git",
    "github",
    "gitlab",
    "jenkins",
    "circleci",
    "webpack",
    "vite",
    "tailwind",
    "prisma",
    "supabase",
    "vercel",
    "netlify",
    "heroku",
    "langchain",
    "langgraph",
    "openai",
    "anthropic",
    "ollama",
    "llm",
    "mcp",
    "rag",
    "embeddings",
    "pytorch",
    "tensorflow",
}

# ── Regex patterns ────────────────────────────────────────────────────

# Hangul (Jamo, compatibility Jamo, syllables), kana (incl. phonetic extensions
# and halfwidth katakana) and Han (Ext A, unified, compatibility).
_CJK_RANGES = (
    "\u1100-\u11ff\u3040-\u30ff\u3130-\u318f\u31f0-\u31ff"
    "\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f"
)
# A word character that ends an entity's word: Unicode ``\w`` minus Hangul, kana
# and Han. Those scripts attach particles and words to a Latin term or a date
# with no space ("@alice에게", "2026-11-10에", "OpenSearch를"), so plain ``\w`` /
# ``\b`` cut the entity wrong or lose it. Accented letters and non-ASCII digits
# stay word characters ("OpenSearché" is not "OpenSearch"). The patterns below and
# the query-side technology re-check in ``search/entity_boost.py`` all use this
# class, so they end a word at the same places.
_NON_CJK_WORD_CHAR = rf"[^\W{_CJK_RANGES}]"
_B = _NON_CJK_WORD_CHAR

_PERSON_CONTEXT_RE = re.compile(
    r"(?:(?:by|from|cc|to|with|author|assigned|reviewer)\s*[:\s]+)"
    r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})",
    re.MULTILINE,
)
_MENTION_RE = re.compile(rf"@([a-zA-Z]{_B}{{2,}})")

_ISO_DATE_RE = re.compile(rf"(?<!{_B})(\d{{4}}-\d{{2}}-\d{{2}})(?!{_B})")
_NATURAL_DATE_RE = re.compile(
    rf"(?<!{_B})((?:{_MONTHS_PATTERN})\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?)(?!{_B})",
    re.IGNORECASE,
)

_DECISION_RE = re.compile(
    r"^[\s*-]*(?:Decision|Decided|We\s+will|Agreed|Resolved|Conclusion)[:\s]+(.+)$",
    re.MULTILINE | re.IGNORECASE,
)

_ACTION_RE = re.compile(
    r"(?:^|\n)\s*(?:"
    r"(?:TODO|FIXME|HACK|XXX|ACTION)[:\s]+(.+)|"
    r"-\s*\[\s*\]\s+(.+)|"
    r"(?:Action\s+item)[:\s]+(.+)"
    r")",
    re.MULTILINE | re.IGNORECASE,
)

# Known technology names as whole words. Longest first is not needed: both
# boundaries are required, so "github" can only match as "github", never as
# "git" plus a remainder. A substring search here recorded ``rag`` for
# "storage" and ``rest`` for "restart" on every chunk that used those words.
_KNOWN_TECH_RE = re.compile(
    rf"(?<!{_B})({'|'.join(re.escape(t) for t in sorted(_KNOWN_TECH))})(?!{_B})",
    re.IGNORECASE,
)

_PASCAL_CASE_RE = re.compile(rf"(?<!{_B})([A-Z][a-z]+(?:[A-Z][a-z]+)+)(?!{_B})")

_QUOTED_TERM_RE = re.compile(r'"([^"]{3,50})"')


@dataclass(frozen=True)
class ExtractedEntity:
    entity_type: str
    entity_value: str
    confidence: float
    position: int


def extract_entities(
    text: str,
    entity_types: list[str] | None = None,
) -> list[ExtractedEntity]:
    """Extract structured entities from unstructured text."""
    if not text:
        return []

    types = (
        set(entity_types)
        if entity_types
        else {
            "person",
            "date",
            "decision",
            "action_item",
            "technology",
            "concept",
        }
    )

    results: list[ExtractedEntity] = []
    if "person" in types:
        results.extend(_extract_persons(text))
    if "date" in types:
        results.extend(_extract_dates(text))
    if "decision" in types:
        results.extend(_extract_decisions(text))
    if "action_item" in types:
        results.extend(_extract_action_items(text))
    if "technology" in types:
        results.extend(_extract_technologies(text))
    if "concept" in types:
        results.extend(_extract_concepts(text))

    # Deduplicate by (type, value), folding exactly as the storage comparison
    # does. ``str.lower()`` here would collapse two values SQLite keeps
    # distinct — dropping one of them from a query's key set costs a real
    # match, and on the index side it would drop a storable row.
    seen: set[tuple[str, str]] = set()
    unique: list[ExtractedEntity] = []
    for e in results:
        key = (e.entity_type, fold_entity_value(e.entity_value))
        if key not in seen:
            seen.add(key)
            unique.append(e)
    return unique


def _extract_persons(text: str) -> list[ExtractedEntity]:
    results: list[ExtractedEntity] = []
    for m in _PERSON_CONTEXT_RE.finditer(text):
        name = m.group(1).strip()
        if len(name) > 3:
            results.append(ExtractedEntity("person", name, 0.8, m.start(1)))
    for m in _MENTION_RE.finditer(text):
        results.append(ExtractedEntity("person", f"@{m.group(1)}", 0.7, m.start()))
    return results


def _extract_dates(text: str) -> list[ExtractedEntity]:
    results: list[ExtractedEntity] = []
    for m in _ISO_DATE_RE.finditer(text):
        results.append(ExtractedEntity("date", m.group(1), 0.95, m.start()))
    for m in _NATURAL_DATE_RE.finditer(text):
        results.append(ExtractedEntity("date", m.group(1).strip(), 0.8, m.start()))
    return results


def _extract_decisions(text: str) -> list[ExtractedEntity]:
    results: list[ExtractedEntity] = []
    for m in _DECISION_RE.finditer(text):
        value = m.group(1).strip()
        if len(value) > 5:
            results.append(ExtractedEntity("decision", value[:200], 0.85, m.start()))
    return results


def _extract_action_items(text: str) -> list[ExtractedEntity]:
    results: list[ExtractedEntity] = []
    for m in _ACTION_RE.finditer(text):
        value = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if len(value) > 3:
            results.append(ExtractedEntity("action_item", value[:200], 0.9, m.start()))
    return results


def _extract_technologies(text: str) -> list[ExtractedEntity]:
    results: list[ExtractedEntity] = []

    # Known tech terms, first whole-word mention of each, in the case written.
    seen: set[str] = set()
    for m in _KNOWN_TECH_RE.finditer(text):
        tech = m.group(1).lower()
        if tech in seen or tech not in _KNOWN_TECH:
            continue
        seen.add(tech)
        results.append(ExtractedEntity("technology", m.group(1), 0.9, m.start(1)))

    # PascalCase words (potential tech names)
    for m in _PASCAL_CASE_RE.finditer(text):
        word = m.group(1)
        if word.lower() not in _KNOWN_TECH and len(word) > 4:
            results.append(ExtractedEntity("technology", word, 0.5, m.start()))

    return results


def _extract_concepts(text: str) -> list[ExtractedEntity]:
    results: list[ExtractedEntity] = []
    # Quoted terms
    for m in _QUOTED_TERM_RE.finditer(text):
        term = m.group(1).strip()
        if len(term) > 3:
            results.append(ExtractedEntity("concept", term, 0.7, m.start()))
    return results


# ---------------------------------------------------------------------------
# LLM-based entity extraction (optional upgrade over regex)
# ---------------------------------------------------------------------------

_VALID_ENTITY_TYPES = frozenset(
    {"person", "date", "decision", "action_item", "technology", "concept"}
)

_ENTITY_SYSTEM_PROMPT = (
    "You are an entity extraction assistant. Extract structured entities "
    "from the given text. For each entity, output one line in the format:\n"
    "TYPE|VALUE|CONFIDENCE\n"
    "where TYPE is one of: person, date, decision, action_item, technology, "
    "concept. CONFIDENCE is a float 0.0-1.0. Output ONLY the entity lines, "
    "nothing else. If no entities are found, output NONE."
)


def _parse_entity_response(
    raw: str,
    entity_types: set[str] | None = None,
) -> list[ExtractedEntity]:
    """Parse TYPE|VALUE|CONFIDENCE lines from an LLM response."""
    from memtomem.llm.utils import strip_llm_response

    text = strip_llm_response(raw)
    if not text or text.strip().upper() == "NONE":
        return []

    results: list[ExtractedEntity] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.upper() == "NONE":
            continue
        parts = line.split("|")
        if len(parts) < 2:
            continue  # malformed line — skip
        etype = parts[0].strip().lower()
        if etype not in _VALID_ENTITY_TYPES:
            continue
        if entity_types and etype not in entity_types:
            continue
        value = parts[1].strip()
        if not value:
            continue
        try:
            confidence = float(parts[2].strip()) if len(parts) >= 3 else 0.7
            confidence = max(0.0, min(1.0, confidence))
        except (ValueError, IndexError):
            confidence = 0.7
        results.append(ExtractedEntity(etype, value[:200], confidence, 0))
    return results


async def extract_entities_llm(
    text: str,
    llm_provider: LLMProvider,
    entity_types: list[str] | None = None,
) -> list[ExtractedEntity]:
    """Extract entities using an LLM for higher-quality structured extraction.

    Args:
        text: Content to extract entities from (truncated to 3000 chars).
        llm_provider: An initialised LLMProvider instance.
        entity_types: Restrict to these entity types (default: all).

    Returns:
        List of :class:`ExtractedEntity` parsed from the LLM response. Empty
        when the model answers ``NONE``, the prompt's answer for "no entities".

    Raises:
        LLMError: The answer was empty, or it was neither exactly ``NONE`` nor
            held at least one valid ``TYPE|VALUE`` line. The prompt asks for ``NONE`` when
            there is nothing to extract, so either is the model failing to
            answer, and reading it as "no entities" would clear a chunk's rows
            under ``mem_entity_scan(overwrite=True)``. Usability is judged
            before the *entity_types* filter: a valid answer that the filter
            reduces to nothing is still an answer.
    """
    from memtomem.llm.utils import strip_llm_response

    type_hint = ""
    if entity_types:
        type_hint = f"\nOnly extract these types: {', '.join(entity_types)}\n"

    prompt = f"Extract entities from the following text.{type_hint}\n---\n{text[:3000]}\n---"

    raw = await llm_provider.generate(prompt, system=_ENTITY_SYSTEM_PROMPT, max_tokens=256)
    answer = strip_llm_response(raw)
    if not answer:
        raise LLMError("LLM returned an empty answer to the entity extraction prompt")
    # ``NONE`` counts only as the whole answer, the way ``_parse_entity_response``
    # reads it: a ``NONE`` line beside malformed ones is not the model saying
    # there is nothing here.
    entities = _parse_entity_response(raw)
    if answer.strip().upper() != "NONE" and not entities:
        raise LLMError(
            "LLM gave no usable answer to the entity extraction prompt "
            "(neither NONE nor a TYPE|VALUE line)"
        )
    if entity_types:
        types_set = set(entity_types)
        entities = [e for e in entities if e.entity_type in types_set]
    return entities


class EntityExtraction(NamedTuple):
    """What ``extract_entities_with_llm`` produced, and whether the LLM failed.

    ``llm_failed`` is true only when a provider was given and its call failed
    (``extract_entities_llm`` raised). ``entities`` is then the regex fallback's
    result, which is not a replacement for an LLM extraction: a caller that
    overwrites stored entities must not write it over them (#3383). With no
    provider, the regex extractor is the configured one and ``llm_failed`` is
    false.
    """

    entities: list[ExtractedEntity]
    llm_failed: bool


async def extract_entities_with_llm(
    text: str,
    entity_types: list[str] | None = None,
    llm_provider: LLMProvider | None = None,
) -> EntityExtraction:
    """Extract entities, preferring LLM when available.

    Falls back to the regex heuristic when *llm_provider* is ``None`` or
    when the LLM call fails, and says which happened (``EntityExtraction``).
    An empty or unusable LLM answer is a failure (``extract_entities_llm``
    raises on it); ``NONE`` is not.
    """
    if llm_provider is not None:
        try:
            return EntityExtraction(
                await extract_entities_llm(text, llm_provider, entity_types), False
            )
        except Exception:
            logger.warning("LLM entity extraction failed", exc_info=True)
            return EntityExtraction(extract_entities(text, entity_types), True)
    return EntityExtraction(extract_entities(text, entity_types), False)
