"""FTS5 pre-tokenizer with pluggable backends.

Supports two tokenizer backends:
- ``unicode61`` (default): FTS5's built-in tokenizer. Zero dependencies.
- ``kiwipiepy``: Korean morphological analyzer. Requires ``pip install kiwipiepy``.

Nothing here selects a backend. Each caller names one: a storage backend
carries its tokenizer as an instance attribute (``SqliteBackend.fts_tokenizer``,
from ``search.tokenizer``) and passes it on every call, so two component stacks
in one process tokenize their own databases their own way (#3018). The module
keeps only what is genuinely process-wide: the loaded ``Kiwi`` analyser, and
whether ``kiwipiepy`` failed to import here.
"""

from __future__ import annotations

import logging
import re
from importlib.metadata import PackageNotFoundError, version as distribution_version

from memtomem.models import CODE_CHUNK_TYPES

_log = logging.getLogger(__name__)

# FTS5 barewords are intentionally narrow. Quote any query token containing
# punctuation so paths, URLs, YAML, code spans, and future FTS5 operators stay
# literal instead of being parsed as query syntax.
_FTS5_SPECIAL_RE = re.compile(r"[^\w]", re.UNICODE)

# FTS5 reads these barewords as operators, and only in uppercase (``and``,
# ``Or``, ``NEAR*`` are plain terms). A bare ``NOT*`` is an operator followed
# by a stray ``*`` and fails the whole MATCH (#2576), so they are quoted.
_FTS5_KEYWORDS = frozenset({"AND", "OR", "NOT"})

# Han and kana, which Chinese and Japanese write without spaces. ``unicode61``
# reads a whole run of them as one word. Only characters it counts as letters
# are listed: the middle dot and the combining voice marks split words there.
_HAN_KANA = (
    "\u3005-\u3007\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff"
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U000323af"
)
_HAN_KANA_RUN_RE = re.compile(f"[{_HAN_KANA}]+")
# How many terms the Han and kana of one query add. Each costs a scan of its
# matches: with no limit, a pasted 10,000-character page took over a minute on
# 4,000 paragraphs. No question comes near this; what is past it matches as typed.
_MAX_HAN_KANA_TERMS = 256
_HANGUL_RE = re.compile("[\u1100-\u11ff\u3131-\u318e\uac00-\ud7a3]")

# Words that mark an English query as a question or a sentence about someone.
# Prepositions and articles alone do not: ``retry with backoff`` is keywords.
_QUESTION_MARKERS = frozenset(
    "what which who whom whose when where why how do does did is are was were can could should "
    "would have has had i me my we us our you your".split()
)
# From the first word character to the last, in one pass each way.
_WITHOUT_EDGES_RE = re.compile(r"\w(?:.*\w)?")

TOKENIZERS = ("unicode61", "kiwipiepy")

# The stored ``chunk_type`` values whose rows carry the subtoken tail.
_NAME_PART_CHUNK_TYPES = frozenset(chunk_type.value for chunk_type in CODE_CHUNK_TYPES)

# 2-PUA sentinel separating the primary tokenized FTS body from extracted
# camelCase/PascalCase/ACRONYMCase subtokens. ``unicode61`` indexes U+E000 and
# U+E001 as distinct Private Use Area token characters, placing non-matching
# separator tokens between the primary body and every subtoken so adjacent
# subtokens are never adjacent FTS5 phrase positions (preventing false phrase
# matches such as ``"bar.Chunker"`` or ``"Verifier HTML"``).
_SUBTOKEN_SENTINEL = "\n\ue000\ue001 "
_SUBTOKEN_SEP = " \ue000 "

_CAMEL_WORD_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*(?![A-Za-z0-9])")
_CAMEL_PART_RE = re.compile(
    r"[A-Z]{2,}[0-9]*s(?=[A-Z][a-z]|$)"
    r"|[A-Z][0-9]+[a-z]+(?=[A-Z]|$)"
    r"|[A-Z]+(?=[A-Z][a-z])"
    r"|[A-Z]?[a-z]+(?:[0-9]+[a-z]+)*[0-9]*"
    r"|[A-Z]+[0-9]*"
    r"|[0-9]+"
)
_MID_DIGIT_LOWER_RE = re.compile(r"[0-9][a-z]{2,}|[A-Za-z][0-9][a-z][0-9]")
_NUMERONYM_RE = re.compile(r"(?i)(?:i18n|l10n|a11y|o11y|k8s)")


