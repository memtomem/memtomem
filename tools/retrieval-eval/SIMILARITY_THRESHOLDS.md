# Conflict and near-duplicate scores with multilingual-e5-small

Keep the conflict cutoff at **0.75** and the near-duplicate cutoff at **0.92**.
In this 60-pair fixture, just three of 20 contradictions reached 0.75. All
three shared enough words with the original to fall outside the conflict
rule. At 0.92 the dedup scanner surfaced seven near-copies and two
contradictions. Both results matter when reviewing candidates. A high score
can accompany a change in who is responsible, or in when a rule applies.

## Reproduce

Run from the repository root. The first run needs the pinned ONNX model in
the FastEmbed cache or network access to download it.

```sh
uv run --frozen python tools/retrieval-eval/measure_similarity_pairs.py
uv run --frozen python tools/retrieval-eval/measure_similarity_pairs.py --csv > pairs.csv
```

The CSV identifies each pair and includes both dense scores, the Jaccard
overlap and the production neighbour label. The table below was measured on
main `93ba8220` on Linux arm64 with FastEmbed 0.9.1, ONNX Runtime 1.24.4,
sqlite-vec 0.1.9, and the fp32 E5 snapshot `614241f622f53c4eeff9890bdc4f31cfecc418b3`.

## What each pair measures

Each language has four short reference notes and one longer paragraph.
Each reference is paired with a close restatement, a paraphrase, two kinds
of contradiction, a different claim on the same topic, and an unrelated
claim. The initial 50 pairs changed a few words for each contradiction.
All ten of those pairs had Jaccard overlap of at least 0.5. Adding a
reworded contradiction per reference covers the low-overlap case as well.
The examples are synthetic and the variants of one reference are correlated.
[Labelled pairs](./similarity_pairs.json)

The runner indexes two Markdown files in a fresh temporary SQLite store.
Both have the same topical heading and basename in different directories,
including for unrelated bodies. Each must produce one chunk under the E5
budget. The indexer embeds `Chunk.retrieval_content`, including the heading
and file context. SQLite returns `1 / (1 + L2 distance)` for both searches.

- **Conflict** uses the incoming body as a document probe through
  `find_neighbours`. The table counts both the reference chunks reaching
  0.75 and those receiving `potential_conflict`, which additionally requires
  whitespace-token Jaccard overlap below 0.3.
- **Dedup** uses the two stored vectors through `DedupScanner.scan`. Opening
  the scan cutoff to zero exposes the distribution below 0.92. Every pair
  has different content hashes so it reaches the near-duplicate phase.

## Score distributions

Counts use unrounded scores. Each row includes one long pair and four short pairs.

| Language | Relation | Pairs | Conflict min / median / max | Dense ≥ 0.75 | potential_conflict | Dedup min / median / max | Dense ≥ 0.92 |
| --- | --- | ---: | --- | ---: | ---: | --- | ---: |
| EN | restatement | 5 | 0.703 / 0.734 / 0.813 | 2 | 0 | 0.925 / 0.945 / 0.971 | 5 |
| EN | paraphrase | 5 | 0.633 / 0.657 / 0.698 | 0 | 0 | 0.702 / 0.705 / 0.746 | 0 |
| EN | contradiction | 5 | 0.655 / 0.708 / 0.807 | 1 | 0 | 0.787 / 0.828 / 0.911 | 0 |
| EN | contradiction_reworded | 5 | 0.634 / 0.650 / 0.682 | 0 | 0 | 0.692 / 0.698 / 0.708 | 0 |
| EN | same_topic | 5 | 0.616 / 0.628 / 0.646 | 0 | 0 | 0.644 / 0.666 / 0.718 | 0 |
| EN | unrelated | 5 | 0.557 / 0.580 / 0.620 | 0 | 0 | 0.625 / 0.630 / 0.636 | 0 |
| KO | restatement | 5 | 0.720 / 0.759 / 0.838 | 3 | 0 | 0.876 / 0.917 / 0.950 | 2 |
| KO | paraphrase | 5 | 0.679 / 0.686 / 0.703 | 0 | 0 | 0.747 / 0.774 / 0.804 | 0 |
| KO | contradiction | 5 | 0.727 / 0.749 / 0.819 | 2 | 0 | 0.878 / 0.910 / 0.924 | 2 |
| KO | contradiction_reworded | 5 | 0.678 / 0.685 / 0.705 | 0 | 0 | 0.746 / 0.770 / 0.814 | 0 |
| KO | same_topic | 5 | 0.649 / 0.679 / 0.690 | 0 | 0 | 0.709 / 0.752 / 0.780 | 0 |
| KO | unrelated | 5 | 0.614 / 0.634 / 0.653 | 0 | 0 | 0.665 / 0.718 / 0.722 | 0 |

