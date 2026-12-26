"""CLI: ``mm backfill`` — memories from the history a project already has."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import shlex
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from memtomem.cli._errors import exit_json_failure, raise_cli_error
from memtomem.cli._prompts import confirm

if TYPE_CHECKING:
    from memtomem.backfill.model import Memory
    from memtomem.backfill.pipeline import Plan
    from memtomem.backfill.repository import Repository
    from memtomem.backfill.writer import RunRecord

BACKFILL_EPILOG = """\b
Examples:
  mm backfill --dry-run        # what would be read, and roughly what it costs
  mm backfill --limit 200      # the newest 200 commits, pull requests, issues and sessions
  mm backfill --since 2026-01-01
  mm backfill status
  mm backfill undo             # take the last run back
"""

_AGENTS = {"claude": ("Claude Code", "Anthropic"), "codex": ("Codex CLI", "OpenAI")}
_SOURCE_NAMES = {
    "commit": ("commit", "commits"),
    "pull": ("pull request", "pull requests"),
    "issue": ("issue", "issues"),
    "session": ("agent session part", "agent session parts"),
}
#: Save what has arrived when this much time or this many memories have gone by.
_SAVE_SECONDS = 15.0
_SAVE_MEMORIES = 40
_OUTCOMES = {
    "added": "written",
    "replaced": "updated",
    "unchanged": "already up to date",
    "kept_edited": "left alone because you edited them",
    "removed_by_hand": "not written again because you deleted them",
    "secret": "not written because they look like they hold a secret",
    "too_long": "not written because they are too long",
    "no_source": "not written because they name no source",
    "no_proof": "not written because they cite no file of this repository",
    "empty": "not written because they are empty",
    "duplicate": "left out as duplicates",
    "not_written": "not written, see below",
}


@click.group("backfill", invoke_without_command=True, epilog=BACKFILL_EPILOG)
@click.option("--dry-run", is_flag=True, help="Show what would be read, then stop. Calls no agent.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask before starting.")
@click.option(
    "--agent",
    type=click.Choice(["auto", "claude", "codex"]),
    default="auto",
    show_default=True,
    help="The coding agent that reads the history. auto takes the first one installed.",
)
@click.option("--model", default=None, help="Model for the agent, by the agent's own name for it.")
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=None,
    help="Read only the newest N items, over all sources.",
)
@click.option(
    "--since",
    type=click.DateTime(["%Y-%m-%d"]),
    default=None,
    metavar="YYYY-MM-DD",
    help="Read nothing older than this date.",
)
@click.option(
    "--language",
    default=None,
    metavar="CODE",
    help=(
        "Also write each memory in this language (ko, ja, zh, de, ...), so it is found when "
        "you ask in it; none turns it off. Default: your locale's, if it is not English."
    ),
)
@click.option("--no-sessions", is_flag=True, help="Leave out agent sessions on this computer.")
@click.option("--no-github", is_flag=True, help="Leave out pull requests and issues.")
@click.option("--json", "as_json", is_flag=True, help="Print the result as one JSON object.")
@click.pass_context
def backfill(
    ctx: click.Context,
    dry_run: bool,
    yes: bool,
    agent: str,
    model: str | None,
    limit: int | None,
    since: datetime | None,
    language: str | None,
    no_sessions: bool,
    no_github: bool,
    as_json: bool,
) -> None:
    """Fill memory from this repository's history.

    Your own coding agent (Claude Code or Codex CLI) reads the commits, pull requests, issues
    and past agent sessions of the Git repository you are in, and writes down decisions,
    rules and traps with their sources. Each one is checked against the current code.

    You see what will be read and are asked once before anything is sent. The memories are
    Markdown files in .memtomem/memories.local/backfill/, which Git ignores. A later run reads
    only what is new, and never changes a memory you edited.

    Memories are saved while the run goes on, newest history first. Stop it with Ctrl-C at any
    time: what is saved stays, and the next run goes on from there.
    """
    if ctx.invoked_subcommand is not None:
        given = [
            parameter.opts[0]
            for parameter in backfill.params
            if parameter.name
            and ctx.get_parameter_source(parameter.name) is click.core.ParameterSource.COMMANDLINE
        ]
        if given:
            # ``mm backfill --dry-run undo`` must not undo anything.
            raise click.UsageError(
                f"{given[0]} belongs to mm backfill itself, not to {ctx.invoked_subcommand}."
            )
        return
    from memtomem.backfill.pipeline import BackfillOptions

    options = BackfillOptions(
        agent=agent,
        model=model,
        limit=limit,
        since=f"{since:%Y-%m-%d}" if since else None,
        sessions=not no_sessions,
        github=not no_github,
        language=_language(language),
    )
    with _reported(as_json):
        _run(ctx, options, dry_run=dry_run, yes=yes, as_json=as_json)


def _language(given: str | None) -> str:
    """The name of the language to add, or empty for none."""
    from memtomem.backfill.language import LANGUAGES, language_name, person_language

    if given is None:
        return person_language()
    if given.strip().lower() in ("none", "en", "english"):
        return ""
    name = language_name(given.strip())
    if name is None:
        known = ", ".join(LANGUAGES)
        raise click.BadParameter(
            f"{given!r} is not one of: none, {known}.", param_hint="--language"
        )
    return name


@backfill.command("status")
@click.option("--json", "as_json", is_flag=True, help="Print the runs as one JSON object.")
def status(as_json: bool) -> None:
    """List this project's backfill runs and what is left of each."""
    from memtomem.backfill import writer

    with _reported(as_json):
        project = _repository().project
        states = writer.run_states(project)
        running = writer.is_running(project)
        if as_json:
            rows = [
                {
                    "id": run.id,
                    "status": run.status,
                    "running": running and run.status == "writing",
                    "created_at": run.created_at,
                    "agent": run.agent,
                    "head": run.head,
                    "written": len(run.memories),
                    "untouched": state.untouched,
                    "edited": state.edited,
                    "replaced_later": state.replaced_later,
                    "gone": state.gone,
                    "sources_read": len(run.processed_refs),
                }
                for run, state in states
            ]
            click.echo(json.dumps({"ok": True, "project": str(project), "runs": rows}))
            return
        if not states:
            click.echo("No backfill runs in this project yet. `mm backfill --dry-run` shows one.")
            return
        for run, state in states:
            click.echo(
                f"{run.id}  {run.created_at[:16].replace('T', ' ')} UTC  {_label(run, running)}"
            )
            parts = [_count(len(run.memories), "memory", "memories")]
            if run.status == "undone":
                if state.edited:
                    parts.append(f"kept the {len(state.edited)} you edited")
                click.echo(f"  {', '.join(parts)}")
                continue
            if state.edited or state.replaced_later or state.gone:
                parts.append(f"{state.untouched} unchanged")
            if state.edited:
                parts.append(f"{len(state.edited)} edited by you")
            if state.replaced_later:
                parts.append(f"{state.replaced_later} updated by a later run")
            if state.gone:
                parts.append(f"{state.gone} no longer there")
            parts.append(f"{len(run.processed_refs)} sources read")
            click.echo(f"  {', '.join(parts)}")
        click.echo(f"Files: {_files_shown(project)}")


