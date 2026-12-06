"""Per-file redaction exemption declared in Markdown frontmatter (#2076).

ADR-0006 Axis E.5. A note that *documents* the redaction patterns — writing
``api_key=`` or ``password:`` in prose — trips the guard's keyword-anchored
label rules and is silently skipped by the indexer, leaving its chunks frozen
at the last successful run. ``--force-unsafe`` is an invocation-scoped valve
that the watcher, the debounce drain and ``mem_index`` cannot reach at all.

The middle ground is a declaration the file itself carries::

    ---
    redaction: documents-patterns
    ---

It is deliberately *narrow* on three axes:

- **Markdown only.** The declaration lives in a frontmatter block, and only
  Markdown files have one. A ``.yaml`` config whose first lines happen to look
  like frontmatter gets nothing.
- **Exact literal, top-level, fail closed.** See :func:`declared_exemption`.
- **Label hits only.** :func:`memtomem.privacy.exemption_covers` decides what
  the declaration may waive; a real token or PEM block re-blocks the file even
  when declared. That bound is what keeps a *standing* exemption from becoming
  a silent ingest path for a secret pasted in later.

``project_shared`` files are hard-refused regardless (ADR-0011 §5).

**Why this reads YAML events.** Two earlier revisions were both too generous,
in the same way: they judged the declaration by what it *resolved to* rather
than by what was *written*.

A line pattern (``^redaction: documents-patterns$`` with ``re.MULTILINE``)
assumed an unindented line cannot be nested. It can — a multi-line
double-quoted scalar carries its continuation lines at column zero::

    description: "first line
    redaction: documents-patterns
    last line"
    password: hunter2

There is no top-level ``redaction`` key there at all, yet the pattern accepted
it, letting prose inside another field forge a declaration for its own file.

Reading the composed node tree fixed that and introduced the mirror problem:
``compose`` resolves aliases and escapes before anything can look, so
``keyname: &k redaction`` + ``*k: documents-patterns``, ``redaction: *v``
pointing at a value defined elsewhere, and ``"\x72edaction"`` all arrived
looking exactly like the literal.

So the declaration is recognised from the **parser event stream**, where an
alias is an ``AliasEvent`` and a quoted scalar carries its style. The contract
is lexical, which is the point: the declaration has to be the one shape a
reviewer opening the file can see, not any shape that happens to evaluate to
it.

**What ``content`` must be.** This module parses the text the *indexer* reads —
what ``Path.read_text`` would give, newline-translated — because that is the text
``chunking/markdown.py`` is specified over, and the two must agree about where
a file's frontmatter is. It normalises nothing itself; a caller that holds
verbatim bytes instead of such a string decodes them through
:func:`indexer_text` first (#2310).
"""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path

import yaml

from memtomem import privacy

logger = logging.getLogger(__name__)

#: Suffixes whose chunker owns a frontmatter block.
_MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})

#: Opening delimiter — byte-for-byte what ``chunking/markdown.py`` requires:
#: ``---`` and a newline, at offset 0, with nothing else on the line. The
#: *closing* one is not a regex: see :func:`_frontmatter_block`.
_OPEN = "---\n"

_KEY = "redaction"

#: Everything permitted between the key and its value: the colon and ordinary
#: spacing, nothing else. YAML is happy with ``redaction : x``, a comment
#: between the two, or the value on the next line, and those really are the
#: same mapping — but the declaration's job is to be the one shape a reviewer
#: recognises at a glance, and nobody writing it deliberately writes it any
#: other way. Checking the source span rules out all of those at once.
_SEPARATOR_RE = re.compile(r":[ \t]*")

#: Stand-in for a declaration whose value is a collection. Never the literal,
#: but it must occupy a slot so duplicate keys stay countable.
_COLLECTION_VALUE = object()


