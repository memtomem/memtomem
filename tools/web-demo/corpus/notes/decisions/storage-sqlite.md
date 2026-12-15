---
tags: [pinecrest, architecture, storage]
---
# Decision: keep task data in SQLite with WAL

> Synthetic demo note for the fictional Pinecrest Planner project.

## Context

Pinecrest Planner started on a JSON file per board. Once boards passed a few
hundred cards, saves took over a second and two browser tabs could overwrite
each other's edits.

## Decision

Store boards, cards and comments in one SQLite database in WAL mode.
Each write runs in a short transaction; reads never block writes.

## Consequences

- Backups are a single file copy taken with the `.backup` API, never `cp`.
- Migrations live in `migrations/NNNN_name.sql` and run at startup.
- We revisit this if a team needs more than one writer machine.