@backfill.command("undo")
@click.argument("run_id", metavar="[RUN]", required=False)
@click.option("--yes", "-y", is_flag=True, help="Do not ask first.")
@click.option("--json", "as_json", is_flag=True, help="Print the result as one JSON object.")
def undo(run_id: str | None, yes: bool, as_json: bool) -> None:
    """Take a run back: the last one, or RUN from `mm backfill status`.

    Removes the memories that run wrote, from the files and from the index. Memories you
    edited stay. The next mm backfill reads that run's sources again.
    """
    from memtomem.backfill import writer

    with _reported(as_json):
        project = _repository().project
        run = writer.pick_run(writer.load_runs(project), run_id)
        state = next(s for r, s in writer.run_states(project) if r.id == run.id)
        if not yes:
            edited = f" {len(state.edited)} you edited will stay." if state.edited else ""
            text = (
                f"Remove {_count(state.untouched, 'memory', 'memories')} of run {run.id}?{edited}"
            )
            if not confirm(text, default=False, err=as_json):
                raise click.Abort()
        with writer.run_lock(project):
            result = asyncio.run(_undo(project, run.id))
        if as_json:
            click.echo(json.dumps({"ok": not result.errors, **asdict(result)}))
        else:
            click.echo(f"Removed {_count(result.removed, 'memory', 'memories')} of run {run.id}.")
            if result.restored:
                click.echo(f"Put back {result.restored} that this run had updated.")
            if result.replaced_later:
                click.echo(f"Left {result.replaced_later} that a later run has updated since.")
            if result.kept:
                click.echo(f"Kept {len(result.kept)} that you edited:")
                for row in result.kept:
                    click.echo(f"  {row}")
            for error in result.errors:
                click.secho(f"Problem: {error}", fg="yellow", err=True)
        if result.errors:
            raise click.exceptions.Exit(1)