def _frontmatter_block(text: str) -> str | None:
    """Return the frontmatter body, or ``None`` if there isn't one.

    The closing rule is the chunker's, deliberately: ``chunking/markdown.py``
    ends the block at the **first** line beginning with ``---``, so
    ``---body: value`` closes it there. A reader that instead scanned on to
    the next *exact* ``---`` would disagree with the rest of the codebase
    about where the file's frontmatter stops — and everything between the two
    boundaries is body text as far as every other reader is concerned, which
    is precisely where a declaration must not be honoured.

    The *opening* delimiter is the chunker's too, exactly: ``---`` plus a
    newline at offset 0. Not ``---   `` with trailing spaces, and not after a
    BOM — both are files the chunker reads as having no frontmatter at all.

    Where this parser is stricter: that first ``---``-prefixed line must be a
    complete delimiter. The chunker accepts ``---anything`` as a close because
    recovering what it can is right for chunking; here it would let a file
    with no real frontmatter declare, so a non-canonical close means no block.
    """
    if not text.startswith(_OPEN):
        return None
    lines = text.split("\n")[1:]
    for i, line in enumerate(lines):
        if line.startswith("---"):
            if line.rstrip(" \t") != "---":
                return None
            return "\n".join(lines[:i])
    return None


def _is_bare_plain_scalar(event: object, value: str) -> bool:
    """True when ``event`` is the literal ``value``, written plainly.

    "Plainly" is four conditions, and dropping any one of them re-opens a
    forgery this module has already shipped a fix for: a plain ``style`` (no
    quoting or escapes), no explicit ``tag`` (``!!str redaction`` resolves to
    the same string), no ``anchor`` (an anchored scalar can be aliased into
    the declaration position from elsewhere in the block), and the exact
    value.
    """
    return (
        isinstance(event, yaml.ScalarEvent)
        and event.style is None
        and event.tag is None
        and event.anchor is None
        and event.value == value
    )


def _semantic_declaration_count(root: object) -> int:
    """How many top-level keys does the *document* call ``redaction``?

    Composition resolves aliases and escapes, so this counts what a loader
    would see — ``"redaction"``, ``!!str redaction`` and ``"\\x72edaction"``
    included. None of those can *grant* the exemption (that stays lexical),
    but each is still a second ``redaction`` key, and PyYAML's last-wins means
    a canonical declaration followed by ``"redaction": {}`` describes a
    document whose actual value is ``{}``. Honouring the earlier spelling
    there would put this module at odds with what the file means — the same
    class of defect as reading past the chunker's frontmatter boundary.

    Counts the node's *text*, not its constructed value, so a key tagged into
    another type (``!!null redaction: x``) is counted too — which costs a file
    carrying both that and a real declaration its declaration. Deliberate: the
    alternative is running YAML construction inside a security gate to be more
    permissive about an input nobody writes, and trading loader surface for
    permissiveness is the wrong direction. The failure is closed.
    """
    if not isinstance(root, yaml.MappingNode):
        return 0
    return sum(1 for key, _ in root.value if isinstance(key, yaml.ScalarNode) and key.value == _KEY)


def _validated_root(block: str) -> object | None:
    """The block's root node, or ``None`` if it is not one YAML mapping.

    ``yaml.parse`` checks syntax only: an alias with no anchor
    (``meta: *missing``), a merge key pointing at nothing, or a duplicated
    anchor all yield a clean event stream and would leave the walker happily
    reading a declaration out of a document no loader could construct. The
    documented contract is that malformed frontmatter declares nothing, so
    composition — which resolves anchors and rejects all three — is the thing
    that decides whether the block counts as well-formed.
    """
    try:
        documents = list(yaml.compose_all(block, Loader=yaml.SafeLoader))
    except (yaml.YAMLError, RecursionError):
        return None
    if len(documents) != 1 or not isinstance(documents[0], yaml.MappingNode):
        return None
    return documents[0]


