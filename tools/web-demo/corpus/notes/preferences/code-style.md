---
tags: [pinecrest, preferences, python]
---
# Coding preferences

> Synthetic demo note for the fictional Pinecrest Planner project.

## Python

- Type hints on every public function; run `mypy --strict` on `pinecrest/core`.
- Prefer `pathlib.Path` over `os.path`.
- Tests use `pytest` fixtures, not `unittest.TestCase`.

## Frontend

- Plain ES modules, no framework for the settings pages.
- Every user-facing string goes through the i18n table.

## Reviews

- One focused change per pull request; explain the "why" in the description.
