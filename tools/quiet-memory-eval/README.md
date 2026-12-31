# Quiet memory: evaluation data and scorer

Measures whether an opt-in memory shows the earlier change that matters while a real issue is
being fixed, and stays silent on questions that have nothing to do with the repository.

- `build.py` builds the sets from public GitHub history and public question datasets.
- `replay.py` replays a set against `bin/quiet_memory.py` and writes totals as JSON.

The data is not committed. Under `~/.local/share/`:

- tuning set A: `memtomem-quiet-memory/{tune,tune-labels}/`
- tuning set B: `memtomem-quiet-memory/{tune-b,tune-b-labels}/`, the first final set, used up by one
  run on 2026-12-27
- final set 2: `memtomem-quiet-memory-sealed-2/`

## Run

```bash
D=~/.local/share/memtomem-quiet-memory
AB="$D/tune $D/tune-labels $D/tune-b $D/tune-b-labels"
python tools/quiet-memory-eval/replay.py $AB --edit-view all --out tune.json --dump misses.jsonl
python tools/quiet-memory-eval/replay.py $AB --edit-view all --baseline keyword --out keyword.json
python tools/quiet-memory-eval/replay.py $D/tune $D/tune-labels --out a.json    # one set alone

# Final set 2: only the scoring agent runs this. It prints totals only and refuses --dump.
S=~/.local/share/memtomem-quiet-memory-sealed-2
python tools/quiet-memory-eval/replay.py $S $S/labels --edit-view all --out final.json
```

Several `SET LABELS` pairs score as one. Each repository is asked the unrelated questions of its own
set.

`--product PATH` scores another copy of the product, `--jobs N` sets the worker count (6), and
`--questions N` asks only the first N unrelated questions, for a quick look while tuning.
`build.py hash DIR` prints the content hash of a set.

## Events and views

The recorded edits are the finished fix, so their new text contains the answer. Each view decides
what the events after the prompt show the product:

| view | events of a task |
| --- | --- |
| `prompt` | the issue text only |
| `path` | the prompt, then each edited file once, path only: "the agent opened the right file" |
| `old` | the prompt, then every edit with its path and the text being replaced |
| `work` | the prompt, then for each edited file one read (path only) and its edits as in `old` |
| `full` | the prompt, then every edit with path, old text and new text |

`old` is the default and the headline for the 70% target, the same measure as in the first final
run. `work` is reported beside it, with the stray reads below. Claude Code reads a file before it
edits it, so `work` is closer to a real session, but it is also much easier: showing the 3 newest
commits that touched the file scores 84% on tuning sets A and B, and shows something at 95% of stray
reads. A `work` rate therefore says little without the stray rate and the notes per task. A file the
fix creates cannot be read first and gets no read event.

`--edit-view all` reports all five views from one capture per repository: each view asks the same
store at the same moments with its own `seen`. The top level of the JSON is the headline view, and
`views` holds every view of the run. Unrelated questions, stray reads and capture do not depend on
the view.

A read is `recall(store, prompt=..., read={"path": ...}, seen=...)`. A product whose `recall` takes
no `read` argument is scored as silent at every read.

`stray` measures the noise of the read event: for each task, up to 3 files the fix leaves alone, in
the folders it does touch, chosen by a fixed hash from the files that earlier commits changed. They
are read after the prompt, apart from every view, so they change no other number. A file that was
since deleted can be among them.

Every read and edit event also passes the issue text as `prompt`, which stands for what the hook
keeps of a prompt: the ids and weights of the notes it pointed at, not its words. A product may
ignore it. The replay calls `recall` directly, so it also looks up prompts that the hook would
refuse because they are too long or seem to hold a secret.

## The sets

Built 2026-12-27, from GitHub as it stood that day.

| | tuning A | tuning B | final set 2 |
| --- | --- | --- | --- |
| repositories (one per owner, no owner in two sets) | 15 | 14 | 32 |
| tasks, each with at least one needed commit | 261 | 270 | 302 |
| commits | 46,091 | 36,863 | 94,204 |
| commits per repository (min / median / max) | 1,321 / 2,578 / 5,604 | 1,503 / 2,500 / 5,582 | 1,069 / 2,500 / 7,295 |
| commits between needed change and task (p10 / median / p90) | 5 / 64 / 770 | 3 / 66 / 614 | 4 / 60 / 567 |
| unrelated questions, general + coding | 400 + 400 | 400 + 400 | 400 + 400 |

Content hashes (`build.py hash`):

