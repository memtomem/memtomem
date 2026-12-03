"""The ``namespace`` / ``namespace_exact`` query pair of the read routes (#3280).

``namespace`` is filter syntax: :meth:`memtomem.models.NamespaceFilter.parse`
reads ``a,b`` as two namespaces, ``proj*`` as a glob and ``!system`` as every
non-system namespace. ``namespace_exact`` is one stored name, as the Web UI's
namespace dropdowns hold it. Names stored before the write gate refused that
syntax still list in those dropdowns, so the UI sends ``namespace_exact``.
"""

from __future__ import annotations

from fastapi import HTTPException

from memtomem.constants import NON_SYSTEM_NAMESPACES
from memtomem.models import InvalidNamespaceFilterError, NamespaceFilter

NAMESPACE_EXACT_DESCRIPTION = (
    "One stored namespace name, matched literally: no comma list, glob or '!system' "
    "reading. A name stored as exactly '!system' cannot be selected this way and "
    "answers 422. Use instead of namespace, not with it"
)

BOTH_GIVEN_DETAIL = (
    "Pass either namespace (filter syntax) or namespace_exact (one stored name), not both."
)


def namespace_argument(
    namespace: str | None, namespace_exact: str | None
) -> str | list[str] | None:
    """Return the value to hand ``NamespaceFilter.parse`` or the search pipeline.

    A blank value is unset, as a blank ``namespace`` already was; neither is
    stripped, because a namespace may begin or end with a space.

    A ``namespace_exact`` name is returned as a string when the parser reads
    that string as exactly this one name (every name the write gate accepts,
    by the same test), so an ordinary name reaches the pipeline as it did
    before. Otherwise it is returned as a one-item list, which the parser
    matches literally. Not always a list: the list path strips each item
    before refusing ``!system``, so a stored ``" !system "`` would be refused
    there although the string path reads it exactly.

    The bare ``!system`` cannot be carried by either: as a string it is the
    selector, and the list path refuses it.

    Raises:
        HTTPException: 422 when both values are given, or for a bare ``!system``.
    """
    namespace = namespace or None
    namespace_exact = namespace_exact or None
    if namespace_exact is None:
        return namespace
    if namespace is not None:
        raise HTTPException(status_code=422, detail=BOTH_GIVEN_DETAIL)
    if namespace_exact == NON_SYSTEM_NAMESPACES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"namespace_exact {NON_SYSTEM_NAMESPACES!r} is a stored namespace name that "
                "is also the selector for every non-system namespace, so it cannot be "
                "selected by name. Rename the namespace (Namespaces settings in dev mode, "
                "or the mem_ns_rename MCP tool) to read it."
            ),
        )
    try:
        read_exactly = NamespaceFilter.parse(namespace_exact) == NamespaceFilter(
            namespaces=(namespace_exact,)
        )
    except InvalidNamespaceFilterError:
        read_exactly = False
    return namespace_exact if read_exactly else [namespace_exact]
