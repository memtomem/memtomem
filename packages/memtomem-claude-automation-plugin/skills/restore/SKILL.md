---
name: restore
description: Bring back the notes that the last quiet memory undo removed
disable-model-invocation: true
allowed-tools: Bash(uv run --no-project python "${CLAUDE_PLUGIN_ROOT}/bin/quiet_memory.py" *)
---

The restore has already run. Its result:

```!
uv run --no-project python "${CLAUDE_PLUGIN_ROOT}/bin/quiet_memory.py" --data "${CLAUDE_PLUGIN_DATA}" --session "${CLAUDE_SESSION_ID}" restore
```

Tell the user that result as it is. Do not run it again.
