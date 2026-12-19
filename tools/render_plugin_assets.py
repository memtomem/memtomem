#!/usr/bin/env python3
"""Render the shipped Claude, Codex, Kimi, OpenCode, Hermes, Antigravity, Cursor, and OpenClaw
assets from one contract."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "packages" / "memtomem-plugin-assets"
CONTRACT = ASSETS / "contract.toml"
CLAUDE_ROOT = ROOT / "packages" / "memtomem-claude-plugin"
CODEX_ROOT = ROOT / "plugins" / "memtomem"
KIMI_ROOT = ROOT / "packages" / "memtomem-kimi-skills"
OPENCODE_ROOT = ROOT / "packages" / "opencode-memtomem"
HERMES_ROOT = ROOT / "packages" / "memtomem-hermes-plugin"
ANTIGRAVITY_ROOT = ROOT / "packages" / "memtomem-antigravity-plugin"
CURSOR_ROOT = ROOT / "packages" / "memtomem-cursor-plugin"
CURSOR_MARKETPLACE = ROOT / ".cursor-plugin" / "marketplace.json"
# OpenClaw installs this as a Codex-format bundle: ClawHub publishes bundles only under a
# Codex, Claude or Cursor marker, not the Agent Plugins `plugin.json` the Hermes package uses.
# Not `packages/memtomem-openclaw-plugin/`, which .gitignore keeps for a native plugin.
OPENCLAW_ROOT = ROOT / "packages" / "memtomem-openclaw-bundle"
HERMES_MEMORY_ROOT = ROOT / "packages" / "memtomem-hermes-memory"
PROJECT_WORKFLOWS_GUIDE = ROOT / "docs" / "guides" / "project-workflows.md"

_GUIDE_VERSIONS_START = "<!-- plugin-versions:start -->"
_GUIDE_VERSIONS_END = "<!-- plugin-versions:end -->"
_GUIDE_VERSIONS_BLOCK = re.compile(
    rf"(?m)^{re.escape(_GUIDE_VERSIONS_START)}\n(?:.*?\n)?{re.escape(_GUIDE_VERSIONS_END)}$",
    re.DOTALL,
)
_GUIDE_PLUGINS = ("claude", "codex", "opencode", "kimi", "antigravity", "cursor")

# Workflow sources may carry scope variants: a host that starts the server inside the
# user's project renders the `project` blocks, one that starts it elsewhere (no project
# context) renders the `user` blocks. Text outside a block is shared by all of them.
# `bound` is a host that starts the server elsewhere but binds it to the project with
# `mem_project_bind`: it renders the `project` blocks plus the `bound` blocks, which carry
# the bind step. A workflow's contract `scopes` names the renders it ships in.
SCOPES = ("project", "user", "bound")
_SCOPE_OPEN = re.compile(r"<!-- scope:([a-z]+) -->")
_SCOPE_CLOSE = "<!-- /scope -->"
# Each line with its own terminator; the last may have none.
_LINES = re.compile(r"[^\n]*\n|[^\n]+\Z")


def _select_scope(text: str, scope: str) -> str:
    """Keep the shared text and the ``scope`` blocks of a workflow source.

    A ``bound`` render also keeps the ``project`` blocks: it is the project render with
    the bind step added.

    Marker lines are dropped together with their own line ending and every other
    line is kept byte for byte, so a source without markers renders unchanged.
    Lines end at ``\\n`` only: ``str.splitlines`` also breaks on U+0085 and friends.
    Workflow sources use HTML comments for markers only, so any other ``<!--`` or
    ``-->`` (a misspelt or multi-line marker) is an error rather than shipped text.
    """
    if scope not in SCOPES:
        raise ValueError(f"unknown render scope {scope!r}")
    kept: list[str] = []
    current: str | None = None
    for number, line in enumerate(_LINES.findall(text), 1):
        bare = line.rstrip("\r\n")
        if match := _SCOPE_OPEN.fullmatch(bare):
            if current is not None:
                raise ValueError(f"line {number}: nested scope block")
            if match.group(1) not in SCOPES:
                raise ValueError(f"line {number}: unknown scope {match.group(1)!r}")
            current = match.group(1)
            continue
        if bare == _SCOPE_CLOSE:
            if current is None:
                raise ValueError(f"line {number}: /scope without an open block")
            current = None
            continue
        if "<!--" in line or "-->" in line:
            raise ValueError(f"line {number}: malformed scope marker or stray HTML comment")
        if current is None or current == scope or (scope == "bound" and current == "project"):
            kept.append(line)
    if current is not None:
        raise ValueError(f"unterminated scope:{current} block")
    return "".join(kept)


def _workflow_body(workflow_id: str, scope: str) -> str:
    source = ASSETS / "workflows" / f"{workflow_id}.md"
    return _render_workflow(source.read_text(encoding="utf-8"), scope)


def _render_workflow(text: str, scope: str) -> str:
    """``_select_scope``, refusing a ``bound`` render of a source without a bind step.

    Without a ``bound`` block the render would be the project render, shipped to a host
    whose server has no project until something binds it.
    """
    if scope == "bound" and "bound" not in {m.group(1) for m in _SCOPE_OPEN.finditer(text)}:
        raise ValueError("a bound render needs a scope:bound block")
    return _select_scope(text, scope)


def _q(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _yaml_q(value: str) -> str:
    return _q(value)


_RANGE_PLACEHOLDER = "<K>"


def claude_host_grants(workflow: dict) -> list[str]:
    """The workflow's Claude ``Bash(...)`` grants, with each range expanded to literals.

    A range is ``{template, stop}``: the template holds ``<K>`` exactly once and yields one
    grant per K in ``range(stop)``. Tests read this list, not the contract's raw fields, so a
    guard sees every grant the Claude skill ships.
    """
    grants = list(workflow.get("claude_host_tools", []))
    for spec in workflow.get("claude_host_tool_ranges", []):
        template, stop = spec["template"], spec["stop"]
        if template.count(_RANGE_PLACEHOLDER) != 1:
            raise ValueError(f"range template must hold {_RANGE_PLACEHOLDER} once: {template!r}")
        if not isinstance(stop, int) or isinstance(stop, bool) or stop < 1:
            raise ValueError(f"range stop must be a positive integer: {stop!r}")
        grants.extend(template.replace(_RANGE_PLACEHOLDER, str(k)) for k in range(stop))
    return grants


def _allowed_tools(workflow: dict) -> str:
    names: list[str] = []
    for tool in workflow["tools"]:
        names.extend(
            [
                f"mcp__plugin_memtomem_memtomem__{tool}",
                f"mcp__memtomem__{tool}",
            ]
        )
    names.extend(claude_host_grants(workflow))
    return ", ".join(names)


def _input_fallback(workflow: dict) -> list[str]:
    kind = workflow["input_kind"]
    if workflow.get("input_optional"):
        # The workflow defines what runs without the input, so neither asking nor
        # refusing is right: both would keep the no-input mode from ever running.
        mode = workflow["input_optional_mode"]
        return [
            f"If the request does not specify the {kind}, do not ask and do not stop: run the",
            f"{mode} mode described below, in an interactive or a non-interactive context.",
            f"A request that does specify the {kind} proceeds normally.",
            "",
        ]
    # Interactive sessions ask; non-interactive contexts must neither stall on a
    # question nobody will answer nor guess — they stop with a machine-readable
    # refusal instead. Both outcomes hang off the same condition in one sentence:
    # split across two, the refusal reads as unconditional and a subagent that
    # *was* given the input stops anyway. Shared by every render target so the
    # four harnesses agree.
    return [
        f"If the request does not clearly specify the {kind}, ask before calling a tool — and",
        "in a non-interactive context (a subagent or scripted run with nobody to ask), do not",
        f"stall and do not guess: stop and report `insufficient_input` naming the missing {kind}.",
        f"A request that does specify the {kind} proceeds normally in either context.",
        "",
    ]


def _claude_skill(workflow: dict, body: str) -> str:
    frontmatter = [
        "---",
        f"name: {workflow['id']}",
        f"description: {workflow['description']}",
    ]
    if hint := workflow.get("argument_hint"):
        # Quoted: a bare "[a] [b]" is not valid YAML, and a bare "[a]" is a list.
        frontmatter.append(f"argument-hint: {_yaml_q(hint)}")
    frontmatter.append(f"allowed-tools: {_allowed_tools(workflow)}")
    if not workflow["implicit"]:
        frontmatter.append("disable-model-invocation: true")
    frontmatter.extend(["---", "", f"# {workflow['title']}", ""])
    if workflow["id"] != "status":
        frontmatter.append(f"Use `$ARGUMENTS` as the {workflow['input_kind']}.")
        frontmatter.extend(_input_fallback(workflow))
    return "\n".join(frontmatter) + body.strip() + "\n"


def _input_instruction(workflow: dict) -> str:
    """The first line of a portable or OpenCode skill, saying where its input comes from.

    A workflow derives its input from the request by default. One that stores the user's own
    words (``input_verbatim``, `remember`) must not: a model told to derive a stated text
    rewords it, and the reworded text is what the memory then says (#3933).
    """
    kind = workflow["input_kind"]
    if workflow.get("input_verbatim"):
        return (
            f"Take the {kind} from the current user request. When the request states it "
            "(after a colon, in quotes, or as the sentence the user asks to keep), save that "
            "text exactly as written: do not reword, translate, summarize or correct it, and "
            "leave out the words that only ask for the save. Derive it from the conversation "
            "only when the request points at something said earlier."
        )
    return f"Derive the {kind} from the current user request."


def _portable_skill(workflow: dict, body: str, extra_frontmatter: tuple[str, ...] = ()) -> str:
    lines = [
        "---",
        f"name: {workflow['codex_name']}",
        f"description: {workflow['description']}",
        *extra_frontmatter,
        "---",
        "",
        f"# {workflow['title']}",
        "",
    ]
    if workflow["id"] != "status":
        lines.append(_input_instruction(workflow))
        lines.extend(_input_fallback(workflow))
    return "\n".join(lines) + body.strip() + "\n"


def _openai_yaml(workflow: dict) -> str:
    implicit = "true" if workflow["implicit"] else "false"
    return (
        "interface:\n"
        f"  display_name: {_yaml_q(workflow['ui_name'])}\n"
        f"  short_description: {_yaml_q(workflow['ui_description'])}\n"
        f"  default_prompt: {_yaml_q(workflow['default_prompt'])}\n"
        "policy:\n"
        f"  allow_implicit_invocation: {implicit}\n"
    )


def _opencode_body(body: str, tools: list[str]) -> str:
    for tool in tools:
        body = body.replace(f"`{tool}`", f"`memtomem_{tool}`")
    return body


def _opencode_skill(workflow: dict, body: str, version_range: str) -> str:
    lines = [
        "---",
        f"name: {workflow['codex_name']}",
        f"description: {workflow['description']}",
        "license: Apache-2.0",
        f"compatibility: OpenCode {version_range}",
        "metadata:",
        "  provider: memtomem",
        "---",
        "",
        f"# {workflow['title']}",
        "",
    ]
    if workflow["id"] != "status":
        lines.append(_input_instruction(workflow))
        lines.extend(_input_fallback(workflow))
    return "\n".join(lines) + _opencode_body(body, workflow["tools"]).strip() + "\n"


def _opencode_generated(contract: dict) -> str:
    commands = {}
    for workflow in contract["workflows"]:
        body = _workflow_body(workflow["id"], "project")
        prompt = _opencode_body(body, workflow["tools"]).strip()
        prefix = f"Use the memtomem {workflow['id']} workflow."
        if workflow["id"] != "status":
            fallback = "\n".join(_input_fallback(workflow)).rstrip("\n")
            prompt = f"{prefix}\n\nUser input: $ARGUMENTS\n\n{fallback}\n\n{prompt}"
        else:
            prompt = f"{prefix}\n\n{prompt}"
        commands[f"memtomem-{workflow['id']}"] = {
            "description": workflow["description"],
            "template": prompt,
        }
    payload = json.dumps(commands, indent=2, ensure_ascii=False)
    core = contract["core"]
    opencode = contract["opencode"]
    return (
        "// Generated by tools/render_plugin_assets.py. Do not edit.\n"
        f"export const CORE_VERSION = {_q(core['version'])};\n"
        f"export const MCP_REQUIREMENT = {_q(_mcp_requirement(core))};\n"
        f"export const MCP_LAUNCH_ARGS = {json.dumps(_pinned_python_args(contract))} as const;\n"
        f"export const TOOL_MODE = {_q(core['tool_mode'])};\n"
        f"export const LAUNCH_ENV = {json.dumps(_launch_env(core))} as const;\n"
        f"export const MCP_TIMEOUT_MS = {opencode['mcp_timeout_ms']};\n"
        f"export const OPENCODE_COMMANDS = {payload} as const;\n"
        "export const OPENCODE_READ_SKILLS = [\n"
        + "".join(
            f"  {_q(workflow['codex_name'])},\n"
            for workflow in contract["workflows"]
            if workflow["implicit"] and workflow["effect"] == "read"
        )
        + "] as const;\n"
    )


def _mcp_requirement(core: dict) -> str:
    extras = ",".join(core["mcp_extras"])
    return f"memtomem[{extras}]=={core['version']}"


def _launch_env(core: dict) -> dict[str, str]:
    return {
        "MEMTOMEM_TOOL_MODE": core["tool_mode"],
        # The harvest workflow's coverage tool, by name: the skill's allowlist can then
        # carry that one tool instead of mem_do, which reaches every registered action.
        "MEMTOMEM_EXTRA_TOOLS": ",".join(core["extra_tools"]),
        # ONNX Runtime 1.29+ uploads telemetry from official Linux and macOS builds unless
        # this is truthy before it initializes (#2664). uvx resolves onnxruntime fresh, so
        # the launch env carries it for every core version the plugins pin.
        "ORT_DISABLE_TELEMETRY": "1",
    }


def _pinned_python_args(contract: dict) -> list[str]:
    # Every bundle's launch line. Without --python, uv resolves a requirement that names
    # an extra against whatever Python it finds first; on a Mac with only the Command
    # Line Tools 3.9 the server never starts.
    return [
        "--python",
        contract["hermes"]["python"],
        "--from",
        _mcp_requirement(contract["core"]),
        "memtomem-server",
    ]


def _hermes_args(contract: dict) -> list[str]:
    # The shared launch plus a floor on huggingface-hub, placed before the command. The
    # flag in the env below stops the library opening a saved login only from that
    # release on (see `hub_floor` in the contract).
    *options, command = _pinned_python_args(contract)
    return [*options, "--with", contract["hermes"]["hub_floor"], command]


def _hermes_mcp_config(contract: dict) -> str:
    payload = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
        "mcpServers": {
            "memtomem": {
                "type": "stdio",
                "command": "uvx",
                "args": _hermes_args(contract),
                # Hermes's plugin catalog does not list a plugin that reads `.env` files
                # or another tool's login itself (rule 11). The server otherwise parses the
                # nearest `.env`, normally ~/.env, and its Hugging Face downloads send the
                # login `hf auth login` saved. Hermes passes an entry's own `env` through
                # its filter.
                "env": {
                    **_launch_env(contract["core"]),
                    "PYTHON_DOTENV_DISABLED": "1",
                    "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
                },
            }
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def _pinned_mcp_config(contract: dict) -> str:
    # The Claude Code, Codex, Antigravity and Cursor bundles. No "type": agy takes the
    # transport from the fields ("command" = stdio), and `agy plugin validate --strict`
    # fails on the key as an unknown field. Cursor reads the same shape; its own
    # Playwright plugin omits "type" too.
    payload = {
        "mcpServers": {
            "memtomem": {
                "command": "uvx",
                "args": _pinned_python_args(contract),
                "env": _launch_env(contract["core"]),
            }
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def _openclaw_mcp_config(contract: dict) -> str:
    # OpenClaw starts a bundle's stdio server in the plugin's config directory, so the
    # server would otherwise parse the nearest `.env` above its installed module (normally
    # ~/.env) and take its MEMTOMEM_* keys. No "type": OpenClaw takes the transport from
    # the fields, as it does for the Codex bundle's own `.mcp.json`.
    payload = {
        "mcpServers": {
            "memtomem": {
                "command": "uvx",
                "args": _pinned_python_args(contract),
                "env": {**_launch_env(contract["core"]), "PYTHON_DOTENV_DISABLED": "1"},
            }
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def _openclaw_bundle_manifest(contract: dict) -> str:
    payload = {
        "name": "memtomem",
        "version": contract["plugins"]["openclaw_version"],
        "description": (
            "Markdown-first long-term memory shared across your agents: one local memtomem "
            "store, searchable from OpenClaw, Claude Code, Codex CLI and Hermes."
        ),
        "author": {"name": "memtomem", "url": "https://github.com/memtomem"},
        "homepage": "https://github.com/memtomem/memtomem",
        "repository": "https://github.com/memtomem/memtomem",
        "license": "Apache-2.0",
        "keywords": ["memory", "mcp", "long-term-memory", "local-first", "markdown"],
        "skills": "./skills/",
        "mcpServers": "./.mcp.json",
    }
    return json.dumps(payload, indent=2) + "\n"


def _openclaw_catalog_manifest() -> str:
    # ClawHub reads the package's category from a root `openclaw.plugin.json` and its name
    # from `id` (without one, the folder name); OpenClaw still installs the folder as a
    # Codex bundle. One category per release, or ClawHub picks one itself.
    payload = {"id": "memtomem", "categories": ["memory"]}
    return json.dumps(payload, indent=2) + "\n"


def _antigravity_plugin_manifest(contract: dict) -> str:
    payload = {
        "name": "memtomem",
        "version": contract["plugins"]["antigravity_version"],
        "description": (
            "Markdown-first long-term memory shared across your coding agents: one local "
            "memtomem store, searchable from Antigravity, Claude Code, Codex CLI and Kimi Code."
        ),
    }
    return json.dumps(payload, indent=2) + "\n"


def _cursor_plugin_manifest(contract: dict) -> str:
    payload = {
        "name": "memtomem",
        "displayName": "memtomem",
        "version": contract["plugins"]["cursor_version"],
        "description": (
            "Markdown-first long-term memory shared across your coding agents: one local "
            "memtomem store, searchable from Cursor, Claude Code, Codex CLI and Antigravity."
        ),
        "author": {"name": "memtomem", "url": "https://github.com/memtomem"},
        "homepage": "https://github.com/memtomem/memtomem",
        "repository": "https://github.com/memtomem/memtomem",
        "license": "Apache-2.0",
        "logo": "assets/icon.png",
        "keywords": ["memory", "semantic-search", "rag", "mcp", "markdown"],
        "category": "productivity",
        "skills": "./skills/",
        "mcpServers": "./mcp.json",
    }
    return json.dumps(payload, indent=2) + "\n"


def _cursor_marketplace() -> str:
    # No per-entry "version": the plugin manifest is the one place the version lives, and
    # the marketplace schema in cursor/plugins (ae5650f) closes an entry to name, source,
    # description and minClientVersions.
    payload = {
        "name": "memtomem",
        "owner": {"name": "memtomem", "url": "https://github.com/memtomem"},
        "metadata": {"description": "Markdown-first long-term memory for coding agents"},
        "plugins": [
            {
                "name": "memtomem",
                "source": CURSOR_ROOT.relative_to(ROOT).as_posix(),
                "description": "Search, recall, save, and index Markdown-first agent memory",
            }
        ],
    }
    return json.dumps(payload, indent=2) + "\n"


def _hermes_plugin_manifest(contract: dict) -> str:
    payload = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "memtomem",
        "version": contract["plugins"]["hermes_version"],
        "description": (
            "Markdown-first long-term memory shared across your coding agents: one local "
            "memtomem store, searchable from Hermes, Claude Code, Codex CLI and Kimi Code."
        ),
        "author": {"name": "memtomem"},
        "homepage": "https://github.com/memtomem/memtomem",
        "repository": "https://github.com/memtomem/memtomem",
        "license": "Apache-2.0",
        "keywords": ["memory", "mcp", "long-term-memory", "local-first"],
    }
    return json.dumps(payload, indent=2) + "\n"


def _hermes_memory_manifest(contract: dict) -> str:
    # Hermes reads `name` with yaml.safe_load and `description` for its listings. No `hooks:`
    # key: the provider registers no general-plugin hooks. tools/release_preflight.py reads
    # `version` back without PyYAML, so the shape of that line is part of the contract.
    description = (
        "memtomem memory provider: injects relevant long-term memories on each turn through "
        "Hermes's own memtomem MCP connection, and can mirror Hermes's built-in memory writes "
        "into memtomem (opt-in)."
    )
    return (
        f"name: {_yaml_q('memtomem-memory')}\n"
        f"version: {_yaml_q(contract['plugins']['hermes_memory_version'])}\n"
        f"description: {_yaml_q(description)}\n"
        f"requires_hermes: {_yaml_q(contract['hermes']['memory_requires_hermes'])}\n"
    )


def _render_project_workflows_guide(guide_text: str, contract: dict) -> str:
    """Replace the contract-version block between marker comments in project-workflows.md."""
    if guide_text.count(_GUIDE_VERSIONS_START) != 1 or guide_text.count(_GUIDE_VERSIONS_END) != 1:
        raise ValueError(
            f"{PROJECT_WORKFLOWS_GUIDE.name} must contain exactly one "
            f"{_GUIDE_VERSIONS_START} / {_GUIDE_VERSIONS_END} block"
        )
    matches = list(_GUIDE_VERSIONS_BLOCK.finditer(guide_text))
    if len(matches) != 1:
        raise ValueError(
            f"{PROJECT_WORKFLOWS_GUIDE.name} has malformed "
            f"{_GUIDE_VERSIONS_START} / {_GUIDE_VERSIONS_END} markers"
        )
    core_version = contract["core"]["version"]
    plugins = contract["plugins"]
    pins = " · ".join(f"`{plugin}` {plugins[f'{plugin}_version']}" for plugin in _GUIDE_PLUGINS)
    replacement = (
        f"{_GUIDE_VERSIONS_START}\n"
        f"memtomem `{core_version}` and these plugin versions:\n"
        f"{pins}.\n"
        f"{_GUIDE_VERSIONS_END}"
    )
    match = matches[0]
    return guide_text[: match.start()] + replacement + guide_text[match.end() :]


def expected_files() -> dict[Path, str]:
    contract = tomllib.loads(CONTRACT.read_text(encoding="utf-8"))
    files: dict[Path, str] = {
        ROOT / "packages/memtomem/src/memtomem/_claude_plugin_contract.py": (
            '"""Generated by tools/render_plugin_assets.py. Do not edit."""\n\n'
            f"CORE_VERSION = {_q(contract['core']['version'])}\n"
            f"MCP_REQUIREMENT = {_q(_mcp_requirement(contract['core']))}\n"
            f"TOOL_MODE = {_q(contract['core']['tool_mode'])}\n"
            # One entry per line with a trailing comma: the shape `ruff format` keeps.
            "LAUNCH_ARGS = [\n"
            + "".join(f"    {json.dumps(arg)},\n" for arg in _pinned_python_args(contract))
            + "]\n"
            "LAUNCH_ENV = {\n"
            + "".join(
                f"    {json.dumps(key)}: {json.dumps(value)},\n"
                for key, value in _launch_env(contract["core"]).items()
            )
            + "}\n"
        ),
        CLAUDE_ROOT / ".mcp.json": _pinned_mcp_config(contract),
        CODEX_ROOT / ".mcp.json": _pinned_mcp_config(contract),
        KIMI_ROOT / "VERSION": contract["plugins"]["kimi_version"] + "\n",
        OPENCODE_ROOT / "src" / "generated.ts": _opencode_generated(contract),
        HERMES_ROOT / "mcp.json": _hermes_mcp_config(contract),
        HERMES_ROOT / "plugin.json": _hermes_plugin_manifest(contract),
        HERMES_MEMORY_ROOT / "plugin.yaml": _hermes_memory_manifest(contract),
        ANTIGRAVITY_ROOT / "mcp_config.json": _pinned_mcp_config(contract),
        ANTIGRAVITY_ROOT / "plugin.json": _antigravity_plugin_manifest(contract),
        CURSOR_ROOT / ".cursor-plugin" / "plugin.json": _cursor_plugin_manifest(contract),
        CURSOR_ROOT / "mcp.json": _pinned_mcp_config(contract),
        CURSOR_MARKETPLACE: _cursor_marketplace(),
        OPENCLAW_ROOT / ".codex-plugin" / "plugin.json": _openclaw_bundle_manifest(contract),
        OPENCLAW_ROOT / ".mcp.json": _openclaw_mcp_config(contract),
        OPENCLAW_ROOT / "openclaw.plugin.json": _openclaw_catalog_manifest(),
        PROJECT_WORKFLOWS_GUIDE: _render_project_workflows_guide(
            PROJECT_WORKFLOWS_GUIDE.read_text(encoding="utf-8"), contract
        ),
    }
    for workflow in contract["workflows"]:
        body = _workflow_body(workflow["id"], "project")
        # Optional Claude-only appendix: workflows/<id>.claude.md is appended to the
        # Claude skill body only, so plugin-namespace guidance never leaks into the
        # Codex/OpenCode renders (guarded by test_plugin_assets leak checks).
        claude_body = body
        sidecar = ASSETS / "workflows" / f"{workflow['id']}.claude.md"
        if sidecar.is_file():
            claude_body = (
                body.strip()
                + "\n\n"
                + _select_scope(sidecar.read_text(encoding="utf-8"), "project")
            )
        files[CLAUDE_ROOT / "skills" / workflow["id"] / "SKILL.md"] = _claude_skill(
            workflow, claude_body
        )
        codex_dir = CODEX_ROOT / "skills" / workflow["codex_name"]
        files[codex_dir / "SKILL.md"] = _portable_skill(workflow, body)
        files[codex_dir / "agents" / "openai.yaml"] = _openai_yaml(workflow)
        kimi_dir = KIMI_ROOT / "skills" / workflow["codex_name"]
        files[kimi_dir / "SKILL.md"] = _portable_skill(workflow, body)
        if workflow["implicit"] and workflow["effect"] == "read":
            files[OPENCODE_ROOT / "skills" / workflow["codex_name"] / "SKILL.md"] = _opencode_skill(
                workflow, body, contract["opencode"]["version_range"]
            )
        # Hermes, OpenClaw and Antigravity start the server in the plugin directory, and
        # Cursor starts it in the home directory. Hermes and OpenClaw have no project, so they
        # ship the user render and skip the workflows without one. Antigravity and Cursor ship the bound render, which
        # binds to the project first, where the workflow has one, and the user render
        # otherwise. Cursor alone honours `disable-model-invocation`, so its explicit-only
        # workflows carry that one line on top of the Antigravity text.
        scopes = workflow.get("scopes", ["project", "user"])
        if "user" not in scopes and "bound" not in scopes:
            raise ValueError(f"workflow {workflow['id']!r} has no render for Antigravity")
        if "user" in scopes:
            user = dict(workflow)
            user["description"] = workflow.get("user_scope_description", workflow["description"])
            user["input_kind"] = workflow.get("user_scope_input_kind", workflow["input_kind"])
            user_body = _workflow_body(workflow["id"], "user")
            user_skill = _portable_skill(user, user_body)
            files[HERMES_ROOT / "skills" / workflow["codex_name"] / "SKILL.md"] = user_skill
            files[OPENCLAW_ROOT / "skills" / workflow["codex_name"] / "SKILL.md"] = user_skill
        if "bound" in scopes:
            agy_workflow, agy_body = workflow, _workflow_body(workflow["id"], "bound")
        else:
            agy_workflow, agy_body = user, user_body
        files[ANTIGRAVITY_ROOT / "skills" / workflow["codex_name"] / "SKILL.md"] = _portable_skill(
            agy_workflow, agy_body
        )
        cursor_frontmatter = () if workflow["implicit"] else ("disable-model-invocation: true",)
        files[CURSOR_ROOT / "skills" / workflow["codex_name"] / "SKILL.md"] = _portable_skill(
            agy_workflow, agy_body, cursor_frontmatter
        )
    return files


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="fail when generated files drift")
    args = parser.parse_args()

    drift: list[Path] = []
    for path, content in expected_files().items():
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != content:
                drift.append(path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    if drift:
        for path in drift:
            print(f"drift: {path.relative_to(ROOT)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
