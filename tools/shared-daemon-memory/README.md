# Shared daemon with the embedder loaded

`measure.py` compares N MCP sessions launched the way the Claude Code plugin launches
them (`packages/memtomem-claude-plugin/.mcp.json`) with the same sessions given
`--shared NAME` ([#4307](https://github.com/memtomem/memtomem/issues/4307)). For each it
records whether every session joined one daemon, the memory of every process once each
session has loaded the ONNX embedder, and one session's search latency while another
session force re-indexes a corpus.

## Result

One run, `mac-arm64-results.json`: Apple M3 Ultra, 256 GiB, macOS 27.2.1, uv and uvx
0.12.17, plugin pin `memtomem[onnx]==0.8.0`, embedder `onnx` / `multilingual-e5-small`
(384), reranker off (every session's runtime profile is checked and recorded), and the
search result cache off (`search.cache_ttl` 0, default 30 s), so a repeated query is
searched again rather than answered from the cache. Memory is
one snapshot taken after every session's dense-only search found its expected hit, both
corpora were indexed with every chunk embedded, and 15 s of settling, before the latency
trials. Sums cover the servers, the bridges and the daemon; the `uv` launchers (31–34 MiB
RSS each) are in the JSON and left out here.

| Sessions | Mode | Summed RSS | Summed `phys_footprint` | Largest process (RSS) | Search p50 / p95 / max, idle | Same, while another session re-indexes |
|---:|---|---:|---:|---:|---:|---:|
| 2 | standalone | 2.78 GiB | 2.44 GiB | server 1.50 GiB | 14 / 17 / 20 ms | 14 / 17 / 17 ms |
| 2 | shared | 1.73 GiB | 1.55 GiB | daemon 1.65 GiB | 14 / 16 / 20 ms | 1007 / 1127 / 1151 ms |
| 4 | standalone | 5.35 GiB | 4.79 GiB | server 1.57 GiB | 17 / 20 / 25 ms | 17 / 21 / 22 ms |
| 4 | shared | 1.77 GiB | 1.54 GiB | daemon 1.61 GiB | 13 / 17 / 17 ms | 992 / 1094 / 1114 ms |

- **Joins.** In both shared runs every session reported the run's daemon name, one pid and
  N connections (`Shared daemon: … (pid …, N connection(s))`), before and after the trials.
- **Memory.** A standalone server that has only searched holds 1.25–1.28 GiB RSS; the one
  that indexed holds more. Joined to a daemon, a session's own process is a bridge of 42
  MiB RSS (29 MiB `phys_footprint`). In the JSON a bridge has the role `server`.
- **Latency.** Each latency row is 36 pairs: 12 queries × 3 rounds, run once with the
  other session idle and once while it runs `mem_index` with `force` on 73 files (1449
  chunks, 181–186 s). A search counts as contended when it started while that `mem_index`
  request was in flight; `contended_timeline` in the JSON gives each search's start and
  end from the request's start. The 36 contended searches ended within 0.7 s of it in the
  standalone runs and within 32 s in the shared runs. None failed or timed out (limit
  120 s). Standalone, the indexing session is another process: the medians moved
  by less than 1 ms, and 22 and 23 of the 36 pairs were slower. Shared, both sessions are
  served by the daemon: every pair was slower, the median was about 1 s, and 6 of the 36
  searches took under 0.5 s (the fastest 76 and 78 ms).
- **Load.** Other work ran on the machine; each run records its 1-, 5- and 15-minute load
  average at start (between 8.6 and 19.4 for the 1-minute value).

## Rerun

```bash
.venv/bin/python tools/shared-daemon-memory/measure.py --output results.json
# --sessions 2 4 (default)  --modes standalone shared (default)  --keep (keep scratch)
```

macOS only (`footprint(1)`). It needs the plugin's uvx environment and the E5 model
already in their caches: uv and the Hugging Face hub run offline, and a missing
interpreter, package or model stops the run instead of downloading. A full run takes
about 30 minutes (`wall_time_s` in the JSON).

Both corpora are copied from the files git tracks, so local files such as `.DS_Store`
are never staged. The search corpus is the Slateharbor sample project. The re-index
corpus is the checkout's own `docs/**/*.md`, less the files the redaction guard would
block, so it changes as the docs change; each run records its file count, size and
manifest digest, and the runs of one invocation must have the same digest.

## What it does not show

- **Claude Code.** The sessions are the MCP SDK's stdio client, not Claude Code; whether
  real client sessions join and behave the same is not measured here. A separate one-off
  run did
  ([results](https://github.com/memtomem/memtomem/issues/4307#issuecomment-7946624940)).
- **One machine, one configuration.** No reranker, no other embedder, no Linux.
- **Summed memory is not unique memory.** RSS and `phys_footprint` are summed per
  process; pages shared between processes are counted in each.
- **Isolation.** Each run has its own `HOME`, configuration, store and daemon name, and
  stops only the daemon of that name. The model and uv caches are the user's own: they
  are read, and the hub's lock files there may be touched.
