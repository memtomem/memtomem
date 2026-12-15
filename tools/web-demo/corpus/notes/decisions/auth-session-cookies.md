---
tags: [pinecrest, auth, security]
---
# Decision: session cookies instead of JWTs in localStorage

> Synthetic demo note for the fictional Pinecrest Planner project.

## Decision

Sign-in sets an `HttpOnly`, `Secure`, `SameSite=Lax` session cookie.
Session rows expire after 14 days of inactivity.

## Why

- A token in `localStorage` is readable by any injected script.
- Revoking a session is a single row delete, so "sign out everywhere" is easy.

## Follow-ups

- Every state-changing request carries the CSRF header from `/api/session`.
- Rotate the session id on privilege change (password reset, role change).
