"""Run ``mm backfill`` from the first commit read to the last memory checked."""

from __future__ import annotations

import hashlib
import re
import tempfile
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from memtomem.backfill import check, extract, hints
from memtomem.backfill.agents import (
    AgentCallError,
    Runner,
    Usage,
    ask_with_retry,
    make_runner,
    pick_agent,
)
from memtomem.backfill.extract import Candidate
from memtomem.backfill.model import Memory, RunReport, SourceItem
from memtomem.backfill.tree import Evidence, Tree

Progress = Callable[[str, int, int], None]


@dataclass(frozen=True)
class BackfillOptions:
    agent: str = "auto"
    model: str | None = None
    limit: int | None = None
    """Newest items to read, over all sources."""
    workers: int = 12
    sessions: bool = True
    github: bool = True
    since: str | None = None
    language: str = ""
    """Also say each memory in this language ("Korean"), so it can be asked for in it."""


@dataclass
class Plan:
    """What a run would read, worked out without calling the agent."""

    agent: str
    items: list[SourceItem]
    sources: dict[str, int]
    skipped: dict[str, int]
    calls: int
    tokens: int
    minutes: float


def _collect(root: Path, options: BackfillOptions) -> tuple[list[SourceItem], dict[str, int]]:
    from memtomem.backfill.sources import collect_all

    items, skipped = collect_all(root, options)
    if options.since:
        items = [i for i in items if i.date >= options.since]
    items.sort(key=lambda i: i.date, reverse=True)
    return (items[: options.limit] if options.limit else items), skipped


