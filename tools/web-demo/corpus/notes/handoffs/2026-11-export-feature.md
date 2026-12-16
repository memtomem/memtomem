---
tags: [pinecrest, handoff, export]
---
# Handoff: CSV export for boards

> Synthetic demo note for the fictional Pinecrest Planner project.

## Done

- `GET /api/boards/{id}/export.csv` streams rows; tested with 20k cards.
- Column order matches the import template.

## Next

- Add the export button to the board menu (design in PC-1431).
- Escape cells starting with `=`, `+`, `-`, `@` to avoid formula injection.

## Watch out

The streaming response must set `Content-Disposition`, or Safari opens the
CSV inline instead of downloading it.
