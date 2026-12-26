# mm-embed

Embeddings and reranking with the vectors the Python package produces, to the last bit.

## Models

The source of truth is `src/catalog.rs`. Limits are tokens; a configured
`embedding.max_sequence_tokens` lowers them and never raises them.

| Model | Repository @ revision | Graph | Limit | Prefix (query / document) | Vector |
|---|---|---|---|---|---|
| multilingual-e5-small (default) | intfloat/multilingual-e5-small @ 614241f6 | onnx/model.onnx, fp32 | 512 | `query: ` / `passage: ` | mean, L2, 384 |
| all-MiniLM-L6-v2 | qdrant/all-MiniLM-L6-v2-onnx @ 5f1b8cd7 | model.onnx, fp32 | 128 | none | mean, L2, 384 |
| bge-small-en-v1.5 | Qdrant/bge-small-en-v1.5-onnx-Q @ main | model_optimized.onnx, fp16 weights | 512 | none | first token, L2, 384 |
| bge-m3 | BAAI/bge-m3 @ main | onnx/model.onnx + model.onnx_data, fp32 | 8192 | none | first token, L2, 1024 |
| embeddinggemma-2 | onnx-community/embeddinggemma-2-ONNX @ daa72c51 | onnx/model.onnx + model.onnx_data, fp32 | 8192 | `task: search result \| query: ` / `title: none \| text: ` | `sentence_embedding` output, L2, 768 |
| e5-small, bge-m3 `int8-*` | `embedding.onnx_artifact_path`, checked against its manifest | model.onnx, int8 | as above | as above | as above |

A pinned revision has a SHA-256 for every file, checked at each load. The others follow the
repository, as FastEmbed does, and use the copy in the cache when there is one.

Rerankers read the first logit of each (query, document) pair, 64 pairs at a time, with the
length limit from the model's own `tokenizer_config.json`: gte-multilingual-reranker-base (int8,
pinned), ms-marco-MiniLM-L-6-v2 and -L-12-v2, bge-reranker-base, bge-reranker-v2-m3 and its int8
export, jina-reranker-v1-tiny-en, -v1-turbo-en and -v2-base-multilingual.

Other FastEmbed models, the `local` reranker, and a `base_url` with a user name or a query return
`Kind::NotSupportedNatively`, which means: run the Python program.

## ONNX Runtime

ONNX Runtime 1.24.4, the version in the repository's `uv.lock`, linked statically and built from
source with the operators in `native/tools/onnxruntime-ops.config`. Nothing binary is committed.

```sh
native/tools/build-onnxruntime.sh            # writes native/third_party/onnxruntime/<target>
MM_REQUIRE_ORT=1 cargo build --release       # fails instead of leaving local models out
```

| System | Where to run the script |
|---|---|
| macOS arm64, x86_64 | any Mac with the command line tools; `--target x86_64-apple-darwin` cross-builds |
| Linux arm64, x86_64, for a release | in the image of `native/release/linux.Dockerfile` (Alpine): the program is then static and starts on any distribution |
| Linux arm64, x86_64, with glibc | in `quay.io/pypa/manylinux_2_28_<arch>`, as the Python wheel is built |
| Windows x86_64 | Git Bash inside a Visual Studio 2022 developer prompt |

The program then starts on macOS 14, on Linux whatever its C library, and on Windows 10.

`MM_ORT_DIR` points a build at a finished directory, for example a CI cache keyed by the script and
the operator list. Without a runtime the crate still builds, and every local model reports that
this build has none. A model that needs an operator outside the list fails to load with the
operator's name; add it to the list and rebuild.

## Tests

`cargo test -p mm-embed` needs no Python and no model. The comparisons with Python are listed as
ignored; the top of `tests/parity.rs` says how to run them.