- A, events and questions `26318418cae5464d569b4419c91fd02ba03a5316f5fcc08d2799799d59485f34`
- A, labels `2e6930dab17efaddf27fe74f395fe513f9e592fe2b1bcda555abbfaff221703b`
- B, events and questions `b1ad79233deef7303053a6c25ac99e94a9c24d082be08bdc548d29eb7f22df2a`
- B, labels `65b10275040e267b3b39543aafd5ff3a9bca32a7113c2b61ea460915ff153731`
- final set 2, labels included `453084dae6bdf89c46239e45f07f512d1436dd9dacaeedd8147b544aeb9ee50c`

**Final set 2 is frozen as of 2026-12-27 at the hash above.** No product and no baseline has been
scored on it. Its repository names appear only inside its sealed folder.

B was the first final set. It was frozen on 2026-12-27 and scored once that day with a product
frozen before the run; `old` reached 67.0% against the target of 70%. It has been tuning data since
then. Below, "tuning" and "final" are A and B as they were called when they were built.

Before B was frozen, both sets were rebuilt once by the same code, after an outside review and
before any product was scored on B:

- Evidence in an issue labels only that issue. A PR that closes several issues used to pool it.
- The last edit of an issue body needs the same 10-minute lead as its creation.
- The line budget of a commit counts added and removed lines together.

Tuning went from 16 repositories and 269 tasks to 15 and 261 (12 tasks left, 4 came in; one
repository fell below 8 tasks). The final set went from 271 tasks to 270 (2 left, 1 came in). A few
unrelated questions changed with the repository names they are checked against. The final set had
been replayed once with the keyword baseline, to check that it loads; those totals were deleted
unread.

Each labels folder has a `manifest.json` with the revision, window and counts per repository.

### How repositories were chosen

The rule was written down before any repository was mined.

1. Pool: for each of 15 languages, the 100 most-starred repositories in `stars:1000..5000` and in
   `stars:5001..60000`; not archived, not a fork, under 300 MB, pushed in the last 30 days (2,715).
2. Citing: at least 40 merged PRs since 2023-12-27 that match "regression from", "introduced in",
   "introduced by", "follow-up to", "caused by" or "broken by". Repositories with 100 or more issues
   in Chinese, Japanese or Korean form their own group and need 10. One repository per owner.
3. Set: SHA-256 of the lowercased owner, even is tuning and odd is final.
4. Order: SHA-256 of `quiet-memory:owner/name`, round-robin over languages.
5. Accept a repository with 8 or more tasks and keep at most 30, chosen by hash. Stop at 14
   repositories and 240 tasks.

Amended once, after 29 repositories had been tried and before any product or baseline had been
scored: the order holds only repositories with 40 or more citing PRs or issues that GitHub links to
each other, because most of those tried had almost no fix with a linked issue.

Final set 2 follows the same rule and the same pool, with these differences, written down before any
of its repositories was mined for it:

- No owner from A or B, nor `memtomem`, `thedotmack` or `oven-sh`, which took part in other runs.
- Every remaining candidate goes to this one set. Candidates that were tried for A or B and had
  fewer than 8 tasks are included; no product was ever scored on them.
- Accept a repository with 5 or more tasks and keep at most 15. Stop at 25 repositories and 300
  tasks. The interval depends mostly on the number of repositories, so more of them with fewer tasks
  each narrow it.

### Events

- Commits: every non-merge commit that landed on the default branch in the window (since
  2023-12-27, at most 2,500 landings). A branch commit is dated when it landed, so a fix never
  enters the store before its own task.
- Diffs are cut to 400 lines per file and side, 4,000 per commit (added plus removed) and 500
  characters per line. Lock
  files, minified and vendored files keep their path without lines.
- Tasks: the issue closed by a merged PR. The prompt is the title and body a human wrote, and last
  edited, at least 10 minutes before the PR was opened. PR and issue numbers, SHAs, links to them,
  and the titles of the needed change and of the fix are cut out.
- Edits: every hunk of the fix, in diff order, with 3 context lines. Fixes over 60 hunks are
  dropped.

### Labels

A label is a link a human wrote in the fix's PR, its commit messages, the issue, or the issue's
first 30 comments: "regression from #N", "introduced in #N", "caused by", "broken by", "follow-up
to", "reverts", "missed in", `Fixes: <sha>`, "#N introduced ...", with Chinese, Japanese and Korean
forms. The reference must resolve to a merged PR or commit that landed in the window before the
task. What an issue says labels only that issue; what the PR and its commits say labels the first
closed issue that qualifies. Bot authors, releases, dependency bumps and backports are dropped, as
are negated phrases and changes of more than 5 commits. Neither blame nor file overlap is used.

Audit: 40 tuning labels drawn at random were read by Claude, the agent that built the set, not by a
person. Knowing the earlier change would clearly help in 37, arguably in 2, and not in 1 (the
comment credited the fix with also repairing something unrelated to the issue). This was done before
the rebuild; the 2 arguable ones were in the repository that left, the other 38 are unchanged.