def _top_level_declaration_values(block: str) -> list[tuple[object, int]] | None:
    """Return ``(value event, key end offset)`` per top-level ``redaction`` key.

    ``None`` means the block is not a mapping this module will read at all
    (malformed YAML, a scalar or sequence document, or a parser that gave up).
    An empty list means a well-formed mapping with no such key.

    Walks ``yaml.parse`` rather than ``yaml.compose`` so the *written* form
    survives: an alias is an ``AliasEvent`` here instead of silently resolving
    to the node it points at, and a quoted or escaped scalar keeps its
    ``style``. Only depth-1 entries are considered, and the key must start at
    column 0 — which is what the documented "top-level, unindented" contract
    says, and is stricter than YAML alone (a uniformly indented block mapping
    is also root-level to YAML, but is not the shape this feature documents).
    """
    try:
        events = list(yaml.parse(block, Loader=yaml.SafeLoader))
    except yaml.YAMLError:
        return None
    except RecursionError:
        # Deeply nested frontmatter blows PyYAML's recursive parser before it
        # can raise a YAMLError. A gate must answer "no", not propagate and
        # fail the whole indexing run for a file it merely could not read.
        logger.warning("redaction: frontmatter too deeply nested to parse — ignored")
        return None

    stream = iter(events)
    for event in stream:
        if isinstance(event, (yaml.ScalarEvent, yaml.AliasEvent, yaml.SequenceStartEvent)):
            return None  # a scalar or sequence document declares nothing
        if isinstance(event, yaml.MappingStartEvent):
            break
    else:
        return None

    values: list[tuple[object, int]] = []
    depth = 1
    expect_key = True
    container_role: str | None = None
    pending_is_declaration = False
    pending_key_end = -1

    for event in stream:
        if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
            if depth == 2:
                # Remember whether this collection sits in key or value
                # position so the depth-1 alternation resumes correctly when
                # it closes.
                container_role = "key" if expect_key else "value"
                if not expect_key and pending_is_declaration:
                    # ``redaction: {}`` is a declaration key whose value this
                    # module will never honour — but it is still a second
                    # ``redaction`` key when one appears twice, and dropping
                    # it here made the pair look unambiguous. Record the
                    # occurrence; the sentinel fails the literal check later.
                    values.append((_COLLECTION_VALUE, pending_key_end))
                    pending_is_declaration = False
            continue
        if isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1
            if depth == 1:
                # A collection that sat in *value* position is followed by the
                # next key; one that sat in key position is followed by its
                # own value. Getting this backwards shifts the whole depth-1
                # alternation, which silently misreads every entry after the
                # first ``tags: [...]`` a real note carries.
                expect_key = container_role == "value"
                container_role = None
            elif depth == 0:
                break
            continue
        if not isinstance(event, (yaml.ScalarEvent, yaml.AliasEvent)):
            continue  # document/stream markers
        if depth != 1:
            continue
        if event.start_mark is None or event.end_mark is None:
            # Source positions are required to verify the literal declaration.
            # A parser event without them cannot safely grant an exemption.
            return None
        if expect_key:
            pending_is_declaration = (
                _is_bare_plain_scalar(event, _KEY) and event.start_mark.column == 0
            )
            pending_key_end = event.end_mark.index
            expect_key = False
        else:
            if pending_is_declaration:
                values.append((event, pending_key_end))
            pending_is_declaration = False
            expect_key = True
    return values


def indexer_text(data: bytes, *, errors: str = "strict") -> str:
    """Decode ``data`` into the text the indexer would have read (#2310).

    UTF-8 with universal newlines, i.e. exactly what ``Path.read_text`` yields:
    ``\r\n`` and a lone ``\r`` both become ``\n``. The wrapper below is the one
    ``open(path)`` itself builds, so the parity is structural rather than a
    second implementation of the translation that could drift from it.

    :func:`declared_exemption` and ``chunking/markdown.py`` are both specified
    over *this* text, because the indexing path reaches them with it: the engine
    reads a source's bytes and decodes them here. A caller holding verbatim bytes
    must therefore come through here too: the artifact bundle transport reads
    with ``O_BINARY`` to keep byte fidelity across the wire (#2307), and handing
    those bytes straight to the declaration reader made a CRLF-authored manifest
    declare nothing while the same file on disk declared fine through
    ``mm index``.

    Translating the *scan view* is not the normalisation this module refuses to
    do. The refusal is about not finding frontmatter the chunker cannot see;
    here the chunker, reading that same file, sees the translated text too.
    """
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors=errors).read()


