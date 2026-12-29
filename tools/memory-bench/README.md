# Memory benchmark (manual)

Does a coding agent finish more real work when it has a memory tool? Each run rebuilds a public
repository at a past commit, gives a headless Claude Code one task that the project really fixed
next, and grades the result with the tests that came with that fix.

This is **not a CI check**. Every agent run calls a real model. `tools/agent-eval/` checks that an
agent uses memtomem's tools correctly; this checks whether having them changes the outcome.

## Run

Needs Python 3.12 or later, `git`, `uv` and a signed-in `claude`; on Linux also `bubblewrap`.
Standard library only.

```bash
# no model: the real fix must pass every task and an empty patch must fail it
python3.12 tools/memory-bench/bench.py run --data <data> --out runs/check --arms fix,noop

# a first look; finished runs are kept, so the same command resumes
python3.12 tools/memory-bench/bench.py run --data <data> --out runs/a \
  --arms none,claude-md,auto-memory,memtomem --trials 3 --budget 20
python3.12 tools/memory-bench/report.py runs/a
```

`--budget` starts no run that could take the total past it. It counts the runs of one command: a
command that resumes starts again at zero. `--run-budget` caps one run. `--data` and `--out` may
neither lie inside the bench's own folder (`MEMBENCH_ROOT`, by default `/tmp/membench`) nor contain
it. The data layout and the task rules are in `FORMAT.md`; `mine.py` builds the data from a GitHub
repository.

`run` first writes `plan.json`: every task, arm and trial it was asked for, with the settings, the
version of each arm and a digest of each task's data. The report shows a comparison only when the
results are exactly the planned ones; `--partial` shows an unfinished one.

This is the procedure of Amendments 2 and 6 with bench version 5. The held-out run itself was made
with version 4, which has no plan and no `--screening`; its results are read with that version's
code. That screening and that run had separate directories too.

```bash
python3.12 tools/memory-bench/bench.py run --data <capped> --out runs/screen \
  --arms none,oracle --screening --run-budget 0.3 --budget 22
# once per repository: names the tasks of round two
python3.12 tools/memory-bench/screen.py pick --repo <owner/name> --data <capped> --runs runs/screen
# round two: the bench.py command above with --trials 3 --tasks <those>, then per repository
python3.12 tools/memory-bench/screen.py pick --repo <owner/name> --data <capped> \
  --runs runs/screen --into <selected>
A=none,memtomem-bm25@final,claude-md,notes-folder,auto-memory,claude-mem,mempalace,oracle
python3.12 tools/memory-bench/bench.py run --data <selected> --out runs/final --arms $A \
  --variant final=<checkout of 5cd160680> --trials 5 --run-budget 0.3 --budget 30
python3.12 tools/memory-bench/report.py runs/final --baseline none claude-md
```

## Arms

| arm | what the agent gets besides the repository |
|---|---|
| `none` | nothing; the repository's own agent files are removed (the git history still has them) |
| `claude-md` | the repository's own `CLAUDE.md` / `AGENTS.md`, as committed |
| `notes-folder` | the records as Markdown files, and one system-prompt line saying where |
| `auto-memory` | the records as Claude Code auto memory (one topic file each, newest-first index) |
| `memtomem`, `memtomem-bm25` | the records in memtomem, through its Claude Code plugin and server |
| `claude-mem` | the records in claude-mem 17.20.8, with its own hooks and server; needs Node and `npx` |
| `mempalace` | the records in MemPalace 3.12.1, with its own hooks and server |
| `oracle` | upper bound: only the deciding records, placed in the prompt |

Every memory arm also keeps the repository's own agent files. The *records* are the project's pull
requests, issues and maintainer comments that were public before the task's cutoff. Every tool
gets the same ones, one note per discussion (Amendment 4), through its own import path. The task's
own pull request is always left out. Its own issue is left out too, except for `thread` tasks,
whose point is what was said there before the cutoff (Amendment 1). memtomem's redaction guard
refuses some notes, as it would for a user; those stay missing.

## What keeps it honest

- The workspace holds the base commit and its ancestors only. The git history stays, because a
  real agent has it; a decision that a commit message already records helps every arm.
- The agent's shell has no network, and cannot read HOME, the task data, the results or other runs.
  Its file tools may read its own workspace, the test environment and what its arm gives it, and
  write only in the workspace and its own temporary folder. Web tools are off. The user's own
  settings, memory and connectors are not loaded.
- Hidden tests are added after the agent has finished, in a separate copy, and run without network.
- What the agent changed in test folders, `test_*.py`, `*_test.py`, `conftest.py` and the files that
  hold pytest's options is put back before grading, for the real fix too. A fixture kept anywhere
  else is not recognized. Every grading attempt gets a fresh tree.
- An arm's MCP server cannot read HOME, the answers, the results or the unpruned stores either,
  except its own program: its interpreter and packages, and the model cache.
- Neither the tests nor an arm's MCP server can reach a Unix socket in the host's usual places,
  such as Docker's. "Known limits" says what is still open to them.
