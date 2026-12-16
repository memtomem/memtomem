---
tags: [pinecrest, debugging, realtime]
---
# Postmortem: live board stopped updating after laptop sleep

> Synthetic demo note for the fictional Pinecrest Planner project.

## Symptom

After a laptop woke from sleep, the board showed stale cards until a reload.
No error appeared in the console.

## Cause

The WebSocket was half-open: the browser still reported `OPEN`, but the
server had dropped the connection after its 60 s idle timeout.

## Fix

- Client sends a ping every 25 s and reconnects when no pong arrives in 10 s.
- On reconnect the client asks for changes since its last event id.

## Lesson

Treat "no messages" as a signal; a socket can look healthy while being dead.