async def _undo(project: Path, run_id: str) -> Any:
    from memtomem.backfill import writer
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        with _quiet_index_log():
            return await writer.undo_run(comp, project, run_id)


@contextlib.contextmanager
def _quiet_index_log() -> Iterator[None]:
    """Hold back the engine's line for every file: a run writes dozens. Warnings still show."""
    engine = logging.getLogger("memtomem.indexing.engine")
    level = engine.level
    engine.setLevel(logging.WARNING)
    try:
        yield
    finally:
        engine.setLevel(level)


@contextlib.contextmanager
def _reported(as_json: bool) -> Iterator[None]:
    """Turn a failure into the message or JSON object that ``mm`` commands end with."""
    from memtomem.backfill.agents import AgentCallError
    from memtomem.backfill.writer import BackfillWriteError

    try:
        try:
            yield
        except (AgentCallError, BackfillWriteError) as exc:
            raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        if as_json:
            exit_json_failure(exc, shape="ok")
        raise_cli_error(exc)


# ── The run ───────────────────────────────────────────────────────────


def _run(ctx: click.Context, options: Any, *, dry_run: bool, yes: bool, as_json: bool) -> None:
    from memtomem.backfill import pipeline, writer
    from memtomem.cli import _bootstrap
    from memtomem.errors import ConfigError

    repo = _repository()
    known = writer.known_refs(repo.project)
    say = _printer(as_json)
    say("Looking at what this repository has...")
    try:
        plan = pipeline.plan(repo.top, options, known)
    except ConfigError as exc:
        # No agent installed. The hint for this class would send them to config.json.
        raise click.ClickException(str(exc)) from exc
    has_store = _bootstrap._CONFIG_PATH.exists()
    if as_json and dry_run:
        click.echo(json.dumps({"ok": True, "dry_run": True, **_plan_payload(plan, repo, known)}))
        return
    if not sum(plan.sources.values()):
        if as_json:
            payload = {"ok": True, "run": None, **_plan_payload(plan, repo, known)}
            click.echo(json.dumps(payload))
        else:
            say(_nothing_to_read(options, known))
        return
    _describe(plan, options, repo, known, has_store, say)
    if dry_run:
        say("\nDry run: nothing was sent or written.")
        return
    _refuse_unusable_tier(repo.project)
    if not yes and not confirm("\nStart?", default=False, err=as_json):
        raise click.Abort()

    say("")
    _set_up(ctx, repo.project, has_store, say)
    with writer.run_lock(repo.project), _open_store() as (loop, comp):
        writer.check_target(comp, repo.project)
        saver = _Saver(loop, comp, repo, plan, options, err=as_json)
        ended = saver.run(options, known)
    if as_json:
        click.echo(json.dumps(_result_payload(ended, repo)))
    else:
        _show_result(ended, repo, say)
    if ended.stopped == _BY_PERSON:
        raise click.exceptions.Exit(130)
    if not ended.ok:
        raise click.exceptions.Exit(1)


@contextlib.contextmanager
def _open_store() -> Iterator[tuple[asyncio.Runner, Any]]:
    """The store, open for the whole run, and the loop its calls go through.

    Opened before the agent starts: its work is not to be lost to a locked database.
    """
    from memtomem.cli._bootstrap import cli_components

    with asyncio.Runner() as loop:
        store = cli_components()
        comp = loop.run(store.__aenter__())
        try:
            with _quiet_index_log():
                yield loop, comp
        finally:
            loop.run(store.__aexit__(None, None, None))


