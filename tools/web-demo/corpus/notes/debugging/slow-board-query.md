---
tags: [pinecrest, debugging, performance, storage]
---
# Slow board load on large workspaces

> Synthetic demo note for the fictional Pinecrest Planner project.

Boards with 5,000+ cards took 3.2 s to open.

`EXPLAIN QUERY PLAN` showed a full scan of `cards` for the archived filter.
Adding a partial index `ON cards(board_id, position) WHERE archived = 0`
brought the load to 140 ms. Comments are now fetched lazily per card.