def plan(root: Path, options: BackfillOptions, known_refs: frozenset[str] = frozenset()) -> Plan:
    agent = pick_agent(options.agent)
    items, skipped = _collect(root, options)
    fresh = [i for i in items if i.ref not in known_refs]
    sources: dict[str, int] = defaultdict(int)
    for item in fresh:
        sources[item.kind] += 1
    batches = list(extract.batches(fresh))
    chars = sum(min(len(i.text), extract.ITEM_CHARS) + 200 for i in fresh)
    # Measured on real repositories: about 0.8 candidates an item, 1,900 tokens each to check
    # twice, and four characters to a token.
    candidates = round(0.8 * len(fresh))
    calls = (
        len(batches)
        + -(-candidates // check.CHECK_BATCH)
        + 2 * -(-candidates // 2 // check.CONFIRM_BATCH)
        + (len(list(hints.batches(fresh))) if options.language else 0)
    )
    tokens = chars // 4 + 700 * len(batches) + 3_800 * candidates
    return Plan(
        agent=agent,
        items=fresh,
        sources=dict(sources),
        skipped=skipped,
        calls=calls,
        tokens=tokens,
        minutes=max(0.5, calls * 25 / 60 / max(1, options.workers)),
    )


def run(
    root: Path,
    options: BackfillOptions,
    on_progress: Progress | None = None,
    known_refs: frozenset[str] = frozenset(),
    *,
    runner: Runner | None = None,
    prepared: Plan | None = None,
    on_memories: Callable[[list[Memory], frozenset[str]], None] | None = None,
    on_hints: Callable[[dict[str, str]], None] | None = None,
) -> tuple[list[Memory], RunReport, frozenset[str]]:
    """Read, extract and check. Returns the memories, what happened, and the refs now done.

    History is read newest first, and *on_memories* is called on this thread with each
    batch that is through every check, so the first memories can be used within a minute
    or two while the rest is still being read. A batch whose call failed is left out of
    the refs, so the next run reads it again.

    With a language set, *on_hints* gets questions in it for each ref (see ``hints``), also on
    this thread and mostly before the first memories. A batch of them that fails is skipped:
    it only makes some history harder to find.
    """
    started = time.monotonic()
    prepared = prepared or plan(root, options, known_refs)
    tree = Tree(root)
    report = RunReport(
        head=tree.head, sources=dict(prepared.sources), skipped_sources=dict(prepared.skipped)
    )
    usage = Usage()
    workers = max(1, options.workers)
    checkers = ThreadPoolExecutor(max_workers=workers)
    copy = tempfile.TemporaryDirectory(prefix="mm-backfill-", ignore_cleanup_errors=True)
    job = _Job(
        project=root.name,
        runner=runner or make_runner(prepared.agent, options.model),
        usage=usage,
        tree=tree,
        files=Path(copy.name),
        checkers=checkers,
        slots=threading.Semaphore(workers),
        language=options.language,
    )
    progress = on_progress or (lambda *_: None)
    batches = list(extract.batches(prepared.items))
    seen = _Seen()
    memories: list[Memory] = []
    done: set[str] = set()
    first_error: AgentCallError | None = None
    progress("read", 0, len(batches))
    with copy, checkers, ThreadPoolExecutor(max_workers=workers) as pool:
        job.copied = pool.submit(tree.copy_to, job.files)
        # Newest history first in both, so that the first memories need not wait for every hint.
        asked: dict[Future[dict[str, str]], None] = {}
        waiting = deque(
            hints.batches(prepared.items) if options.language and on_hints is not None else ()
        )
        reading: list[Future[_Result]] = []
        begun = 0
        for batch in batches:
            reading.append(pool.submit(job.batch, batch))
            begun += len(batch)
            while waiting and hints.BATCH_ITEMS * len(asked) < begun:
                asked[pool.submit(job.hints, waiting.popleft())] = None
        count = 0
        try:
            both: list[Future[Any]] = [*asked, *reading]
            for future in as_completed(both):
                if future in asked:
                    if on_hints is not None:
                        on_hints(future.result())
                    continue
                count += 1
                try:
                    result = future.result()
                except AgentCallError as exc:
                    first_error = first_error or exc
                    if exc.fatal:
                        job.stop.set()
                else:
                    report.candidates += result.candidates
                    for reason, n in result.dropped.items():
                        report.dropped[reason] = report.dropped.get(reason, 0) + n
                    fresh = [_memory(r) for r in result.kept if seen.is_new(r.candidate)]
                    repeated = len(result.kept) - len(fresh)
                    if repeated:
                        report.dropped["duplicate"] = report.dropped.get("duplicate", 0) + repeated
                    memories += fresh
                    done |= result.done
                    if on_memories is not None:
                        on_memories(fresh, result.done)
                progress("read", count, len(batches))
        except BaseException:
            job.stop.set()
            raise
    if first_error is not None and not done:
        raise first_error
    memories.sort(key=lambda m: (m.date, m.id), reverse=True)
    report.kept = len(memories)
    report.agent_calls, report.failed_calls = usage.calls, usage.failed
    report.tokens_in, report.tokens_out = usage.tokens_in, usage.tokens_out
    report.seconds = round(time.monotonic() - started, 1)
    return memories, report, frozenset(done)


@dataclass
class _Result:
    kept: list[check.Checked]
    done: frozenset[str]
    candidates: int
    dropped: dict[str, int]


@dataclass
class _Job:
    project: str
    runner: Runner
    usage: Usage
    tree: Tree
    files: Path
    """A copy of the files at HEAD."""
    checkers: ThreadPoolExecutor
    """Its own pool: a reader waits for its checks, so sharing one could lock up."""
    slots: threading.Semaphore
    """Caps the agent processes alive at once, over both pools."""
    language: str = ""
    copied: Future[None] | None = None
    """Done when ``files`` is complete. Reading starts meanwhile."""
    stop: threading.Event = field(default_factory=threading.Event)

    def _ask(
        self, system: str, prompt: str, *, careful: bool = False, files: Path | None = None
    ) -> str:
        with self.slots:
            if self.stop.is_set():
                raise AgentCallError("stopped", fatal=True)
            return ask_with_retry(
                self.runner, system, prompt, self.usage, careful=careful, files=files
            ).text

    def batch(self, items: Sequence[SourceItem]) -> _Result:
        """One batch of history, from raw text to checked rows. Runs on a worker thread."""
        dropped: dict[str, int] = {}
        found = extract.parse(
            self._ask(extract.SYSTEM, extract.prompt_for(self.project, items)),
            items,
            dropped,
        )
        evidence = self.tree.evidence(found) if found else []
        rows: list[tuple[Candidate, Evidence]] = list(zip(found, evidence, strict=True))
        size = check.CHECK_BATCH
        groups = [rows[start : start + size] for start in range(0, len(rows), size)]
        kept: list[check.Checked] = []
        for part, lost in self.checkers.map(self._check, groups):
            kept += part
            for reason, n in lost.items():
                dropped[reason] = dropped.get(reason, 0) + n
        return _Result(kept, frozenset(i.ref for i in items), len(found), dropped)

    def hints(self, items: Sequence[SourceItem]) -> dict[str, str]:
        try:
            answer = self._ask(hints.SYSTEM, hints.prompt_for(self.project, items, self.language))
        except AgentCallError:
            return {}
        return hints.parse(answer, items)

    def _check(
        self, group: Sequence[tuple[Candidate, Evidence]]
    ) -> tuple[list[check.Checked], dict[str, int]]:
        dropped: dict[str, int] = {}
        head = self.tree.head
        answer = self._ask(check.CHECK_SYSTEM, check.check_prompt(group, head))
        passed = check.read_checks(answer, group, self.tree, dropped)
        kept: list[check.Checked] = []
        for start in range(0, len(passed), check.CONFIRM_BATCH):
            part = passed[start : start + check.CONFIRM_BATCH]
            answer = self._ask(
                check.REFUTE_SYSTEM, check.refute_prompt(part, head, self.language), careful=True
            )
            part = check.read_refutations(answer, part, dropped)
            if part:
                kept += self._walk(part, dropped)
        return kept, dropped

    def _walk(self, part: Sequence[check.Checked], dropped: dict[str, int]) -> list[check.Checked]:
        if self.copied is not None:
            self.copied.result()
        try:
            answer = self._ask(check.WALK_SYSTEM, check.walk_prompt(part), files=self.files)
        except AgentCallError as exc:
            if exc.fatal:
                raise
            # It can lose its way in a large project. Reading the batch again would not help.
            answer = ""
        return check.read_refutations(answer, part, dropped)


_WORD = re.compile(r"[\w$]{3,}")


def _words(c: Candidate) -> frozenset[str]:
    return frozenset(w.casefold() for w in _WORD.findall(f"{c.title} {c.statement}"))


class _Seen:
    """Tells a new fact from a restatement of one already kept."""

    def __init__(self) -> None:
        self._kept: list[frozenset[str]] = []
        self._by_name: dict[str, list[int]] = defaultdict(list)

    def is_new(self, c: Candidate) -> bool:
        words = _words(c)
        names = {n.casefold() for n in (*c.symbols, *c.paths)}
        rivals = {n for name in names for n in self._by_name[name]}
        if any(len(words & self._kept[n]) >= 0.6 * len(words | self._kept[n]) for n in rivals):
            return False
        for name in names:
            self._by_name[name].append(len(self._kept))
        self._kept.append(words)
        return True


def _memory(row: check.Checked) -> Memory:
    c = row.candidate
    digest = hashlib.sha256(f"{c.item.ref}\0{c.quote.casefold()}".encode()).hexdigest()
    return Memory(
        id=digest[:12],
        title=c.title,
        statement=c.statement,
        why=c.why,
        kind=c.kind,
        sources=(c.item.ref,),
        quote=c.quote,
        date=c.item.date,
        paths=c.paths,
        symbols=c.symbols,
        proof=row.proof,
        search_terms=c.terms,
        gloss=row.gloss,
    )