## Reading the cutoffs

**Conflict.** Both long, lightly edited contradictions passed 0.75 and
received `restatement_candidate`. All ten reworded contradictions met the
overlap condition, but their dense scores ranged from 0.634 to 0.705.
Lowering the cutoff to 0.70 would flag one reworded contradiction and one
paraphrase. These pairs give little basis for choosing a new cutoff or a
separate Korean default.

**Dedup.** Two Korean pairs above 0.92 illustrate the cost of a false
positive. One changes bread pickup from morning to afternoon. The other
transfers the decision to repeat a reading from the reader to the host.
Lowering the cutoff to 0.90 would add two close restatements and two more
contradictions in this fixture. On a rebuilt 23,526-chunk store the maintainer
reviewed all four pairs at or above 0.92 and found three near-copies. The
0.90–0.92 band added three plausible near-copies and one false positive.
[Maintainer's corpus review and three-heading conflict comparison](https://github.com/memtomem/memtomem/issues/2468#issuecomment-5697241689)

The [stored-vector candidate review](./STORED_DEDUP_REVIEW.md) breaks down
the earlier operational sample by score band and compares the old and new
probes on published skill files whose source text can be inspected.

This fixture holds the heading shape constant and isolates each pair from
other neighbours. Estimating precision or recall in use would require
independently labelled notes sampled at their natural frequency, with
varied headings and other candidates competing for the same search slots.

## The mem_add warning

Use the warning to point out likely re-posts and very close edits. Keep
the shared dense cutoff at **0.85**. Also warn when an untagged entry in
the visible neighbours has exactly the submitted body after removing the
generated heading and timestamp. A leading `## ` in the submission supplies
the title just as it does when writing the entry.

For a matching opening chunk below the cutoff, the fallback accepts the
end of the indexed source. Otherwise it uses a heuristic on the next
indexed chunk. Its last heading must be an H2 (`## `) and either

- its text starts with an optional H2 and the writer's `> created:`
  timestamp followed by a blank line or the end of the chunk, or
- its metadata includes a tag absent from the opening chunk. The chunker
  strips the timestamp and tags together for tagged entries.

An internal H2 that repeats the title alone counts as a continuation.
Body text that imitates the header can trigger a warning, and a successor
whose tags are all shared with the opening chunk can be missed. Only
candidates already returned for the write are eligible. The reported
score remains the actual SQLite score.

Run `uv run --frozen python tools/retrieval-eval/measure_mem_add.py` with
both ONNX models cached or network access available. The runner uses the
same ten English and Korean references as above. For each it renders an
untagged entry in `archive.md` and nine variants in `inbox.md`. The identical
copy keeps the original timestamp. All other variants use a later timestamp.
The one-word edit replaces the restatement category. Each file goes through
the profile's indexer and must yield one chunk. The runner probes the
stored passage vector using the same neighbour lookup as the warning.

On the 90 pairs per profile, 0.85 caught all ten later copies with the
same title on each model. It caught just one retitled copy on E5 and
none on BGE-M3. Even 0.75 missed five retitled copies on BGE-M3 and
flagged five paraphrases on E5. The body check recovered all ten retitled
copies on each profile without adding warnings in other categories.

At 0.85, six one-word edits on E5 and five on BGE-M3 triggered warnings.
So did six contradictions on E5 and one on BGE-M3. Treat the warning as
a prompt to compare the notes. It cannot establish that two claims agree.
These small, related examples do not justify model-specific cutoffs or
a claim about recall in a crowded store.
