# LLM Providers

memtomem can optionally use an LLM to enhance several features. LLM is **disabled by default** — all core functionality (search, indexing, tagging) works without it.

> **A hosted LLM receives your note text.** When the configured endpoint is a hosted service
> (Anthropic, OpenAI, OpenRouter, or any server not on your machine), the features below send
> queries and chunk text to it. Session summaries are on by default, so once an LLM is enabled,
> `mem_session_end` without a `summary` sends the session's chunks; when its write provenance is
> missing or incomplete, that means its namespace and time window. An endpoint on `localhost`
> (Ollama, vLLM, LM Studio) keeps this on your machine unless a proxy or the local server
> forwards it. See
> [What leaves your machine](configuration.md#what-leaves-your-machine).

## Quick Start

The simplest path — local Ollama:

```bash
export MEMTOMEM_LLM__ENABLED=true
export MEMTOMEM_LLM__PROVIDER=ollama
# model defaults to gemma4:e2b, base_url to localhost:11434
```

## What LLM Powers

> **Experimental** — everything an LLM writes in the two tables below can
> change without a deprecation window. The heuristic modes beside it are
> supported. See [Stability](../../README.md#stability).

Enabling an LLM upgrades four features. Each degrades gracefully — if a call fails, the heuristic fallback (the "disabled" column) runs automatically. `mem_entity_scan` is the exception in what it keeps: the fallback still runs, but for a chunk whose call failed the scan discards its result and leaves the chunk's rows unchanged ([details](reference/organization-maintenance.md)). For entity extraction and auto-tagging an empty answer from the model is a failed call. For entity extraction, so is a reply that is neither exactly `NONE` nor contains at least one valid `TYPE|VALUE` line:

| Feature | LLM enabled | LLM disabled (default) |
|---------|-------------|------------------------|
| Query expansion (`strategy="llm"`) | LLM synonym generation | Disabled — original query used |
| Entity extraction (`mem_entity_scan`) | LLM structured extraction | Regex + pattern matching — also what the indexer runs inline on every chunk write |
| Auto-tagging (`mem_auto_tag`) | LLM semantic tagging | Keyword frequency heuristic |
| Consolidation (`auto_consolidate`) | LLM summary | Bullet-point extraction |

Three more features call an LLM only when their setting is on. Without a
provider, or when a call fails, no LLM text is produced and what the feature
shows falls back as noted:

| Feature | Turned on by | What the LLM produces |
|---------|--------------|-----------------------|
| Source summaries | `indexing.auto_summarize` (off by default) | A short summary per indexed file for the Web UI Sources tab, one call per changed file; without one the tab shows its heuristic excerpt |
| Chunk context | `indexing.enrich_chunk_context` (off by default; needs `indexing.hard_max_chunk_tokens`) | A 1–2 sentence description of each chunk's purpose, embedded with the chunk alongside its structural context; the structural context alone is kept when no description is produced |
| Session summaries | `session_summary.auto` (on by default) | A summary chunk written when `mem_session_end` is called without a `summary` and the session wrote at least `session_summary.min_chunks` chunks (5 by default); a session too large for `session_summary.max_input_chars` is skipped. `mm session end --auto` does not use the LLM: it writes an event-count line |

## Search with an English translation

Use `mm search --translate en` when an original query might miss evidence in
English documents. The command sends the original query to the configured LLM.
If you use a hosted provider, that service receives the original query text.
The command searches both the original and English wording with the same filters,
merges their ranks, and deduplicates matches by chunk. If the LLM is unavailable,
times out, or returns an empty translation, the command emits a warning to
stderr and returns the original results.

```bash
mm search "캐시 무효화 방식을 왜 바꿨지?" --translate en
```

To keep the translation on your machine, configure a local provider such as
Ollama. For example, use `MEMTOMEM_LLM__MODEL=qwen3.5:4b` if that model is
installed in your local Ollama server. The first request after Ollama unloads
the model can take longer while it reloads. The translation step uses the
configured LLM time limit, `MEMTOMEM_LLM__TIMEOUT` (60 seconds by default).
This option is available on the standalone `mm search` command.

## Supported Providers

### Ollama (local, default)

```bash
export MEMTOMEM_LLM__ENABLED=true
export MEMTOMEM_LLM__PROVIDER=ollama
export MEMTOMEM_LLM__MODEL=gemma4:e2b      # default when empty
export MEMTOMEM_LLM__BASE_URL=http://localhost:11434
```

Every request to Ollama carries `think: false`. Ollama counts a thinking model's reasoning
against the token limit of the call, and `gemma4:e2b` is a thinking model, so with thinking
on it could use the whole limit and answer with nothing. There is no setting to turn it
back on.

### OpenAI (cloud)

```bash
export MEMTOMEM_LLM__ENABLED=true
export MEMTOMEM_LLM__PROVIDER=openai
export MEMTOMEM_LLM__MODEL=gpt-4.1-mini    # default when empty
export MEMTOMEM_LLM__BASE_URL=https://api.openai.com
export MEMTOMEM_LLM__API_KEY=sk-...
```

### Anthropic (cloud)

```bash
export MEMTOMEM_LLM__ENABLED=true
export MEMTOMEM_LLM__PROVIDER=anthropic
export MEMTOMEM_LLM__MODEL=claude-haiku-4-5-20251001
export MEMTOMEM_LLM__API_KEY=sk-ant-...
```

## OpenAI-Compatible Endpoints

The `openai` provider works with **any server** that implements `/v1/chat/completions` — not just OpenAI's cloud API. Set `MEMTOMEM_LLM__PROVIDER=openai` and point `MEMTOMEM_LLM__BASE_URL` at your server.
memtomem adds the `/v1/chat/completions` path itself, so give the server's root; an address
ending in `/v1`, as these servers print it, also works, because memtomem drops that one
trailing `/v1` before adding its own path.

### LM Studio

```bash
export MEMTOMEM_LLM__ENABLED=true
export MEMTOMEM_LLM__PROVIDER=openai
export MEMTOMEM_LLM__BASE_URL=http://localhost:1234
export MEMTOMEM_LLM__MODEL=<loaded-model-name>
# No API key needed for local LM Studio
```

### vLLM

```bash
# Start vLLM: vllm serve meta-llama/Llama-3.1-8B-Instruct --port 8000

export MEMTOMEM_LLM__ENABLED=true
export MEMTOMEM_LLM__PROVIDER=openai
export MEMTOMEM_LLM__BASE_URL=http://localhost:8000
export MEMTOMEM_LLM__MODEL=meta-llama/Llama-3.1-8B-Instruct
```

### OpenRouter

```bash
export MEMTOMEM_LLM__ENABLED=true
export MEMTOMEM_LLM__PROVIDER=openai
export MEMTOMEM_LLM__BASE_URL=https://openrouter.ai/api
export MEMTOMEM_LLM__API_KEY=sk-or-v1-...
export MEMTOMEM_LLM__MODEL=meta-llama/llama-3.1-8b-instruct
```

### Other Compatible Servers

Any server implementing `/v1/chat/completions` works:

- **text-generation-webui**: enable `--api`, `MEMTOMEM_LLM__BASE_URL=http://localhost:5000`
- **LocalAI**: `MEMTOMEM_LLM__BASE_URL=http://localhost:8080`

### MCP Config Example

Add the following to your editor's MCP config file — e.g.,
`~/.cursor/mcp.json` (Cursor),
`~/.codeium/windsurf/mcp_config.json` (Windsurf),
`~/Library/Application Support/Claude/claude_desktop_config.json`
(Claude Desktop), `~/.gemini/config/mcp_config.json`
(Antigravity CLI — or run `agy mcp add`; see
[mcp-clients.md](mcp-clients.md#9-antigravity)), or
`~/.gemini/settings.json` (Gemini CLI; consumer free/Pro/Ultra service ended
2026-06-18, while enterprise licenses and paid API keys remain supported). For
Claude Code, use `claude mcp add` instead of editing a file. See
[MCP Client Configuration](mcp-clients.md) for the full list.

When this entry is for a client that runs memtomem's `harvest` workflow and
reads this JSON shape (a Claude Code project `.mcp.json`, Kimi Code,
Antigravity CLI), also keep `"MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"`
in its `env` block. Codex and OpenCode use their own formats, shown in
[Codex CLI](mcp-clients.md#7-codex-cli) and [OpenCode](mcp-clients.md#8-opencode).

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": [],
      "env": {
        "MEMTOMEM_LLM__ENABLED": "true",
        "MEMTOMEM_LLM__PROVIDER": "openai",
        "MEMTOMEM_LLM__BASE_URL": "http://localhost:1234",
        "MEMTOMEM_LLM__MODEL": "loaded-model-name"
      }
    }
  }
}
```

## Configuration Reference

See [`configuration.md#llm`](configuration.md#llm) for the complete `MEMTOMEM_LLM__*` environment variable reference. Provider defaults when `MEMTOMEM_LLM__MODEL` is empty: ollama → `gemma4:e2b`, openai → `gpt-4.1-mini`, anthropic → `claude-haiku-4-5-20251001`.

## Troubleshooting

- **"Cannot connect to …"** — check `MEMTOMEM_LLM__BASE_URL` and that the server is running
- **"Authentication failed"** — verify `MEMTOMEM_LLM__API_KEY`
- **"Model not found" (Ollama)** — run `ollama pull <model>`
- **Consolidation falls back to heuristic** — LLM error is logged; check provider health
- **Query expansion adds latency** — expansion has a 3-second hard timeout; consider switching to `strategy="tags"` if LLM is consistently slow