The same reading of 40 random labels of final set 2: the earlier change would clearly help in 37 and
arguably in 3.

### Unrelated questions

| kind | source | license |
| --- | --- | --- |
| general | ten Stack Exchange sites (cooking, travel, money, ...) | CC BY-SA 4.0 |
| general | TyDi QA, Korean and Japanese | Apache-2.0 |
| general, coding | WildChat-1M first messages, six languages | ODC-BY 1.0 |
| coding | Stack Overflow in English, Japanese, Russian, Spanish, Portuguese | CC BY-SA 4.0 |

Source and license are on every row. A question is dropped when it contains the name or owner of any
repository in either set, or a part of one of 5 letters or more, compared without case. WildChat
rows are split into general and coding by keyword, so a few "coding" rows are not: in Korean the
word for code also means a musical chord. Final set 2 uses later pages, the train split of TyDi, and
also WildChat-4.8M (ODC-BY 1.0) for Korean. It repeats no question of A or B.

## What the scorer reports

- Needed memory, at the prompt alone and over the whole task. A task is a hit when any one of its
  needed commits is surfaced. `seen` starts empty for each task.
- `tasks_with_no_needed_commit_captured` counts capture misses. `whole_task_when_captured` is the
  rate over the rest.
- The same rates for tasks before 2026 and from 2026 on. The two groups come from different mixes of
  repositories, so a difference between them is not the effect of age alone.
- `events` splits each view by prompt, read and edit: how often one shows something, how long that
  is, and in how many tasks it was the first to help.
- Unrelated: every question of a set is asked against the full store of every repository in it. The
  worst repository and the number of repositories over 2% are given overall and for each kind.
- 95% intervals resample whole repositories; for questions, repositories and questions together.
  A bootstrap cannot see past zero events, so a Wilson interval stands beside it. It is about
  another quantity: the share of distinct questions interrupted in at least one repository. That
  share is never below the interruption rate.
- Characters are what the model reads: the product's own `render`, with frame, bullets and labels.
  The baseline gets a one-line frame and one bullet per result.
- The share of surfaced memories that are labelled is a lower bound on precision: most useful
  memories carry no label.
- `surfaced_per_task` is the number of notes shown per task.
- `--baseline keyword` is SQLite FTS5 BM25 over raw commit messages: the best 3 not shown yet in the
  task, no threshold. It stands in for how 0.8.0 behaves; it is not 0.8.0. At the prompt it searches
  the issue text. At an edit it gets what the product gets and searches the first 200 different
  words of path, old text, new text (as far as the view shows them) and then the issue text. At a
  read it returns the 3 newest commits that touched the file and are not shown yet.
  0.8.0 searches at the prompt only, so `prompt` is the view that compares with it; the other views
  give the baseline chances 0.8.0 does not have.
- `cpu_seconds` is the replay's processor time. Unlike `seconds` it barely depends on what else the
  machine is doing.

## Limits

- Tasks come from fixes where someone named the earlier change. Work where nobody noticed the link
  is not measured, and regressions are over-represented.
- The edits come from the finished fix. `old` and `work` withhold the new text but still assume that
  the right place in the right file was found, and include the paths of files the fix creates.
  Someone still searching would touch other files first; `stray` shows only what that costs in
  noise. `prompt` has no such help; `full` contains the answer.
- In about 4 tasks of 10 the link was found in the issue body. The reference is cut out, but the
  text around it ("since 2.1.0", a pasted diff) stays, as it would in real use.
- When a PR closes several issues, what the PR itself says may be about another of them (21 of 269
  tuning tasks before the rebuild came from such PRs).
- An edited issue title cannot be detected, only an edited body.
- No set has more than one repository with many Chinese, Japanese or Korean issues. The task prompts
  are almost all English; only the unrelated questions cover other languages.
- The repositories are popular open-source projects with good commit messages. A private project
  with short messages gives the product less to save.
- Issue and PR text can change on GitHub. A rebuild from the pinned revisions gives the same
  commits, but the same tasks only while the text is unchanged or the `--work` cache is kept.

## Rebuild

```bash
W=<sealed work directory>   # it names every repository, so it stays sealed
python -I build.py pool --work $W
python -I build.py mine --work $W --set tune     # and --set final
python -I build.py assemble --work $W --set tune --out TUNE --labels TUNE_LABELS
python -I build.py questions --work $W --tune TUNE --final FINAL
python -I build.py next --work $W2 --old $W --used A B      # then mine and assemble --set final2
python -I build.py questions --work $W2 --final2 FINAL2 --used A B
python -I build.py repo OWNER/NAME --work DIR --out OUT --labels LABELS --head SHA
```

GitHub is only read, through `gh api`. Clones have hooks disabled and nothing in them is run.