def declared_exemption(path: Path, content: str) -> str | None:
    """Return the exemption ``path`` declares, or ``None``.

    ``None`` — the fail-closed answer — is returned unless the leading
    frontmatter block is a YAML mapping carrying exactly one top-level,
    column-0, plain (unquoted) ``redaction`` key whose value is the plain
    scalar ``documents-patterns``, written literally. Other top-level keys
    (``tags``, ``valid_from``, …) are fine alongside it; real notes have them,
    and they cannot affect this entry.

    Everything else declares nothing: a non-Markdown suffix, a missing or
    unterminated block, malformed or unparseably deep YAML, a key nested under
    another field or inside a quoted scalar, an indented key, a quoted or
    escaped key or value, an **alias** on either side, a duplicated key, or
    any other value.

    Quoted and aliased spellings are refused even though YAML makes them
    equivalent. The declaration's whole job is to be the one shape a reviewer
    opening the file can recognise; accepting every construction that
    *evaluates* to it defeats that for no gain.

    An unrecognised value is logged, but only as fixed text plus lengths: the
    value could itself be a credential, and this module must not become the
    one place a secret reaches the log.
    """
    if path.suffix.lower() not in _MARKDOWN_SUFFIXES:
        return None
    # Deliberately no normalisation of ``content``. Stripping a BOM or folding
    # CRLF *here* would make this module find frontmatter where
    # ``chunking/markdown.py`` finds none — and a declaration the rest of the
    # codebase reads as body text is exactly what the boundary rule exists to
    # prevent. Such a file has no frontmatter here either, so it declares
    # nothing (and gets no frontmatter tags or validity window either, for the
    # same reason).
    #
    # The newline translation the indexer applies before the chunker ever
    # runs is a different thing and belongs to the *caller*: a
    # caller holding verbatim bytes decodes them with :func:`indexer_text`, so
    # that both readers are looking at the same text (#2310).
    block = _frontmatter_block(content)
    if block is None:
        return None
    root = _validated_root(block)
    if root is None:
        return None

    values = _top_level_declaration_values(block)
    if not values:
        return None
    # Two counts, because they answer different questions: the lexical walk
    # decides what may *grant* the exemption, and composition decides how many
    # keys the document actually has. A file may not declare twice under any
    # spelling.
    if len(values) > 1 or _semantic_declaration_count(root) > 1:
        # PyYAML's last-wins is not a rule worth inheriting when the answer
        # gates a secret scan.
        logger.warning(
            "redaction: %d top-level declarations in %s — ambiguous, ignored",
            max(len(values), _semantic_declaration_count(root)),
            privacy.sanitize_audit_value(str(path)),
        )
        return None

    event, key_end = values[0]
    if _is_bare_plain_scalar(
        event, privacy.DECLARED_EXEMPTION_DOCUMENTS_PATTERNS
    ) and _SEPARATOR_RE.fullmatch(block[key_end : event.start_mark.index]):
        return privacy.DECLARED_EXEMPTION_DOCUMENTS_PATTERNS

    logger.warning(
        "redaction: unrecognised declaration in %s (value_chars=%d) — ignored; "
        "the only recognised value is the plain literal %r",
        privacy.sanitize_audit_value(str(path)),
        len(event.value) if isinstance(event, yaml.ScalarEvent) else 0,
        privacy.DECLARED_EXEMPTION_DOCUMENTS_PATTERNS,
    )
    return None


__all__ = ["declared_exemption", "indexer_text"]
