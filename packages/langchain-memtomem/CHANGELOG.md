# Changelog

All notable changes to `langchain-memtomem` are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.2.3] — 2026-12-19

### Changed

- **memtomem 0.8 is accepted.** The requirement is now `memtomem>=0.7.9,<0.9`; it was
  `<0.8`, which kept langchain-memtomem 0.2.2 from installing beside memtomem 0.8.0. The
  floor is unchanged.
- **With memtomem 0.8.0, a root in a shared tier registered inside a local tier opens as
  `project_shared`, with consent.** What such a root does depends on the memtomem installed
  beside this package:
  - 0.7.9 to 0.7.16 judge it as the local tier, so it opens without
    `confirm_project_shared=True`;
  - 0.7.17 and 0.7.18 refuse it with `TierWouldNotRoundTrip`, with or without that
    confirmation (#3268);
  - 0.8.0 judges it by the deepest registered tier that holds it (#3980), so
    `MemtomemPipelineStore.open(..., confirm_project_shared=True)` opens it as
    `project_shared`, and without the confirmation it is refused and nothing is created.

  From 0.7.17 on, a root under a differently cased spelling of a registered tier that does
  not exist yet is refused as well. Keep memtomem at 0.8.0 or later where a shared tier sits
  inside a local one.

## [0.2.2] — 2026-12-14

### Fixed

- With memtomem 0.7.18 or later, every item write and repair takes memtomem's per-user runtime
  lock for the item's projection before it creates or opens the lock file beside the projection
  (#4007, for #2501). memtomem 0.7.18 indexes a root listed in `indexing.read_only_memory_dirs`
  under that runtime lock and creates no lock file there, so while such an index works on one
  of the store's projections, the store's write to that same projection waits, its first write
  included. The index takes the lock file by file: an item first written while a pass is
  running can be missed by that pass.
  That holds only inside one runtime lock domain: the store and the indexing process run as the
  same OS user on the same host, use the same memtomem runtime directory, and reach the
  projection by the same resolved path. With memtomem before 0.7.18 the store takes only the
  lock beside the projection, as 0.2.1 did, and writing into a root that such a process indexes
  as read-only is not safe: upgrade memtomem together with this package.
  With memtomem 0.7.18 or later an item write or repair also needs a usable runtime directory
  (`/tmp/memtomem-<uid>` on POSIX), and so does `open` on a store that already holds items,
  because `open` repairs each item under its lock. A directory that cannot be used fails the
  write, or `open`, with `OSError` (`PermissionError`, naming the fix, when the directory fails
  memtomem's checks), and the store does not fall back to the lock beside the projection alone.
- `MemtomemPipelineStore(root=)` and `MemtomemPipelineStore.open(root)` refuse a root the
  constructor cannot normalise to an absolute path (#3983): an unknown `~user` on POSIX, which
  raised `RuntimeError`, or a relative root that cannot be resolved (under a deleted working
  directory, say), which was kept relative and so named wherever the process stood later. With memtomem 0.7.17 or later the refusal is memtomem's
  `TargetTierUnknown`, the error `open` already raises when the root's tier cannot be told;
  with memtomem before 0.7.17 (the supported range starts at 0.7.9), which lacks that name, it
  is `ValueError`. The message names no path.

## [0.2.1] — 2026-11-15

### Changed

- **Requires `memtomem>=0.7.9,<0.8`** (was `>=0.7.4,<0.8`). The store passes the
  `bm25_path_fallback` and `chunk_source_labels` options to `create_components`, which
  memtomem 0.7.9 adds; against an earlier memtomem the store would fail to open.

### Fixed

- BM25 no longer matches every item for a query whose words match no value but name a word of
  the store's path: its root (`plane-store` for `plane`), or `projections` and `md`, which every
  store's paths contain (#3205). memtomem's BM25 leg falls back to matching a row's path when no
  content matches, and every projection path shares those words, so without an embedder (or in
  `bm25` mode) every item came back, scored as a real match at its rank would be. memtomem 0.7.9
  narrows that fallback to the file's name (#3208), which for the store is the item's encoded
  key. A key can encode to a word (`V` to `sky`), so the store also turns the fallback off, and
  such a query returns `[]` there. Turning the fallback off leaves dense retrieval alone: in
  `hybrid` or `dense` mode with an embedder, any query still returns the nearest items. Needs
  memtomem 0.7.9, which adds the `create_components` keyword the store passes; the dependency
  floor rises with that release.
- With bounded chunking (on for an E5 embedding model), the words `md`, `file` and `fragment` and
  an item's encoded key no longer match items through text the store did not write (#3209).
  memtomem's chunker wrote `File: <encoded key>.md` and `Fragment <i>/<n>` lines into each row's
  embedded and BM25-indexed text, so in BM25 the first three matched every item and the encoded
  key matched its item. The store now opens its components with `chunk_source_labels=False`,
  which leaves both lines out. The embedded text of those rows changes with it, so dense
  rankings under bounded chunking can differ from 0.2.0's. Rows indexed before the upgrade keep
  both lines until their item is written again. Needs memtomem 0.7.9 as well.

### Security

- **The record guard now reads the strings inside a value as they are stored (#3300).**
  From 0.1.0 through 0.2.0 `put` scanned the value only JSON-serialized, where `"` reads `\"`
  and a newline reads `\n`, so a rule that needs a literal quote or whitespace missed a
  string the record keeps verbatim. The projection guard caught it only for a field an
  `index` selector names. The guard now also scans every key and string of the value raw,
  and separates every part it scans so a label in one cannot pair with the next.
  Records written before the upgrade are not re-scanned; a repair still guards only the
  projection it rewrites.

## [0.2.0] — 2026-11-10

### Added

- `MemtomemPipelineStore(retrieval={"mode": "hybrid" | "bm25" | "dense", "weights": [bm25, dense],
  "rrf_k": 60})` chooses which retrievers a query search runs, with the keys and refusals of
  memtomem's `MemtomemHybridStore`. `"dense"` without an embedder is refused at open, and a
  `"dense"` query whose dense leg cannot run raises the new `DenseSearchUnavailable` instead of
  returning nothing. Without `retrieval`, a store searches as 0.1.0 did.

## [0.1.0] — 2026-11-04

### Added

- `MemtomemPipelineStore`, a LangGraph `BaseStore` whose `search(query=...)` runs the memtomem
  pipeline over one Markdown projection per item, in an index the store owns under its root
  (ADR-0042).
