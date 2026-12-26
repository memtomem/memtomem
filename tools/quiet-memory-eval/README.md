# Quiet memory: evaluation data and scorer

Measures whether an opt-in memory shows the earlier change that matters while a real issue is
being fixed, and stays silent on questions that have nothing to do with the repository.

- `build.py` builds the sets from public GitHub history and public question datasets.
- `replay.py` replays a set against `bin/quiet_memory.py` and writes totals as JSON.

The data is not committed. It lives in `~/.local/share/memtomem-quiet-memory/{tune,tune-labels}/`
and, for the final set, `~/.local/share/memtomem-quiet-memory-sealed/`.

## Run

```bash
D=~/.local/share/memtomem-quiet-memory
python tools/quiet-memory-eval/replay.py $D/tune $D/tune-labels --out tune.json --dump misses.jsonl
python tools/quiet-memory-eval/replay.py $D/tune $D/tune-labels --baseline keyword --out keyword.json

# Final set: only the scoring agent runs this. It prints totals only and refuses --dump.
S=~/.local/share/memtomem-quiet-memory-sealed
python tools/quiet-memory-eval/replay.py $S $S/labels --out final.json
```

`--product PATH` scores another copy of the product, `--jobs N` sets the worker count (10).
`build.py hash DIR` prints the content hash of a set.

## The sets

Built 2026-12-27, from GitHub as it stood that day.

| | tuning | final |
| --- | --- | --- |
| repositories (one per owner, no owner in both) | 16 | 14 |
| tasks, each with at least one needed commit | 269 | 271 |
| commits | 47,620 | 36,863 |
| commits per repository (min / median / max) | 1,321 / 2,578 / 5,604 | 1,503 / 2,500 / 5,582 |
| commits between needed change and task (p10 / median / p90) | 5 / 72 / 808 | 4 / 67 / 614 |
| unrelated questions, general + coding | 400 + 400 | 400 + 400 |

Content hashes (`build.py hash`):

- tuning events and questions `123d26431d39795d46fcdcf1961c14ab07d57bf60d58f19467e83e563ec7d781`
- tuning labels `11e07ad3449f3f00c8e5419cfaf50657ee5babf1d68b38341cc97822c7724b2e`
- final set, labels included `36b1d2cecca094dadf42225ab2300c4b703ab14f461767c4e1836ac1448bbdc0`

The names of the final repositories appear only inside the sealed folder. Each labels folder has a
`manifest.json` with the revision, window and counts per repository.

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

### Events

- Commits: every non-merge commit that landed on the default branch in the window (since
  2023-12-27, at most 2,500 landings). A branch commit is dated when it landed, so a fix never
  enters the store before its own task.
- Diffs are cut to 400 lines per file and side, 4,000 per commit and 500 characters per line. Lock
  files, minified and vendored files keep their path without lines.
- Tasks: the issue closed by a merged PR. The prompt is the title and body a human wrote at least
  10 minutes before the PR was opened; issues whose body was edited after that are dropped. PR and
  issue numbers, SHAs, links to them, and the titles of the needed change and of the fix are cut out.
- Edits: every hunk of the fix, in diff order, with 3 context lines. Fixes over 60 hunks are dropped.

### Labels

A label is a link a human wrote in the fix's PR, its commit messages, the issue, or the issue's
first 30 comments: "regression from #N", "introduced in #N", "caused by", "broken by", "follow-up
to", "reverts", "missed in", `Fixes: <sha>`, "#N introduced ...", with Chinese, Japanese and Korean
forms. The reference must resolve to a merged PR or commit that landed in the window before the
task. Bot authors, releases, dependency bumps and backports are dropped, as are negated phrases and
changes of more than 5 commits. Neither blame nor file overlap is used.

Audit: 40 tuning labels drawn at random were read by Claude, the agent that built the set, not by a
person. Knowing the earlier change would clearly help in 37, arguably in 2, and not in 1 (the
comment credited the fix with also repairing something unrelated to the issue).

### Unrelated questions

| kind | source | license |
| --- | --- | --- |
| general | ten Stack Exchange sites (cooking, travel, money, ...) | CC BY-SA 4.0 |
| general | TyDi QA, Korean and Japanese | Apache-2.0 |
| general, coding | WildChat-1M first messages, six languages | ODC-BY 1.0 |
| coding | Stack Overflow in English, Japanese, Russian, Spanish, Portuguese | CC BY-SA 4.0 |

Source and license are on every row. A question is dropped when it contains the name or owner of
any repository in either set, or a part of one of 5 letters or more, compared without case.
WildChat rows are split into general and coding by keyword.

## What the scorer reports

- Needed memory, at the prompt alone and over the whole task. A task is a hit when any one of its
  needed commits is surfaced. `seen` starts empty for each task.
- `tasks_with_no_needed_commit_captured` counts capture misses. `whole_task_when_captured` is the
  rate over the rest.
- Unrelated: every question is asked against the full store of every repository.
- 95% intervals resample whole repositories; for questions, repositories and questions together.
  A bootstrap cannot see past zero events, so a Wilson interval that counts each question once
  stands beside it.
- The share of surfaced memories that are labelled is a lower bound on precision: most useful
  memories carry no label.
- `--baseline keyword` is SQLite FTS5 BM25, top 3 over raw commit messages, no threshold. It stands
  in for how 0.8.0 behaves; it is not 0.8.0.

## Limits

- Tasks come from fixes where someone named the earlier change. Work where nobody noticed the link
  is not measured, and regressions are over-represented.
- The edits are the finished fix, so they already contain the answer's code. Someone still
  searching for the fix would touch other files first. The prompt-only rate has no such help.
- In about 4 tasks of 10 the link was found in the issue body. The reference is cut out, but the
  text around it ("since 2.1.0", a pasted diff) stays, as it would in real use.
- An edited issue title cannot be detected, only an edited body.
- No Chinese, Japanese or Korean repository reached 8 tasks. The task prompts are almost all
  English; only the unrelated questions cover other languages.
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
python -I build.py repo OWNER/NAME --work DIR --out OUT --labels LABELS --head SHA
```

GitHub is only read, through `gh api`. Clones have hooks disabled and nothing in them is run.
