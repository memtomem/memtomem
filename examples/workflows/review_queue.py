"""Run the review queue once: propose over MCP, decide with the CLI, search from a fresh server.

The script plays both the agent and the person. It shows a procedure, not a permission boundary.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import sys

import demo

CALL_SECONDS = 60
SESSION_SECONDS = 180
SOURCE = "nightly-agent"
REVIEWER = "reviewer"
# One value per proposal builds its body and every search for it.
APPROVED, REJECTED = "quenverlo", "dorvaxine"
REASONS = {"approve": "confirmed against the export log", "reject": "observed once, not confirmed"}
CORE_SOURCE = Path(__file__).resolve().parents[2] / "packages" / "memtomem" / "src"
SERVER = (
    f"import sys\nsys.path.insert(0, {str(CORE_SOURCE)!r})\n"
    "from memtomem._server_entry import main\nmain()\n"
)


def body(marker):
    return f"The nightly export retries once when {marker} is reported."


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def check_absent(payload, marker):
    """An empty result counts only when the search itself reported no trouble."""
    check(not payload.get("hints"), f"{marker}: search reported {payload.get('hints')}")
    check(payload.get("results") == [], f"{marker}: expected no result, got {payload}")


def check_present(payload, marker):
    results = payload.get("results") or []
    check(any(body(marker) in row["content"] for row in results), f"{marker}: not in {payload}")


@contextlib.asynccontextmanager
async def server_session(lab):
    """A real stdio server on the lab store, exposing the propose tool on top of core mode."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-c", SERVER],
        cwd=lab.root,
        env={
            **lab.env,
            "MEMTOMEM_TOOL_MODE": "core",
            "MEMTOMEM_EXTRA_TOOLS": "mem_candidate_propose",
            # The server loads MEMTOMEM_* keys of a .env above its source, outside this lab.
            "PYTHON_DOTENV_DISABLED": "1",
        },
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=CALL_SECONDS) as session:
            # Inside the client, so the deadline never cuts the server's shutdown short.
            async with asyncio.timeout(SESSION_SECONDS):
                await session.initialize()
                yield session


async def call(session, tool, **arguments):
    result = await session.call_tool(tool, arguments)
    text = "\n".join(getattr(item, "text", "") for item in result.content)
    check(not result.is_error, f"{tool} failed: {text}")
    try:
        return json.loads(text)
    except ValueError:
        raise AssertionError(f"{tool} did not return JSON: {text}") from None


async def search(session, marker):
    return await call(session, "mem_search", query=marker, output_format="structured")


async def propose(lab):
    """The agent's part: queue both proposals and find neither by search."""
    ids = {}
    async with server_session(lab) as session:
        tools = {tool.name for tool in (await session.list_tools()).tools}
        check({"mem_candidate_propose", "mem_search"} <= tools, f"missing tools: {tools}")
        for marker in (APPROVED, REJECTED):
            queued = await call(
                session,
                "mem_candidate_propose",
                content=body(marker),
                source=SOURCE,
                source_ref=f"run-log#{marker}",
                idempotency_key=f"{SOURCE}:{marker}",
            )
            check(queued["status"] == "pending", f"{marker}: {queued}")
            ids[marker] = queued["candidate_id"]
        # After both, so the second proposal cannot make the first searchable unseen.
        for marker in ids:
            check_absent(await search(session, marker), marker)
    return ids


async def read_back(lab):
    """The next run: a fresh server process finds only what was approved."""
    async with server_session(lab) as session:
        check_present(await search(session, APPROVED), APPROVED)
        check_absent(await search(session, REJECTED), REJECTED)


def check_queue(lab, ids):
    rows = json.loads(lab.run("review", "list"))
    queued = {row["id"]: row for row in rows}
    check(len(rows) == len(ids), f"expected {len(ids)} rows, queue holds {rows}")
    check(queued.keys() == set(ids.values()), f"expected {ids}, queue holds {sorted(queued)}")
    for marker, candidate_id in ids.items():
        row = queued[candidate_id]
        check(row["content"] == body(marker), f"{marker}: {row}")
        check(row["destination"] == "memory", f"{marker}: {row}")


def decide(lab, candidate_id, decision, status):
    """The person's part, through the same CLI a person types."""
    reason = REASONS[decision]
    lab.run("review", decision, candidate_id, "--reviewer", REVIEWER, "--reason", reason)
    row = json.loads(lab.run("review", "show", candidate_id))
    actual = (row["status"], row["reviewer"], row["decision_reason"])
    check(actual == (status, REVIEWER, reason), f"{candidate_id}: {actual}")


def main():
    if sys.version_info < (3, 12):
        raise SystemExit("Python 3.12 이상이 필요합니다.")
    with demo.make_lab() as lab:
        ids = asyncio.run(propose(lab))
        print("PASS 제안 2건: 대기열에 있고 검색되지 않음", flush=True)
        check_queue(lab, ids)
        print("PASS 대기열 id·본문 확인", flush=True)
        decide(lab, ids[APPROVED], "approve", "approved")
        decide(lab, ids[REJECTED], "reject", "rejected")
        print("PASS 승인 1건, 거절 1건", flush=True)
        asyncio.run(read_back(lab))
        print("PASS 새 서버: 승인한 내용만 검색됨", flush=True)
    print("임시 폴더 정리 완료. 권한 경계를 검증한 것이 아닙니다(review/README.md 참고).")


if __name__ == "__main__":
    main()
