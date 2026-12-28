# Embedding Providers

By default, memtomem uses **BM25-only mode** (provider `none`) for keyword search. To search by meaning as well, enable embeddings. Hybrid search combines **dense** semantic matches with BM25 results.

Choose **ONNX** to run locally without a server, **Ollama** for a local server, or **OpenAI** for a cloud service. Set the provider, model, and vector dimension together. The dimension is **not auto-detected**, and a mismatch causes indexing errors. Three ONNX models are exceptions. Setting `provider=onnx` without a model selects `multilingual-e5-small` and sets the dimension to 384, selecting `embeddinggemma-2` without a dimension sets it to 768, and `memtomem-embed-small` sets it to 384. An explicit dimension that does not match the model is refused.

## Which provider should I choose?

By default, memtomem uses keyword search without an embedding model or server. To add semantic search, choose an embedding provider.

- **Default (`none`)** — The **Minimal** preset in `mm init` uses BM25 keyword search. You can start searching without downloading a model.
- **Want semantic ("by meaning") search?** → **ONNX** with `multilingual-e5-small`. Runs locally in-process on CPU, ~490 MB downloaded automatically on first use, and covers English plus Korean / Chinese / Japanese. It is the ONNX default, the model both the English and Korean-optimized `mm init` presets use, and the wizard's default choice when the `onnx` extra is installed. Without it, the wizard defaults to **Minimal**.
- **Want the smallest English-only download?** → **ONNX** with `all-MiniLM-L6-v2` (~90 MB) or `bge-small-en-v1.5` (~67 MB).
- **Already run an Ollama server?** → **Ollama** with `nomic-embed-text`, to reuse that daemon instead of embedding in-process.
- **Want cloud accuracy with no local compute?** → **OpenAI** with `text-embedding-3-small` (needs an API key; text is sent to OpenAI).
- **Multilingual with a larger model?** → **`bge-m3`** on ONNX or Ollama (1024-dim; ~2.3 GB on ONNX), or **`embeddinggemma-2`** on ONNX (768-dim; ~1.1 GB).

BM25 first looks for chunks that match every term in your query. If it finds any, it excludes partial matches. You might miss an older decision if the newer note uses different wording. Try fewer terms that appear in both notes, or enable embeddings to search by meaning.

A question is handled differently when keyword search runs alone, because its answer is often spread over several notes. BM25 then looks for chunks that match any of its words and ranks them, so notes that each hold part of the answer are returned together. A query counts as a question when it ends in a question mark or contains an English word such as `what`, `how`, `did` or `my`. Such a word in capitals does not count, and neither does a query that contains a `"` character. When semantic search is on, questions are matched like any other query, also when that search fails and only keyword results are returned. Stores set to `kiwipiepy` are not affected.

