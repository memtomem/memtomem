"""Tests for the fail-closed release preflight helper."""

from __future__ import annotations

import copy
import http.client
import importlib.util
import io
import json
import shlex
import subprocess
import tarfile
import tomllib
import urllib.error
import urllib.parse
import urllib.response
import zipfile
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

import pytest
import yaml


_ROOT = Path(__file__).resolve().parents[3]


def _load_tool() -> ModuleType:
    path = _ROOT / "tools" / "release_preflight.py"
    spec = importlib.util.spec_from_file_location("release_preflight", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rp = _load_tool()


def _repo(
    tmp_path: Path,
    *,
    version: str = "0.3.6",
    lock_version: str | None = None,
    server_version: str | None = None,
    server_package_version: str | None = None,
    server_manifest: str | None = None,
    cryptography: str = ">=48.0.1",
    urllib3: str = ">=2.7.0",
) -> Path:
    package = tmp_path / "packages" / "memtomem"
    package.mkdir(parents=True)
    (package / "pyproject.toml").write_text(
        f'[project]\nname = "memtomem"\nversion = "{version}"\n'
        "dependencies = [\n"
        f'  "cryptography{cryptography}",\n'
        '  "starlette>=1.3.1",\n'
        '  "idna>=3.15",\n'
        '  "pyjwt>=2.13.0",\n'
        '  "python-multipart>=0.0.27",\n'
        '  "opentelemetry-api>=1.45.2",\n'
        "]\n\n"
        "[project.optional-dependencies]\n"
        f'onnx = ["fastembed>=0.9.1,<0.10", "urllib3{urllib3}"]\n'
        f'langfuse = ["langfuse>=4.0", "urllib3{urllib3}"]\n'
        'all = ["memtomem[onnx,langfuse]"]\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "memtomem"\n'
        f'version = "{lock_version or version}"\n'
        'source = { editable = "packages/memtomem" }\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(f"## [{version}] — 2026-07-12\n", encoding="utf-8")
    if server_manifest is None:
        server_manifest = json.dumps(
            {
                "name": "io.github.memtomem/memtomem",
                "description": "test",
                "version": server_version or version,
                "packages": [
                    {
                        "registryType": "pypi",
                        "identifier": "memtomem",
                        "version": server_package_version or version,
                        "transport": {"type": "stdio"},
                    }
                ],
            }
        )
    (tmp_path / "server.json").write_text(server_manifest, encoding="utf-8")
    return tmp_path


def _metadata(
    version: str = "0.3.6",
    *,
    cryptography: str = ">=48.0.1",
    urllib3: str = ">=2.7.0",
) -> bytes:
    requirements = [
        f"cryptography{cryptography}",
        "starlette>=1.3.1",
        "idna>=3.15",
        "pyjwt>=2.13.0",
        "python-multipart>=0.0.27",
        "opentelemetry-api>=1.45.2",
        f'urllib3{urllib3}; extra == "all"',
        f'urllib3{urllib3}; extra == "onnx"',
        f'urllib3{urllib3}; extra == "langfuse"',
    ]
    lines = ["Metadata-Version: 2.4", "Name: memtomem", f"Version: {version}"]
    lines.extend(f"Requires-Dist: {requirement}" for requirement in requirements)
    return ("\n".join(lines) + "\n\n").encode()


def _dist(tmp_path: Path, *, version: str = "0.3.6", metadata: bytes | None = None) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    body = metadata or _metadata(version)
    wheel = dist / f"memtomem-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"memtomem-{version}.dist-info/METADATA", body)
    sdist = dist / f"memtomem-{version}.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        info = tarfile.TarInfo(f"memtomem-{version}/PKG-INFO")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    return dist


@pytest.mark.parametrize(
    ("tag", "expected"),
    [("v0.3.6", "0.3.6"), ("test-v0.3.6a1", "0.3.6"), ("test-v1.2.3a99", "1.2.3")],
)
def test_version_from_tag(tag: str, expected: str) -> None:
    assert rp.version_from_tag(tag) == expected


@pytest.mark.parametrize("tag", ["0.3.6", "v0.3.6a1", "test-v0.3.6", "test-v0.3.6rc1"])
def test_version_from_tag_rejects_unsupported_shapes(tag: str) -> None:
    with pytest.raises(rp.ReleaseCheckError):
        rp.version_from_tag(tag)


def test_contract_accepts_matching_project_lock_and_changelog(tmp_path: Path) -> None:
    assert rp.validate_contract("v0.3.6", _repo(tmp_path)) == "0.3.6"


def test_contract_accepts_a_matching_registry_manifest(tmp_path: Path) -> None:
    assert (
        rp.validate_contract("v0.3.6", _repo(tmp_path), require_registry_manifest=True) == "0.3.6"
    )


def test_contract_rejects_a_non_object_manifest_root(tmp_path: Path) -> None:
    with pytest.raises(rp.ReleaseCheckError, match="must contain a JSON object"):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_manifest="[]"), require_registry_manifest=True
        )


def test_contract_rejects_a_malformed_package_entry_beside_a_valid_one(tmp_path: Path) -> None:
    """A valid match must not launder a malformed sibling entry."""
    manifest = json.dumps(
        {
            "version": "0.3.6",
            "packages": [
                {
                    "registryType": "pypi",
                    "identifier": "memtomem",
                    "version": "0.3.6",
                    "transport": {"type": "stdio"},
                },
                None,
            ],
        }
    )
    with pytest.raises(rp.ReleaseCheckError, match=r"packages\[1\]"):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_manifest=manifest), require_registry_manifest=True
        )


def test_contract_rejects_an_empty_object_beside_a_valid_package(tmp_path: Path) -> None:
    """``{}`` is a dict, which is exactly why the isinstance sweep missed it.

    It clears the non-object check, then fails the registryType/identifier
    selection and is never read again, leaving the count of real pypi entries
    at 1 — measured accepted as ``('0.6.3', '0.6.3')`` before this guard.
    """
    manifest = json.dumps(
        {
            "version": "0.3.6",
            "packages": [
                {
                    "registryType": "pypi",
                    "identifier": "memtomem",
                    "version": "0.3.6",
                    "transport": {"type": "stdio"},
                },
                {},
            ],
        }
    )
    with pytest.raises(rp.ReleaseCheckError, match=r"packages\[1\].*missing required key"):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_manifest=manifest), require_registry_manifest=True
        )


@pytest.mark.parametrize(
    "omitted",
    ["registryType", "identifier", "transport"],
)
def test_contract_requires_each_schema_mandated_package_key(tmp_path: Path, omitted: str) -> None:
    """One case per key, because ``{}`` omits all three at once.

    A single empty-object case cannot tell which keys are enforced: dropping
    ``transport`` from the required tuple left every other test green.
    """
    package = {
        "registryType": "pypi",
        "identifier": "memtomem",
        "version": "0.3.6",
        "transport": {"type": "stdio"},
    }
    del package[omitted]
    manifest = json.dumps(
        {
            "version": "0.3.6",
            "packages": [
                {
                    "registryType": "pypi",
                    "identifier": "memtomem",
                    "version": "0.3.6",
                    "transport": {"type": "stdio"},
                },
                package,
            ],
        }
    )
    with pytest.raises(rp.ReleaseCheckError, match=rf"packages\[1\].*{omitted}"):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_manifest=manifest), require_registry_manifest=True
        )


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        ({"type": "subcommand", "value": "serve"}, "not one of"),
        ({"value": "serve"}, "not one of"),
        ({"type": "named", "value": "x"}, "has no name"),
        # The schema types ``name`` as a bare string with no ``minLength``, so
        # this validates against it; refusing it is a deliberate extra step,
        # and it gets its own message so the distinction stays visible.
        ({"type": "named", "name": "", "value": "x"}, "empty name"),
        ({"type": "positional"}, "neither value nor valueHint"),
        ("serve", "is not an object"),
        # Unhashable: the membership test used to raise an uncaught TypeError
        # here, crashing the release instead of refusing the manifest.
        ({"type": []}, "not one of"),
        # The schema types ``name`` as a string; a number is not one.
        ({"type": "named", "name": 42, "value": "x"}, "non-string name"),
    ],
    ids=[
        "unknown-type",
        "no-type",
        "named-without-name",
        "named-with-empty-name",
        "positional-without-either",
        "bare-string",
        "unhashable-type",
        "named-with-non-string-name",
    ],
)
@pytest.mark.parametrize("field", ["packageArguments", "runtimeArguments"])
def test_contract_rejects_an_argument_the_registry_would_reject(
    tmp_path: Path, field: str, argument: object, expected: str
) -> None:
    """An unknown ``type`` used to be ignored entirely rather than refused.

    Crossed with the field, because the two are separate branches and only
    one of them was covered: removing ``runtimeArguments`` from the validator
    left the whole suite green.
    """
    manifest = json.dumps(
        {
            "version": "0.3.6",
            "packages": [
                {
                    "registryType": "pypi",
                    "identifier": "memtomem",
                    "version": "0.3.6",
                    "transport": {"type": "stdio"},
                    field: [argument],
                }
            ],
        }
    )
    with pytest.raises(rp.ReleaseCheckError, match=expected):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_manifest=manifest), require_registry_manifest=True
        )


@pytest.mark.parametrize("field", ["packageArguments", "runtimeArguments"])
# ``null`` is a *present* field carrying an invalid value. Reading it with
# ``.get()`` made it indistinguishable from an absent field, so it skipped
# every check below.
@pytest.mark.parametrize(
    "container", [{}, "serve", 3, None], ids=["object", "string", "number", "null"]
)
def test_contract_rejects_an_argument_list_that_is_not_a_list(
    tmp_path: Path, field: str, container: object
) -> None:
    """``runtimeArguments: {}`` is the shape a mirrored copy of this check let through."""
    manifest = json.dumps(
        {
            "version": "0.3.6",
            "packages": [
                {
                    "registryType": "pypi",
                    "identifier": "memtomem",
                    "version": "0.3.6",
                    "transport": {"type": "stdio"},
                    field: container,
                }
            ],
        }
    )
    with pytest.raises(rp.ReleaseCheckError, match="is not an array"):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_manifest=manifest), require_registry_manifest=True
        )


# The canonical invocation, read off ``release.yml`` rather than imagined.
# Fixing it positionally is what closes the whole family of counterexamples
# that token membership kept letting through: ``echo uv run … contract
# --flag`` and ``python -c pass tools/release_preflight.py contract --flag``
# both satisfy any "is the flag a token somewhere" test while running nothing.
_CONTRACT_PREFIX = (
    "uv",
    "run",
    "--no-project",
    "--python",
    "3.12",
    "python",
    "tools/release_preflight.py",
    "contract",
)
# ``$`` is deliberately absent: the real command interpolates
# ``"$GITHUB_REF_NAME"`` and ``"$GITHUB_OUTPUT"``, so forbidding it would
# refuse the workflow it is meant to protect. ``#`` is present because the
# shell drops a commented flag while a tokeniser happily keeps it.
_FORBIDDEN_METACHARS = frozenset("&|;()<>`#")


