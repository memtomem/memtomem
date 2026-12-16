---
tags: [pinecrest, debugging, testing]
---
# Flaky test: due-date badge off by one day

> Synthetic demo note for the fictional Pinecrest Planner project.

`test_due_badge_today` failed only in CI runs after 15:00 UTC.

The badge compared a UTC date with the user's local date. CI runs in UTC, the
fixture user lived in UTC+9, so after 15:00 UTC their "today" was already
tomorrow.

Fix: compute "today" in the user's time zone, and freeze time with
`time_machine` in the test (`2026-03-04T23:30:00+09:00`).
