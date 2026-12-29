# memtomem guides

Start with one successful memory round trip, then pick the task you need. The
guides are organized by outcome rather than by feature name.

<a id="set-up"></a>
## Start here

1. **[Getting Started](getting-started.md)** — install memtomem, run setup,
   save one memory, and find it again in under five minutes.
   - **Plugin-first path:** [Claude Code & Codex CLI plugin quickstart](plugin-quickstart.md)
     — save and find a memory from Claude Code or Codex CLI in 10–15 minutes.
   - **Korean plugin-first path:** [한국어 바이브코딩 빠른 시작](vibe-coding-getting-started-ko.md)
     — Claude Code 또는 Codex CLI에서 10~15분 안에 기억을 저장·검색합니다.
2. **[MCP Client Setup](mcp-clients.md)** — connect Claude Code, Cursor,
   Codex CLI, Antigravity, Windsurf, Claude Desktop, Gemini CLI, Kimi Code, or
   OpenCode.
   Client-specific deep dives:
   - [Claude Code](integrations/claude-code.md)
   - [Codex](integrations/codex.md)
   - [Kimi Code](integrations/kimi-code.md)
   - [Cursor](integrations/cursor.md)
   - [Claude Desktop](integrations/claude-desktop.md)
   - [OpenCode](integrations/opencode.md)
   - [Antigravity](mcp-clients.md#9-antigravity)
   - [Project workflows: handoff, brief, harvest](project-workflows.md)
   - [Cross-runtime handoff](integrations/cross-runtime-handoff.md)
   - [사용자 주도 멀티 코딩 에이전트 Handoff 운영 가이드](integrations/user-controlled-handoff-ko.md)
3. **[Use cases](use-cases.md)** — nine runnable scenarios for multi-tool
   developers, individual knowledge bases, and teams.
4. **[프로젝트 업무별 체험](workflow-packages-ko.md)** — 개발 작업 인계·제품 의사결정·
   온보딩·장애 해결 기록을 합성 자료로 체험하고 자기 자료로 반복 사용합니다.

## Work with memories

- **Save and search** — [Core memory tools](reference/core-memory-tools.md)
  covers `mm add`, `mm index`, `mm search`, `mem_add`, and `mem_search`.
- **Ask why code is the way it is** — [Ask why](why.md) covers `mm why`, which
  finds the reason in your memories and in the Git history. It works in any
  repository from the first day.
- **Bring in existing tool memory** — [Data, config & CLI](reference/data-config-cli.md)
  covers `mm ingest` for Claude, Codex, and Gemini/Antigravity memory, and
  the `import_obsidian` / `import_notion` actions of `mem_do` for Obsidian
  and Notion.
- **Organize and maintain** — [Organization & maintenance](reference/organization-maintenance.md)
  covers namespaces, deduplication, decay, tagging, and memory health.
- **Automate upkeep** — [Automation](reference/automation.md) covers policies
  and scheduled jobs.
- **Pin and review context** — [Pinned Context](pinned-context.md) covers
  pinned-first composition, the approval queue, and LangGraph `BaseStore`.
- **[Hybrid LangGraph Store](langgraph-hybrid-store.md)** — standalone SQLite
  JSON storage, BM25/dense/RRF retrieval, TTL, and search diagnostics.

<a id="tune"></a>
## Improve search quality

- **[Embeddings](embeddings.md)** — choose BM25-only, ONNX, Ollama, or OpenAI
  and switch models safely.
- **[Korean keyword search with agent plugins](korean-keyword-search.md)** —
  keep Korean keyword search working when an agent plugin starts the server.
- **[LLM Providers](llm-providers.md)** — enable optional query expansion,
  extraction, auto-tagging, and summaries.
- **[Configuration](configuration.md)** — understand config files,
  precedence, environment variables, and advanced tuning.
- **[Bounded chunking](bounded-chunking.md)** — exact token budgets from a
  local tokenizer, contextual chunk descriptions, and how each file type is
  split.

<a id="power-features"></a>
## Share and sync

- **[Context Gateway](context-gateway.md)** — keep one Store of Skills,
  Commands, and Subagents and push it to supported AI runtimes.
- **[Share project memory through git](team-shared-memory.md)**
  ([한국어](team-shared-memory-ko.md)) — set a repository up so that memories
  saved on different branches merge without a conflict.
- **[Multi-device sync](multi-device-sync.md)** — sync markdown memories
  across your own machines with a private git repository.

## Operate and recover

- **[Operations & troubleshooting](reference/operations.md)** — run the Web
  UI, diagnose indexing/search issues, audit historical content, and recover
  safely.
- **[Share one server between sessions](shared-daemon.md)** — opt in to one
  background server for several client sessions on macOS and Linux, check
  that a session joined, and stop it.
- **[Uninstalling memtomem](uninstall.md)** — remove the runtime while keeping
  or deleting stored data explicitly.
- **[Refreshing AnyIO](anyio-security-update.md)** — update an existing
  install after the AnyIO security advisories fixed in the lockfile.

<a id="reference--lifecycle"></a>
## Reference

- **[Reference index](reference.md)** — concepts, tool modes, MCP tools, and
  links to every topic reference.