def _workflow(workflow_name: str) -> dict:
    return yaml.safe_load(
        (_ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    )


def _single_command_argv(
    document: dict, job_name: str, step_id: str, prefix: tuple[str, ...]
) -> list[str]:
    """The argv of one named step, on the condition that it is a lone command.

    This replaces a shell-command splitter that three consecutive review
    rounds found holes in — substring, then whole-block tokenisation, then an
    operator-splitting lexer — each fix larger than the last and each still
    defeated (``);``, a heredoc body, an ``echo`` prefix). The lesson was that
    deciding *which command a flag belongs to* inside an arbitrary shell
    script is a shell parser's job, and a test helper is not going to become
    one.

    So the direction inverts: refuse what cannot be reasoned about instead of
    parsing it. If the step is one simple command with no control operators,
    no redirection, no substitution and no comment, then there is exactly one
    command by construction and no splitting is needed. A step that needs
    shell control flow fails this assertion and has to move into a script,
    where it is reviewable on its own terms.
    """
    steps = [s for s in document["jobs"][job_name]["steps"] if s.get("id") == step_id]
    assert len(steps) == 1, f"job {job_name!r} has {len(steps)} steps with id {step_id!r}"

    # A trailing newline is how YAML block scalars end; an interior one is a
    # second command. Backslash-newline is refused rather than normalised:
    # an earlier version joined the halves with a space, which is *not* what
    # the shell does — it removes the pair, so ``--repo-root ./\`` followed by
    # ``--require-registry-manifest`` reaches the process as the single
    # argument ``./--require-registry-manifest`` with no flag at all, while
    # the guard read a flag that was never passed. Measured against bash.
    # The folded scalar this step actually uses has no continuations.
    command = steps[0]["run"].strip()
    assert command, f"step {step_id!r} has an empty run block"
    assert "\\" not in command, (
        f"step {step_id!r} uses a line continuation; keep it one line: {command!r}"
    )
    assert "\n" not in command, f"step {step_id!r} must be a single command, got: {command!r}"
    found = sorted(set(command) & _FORBIDDEN_METACHARS)
    assert not found, f"step {step_id!r} uses shell metacharacters {found}: {command!r}"

    # No ``comments=True`` here. ``#`` is in the forbidden set above, so a
    # comment never reaches this line — and a second mechanism that no test
    # can distinguish from its absence is not defence in depth, it is an
    # unpinned line. Measured: deleting ``comments=True`` changed nothing.
    argv = shlex.split(command)
    assert tuple(argv[: len(prefix)]) == prefix, (
        f"step {step_id!r} must invoke {' '.join(prefix)}, got: {argv[: len(prefix)]}"
    )
    return argv


def _contract_argv(document: dict, job_name: str, step_id: str) -> list[str]:
    return _single_command_argv(document, job_name, step_id, _CONTRACT_PREFIX)


def _parsed_contract_args(document: dict, job_name: str, step_id: str) -> object:
    """Run the step's own arguments through the script's own parser.

    Token membership cannot tell a flag from a flag-shaped *value*:
    ``--tag --require-registry-manifest`` contains the token and enables
    nothing. Handing the tail to ``_build_parser`` settles it with the same
    semantics the release actually runs under — and argparse rejects that
    particular shape outright, which is the correct answer either way.
    """
    argv = _contract_argv(document, job_name, step_id)
    return rp._build_parser().parse_args(argv[_CONTRACT_PREFIX.index("contract") :])


def test_release_workflow_opts_into_the_registry_manifest_check() -> None:
    """The opt-in must not rot into a silent skip at the one call site that needs it."""
    assert (
        _parsed_contract_args(
            _workflow("release.yml"), "preflight", "contract"
        ).require_registry_manifest
        is True
    )


def test_the_flag_is_what_makes_the_contract_check_refuse(tmp_path: Path) -> None:
    """Pins the wiring, not the spelling: the flag has to reach the validator.

    The workflow test above proves the flag is on the command line. This
    proves that a command line carrying it rejects a manifest that the same
    command line without it accepts — so a ``main()`` that parsed the flag and
    dropped it on the floor would fail here.
    """
    repo = _repo(tmp_path, server_version="0.3.5")
    argv = ["contract", "--tag", "v0.3.6", "--repo-root", str(repo)]

    assert rp.main(argv) == 0
    assert rp.main([*argv, "--require-registry-manifest"]) == 1


def test_sbom_workflow_does_not_require_the_registry_manifest() -> None:
    """It validates historical tags, which legitimately have no manifest.

    Asymmetric with the positive check above, on purpose. ``release-sbom.yml``
    runs its contract call inside a genuinely compound script — ``set -euo
    pipefail``, a branch guard, a tag regex, ``exit 1`` — so the single-command
    constraint cannot apply there without rewriting a step that is right as it
    is. A negative assertion tolerates over-approximation where a positive one
    could not: scanning the whole run block for the flag can only produce a
    false alarm, never a miss.

    What this does *not* establish: that the flag cannot arrive from a
    variable or a generated command line. It is a regression check on the flag
    being written down, and nothing wider.
    """
    document = _workflow("release-sbom.yml")

    scanned = 0
    for job_name, job in document["jobs"].items():
        for step in job.get("steps", []):
            run = step.get("run")
            if not isinstance(run, str) or "release_preflight.py" not in run:
                continue
            scanned += 1
            assert "--require-registry-manifest" not in run, (job_name, step.get("name"))
    assert scanned, "release-sbom.yml no longer runs release_preflight.py at all"


# The contract checks that compare against the previous production tag.
_PREVIOUS_RELEASE_FLAGS = ("--require-hermes-version-bump", "--require-changelog-baseline")


@pytest.mark.parametrize("flag", _PREVIOUS_RELEASE_FLAGS)
def test_release_workflow_opts_into_each_previous_release_check(flag: str) -> None:
    """Only the preflight job: it is the one checkout carrying the full tag history."""
    document = _workflow("release.yml")
    args = _parsed_contract_args(document, "preflight", "contract")
    assert getattr(args, flag.removeprefix("--").replace("-", "_")) is True
    checkout = next(
        step
        for step in document["jobs"]["preflight"]["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0


@pytest.mark.parametrize("flag", _PREVIOUS_RELEASE_FLAGS)
def test_sbom_workflow_does_not_compare_against_the_previous_release(flag: str) -> None:
    """Backfills validate one historical tag; its predecessor is not this gate's business."""
    runs = [
        step["run"]
        for job in _workflow("release-sbom.yml")["jobs"].values()
        for step in job.get("steps", [])
        if isinstance(step.get("run"), str) and "release_preflight.py" in step["run"]
    ]
    assert runs, "release-sbom.yml no longer runs release_preflight.py at all"
    assert all(flag not in run for run in runs)


class _Pkg(NamedTuple):
    path: str
    manifest: str
    contract_key: str


_PLUGIN_PKG = _Pkg("packages/memtomem-hermes-plugin", "plugin.json", "hermes_version")
_MEMORY_PKG = _Pkg("packages/memtomem-hermes-memory", "plugin.yaml", "hermes_memory_version")
# Its manifest sits one directory down, so the fixture writes a nested path.
_OPENCLAW_PKG = _Pkg(
    "packages/memtomem-openclaw-bundle", ".codex-plugin/plugin.json", "openclaw_version"
)
_HERMES = _PLUGIN_PKG.path


@pytest.fixture(params=[_PLUGIN_PKG, _MEMORY_PKG, _OPENCLAW_PKG], ids=lambda pkg: pkg.manifest)
def pkg(request: pytest.FixtureRequest) -> _Pkg:
    return request.param


def _manifest_text(pkg: _Pkg, version: object) -> str:
    if pkg.manifest.endswith(".json"):
        manifest: dict[str, object] = {"name": "memtomem"}
        if version is not None:
            manifest["version"] = version
        return json.dumps(manifest)
    # The shape tools/render_plugin_assets.py renders.
    lines = ['name: "memtomem-memory"']
    if version is not None:
        lines.append(f"version: {json.dumps(version)}")
    return "\n".join(lines) + "\n"


def _git(repo: Path, *args: str) -> str:
    # ``-c`` beats the developer's global config: no signing prompt, a fixed identity.
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _write_hermes(
    repo: Path, version: object, skill: str = "search", pkg: _Pkg = _PLUGIN_PKG
) -> None:
    package = repo / pkg.path
    (package / "skills").mkdir(parents=True, exist_ok=True)
    (package / pkg.manifest).parent.mkdir(parents=True, exist_ok=True)
    (package / pkg.manifest).write_text(_manifest_text(pkg, version), encoding="utf-8")
    (package / "skills" / "SKILL.md").write_text(skill, encoding="utf-8")


def _commit(repo: Path, message: str, tag: str | None = None, *, annotated: bool = False) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "--allow-empty", "-q", "-m", message)
    if tag and annotated:
        _git(repo, "tag", "-a", tag, "-m", tag)
    elif tag:
        _git(repo, "tag", tag)


def _hermes_repo(
    tmp_path: Path,
    *,
    baseline_version: str = "0.1.1",
    annotated: bool = False,
    pkg: _Pkg = _PLUGIN_PKG,
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("x", encoding="utf-8")
    _commit(repo, "before hermes", "v0.6.5")
    _write_hermes(repo, baseline_version, pkg=pkg)
    _commit(repo, "release", "v0.6.6", annotated=annotated)
    return repo


def test_the_checked_packages_are_the_repos_hermes_packages() -> None:
    root = Path(__file__).resolve().parents[3]
    contract = tomllib.loads(
        (root / "packages/memtomem-plugin-assets/contract.toml").read_text(encoding="utf-8")
    )
    checked = [(p.path, p.manifest, p.contract_key) for p in rp._HERMES_PACKAGES]
    assert checked == [tuple(_PLUGIN_PKG), tuple(_MEMORY_PKG), tuple(_OPENCLAW_PKG)]
    for package in rp._HERMES_PACKAGES:
        raw = (root / package.path / package.manifest).read_text(encoding="utf-8")
        assert package.read_version(raw) == contract["plugins"][package.contract_key]


@pytest.mark.parametrize("annotated", [False, True])
def test_hermes_change_with_a_bump_passes(tmp_path: Path, pkg: _Pkg, annotated: bool) -> None:
    repo = _hermes_repo(tmp_path, annotated=annotated, pkg=pkg)
    _write_hermes(repo, "0.1.2", skill="changed", pkg=pkg)
    _commit(repo, "change")
    assert rp.validate_hermes_version_bump("v0.6.7", repo) == "v0.6.6"


@pytest.mark.parametrize("version", ["0.1.1", "0.1.0", "0.0.9"])
def test_hermes_change_without_a_higher_version_is_refused(
    tmp_path: Path, pkg: _Pkg, version: str
) -> None:
    repo = _hermes_repo(tmp_path, pkg=pkg)
    _write_hermes(repo, version, skill="changed", pkg=pkg)
    _commit(repo, "change")
    with pytest.raises(
        rp.ReleaseCheckError,
        match=rf"^{pkg.path} changed .* version is {version} \(was 0\.1\.1\); "
        rf"bump \[plugins\] {pkg.contract_key} ",
    ):
        rp.validate_hermes_version_bump("v0.6.7", repo)


def test_hermes_version_comparison_is_numeric_not_lexical(tmp_path: Path, pkg: _Pkg) -> None:
    repo = _hermes_repo(tmp_path, baseline_version="0.1.9", pkg=pkg)
    _write_hermes(repo, "0.1.10", skill="changed", pkg=pkg)
    _commit(repo, "change")
    assert rp.validate_hermes_version_bump("v0.6.7", repo) == "v0.6.6"


def test_unchanged_hermes_package_passes(tmp_path: Path, pkg: _Pkg) -> None:
    repo = _hermes_repo(tmp_path, pkg=pkg)
    (repo / "README.md").write_text("unrelated", encoding="utf-8")
    _commit(repo, "unrelated")
    assert rp.validate_hermes_version_bump("v0.6.7", repo) == "v0.6.6"


def test_a_version_only_hermes_bump_is_allowed(tmp_path: Path, pkg: _Pkg) -> None:
    repo = _hermes_repo(tmp_path, pkg=pkg)
    _write_hermes(repo, "0.1.2", pkg=pkg)
    _commit(repo, "bump only")
    assert rp.validate_hermes_version_bump("v0.6.7", repo) == "v0.6.6"


def test_baseline_without_the_hermes_package_is_a_first_release(tmp_path: Path, pkg: _Pkg) -> None:
    repo = _hermes_repo(tmp_path, pkg=pkg)
    assert rp.validate_hermes_version_bump("v0.6.6", repo) is None


def test_each_package_is_judged_on_its_own(tmp_path: Path) -> None:
    """The plugin unchanged does not excuse the provider, and the other way round."""
    repo = _hermes_repo(tmp_path)
    _write_hermes(repo, "0.1.0", pkg=_MEMORY_PKG)
    _commit(repo, "provider released", "v0.6.7")
    _write_hermes(repo, "0.1.0", skill="changed", pkg=_MEMORY_PKG)
    _commit(repo, "provider changed, not bumped")
    with pytest.raises(rp.ReleaseCheckError, match=r"bump \[plugins\] hermes_memory_version "):
        rp.validate_hermes_version_bump("v0.6.8", repo)
    _write_hermes(repo, "0.1.1", skill="changed", pkg=_MEMORY_PKG)
    _write_hermes(repo, "0.1.1", skill="changed", pkg=_PLUGIN_PKG)
    _commit(repo, "provider bumped, plugin changed, not bumped")
    with pytest.raises(rp.ReleaseCheckError, match=r"bump \[plugins\] hermes_version "):
        rp.validate_hermes_version_bump("v0.6.8", repo)


def test_the_openclaw_bundle_is_judged_apart_from_the_hermes_plugin(tmp_path: Path) -> None:
    """Both render the same user-scope skills, so one bump must not stand in for the other."""
    repo = _hermes_repo(tmp_path)
    _write_hermes(repo, "0.1.0", pkg=_OPENCLAW_PKG)
    _commit(repo, "bundle released", "v0.6.7")
    _write_hermes(repo, "0.1.2", skill="changed", pkg=_PLUGIN_PKG)
    _write_hermes(repo, "0.1.0", skill="changed", pkg=_OPENCLAW_PKG)
    _commit(repo, "same skill change, only the Hermes plugin bumped")
    with pytest.raises(rp.ReleaseCheckError, match=r"bump \[plugins\] openclaw_version "):
        rp.validate_hermes_version_bump("v0.6.8", repo)


def test_a_package_new_since_the_baseline_is_a_first_release(tmp_path: Path) -> None:
    repo = _hermes_repo(tmp_path)
    _write_hermes(repo, "0.1.0", pkg=_MEMORY_PKG)
    _commit(repo, "provider added")
    assert rp.validate_hermes_version_bump("v0.6.7", repo) == "v0.6.6"


def test_test_tag_compares_against_the_highest_lower_production_tag(
    tmp_path: Path, pkg: _Pkg
) -> None:
    repo = _hermes_repo(tmp_path, pkg=pkg)
    _write_hermes(repo, "0.1.1", skill="changed", pkg=pkg)
    _commit(repo, "change", "v0.6.7")  # the tag being re-run is not its own baseline
    _git(repo, "tag", "v0.7.0")  # nor is a higher one
    _git(repo, "tag", "test-v0.6.6a1")  # test tags are never a baseline
    with pytest.raises(rp.ReleaseCheckError, match="since v0.6.6"):
        rp.validate_hermes_version_bump("test-v0.6.7a1", repo)


@pytest.mark.parametrize(
    "dirty", ["modify", "untracked", "staged"], ids=["modified", "untracked", "staged"]
)
def test_dirty_hermes_package_is_refused(tmp_path: Path, pkg: _Pkg, dirty: str) -> None:
    repo = _hermes_repo(tmp_path, pkg=pkg)
    if dirty == "modify":
        (repo / pkg.path / "skills" / "SKILL.md").write_text("edited", encoding="utf-8")
    else:
        (repo / pkg.path / "skills" / "NEW.md").write_text("new", encoding="utf-8")
        if dirty == "staged":
            _git(repo, "add", "-A")
    with pytest.raises(rp.ReleaseCheckError, match=f"^{pkg.path} has uncommitted changes"):
        rp.validate_hermes_version_bump("v0.6.7", repo)


def test_baseline_off_the_release_lineage_is_refused(tmp_path: Path) -> None:
    repo = _hermes_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "side release", "v0.6.9")
    _git(repo, "checkout", "-q", "main")
    with pytest.raises(rp.ReleaseCheckError, match="v0.6.9 is not an ancestor of HEAD"):
        rp.validate_hermes_version_bump("v0.7.0", repo)


def test_no_older_production_tag_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write_hermes(repo, "0.1.0")
    _commit(repo, "only", "test-v0.1.0a1")
    with pytest.raises(rp.ReleaseCheckError, match="no production tag older than v0.1.0"):
        rp.validate_hermes_version_bump("v0.1.0", repo)


def test_a_configured_external_diff_cannot_hide_a_change(tmp_path: Path, pkg: _Pkg) -> None:
    """A trusted external diff exiting 0 made ``--quiet`` report "unchanged" for edits."""
    repo = _hermes_repo(tmp_path, pkg=pkg)
    _git(repo, "config", "diff.external", "true")
    _git(repo, "config", "diff.trustExitCode", "true")
    _write_hermes(repo, "0.1.1", skill="changed", pkg=pkg)
    _commit(repo, "change")
    with pytest.raises(rp.ReleaseCheckError, match="changed since v0.6.6"):
        rp.validate_hermes_version_bump("v0.6.7", repo)


def test_a_failing_git_diff_is_refused_not_read_as_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit codes other than 0/1 are errors; only ``--quiet``'s own 1 means "changed"."""
    repo = _hermes_repo(tmp_path)
    _write_hermes(repo, "0.1.2", skill="changed")
    _commit(repo, "change")
    real = rp._git

    def broken_diff(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args[0] == "diff":
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: bad object")
        return real(root, *args)

    monkeypatch.setattr(rp, "_git", broken_diff)
    with pytest.raises(rp.ReleaseCheckError, match=r"git diff failed \(128\): fatal: bad object"):
        rp.validate_hermes_version_bump("v0.6.7", repo)


def test_a_non_repository_is_refused_not_skipped(tmp_path: Path) -> None:
    with pytest.raises(rp.ReleaseCheckError, match="git status"):
        rp.validate_hermes_version_bump("v0.6.7", tmp_path)


@pytest.mark.parametrize("side", ["baseline", "head"])
@pytest.mark.parametrize("version", [None, 7, "0.1", "0.1.2-rc1"])
def test_malformed_hermes_manifest_version_is_refused(
    tmp_path: Path, pkg: _Pkg, side: str, version: object
) -> None:
    repo = _hermes_repo(tmp_path, baseline_version="0.1.1", pkg=pkg)
    manifest = repo / pkg.path / pkg.manifest
    if side == "baseline":
        manifest.write_text(_manifest_text(pkg, version), encoding="utf-8")
        _commit(repo, "bad baseline", "v0.6.8")
        _write_hermes(repo, "0.1.5", skill="changed", pkg=pkg)
        tag = "v0.6.9"
    else:
        manifest.write_text(_manifest_text(pkg, version), encoding="utf-8")
        (repo / pkg.path / "skills" / "SKILL.md").write_text("changed", encoding="utf-8")
        tag = "v0.6.7"
    _commit(repo, "change")
    # A rendered YAML version is always a quoted string; a missing or bare one is not rendered.
    unrendered = pkg.manifest == "plugin.yaml" and not isinstance(version, str)
    expected = "has no single rendered version line" if unrendered else "has invalid version"
    with pytest.raises(rp.ReleaseCheckError, match=expected):
        rp.validate_hermes_version_bump(tag, repo)


def test_a_rendered_yaml_manifest_with_two_version_lines_is_refused(tmp_path: Path) -> None:
    repo = _hermes_repo(tmp_path, pkg=_MEMORY_PKG)
    manifest = repo / _MEMORY_PKG.path / "plugin.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8") + 'version: "9.9.9"\n', "utf-8")
    _commit(repo, "change")
    with pytest.raises(rp.ReleaseCheckError, match="has no single rendered version line"):
        rp.validate_hermes_version_bump("v0.6.7", repo)


def test_the_flag_is_what_makes_the_contract_check_refuse_an_unbumped_hermes_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Wiring pin, and the refusal lands before any success output is written."""
    repo = _repo(tmp_path, version="0.6.7")
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "before hermes", "v0.6.5")
    _write_hermes(repo, "0.1.1")
    _commit(repo, "release", "v0.6.6")
    _write_hermes(repo, "0.1.1", skill="changed")
    _commit(repo, "change")
    output = tmp_path / "github-output"
    output.write_bytes(b"before\n")
    argv = ["contract", "--tag", "v0.6.7", "--repo-root", str(repo), "--github-output", str(output)]

    assert rp.main([*argv, "--require-hermes-version-bump"]) == 1
    assert output.read_bytes() == b"before\n"
    assert capsys.readouterr().out == ""
    assert rp.main(argv) == 0
    # Text mode: the success line ends in CRLF on Windows.
    assert output.read_text(encoding="utf-8").splitlines() == ["before", "version=0.6.7"]


def _baseline_repo(tmp_path: Path, version: str, headings: list[str], tags: list[str]) -> Path:
    repo = _repo(tmp_path, version=version)
    sections = "".join(f"{heading}\n\n- entry\n\n" for heading in headings)
    (repo / "CHANGELOG.md").write_text(f"## [Unreleased]\n\n{sections}", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "release")
    for tag in tags:
        _git(repo, "tag", tag)
    return repo


def test_changelog_baseline_matching_the_previous_tag_passes(tmp_path: Path) -> None:
    repo = _baseline_repo(
        tmp_path,
        "0.7.1",
        ["## [0.7.1] — 2026-10-29", "## [0.7.0] — 2026-10-27", "## [0.6.12] — 2026-10-25"],
        ["v0.6.12", "v0.7.0"],
    )
    assert rp.validate_changelog_baseline("v0.7.1", repo) == "v0.7.0"


def test_an_unreleased_heading_below_the_tag_is_refused(tmp_path: Path) -> None:
    """0.7.1 was merged but never tagged; the docs guard would look for 0.7.1, not 0.7.0."""
    repo = _baseline_repo(
        tmp_path,
        "0.7.2",
        ["## [0.7.2] — 2026-11-02", "## [0.7.1] — 2026-10-30", "## [0.7.0] — 2026-10-27"],
        ["v0.7.0"],
    )
    with pytest.raises(
        rp.ReleaseCheckError,
        match=r"below v0\.7\.2 is '## \[0\.7\.1\]', but the previous production tag is v0\.7\.0;",
    ):
        rp.validate_changelog_baseline("v0.7.2", repo)


@pytest.mark.parametrize(
    "rewritten",
    ["## 0.7.0 — 2026-10-27", "## [v0.7.0] — 2026-10-27", "##\t[0.7.0] — 2026-10-27", None],
    ids=["unbracketed", "v-prefixed", "tab", "deleted"],
)
def test_a_released_heading_the_parse_no_longer_reads_is_refused(
    tmp_path: Path, rewritten: str | None
) -> None:
    """The baseline falls back to 0.6.12, and the docs guard would look for that."""
    headings = ["## [0.7.1] — 2026-10-29", rewritten, "## [0.6.12] — 2026-10-25"]
    repo = _baseline_repo(
        tmp_path, "0.7.1", [h for h in headings if h is not None], ["v0.6.12", "v0.7.0"]
    )
    with pytest.raises(
        rp.ReleaseCheckError,
        match=r"is '## \[0\.6\.12\]', but the previous production tag is v0\.7\.0;",
    ):
        rp.validate_changelog_baseline("v0.7.1", repo)


def test_a_changelog_with_no_heading_below_the_tag_is_refused(tmp_path: Path) -> None:
    repo = _baseline_repo(
        tmp_path, "0.7.1", ["## [0.7.1] — 2026-10-29", "## 0.7.0 — 2026-10-27"], ["v0.7.0"]
    )
    with pytest.raises(rp.ReleaseCheckError, match=r"below v0\.7\.1 is missing, but .* v0\.7\.0;"):
        rp.validate_changelog_baseline("v0.7.1", repo)


def test_changelog_baseline_ignores_higher_tags_and_reruns(tmp_path: Path) -> None:
    repo = _baseline_repo(
        tmp_path,
        "0.7.1",
        ["## [0.7.1] — 2026-10-29", "## [0.7.0] — 2026-10-27"],
        ["v0.7.0", "v0.7.1", "v0.8.0", "test-v0.7.1a1"],
    )
    assert rp.validate_changelog_baseline("test-v0.7.1a2", repo) == "v0.7.0"
    assert rp.validate_changelog_baseline("v0.7.1", repo) == "v0.7.0"


def test_a_test_tag_is_never_the_previous_release(tmp_path: Path) -> None:
    """0.7.0 reached TestPyPI only; its heading is as unreleased as an untagged one."""
    repo = _baseline_repo(
        tmp_path,
        "0.7.1",
        ["## [0.7.1] — 2026-10-29", "## [0.7.0] — 2026-10-27", "## [0.6.12] — 2026-10-25"],
        ["v0.6.12", "test-v0.7.0a1"],
    )
    with pytest.raises(rp.ReleaseCheckError, match=r"previous production tag is v0\.6\.12;"):
        rp.validate_changelog_baseline("test-v0.7.1a1", repo)


def test_changelog_baseline_orders_versions_numerically(tmp_path: Path) -> None:
    """Lexically 0.6.9 is above 0.6.11 on both sides, so only the exact baseline tells."""
    repo = _baseline_repo(
        tmp_path,
        "0.6.12",
        ["## [0.6.12] — 2026-10-25", "## [0.6.11] — 2026-10-24", "## [0.6.9] — 2026-10-20"],
        ["v0.6.9", "v0.6.11"],
    )
    assert rp.validate_changelog_baseline("v0.6.12", repo) == "v0.6.11"


def test_changelog_baseline_without_an_older_production_tag_is_refused(tmp_path: Path) -> None:
    repo = _baseline_repo(tmp_path, "0.7.0", ["## [0.7.0] — 2026-10-27"], ["test-v0.7.0a1"])
    with pytest.raises(rp.ReleaseCheckError, match=r"^no production tag older than v0\.7\.0 "):
        rp.validate_changelog_baseline("v0.7.0", repo)


def test_the_flag_is_what_makes_the_contract_check_refuse_an_unreleased_heading(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _baseline_repo(
        tmp_path,
        "0.7.2",
        ["## [0.7.2] — 2026-11-02", "## [0.7.1] — 2026-10-30", "## [0.7.0] — 2026-10-27"],
        ["v0.7.0"],
    )
    output = tmp_path / "github-output"
    output.write_bytes(b"before\n")
    argv = ["contract", "--tag", "v0.7.2", "--repo-root", str(repo), "--github-output", str(output)]

    assert rp.main([*argv, "--require-changelog-baseline"]) == 1
    assert output.read_bytes() == b"before\n"
    assert capsys.readouterr().out == ""
    assert rp.main(argv) == 0
    assert output.read_text(encoding="utf-8").splitlines() == ["before", "version=0.7.2"]


# Every counterexample three review rounds and one design debate produced.
# They are the regression suite for deleting the shell splitter: each one
# defeated some earlier version of this guard, and the replacement has to
# refuse all of them. ``flag_removed`` says whether the decoy is paired with
# deleting the real flag from the invocation.
_COUNTEREXAMPLES = {
    "newline": ("\necho --require-registry-manifest", True),
    "and-and": (" && echo --require-registry-manifest", True),
    "semicolon": ("; echo --require-registry-manifest", True),
    "pipe": (" | echo --require-registry-manifest", True),
    "subshell": (") ; echo --require-registry-manifest", True),
    "redirect": (" > /dev/null --require-registry-manifest", True),
    "heredoc": (" <<EOF\n--require-registry-manifest\nEOF", True),
    "backtick": (" `echo --require-registry-manifest`", True),
    # Backslash-newline is refused, not normalised. Joining the halves with a
    # space reads a flag the shell never delivers: bash removes the pair, so
    # this reaches the process as ``--repo-root ./--require-registry-manifest``
    # — one argument, no flag — while a space-joining guard reported
    # ``repo_root='.'`` with the flag enabled. Measured against bash.
    "line-continuation": ("\\\n--require-registry-manifest", True),
    # The shell drops this; a plain tokeniser keeps it. Found by the design
    # debate, not by any review round.
    "comment": (" # --require-registry-manifest", True),
}


@pytest.mark.parametrize("name", sorted(_COUNTEREXAMPLES))
def test_the_guard_refuses_every_shape_it_cannot_reason_about(name: str) -> None:
    """The accumulated counterexamples, all of which must now be refused.

    Each of these defeated a previous version: substring (round 0), whole-block
    tokenisation (round 1), and the operator-splitting lexer (round 2). The
    replacement does not try to work out which command the flag belongs to —
    it refuses a step it cannot read as one simple command, so the question
    never arises.
    """
    decoy, remove_flag = _COUNTEREXAMPLES[name]
    document = _workflow("release.yml")
    step = next(s for s in document["jobs"]["preflight"]["steps"] if s.get("id") == "contract")
    original = step["run"]
    mutated = original.replace(" --require-registry-manifest", "", 1) if remove_flag else original
    assert mutated != original or not remove_flag, "the counterexample no longer edits anything"
    step["run"] = mutated.rstrip("\n") + decoy

    with pytest.raises(AssertionError):
        _contract_argv(document, "preflight", "contract")


@pytest.mark.parametrize(
    "fake",
    [
        "echo uv run --no-project --python 3.12 python tools/release_preflight.py contract "
        "--require-registry-manifest",
        "python -c pass tools/release_preflight.py contract --require-registry-manifest",
        "uv run --no-project --python 3.12 python other.py contract --require-registry-manifest",
    ],
    ids=["echo-prefix", "python-c-pass", "different-script"],
)
def test_the_guard_refuses_a_command_that_runs_something_else(fake: str) -> None:
    """A flag on a command that never runs the checker proves nothing.

    All three are free of shell metacharacters, so the constraint above lets
    them through; the positional prefix is what stops them. ``python -c pass``
    in particular exits 0 having executed nothing at all.
    """
    document = _workflow("release.yml")
    step = next(s for s in document["jobs"]["preflight"]["steps"] if s.get("id") == "contract")
    step["run"] = fake

    with pytest.raises(AssertionError, match="must invoke"):
        _contract_argv(document, "preflight", "contract")


def test_the_real_workflow_still_passes_every_one_of_those_gates() -> None:
    """The witness: the refusals above are not refusing everything."""
    argv = _contract_argv(_workflow("release.yml"), "preflight", "contract")

    assert tuple(argv[: len(_CONTRACT_PREFIX)]) == _CONTRACT_PREFIX
    assert "--require-registry-manifest" in argv


def test_an_abbreviated_spelling_cannot_enable_the_gate() -> None:
    """argparse accepts any unambiguous prefix unless told not to.

    ``--require`` alone used to set ``require_registry_manifest``, which also
    made the SBOM guard's scan for the full spelling unsound: a shortened
    flag would have enabled registry validation without the audited string
    appearing anywhere. The parser is narrowed rather than the audit taught
    to enumerate abbreviations.
    """
    for abbreviation in ("--require", "--require-reg", "--require-registry"):
        with pytest.raises(SystemExit):
            rp._build_parser().parse_args(
                ["contract", "--tag", "v0.3.6", "--repo-root", ".", abbreviation]
            )

    full = rp._build_parser().parse_args(
        ["contract", "--tag", "v0.3.6", "--repo-root", ".", "--require-registry-manifest"]
    )
    assert full.require_registry_manifest is True


@pytest.mark.parametrize(
    "argv",
    [
        ["artifacts", "--dist", "dist", "--version", "1.2.3", "--repo-root", "."],
        [
            "wait-ci",
            "--repository",
            "memtomem/memtomem",
            "--sha",
            "abc",
            "--timeout-seconds",
            "60",
            "--interval-seconds",
            "1",
        ],
    ],
    ids=["artifacts", "wait-ci"],
)
def test_preflight_requires_full_option_names(argv):
    parser = rp._build_parser()
    assert parser.parse_args(argv).command == argv[0]
    for index, option in enumerate(argv):
        if option.startswith("--"):
            shortened = argv.copy()
            shortened[index] = option[:-1]
            with pytest.raises(SystemExit) as error:
                parser.parse_args(shortened)
            assert error.value.code == 2


def test_a_flag_shaped_value_does_not_count_as_the_flag() -> None:
    """``--tag --require-registry-manifest`` carries the token and enables nothing.

    Token membership cannot see the difference; the real parser can. argparse
    refuses this shape outright rather than silently taking the flag as the
    tag's value, which is the right answer either way.
    """
    document = _workflow("release.yml")
    step = next(s for s in document["jobs"]["preflight"]["steps"] if s.get("id") == "contract")
    step["run"] = (
        "uv run --no-project --python 3.12 python tools/release_preflight.py contract "
        "--tag --require-registry-manifest --repo-root ."
    )

    with pytest.raises(SystemExit):
        _parsed_contract_args(document, "preflight", "contract")


def test_publish_runs_only_after_the_gating_job() -> None:
    """The gate is worth nothing if publish does not wait for it.

    ``publish`` re-derives the version with its own contract call that omits
    the flag. That is not a bypass *because* of this dependency; without it,
    it would be one.
    """
    document = _workflow("release.yml")

    needs = document["jobs"]["publish"].get("needs")
    needs = [needs] if isinstance(needs, str) else (needs or [])
    assert "preflight" in needs, needs


def test_contract_rejects_lock_drift(tmp_path: Path) -> None:
    with pytest.raises(rp.ReleaseCheckError, match="lock version"):
        rp.validate_contract("v0.3.6", _repo(tmp_path, lock_version="0.3.5"))


def test_contract_rejects_server_manifest_drift(tmp_path: Path) -> None:
    """The registry record's own version is the fourth place a release can drift."""
    with pytest.raises(rp.ReleaseCheckError, match="server.json version"):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_version="0.3.5"), require_registry_manifest=True
        )