def extract_camel_subtokens(text: str) -> list[str]:
    """Extract lowercased subtokens from camelCase, PascalCase, and ACRONYMCase words.

    Pure-regex and dependency-free so startup FTS migrations can derive the exact
    same subtoken tail without importing or invoking ``kiwipiepy``. Every mixed-case
    alphabetic identifier of 3..96 characters and 2..14 parts (including ``Http`` /
    ``Html`` / ``Xml`` names, coordinate names like ``xAxisYAxis`` or ``getXAndY``,
    short-part names like ``getUserById``, and long test class names) is indexed
    without vowel or single-letter heuristics. ``snake_case`` words are skipped
    because ``unicode61`` and ``kiwipiepy`` split underscores natively; plural
    acronyms (``LLMs``, ``URLs``, ``APIs``, ``PRs``) and numeronyms (``I18n``,
    ``K8s``) stay single units; and digit-bearing tokens with 3+ numeric parts or
    encoded digit-letter runs (hex literals, JWTs, base64 blobs) are skipped. For
    3+ part compounds (e.g. ``HTMLHeaderParser``), up to four trailing multi-part
    suffixes (``headerparser``) are also emitted so camelCase suffix queries match
    via FTS5 prefix terms without altering query tokenization.
    """
    if not text:
        return []
    seen: dict[str, None] = {}
    for m in _CAMEL_WORD_RE.finditer(text):
        word = m.group(0)
        if len(word) < 3 or len(word) > 96 or word.islower() or word.isupper():
            continue
        parts = _CAMEL_PART_RE.findall(word)
        if len(parts) < 2 or len(parts) > 14:
            continue
        if not word.isalpha():
            digit_parts = sum(1 for p in parts if any(c.isdigit() for c in p))
            if digit_parts >= 3:
                continue
            if _MID_DIGIT_LOWER_RE.search(_NUMERONYM_RE.sub("", word)):
                continue
        lower_parts = [p.lower() for p in parts]
        for lp in lower_parts:
            if len(lp) >= 2 and not lp.isdigit():
                seen[lp] = None
        if len(lower_parts) >= 3:
            start_idx = max(1, len(lower_parts) - 5)
            for idx in range(start_idx, len(lower_parts) - 1):
                suffix = "".join(lower_parts[idx:])
                if len(suffix) >= 2 and not suffix.isdigit():
                    seen[suffix] = None
    return list(seen)


# The loaded analyser, shared by every backend that tokenizes with kiwipiepy:
# it is expensive to build and holds no per-database state.
_kiwi_instance = None
# Its version, read from the module it came from. The package on disk can be
# upgraded under a running process, which goes on with what it loaded.
_kiwi_version: str | None = None

# Set once ``kiwipiepy`` fails to import. Import availability belongs to the
# process (one ``sys.path``), and it is sticky like the fallback it reports
# (#2647): installing the extra later does not undo rows already written.
_kiwi_unavailable = False


def validate_tokenizer(name: str) -> str:
    """Return *name* if it names a tokenizer backend, else raise ``ValueError``."""
    if name not in TOKENIZERS:
        raise ValueError(f"Unknown tokenizer: {name!r}. Use 'unicode61' or 'kiwipiepy'.")
    return name


def effective_tokenizer(name: str) -> str:
    """The backend a call naming *name* actually tokenizes with in this process.

    ``kiwipiepy`` reads as ``unicode61`` once its import has failed here. Before
    the first kiwipiepy call nothing has tried the import, so it still reads as
    ``kiwipiepy`` — the "pending" state ``mem_status`` reports separately.
    """
    if name == "kiwipiepy" and _kiwi_unavailable:
        return "unicode61"
    return name


def _get_kiwi():
    """Lazy-load the shared Kiwi instance; ``None`` if kiwipiepy cannot be imported."""
    global _kiwi_instance, _kiwi_unavailable, _kiwi_version
    if _kiwi_unavailable:
        return None
    if _kiwi_instance is None:
        try:
            import kiwipiepy
            from kiwipiepy import Kiwi

            kiwi = Kiwi()
            # Before the instance: another thread that sees one also reads its version.
            _kiwi_version = getattr(kiwipiepy, "__version__", None)
            _kiwi_instance = kiwi
            _log.info("kiwipiepy tokenizer loaded successfully")
        except ImportError:
            _log.warning(
                "kiwipiepy not installed — falling back to unicode61. Install the "
                "korean extra where memtomem runs (memtomem[korean]) and restart; "
                "mem_status shows how to rebuild the rows written meanwhile"
            )
            _kiwi_unavailable = True
            return None
    return _kiwi_instance


def usable_tokenizer(name: str) -> str:
    """The backend a call naming *name* tokenizes with here, settled by loading it.

    :func:`effective_tokenizer` reports what is known so far and never imports.
    This one tries the Kiwi import first, so its answer holds before any text
    was tokenized, and also for a package that is installed but fails to import.
    """
    if name == "kiwipiepy" and _get_kiwi() is None:
        return "unicode61"
    return name