Choose the model for a new store with `mm init`. To change the model of a store that already holds memories, follow [Switching Models on an Existing Index](#switching-models-on-an-existing-index). Either way, set the provider, model, and dimension together — choose a row from the table below.

## Supported Models

| Model | Provider | Dimension | Best for |
|-------|----------|-----------|----------|
| `multilingual-e5-small` | ONNX | 384 | ONNX default; multilingual (KR/EN/JP/CN) on CPU (~490 MB) |
| `all-MiniLM-L6-v2` | ONNX | 384 | Quick local English dense search, tiny (~90 MB) |
| `bge-small-en-v1.5` | ONNX | 384 | Better English accuracy (~67 MB) |
| `bge-m3` | ONNX / Ollama | 1024 | Multilingual (KR/EN/JP/CN), highest accuracy |
| `embeddinggemma-2` | ONNX | 768 | Multilingual (100+ languages); about half the download of `bge-m3` (~1.1 GB) |
| `memtomem-embed-small` | ONNX | 384 | Small multilingual (KR/EN/JP/CN) and code (~48 MB); opt-in |
| `nomic-embed-text` | Ollama | 768 | General English, lightweight, no GPU |
| `text-embedding-3-small` | OpenAI | 1536 | Cloud-based, no GPU needed |
| `text-embedding-3-large` | OpenAI | 3072 | Best accuracy |

To switch models on a store that already holds memories, see [Switching Models on an Existing Index](#switching-models-on-an-existing-index).

For the ONNX provider, model names are matched without regard to case, and a
short name and its full id (`bge-m3` and `BAAI/bge-m3`) name one model, so
changing only the spelling is not a model switch and needs no reset. The
quantized `onnx_variant` values are accepted for `multilingual-e5-small` and
`bge-m3` only. Ollama and OpenAI model names are compared exactly, because
those providers receive them as written.

## ONNX (local, no server)

Install the optional dependency:

```bash
pip install memtomem[onnx]
# or with uv:
uv pip install memtomem[onnx]
```

Configure via environment variables:

```bash
export MEMTOMEM_EMBEDDING__PROVIDER=onnx
export MEMTOMEM_EMBEDDING__MODEL=multilingual-e5-small
export MEMTOMEM_EMBEDDING__DIMENSION=384
```

Or run `mm init` and pick the English or Korean-optimized preset, or select "Local ONNX" in the Advanced wizard.

The model is downloaded automatically on first use (~490 MB for multilingual-e5-small) and cached in `~/.memtomem/cache/fastembed/` (override with `MEMTOMEM_FASTEMBED_CACHE` or `FASTEMBED_CACHE_PATH`; a `.env` file applies only the first, so set `FASTEMBED_CACHE_PATH` in the environment). On macOS and Linux memtomem creates the default directory owner-only (mode 0700); a directory you name with either variable, and one that already exists, keep their own permissions.

On a filesystem that does not implement `flock`, filelock 4.2.1, 4.2.4, 4.2.10 and 4.3.3 (the
versions measured) do not grant the lock huggingface-hub takes when it links a download to the
store it shares across the cache, and huggingface-hub's first attempt at that lock has no
timeout. Before downloading, memtomem checks that
`flock` works in the model cache directory, once per directory per process. Where it does not, or the check cannot
run, memtomem turns huggingface-hub's shared blob store off for the whole process and logs a
warning; a file another model already stored is then downloaded again instead of linked. A lock
file left behind by an earlier run can still block a download there; if one does, set
`MEMTOMEM_FASTEMBED_CACHE` to a directory on a local disk. The `local` (sentence-transformers)
reranker gets the same check in every directory sentence-transformers may download into: the
Hugging Face hub cache (`HF_HUB_CACHE`, under `HF_HOME` by default), and also
`SENTENCE_TRANSFORMERS_HOME` when it is set, which sentence-transformers 6 reads and earlier
releases ignore for this reranker. For a lock file left there, move that directory to a local
disk instead.

The download goes through `huggingface_hub`. memtomem runs it with Hub telemetry off: the pinned
E5 calls, the `fastembed` constructors for other ONNX embedding models and the `fastembed`
reranker, and the `local` (sentence-transformers) reranker, which download on a cache miss. This
applies even if `HF_HUB_DISABLE_TELEMETRY`, `DISABLE_TELEMETRY` or `DO_NOT_TRACK` is set to a
false value. Unless another component in the same process changes that setting mid-download,
these downloads send no `agent/<id>` user-agent tag and skip the agent-registry fetch that writes
`HF_HOME/.agent_harnesses.json`.

`MEMTOMEM_FASTEMBED_CACHE` and `FASTEMBED_CACHE_PATH` select `fastembed` and E5 model snapshot
storage, not Xet's own cache data or logs. The `local` reranker uses sentence-transformers' own
model cache (under `HF_HOME` by default). Xet logs normally go under `HF_XET_CACHE/logs/`.
`HF_XET_CACHE` defaults to `HF_HOME/xet/`, and `HF_HOME` normally defaults to
`$XDG_CACHE_HOME/huggingface/` (or `~/.cache/huggingface/` when `XDG_CACHE_HOME` is unset).
memtomem preserves these Hugging Face defaults. Set `HF_HOME` or `HF_XET_CACHE` before starting
memtomem if you want to move Xet data as well.

To move only Xet logs, this POSIX shell example uses the default memtomem model-cache location;
the log directory is an example, not a path derived automatically from cache overrides:

```sh
mkdir -p "$HOME/.memtomem/cache/fastembed/xet-logs/"
export HF_XET_LOG_DEST="$HOME/.memtomem/cache/fastembed/xet-logs/"
memtomem-server
```

If you override the model cache with `MEMTOMEM_FASTEMBED_CACHE` or `FASTEMBED_CACHE_PATH`,
substitute your actual chosen directory in the example. Set `HF_XET_LOG_DEST` before starting
memtomem and before any `hf_xet` initialization in a shared Python process. It affects Xet
logging for the whole process and leaves Xet cache data at `HF_XET_CACHE`.

`multilingual-e5-small` fixes two values: the dimension must be `384` and
`MAX_SEQUENCE_TOKENS` must be `512` (so `0` is rejected). It also fills in
two inference threads, an ONNX batch of four, and a smaller chunk budget
when you leave those unset; explicit values for threads and batch size are
kept. See [Configuration → CPU ONNX profiles](configuration.md#cpu-onnx-profiles)
for the full profile.

For the larger multilingual model:

```bash
export MEMTOMEM_EMBEDDING__MODEL=bge-m3
export MEMTOMEM_EMBEDDING__DIMENSION=1024
```

> **Note:** `bge-m3` is ~2.3 GB on disk — a substantial download, and much larger than the Ollama models below. For lightweight English-only search, use `all-MiniLM-L6-v2` or `bge-small-en-v1.5`.

[EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2) is a smaller
download than `bge-m3`:

```bash
export MEMTOMEM_EMBEDDING__MODEL=embeddinggemma-2
export MEMTOMEM_EMBEDDING__DIMENSION=768
```

- The weights are Apache-2.0 licensed. memtomem downloads a pinned, checksummed
  revision of the `onnx-community/embeddinggemma-2-ONNX` export (~1.1 GB) on first use.
- It uses about 2 GB of memory while loaded, close to `bge-m3`.
- Only text input and the `fp32` variant are supported.
- memtomem adds the model's retrieval prompts to queries and documents. They count
  toward the sequence cap below. If you set exact chunk budgets with
  `hard_max_chunk_tokens`, also set `chunk_input_prefix` to `"title: none | text: "`,
  `chunk_tokenizer_path` to this model's `tokenizer.json`, and `chunk_model_tokens` to no
  more than `MAX_SEQUENCE_TOKENS`. With the default cap of 1024, the default
  `chunk_model_tokens` of 8192 is refused.
- The Ollama model of the same name is not the same setup: with Ollama, memtomem sends
  text without these prompts.
- An existing index keeps its vectors until you reset it. The reset deletes them, and a
  forced re-index then builds new ones: see
  [Switching Models on an Existing Index](#switching-models-on-an-existing-index).

`memtomem-embed-small` is memtomem's own small multilingual model (~48 MB). It is opt-in.
Its scores, limits and training data are on its
[model page](https://huggingface.co/memtomem/memtomem-embed-small):

```bash
export MEMTOMEM_EMBEDDING__PROVIDER=onnx
export MEMTOMEM_EMBEDDING__MODEL=memtomem-embed-small
```

- Set both together, as above or as `provider` and `model` in the `embedding` section of
  `~/.memtomem/config.json`. `mm init` does not offer it.
- The files are downloaded from Hugging Face once, at a fixed revision, and checked against the
  checksums in this version.
- To use your own copy instead, for example on a machine without internet access, set
  `MEMTOMEM_EMBEDDING__ONNX_ARTIFACT_PATH` to the absolute path of a directory with its
  `model.onnx` and `tokenizer.json`. When one is missing or does not match its checksum,
  startup stops and names this setting. The path with another `fp32` model is refused too.
- A reset does not test the model first. Check that it loads with `mm warmup`, then reset.
- The dimension must be `384` and `MAX_SEQUENCE_TOKENS` must be `512`; both are set when you
  leave them unset. Leave `ONNX_VARIANT` unset too: the weights are already quantized.
- It needs `onnxruntime` 1.23 or later, which `memtomem[onnx]` does not guarantee. With an older one,
  loading the model fails and names the version it needs; `mm warmup` checks this.
- It uses the same chunk budget and `query: ` / `passage: ` prefixes as
  `multilingual-e5-small`, with its own tokenizer.
- Texts are embedded one at a time, and `ONNX_BATCH_SIZE` is ignored. In a larger batch,
  padding to the longest text would shift the vectors of the others slightly.
- The recorded embedding policy contains the checksums. A memtomem version with new weights
  therefore reports a mismatch on an existing index until you reset it and re-index: see
  [Switching Models on an Existing Index](#switching-models-on-an-existing-index).

For models other than `multilingual-e5-small` and `memtomem-embed-small`, local ONNX inference uses these
memory-safe batching, sequence, and allocator defaults:

```bash
export MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE=8
export MEMTOMEM_EMBEDDING__MAX_SEQUENCE_TOKENS=1024
export MEMTOMEM_EMBEDDING__ONNX_CPU_MEM_ARENA=false
```

The sequence cap is enforced by the model's actual tokenizer. For these
models, when an input is longer, the dense vector represents its prefix while
stored content and BM25 still cover the complete chunk. Set the cap to `0` to
restore the model's own limit. Changing the cap requires a restart and a
force-reindex of existing ONNX content to keep vector generation consistent.

`all-MiniLM-L6-v2` is loaded from a pinned revision of
`qdrant/all-MiniLM-L6-v2-onnx` whose tokenizer truncates at 128 tokens, so for
that model the effective cap is at most 128 tokens, even when the setting
above is higher. A newer
upstream revision truncated at 256 but still padded to 128, which made batches
of mixed-length texts fail. If your cache had that revision, a text over 128
tokens it managed to embed keeps its vector until `mm index --force`
re-embeds it.

`multilingual-e5-small` and `memtomem-embed-small` do not truncate passages: the chunker keeps
indexed chunks inside 512 tokens, and embedding a passage that still exceeds
the limit fails instead of producing a vector for its prefix. Query-side
embeddings, such as search queries, are truncated with a warning.

The CPU memory arena is disabled so ONNX Runtime returns peak allocations after
indexing instead of retaining them in the process RSS for reuse. This allocator
setting does not change vectors or require re-indexing, but it is fixed when the
model session loads, so changing it requires a restart. Set it to `true` only as
an explicit compatibility or throughput escape hatch.

## Ollama (local server)

```bash
# Pull the default model (one-time, ~270MB)
ollama pull nomic-embed-text

# Minimal config — base_url defaults to http://localhost:11434
MEMTOMEM_EMBEDDING__PROVIDER=ollama
MEMTOMEM_EMBEDDING__MODEL=nomic-embed-text
MEMTOMEM_EMBEDDING__DIMENSION=768
```

> **`base_url` is optional.** When provider is `ollama` and `base_url` is empty or unset, it defaults to `http://localhost:11434`. Override only if Ollama runs on a different host or port.

For multilingual content, switch to `bge-m3`:

```bash
ollama pull bge-m3

export MEMTOMEM_EMBEDDING__MODEL=bge-m3
export MEMTOMEM_EMBEDDING__DIMENSION=1024
```

## OpenAI (cloud)

> **Your note text is sent to OpenAI** (or to the service `embedding.base_url` points at).
> Every chunk is embedded through that API when it is indexed, and so is every search query
> that uses dense retrieval. Use ONNX or a local Ollama server to keep embedding on your machine. See [What leaves your machine](configuration.md#what-leaves-your-machine).

```bash
export MEMTOMEM_EMBEDDING__PROVIDER=openai
export MEMTOMEM_EMBEDDING__MODEL=text-embedding-3-small
export MEMTOMEM_EMBEDDING__DIMENSION=1536
export MEMTOMEM_EMBEDDING__API_KEY=sk-...
```

For higher accuracy:

```bash
export MEMTOMEM_EMBEDDING__MODEL=text-embedding-3-large
export MEMTOMEM_EMBEDDING__DIMENSION=3072
```

To use another OpenAI-compatible server, set `MEMTOMEM_EMBEDDING__BASE_URL` to its address.
memtomem adds the `/v1/embeddings` path itself; an address ending in `/v1` also works,
because memtomem drops that one trailing `/v1` before adding its own path.

## Switching Models on an Existing Index

To change the embedding model of a store that already holds memories:

1. **Stop every `mm web`, MCP server and `mm index` process.** One that is already running keeps
   the old model.
2. **Note every path you have indexed**, and check that the files are still there. The reset deletes
   all vectors, and step 5 rebuilds them one path at a time. `mm config show` lists
   `indexing.memory_dirs` and `indexing.read_only_memory_dirs`, but not necessarily every path you
   indexed: project memory folders and
   paths you passed to `mm index` yourself can be missing from it. If you indexed a
   path with `--no-recursive`, note that too: `mm index` reads subdirectories by default.
3. **Change the provider, model and dimension together** in the `embedding` section of
   `~/.memtomem/config.json`. Environment variables (`MEMTOMEM_EMBEDDING__*`, or
   `MEMTOMEM_EMBEDDING` for the whole section) take precedence over the file, so change them
   wherever they are set, including your MCP client's configuration. The MCP server also reads
   `MEMTOMEM_*` keys from a `.env` file, which `mm config show` does not see (see the
   [Configuration Reference](configuration.md)). For another provider, follow
   its section on this page too: Ollama and OpenAI both use a configured `base_url`, so one left from
   the old provider stays in use. Do not re-run
   `mm init` for this: applying a preset can put the database path and memory directories back to
   the defaults.
4. **Check `mm config show`** before you delete anything: the new embedding values, and the
   `storage.sqlite_path` and `indexing.memory_dirs` you expect. A relative database path names a
   different file in each working directory: run every command here from the directory your servers
   start in, or set an absolute path first. Then **run `mm status`**, which also checks that the
   settings work together; `mm config show` does not. A warning that the stored and configured
   embeddings differ is expected here. If it stops with an error instead, fix that first: with E5,
   for example, an `indexing.chunk_model_tokens` above 512 left from the old model stops the reset
   below, with nothing deleted, and `mm index` cannot start either. `mm status` does not load
   the model or try the embedding server. For an ONNX model, run `mm warmup`, which loads it; for
   Ollama or OpenAI, make sure that the server, the model and the API key work.
5. **Reset, then re-embed each path from step 2:**

   ```bash
   mm embedding-reset --mode apply-current   # deletes all vectors
   mm index --force <path>                   # repeat for each path; not needed for provider `none`
   ```

   By default, `mm embedding-reset` only reports status. A plain `mm index` skips unchanged chunks
   and does not restore their vectors. Pass `--no-recursive` again for a path you indexed that way. If `mm init` has already reset this database, resetting it
   again is harmless until you re-embed.

   If a file that still has text has stored chunks in several namespaces, `mm index --force` refuses
   it and names it in an error. Its chunks stay and keyword search still finds them, but they have no
   vectors. `mm index --force --namespace <name> <file>` re-embeds the file and puts all of it in that
   one namespace. Keeping the namespaces apart needs a separate file for each.
6. **Check `mm status`**: it shows the new model and no mismatch warning. Unless the provider is
   `none`, the two `Dense vectors` counts should be equal. If they are not, look for a path you did
   not re-embed, a source file that is gone, or an error from `mm index`. The summaries that the
   automatic consolidation policy stores have no file behind them, so indexing a path does not
   rebuild them, and they can keep the counts apart. Then start the servers again.

See [`configuration.md#reset-flow`](configuration.md#reset-flow) for the other recovery options and the `mem_status` warning schema.

In the CLI, `revert-to-stored` displays stored settings and recovery instructions. It does not fix the mismatch or change a running server. CLI reporting modes leave `config.json` unchanged but still initialize storage and may create or initialize the database.

The MCP call `mem_embedding_reset(mode="revert_to_stored")` changes settings only in the server handling the request. The changes do not persist after a restart.

## Troubleshooting

A failed search leg reports a short reason in `mem_search` and the Web search
results: the provider's own advice where there is one (the two Ollama messages
below are among them), otherwise only the error's type. The provider's full
message, which can name the configured endpoint, is written to the server log
only.

- **"Request URL is missing an 'http://' or 'https://' protocol"** (server log) — your config has `embedding.provider` set to `ollama` but `embedding.base_url` is empty. Upgrade to the latest version (which defaults to `http://localhost:11434`) or add `"base_url": "http://localhost:11434"` to the `embedding` section of `~/.memtomem/config.json`.
- **"Cannot connect to Ollama"** — verify `ollama serve` is running.
- **"Model not found"** — run `ollama pull <model>` to download it.
- **Embedding model or ONNX sequence-policy mismatch** — dense search safely
  falls back to BM25 and indexing is blocked. Use
  `mm embedding-reset --mode apply-current`, then
  `mm index --force <memory_dir>`. `--force` re-embeds only — each file keeps
  the namespace its chunks are stored under, agent session namespaces
  included. `mem_index(force=true)` is equally safe, including inside an agent
  session: the session namespace binds only files the index has never seen
  (see [`configuration.md#reset-flow`](configuration.md#reset-flow)). A
  namespace you pass explicitly still wins.

## Tuning Throughput

See [`configuration.md#embedding`](configuration.md#embedding) for the provider-specific controls. `MEMTOMEM_EMBEDDING__BATCH_SIZE` and `MEMTOMEM_EMBEDDING__MAX_CONCURRENT_BATCHES` tune remote providers; `MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE` and `MEMTOMEM_EMBEDDING__MAX_SEQUENCE_TOKENS` bound local FastEmbed activation memory, while `MEMTOMEM_EMBEDDING__ONNX_CPU_MEM_ARENA=false` prevents peak allocations from remaining cached in process RSS.
