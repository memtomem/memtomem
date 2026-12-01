"""Personal external searches routed through mem_do on local stdio."""

from memtomem.collections import service
from memtomem.collections.common import CollectionError, encode
from memtomem.server.context import CtxType, _get_server_transport
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register


def _local_only() -> None:
    if _get_server_transport() != "stdio":
        raise CollectionError(
            "local_only", "Personal collections require a local stdio MCP connection."
        )


@tool_handler
@register("collections")
async def mem_collection_list(ctx: CtxType = None) -> str:
    """List live search collections and their local credential status."""
    try:
        _local_only()
        return encode(await service.list_collections())
    except CollectionError as exc:
        return encode(exc.payload())


@tool_handler
@register("collections")
async def mem_collection_search(collection: str, query: str, ctx: CtxType = None) -> str:
    """Search the selected original app on demand and return its ranked links.

    Args:
        collection: slack or notion; only this provider receives the query (see the
            guide for Notion's AI search exception).
        query: The user's search text.
    """
    try:
        _local_only()
        return encode(await service.search(collection, query))
    except CollectionError as exc:
        return encode(exc.payload())