def test_contract_rejects_server_manifest_package_drift(tmp_path: Path) -> None:
    """The registry rejects a record whose packaged distribution disagrees."""
    with pytest.raises(rp.ReleaseCheckError, match="pypi package version"):
        rp.validate_contract(
            "v0.3.6",
            _repo(tmp_path, server_package_version="0.3.5"),
            require_registry_manifest=True,
        )


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ("{ not json", "valid JSON"),
        (json.dumps({"packages": []}), "missing version"),
        (json.dumps({"version": "0.3.6"}), "missing packages array"),
        (
            json.dumps(
                {
                    "version": "0.3.6",
                    "packages": [
                        {
                            "registryType": "npm",
                            "identifier": "memtomem",
                            "transport": {"type": "stdio"},
                        }
                    ],
                }
            ),
            "found 0",
        ),
        (
            json.dumps(
                {
                    "version": "0.3.6",
                    "packages": [
                        {
                            "registryType": "pypi",
                            "identifier": "memtomem",
                            "version": "0.3.6",
                            "transport": {"type": "stdio"},
                        },
                        {
                            "registryType": "pypi",
                            "identifier": "memtomem",
                            "version": "0.3.6",
                            "transport": {"type": "stdio"},
                        },
                    ],
                }
            ),
            "found 2",
        ),
        (
            json.dumps(
                {
                    "version": "0.3.6",
                    "packages": [
                        {
                            "registryType": "pypi",
                            "identifier": "memtomem",
                            "transport": {"type": "stdio"},
                        }
                    ],
                }
            ),
            "missing pypi package version",
        ),
    ],
)
def test_contract_fails_closed_on_unusable_server_manifest(
    tmp_path: Path, manifest: str, expected: str
) -> None:
    """An unreadable manifest fails the release rather than being skipped."""
    with pytest.raises(rp.ReleaseCheckError, match=expected):
        rp.validate_contract(
            "v0.3.6", _repo(tmp_path, server_manifest=manifest), require_registry_manifest=True
        )


