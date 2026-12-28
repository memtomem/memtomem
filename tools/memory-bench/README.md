# Memory benchmark (manual)

Does a coding agent finish more real work when it has a memory tool? Each run rebuilds a public
repository at a past commit, gives a headless Claude Code one task that the project really fixed
next, and grades the result with the tests that came with that fix.

This is **not a CI check**. Every run calls a real model. `tools/agent-eval/` checks that an agent
uses memtomem's tools correctly; this checks whether having them changes the outcome.

## Run

Needs `git`, `uv` and a signed-in `claude`; on Linux also `bubblewrap`. Standard library only.

```bash
# no model: the real fix must pass every task and an empty patch must fail it
python3 tools/memory-bench/bench.py run --data <data> --out runs/check --arms fix,noop

# the comparison; finished runs are kept, so the same command resumes
python3 tools/memory-bench/bench.py run --data <data> --out runs/a \
  --arms none,claude-md,auto-memory,memtomem --trials 3 --budget 20
python3 tools/memory-bench/report.py runs/a
```

`--budget` stops new runs before the total could pass it; `--run-budget` caps one run. The data
layout and the task rules are in `FORMAT.md`; `mine.py` builds the data from a GitHub repository.

## Arms

| arm | what the agent gets besides the repository |
|---|---|
| `none` | nothing; the repository's own agent files are removed (the git history still has them) |
| `claude-md` | the repository's own `CLAUDE.md` / `AGENTS.md`, as committed |
| `notes-folder` | the records as Markdown files, and one system-prompt line saying where |
| `auto-memory` | the records as Claude Code auto memory (one topic file each, newest-first index) |
| `memtomem`, `memtomem-bm25` | the records in memtomem, through its Claude Code plugin and server |
| `memtomem-foreign` | control: memtomem holding another project's records |
| `claude-mem` | the records in claude-mem 17.20.8, with its own hooks and server; needs Node and `npx` |
| `mempalace` | the records in MemPalace 3.12.1, with its own hooks and server |
| `oracle` | upper bound: only the deciding records, placed in the prompt |

Every memory arm also keeps the repository's own agent files. The *records* are the project's pull
requests, issues and maintainer comments that were public before the task's cutoff. Every tool
gets the same ones, one note per discussion (Amendment 4), through its own import path. The task's own issue and pull request are left out.

## What keeps it honest

- The workspace holds the base commit and its ancestors only. The git history stays, because a
  real agent has it; a decision that a commit message already records helps every arm.
- The agent's shell has no network, and cannot read HOME, the task data or other runs. Web tools
  are off. The user's own settings, memory and connectors are not loaded.
- Hidden tests are added after the agent has finished, in a separate copy, and run without network.
- Test files, fixtures and `conftest.py` that the agent wrote are put back before grading.
- An arm's MCP server cannot read HOME, the answers or the unpruned stores either.
- Neither the tests nor an arm's server can reach a Unix socket of the host, such as Docker's.
- Each result records the bench version, model, Claude Code version, arm revision and task hash. A
  run directory made with other settings is refused, not mixed in.
- An arm whose server did not connect is an error and is run again. It never counts as a failure.
- One task's arms run next to each other in random order, so a slow hour does not fall on one arm.

## Decision rule, fixed before the first measurement

- **Primary:** `memtomem` minus `none`, pass rate on `decision` tasks of the held-out repositories.
  The target is +5 points or more, with a 95% interval that excludes zero.
- **Guard:** on `plain` tasks the interval of the same difference must not lie below zero.
- **Also reported, whatever they show:** `memtomem` minus `claude-md` (the stricter comparison),
  every other arm, tokens, time, cost, and recent and old repositories separately.
- Changes to memtomem are chosen on the tuning repository only. The held-out repositories are run
  once, with the final version. A second run is published as a second run.
- Tasks are never dropped because of an arm's result, only when `fix` fails or `noop` passes.
- Intervals resample tasks, not runs, because trials of one task are not independent.

### Amendment 1, 2026-12-27, before any model ran on the tasks it concerns

A strict `decision` task needs a fact that is in no code, doc or commit message before the base
commit. Mining four tuning repositories found 6 of them in 406 candidate fixes (1 in 68). The 26
held-out repositories have about 815 candidates, so they would give about 12, and 12 tasks cannot
show a 5-point difference. A second class is added:

- `thread`: a maintainer settled the point in the task's own issue discussion, before the fix was
  written. The prompt is the issue as first reported, without that discussion. The cutoff is the
  time the fix PR was opened, and the discussion is one of the records.

