# Deferred ADR Tracker

Index of ADRs that carry an open question deferred to a later trigger or
date. A row here is **not** a summary of the ADR — it is a single-line
pointer so a maintainer can scan due dates without opening each ADR.

## Authoring rules

- Add a row when you author or merge an ADR with
  `Status: Proposed (deferred pending trigger)` (or an equivalent status
  with an explicit Open question that defers a decision).
- Keep one row per deferred question. If a single ADR defers multiple
  independent questions (e.g. Shape A vs. Shape B in ADR-0012), add one
  row per shape.
- The "Trigger / deadline" column is a one-line summary plus a pointer
  to the ADR section that carries the formal criteria. **Do not duplicate
  ADR body content here** — readers should be sent to the ADR for detail.
- When the tracking issue closes (decision recorded in a new ADR), strike
  the row out or remove it; the closing ADR's References section is the
  permanent record.

## Open deferred decisions

| ADR | Deferred question | Trigger / deadline | Tracking issue | Next review |
|-----|-------------------|--------------------|----------------|-------------|
| 0035 §"Deferred, with the name kept compatible" | Converting `mm doctor` from a leaf command into a `click.Group` with axis subcommands (`mm doctor runtime` / `mm doctor store`), and/or rolling the other three doctors' findings up into it | A second runtime-axis consumer of the shared status vocabulary appears (making the result-model extraction concrete) OR users report confusion about which doctor to run (criteria in ADR-0035) | [#2226](https://github.com/memtomem/memtomem/issues/2226) | (event-driven) |
| 0035 §"Deferred, with the name kept compatible" | Acting on the accumulation `mm doctor` reports — an opt-in terminate, or a server self-exiting when its parent is gone | A decision on process lifecycle ownership; reaping an STM proxy's children belongs to the STM repo, which this one may not depend on (criteria in ADR-0035 and #2226 options 3/4) | [#2226](https://github.com/memtomem/memtomem/issues/2226) | (event-driven) |
| 0036 §"Maintenance and browse surfaces stay whole-store" | An optional scope filter on the operator-tier corpora (`mem_dedup_scan`, `mem_export`, consolidation candidates, web `GET /chunks?source=` and `GET /sources`), which today read the whole store and emit full ids and content previews | A user wants project-scoped maintenance (dedup or export limited to the current project) OR a second surface is found emitting foreign-project content by default (criteria in ADR-0036 §"What this guarantee is, and is not") | [#2238](https://github.com/memtomem/memtomem/issues/2238) | (event-driven) |
| 0016 §"Open questions" §2 | `target_scope` → `target_tier` identifier rename | "the field name confused me when reading X" non-author signal ≥1 / **2026-08-11** (3-month window from ADR merge) | [#922](https://github.com/memtomem/memtomem/issues/922) | 2026-08-11 |
| 0012 §"Shape A" | Cross-DB memory migration — team onboarding export | Onboarding flow blocked on `scope`/`project_root` serialization OR gate plumbing on import (full criteria in ADR §"Shape A — Trigger criteria") | [#911](https://github.com/memtomem/memtomem/issues/911) | (event-driven) |
| 0012 §"Shape B" | Cross-DB memory migration — project archive | User reports `~/.memtomem/memtomem.db` size pain that existing compaction / orphan-GC remedies do not solve (full criteria in ADR §"Shape B — Trigger criteria") | [#911](https://github.com/memtomem/memtomem/issues/911) | (event-driven) |
| 0007 §"Trigger criteria" | PR-C: Namespace rename / bulk delete prod exposure (PR-A/B already shipped) | "≥ 2 prod user reports" along the rename/bulk-delete axis OR namespace rules surfacing in the onboarding flow | (none — tracked in ADR) | (event-driven) |
| 0020 §"Open questions" | Tier 3 index-file curation (`budget` trim / `index_orphan` add / `outside_root`) beyond the subtractive `missing_target`-only `--fix` | A user report (or repeated doctor findings) that the `missing_target`-only fix demonstrably cannot resolve (criteria in ADR §"Open questions") | (none — tracked in ADR) | (event-driven) |
| 0021 §"Open questions" §1 | Docs Drift Doctor — impl-path vs upstream-doc-path divergence surface | Upstream path drift causes a support issue OR a runtime-detection false-negative the mcp-clients.md-SoT conformance test does not catch (criteria in ADR §"Open questions") | (none — tracked in ADR) | (event-driven) |
| 0030 §10 "API compatibility" | Labeled skill fan-out — Push a *non-`latest`* skill label to runtimes (needs a `label` argument the skill generators lack), and with it the user-facing `create`/`promote`/`delete-label` version ops for skills, all refused in campaign 1 | PR-G4 lands (skills gain real tree snapshots, so a label finally has something to point at) OR a concrete request to roll out/roll back a specific skill version (criteria in ADR-0030 §10 "API compatibility") | (none — tracked in ADR) | (event-driven) |
| 0027 §"Provisional decisions" D-A | in-browser wiki editor save→commit model | first dev-tier dogfooding of the now-shipped commit affordance; criteria in ADR-0027 §"Provisional decisions" | (none — tracked in ADR) | (event-driven) |
| 0027 §"Provisional decisions" D-E | wiki editor privacy posture (soft-warn vs hard-gate) | wiki gains a configured push remote; criteria in ADR-0027 §D-E | (none — tracked in ADR) | (event-driven) |
| 0026 §"Provisional decisions" D-B / D-C | P2 "Bold" re-frame — directional verb rename (D-B: Sync→Push↑ / Import→Pull↓) and status-merge to ahead/behind/in-sync (D-C) | The §Validation first-run user test clears the P2 gate: probe 5 overwrite-prediction ≥5/6 AND the status-merge keeps the create-vs-overwrite distinction (criteria in ADR-0026 §Validation) | [#1353](https://github.com/memtomem/memtomem/issues/1353) | (event-driven) |
| 0028 §"Consequences" | Widen `_DEFAULT_SYSTEM_PREFIXES` to hide `shared:<project>` buckets from default `mem_search` (as `agent-runtime:` already is) | ≥ 2 reports of `shared:<project>` buckets leaking into default (`namespace=None`) search results; gated by the default-change onboarding-doc fan-out rule | [#1477](https://github.com/memtomem/memtomem/issues/1477) | (event-driven) |
| 0028 §"Consequences" | `project=` sugar on `mem_session_start` / `mem_agent_register` (derives both the `agent_id` prefix and the `shared:<project>` bucket; optional session-bound scope) | Per-call `shared_namespace=` / explicit-bucket repetition reported as friction by a non-author, OR real usage of the flat convention accrues | [#1478](https://github.com/memtomem/memtomem/issues/1478) | (event-driven) |
| 0029 §"Revisit triggers" | First-party network MCP transport auth — adopt full OAuth 2.1 resource-server support (RFC 9728 PRM + RFC 8707), never a static token | A concrete remote / multi-tenant requirement OR MCP-client OAuth 2.1 becoming table-stakes among documented editors (criteria in ADR-0029 §"Revisit triggers") | (none — tracked in ADR) | (event-driven) |
| 0037 §"Considered & rejected" | A `--force-unsafe` egress valve on `mm context export` for `user` / `project_local` sources — today a secret refuses the export from every tier with no bypass | A concrete report of the own-machine case: a user shipping their own artifact to their own second machine and blocked by a secret they accept. The question then is whether "the same person on another machine" is a distinct destination class, not whether the valve should exist for handing files to other people (criteria in ADR-0037 §"Considered & rejected"; the gate itself is §4) | [#2298](https://github.com/memtomem/memtomem/issues/2298) | (event-driven) |
| 0037 §"Consequences" | Carrying non-ASCII artifact filenames in a bundle — v1's path grammar is an ASCII allowlist, so they are refused loudly | A report of an artifact that cannot be shared because of it. What has to be settled then is a Unicode normalization and collision policy, not a longer denylist (criteria in ADR-0037 §2 and §"Consequences") | [#2298](https://github.com/memtomem/memtomem/issues/2298) | (event-driven) |
| 0039 §"Open questions" §1 | Goal replacement as one reviewed operation, instead of `goal_resolve(superseded)` followed by `goal_set` | The two-call form proves error-prone in use, OR a non-goal record kind needs replacement; the design then owes a cross-tier reference to the old record and a replaced state that survives the successor's later changes (criteria in ADR-0039 §"Open questions") | (none — tracked in ADR) | (event-driven) |
| 0039 §"Open questions" §2 | Free-text supersession — retiring one fact inside a multi-fact day-file chunk | Something starts writing the existing assertion tables outside tests, OR a non-author asks for a free-text correction to retire an old note (criteria in ADR-0039 §"Open questions") | (none — tracked in ADR) | (event-driven) |
| 0039 §"Open questions" §3 | Scope/namespace attribution for review candidates, and grouping of similar notes across source files in `steward_brief` | A concrete need for a scoped candidate listing or for cross-file grouping; attribution and a bounded grouping detector are designed together (criteria in ADR-0039 §"Open questions") | (none — tracked in ADR) | (event-driven) |
| 0045 §"Open questions" §1 | Whether the bundled client configurations pass `--shared`, so that sessions share one daemon by default | Search latency beside a long index in one process has been measured AND the option has run in real client sessions long enough to report on (criteria in ADR-0045 §"Open questions") | [#3381](https://github.com/memtomem/memtomem/issues/3381) | (event-driven) |
| [0047 §Cleanup](0047-memory-file-lock-sidecars.md#cleanup) | A command to remove memory-file sidecars | Ownership and exclusion can be established for the entire sweep | [#2395](https://github.com/memtomem/memtomem/issues/2395) | (event-driven) |
| [0047 §Relocation](0047-memory-file-lock-sidecars.md#relocation) | Move the lock for managed memory files | A shared identity, compatible migration and missing-parent write guard are demonstrated for a concrete use case | [#2395](https://github.com/memtomem/memtomem/issues/2395) | (event-driven) |
| [0048 §"Not decided here" §2](0048-entity-graph-derived-at-read-time.md#not-decided-here) | Graph expansion inside search — using an entity's neighbours to widen or re-rank search candidates, as a new pipeline stage | A Quality Lab comparison of the expansion against the current pipeline has been run; the ADR asks for it first because a new stage has the blast radius of enabling `entity_boost` (ADR-0048 §"Not decided here") | (none — tracked in ADR) | (event-driven) |
| [0048 §"Not decided here" §3](0048-entity-graph-derived-at-read-time.md#not-decided-here) | Hub correction — a rarity-adjusted link weight in place of the raw shared-chunk count | A store shows a hub entity drowning the useful links (ADR-0048 §"Not decided here") | (none — tracked in ADR) | (event-driven) |
| [0049 §"Not decided here" §1](0049-code-citations-verified-at-read-time.md#not-decided-here) | Showing or using a citation's verdict in `mem_search` results | A latency budget for the Git calls and a Quality Lab comparison exist (ADR-0049 §"Not decided here") | (none — tracked in ADR) | (event-driven) |
| [0049 §"Not decided here" §2](0049-code-citations-verified-at-read-time.md#not-decided-here) | Calling `verify_code` from the `brief` and `harvest` workflows in place of the model's own path check | A release that carries `verify_code` is the one the plugins pin (ADR-0049 §"Not decided here") | (none — tracked in ADR) | (event-driven) |

## Adding a row

1. In the same PR that merges the deferred ADR, append a row here.
2. The Trigger column's "/ deadline" half is required if the ADR sets
   a calendar date; otherwise write "(event-driven)" in the Next review
   column.
3. If a tracking issue exists, link it. If not, the ADR section pointer
   in the Deferred question column is sufficient — but consider opening
   a tracking issue if the decision needs aggregated contributor signal
   (rather than a single trigger event).

## Signal collection

When a deferred question expects qualitative contributor signal (vs. a
crisp event trigger), maintainers can:

- Comment on the tracking issue with a quote + source link + date.
- Apply the `adr-feedback` label to any **non-tracker** PR / issue /
  discussion where the confusion surfaces, then copy the relevant quote
  to the tracking issue so signals don't get lost in closed-PR review
  threads. The tracker issue itself is the aggregation point, not a
  signal source — do not label it.

The tracking issue's body should enumerate which signal sources count
and what the adjudication rule is (see #922 for the canonical example).