def tokenizer_identity(name: str) -> str:
    """*name* as the keyword index records it: ``kiwipiepy`` with its minor version (#4602).

    Another minor version of kiwipiepy brings another model and splits some
    words differently; a patch version did not where it was measured. Without a
    readable version it is the bare name, which stands for "version unknown". Before the
    analyser is loaded the version is that of the installed package. Never
    imports kiwipiepy; pass :func:`usable_tokenizer`'s answer for rows written.
    """
    if name != "kiwipiepy":
        return name
    if _kiwi_instance is not None:
        version = _kiwi_version
    else:
        try:
            version = distribution_version("kiwipiepy")
        except PackageNotFoundError:
            version = None
    minor = re.match(r"\d+\.\d+", version) if isinstance(version, str) else None
    return f"{name} {minor[0]}" if minor else name


def _kiwi_tokenize(text: str) -> list[str]:
    """Tokenize text using kiwipiepy morphological analysis (whitespace split without it)."""
    kiwi = _get_kiwi()
    if kiwi is None:
        return text.split()

    tokens = []
    for token in kiwi.tokenize(text):
        form = token.form.strip()
        if not form:
            continue
        # Skip punctuation-only tokens
        if all(c in ".,!?;:()[]{}\"'…·-—_/\\@#$%^&*~`<>|" for c in form):
            continue
        tokens.append(form)
    return tokens


def tokenize_for_fts(
    text: str,
    *,
    for_query: bool = False,
    use_or: bool = False,
    tokenizer: str = "unicode61",
    split_han_kana: bool = True,
    camel_subtokens: bool = False,
) -> str:
    """Tokenize *text* for FTS5 insertion or query.

    - ``unicode61`` backend: returns text with its Han and kana runs written
      as character pairs (insertion, see ``_index_han_kana``) or with prefix
      wildcards (query). Text without Han or kana is returned unchanged.
    - ``kiwipiepy`` backend: morphological analysis for both insertion
      and query. Produces space-separated token sequence.

    When *use_or* is True, query terms are joined with ``OR`` instead of
    the default AND (implicit space) so partial-match queries still return
    results.

    *tokenizer* names the backend; production callers always pass it (a
    guard in ``test_fts_tokenizer_instance.py`` pins that), so the default
    only serves direct calls in tests and notebooks. A ``kiwipiepy`` call in
    a process where kiwipiepy cannot be imported tokenizes as ``unicode61``,
    without the pairs: they belong to stores set to ``unicode61``.

    *split_han_kana* is False for a table whose rows are not written by this
    function (``hybrid_store``).

    *camel_subtokens* appends the parts of ``camelCase`` names for insertion.
    The writers of ``chunks_fts`` pass it for code chunks only
    (:func:`indexes_name_parts`). The parts are terms of their own, and in
    prose they are the halves of ordinary words such as ``PostgreSQL`` and
    ``ConfigMap``: with a tail on every chunk, 132 of the 240 queries of the
    hybrid retrieval benchmark returned other results, and the Korean track
    fell below a floor (``genre_hit@1`` 0.70 to 0.60).
    """
    if not text:
        return text

    validate_tokenizer(tokenizer)
    clean = (
        text.replace("\ue000", " ").replace("\ue001", " ")
        if ("\ue000" in text or "\ue001" in text)
        else text
    )
    if tokenizer == "kiwipiepy" and _get_kiwi() is not None:
        tokens = _kiwi_tokenize(clean)
        if for_query:
            parts = [_format_query_token(t) for t in tokens]
            joiner = " OR " if use_or else " "
            return joiner.join(parts)
        base = " ".join(tokens)
    else:
        # unicode61: near pass-through for insertion, prefix-wildcard for query
        split = split_han_kana and tokenizer == "unicode61"
        if for_query:
            return _apply_prefix_wildcard(clean, use_or=use_or, split_han_kana=split)
        base = _index_han_kana(clean) if split else clean

    subtokens = extract_camel_subtokens(clean) if camel_subtokens else []
    if not subtokens:
        return base
    return f"{base}{_SUBTOKEN_SENTINEL}{_SUBTOKEN_SEP.join(subtokens)}"


def indexes_name_parts(chunk_type: object) -> bool:
    """Whether a chunk of *chunk_type* gets the parts of its ``camelCase`` names indexed.

    *chunk_type* is a ``ChunkType`` or its stored value. One rule for every
    writer of ``chunks_fts.content``, so a row reads the same whether it was
    upserted, rebuilt or rewritten by the one-time pass.
    """
    return getattr(chunk_type, "value", chunk_type) in _NAME_PART_CHUNK_TYPES