This is the common case of work agreed in one session and done in another. It also favours any
memory tool, because the deciding record names the same problem. So `thread` and `decision` are
always reported apart, and a claim made from `thread` tasks has to say so.

### Amendment 2, 2026-12-27, before any screening run

Reading candidates to judge whether a record decides them is slow and subjective, and some tasks
that were picked that way could not be solved with the record in hand. `screen.py` replaces the
judgement for `thread` tasks with a measurement:

1. Every validated fix qualifies whose one linked issue has a maintainer's comment (80 characters
   or more, not by the reporter) from before the fix PR was opened. The prompt is the issue text as
   reported; issues edited after that comment are out.
2. Round one runs `none` and `oracle` once. A task goes on if `oracle` passes and `none` fails.
3. Round two runs both twice more. A task is selected if `oracle` passed at least 2 of 3 and `none`
   at most 1 of 3.
4. All arms, `none` and `oracle` included, are then run afresh on the selected tasks. Screening runs
   are thrown away, because a task picked for a failing `none` run looks better there than it is.

No memory tool takes part in the selection. The result describes tasks on which the discussion
matters, not all tasks: report how many candidates were screened beside it.

### Amendment 3, 2026-12-27, before any held-out task was mined

The primary comparison is judged on the held-out `thread` tasks that Amendment 2 selects, because
the held-out repositories give too few strict `decision` tasks (about 12). The target and the
interval rule stay the same. `decision` tasks are still run and reported apart. Every statement of
the result says that the tasks were selected for depending on the discussion, that the deciding
record names the same problem, and how many candidates were screened.

### Amendment 4, 2026-12-27, after the first run on seven selected tuning tasks

Until now every comment was a note of its own. In that run the search arm found an issue and its
first comment but not the last one, which held the deciding part, and no memory tool gained on
`none`. From bench version 3 on, a discussion is one note: the opening post, then each comment
under a dated heading, cut at the task's cutoff. This holds for every memory arm. `oracle` still
gets only the deciding records, so the screening is not touched.

This was changed after seeing a result, on tuning repositories, because notes about one topic
usually sit in one file. It may favour some tools over others. Results from before it are not
compared with results from after it.

### Amendment 5, 2026-12-27, before any model ran on the twelve added tuning repositories

At most 40 validated tasks of one repository are screened: the first 40 by the SHA-256 of the task
id. One repository had 153 of 427 tasks and would have decided the result. The same cap holds for
the held-out repositories.

### Amendment 6, 2026-12-28, before any model ran on a held-out task

- **Supply:** 437 validated `thread` tasks in 25 of the 26 held-out repositories (320 in 20 recent
  ones, 117 in 6 old ones, one gave none), mined by a separate agent. Whoever tuned memtomem saw
  counts only. "Recent" and "old" describe a repository, not the date of a task.
- **Prompt line:** every held-out repository gets the line that most tuning repositories had, for
  every arm: "Dependencies are installed; run tests with `python -m pytest <files>`. The full suite
  takes many minutes; run only the test files you need."
- **Version:** memtomem at commit 5cd160680 (search before changing code, up to 2,000 characters of
  each result, keyword search without an embedding model). It is not changed after this point.
- **Final run:** `none`, that version, `claude-md`, `notes-folder`, `auto-memory`, `claude-mem`,
  `mempalace` and `oracle` on the selected tasks, 5 trials each, once. `memtomem-bm25@final` minus
  `none` is the primary comparison, with the target and interval rule above.
- **Too few tasks:** with fewer than 20 selected tasks the final run does not start by itself.
- An unclear result is published as it is. No task or trial is added after seeing it.

### Amendment 7, 2026-12-28, after the held-out run and before any run it describes

Amendment 6 left out the guard: the held-out data has no `plain` tasks. It is measured on held-out
tasks that the screening did not select, which are the ordinary case: the first 100 of those 413 by
the SHA-256 of the task id, `none` and `memtomem-bm25@final`, 2 trials each, once. The guard fails
if the whole 95% interval of the difference lies below zero. The result is published either way,
and it does not change the primary comparison.

## Known limits

- The memory is made of project records, not of an agent's own past sessions.
- A `decision` task is underspecified on purpose for an arm without memory. `oracle` shows how much
  of the missing part the records can supply.
- `HOME` stays the real one, because the sign-in lives there. Reading it is denied.
- claude-mem and MemPalace run with automatic saving and their background model calls turned off, so
  they are measured on retrieval, not on what they would learn during a task.
- Wall time depends on the load of the machine. Compare arms within one batch only.
