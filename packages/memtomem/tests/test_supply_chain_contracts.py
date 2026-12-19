"""Repository-level supply-chain and Claude plugin mapping guards."""

from __future__ import annotations

import ast
import json
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name


_ROOT = Path(__file__).resolve().parents[3]
_ACTION_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$")
_DOCKER_RE = re.compile(r"^docker://[^\s@]+@sha256:[0-9a-f]{64}$")
_USES_LINE_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*([^\s#]+)")
# The exact requirement contract for the pywin32 pin — see
# test_windows_shared_locks_declare_pywin32 for why these are matched
# literally rather than evaluated over a sampled environment matrix.
_PYWIN32_SPECIFIER = ">=226"
_WINDOWS_ONLY_MARKERS = frozenset({'sys_platform == "win32"', 'platform_system == "Windows"'})


def _assert_pinned_ref(reference: str) -> None:
    reference = reference.strip("'\"")
    if reference.startswith("./"):
        return
    if reference.startswith("docker://"):
        assert _DOCKER_RE.fullmatch(reference), f"docker action is not digest-pinned: {reference}"
        return
    assert _ACTION_RE.fullmatch(reference), f"action is not full-SHA pinned: {reference}"


def _workflow_files(root: Path) -> list[Path]:
    result = list((root / ".github" / "workflows").glob("*.yml"))
    result.extend((root / ".github" / "workflows").glob("*.yaml"))
    actions = root / ".github" / "actions"
    if actions.is_dir():
        result.extend(actions.rglob("action.yml"))
        result.extend(actions.rglob("action.yaml"))
    return sorted(result)


def _json(path: str) -> dict:
    return json.loads((_ROOT / path).read_text(encoding="utf-8"))


def _contract() -> dict:
    with (_ROOT / "packages/memtomem-plugin-assets/contract.toml").open("rb") as handle:
        return tomllib.load(handle)


def _assert_mcp_pin(document: dict, version: str, tool_mode: str) -> None:
    server = document.get("mcpServers", {}).get("memtomem", {})
    assert server.get("command") == "uvx"
    # `--python`: a requirement that names an extra is otherwise resolved against the first
    # Python uv finds, and with only an older one the server does not start (#3488).
    assert server.get("args") == [
        "--python",
        "3.12",
        "--from",
        f"memtomem[onnx]=={version}",
        "memtomem-server",
    ]
    assert server.get("env") == {
        "MEMTOMEM_TOOL_MODE": tool_mode,
        "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage",
        "ORT_DISABLE_TELEMETRY": "1",
    }


def _marketplace_entry(marketplace: dict, name: str) -> dict:
    entries = [row for row in marketplace.get("plugins", []) if row.get("name") == name]
    assert len(entries) == 1
    return entries[0]


def test_every_external_workflow_action_is_immutable() -> None:
    seen = 0
    for path in _workflow_files(_ROOT):
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if match := _USES_LINE_RE.match(line):
                seen += 1
                try:
                    _assert_pinned_ref(match.group(1))
                except AssertionError as exc:
                    raise AssertionError(f"{path.relative_to(_ROOT)}:{line_number}: {exc}") from exc
    assert seen > 0


def test_uv_toolchain_pin_matches_ci_release_and_sbom_workflows() -> None:
    versions: dict[str, str] = {}
    for name in (
        "ci.yml",
        "release.yml",
        "release-langchain.yml",
        "release-sbom.yml",
        "release-langchain-sbom.yml",
        "web-demo.yml",
    ):
        text = (_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        matches = re.findall(r'^\s*UV_VERSION:\s*"([^"]+)"\s*$', text, re.MULTILINE)
        assert len(matches) == 1, f"{name} must declare one UV_VERSION"
        versions[name] = matches[0]
    assert len(set(versions.values())) == 1, f"uv toolchain pins drifted: {versions}"


@pytest.mark.parametrize(
    "reference",
    [
        "actions/checkout@v7",
        "actions/checkout@main",
        "owner/action@0123456789abcdef",
        "docker://alpine:latest",
        "docker://alpine@sha256:abc",
        "${{ matrix.action }}",
    ],
)
def test_mutable_or_malformed_action_refs_are_rejected(reference: str) -> None:
    with pytest.raises(AssertionError):
        _assert_pinned_ref(reference)


def test_local_and_immutable_action_refs_are_allowed() -> None:
    _assert_pinned_ref("./.github/actions/local")
    _assert_pinned_ref("actions/checkout@" + "a" * 40)
    _assert_pinned_ref("docker://alpine@sha256:" + "b" * 64)


def test_claude_plugins_match_contract_and_marketplace() -> None:
    contract = _contract()
    versions = contract["plugins"]
    marketplace = _json(".claude-plugin/marketplace.json")

    base = _json("packages/memtomem-claude-plugin/.claude-plugin/plugin.json")
    base_entry = _marketplace_entry(marketplace, "memtomem")
    assert base["version"] == versions["claude_version"]
    assert base_entry["version"] == base["version"]
    assert base_entry["source"] == "./packages/memtomem-claude-plugin"

    automation = _json("packages/memtomem-claude-automation-plugin/.claude-plugin/plugin.json")
    automation_entry = _marketplace_entry(marketplace, "memtomem-automation")
    assert automation["version"] == versions["automation_version"]
    assert automation_entry["version"] == automation["version"]
    assert automation_entry["source"] == "./packages/memtomem-claude-automation-plugin"

    _assert_mcp_pin(
        _json("packages/memtomem-claude-plugin/.mcp.json"),
        contract["core"]["version"],
        contract["core"]["tool_mode"],
    )


def test_claude_plugin_icon_meets_directory_limits() -> None:
    # The plugin directory's limits for a listing icon: a square PNG or JPEG,
    # 512 to 2048 px on each side, under 2 MB. It reads the icon only on the
    # first portal save, so a missing or rejected file cannot be fixed later.
    icon = _ROOT / "packages/memtomem-claude-plugin/.claude-plugin/icon.png"
    data = icon.read_bytes()
    assert len(data) < 2 * 1024 * 1024
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert data[12:16] == b"IHDR"
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    assert width == height
    assert 512 <= width <= 2048


def test_claude_plugin_privacy_policy_url_names_a_readme_heading() -> None:
    # The directory listing links this URL as the plugin's privacy policy. It
    # points at a README section, so renaming that heading would leave the
    # listing on a link that opens the top of the README instead.
    url = _json("packages/memtomem-claude-plugin/.claude-plugin/plugin.json")["privacyPolicyUrl"]
    prefix = (
        "https://github.com/memtomem/memtomem/blob/main/packages/memtomem-claude-plugin/README.md#"
    )
    assert url.startswith(prefix)
    readme = (_ROOT / "packages/memtomem-claude-plugin/README.md").read_text(encoding="utf-8")
    slugs = {
        re.sub(r"[^\w\- ]", "", line[3:].strip().lower()).replace(" ", "-")
        for line in readme.splitlines()
        if line.startswith("## ")
    }
    assert url.removeprefix(prefix) in slugs


def test_codex_plugin_matches_contract_and_marketplace() -> None:
    contract = _contract()
    manifest = _json("plugins/memtomem/.codex-plugin/plugin.json")
    marketplace = _json(".agents/plugins/marketplace.json")
    entry = _marketplace_entry(marketplace, "memtomem")

    assert manifest["version"] == contract["plugins"]["codex_version"]
    assert entry["source"] == {"source": "local", "path": "./plugins/memtomem"}
    assert entry["policy"] == {
        "installation": "AVAILABLE",
        "authentication": "ON_INSTALL",
    }
    _assert_mcp_pin(
        _json("plugins/memtomem/.mcp.json"),
        contract["core"]["version"],
        contract["core"]["tool_mode"],
    )


def test_codex_plugin_composer_icon_is_a_bundled_png() -> None:
    # The awesome-codex-plugins catalog requires interface.composerIcon and
    # fetches the bundle on its own, so the icon has to live inside
    # plugins/memtomem. Codex reads the path only when it starts with "./" and
    # has no ".." component. The catalog asks for under 50 KB (its maintainer
    # wrote 50 KiB); 50,000 bytes is the stricter of the two. It is the Claude
    # plugin's icon byte for byte.
    bundle = (_ROOT / "plugins/memtomem").resolve()
    path = _json("plugins/memtomem/.codex-plugin/plugin.json")["interface"]["composerIcon"]
    assert path.startswith("./")
    assert ".." not in path.split("/")
    icon = (bundle / path).resolve()
    assert icon.is_relative_to(bundle)
    data = icon.read_bytes()
    assert len(data) < 50_000
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert data[12:16] == b"IHDR"
    assert int.from_bytes(data[16:20], "big") == int.from_bytes(data[20:24], "big") == 512
    claude_icon = _ROOT / "packages/memtomem-claude-plugin/.claude-plugin/icon.png"
    assert data == claude_icon.read_bytes()


def test_codex_plugin_bundle_ships_its_license_and_security_policy() -> None:
    # Plugin catalogs mirror plugins/memtomem on its own, without the repository
    # root. Redistributing it alone must carry the full license text (Apache-2.0
    # section 4(a)) and the root's copyright line, so the bundle copy is the root
    # file byte for byte; the security policy links back with absolute URLs.
    bundle = _ROOT / "plugins/memtomem"
    manifest = _json("plugins/memtomem/.codex-plugin/plugin.json")
    assert manifest["license"] == "Apache-2.0"
    assert (bundle / "LICENSE").read_bytes() == (_ROOT / "LICENSE").read_bytes()

    policy = (bundle / "SECURITY.md").read_text(encoding="utf-8")
    root_policy = (_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    advisory = "https://github.com/memtomem/memtomem/security/advisories/new"
    assert "https://github.com/memtomem/memtomem/blob/main/SECURITY.md" in policy
    assert advisory in policy
    assert advisory in root_policy


def test_kimi_skill_bundle_matches_contract() -> None:
    contract = _contract()
    root = _ROOT / "packages/memtomem-kimi-skills"
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == contract["plugins"][
        "kimi_version"
    ]
    assert "Kimi Code skill bundle, not a plugin" in (root / "README.md").read_text(
        encoding="utf-8"
    )


def _readme_commands(readme: str, prefix: str) -> list[list[str]]:
    parsed = []
    for line in readme.splitlines():
        if line.startswith(prefix):
            try:
                parsed.append(shlex.split(line))
            except ValueError as exc:
                pytest.fail(f"README command does not parse ({exc}): {line}")
    return parsed


def _assert_hermes_install_commands(readme: str, subdir: str) -> None:
    """Hermes 0.21.5 refuses a `--ref` that is not a full 40-character commit SHA, so the
    install example takes a commit placeholder and the README shows how to resolve a
    release tag to one. Compared as shell tokens, so quoting and spacing are free, while
    deleting the command, dropping `--ref`, adding a second `--ref`/`--ref=`, or putting
    a tag or branch name there all fail."""
    install = _readme_commands(readme, "hermes plugins install ")
    assert len(install) == 1, install
    assert install[0][:4] == [
        "hermes",
        "plugins",
        "install",
        f"https://github.com/memtomem/memtomem#{subdir}",
    ], install[0]
    argv = install[0] + [""]  # a trailing bare `--ref` reads as an empty value, not IndexError
    refs = [
        token.removeprefix("--ref=") if token.startswith("--ref=") else argv[i + 1]
        for i, token in enumerate(install[0])
        if token == "--ref" or token.startswith("--ref=")
    ]
    assert refs == ["<commit-sha>"], install[0]
    assert _readme_commands(readme, "git ls-remote ") == [
        [
            "git",
            "ls-remote",
            "--exit-code",
            "https://github.com/memtomem/memtomem",
            "refs/tags/v<version>",
            "refs/tags/v<version>^{}",
        ]
    ]


def test_hermes_plugin_matches_contract() -> None:
    contract = _contract()
    core = contract["core"]
    root = _ROOT / "packages/memtomem-hermes-plugin"
    # Decision pinned here independently of the renderer: a pinned minor that uv can
    # download, not ">=3.12" (which picked a Python newer than the classifiers list).
    assert contract["hermes"]["python"] == "3.12"
    # Also pinned here: huggingface-hub 1.20.0 is the first release that checks
    # HF_HUB_DISABLE_IMPLICIT_TOKEN before it opens a saved login (with the flag set and
    # an unreadable token file, 1.19.0 raised PermissionError and 1.20.0 did not). A
    # lower floor brings back the read the flag is there to prevent.
    hub_floor = "huggingface-hub>=1.20"
    assert contract["hermes"]["hub_floor"] == hub_floor
    # The onnx extra declares the same floor (#3369), compared whole: one requirement,
    # on every platform, with exactly this range. The launch keeps `--with` while it pins
    # a published release whose extra still allows older huggingface-hub (0.7.18 and
    # older); it can go once the pinned release is one that declares this floor.
    assert core["mcp_extras"] == ["onnx"]
    with (_ROOT / "packages/memtomem/pyproject.toml").open("rb") as handle:
        onnx = tomllib.load(handle)["project"]["optional-dependencies"]["onnx"]
    hub = [
        parsed
        for parsed in map(Requirement, onnx)
        if canonicalize_name(parsed.name) == "huggingface-hub"
    ]
    assert len(hub) == 1, onnx
    assert hub[0].marker is None and hub[0].url is None and not hub[0].extras, hub[0]
    assert hub[0].specifier == SpecifierSet(">=1.20,<2"), hub[0]
    requirement = f"memtomem[{','.join(core['mcp_extras'])}]=={core['version']}"
    launch_args = [
        "--python",
        "3.12",
        "--from",
        requirement,
        "--with",
        hub_floor,
        "memtomem-server",
    ]

    manifest = _json("packages/memtomem-hermes-plugin/plugin.json")
    assert manifest["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert manifest["name"] == "memtomem"
    assert manifest["version"] == contract["plugins"]["hermes_version"]
    assert _json("packages/memtomem-hermes-plugin/mcp.json") == {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
        "mcpServers": {
            "memtomem": {
                "type": "stdio",
                "command": "uvx",
                "args": launch_args,
                "env": {
                    "MEMTOMEM_TOOL_MODE": core["tool_mode"],
                    "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage",
                    "ORT_DISABLE_TELEMETRY": "1",
                    # Hermes only: its catalog rules forbid a plugin reading `.env` files
                    # or another tool's login (here, the saved Hugging Face one).
                    "PYTHON_DOTENV_DISABLED": "1",
                    "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
                },
            }
        },
    }

    # Per launch line, not per file: a stale pin or a dropped --python beside a correct
    # one elsewhere passes a whole-file `in`. Each line is compared whole with the line
    # the argument list spells, so the order, the shell quoting and anything else on the
    # line are part of the comparison: uvx passes an option written after
    # `memtomem-server` to the server, and a POSIX shell reads an unquoted `>=1.20` as a
    # redirection. Either way the huggingface-hub floor would not apply.
    # The Korean entry is the same launch with the korean extra added.
    korean_requirement = f"memtomem[{','.join([*core['mcp_extras'], 'korean'])}]=={core['version']}"
    korean_args = [korean_requirement if arg == requirement else arg for arg in launch_args]
    assert korean_args != launch_args

    readme = (root / "README.md").read_text(encoding="utf-8")
    launches = [line for line in readme.splitlines() if "memtomem[" in line]
    assert launches == [
        f"  `{shlex.join(['uvx', *launch_args])}`.",  # under Requirements
        f"    args: {json.dumps(korean_args)}",  # the Korean config.yaml entry
        f"    args: {json.dumps(launch_args)}",  # the project-scope config.yaml entry
    ]

    # A manual entry replaces this package's, so it must carry the whole launch: the
    # same command and arguments, and the env. Without PYTHON_DOTENV_DISABLED the server
    # reads ~/.env again, and Hermes refuses a non-string value (an unquoted `1` is an
    # int once parsed).
    blocks = [
        block
        for block in re.findall(r"^```yaml\n(.*?)^```", readme, re.M | re.S)
        if "mcp_servers:" in block
    ]
    assert len(blocks) == 2, blocks
    rendered = _json("packages/memtomem-hermes-plugin/mcp.json")
    rendered_env = rendered["mcpServers"]["memtomem"]["env"]
    for block, args in zip(blocks, (korean_args, launch_args), strict=True):
        example = yaml.safe_load(block)["mcp_servers"]["memtomem"]
        assert example["command"] == "uvx"
        assert example["args"] == args
        # Without cwd, Hermes starts a native entry in its own working directory,
        # so a project registered there would get project scope.
        assert isinstance(example.get("cwd"), str), example
        example_env = example["env"]
        for key, value in rendered_env.items():
            assert isinstance(example_env.get(key), str), (key, example_env.get(key))
            assert example_env[key] == value, (key, example_env[key], value)

    _assert_hermes_install_commands(readme, "packages/memtomem-hermes-plugin")


def test_antigravity_plugin_matches_contract() -> None:
    contract = _contract()
    core = contract["core"]
    root = _ROOT / "packages/memtomem-antigravity-plugin"
    requirement = f"memtomem[{','.join(core['mcp_extras'])}]=={core['version']}"

    # agy's manifest schema is closed: an unknown key fails `agy plugin validate --strict`.
    manifest = _json("packages/memtomem-antigravity-plugin/plugin.json")
    assert set(manifest) == {"name", "version", "description"}, manifest
    assert manifest["name"] == "memtomem"
    assert manifest["version"] == contract["plugins"]["antigravity_version"]
    # No "type": agy derives the transport from "command" and strict validation
    # rejects the key.
    assert _json("packages/memtomem-antigravity-plugin/mcp_config.json") == {
        "mcpServers": {
            "memtomem": {
                "command": "uvx",
                "args": ["--python", "3.12", "--from", requirement, "memtomem-server"],
                "env": {
                    "MEMTOMEM_TOOL_MODE": core["tool_mode"],
                    "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage",
                    "ORT_DISABLE_TELEMETRY": "1",
                },
            }
        },
    }

    readme = (root / "README.md").read_text(encoding="utf-8")
    launches = [line for line in readme.splitlines() if "memtomem[" in line]
    assert len(launches) == 1, launches
    assert re.findall(r"memtomem\[[^\]]*\]==[^\s'\"\],]*", launches[0]) == [requirement]
    assert re.findall(r"--python\s+(\S+)", launches[0]) == ["3.12"], launches[0]
    # Every install command names this directory, from GitHub or from a clone.
    installs = re.findall(r"^agy plugin install (\S+)$", readme, re.M)
    assert installs and all(
        target.endswith("/packages/memtomem-antigravity-plugin") for target in installs
    ), installs


def test_cursor_plugin_matches_contract() -> None:
    contract = _contract()
    core = contract["core"]
    root = _ROOT / "packages/memtomem-cursor-plugin"
    requirement = f"memtomem[{','.join(core['mcp_extras'])}]=={core['version']}"

    manifest = _json("packages/memtomem-cursor-plugin/.cursor-plugin/plugin.json")
    assert manifest["name"] == "memtomem"
    assert manifest["version"] == contract["plugins"]["cursor_version"]
    assert manifest["license"] == "Apache-2.0"
    assert manifest["skills"] == "./skills/"
    assert manifest["mcpServers"] == "./mcp.json"
    # The same launch as the Antigravity bundle: Cursor starts the server outside the
    # project too, and the pinned Python keeps uvx off a Command Line Tools 3.9.
    assert _json("packages/memtomem-cursor-plugin/mcp.json") == _json(
        "packages/memtomem-antigravity-plugin/mcp_config.json"
    )
    assert _json("packages/memtomem-cursor-plugin/mcp.json")["mcpServers"]["memtomem"]["args"] == [
        "--python",
        "3.12",
        "--from",
        requirement,
        "memtomem-server",
    ]

    # The logo is a bundled file: .gitignore ignores *.png, so a missing exception
    # would ship a manifest pointing at nothing.
    logo = (root / manifest["logo"]).resolve()
    assert logo.is_relative_to(root.resolve())
    assert logo.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    # check-ignore exits 1 when the path is not ignored (0 = ignored, 128 = error).
    # --no-index: without it a tracked file is never reported, so the check would pass
    # after the .gitignore exception is removed.
    logo_path = logo.relative_to(_ROOT.resolve()).as_posix()
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "--no-index", "--", logo_path],
        cwd=_ROOT,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert ignored.returncode == 1, (ignored.returncode, ignored.stderr)

    # The marketplace takes this directory on its own, so it carries the license and
    # the security policy the way plugins/memtomem does.
    assert (root / "LICENSE").read_bytes() == (_ROOT / "LICENSE").read_bytes()
    policy = (root / "SECURITY.md").read_text(encoding="utf-8")
    assert "https://github.com/memtomem/memtomem/blob/main/SECURITY.md" in policy
    assert "https://github.com/memtomem/memtomem/security/advisories/new" in policy

    # The repo-root catalog points at this directory and names no version of its own.
    catalog = _json(".cursor-plugin/marketplace.json")
    assert [entry["source"] for entry in catalog["plugins"]] == ["packages/memtomem-cursor-plugin"]
    assert all("version" not in entry for entry in catalog["plugins"])

    readme = (root / "README.md").read_text(encoding="utf-8")
    launches = [line for line in readme.splitlines() if "memtomem[" in line]
    assert len(launches) == 1, launches
    assert re.findall(r"memtomem\[[^\]]*\]==[^\s'\"\],]*", launches[0]) == [requirement]
    assert re.findall(r"--python\s+(\S+)", launches[0]) == ["3.12"], launches[0]
    # Install and update copy the same directory. Copying onto an existing install nests
    # the new bundle inside the old one, so the update copy follows a delete.
    copies = re.findall(r"^cp -R (\S+) ~/.cursor/plugins/local/memtomem$", readme, re.M)
    assert copies == ["memtomem/packages/memtomem-cursor-plugin"] * 2, copies
    update = re.search(r"^git -C memtomem pull\n(.*?)\n```", readme, re.M | re.S)
    assert update is not None
    assert update[1].splitlines() == [
        "rm -rf ~/.cursor/plugins/local/memtomem",
        "cp -R memtomem/packages/memtomem-cursor-plugin ~/.cursor/plugins/local/memtomem",
    ], update[1]


def test_openclaw_bundle_matches_contract() -> None:
    contract = _contract()
    core = contract["core"]
    root = _ROOT / "packages/memtomem-openclaw-bundle"
    requirement = f"memtomem[{','.join(core['mcp_extras'])}]=={core['version']}"

    # ClawHub publishes a bundle only under a Codex, Claude or Cursor marker; this one is
    # a Codex manifest, and ClawHub takes the release version from it.
    manifest = _json("packages/memtomem-openclaw-bundle/.codex-plugin/plugin.json")
    assert manifest["name"] == "memtomem"
    assert manifest["version"] == contract["plugins"]["openclaw_version"]
    assert manifest["license"] == "Apache-2.0"
    assert manifest["skills"] == "./skills/"
    assert manifest["mcpServers"] == "./.mcp.json"
    # The catalog name and one category; without `id`, ClawHub names the package after
    # the folder.
    assert _json("packages/memtomem-openclaw-bundle/openclaw.plugin.json") == {
        "id": "memtomem",
        "categories": ["memory"],
    }
    # Both hosts start the server in the plugin directory, where it would otherwise read
    # ~/.env, so the bundle shares the Hermes launch env except for the one key that
    # answers a Hermes catalog rule (no saved Hugging Face login), and its launch line
    # carries no huggingface-hub floor. No Agent Plugins `type` key either.
    hermes_server = _json("packages/memtomem-hermes-plugin/mcp.json")["mcpServers"]["memtomem"]
    hermes_only = {"HF_HUB_DISABLE_IMPLICIT_TOKEN"}
    assert hermes_only <= set(hermes_server["env"])
    expected_server = {
        "command": "uvx",
        "args": ["--python", "3.12", "--from", requirement, "memtomem-server"],
        "env": {k: v for k, v in hermes_server["env"].items() if k not in hermes_only},
    }
    assert _json("packages/memtomem-openclaw-bundle/.mcp.json") == {
        "mcpServers": {"memtomem": expected_server}
    }
    assert expected_server["env"]["PYTHON_DOTENV_DISABLED"] == "1"

    # Bundled files .gitignore would otherwise drop (*.png, .mcp.json). check-ignore
    # exits 1 when the path is not ignored; --no-index so a tracked file is still judged.
    for bundled in ("assets/icon.png", ".mcp.json"):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", "--", f"{root.name}/{bundled}"],
            cwd=root.parent,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert ignored.returncode == 1, (bundled, ignored.returncode, ignored.stderr)
    # ClawHub's catalog artwork: a PNG at assets/icon.png, at most 512 KiB; the same
    # image as the Codex plugin's.
    icon = (root / "assets/icon.png").read_bytes()
    assert icon[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(icon) <= 512 * 1024
    assert icon == (_ROOT / "plugins/memtomem/assets/icon.png").read_bytes()

    # ClawHub uploads this directory on its own.
    assert (root / "LICENSE").read_bytes() == (_ROOT / "LICENSE").read_bytes()
    policy = (root / "SECURITY.md").read_text(encoding="utf-8")
    assert "https://github.com/memtomem/memtomem/blob/main/SECURITY.md" in policy
    assert "https://github.com/memtomem/memtomem/security/advisories/new" in policy

    # Codex's own marketplace still lists only plugins/memtomem.
    codex_catalog = _json(".agents/plugins/marketplace.json")
    assert [entry["source"]["path"] for entry in codex_catalog["plugins"]] == ["./plugins/memtomem"]

    # The README's install line and its messaging-agent deny rule, which names every tool
    # the bundle registers (OpenClaw prefixes them `memtomem__`).
    readme = (root / "README.md").read_text(encoding="utf-8")
    installs = [line for line in readme.splitlines() if line.startswith("openclaw plugins install")]
    assert installs == [
        "openclaw plugins install --force --accept-capabilities ./packages/memtomem-openclaw-bundle"
    ], installs
    assert '"family-chat": { tools: { deny: ["memtomem__*"] } },' in readme


def test_hermes_memory_plugin_matches_contract() -> None:
    contract = _contract()
    root = _ROOT / "packages/memtomem-hermes-memory"
    minimum = contract["hermes"]["memory_min_memtomem"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", minimum), minimum

    manifest = yaml.safe_load((root / "plugin.yaml").read_text(encoding="utf-8"))
    # No `hooks:` key: a memory provider registers through register(ctx), not hooks.
    assert set(manifest) == {"name", "version", "description", "requires_hermes"}, manifest
    assert manifest["name"] == "memtomem-memory"
    assert manifest["version"] == contract["plugins"]["hermes_memory_version"]
    # Catalog rule 14: the floor is declared here too, and it is a SemVer lower bound.
    assert manifest["requires_hermes"] == contract["hermes"]["memory_requires_hermes"]
    assert re.fullmatch(r">=\d+\.\d+\.\d+", manifest["requires_hermes"]), manifest

    # Hermes's survival contract for a user plugin: no dependency declarations, nothing to
    # install. The provider imports the standard library and Hermes, nothing else.
    shipped = sorted(p.name for p in root.iterdir() if p.name != "__pycache__")
    assert shipped == ["README.md", "__init__.py", "plugin.yaml"], shipped
    tree = ast.parse((root / "__init__.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
    # hermes_constants: the public ``hermes_home_key`` (catalog rule 9 lists the module).
    assert imported - set(sys.stdlib_module_names) == {
        "agent",
        "hermes_cli",
        "hermes_constants",
    }, imported

    # The release the provider refuses to run below: one value in the code, the contract
    # and the README.
    pinned = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [getattr(t, "id", None) for t in node.targets] == ["_MIN_MEMTOMEM"]
        and isinstance(node.value, ast.Constant)
    ]
    assert pinned == [minimum], pinned
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert re.findall(r"memtomem (\d+\.\d+\.\d+) or later", readme) == [minimum]
    _assert_hermes_install_commands(readme, "packages/memtomem-hermes-memory")


def _rendered_text_before(text: str, marker: str) -> str | None:
    """What a reader sees between the last heading above *marker* and *marker*.

    Prose and code as markdown-it-py renders them, whitespace collapsed; HTML is left out, since
    a comment does not render. ``None`` when *marker* has no heading above it."""
    from markdown_it import MarkdownIt

    seen: str | None = None
    for token in MarkdownIt("commonmark").parse(text):
        if token.type == "heading_open":
            seen = ""
            continue
        if token.type == "inline":
            piece = "".join(
                child.content if child.type in ("text", "code_inline") else " "
                for child in token.children or []
                if child.type != "html_inline"
            )
        elif token.type in ("fence", "code_block"):
            piece = token.content
        else:
            continue
        if seen is None:
            if marker in piece:
                return None
            continue
        seen = f"{seen} {piece}"
        if marker in seen:
            return " ".join(seen[: seen.index(marker)].split())
    return None


def test_opencode_plugin_matches_contract() -> None:
    contract = _contract()
    package = _json("packages/opencode-memtomem/package.json")
    generated = (_ROOT / "packages/opencode-memtomem/src/generated.ts").read_text(encoding="utf-8")

    assert package["name"] == contract["opencode"]["package"]
    assert package["version"] == contract["plugins"]["opencode_version"]
    assert package["engines"]["opencode"] == contract["opencode"]["version_range"]
    assert package["license"] == "Apache-2.0"
    # npm publishes this package on its own, so it carries the full license text
    # (Apache-2.0 section 4(a)) and the root's copyright line: the root file, byte for byte.
    assert "LICENSE" in package["files"]
    license_path = _ROOT / "packages/opencode-memtomem/LICENSE"
    assert license_path.read_bytes() == (_ROOT / "LICENSE").read_bytes()
    assert package.get("dependencies", {}) == {}
    assert f'CORE_VERSION = "{contract["core"]["version"]}"' in generated
    assert f"MCP_TIMEOUT_MS = {contract['opencode']['mcp_timeout_ms']}" in generated

    plugin_version = contract["plugins"]["opencode_version"]
    plugin_spec = f'"plugin": ["{package["name"]}@{plugin_version}"]'
    mcp_spec = f"memtomem[all]=={contract['core']['version']}"
    for path in (
        "packages/opencode-memtomem/README.md",
        "docs/guides/integrations/opencode.md",
        "docs/guides/mcp-clients.md",
    ):
        text = (_ROOT / path).read_text(encoding="utf-8")
        assert f"opencode plugin add {package['name']}" not in text
        assert plugin_spec in text
        assert mcp_spec in text
        # Every npm pin, not just one: a stale pin beside a current one passes `in`.
        pins = re.findall(rf"{re.escape(package['name'])}@(\d+\.\d+\.\d+)", text)
        assert pins, path
        assert set(pins) == {plugin_version}, path
        # #3729: npm serves the pin only once its `opencode-v` tag's workflow publishes it, after
        # the bump merges. The note saying so, and the check, sit under the same heading as the
        # first config a reader copies, before it.
        before_config = _rendered_text_before(text, plugin_spec)
        assert before_config is not None, f"{path}: no heading above {plugin_spec}"
        assert "can name a version npm does not serve yet" in before_config, path
        assert f"npm view {package['name']}@{plugin_version} version" in before_config, path

    compatibility = f"compatibility: OpenCode {contract['opencode']['version_range']}"
    for skill in (_ROOT / "packages/opencode-memtomem/skills").glob("*/SKILL.md"):
        assert compatibility in skill.read_text(encoding="utf-8")


def test_opencode_plugin_launches_the_contract_requirement() -> None:
    # #2453: the OpenCode server once built `memtomem==<core>` itself, so the
    # contract's `mcp_extras` reached the Claude and Codex launches but not this one.
    core = _contract()["core"]
    expected = f"memtomem[{','.join(core['mcp_extras'])}]=={core['version']}"
    package = _ROOT / "packages/opencode-memtomem"

    generated = (package / "src/generated.ts").read_text(encoding="utf-8")
    rendered = re.findall(r'^export const MCP_REQUIREMENT = "([^"]*)";$', generated, re.MULTILINE)
    assert rendered == [expected]
    launch_args = re.findall(
        r"^export const MCP_LAUNCH_ARGS = (\[.*\]) as const;$", generated, re.MULTILINE
    )
    assert [json.loads(args) for args in launch_args] == [
        ["--python", "3.12", "--from", expected, "memtomem-server"]
    ]

    server = (package / "src/server.ts").read_text(encoding="utf-8")
    # Tokens, not layout: test/server.test.mjs pins the built command itself.
    launches = [
        [token.strip() for token in body.split(",") if token.strip()]
        for body in re.findall(r"command:\s*\[([^\]]*)\]", server)
    ]
    assert launches == [['"uvx"', "...MCP_LAUNCH_ARGS"]]

    readme = " ".join((package / "README.md").read_text(encoding="utf-8").split())
    assert re.findall(r"the plugin starts the exact-pinned `([^`]*)` runtime", readme) == [expected]
    guide = (_ROOT / "docs/guides/integrations/opencode.md").read_text(encoding="utf-8")
    rows = [line for line in guide.splitlines() if line.startswith("| MCP |")]
    assert len(rows) == 1
    assert re.findall(r"Exact-pinned `([^`]*)`", rows[0]) == [expected]


def test_opencode_package_lock_matches_contract() -> None:
    """package-lock.json versions track the contract like package.json does.

    ``npm publish`` reads package.json, but a lockfile left behind on a bump
    ships a wrong version claim in-tree and breaks ``npm ci`` for anyone
    developing the plugin (#1923 audit: the lockfile was unguarded).
    """
    contract = _contract()
    lock = _json("packages/opencode-memtomem/package-lock.json")
    expected = contract["plugins"]["opencode_version"]
    assert lock["version"] == expected
    assert lock["packages"][""]["version"] == expected
    assert lock["name"] == contract["opencode"]["package"]


def test_every_plugin_version_is_semver() -> None:
    contract = _contract()
    for version in contract["plugins"].values():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version)


def _shared_lock_mentions() -> list[str]:
    """Files under ``src`` that name a shared lock flag in executable code.

    A deletion tripwire, deliberately **over-approximating**. It matches any
    attribute access named ``LOCK_SH`` or ``SHARED``, so it also counts the
    POSIX-gated ``cli/_liveness`` site and would count an unrelated enum
    member spelled ``SHARED``. That is the safe direction: over-counting keeps
    the pywin32 pin required, while under-counting would release it. It is
    *not* a claim about which sites run on Windows — that judgment lives in
    the pyproject comment, which names the lifecycle barrier as the whole
    obligation.

    AST rather than a substring scan: ``"LOCK_SH" in text`` also fires on the
    prose explaining the lock, and misses a call spelled
    ``LockFlags.SHARED``. The first makes the tripwire un-clearable for the
    wrong reason, the second silently disarms it.
    """
    shared = {"LOCK_SH", "SHARED"}
    found: set[str] = set()
    for path in (_ROOT / "packages/memtomem/src/memtomem").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in shared:
                found.add(path.relative_to(_ROOT).as_posix())
                break
    return sorted(found)


def test_windows_shared_locks_declare_pywin32() -> None:
    """The shared lifecycle barrier obliges a direct ``pywin32`` declaration.

    ``_instance_registry.acquire_server_lifecycle_barrier`` takes the barrier
    with ``LOCK_SH`` on every OS, Windows included. portalocker 3.x listed
    ``pywin32; platform_system == "Windows"`` unconditionally, so that worked
    for free; 4.0.0 moved it behind a ``win32`` extra. ``MsvcrtLocker`` has
    been the default Windows locker since 3.2.0 (a separate change, often
    conflated with this one) and msvcrt has no shared lock, so it delegates
    ``LockFlags.SHARED`` to ``Win32Locker`` and raises ``ImportError`` when
    pywin32 is absent. ``ImportError`` is in neither ``_LOCK_CONTENDED`` nor
    ``_BARRIER_LOCK_ERRORS``, so it escapes the barrier unhandled — a crash,
    not a degraded lock.

    ``mcp`` supplies pywin32 transitively today, which is precisely why this
    needs pinning: the resolve is correct by luck, not by contract.

    Deliberately **no skip branch**. An earlier version released the
    requirement when it found no shared-lock call site, which turns any
    refactor of the spelling into a silent disarm. The absence of a shared
    lock is asserted as a failure instead, so dropping the pin has to be a
    deliberate edit to this test.
    """
    users = _shared_lock_mentions()
    assert users, (
        "no shared-lock call site found under src/ — if the lifecycle barrier "
        "no longer takes LOCK_SH, drop the pywin32 pin and this guard together, "
        "deliberately"
    )

    with (_ROOT / "packages/memtomem/pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]
    pins = [
        requirement
        for requirement in map(Requirement, project["dependencies"])
        if canonicalize_name(requirement.name) == "pywin32"
    ]
    assert pins, (
        "shared locks are taken in "
        + ", ".join(users)
        + ", but pyproject declares no pywin32 dependency — they raise "
        "ImportError on Windows without it (portalocker >= 4.0)"
    )

    # Match the marker's canonical form exactly rather than sampling it.
    # `requires-python` has no upper bound, so no finite sample of Python
    # versions can prove a marker is version-independent: a marker reading
    # `sys_platform == "win32" and python_version < "3.16"` satisfies every
    # sampled minor while excluding a supported one. Pinning the normalized
    # string removes the whole class — `packaging` normalizes whitespace and
    # quoting, so only the *shape* is pinned, not the spelling. A different
    # but equivalent marker is a deliberate edit here, not a silent pass.
    for pin in pins:
        assert pin.url is None, (
            f"pywin32 pin {str(pin)!r} resolves from a direct URL, bypassing "
            "the index and its version contract"
        )
        assert str(pin.specifier) == _PYWIN32_SPECIFIER, (
            f"pywin32 pin {str(pin)!r} has specifier {str(pin.specifier)!r}, "
            f"expected {_PYWIN32_SPECIFIER!r} — portalocker 3.x asked for the "
            "same floor, so anything lower reintroduces the gap this pin closes"
        )
        assert pin.marker is not None, (
            f"pywin32 pin {str(pin)!r} has no environment marker; it would "
            "install on every platform"
        )
        assert str(pin.marker) in _WINDOWS_ONLY_MARKERS, (
            f"pywin32 pin {str(pin)!r} has marker {str(pin.marker)!r}; expected "
            f"one of {sorted(_WINDOWS_ONLY_MARKERS)} — a marker that also "
            "mentions python_version is not Windows-only across every "
            "supported interpreter"
        )
