# Dense scores of queries the store cannot answer

With multilingual-e5-small, the dense leg's rank-1 score set queries from
another domain apart from answerable ones in this fixture. It did not do so
once only the files of a query's own topic were gone: most of those scores
stayed inside the range of the answerable queries. The score says how near the
nearest chunk is. These results give no cutoff for "nothing is stored about
this".

## Reproduce

Run from the repository root. The first run needs the pinned ONNX model in
the FastEmbed cache or network access to download it.

```sh
uv run --frozen python tools/retrieval-eval/measure_no_answer.py
uv run --frozen python tools/retrieval-eval/measure_no_answer.py --json rows.json
```

The JSON holds one row per search with its unrounded score. The tables below
were measured with this runner on main `e4fa1609c`, on macOS arm64 with
Python 3.13.9, FastEmbed 0.9.1, ONNX Runtime 1.24.4, sqlite-vec 0.1.9, and the
E5 snapshot `614241f622f53c4eeff9890bdc4f31cfecc418b3`. Two runs gave the same
150 scores.

## What each group measures

Each store holds one language of the
[synthetic corpus](../../packages/memtomem/tests/fixtures/corpus_v2/README.md).
Every search is a hybrid search over `unicode61` with `top_k=5`, at most 50
candidates per leg and reranking off. The score is the first one that the pipeline's own
dense call returned, `1 / (1 + L2 distance)`, before fusion.

- **Answerable**: the 30 direct, paraphrase and underspecified queries per
  language of the v2 holdout, on the full store of 96 chunks.
- **Far-domain**: 15 queries per language about cooking, sports, music and the
  like, on the same store. [Queries](./no_answer_queries.json)
- **Topic files removed**: the same 30 holdout queries, each on a store built
  without the four files of its topic, which leaves 80 chunks. For some
  queries a chunk of another topic still carries the query's tag as a
  secondary one (grade 0.5). Whether that chunk answers them was not checked.
  The others have no tagged chunk left. Those are near-domain misses: the store
  holds five other technical topics.

## Far-domain queries

Counts here and below use unrounded scores. The pair order share is the share
of (answerable, other) pairs in which the answerable query scores higher, with
a tie counting half.

| Language | Answerable | Far-domain | Answerable ≤ far-domain max | Far-domain ≥ answerable min | Pair order share |
| --- | ---: | ---: | ---: | ---: | ---: |
| EN | 30 | 15 | 6 | 1 | 0.987 |
| KO | 30 | 15 | 0 | 0 | 1.000 |

One English far-domain query, `how long to rest pizza dough overnight`, scored
above six answerable ones.

## Topic files removed

Lower, equal and higher compare a query's score with its own score on the full
store. The last two columns compare with all 30 answerable queries.

| Language | Tagged chunks left | Queries | Lower | Equal | Higher | ≥ answerable min | Pair order share |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| EN | none | 12 | 9 | 3 | 0 | 10 | 0.812 |
| EN | grade 0.5 | 18 | 10 | 8 | 0 | 14 | 0.635 |
| KO | none | 13 | 9 | 4 | 0 | 12 | 0.759 |
| KO | grade 0.5 | 17 | 9 | 8 | 0 | 17 | 0.535 |

With no tagged chunk left, 22 of 25 queries still scored at or above the lowest
answerable query of their language. For seven of the 25 the score did not
change at all: removing the topic did not remove a nearer chunk than the ones
that stayed.

## Limits

- The groups follow the benchmark's tags. A store without a tagged chunk can
  still hold text that bears on the query, and a tagged chunk may answer it
  only loosely. For the far-domain queries, a test checks that the words naming
  the subject are absent from the corpus. That no chunk covers the subject in
  other words is a judgment.
- A topic that is stored without the answer to the query was not measured.
- The 25 queries with no tagged chunk left are not a sample of the 60. Five of
  the 12 English ones are about caching, and none of the 13 Korean ones is
  about Kubernetes.
- This is one small synthetic corpus per language and one model. How far a
  larger or broader store raises the scores of far-domain queries was not
  measured.

CI does not repeat this measurement. Run it again after a change to the runner,
the queries, `benchmark_v2.py`, `query_holdout_v2.py`, `drift_validator.py`, the
corpus, or the indexing, embedding and search code.