def test_contract_reports_a_missing_server_manifest(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "server.json").unlink()
    with pytest.raises(rp.ReleaseCheckError, match="cannot read valid JSON"):
        rp.validate_contract("v0.3.6", repo, require_registry_manifest=True)


def test_contract_skips_the_manifest_for_historical_tags(tmp_path: Path) -> None:
    """``release-sbom.yml`` runs current tooling against an immutable old tag.

    Every release predating ``server.json`` has no manifest; requiring one
    unconditionally would break SBOM backfills across the whole history.
    """
    repo = _repo(tmp_path)
    (repo / "server.json").unlink()

    assert rp.validate_contract("v0.3.6", repo) == "0.3.6"


def test_contract_ignores_manifest_drift_when_not_required(tmp_path: Path) -> None:
    """The opt-out really is an opt-out — otherwise the flag means nothing."""
    assert rp.validate_contract("v0.3.6", _repo(tmp_path, server_version="0.3.5")) == "0.3.6"


def test_contract_rejects_missing_changelog_heading(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "CHANGELOG.md").write_text("## [Unreleased]\n", encoding="utf-8")
    with pytest.raises(rp.ReleaseCheckError, match="CHANGELOG"):
        rp.validate_contract("v0.3.6", repo)


def test_artifacts_accept_wheel_and_sdist_contract(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wheel, sdist = rp.validate_artifacts(_dist(tmp_path), "0.3.6", repo)
    assert wheel.suffix == ".whl"
    assert sdist.name.endswith(".tar.gz")


def test_artifacts_reject_missing_floor(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    body = _metadata().replace(b"Requires-Dist: starlette>=1.3.1\n", b"")
    with pytest.raises(rp.ReleaseCheckError, match="direct floors"):
        rp.validate_artifacts(_dist(tmp_path, metadata=body), "0.3.6", repo)


@pytest.mark.parametrize("name", sorted(rp._SECURITY_DIRECT_NAMES))
def test_every_security_floor_is_required_of_the_project_and_the_artifacts(
    tmp_path: Path, name: str
) -> None:
    """Each name in the set is a floor memtomem declares for a dependency it
    could otherwise get transitively, so dropping one from ``pyproject.toml``
    or from the built metadata must stop a release, whichever name it is."""
    repo = _repo(tmp_path)
    pyproject = repo / "packages" / "memtomem" / "pyproject.toml"
    declared = pyproject.read_text(encoding="utf-8")
    lines = [line for line in declared.splitlines(keepends=True) if f'"{name}>' in line]
    assert len(lines) == 1, lines

    built = _metadata()
    requires = [
        line
        for line in built.splitlines(keepends=True)
        if line.startswith(f"Requires-Dist: {name}>".encode())
    ]
    assert len(requires) == 1, requires
    with pytest.raises(rp.ReleaseCheckError, match="direct floors"):
        rp.validate_artifacts(
            _dist(tmp_path, metadata=built.replace(requires[0], b"")), "0.3.6", repo
        )

    pyproject.write_text(declared.replace(lines[0], ""), encoding="utf-8")
    with pytest.raises(rp.ReleaseCheckError, match="security-sensitive direct dependencies"):
        rp.security_metadata_contract(repo)


def test_the_real_project_is_held_to_the_opentelemetry_api_floor() -> None:
    """The contract is derived from the checkout's own ``pyproject.toml`` and
    the registered names. The floor dropped or lowered there, or the name
    taken out of the set, fails here and not first at release time."""
    direct, _ = rp.security_metadata_contract(_ROOT)
    assert "opentelemetry-api>=1.45.2" in direct


def test_artifacts_reject_missing_extra_marker(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    body = _metadata().replace(b'Requires-Dist: urllib3>=2.7.0; extra == "onnx"\n', b"")
    with pytest.raises(rp.ReleaseCheckError, match="urllib3"):
        rp.validate_artifacts(_dist(tmp_path, metadata=body), "0.3.6", repo)


def test_artifacts_accept_raised_project_floors(tmp_path: Path) -> None:
    repo = _repo(tmp_path, cryptography=">=48.0.2", urllib3=">=2.8.0")
    body = _metadata(cryptography=">=48.0.2", urllib3=">=2.8.0")
    rp.validate_artifacts(_dist(tmp_path, metadata=body), "0.3.6", repo)


def test_artifacts_reject_unexpected_wheel_top_level_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    dist = _dist(tmp_path)
    wheel = next(dist.glob("*.whl"))
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("unexpected_package/payload.py", b"pass\n")

    with pytest.raises(rp.ReleaseCheckError, match="unexpected top-level"):
        rp.validate_artifacts(dist, "0.3.6", repo)


@pytest.mark.parametrize("member_kind", ["symlink", "unexpected"])
def test_artifacts_reject_unsafe_sdist_members(tmp_path: Path, member_kind: str) -> None:
    repo = _repo(tmp_path)
    dist = _dist(tmp_path)
    sdist = next(dist.glob("*.tar.gz"))
    body = _metadata()
    with tarfile.open(sdist, "w:gz") as archive:
        metadata = tarfile.TarInfo("memtomem-0.3.6/PKG-INFO")
        metadata.size = len(body)
        archive.addfile(metadata, io.BytesIO(body))
        if member_kind == "symlink":
            hostile = tarfile.TarInfo("memtomem-0.3.6/src/link")
            hostile.type = tarfile.SYMTYPE
            hostile.linkname = "/etc/passwd"
        else:
            hostile = tarfile.TarInfo("memtomem-0.3.6/secrets.txt")
            hostile.size = 1
        archive.addfile(hostile, io.BytesIO(b"x") if hostile.isfile() else None)

    with pytest.raises(rp.ReleaseCheckError, match="unsupported|unexpected"):
        rp.validate_artifacts(dist, "0.3.6", repo)


class _JSONResponse(io.BytesIO):
    status = 200


class _TruncatedResponse(_JSONResponse):
    def read(self, *args):
        raise http.client.IncompleteRead(b'{"info":', 4096)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _run(*, status: str, conclusion: str | None, sha: str = "abc", branch: str = "main"):
    return {
        "id": 123,
        "html_url": "https://example.test/run/123",
        "head_sha": sha,
        "head_branch": branch,
        "event": "push",
        "status": status,
        "conclusion": conclusion,
    }


def test_wait_ci_ignores_wrong_sha_then_accepts_success() -> None:
    clock = _Clock()
    responses = iter(
        [
            [_run(status="completed", conclusion="success", sha="other")],
            [_run(status="completed", conclusion="success")],
        ]
    )
    result = rp.wait_for_exact_main_ci(
        repository="memtomem/memtomem",
        sha="abc",
        token="token",
        timeout_seconds=10,
        interval_seconds=1,
        fetch_runs=lambda *_: next(responses),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    assert result["id"] == 123


def test_wait_ci_fails_immediately_on_exact_failed_run() -> None:
    clock = _Clock()
    with pytest.raises(rp.ReleaseCheckError, match="failure"):
        rp.wait_for_exact_main_ci(
            repository="memtomem/memtomem",
            sha="abc",
            token="token",
            timeout_seconds=10,
            interval_seconds=1,
            fetch_runs=lambda *_: [_run(status="completed", conclusion="failure")],
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )


@pytest.mark.parametrize(
    "error_factory",
    [
        pytest.param(lambda: OSError("offline"), id="network"),
        pytest.param(lambda: http.client.IncompleteRead(b"{", 99), id="truncated-body"),
        pytest.param(lambda: http.client.BadStatusLine("broken status"), id="bad-status"),
        pytest.param(lambda: http.client.LineTooLong("status line"), id="long-status"),
    ],
)
def test_wait_ci_fails_closed_after_three_api_errors(error_factory) -> None:
    clock = _Clock()
    calls = []

    def fail(*_args):
        error = error_factory()
        calls.append(error)
        raise error

    with pytest.raises(rp.ReleaseCheckError, match="3 consecutive") as caught:
        rp.wait_for_exact_main_ci(
            repository="memtomem/memtomem",
            sha="abc",
            token="token",
            timeout_seconds=10,
            interval_seconds=1,
            fetch_runs=fail,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
    assert len(calls) == 3
    assert clock.now == 2
    assert caught.value.__cause__ is calls[-1]


@pytest.mark.parametrize(
    "response_factory",
    [
        pytest.param(_TruncatedResponse, id="incomplete-read"),
        pytest.param(lambda: _JSONResponse(b'{"workflow_runs": [{"a": "\xc3'), id="utf8"),
    ],
)
def test_wait_ci_recovers_from_truncated_response_and_resets_error_count(
    monkeypatch, response_factory
):
    clock = _Clock()
    responses = iter(
        [
            response_factory(),
            response_factory(),
            _JSONResponse(b'{"workflow_runs": []}'),
            response_factory(),
            response_factory(),
            _JSONResponse(
                json.dumps(
                    {
                        "workflow_runs": [_run(status="completed", conclusion="success")],
                    }
                ).encode()
            ),
        ]
    )
    monkeypatch.setattr(rp.urllib.request, "urlopen", lambda *a, **kw: next(responses))
    result = rp.wait_for_exact_main_ci(
        repository="memtomem/memtomem",
        sha="abc",
        token="token",
        timeout_seconds=10,
        interval_seconds=1,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    assert result["id"] == 123
    assert clock.now == 5
    with pytest.raises(StopIteration):
        next(responses)


@pytest.mark.parametrize(
    "response_factory, diagnostic",
    [
        pytest.param(_TruncatedResponse, "IncompleteRead", id="incomplete-read"),
        pytest.param(
            lambda: _JSONResponse(b'{"workflow_runs": [{"a": "\xc3'),
            "unexpected end of data",
            id="utf8",
        ),
    ],
)
def test_wait_ci_cli_reports_truncated_response_without_traceback(
    monkeypatch, capsys, response_factory, diagnostic
):
    calls = []

    def open_request(request, timeout):
        assert request.full_url.startswith("https://api.github.com/repos/memtomem/memtomem/")
        response = response_factory()
        calls.append(response)
        return response

    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(rp.urllib.request, "urlopen", open_request)
    assert (
        rp.main(
            [
                "wait-ci",
                "--repository",
                "memtomem/memtomem",
                "--sha",
                "abc",
                "--timeout-seconds",
                "10",
                "--interval-seconds",
                "0",
            ]
        )
        == 1
    )
    assert len(calls) == 3
    assert all(response.closed for response in calls)
    output = capsys.readouterr()
    assert "GitHub Actions API failed 3 consecutive times" in output.err
    assert diagnostic in output.err
    assert "Traceback" not in output.err
    assert not output.out


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"[]", id="list"),
        pytest.param(b'"x"', id="string"),
        pytest.param(b"0", id="number"),
        pytest.param(b"null", id="null"),
    ],
)
def test_wait_ci_counts_non_object_body_as_api_error(monkeypatch, body) -> None:
    clock = _Clock()
    calls = []

    def open_request(request, timeout):
        response = _JSONResponse(body)
        calls.append(response)
        return response

    monkeypatch.setattr(rp.urllib.request, "urlopen", open_request)
    with pytest.raises(rp.ReleaseCheckError, match="3 consecutive times") as caught:
        rp.wait_for_exact_main_ci(
            repository="memtomem/memtomem",
            sha="abc",
            token="token",
            timeout_seconds=10,
            interval_seconds=1,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
    assert "response is not a JSON object" in str(caught.value)
    assert isinstance(caught.value.__cause__, rp.ReleaseCheckError)
    assert len(calls) == 3
    assert clock.now == 2


def test_cli_converts_protocol_error_at_the_final_boundary(monkeypatch, capsys):
    # Replacing ``validate_opencode_pypi`` bypasses the normal exception conversion,
    # so only ``main``'s fallback can catch this. In a real run ``_request_json``
    # converts protocol errors itself; ``_request_runs`` does not, and its polling
    # caller ``wait_for_exact_main_ci`` converts them.
    def fail(*args, **kwargs):
        raise http.client.BadStatusLine("broken status")

    monkeypatch.setattr(rp, "validate_opencode_pypi", fail)
    assert rp.main(["opencode-pypi", "--repo-root", "."]) == 1
    output = capsys.readouterr()
    assert "release preflight failed: broken status" in output.err
    assert "Traceback" not in output.err
    assert not output.out


def test_wait_ci_times_out_when_no_exact_run_appears() -> None:
    clock = _Clock()
    with pytest.raises(rp.ReleaseCheckError, match="timed out"):
        rp.wait_for_exact_main_ci(
            repository="memtomem/memtomem",
            sha="abc",
            token="token",
            timeout_seconds=2,
            interval_seconds=1,
            fetch_runs=lambda *_: [],
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )


# Release-readiness checks use fake HTTP and time; they must never publish or
# depend on live registry contents in CI.
_SERVER_NAME = "io.github.memtomem/memtomem"


def _pypi_metadata(version="0.3.6", description=None):
    return {
        "info": {
            "name": "memtomem",
            "version": version,
            "description": description
            if description is not None
            else f"<!-- mcp-name: {_SERVER_NAME} -->",
        }
    }


_OPENCODE_LAUNCH_LINE = (
    'export const MCP_LAUNCH_ARGS = ["--python", "3.12", "--from", "memtomem[onnx]==0.3.6", '
    '"memtomem-server"] as const;\n'
)


_OPENCODE_LAUNCH_MULTILINE = (
    "export const MCP_LAUNCH_ARGS = [\n"
    '  "--python", "3.12",\n'
    '  "--from", "memtomem[onnx]==0.3.6",\n'
    '  "memtomem-server",\n'
    "] as const;\n"
)


def _opencode_repo(tmp_path):
    repo = _repo(tmp_path)
    contract = repo / "packages/memtomem-plugin-assets/contract.toml"
    contract.parent.mkdir(parents=True)
    contract.write_text(
        '[core]\nversion = "0.3.6"\nmcp_extras = ["onnx"]\n[hermes]\npython = "3.12"\n',
        encoding="utf-8",
    )
    generated = repo / "packages/opencode-memtomem/src/generated.ts"
    generated.parent.mkdir(parents=True)
    generated.write_text(
        'export const CORE_VERSION = "0.3.6";\n'
        'export const MCP_REQUIREMENT = "memtomem[onnx]==0.3.6";\n' + _OPENCODE_LAUNCH_LINE,
        encoding="utf-8",
    )
    return repo


@pytest.mark.parametrize("suffix", ["", " ", "\n", "<br>", "-->", "--!>", ","])
def test_registry_ownership_token_accepts_upstream_boundaries(suffix):
    assert rp._contains_mcp_name(f"<!-- mcp-name: {_SERVER_NAME}{suffix}", _SERVER_NAME)


@pytest.mark.parametrize("suffix", ["-pro", ".extra", "_extra", "/extra", "2", "Z"])
def test_registry_ownership_token_rejects_name_prefix_confusion(suffix):
    wrong = f"mcp-name: {_SERVER_NAME}{suffix}"
    assert not rp._contains_mcp_name(wrong, _SERVER_NAME)
    assert rp._contains_mcp_name(wrong + f"\nmcp-name: {_SERVER_NAME}", _SERVER_NAME)


def test_registry_waits_for_released_description_before_checking_unused_version(tmp_path):
    clock = _Clock()
    calls = []
    replies = iter(
        [
            (404, None),
            (503, None),
            (200, _pypi_metadata(description="no marker yet")),
            (200, _pypi_metadata()),
            (404, None),
        ]
    )

    def fetch(url, timeout):
        calls.append((url, timeout))
        return next(replies)

    assert (
        rp.validate_registry_publish(
            "v0.3.6",
            _repo(tmp_path),
            timeout_seconds=40,
            interval_seconds=10,
            fetch_json=fetch,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        == "0.3.6"
    )
    assert clock.now == 30
    assert calls[:4] == [("https://pypi.org/pypi/memtomem/0.3.6/json", 10)] * 4
    assert calls[4] == (
        "https://registry.modelcontextprotocol.io/v0.1/servers/"
        "io.github.memtomem%2Fmemtomem/versions/0.3.6?include_deleted=true",
        10,
    )


@pytest.mark.parametrize(
    "response,reason",
    [
        ((404, None), "absent from PyPI"),
        ((429, None), "HTTP 429"),
        ((503, None), "HTTP 503"),
        ((200, _pypi_metadata(description="missing")), "ownership token"),
    ],
)
def test_registry_propagation_timeout_reports_last_observed_failure(tmp_path, response, reason):
    clock = _Clock()
    calls = []

    def fetch(url, timeout):
        assert url.startswith("https://pypi.org/")  # Never reaches the registry.
        calls.append(timeout)
        return response

    with pytest.raises(rp.ReleaseCheckError, match=reason):
        rp.validate_registry_publish(
            "v0.3.6",
            _repo(tmp_path),
            timeout_seconds=12,
            interval_seconds=10,
            fetch_json=fetch,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
    assert clock.now == 12
    assert calls == [10, 2]  # Final request and sleep respect the remaining budget.


def test_registry_retries_transport_error_but_not_bad_metadata(tmp_path):
    clock = _Clock()
    replies = iter([rp._ProbePending("network unavailable"), (200, _pypi_metadata()), (404, None)])

    def fetch(*_):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    assert (
        rp.validate_registry_publish(
            "v0.3.6",
            _repo(tmp_path),
            fetch_json=fetch,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        == "0.3.6"
    )
    assert clock.now == 10


@pytest.mark.parametrize(
    "response",
    [
        (403, None),
        (200, []),
        (200, {}),
        (200, {"info": []}),
        (200, _pypi_metadata(version="9.9.9")),
        (200, {"info": {"name": "other", "version": "0.3.6"}}),
        (200, {"info": {"name": "memtomem", "version": "0.3.6", "description": None}}),
    ],
)
def test_registry_rejects_bad_metadata_without_polling(tmp_path, response):
    clock = _Clock()
    with pytest.raises(rp.ReleaseCheckError):
        rp.validate_registry_publish(
            "v0.3.6",
            _repo(tmp_path),
            fetch_json=lambda *_: response,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
    assert clock.now == 0


@pytest.mark.parametrize("state", ["active", "deprecated", "deleted"])
def test_registry_refuses_every_already_listed_state(tmp_path, state):
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        if url.startswith("https://pypi.org/"):
            return 200, _pypi_metadata()
        # The default registry API hides deleted versions: without this query a
        # deleted record answers like a version that was never published.
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        if state == "deleted" and query.get("include_deleted") != ["true"]:
            return 404, None
        return 200, {"status": state}

    with pytest.raises(rp.ReleaseCheckError, match="already listed"):
        rp.validate_registry_publish("v0.3.6", _repo(tmp_path), fetch_json=fetch)
    assert [url.startswith("https://pypi.org/") for url in calls] == [True, False]


@pytest.mark.parametrize("status", [301, 401, 403, 429, 500, 503])
def test_registry_does_not_treat_unavailable_lookup_as_unused(tmp_path, status):
    replies = iter([(200, _pypi_metadata()), (status, None)])
    with pytest.raises(rp.ReleaseCheckError, match="cannot confirm registry"):
        rp.validate_registry_publish("v0.3.6", _repo(tmp_path), fetch_json=lambda *_: next(replies))


@pytest.mark.parametrize(
    "change", ["test-tag", "tag-drift", "name", "pypi-base", "package-version"]
)
def test_registry_local_refusal_precedes_any_network(tmp_path, change):
    repo = _repo(tmp_path)
    manifest_path = repo / "server.json"
    manifest = json.loads(manifest_path.read_text())
    tag = "v0.3.6"
    if change == "test-tag":
        tag = "test-v0.3.6a1"
    elif change == "tag-drift":
        tag = "v0.3.7"
    elif change == "name":
        manifest["name"] = "io.github.someone/other"
    elif change == "pypi-base":
        manifest["packages"][0]["registryBaseUrl"] = "https://test.pypi.org"
    else:
        manifest["packages"][0]["version"] = "0.3.5"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(rp.ReleaseCheckError):
        rp.validate_registry_publish(tag, repo, fetch_json=lambda *_: pytest.fail("network called"))


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
@pytest.mark.parametrize("field", ["timeout_seconds", "interval_seconds"])
def test_registry_rejects_unbounded_or_nonpositive_polling(tmp_path, value, field):
    with pytest.raises(rp.ReleaseCheckError, match="finite and greater"):
        rp.validate_registry_publish("v0.3.6", tmp_path, **{field: value})


def test_opencode_checks_its_actual_core_pin_once(tmp_path):
    calls = []

    def fetch(url, timeout):
        calls.append((url, timeout))
        return 200, _pypi_metadata(description="no ownership marker needed for npm")

    assert rp.validate_opencode_pypi(_opencode_repo(tmp_path), fetch_json=fetch) == "0.3.6"
    assert calls == [("https://pypi.org/pypi/memtomem/0.3.6/json", 10)]


@pytest.mark.parametrize(
    "status,reason,attempts,waited",
    [(404, "absent", 1, 0), (503, "could not confirm", 3, 6)],
)
def test_opencode_missing_or_unavailable_pypi_fails_with_recovery(
    tmp_path, status, reason, attempts, waited
):
    clock = _Clock()
    calls = []

    def fetch(*args):
        calls.append(args)
        return status, None

    with pytest.raises(rp.ReleaseCheckError) as error:
        rp.validate_opencode_pypi(_opencode_repo(tmp_path), fetch_json=fetch, sleep=clock.sleep)
    message = str(error.value)
    assert all(text in message for text in ["memtomem==0.3.6", reason, "approve", "rerun"])
    assert len(calls) == attempts
    assert clock.now == waited


def _pending():
    return rp._ProbePending("could not confirm https://pypi.org/example: offline")


@pytest.mark.parametrize(
    "first",
    [
        pytest.param(lambda: (429, None), id="429"),
        pytest.param(lambda: (500, None), id="500"),
        pytest.param(lambda: (503, None), id="503"),
        pytest.param(_pending, id="transport"),
    ],
)
def test_opencode_retries_a_transient_failure_then_passes(tmp_path, capsys, first):
    clock = _Clock()
    replies = iter([first(), (200, _pypi_metadata())])
    calls = []

    def fetch(*args):
        calls.append(args)
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    assert (
        rp.validate_opencode_pypi(_opencode_repo(tmp_path), fetch_json=fetch, sleep=clock.sleep)
        == "0.3.6"
    )
    assert len(calls) == 2
    assert clock.now == 2
    assert "attempt 1 of 3" in capsys.readouterr().err


@pytest.mark.parametrize(
    "replies,last",
    [
        pytest.param(
            [rp._ProbePending(f"could not confirm: failure {n}") for n in (1, 2, 3)],
            "failure 3",
            id="transport",
        ),
        pytest.param([(503, None), (500, None), (502, None)], "HTTP 502", id="status"),
    ],
)
def test_opencode_persistent_failure_refuses_with_the_last_attempt(tmp_path, replies, last):
    clock = _Clock()
    pending = iter(replies)
    calls = []

    def fetch(*args):
        calls.append(clock.now)
        reply = next(pending)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with pytest.raises(rp.ReleaseCheckError) as error:
        rp.validate_opencode_pypi(_opencode_repo(tmp_path), fetch_json=fetch, sleep=clock.sleep)
    message = str(error.value)
    assert all(text in message for text in ["could not confirm", last, "approve", "rerun"])
    assert calls == [0, 2, 6]
    assert clock.now == 6


def test_opencode_does_not_retry_invalid_json(tmp_path):
    clock = _Clock()
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        raise rp.ReleaseCheckError(f"invalid JSON from {url}: Expecting value")

    with pytest.raises(rp.ReleaseCheckError, match="invalid JSON"):
        rp.validate_opencode_pypi(_opencode_repo(tmp_path), fetch_json=fetch, sleep=clock.sleep)
    assert len(calls) == 1
    assert clock.now == 0


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param((404, None), id="absent"),
        pytest.param((403, None), id="forbidden"),
        pytest.param((200, {"info": "not an object"}), id="bad-metadata"),
    ],
)
def test_opencode_does_not_retry_a_permanent_answer(tmp_path, reply):
    clock = _Clock()
    calls = []

    def fetch(*args):
        calls.append(args)
        return reply

    with pytest.raises(rp.ReleaseCheckError):
        rp.validate_opencode_pypi(_opencode_repo(tmp_path), fetch_json=fetch, sleep=clock.sleep)
    assert len(calls) == 1
    assert clock.now == 0


def test_opencode_retry_sees_real_transport_classification(tmp_path, monkeypatch):
    clock = _Clock()
    calls = []

    def open_request(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise urllib.error.URLError("offline")
        return _JSONResponse(json.dumps(_pypi_metadata()).encode())

    monkeypatch.setattr(rp.urllib.request, "urlopen", open_request)
    assert rp.validate_opencode_pypi(_opencode_repo(tmp_path), sleep=clock.sleep) == "0.3.6"
    assert calls == ["https://pypi.org/pypi/memtomem/0.3.6/json"] * 2
    assert clock.now == 2


@pytest.mark.parametrize(
    "lookup",
    [
        pytest.param(lambda: (429, None), id="429"),
        pytest.param(lambda: (503, None), id="503"),
        pytest.param(_pending, id="transport"),
    ],
)
def test_registry_lookup_is_never_retried(tmp_path, lookup):
    # The lookup passes on 404, so a retry could discard a response and pass on a later 404.
    clock = _Clock()
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        if url.startswith("https://pypi.org/"):
            return 200, _pypi_metadata()
        if len(calls) == 2:
            reply = lookup()
            if isinstance(reply, Exception):
                raise reply
            return reply
        return 404, None

    with pytest.raises(rp.ReleaseCheckError, match="cannot confirm registry|could not confirm"):
        rp.validate_registry_publish(
            "v0.3.6",
            _repo(tmp_path),
            fetch_json=fetch,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
    assert len(calls) == 2
    assert clock.now == 0


def test_registry_unused_version_names_the_route_read_as_absence(tmp_path, capsys):
    replies = iter([(200, _pypi_metadata()), (404, None)])
    assert (
        rp.validate_registry_publish("v0.3.6", _repo(tmp_path), fetch_json=lambda *_: next(replies))
        == "0.3.6"
    )
    output = capsys.readouterr()
    assert (
        "HTTP 404 for requested URL https://registry.modelcontextprotocol.io/v0.1/servers/"
        "io.github.memtomem%2Fmemtomem/versions/0.3.6?include_deleted=true" in output.err
    )
    assert not output.out


_PYPI_LOOKUP_URL = "https://pypi.org/pypi/memtomem/0.3.6/json"
_REGISTRY_LOOKUP_URL = (
    "https://registry.modelcontextprotocol.io/v0.1/servers/"
    "io.github.memtomem%2Fmemtomem/versions/0.3.6?include_deleted=true"
)


def _fake_registry_wire(monkeypatch, status: int, location: str | None = None) -> list[str]:
    """Answer on the wire, so urllib's own openers and redirect handling still run."""
    requested: list[str] = []

    def https_open(handler, request):
        url = request.full_url
        requested.append(url)
        headers = http.client.HTTPMessage()
        if url == _PYPI_LOOKUP_URL:
            code, body = 200, json.dumps(_pypi_metadata()).encode()
        elif url == _REGISTRY_LOOKUP_URL:
            code, body = status, b""
            if location is not None:
                headers["Location"] = location
        else:
            code, body = 404, b""
        response = urllib.response.addinfourl(io.BytesIO(body), headers, url, code)
        response.msg = "fake"
        return response

    monkeypatch.setattr(rp.urllib.request.HTTPSHandler, "https_open", https_open)
    return requested


@pytest.mark.parametrize(
    "status,location",
    [
        *[
            pytest.param(code, "https://elsewhere.invalid/missing", id=str(code))
            for code in (301, 302, 303, 307, 308)
        ],
        pytest.param(302, "https://[broken", id="malformed-location"),
    ],
)
def test_registry_refuses_a_redirected_lookup(tmp_path, monkeypatch, status, location):
    # Followed, the redirect would end in a 404 and read as an unused version.
    requested = _fake_registry_wire(monkeypatch, status, location)
    with pytest.raises(rp.ReleaseCheckError, match=f"cannot confirm registry.*HTTP {status}"):
        rp.validate_registry_publish("v0.3.6", _repo(tmp_path))
    assert requested == [_PYPI_LOOKUP_URL, _REGISTRY_LOOKUP_URL]


def test_registry_accepts_a_direct_404_from_the_default_fetcher(tmp_path, monkeypatch):
    requested = _fake_registry_wire(monkeypatch, 404)
    assert rp.validate_registry_publish("v0.3.6", _repo(tmp_path)) == "0.3.6"
    assert requested == [_PYPI_LOOKUP_URL, _REGISTRY_LOOKUP_URL]


@pytest.mark.parametrize("change", ["version", "requirement", "duplicate", "missing", "contract"])
def test_opencode_refuses_pin_drift_before_network(tmp_path, change):
    repo = _opencode_repo(tmp_path)
    generated = repo / "packages/opencode-memtomem/src/generated.ts"
    text = generated.read_text()
    if change == "version":
        text = text.replace('CORE_VERSION = "0.3.6"', 'CORE_VERSION = "0.3.7"')
    elif change == "requirement":
        text = text.replace('MCP_REQUIREMENT = "memtomem[onnx]', 'MCP_REQUIREMENT = "memtomem[all]')
    elif change == "duplicate":
        text += 'export const CORE_VERSION = "0.3.6";\n'
    elif change == "missing":
        text = ""
    else:
        (repo / "packages/memtomem-plugin-assets/contract.toml").write_text("[core]\n")
    generated.write_text(text)
    with pytest.raises(rp.ReleaseCheckError):
        rp.validate_opencode_pypi(repo, fetch_json=lambda *_: pytest.fail("network called"))


@pytest.mark.parametrize(
    "launch_line",
    [
        # Only the array the server launches from drifts; the two scalar constants agree.
        _OPENCODE_LAUNCH_LINE.replace("==0.3.6", "==0.3.7"),
        _OPENCODE_LAUNCH_LINE.replace("[onnx]", "[all]"),
        _OPENCODE_LAUNCH_LINE.replace('"--python", "3.12", ', ""),
        _OPENCODE_LAUNCH_LINE.replace('"3.12"', '"3.13"'),
        _OPENCODE_LAUNCH_LINE.replace('"memtomem-server"', '"memtomem"'),
        _OPENCODE_LAUNCH_LINE.replace('"memtomem-server"]', '"memtomem-server"'),
        _OPENCODE_LAUNCH_LINE * 2,
        "",
        # The expected line survives only in a comment; the live export differs.
        "/*\n"
        + _OPENCODE_LAUNCH_LINE
        + "*/\n"
        + _OPENCODE_LAUNCH_MULTILINE.replace("3.12", "3.13"),
        # Not the renderer's shape, even with the right values.
        _OPENCODE_LAUNCH_MULTILINE,
    ],
)
def test_opencode_refuses_launch_argument_drift_before_network(tmp_path, launch_line):
    repo = _opencode_repo(tmp_path)
    generated = repo / "packages/opencode-memtomem/src/generated.ts"
    text = generated.read_text()
    assert text.count(_OPENCODE_LAUNCH_LINE) == 1
    generated.write_text(text.replace(_OPENCODE_LAUNCH_LINE, launch_line))
    with pytest.raises(rp.ReleaseCheckError, match="MCP_LAUNCH_ARGS"):
        rp.validate_opencode_pypi(repo, fetch_json=lambda *_: pytest.fail("network called"))


@pytest.mark.parametrize("status", [200, 404, 503])
def test_http_probe_preserves_status_and_sets_headers_and_timeout(monkeypatch, status):
    def open_request(request, timeout):
        assert request.full_url == "https://pypi.org/pypi/memtomem/0.3.6/json"
        assert request.get_header("Accept") == "application/json"
        assert request.get_header("User-agent") == "memtomem-release-preflight"
        assert timeout == 10
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(b"bad"))
        return _JSONResponse(json.dumps(_pypi_metadata()).encode())

    monkeypatch.setattr(rp.urllib.request, "urlopen", open_request)
    actual, body = rp._request_json("https://pypi.org/pypi/memtomem/0.3.6/json", 10)
    assert actual == status
    assert body == (_pypi_metadata() if status == 200 else None)


def test_http_probe_distinguishes_bad_json_from_transient_network(monkeypatch):
    monkeypatch.setattr(rp.urllib.request, "urlopen", lambda *a, **kw: _JSONResponse(b"not JSON"))
    with pytest.raises(rp.ReleaseCheckError, match="invalid JSON") as error:
        rp._request_json("https://pypi.org/example", 10)
    assert not isinstance(error.value, rp._ProbePending)

    def unavailable(*a, **kw):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(rp.urllib.request, "urlopen", unavailable)
    with pytest.raises(rp._ProbePending, match="could not confirm"):
        rp._request_json("https://pypi.org/example", 10)


def test_http_probe_treats_malformed_utf8_as_terminal(monkeypatch):
    # Valid JSON apart from the one byte, so only decoding can refuse it.
    monkeypatch.setattr(
        rp.urllib.request, "urlopen", lambda *a, **kw: _JSONResponse(b'{"info": "\xff"}')
    )
    with pytest.raises(rp.ReleaseCheckError, match="invalid JSON") as error:
        rp._request_json("https://pypi.org/example", 10)
    assert not isinstance(error.value, rp._ProbePending)
    assert isinstance(error.value.__cause__, UnicodeDecodeError)


@pytest.mark.parametrize(
    "error_factory",
    [
        pytest.param(lambda: http.client.BadStatusLine("broken status"), id="bad-status"),
        pytest.param(lambda: http.client.LineTooLong("status line"), id="long-status"),
    ],
)
def test_http_probe_classifies_protocol_errors_as_pending(monkeypatch, error_factory):
    error = error_factory()

    def broken_response(*args, **kwargs):
        raise error

    monkeypatch.setattr(rp.urllib.request, "urlopen", broken_response)
    with pytest.raises(rp._ProbePending, match="could not confirm") as caught:
        rp._request_json("https://pypi.org/example", 10)
    assert caught.value.__cause__ is error


def test_registry_recovers_from_truncated_pypi_body(tmp_path, monkeypatch):
    clock = _Clock()
    calls = []
    truncated = _TruncatedResponse()

    def open_request(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            return truncated
        if len(calls) == 2:
            return _JSONResponse(json.dumps(_pypi_metadata()).encode())
        raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, io.BytesIO())

    monkeypatch.setattr(rp.urllib.request, "urlopen", open_request)
    monkeypatch.setattr(rp, "_open_without_redirects", open_request)
    assert (
        rp.validate_registry_publish(
            "v0.3.6",
            _repo(tmp_path),
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        == "0.3.6"
    )
    assert truncated.closed
    assert clock.now == 10
    assert calls[:2] == ["https://pypi.org/pypi/memtomem/0.3.6/json"] * 2
    assert len(calls) == 3
    assert calls[2].endswith("/versions/0.3.6?include_deleted=true")


def test_registry_repeated_body_truncation_exhausts_polling_budget(tmp_path, monkeypatch):
    clock = _Clock()
    timeouts = []

    def open_request(request, timeout):
        assert request.full_url.startswith("https://pypi.org/")
        timeouts.append(timeout)
        return _TruncatedResponse()

    monkeypatch.setattr(rp.urllib.request, "urlopen", open_request)
    with pytest.raises(
        rp.ReleaseCheckError, match="timed out after 12s: could not confirm.*IncompleteRead"
    ):
        rp.validate_registry_publish(
            "v0.3.6",
            _repo(tmp_path),
            timeout_seconds=12,
            interval_seconds=10,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
    assert clock.now == 12
    assert timeouts == [10, 2]


@pytest.mark.parametrize("command", ["registry", "opencode-pypi"])
def test_readiness_cli_reports_http_failure_without_traceback(
    tmp_path, monkeypatch, capsys, command
):
    def open_request(request, timeout):
        if command == "registry" and request.full_url.startswith("https://pypi.org/"):
            return _JSONResponse(json.dumps(_pypi_metadata()).encode())
        return _TruncatedResponse()

    monkeypatch.setattr(rp.urllib.request, "urlopen", open_request)
    monkeypatch.setattr(rp, "_open_without_redirects", open_request)
    # The OpenCode probe retries a truncated body; keep the test from waiting.
    monkeypatch.setattr(rp, "_TRANSIENT_DELAY_SECONDS", 0)
    args = [command, "--repo-root", str(_opencode_repo(tmp_path))]
    if command == "registry":
        args += ["--tag", "v0.3.6"]
    assert rp.main(args) == 1
    output = capsys.readouterr()
    assert "release preflight failed" in output.err
    assert "could not confirm" in output.err
    assert "IncompleteRead" in output.err
    assert "Traceback" not in output.err
    assert not output.out


@pytest.mark.parametrize("command", ["registry", "opencode-pypi"])
@pytest.mark.parametrize("allowed", [True, False])
def test_readiness_cli_actually_runs_the_gate(tmp_path, monkeypatch, capsys, command, allowed):
    repo = _opencode_repo(tmp_path)
    replies = iter(
        [(200, _pypi_metadata()), (404 if allowed else 200, {})]
        if command == "registry"
        else [(200, _pypi_metadata()) if allowed else (404, None)]
    )
    monkeypatch.setattr(rp, "_request_json", lambda *_, **__: next(replies))
    args = [command, "--repo-root", str(repo)]
    if command == "registry":
        args += ["--tag", "v0.3.6"]
    assert rp.main(args) == (0 if allowed else 1)
    output = capsys.readouterr()
    assert ("release preflight failed" in output.err) is not allowed
    with pytest.raises(StopIteration):
        next(replies)  # Proves the selected CLI command used every required probe.


_REGISTRY_PREFIX = (*_CONTRACT_PREFIX[:-1], "registry")
_OPENCODE_PREFIX = ("python", "tools/release_preflight.py", "opencode-pypi")


def _required_step(document, job_name, step_id):
    job = document["jobs"][job_name]
    assert "continue-on-error" not in job
    steps = [step for step in job["steps"] if step.get("id") == step_id]
    assert len(steps) == 1
    step = steps[0]
    for bypass in ("if", "continue-on-error", "shell"):
        assert bypass not in step
    return step


def _assert_readiness_workflows(release, opencode):
    registry = release["jobs"]["mcp-registry"]
    assert registry["needs"] == "publish"
    production = "${{ startsWith(github.ref_name, 'v') }}"
    assert registry["if"] == release["jobs"]["sbom"]["if"] == production
    uploads = {
        step["with"].get("repository-url"): step["if"]
        for step in release["jobs"]["publish"]["steps"]
        if step.get("uses", "").startswith("pypa/gh-action-pypi-publish@")
    }
    assert uploads == {
        None: production,
        "https://test.pypi.org/legacy/": "${{ startsWith(github.ref_name, 'test-') }}",
    }
    assert registry["permissions"] == {"contents": "read", "id-token": "write"}
    assert registry["concurrency"] == {
        "group": "mcp-registry-${{ github.ref }}",
        "cancel-in-progress": False,
    }
    assert registry["runs-on"] == "ubuntu-latest"
    checkout = registry["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"persist-credentials": False}
    ids = [step.get("id") for step in registry["steps"]]
    ordered = ["registry-gate", "publisher-install", "registry-login", "registry-publish"]
    assert [item for item in ids if item in ordered] == ordered
    for step_id in ordered:
        _required_step(release, "mcp-registry", step_id)
    argv = _single_command_argv(release, "mcp-registry", "registry-gate", _REGISTRY_PREFIX)
    args = rp._build_parser().parse_args(argv[len(_REGISTRY_PREFIX) - 1 :])
    assert (args.tag, args.repo_root, args.timeout_seconds, args.interval_seconds) == (
        "$GITHUB_REF_NAME",
        Path("."),
        300,
        10,
    )
    login = _required_step(release, "mcp-registry", "registry-login")
    publish_record = _required_step(release, "mcp-registry", "registry-publish")
    assert login["run"].strip() == '"$RUNNER_TEMP/mcp-publisher" login github-oidc'
    assert publish_record["run"].strip() == '"$RUNNER_TEMP/mcp-publisher" publish'
    assert publish_record["working-directory"] == "${{ github.workspace }}"
    install = _required_step(release, "mcp-registry", "publisher-install")
    assert install["env"] == {
        "MCP_PUBLISHER_VERSION": "1.8.1",
        "MCP_PUBLISHER_SHA256": "a06c9096dcb9727c13555b6be26c7effa707b01f06a4c561ba7a3635443cf2cc",
    }
    assert (
        '"https://github.com/modelcontextprotocol/registry/releases/download/v${MCP_PUBLISHER_VERSION}/mcp-publisher_linux_amd64.tar.gz"'
        in install["run"]
    )
    assert install["run"].splitlines()[-2:] == [
        'echo "$MCP_PUBLISHER_SHA256  $RUNNER_TEMP/mcp-publisher.tar.gz" | sha256sum --check --strict',
        'tar xzf "$RUNNER_TEMP/mcp-publisher.tar.gz" -C "$RUNNER_TEMP" mcp-publisher',
    ]

    gate = _required_step(opencode, "preflight", "pypi-core")
    assert "if" not in opencode["jobs"]["preflight"]
    assert gate["working-directory"] == "${{ github.workspace }}"
    argv = _single_command_argv(opencode, "preflight", "pypi-core", _OPENCODE_PREFIX)
    args = rp._build_parser().parse_args(argv[len(_OPENCODE_PREFIX) - 1 :])
    assert args.repo_root == Path(".")
    publish = opencode["jobs"]["publish"]
    assert publish["needs"] == "preflight"
    assert "if" not in publish  # No always() bypass of a failed preflight.
    assert "continue-on-error" not in publish


def test_readiness_workflows_enforce_publication_order_and_gates():
    _assert_readiness_workflows(_workflow("release.yml"), _workflow("release-opencode-plugin.yml"))


@pytest.mark.parametrize(
    "target", ["registry-gate", "registry-login", "registry-publish", "pypi-core"]
)
@pytest.mark.parametrize(
    "bypass", ["delete", "echo", "if", "continue-on-error", "shell", "comment", "or-true"]
)
def test_readiness_workflow_guard_rejects_disabled_or_decoy_commands(target, bypass):
    release = copy.deepcopy(_workflow("release.yml"))
    opencode = copy.deepcopy(_workflow("release-opencode-plugin.yml"))
    document, job = (opencode, "preflight") if target == "pypi-core" else (release, "mcp-registry")
    step = _required_step(document, job, target)
    if bypass == "delete":
        document["jobs"][job]["steps"].remove(step)
    elif bypass == "echo":
        step["run"] = "echo " + step["run"]
    elif bypass == "comment":
        step["run"] = "# " + step["run"]
    elif bypass == "or-true":
        step["run"] = step["run"].strip() + " || true"
    else:
        step[bypass] = {"if": "${{ false }}", "continue-on-error": True, "shell": "echo {0}"}[
            bypass
        ]
    with pytest.raises(AssertionError):
        _assert_readiness_workflows(release, opencode)


@pytest.mark.parametrize(
    "bypass",
    [
        "registry-needs",
        "opencode-needs",
        "prod-filter",
        "permissions",
        "concurrency",
        "order",
        "job-continue",
        "always-publish",
        "wrong-root",
        "checkout-main",
        "checksum",
    ],
)
def test_readiness_workflow_guard_rejects_dependency_and_order_bypasses(bypass):
    release = _workflow("release.yml")
    opencode = _workflow("release-opencode-plugin.yml")
    registry = release["jobs"]["mcp-registry"]
    if bypass == "registry-needs":
        registry["needs"] = "preflight"
    elif bypass == "opencode-needs":
        opencode["jobs"]["publish"]["needs"] = []
    elif bypass == "prod-filter":
        registry["if"] = "${{ always() }}"
    elif bypass == "permissions":
        registry["permissions"] = {"contents": "read"}
    elif bypass == "concurrency":
        registry["concurrency"]["cancel-in-progress"] = True
    elif bypass == "order":
        registry["steps"][-1], registry["steps"][2] = registry["steps"][2], registry["steps"][-1]
    elif bypass == "job-continue":
        registry["continue-on-error"] = True
    elif bypass == "always-publish":
        opencode["jobs"]["publish"]["if"] = "${{ always() }}"
    elif bypass == "wrong-root":
        _required_step(opencode, "preflight", "pypi-core")["working-directory"] = "."
    elif bypass == "checkout-main":
        registry["steps"][0]["with"]["ref"] = "main"
    else:
        step = _required_step(release, "mcp-registry", "publisher-install")
        step["run"] = step["run"].replace("sha256sum --check --strict", "cat")
    with pytest.raises(AssertionError):
        _assert_readiness_workflows(release, opencode)


_CLAUDE = "packages/memtomem-claude-plugin"
_CLAUDE_PYTHON = ("--python", "3.12")
_CLAUDE_LAUNCH = (*_CLAUDE_PYTHON, "--from", "memtomem[onnx]==0.6.7", "memtomem-server")
_CLAUDE_CONTRACT = "packages/memtomem-plugin-assets/contract.toml"


def _claude_repo(
    tmp_path: Path,
    *,
    version: object = "0.5.11",
    args: tuple[object, ...] = _CLAUDE_LAUNCH,
    core: str = "0.6.7",
    extras: tuple[str, ...] = ("onnx",),
    hermes: str = '[hermes]\npython = "3.12"\n',
) -> Path:
    repo = tmp_path / "claude"
    (repo / _CLAUDE / ".claude-plugin").mkdir(parents=True)
    (repo / _CLAUDE / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "memtomem", "version": version}), encoding="utf-8"
    )
    (repo / _CLAUDE / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"memtomem": {"command": "uvx", "args": list(args)}}}),
        encoding="utf-8",
    )
    contract = repo / _CLAUDE_CONTRACT
    contract.parent.mkdir(parents=True)
    contract.write_text(
        f'[core]\nversion = "{core}"\nmcp_extras = {json.dumps(list(extras))}\n{hermes}',
        encoding="utf-8",
    )
    return repo


def _no_network(*_: object) -> object:
    pytest.fail("network called")


def test_claude_plugin_probes_the_core_pin_its_launch_command_ships(tmp_path):
    calls = []

    def fetch(url, timeout):
        calls.append((url, timeout))
        return 200, _pypi_metadata(version="0.6.7")

    # The core version is what is probed, not the plugin's own 0.5.11.
    repo = _claude_repo(tmp_path)
    assert rp.validate_claude_plugin("claude-plugin-v0.5.11", repo, fetch_json=fetch) == "0.5.11"
    assert calls == [("https://pypi.org/pypi/memtomem/0.6.7/json", 10)]


@pytest.mark.parametrize(
    "tag",
    [
        "claude-plugin-v0.5.12",
        "claude-plugin-v0.5.11rc1",
        "claude-plugin-v0.5.11.1",
        "claude-plugin-0.5.11",
        "v0.5.11",
        "opencode-v0.5.11",
    ],
)
def test_claude_plugin_refuses_a_tag_that_is_not_this_version_before_any_network(tmp_path, tag):
    with pytest.raises(rp.ReleaseCheckError, match="tag"):
        rp.validate_claude_plugin(tag, _claude_repo(tmp_path), fetch_json=_no_network)


@pytest.mark.parametrize("version", ["0.5.11rc1", "0.5.11.1", 5, None])
def test_claude_plugin_refuses_a_manifest_version_no_tag_can_name(tmp_path, version):
    repo = _claude_repo(tmp_path, version=version)
    with pytest.raises(rp.ReleaseCheckError):
        rp.validate_claude_plugin(f"claude-plugin-v{version}", repo, fetch_json=_no_network)


@pytest.mark.parametrize(
    "args",
    [
        (*_CLAUDE_PYTHON, "--from", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--with", "memtomem[onnx]==0.6.7", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", "memtomem[onnx]==0.6.7", "memtomem==0.6.7"),
        (*_CLAUDE_LAUNCH, "MemToMem>=999.0.0"),
        (*_CLAUDE_PYTHON, "--from", 7, "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", "memtomem[onnx]>=0.6.7", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", "memtomem[onnx]==0.6.8", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", "memtomem[all]==0.6.7", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", "memtomem==0.6.7", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", "memtomem[]==0.6.7", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", " memtomem[onnx]==0.6.7", "memtomem-server"),
        (*_CLAUDE_PYTHON, "--from", "MemToMem[onnx]==0.6.7", "memtomem-server"),
        # The interpreter request: dropped, another minor, an open range, or out of place.
        _CLAUDE_LAUNCH[2:],
        ("--python", "3.13", *_CLAUDE_LAUNCH[2:]),
        ("--python", ">=3.12", *_CLAUDE_LAUNCH[2:]),
        (*_CLAUDE_LAUNCH[2:4], *_CLAUDE_PYTHON, "memtomem-server"),
    ],
)
def test_claude_plugin_refuses_a_launch_that_is_not_the_contract_one_before_any_network(
    tmp_path, args
):
    with pytest.raises(rp.ReleaseCheckError, match="the plugin contract expects"):
        rp.validate_claude_plugin(
            "claude-plugin-v0.5.11", _claude_repo(tmp_path, args=args), fetch_json=_no_network
        )


def test_claude_plugin_refuses_a_launch_left_behind_by_a_contract_bump(tmp_path):
    """The contract moved to a new core and the plugin was not re-rendered."""
    repo = _claude_repo(tmp_path, core="0.6.8")
    with pytest.raises(rp.ReleaseCheckError, match="the plugin contract expects") as error:
        rp.validate_claude_plugin("claude-plugin-v0.5.11", repo, fetch_json=_no_network)
    assert "memtomem[onnx]==0.6.8" in str(error.value)


@pytest.mark.parametrize(
    "extras,pin", [((), "memtomem[]==0.6.7"), (("onnx", "web_ui"), "memtomem[onnx,web_ui]==0.6.7")]
)
def test_claude_plugin_accepts_whatever_extras_the_contract_renders(tmp_path, extras, pin):
    args = (*_CLAUDE_PYTHON, "--from", pin, "memtomem-server")
    repo = _claude_repo(tmp_path, args=args, extras=extras)
    reply = (200, _pypi_metadata(version="0.6.7"))
    assert rp.validate_claude_plugin("claude-plugin-v0.5.11", repo, fetch_json=lambda *_: reply)


@pytest.mark.parametrize(
    "hermes",
    [
        "",
        "[hermes]\n",
        "[hermes]\npython = 3.12\n",
        '[hermes]\npython = ""\n',
        '[hermes]\npython = " "\n',
        '[hermes]\npython = ">=3.12"\n',
        '[hermes]\npython = "3.12.1"\n',
        '[hermes]\npython = "3"\n',
    ],
)
def test_claude_plugin_refuses_a_contract_with_no_interpreter_to_ask_uv_for(tmp_path, hermes):
    repo = _claude_repo(tmp_path, hermes=hermes)
    with pytest.raises(rp.ReleaseCheckError, match=r"hermes\.python"):
        rp.validate_claude_plugin("claude-plugin-v0.5.11", repo, fetch_json=_no_network)


@pytest.mark.parametrize("contract", ["", "[core]\n", '[core]\nversion = "0.6.7"\n', None])
def test_claude_plugin_refuses_an_unusable_contract_before_any_network(tmp_path, contract):
    repo = _claude_repo(tmp_path)
    if contract is None:
        (repo / _CLAUDE_CONTRACT).unlink()
    else:
        (repo / _CLAUDE_CONTRACT).write_text(contract, encoding="utf-8")
    with pytest.raises(rp.ReleaseCheckError, match="contract"):
        rp.validate_claude_plugin("claude-plugin-v0.5.11", repo, fetch_json=_no_network)


_CLAUDE_SERVER = json.dumps({"command": "uvx", "args": list(_CLAUDE_LAUNCH)})


@pytest.mark.parametrize(
    "content",
    [
        "[",
        "[]",
        '{"servers": {}}',
        '{"mcpServers": {}}',
        '{"mcpServers": {"other": %s}}' % _CLAUDE_SERVER,
        '{"mcpServers": {"memtomem": %s, "second": %s}}' % (_CLAUDE_SERVER, _CLAUDE_SERVER),
        '{"mcpServers": {"memtomem": []}}',
        '{"mcpServers": {"memtomem": {"command": "uvx", "args": "--from"}}}',
        '{"mcpServers": {"memtomem": %s}}' % _CLAUDE_SERVER.replace("uvx", "npx"),
        None,
    ],
)
def test_claude_plugin_refuses_an_unreadable_launch_file_before_any_network(tmp_path, content):
    repo = _claude_repo(tmp_path)
    launch = repo / _CLAUDE / ".mcp.json"
    if content is None:
        launch.unlink()
    else:
        launch.write_text(content, encoding="utf-8")
    with pytest.raises(rp.ReleaseCheckError, match=r"\.mcp\.json"):
        rp.validate_claude_plugin("claude-plugin-v0.5.11", repo, fetch_json=_no_network)


@pytest.mark.parametrize("status,reason", [(404, "absent"), (503, "could not confirm")])
def test_claude_plugin_missing_or_unavailable_pypi_fails_with_recovery(tmp_path, status, reason):
    calls = []

    def fetch(*args):
        calls.append(args)
        return status, None

    with pytest.raises(rp.ReleaseCheckError) as error:
        rp.validate_claude_plugin("claude-plugin-v0.5.11", _claude_repo(tmp_path), fetch_json=fetch)
    message = str(error.value)
    assert all(text in message for text in ["memtomem==0.6.7", reason, "approve", "rerun"])
    assert len(calls) == 1


@pytest.mark.parametrize("allowed", [True, False])
def test_claude_plugin_cli_reports_the_gate_result(tmp_path, monkeypatch, capsys, allowed):
    reply = (200, _pypi_metadata(version="0.6.7")) if allowed else (404, None)
    monkeypatch.setattr(rp, "_request_json", lambda *_: reply)
    args = ["claude-plugin", "--tag", "claude-plugin-v0.5.11", "--repo-root"]
    assert rp.main([*args, str(_claude_repo(tmp_path))]) == (0 if allowed else 1)
    output = capsys.readouterr()
    assert ("release preflight failed" in output.err) is not allowed
    assert ("0.5.11" in output.out) is allowed


def _load_publisher() -> ModuleType:
    path = _ROOT / "tools" / "publish_claude_plugin_branch.py"
    spec = importlib.util.spec_from_file_location("publish_claude_plugin_branch", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CLAUDE_WORKFLOW = "release-claude-plugin.yml"
_CLAUDE_GATE_PREFIX = ("python", "tools/release_preflight.py", "claude-plugin")
_WAIT_CI_PREFIX = ("python", "tools/release_preflight.py", "wait-ci")
_PUBLISHER_PREFIX = ("python", "tools/publish_claude_plugin_branch.py")
_CLAUDE_GATES = ["plugin-gate", "fetch-main", "on-main", "wait-ci"]
_CLAUDE_COMMANDS = [*(("preflight", gate) for gate in _CLAUDE_GATES), ("publish", "publish")]
_BOT = "github-actions[bot]"
_BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def _triggers(document: dict) -> dict:
    # YAML 1.1 reads a bare ``on`` key as the boolean true.
    return document[True] if True in document else document["on"]


def _assert_claude_plugin_workflow(document: dict) -> None:
    """The Claude plugin release publishes only from a tag, and only past every gate."""
    assert _triggers(document) == {"push": {"tags": ["claude-plugin-v[0-9]*"]}}
    assert document["concurrency"] == {
        "group": "release-claude-plugin",
        "cancel-in-progress": False,
    }
    assert "permissions" not in document
    assert set(document["jobs"]) == {"preflight", "publish"}
    # ``defaults.run`` is inherited by every step: a shell of ``echo {0}`` there
    # turns each gate into a printout without touching the steps this guard reads.
    assert "defaults" not in document
    for job in document["jobs"].values():
        assert "defaults" not in job
    for job_name, step_id in _CLAUDE_COMMANDS:
        # The argv comparisons below see ``$GITHUB_SHA`` whichever way it was
        # quoted; the shell only expands it outside single quotes.
        assert "'" not in _required_step(document, job_name, step_id)["run"]

    preflight = document["jobs"]["preflight"]
    assert preflight["permissions"] == {"actions": "read", "contents": "read"}
    assert "if" not in preflight
    checkout = preflight["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert [step.get("id") for step in preflight["steps"][1:]] == _CLAUDE_GATES
    argv = _single_command_argv(document, "preflight", "plugin-gate", _CLAUDE_GATE_PREFIX)
    args = rp._build_parser().parse_args(argv[len(_CLAUDE_GATE_PREFIX) - 1 :])
    assert (args.tag, args.repo_root) == ("$GITHUB_REF_NAME", Path("."))
    fetch = ("git", "fetch", "--no-tags", "origin", "main:refs/remotes/origin/main")
    assert _single_command_argv(document, "preflight", "fetch-main", fetch) == list(fetch)
    on_main = ("git", "merge-base", "--is-ancestor", "$GITHUB_SHA", "origin/main")
    assert _single_command_argv(document, "preflight", "on-main", on_main) == list(on_main)
    argv = _single_command_argv(document, "preflight", "wait-ci", _WAIT_CI_PREFIX)
    args = rp._build_parser().parse_args(argv[len(_WAIT_CI_PREFIX) - 1 :])
    assert (args.repository, args.sha) == ("$GITHUB_REPOSITORY", "$GITHUB_SHA")
    assert (args.timeout_seconds, args.interval_seconds) == (2400, 15)
    wait_ci = _required_step(document, "preflight", "wait-ci")
    assert wait_ci.get("env") == {"GITHUB_TOKEN": "${{ github.token }}"}

    publish = document["jobs"]["publish"]
    assert publish.get("needs") == "preflight"
    assert "if" not in publish  # No always() bypass of a failed preflight.
    assert publish["permissions"] == {"contents": "write"}
    assert publish.get("environment") == {"name": "claude-plugin-directory"}
    # Checkout and the publisher only: any further step could use the write token.
    assert len(publish["steps"]) == 2
    checkout = publish["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    # The publisher pushes with the credentials this checkout keeps.
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": True}
    step = _required_step(document, "publish", "publish")
    assert step is publish["steps"][1]
    assert step.get("env") == {
        "GIT_AUTHOR_NAME": _BOT,
        "GIT_AUTHOR_EMAIL": _BOT_EMAIL,
        "GIT_COMMITTER_NAME": _BOT,
        "GIT_COMMITTER_EMAIL": _BOT_EMAIL,
    }
    publisher = _load_publisher()
    argv = _single_command_argv(document, "publish", "publish", _PUBLISHER_PREFIX)
    args = publisher._build_parser().parse_args(argv[len(_PUBLISHER_PREFIX) :])
    assert vars(args) == {
        "source": "$GITHUB_SHA",
        "remote": "origin",
        "branch": "claude-plugin-directory",
        "repo_root": Path.cwd(),
        "dry_run": False,
    }


def test_claude_plugin_workflow_publishes_only_from_a_tag_past_every_gate():
    _assert_claude_plugin_workflow(_workflow(_CLAUDE_WORKFLOW))


@pytest.mark.parametrize("target", [*_CLAUDE_GATES, "publish"])
@pytest.mark.parametrize(
    "bypass", ["delete", "echo", "if", "continue-on-error", "shell", "comment", "or-true"]
)
def test_claude_plugin_workflow_guard_rejects_disabled_or_decoy_commands(target, bypass):
    document = _workflow(_CLAUDE_WORKFLOW)
    job = "publish" if target == "publish" else "preflight"
    step = _required_step(document, job, target)
    if bypass == "delete":
        document["jobs"][job]["steps"].remove(step)
    elif bypass == "echo":
        step["run"] = "echo " + step["run"]
    elif bypass == "comment":
        step["run"] = "# " + step["run"]
    elif bypass == "or-true":
        step["run"] = step["run"].strip() + " || true"
    else:
        step[bypass] = {"if": "${{ false }}", "continue-on-error": True, "shell": "echo {0}"}[
            bypass
        ]
    with pytest.raises(AssertionError):
        _assert_claude_plugin_workflow(document)


def _reword(document: dict, job: str, step_id: str, old: str, new: str) -> None:
    step = _required_step(document, job, step_id)
    assert old in step["run"], f"mutation would change nothing: {old!r} not in {step['run']!r}"
    step["run"] = step["run"].replace(old, new)


@pytest.mark.parametrize(
    "bypass",
    [
        "dispatch",
        "branch-trigger",
        "any-tag",
        "concurrency",
        "top-level-write",
        "workflow-default-shell",
        "preflight-default-shell",
        "publish-default-shell",
        "preflight-default-directory",
        "preflight-write",
        "preflight-credentials",
        "gate-order",
        "gate-fixed-tag",
        "gate-single-quoted-tag",
        "on-main-other-ref",
        "on-main-single-quoted-sha",
        "wait-ci-other-sha",
        "wait-ci-single-quoted-sha",
        "wait-ci-no-token",
        "publish-needs",
        "publish-always",
        "publish-job-continue",
        "publish-no-environment",
        "publish-no-credentials",
        "publish-extra-step",
        "publisher-dry-run",
        "publisher-other-source",
        "publisher-single-quoted-source",
        "publisher-other-branch",
        "publisher-other-remote",
        "publisher-no-identity",
        "publisher-extra-env",
    ],
)
def test_claude_plugin_workflow_guard_rejects_trigger_order_and_scope_bypasses(bypass):
    document = _workflow(_CLAUDE_WORKFLOW)
    preflight = document["jobs"]["preflight"]
    publish = document["jobs"]["publish"]
    if bypass == "dispatch":
        _triggers(document)["workflow_dispatch"] = {}
    elif bypass == "branch-trigger":
        _triggers(document)["push"]["branches"] = ["main"]
    elif bypass == "any-tag":
        _triggers(document)["push"]["tags"] = ["*"]
    elif bypass == "concurrency":
        document["concurrency"]["cancel-in-progress"] = True
    elif bypass == "top-level-write":
        document["permissions"] = {"contents": "write"}
    elif bypass == "workflow-default-shell":
        document["defaults"] = {"run": {"shell": "echo {0}"}}
    elif bypass == "preflight-default-shell":
        preflight["defaults"] = {"run": {"shell": "echo {0}"}}
    elif bypass == "publish-default-shell":
        publish["defaults"] = {"run": {"shell": "echo {0}"}}
    elif bypass == "preflight-default-directory":
        preflight["defaults"] = {"run": {"working-directory": "docs"}}
    elif bypass == "preflight-write":
        preflight["permissions"]["contents"] = "write"
    elif bypass == "preflight-credentials":
        preflight["steps"][0]["with"]["persist-credentials"] = True
    elif bypass == "gate-order":
        preflight["steps"][1], preflight["steps"][4] = preflight["steps"][4], preflight["steps"][1]
    elif bypass == "gate-fixed-tag":
        _reword(document, "preflight", "plugin-gate", '"$GITHUB_REF_NAME"', "claude-plugin-v0.5.11")
    elif bypass == "gate-single-quoted-tag":
        _reword(document, "preflight", "plugin-gate", '"$GITHUB_REF_NAME"', "'$GITHUB_REF_NAME'")
    elif bypass == "on-main-other-ref":
        _reword(document, "preflight", "on-main", "origin/main", "HEAD")
    elif bypass == "on-main-single-quoted-sha":
        _reword(document, "preflight", "on-main", '"$GITHUB_SHA"', "'$GITHUB_SHA'")
    elif bypass == "wait-ci-other-sha":
        _reword(document, "preflight", "wait-ci", '"$GITHUB_SHA"', "HEAD")
    elif bypass == "wait-ci-single-quoted-sha":
        _reword(document, "preflight", "wait-ci", '"$GITHUB_SHA"', "'$GITHUB_SHA'")
    elif bypass == "wait-ci-no-token":
        del _required_step(document, "preflight", "wait-ci")["env"]
    elif bypass == "publish-needs":
        publish["needs"] = []
    elif bypass == "publish-always":
        publish["if"] = "${{ always() }}"
    elif bypass == "publish-job-continue":
        publish["continue-on-error"] = True
    elif bypass == "publish-no-environment":
        del publish["environment"]
    elif bypass == "publish-no-credentials":
        publish["steps"][0]["with"]["persist-credentials"] = False
    elif bypass == "publish-extra-step":
        publish["steps"].append({"run": "git push origin HEAD:refs/heads/claude-plugin-directory"})
    elif bypass == "publisher-dry-run":
        _reword(document, "publish", "publish", "--remote origin", "--remote origin --dry-run")
    elif bypass == "publisher-other-source":
        _reword(document, "publish", "publish", '"$GITHUB_SHA"', "origin/main")
    elif bypass == "publisher-single-quoted-source":
        _reword(document, "publish", "publish", '"$GITHUB_SHA"', "'$GITHUB_SHA'")
    elif bypass == "publisher-other-branch":
        _reword(document, "publish", "publish", "--branch claude-plugin-directory", "--branch main")
    elif bypass == "publisher-other-remote":
        _reword(document, "publish", "publish", "--remote origin", "--remote upstream")
    elif bypass == "publisher-no-identity":
        del _required_step(document, "publish", "publish")["env"]["GIT_COMMITTER_EMAIL"]
    else:
        _required_step(document, "publish", "publish")["env"]["GITHUB_TOKEN"] = (
            "${{ github.token }}"
        )
    with pytest.raises(AssertionError):
        _assert_claude_plugin_workflow(document)
