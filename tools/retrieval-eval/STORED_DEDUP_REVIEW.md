# Which E5 near-duplicate candidates are worth merging?

The first review of a real `multilingual-e5-small` store found that 200 of
203 candidate pairs contained near-identical text. Only three pairs were
worth merging. Another 197 paired a checkout with a worktree copy of the
same source. Both files existed, so indexing them again would restore a
deleted chunk. This distinction matters when using 0.92 to find candidates
for review. [Store review in #2472](https://github.com/memtomem/memtomem/issues/2472#issuecomment-5677537427)

## What was reviewed on the operational store

The original 21,470-vector store yielded 108 pairs found only by the
stored-vector probe. By the time of the read-only review it had grown to
37,046 vectors. The reviewer selected the top six neighbours per probe,
dropped self matches, applied the probe's project scope, and counted each
pair with different content hashes once. The 203 pairs below are that
snapshot's stored-vector candidates. Membership in the original 108 is
unknown. [Issue and review method](https://github.com/memtomem/memtomem/issues/2472)

| Storage score | Pairs | Same heading path | Textual near-copies | Distinct fragments |
| --- | ---: | ---: | ---: | ---: |
| 0.92 ≤ score < 0.95 | 84 | 82 | 81 | 3 |
| 0.95 ≤ score < 0.99 | 74 | 74 | 74 | 0 |
| 0.99 ≤ score ≤ 1 | 45 | 45 | 45 | 0 |

All three false positives paired different one- or two-line fragments
under the same heading in one file. The reviewer attributed those matches
to the heading prefix. The published counts put the three merge-worthy
pairs in the full population (3/203, 1.5%) without giving their individual
scores. A per-band merge rate for this snapshot cannot be recovered from
those counts. [Pair labels and heading observations](https://github.com/memtomem/memtomem/issues/2472#issuecomment-5677537427)

After worktree sources were removed and the corpus was reindexed, the
maintainer found four pairs at or above 0.92 in 23,526 chunks. Three were
near-copies and one paired distinct JSON items. Lowering the cutoff to
0.90 would have admitted another three plausible copies and one false
positive. That review retained **0.92**. The rebuilt corpus changed in
several ways, so the counts cannot isolate the effect of worktree removal.
[Follow-up measurement in #2468](https://github.com/memtomem/memtomem/issues/2468#issuecomment-5697241689)

## Replay on public sources

The stored probe found ten different-hash pairs. The bare-body probe found
none. We labelled all ten **same topic but distinct**. Their wording is
nearly identical, but each source contains instructions specific to its
host. All ten belong in the lowest score band.

| Stored score | Stored-only pairs reviewed | Same heading / same retrieval context | Merge-worthy |
| --- | ---: | ---: | ---: |
| 0.92 ≤ score < 0.95 | 10 | 10 / 10 | 0 of 10 |
| 0.95 ≤ score < 0.99 | 0 | — | — |
| 0.99 ≤ score ≤ 1 | 0 | — | — |

Each host in the third column below forms one pair with the host in the
second column. The ten source pairs represent four distinct body comparisons.
Scores are rounded here after applying the cutoff.

| Skill | Host | Paired with | Stored / both bodies bare | Reason to keep both |
| --- | --- | --- | --- | --- |
| harvest | Cursor | Antigravity, Kimi, Codex | 0.924 / 0.914 | Cursor adds `disable-model-invocation: true`. The first fragment also ends one line earlier in the instructions. |
| index | Cursor | Antigravity, Hermes, OpenClaw | 0.923 / 0.911 | The indexing steps match, but Cursor's header restricts invocation. |
| remember | Claude Code | Kimi, Codex | 0.923 / 0.886 | Claude Code takes the note from `$ARGUMENTS`. The other hosts derive it from the request. |
| setup | Claude Code | Kimi, Codex | 0.930 / 0.875 | Claude Code takes the setup target from `$ARGUMENTS`. The other hosts obtain the target from the request. |

Removing the shared retrieval context from both sides took all ten scores
below 0.92. The prefix includes the heading, filename and fragment number,
so this comparison measures their combined effect. The bodies themselves
still share substantial text. The host-specific difference in each pair
would matter if an operator deleted one side. Bundled skills share
templates, so 0 of 10 describes this corpus alone. The operational sample
and the bilingual calibration remain the evidence for retaining 0.92.
[E5 threshold evaluation](./SIMILARITY_THRESHOLDS.md)

### Reproduce

The public sample comprises every `SKILL.md` shipped under `packages/` and
`plugins/` at `ae858ebf`. These files contain similar instructions for
different hosts, and their sources can be compared directly. The runner
copies the 60 files from Git into a temporary directory and indexes them
with the production E5 indexer into a fresh SQLite store. All 502 chunks
have a stored vector and belong to the user tier.

Run from the repository root in a clone containing the corpus commit. The
first run needs the pinned E5 model cached locally or network access to
download it. The reported run used Linux arm64, FastEmbed 0.9.1, ONNX
Runtime 1.24.4, sqlite-vec 0.1.9 and fp32 E5 snapshot
`614241f622f53c4eeff9890bdc4f31cfecc418b3`. [Corpus commit](https://github.com/memtomem/memtomem/commit/ae858ebfe9bf3ca2155917039b7b32137aa1079e)

```sh
uv run --frozen python tools/retrieval-eval/review_stored_dedup.py > stored-only.csv
```

Both probes search the same index using SQLite's `1 / (1 + L2 distance)`.
The current scanner probes with the stored vector of each chunk's
`retrieval_content`. The earlier probe re-embeds the bare body in E5's
passage role. Both get six neighbours per chunk before dropping self
matches. Both use the same scope and same-source read-only filters. The
comparison excludes every equal-hash pair and counts an unordered pair as
found if either direction reaches 0.92. The CSV lists the pairs unique to
the stored probe, with both source spans, body hash prefixes, and equality
of the heading paths and retrieval contexts. Its `body_score` compares
both bare bodies directly to measure the effect of removing the prefix
from both sides. [Pre-change probe](https://github.com/memtomem/memtomem/blob/b05bc4b9bee0840e78c6da6355b2f2c84b74e2bf/packages/memtomem/src/memtomem/search/dedup.py#L187-L204)