_BY_PERSON = "you stopped it"


@dataclass
class _Ended:
    """How a run ended, for the last screen or the JSON object."""

    record: RunRecord
    memories: list[Memory]
    unread: int
    """Planned sources that the next run still has to read."""
    stopped: str = ""
    """Why it did not read everything, in words that follow "because"."""

    @property
    def ok(self) -> bool:
        return not self.stopped and not self.unread and not self.record.errors


class _Saver:
    """Runs the pipeline and saves memories while it is still reading."""

    def __init__(
        self, loop: asyncio.Runner, comp: Any, repo: Repository, plan: Plan, options: Any,
        *, err: bool,
    ) -> None:  # fmt: skip
        from memtomem.backfill import writer
        from memtomem.backfill.agents import make_runner

        self._loop = loop
        self._repo = repo
        self._plan = plan
        self._progress = _Progress(err=err)
        self._agent = _Agent(make_runner(plan.agent, options.model))
        # The first file of each source stands in for the memory it may give.
        paths = [item.files[0] for item in plan.items if item.files]
        self._writer = writer.RunWriter(
            comp,
            repo.project,
            _head(repo.top),
            agent=plan.agent,
            model=options.model,
            paths=paths,
            items=plan.items,
        )
        self._new: list[Memory] = []
        self._refs: set[str] = set()
        self._all: list[Memory] = []
        self._last = float("-inf")
        self._saving = False
        self._interrupted = False

    def run(self, options: Any, known: frozenset[str]) -> _Ended:
        from memtomem.backfill import pipeline
        from memtomem.backfill.agents import AgentCallError
        from memtomem.backfill.model import RunReport

        # Stands in the record until the pipeline gives its own.
        report = RunReport(head=self._writer.record.head, sources=dict(self._plan.sources))
        stopped = ""
        with self._ctrl_c():
            try:
                _, report, _ = pipeline.run(
                    self._repo.top, options, self._on_progress, known,
                    runner=self._agent, prepared=self._plan, on_memories=self._on_memories,
                    on_hints=self._writer.add_hints,
                )  # fmt: skip
            except KeyboardInterrupt:
                stopped = _BY_PERSON
            except AgentCallError as exc:
                if not self._refs and not self._writer.record.processed_refs:
                    self._progress.close()
                    self._writer.abandon()
                    raise  # Nothing came of it, so there is nothing to tell but the error.
                stopped = str(exc)
            except Exception as exc:
                # A defect must not cost what is already paid for. It is saved, then reported.
                self._finish(report, "of an error")
                self._progress.close()
                kept = _count(self._writer.saved, "memory", "memories")
                click.echo(f"{kept} saved before the run failed.", err=True)
                raise exc
            return self._finish(report, stopped)

    def _finish(self, report: Any, stopped: str) -> _Ended:
        try:
            self._save()
        except KeyboardInterrupt:
            stopped = _BY_PERSON
        self._progress.close()
        record = self._writer.record
        # Also counts batches that failed for good while others went on.
        planned = {item.ref for item in self._plan.items}
        unread = len(planned.difference(record.processed_refs))
        if not unread:
            stopped = ""  # Ctrl-C came too late to stop anything.
        elif not stopped:
            stopped = self._agent.last_error or "some calls to the agent failed"
        if stopped == _BY_PERSON:
            report.kept = self._writer.saved
        self._writer.finish(report, complete=not unread)
        return _Ended(record, self._all, unread, stopped)

    def _on_progress(self, _stage: str, done: int, total: int) -> None:
        self._progress(done, total, self._writer.saved)

    def _on_memories(self, memories: list[Memory], refs: frozenset[str]) -> None:
        self._new += memories
        self._refs |= refs
        waited = time.monotonic() - self._last
        if waited < _SAVE_SECONDS and len(self._new) < _SAVE_MEMORIES:
            return
        first = not self._writer.saved
        self._save()
        if first and self._writer.saved:
            self._progress.first_ready(self._writer.saved, _example_search(self._all))

    def _save(self) -> None:
        if not self._refs:
            return
        self._saving = True
        try:
            self._loop.run(self._writer.save(self._new, self._refs))
        finally:
            self._saving = False
        self._all += self._new
        self._new, self._refs = [], set()
        self._last = time.monotonic()
        if self._interrupted:
            self._interrupted = False
            raise KeyboardInterrupt

    @contextlib.contextmanager
    def _ctrl_c(self) -> Iterator[None]:
        """Ctrl-C stops the agent at once but lets a save that is under way end."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return

        def stop(_signal: int, _frame: object) -> None:
            again = self._agent.stopped
            self._agent.stopped = True
            if not again:
                self._progress.close()
                click.echo("Stopping, and saving what is ready...", err=True)
                if self._saving:
                    self._interrupted = True
                    return
            raise KeyboardInterrupt

        before = signal.signal(signal.SIGINT, stop)
        try:
            yield
        finally:
            signal.signal(signal.SIGINT, before)


class _Agent:
    """The agent, able to be stopped and to say what went wrong last.

    The pipeline goes on past a failed call and counts it; the person needs the reason.
    """

    def __init__(self, runner: Any) -> None:
        self.name = runner.name
        self.last_error = ""
        self.stopped = False
        self._runner = runner

    def ask(self, system: str, prompt: str, **options: Any) -> Any:
        from memtomem.backfill.agents import AgentCallError

        if self.stopped:
            raise AgentCallError("stopped", fatal=True)
        try:
            return self._runner.ask(system, prompt, **options)
        except AgentCallError as exc:
            # Ctrl-C can end the agent's process a moment before our handler has run.
            time.sleep(0.2)
            if self.stopped:
                # Ctrl-C reached the agent's process too. Not worth a second try.
                raise AgentCallError("stopped", fatal=True) from exc
            self.last_error = str(exc)
            raise


# ── Before the run ────────────────────────────────────────────────────


def _repository() -> Repository:
    from memtomem.backfill.repository import find_repository
    from memtomem.backfill.tree import HistoryError, git

    if shutil.which("git") is None:
        raise click.ClickException("mm backfill reads Git history, and git is not on PATH.")
    repo = find_repository(Path.cwd())
    if repo is None:
        raise click.ClickException(
            "mm backfill reads a project's Git history, and this directory is not in a Git "
            "working tree. Change to your project and run it there."
        )
    try:
        git(repo.top, "rev-parse", "--verify", "--quiet", "HEAD")
    except HistoryError as exc:
        raise click.ClickException(
            "this repository has no commits yet, so there is no history."
        ) from exc
    return repo


def _head(top: Path) -> str:
    """The commit the memories are checked against, read after the person has said yes."""
    from memtomem.backfill.tree import git

    return git(top, "rev-parse", "HEAD").decode().strip()


def _refuse_unusable_tier(project: Path) -> None:
    """What ``mm mem init`` would refuse, said before the question instead of after it."""
    from memtomem.cli.mem_cmd import _inspect_init

    with contextlib.chdir(project):
        refusal = _inspect_init("project_local", needs_confirmation=False).refusal
    if refusal is not None:
        raise click.ClickException(refusal.message)


def _set_up(ctx: click.Context, project: Path, has_store: bool, say: Callable[[str], None]) -> None:
    """Create the store and register the project's local tier, as the person just agreed to.

    Both go through the commands that do it on their own, so their checks apply here too.
    """
    from memtomem.cli.init_cmd import init
    from memtomem.cli.mem_cmd import init_cmd
    from memtomem.config import project_memory_dir_registered
    from memtomem.memory_scope import resolve_project_tier_write_dir

    if not has_store:
        _quietly(ctx, init, non_interactive=True, preset="minimal")
        say("Set up memtomem with keyword search. `mm init` changes that later.")
    tier = resolve_project_tier_write_dir("project_local", project)
    if tier.is_dir() and project_memory_dir_registered(tier):
        return
    with contextlib.chdir(project):
        _quietly(ctx, init_cmd, scope="project_local")
    say("Set up .memtomem/memories.local/ in this project for its private memories.")


def _quietly(ctx: click.Context, command: click.Command, **options: Any) -> None:
    """Run another command without its output, which speaks of steps nobody asked for here.

    A failure still ends this command, with that command's message.
    """
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        ctx.invoke(command, **options)


# ── What the person sees ──────────────────────────────────────────────


def _printer(as_json: bool) -> Callable[[str], None]:
    def say(text: str) -> None:
        click.echo(text, err=as_json)

    return say


def _count(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _rough(n: int) -> str:
    """Two figures are all an estimate has."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} million"
    return f"{round(n, 2 - len(str(n))):,}" if n >= 100 else str(n)


