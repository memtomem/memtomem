# Claude Desktop x memtomem Integration Guide

**Audience**: Claude Desktop users building a personal knowledge base
**Prerequisites**: memtomem installation complete ([Quick Start](../getting-started.md)), Claude Desktop installed
**Estimated Time**: About 10 minutes

---

## Overview

Claude Desktop is Anthropic's conversational AI assistant app
that can connect external tools through MCP servers.
Connect memtomem to search your notes, research materials, and documents from Claude Desktop. Enable embeddings to **search by meaning**.

### Role Separation Between the Two Systems

| Purpose | Responsible System |
|---------|--------------------|
| Conversational AI assistant | Claude Desktop built-in |
| Personal knowledge base search | memtomem (`mem_search`) |
| Note/document indexing | memtomem (`mem_index`) |
| Memory management | memtomem MCP tools |
| Code pattern indexing (Markdown, JSON/YAML/TOML, Python/JS/TS) | memtomem (`mem_index`) |

---

## Step 1: MCP Registration

### macOS

Edit the `~/Library/Application Support/Claude/claude_desktop_config.json` file:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": []
    }
  }
}
```

### Windows

Edit the `%APPDATA%\Claude\claude_desktop_config.json` file:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": []
    }
  }
}
```

Restart Claude Desktop after configuring.

> If your configuration already contains `mcpServers`, add the `"memtomem"` key to that object.
>
> The server reads `~/.memtomem/config.json`. Add an `env` block only when
> this client should intentionally override saved settings.

---

## Step 2: Verify Connection

In Claude Desktop chat:

```
Call the mem_status tool and tell me the memtomem connection status
```

Example of a successful response:
```
memtomem status:
  - Storage backend: SQLite
  - Total chunks: 0 (not yet indexed)
  - Embedding model: none (keyword-only — configure a provider for semantic search)
```

Or skip the editor and run the same check directly:

```bash
mm status
```

`mm status` prints the same output as `mem_status`. Use it when
Claude Desktop hasn't reconnected yet, or for scripted health checks.

> **If tools are not visible**: Fully quit Claude Desktop (Cmd+Q / Alt+F4) and relaunch. Settings may not be reflected if background processes remain.

---

## Step 3: First Indexing

```
Index my ~/notes directory
```

Agent:
```
mem_index(path="~/notes", recursive=True)
→ Indexing complete:
  - Files scanned: 47
  - Total chunks: 1284
  - Indexed: 1284
  - Skipped (unchanged): 0
  - Deleted (stale): 0
  - Duration: 3200ms
```

---

## Tool Usage Guidelines

You can guide the role in Claude Desktop conversations as follows:

```
Follow these rules:
- When something needs to be found in my notes or documents → use the mem_search tool
- When saving a new memo → use the mem_add tool
- When checking recently added records → use the mem_recall tool
- When asking about past records ("previously", "what was it" etc.) → check conversation history first, if not found use mem_search for semantic search, and synthesize both results in the response
```

---

## Usage Scenarios

### Scenario A: Personal Note/Memo Search

Search notes managed as markdown during conversations.

```
User: "Find the budget-related content from last month's meeting notes"

Agent:
mem_search("meeting budget")
→ Returns chunks from notes/2026-02-meeting.md
→ "Found it in the February 15 meeting notes: Q2 budget is ..."
```

### Scenario B: Research Material Management

Organize papers or articles as markdown and search them.

```
User: "Do I have notes about the Transformer attention mechanism?"

Agent:
mem_search("Transformer attention mechanism")
→ Returns chunks from notes/research/transformer-notes.md
→ "Found related notes: Self-attention is ..."
```

---

## Built-in Features vs memtomem Comparison

| Feature | Claude Desktop Built-in | memtomem |
|---------|------------------------|---------|
| Conversational AI | **Built-in** (Claude model) | None (complementary area) |
| Hybrid search | None | Keyword (BM25) + semantic (vector), fused with RRF |
| Markdown indexing | None | Heading-aware chunking (splits Markdown at headings) |

*New to these terms? **BM25** is keyword search, **dense (vector)** is meaning-based search, and **RRF** (Reciprocal Rank Fusion) merges the two — see the [Reference glossary](../reference.md#glossary).*

## Frequently Asked Questions

**Q: Does this reduce Claude Desktop's own features?**
No. Claude Desktop can use the memtomem MCP tools alongside its built-in features.

**Q: Do I need to install Ollama locally?**
No. The default is keyword-only search (BM25, `MEMTOMEM_EMBEDDING__PROVIDER=none`) — no embedding model or server required. Semantic search is opt-in via one of three providers: ONNX (`provider=onnx`, local, no server), Ollama (`provider=ollama`, local and free, must be installed locally), or OpenAI (`provider=openai`, cloud, needs an API key).

**Q: Are indexed notes sent to Anthropic's servers?**
Claude Desktop sends the conversation to Anthropic. This includes any search results, excerpts, and file contents returned by memtomem tools.

memtomem stores and indexes notes locally. By default, it sends no note text to external providers. ONNX and a local Ollama server keep indexing and search on your machine.

If you enable OpenAI embeddings, OpenAI receives every note you index. A cloud LLM receives text for the features you use. The Cohere reranker receives every candidate of each search it reranks, including notes omitted from the results. See [What leaves your machine](../configuration.md#what-leaves-your-machine).

**Q: Does it work on Windows?**
Yes. On Windows, make sure you can run `memtomem-server` and use `%APPDATA%\Claude\claude_desktop_config.json` as the configuration file.

---

## Next Steps

- [Reference](../reference.md) — Complete feature reference
- [Configuration](../configuration.md) — All `MEMTOMEM_*` environment variables