def holds_han_kana(text: str) -> bool:
    """Whether *text* holds a run that ``unicode61`` stores index as pairs."""
    return _HAN_KANA_RUN_RE.search(text) is not None


def _character_pairs(run: str) -> list[str]:
    """``東京都`` as ``東京 京都``; a single character as itself."""
    if len(run) == 1:
        return [run]
    return [run[i : i + 2] for i in range(len(run) - 1)]


def _index_han_kana(text: str) -> str:
    """Write each run of Han or kana as overlapping character pairs.

    ``unicode61`` reads ``東京都の人口`` as one word, so only a query starting
    the way the run starts would find it. Pairs make any part of two characters
    or more findable, and set the run apart from Latin next to it
    (``Redis設定``). The last character is written once more alone, so that
    every character starts a term and a one-character query finds it.

    Text with at least as much Hangul as Han and kana is returned as it is:
    Korean separates words with spaces, and splitting the Han it quotes would
    change the scores of its other words.
    """
    han_kana = sum(len(run) for run in _HAN_KANA_RUN_RE.findall(text))
    if len(_HANGUL_RE.findall(text)) >= han_kana:
        return text

    def split(match: re.Match[str]) -> str:
        run = match[0]
        terms = _character_pairs(run)
        if len(run) > 1:
            terms.append(run[-1])
        return f" {' '.join(terms)} "

    return _HAN_KANA_RUN_RE.sub(split, text)


def _han_kana_query_terms(word: str) -> list[str]:
    """The distinct FTS5 terms matching *word* in rows written by ``_index_han_kana``."""
    terms: list[str] = []
    for piece in re.split(f"([{_HAN_KANA}]+)", word):
        if not holds_han_kana(piece):
            if piece:
                terms.append(_format_query_token(piece))
            continue
        pairs = _character_pairs(piece)
        # One or two characters keep the prefix match every plain word gets;
        # it also reaches a longer run in a row that was not split.
        terms.extend([f"{piece}*"] if len(pairs) == 1 else pairs)
    return list(dict.fromkeys(terms))


def _apply_prefix_wildcard(text: str, *, use_or: bool = False, split_han_kana: bool = False) -> str:
    """Append ``*`` to each word for FTS5 prefix matching.

    Words containing FTS5 special characters (like hyphens) are wrapped
    in double-quotes to prevent FTS5 from interpreting them as operators.

    With *split_han_kana*, a word holding Han or kana matches either as typed,
    which is how it reads in Korean text and in rows written before runs were
    split, or by its character pairs.
    """
    parts: list[str] = []
    plain: list[str] = []
    symbols = ""
    groups: list[tuple[str, list[str]]] = []
    budget = _MAX_HAN_KANA_TERMS if split_han_kana else 0
    for word in text.split():
        typed = _format_query_token(word)
        terms = [typed]
        if budget and holds_han_kana(word):
            terms = _han_kana_query_terms(word)[:budget]
            budget -= len(terms)
        parts.extend(dict.fromkeys([typed, *terms]))
        if terms != [typed]:
            groups.append((typed, terms))
        elif any(char.isalnum() for char in word):
            plain.append(typed)
        else:
            symbols += f" {typed}"
    if use_or:
        return " OR ".join(parts)
    if not groups:
        return " ".join(parts)
    # A parenthesis needs a written AND, which a word without a token (``*``)
    # makes unmatchable. Beside a term FTS5 skips such a word and still
    # requires one it indexes, like an emoji, so both alternatives carry them.
    for typed, terms in groups:
        plain.append(f"({typed}{symbols} OR ({' '.join(terms)}{symbols}))")
        symbols = ""
    return " AND ".join(plain)


def _format_query_token(word: str) -> str:
    """Return one FTS5-safe query token."""
    if _FTS5_SPECIAL_RE.search(word):
        safe = word.replace('"', '""')
        return f'"{safe}"'
    if word in _FTS5_KEYWORDS:
        # Quoted, the keyword is a literal term; the trailing ``*`` keeps the
        # same prefix match its lowercase spelling gets.
        return f'"{word}"*'
    return word + "*"


def is_question(query: str) -> bool:
    """Whether *query* reads as a question or a sentence rather than keywords.

    True when it ends in a question mark, in any language, or holds an English
    word only such a query has. A query holding ``"`` asks for a phrase, so it
    is not one. A word in capitals does not count: ``US`` is an acronym.
    """
    if '"' in query:
        return False
    if query.rstrip().endswith(("?", "\uff1f")):
        return True
    for word in query.split():
        match = _WITHOUT_EDGES_RE.search(word)
        bare = match[0] if match else ""
        if len(bare) > 1 and bare.isupper():
            continue
        if bare.lower().replace("\u2019", "'").split("'", 1)[0] in _QUESTION_MARKERS:
            return True
    return False