def _sources_shown(sources: dict[str, int]) -> str:
    shown = [
        _count(n, *_SOURCE_NAMES.get(kind, (kind, f"{kind}s"))) for kind, n in sources.items() if n
    ]
    return ", ".join(shown)


def _files(project: Path) -> Path:
    return project / ".memtomem" / "memories.local" / "backfill"


def _files_shown(project: Path) -> str:
    """Short where it can be: from the project's top the full path says nothing more."""
    files, here = _files(project), Path.cwd().resolve()
    return f"{files.relative_to(here) if files.is_relative_to(here) else files}{os.sep}"


def _label(run: RunRecord, running: bool) -> str:
    if run.status == "writing":
        return "running" if running else "cut off"
    return "stopped early" if run.status == "stopped" else run.status


def _nothing_to_read(options: Any, known: frozenset[str]) -> str:
    if not known:
        return "Found no history to read here."
    asked = []
    if options.limit:
        asked.append(f"--limit {options.limit}")
    if options.since:
        asked.append(f"--since {options.since}")
    if asked:
        return f"Nothing new to read within {' '.join(asked)}. Older history may be left."
    return "Nothing new to read: earlier runs have read all of it."


def _describe(
    plan: Plan,
    options: Any,
    repo: Repository,
    known: frozenset[str],
    has_store: bool,
    say: Callable[[str], None],
) -> None:
    from memtomem.backfill.agents import make_runner
    from memtomem.cli.context_cmd import gitignore_marker_state

    agent, provider = _AGENTS.get(plan.agent, (plan.agent, "its provider"))
    runner = make_runner(plan.agent, options.model)
    first, last = getattr(runner, "model", None), getattr(runner, "careful_model", None)
    model = f", model {first}" if first else ""
    if last and last != first:
        model = f"; {first} reads, {last} does the last check"
    new = "new since the last run: " if known else ""
    say("")
    say(f"  To read    {new}{_sources_shown(plan.sources)}")
    say(
        f"  Read by    {agent} (`{plan.agent}`{model}), about {_count(plan.calls, 'call', 'calls')}"
    )
    say(f"  Cost       about {_rough(plan.tokens)} tokens of your {agent} plan or key")
    say(f"  Time       about {_count(max(1, round(plan.minutes)), 'minute', 'minutes')}")
    say(f"  Goes to    {_files_shown(repo.project)}")
    if options.language:
        say(f"  Language   each memory is also written in {options.language}")
    say("")
    say(
        f"  The text of these, with secrets masked, and files of the current commit that the "
        f"agent\n  reads to check them go to the model provider your `{plan.agent}` is signed in "
        f"to (normally\n  {provider}). memtomem keeps the resulting memories, not the text."
    )
    if not has_store:
        say(
            "  memtomem is not set up yet, so this also creates ~/.memtomem and ~/memories\n"
            "  (keyword search, no model download)."
        )
    if gitignore_marker_state(repo.project) != "present":
        say("  It adds .memtomem/*.local/ to this project's .gitignore, so Git leaves them out.")


