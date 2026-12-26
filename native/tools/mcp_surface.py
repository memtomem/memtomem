"""Write, or check, the MCP surface that mm-mcp embeds.

    python native/tools/mcp_surface.py            # rewrite crates/mm-mcp/src/surface.json
    python native/tools/mcp_surface.py --check    # exit 1 when the file is out of date

Needs Python 3.13 or later: older interpreters keep the source indentation in ``__doc__``,
so the tool descriptions they serve are the same text with more leading spaces.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "native/crates/mm-mcp/src/surface.json"
VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")

os.environ["MEMTOMEM_TOOL_MODE"] = "full"
sys.path.insert(0, str(ROOT / "packages/memtomem/src"))


def compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def tool_entry(name: str, tool: dict, pack: str) -> list:
    schema = tool["inputSchema"]
    return [
        name,
        pack,
        tool.get("annotations"),
        tool["description"],
        schema["properties"],
        schema.get("required"),
    ]


def rebuild(entry: list, modern: bool) -> dict:
    """The wire object of one tool; ``surface.rs`` does the same."""
    name, _pack, annotations, description, properties, required = entry
    need = {} if required is None else {"required": required}
    title = {"title": f"{name}Arguments"}
    result = {"result": {"title": "Result", "type": "string"}}
    out_title = {"title": f"{name}Output"}
    if modern:
        schema = {"type": "object", "properties": properties, **need, **title}
        output = {"properties": result, "required": ["result"], **out_title, "type": "object"}
    else:
        schema = {"properties": properties, **need, "type": "object", **title}
        output = {"properties": result, "required": ["result"], "type": "object", **out_title}
    head = {} if annotations is None else {"annotations": annotations}
    return {
        **head,
        "description": description,
        "inputSchema": schema,
        "name": name,
        "outputSchema": output,
    }


def build() -> dict:
    import anyio
    from mcp_types import ListResourcesResult, ListResourceTemplatesResult, ListToolsResult, methods

    import memtomem
    from memtomem import server
    from memtomem.server.instructions import VALID_TOOL_MODES, build_instructions
    from memtomem.server.tool_registry import ACTIONS
    from memtomem.server.tools import meta

    def wire(method: str, version: str, result) -> dict:
        dumped = result.model_dump(by_alias=True, mode="json", exclude_none=True)
        if version == VERSIONS[-1]:
            dumped |= {"ttlMs": 0, "cacheScope": "private", "resultType": "complete"}
        return methods.serialize_server_result(method, version, dumped)

    async def listed():
        return (
            ListToolsResult(tools=await server.mcp.list_tools()),
            ListResourcesResult(resources=await server.mcp.list_resources()),
            ListResourceTemplatesResult(
                resource_templates=await server.mcp.list_resource_templates()
            ),
        )

    tools, resources, templates = anyio.run(listed)
    standard = {f"mem_{n}" for n, i in ACTIONS.items() if i.category in server._STANDARD_PACKS}
    entries = [
        tool_entry(
            t["name"],
            t,
            "core"
            if t["name"] in server._CORE_TOOLS
            else "standard"
            if t["name"] in standard
            else "full",
        )
        for t in wire("tools/list", VERSIONS[0], tools)["tools"]
    ]
    lists = {}
    for version in VERSIONS:
        got = wire("tools/list", version, tools)["tools"]
        rebuilt = [rebuild(e, version == VERSIONS[-1]) for e in entries]
        if compact(got) != compact(rebuilt):
            raise SystemExit(f"tools/list at {version} has a shape rebuild() does not produce")
        for method, result, key in (
            ("resources/list", resources, "resources"),
            ("resources/templates/list", templates, "resourceTemplates"),
        ):
            items = compact(wire(method, version, result)[key])
            if lists.setdefault(key, items) != items:
                raise SystemExit(f"{method} differs between protocol versions")
    return {
        "version": memtomem.__version__,
        "instructions": {
            m: build_instructions(m, core_count=len(server._CORE_TOOLS)) for m in VALID_TOOL_MODES
        },
        "tools": entries,
        **{key: json.loads(items) for key, items in lists.items()},
        "actions": [
            [name, i.category, i.description, [[p, t, i.param_docs.get(p, "")] for p, t in i.params.items()]]
            for name, i in ACTIONS.items()
        ],
        "aliases": [list(pair) for pair in meta._ALIASES.items()],
        "notes": meta._CATEGORY_NOTES,
        "see_also": {k: list(v) for k, v in meta._CATEGORY_SEE_ALSO.items()},
    }


def main() -> int:
    if sys.version_info < (3, 13):
        raise SystemExit("run this with Python 3.13 or later")
    text = compact(build()) + "\n"
    if "--check" not in sys.argv[1:]:
        OUT.write_text(text, encoding="utf-8")
        print(f"{OUT}: {len(text.encode())} bytes")
        return 0
    if OUT.read_text(encoding="utf-8") == text:
        return 0
    print("the MCP surface changed; run native/tools/mcp_surface.py", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