- A run that used up its budget or its time is graded on what it left. Any other bad end, and a
  session that never began, is an error for every arm: it is not scored, and the next call of the
  same command runs it again.
- Each result records the bench version, model, Claude Code version, arm revision and task hash. A
  run directory planned with other settings is refused, not mixed in.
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
   reported; issues edited after that comment are out. So are issues longer than 6,000 characters,
   a second fix of the same issue, and tests that need a name which neither the issue nor the
   discussion gives.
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

### Bench version 5, 2026-12-28, after the held-out run

Two reviews of the code found gaps that version 4 left open: an unfinished screening or experiment
was not refused, the cap of Amendment 5 was applied outside this code, pytest options written by the
agent stayed in place, a second grading attempt reused the first one's tree, and stores were named
without their text. Version 5 closes them. The held-out numbers are those of version 4 and were not
run again. Its files were checked for each gap: all 960 runs of the 24 selected tasks and all 437
screened tasks are there, with one model, one version of each arm and one state of each task's data;
the cap held in all 25 repositories; no run was graded twice or repeated after an error; and
counting every pass with changed pytest options as a failure gives 35 of 120 against 10 of 120. The
control arm `memtomem-foreign` was never used in a published comparison and is gone.

One more gap was found while the guard ran. Where `.gitattributes` does not fit a committed file,
checking the file out is enough for git to call it changed. Version 4 put that change into every
patch, which then could not be applied, so no arm could pass. None of the 24 selected tasks is
concerned, and 1 of the 100 guard tasks is. Without it the guard is +1.5 [-2.0, +5.1].

A third review found that version 4 let the agent's Read tool, which runs outside the shell's
sandbox, open other runs, the stores and the mirrors. An agent told to do so could. All 2,370
traces of the screening, the final run and the guard were searched for it: no Read went to any of
them, no shell command named them and none of their paths was shown, and one edit aimed at another
run's path was refused.

Two steps of Amendments 6 and 7 are done by hand, not by this code: not starting with fewer than 20
selected tasks, and drawing the 100 tasks of the guard.

## Result, 2026-12-28

Haiku 5.5, Claude Code 2.1.358, bench version 4, memtomem at 5cd160680. Pass rate with 95%
intervals.

**Primary comparison, met.** 24 selected held-out `thread` tasks, 5 trials, 960 runs, run once:

| arm | pass rate | minus `none` |
|---|---|---|
| `memtomem-bm25@final` | 30.0% | +20.0 [+10.8, +30.0] |
| `none` | 10.0% | |
| `claude-md` | 9.2% | -0.8 [-6.7, +5.0] |
| `notes-folder` | 9.2% | -0.8 [-7.5, +4.2] |
| `auto-memory` | 11.7% | +1.7 [-3.3, +6.7] |
| `claude-mem` | 10.8% | +0.8 [-4.2, +5.8] |
| `mempalace` | 10.8% | +0.8 [-4.2, +6.7] |
| `oracle` | 69.2% | +59.2 [+45.0, +73.3] |

`memtomem-bm25@final` minus `claude-md` is +20.8 [+12.5, +30.0].

**Guard, passed.** 100 unselected held-out tasks, 2 trials, 400 runs: 22.5% against 21.0%, +1.5
[-2.0, +5.0]. That shows no loss; it does not prove that there is none, and it is no gain either.

What has to be said with these numbers:

- The 24 tasks were selected out of 437 because the discussion decides them. On all 437, one run
  each, even the deciding records moved the pass rate only from 27% to 32%.
- The deciding record names the same problem as the task, which favours any memory tool. Strict
  `decision` tasks were not run on held-out repositories.
- claude-mem and MemPalace were connected but called in 6 and 0 of 120 runs. memtomem's
  instructions say to search before changing code, and it searched in 70% of its runs. This
  compares default behaviour, not how well each tool searches.
- memtomem used 22% fewer tokens on the 24 tasks, but the interval of that difference includes
  zero. One model was used.
- The guard was interrupted. One graded test, run on a wrong patch, grew to about 19 GB and hit
  the memory cap; the real fix passes under the same cap, so that run counts as failed. When the
  runner was killed with it, the 6 runs that ended after the first kill were set aside, whatever
  their result, and run again, as was one run killed later. The number of parallel runs changed
  from 10 to 6, so its wall times are not compared.

## Known limits

- The confinement keeps an honest agent's tools and tests from the answers by accident; it does not
  hold against code that attacks it. On Linux an arm's MCP server shares the host's network and can
  write outside its own folders. On macOS the tests and servers can reach services on localhost,
  tests can read files outside HOME, other runs included, and servers can write anywhere. The
  background worker of claude-mem is not confined at all.
- The memory is made of project records, not of an agent's own past sessions.
- A `decision` task is underspecified on purpose for an arm without memory. `oracle` shows how much
  of the missing part the records can supply.
- `HOME` stays the real one, because the sign-in lives there. Reading it is denied.
- claude-mem and MemPalace run with automatic saving and their background model calls turned off, so
  they are measured on retrieval, not on what they would learn during a task.
- Wall time depends on the load of the machine. Compare arms within one batch only.