class _Progress:
    """One line that counts up on a terminal, a line for every quarter elsewhere."""

    def __init__(self, *, err: bool) -> None:
        self._err = err
        self._live = (sys.stderr if err else sys.stdout).isatty()
        self._shown = ""
        self._quarter = -1
        self._started = time.monotonic()

    def __call__(self, done: int, total: int, saved: int) -> None:
        if not total:
            return
        minutes, seconds = divmod(int(time.monotonic() - self._started), 60)
        ready = f", {_count(saved, 'memory', 'memories')} ready" if saved else ""
        line = f"Read and checked {done} of {_count(total, 'part', 'parts')}{ready}"
        line += f" ({minutes}:{seconds:02d})"
        if self._live:
            click.echo(f"\r{line.ljust(len(self._shown))}", nl=False, err=self._err)
            self._shown = line
        elif (quarter := 4 * done // total) > self._quarter:
            self._quarter = quarter
            click.echo(line, err=self._err)

    def first_ready(self, saved: int, command: str) -> None:
        self.close()
        ready = "memory is" if saved == 1 else f"{saved} memories are"
        click.echo(
            f"The first {ready} ready. You need not wait: in another terminal, in this "
            f"project, try\n  {command}",
            err=self._err,
        )

    def close(self) -> None:
        if self._shown:
            click.echo(err=self._err)
            self._shown = ""


def _show_result(ended: _Ended, repo: Repository, say: Callable[[str], None]) -> None:
    from memtomem.backfill.writer import memory_id

    record = ended.record
    say("")
    if ended.stopped:
        read = _count(len(record.processed_refs), "source", "sources")
        because = f" because {ended.stopped}" if ended.stopped == _BY_PERSON else ""
        say(f"The run ended early{because}. {read} read, {ended.unread:,} left.")
        if not because:
            say(f"The last problem was: {ended.stopped}")
        say("What is saved stays. `mm backfill` with the same options reads the rest.\n")
    if not record.outcome:
        say("Nothing worth keeping was found in what was read.")
    for reason, count in sorted(record.outcome.items(), key=lambda r: list(_OUTCOMES).index(r[0])):
        say(f"{_count(count, 'memory', 'memories')} {_OUTCOMES[reason]}")
    if (failed := record.report["candidates"] - record.report["kept"]) > 0 and not ended.stopped:
        findings = _count(failed, "other finding was", "other findings were")
        say(f"{findings} left out: repeated, trivial, or not borne out by source and code")
    written = [m for m in ended.memories if memory_id(m) in record.memories]
    if written:
        say("\nFor example:")
        for memory in _examples(written):
            say(f"\n  {click.style(' '.join(memory.title.split()), bold=True)}")
            say(f"  {' '.join(memory.statement.split())}")
            say(f"  from {', '.join(memory.sources[:3])}, {memory.date}")
        say(f"\nFind it again:  {_example_search(written)}")
        say(f"Read or edit:   {_files_shown(repo.project)}")
        say(f"Take it back:   mm backfill undo {record.id}")
    for error in record.errors:
        click.secho(f"Problem: {error}", fg="yellow", err=True)


def _example_search(memories: list[Memory]) -> str:
    return f"mm search {shlex.quote(' '.join(_examples(memories)[0].title.split()))}"


def _examples(written: list[Memory]) -> list[Memory]:
    """Three to look at, of different kinds where there are, those with a reason first."""
    ranked = sorted(written, key=lambda m: not m.why)
    first_of_kind = {m.kind: m for m in reversed(ranked)}
    chosen = sorted(first_of_kind.values(), key=ranked.index)[:3]
    return chosen + [m for m in ranked if m not in chosen][: 3 - len(chosen)]


def _plan_payload(plan: Plan, repo: Repository, known: frozenset[str]) -> dict[str, Any]:
    return {
        "project": str(repo.project),
        "agent": plan.agent,
        "sources": dict(plan.sources),
        "already_read": len(known),
        "calls": plan.calls,
        "tokens_estimate": plan.tokens,
        "minutes_estimate": round(plan.minutes, 1),
    }


def _result_payload(ended: _Ended, repo: Repository) -> dict[str, Any]:
    record = ended.record
    return {
        "ok": ended.ok,
        "run": record.id,
        "status": record.status,
        "stopped": ended.stopped or None,
        "unread": ended.unread,
        "project": str(repo.project),
        "directory": str(_files(repo.project)),
        "agent": record.agent,
        "outcome": record.outcome,
        "files": sorted(record.files),
        "errors": record.errors,
        "report": record.report,
    }
