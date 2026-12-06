#!/usr/bin/env python3
"""Fail-closed release tag, CI, and distribution contract checks."""

from __future__ import annotations

import argparse
import email
import functools
import http.client
import json
import math
import os
import re
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, NamedTuple


_PROD_TAG_RE = re.compile(r"^v(?P<version>\d+\.\d+\.\d+)$")
_TEST_TAG_RE = re.compile(r"^test-v(?P<version>\d+\.\d+\.\d+)a\d+$")
_SECURITY_DIRECT_NAMES = {
    "cryptography",
    "starlette",
    "idna",
    "pyjwt",
    "python-multipart",
    "opentelemetry-api",
}
_REQUIRED_URLLIB3_EXTRAS = {"all", "langfuse", "onnx"}
_TERMINAL_FAILURES = {"action_required", "cancelled", "failure", "stale", "timed_out"}
_SDIST_TOP_LEVEL_ALLOWLIST = {
    ".gitignore",
    "LICENSE",
    "PKG-INFO",
    "README.md",
    "pyproject.toml",
    "src",
    "tests-js",
}


class ReleaseCheckError(RuntimeError):
    """A release invariant was not met."""


class _ProbePending(ReleaseCheckError):
    """A missing or temporarily unavailable release may become visible later."""


_REGISTRY_SERVER_NAME = "io.github.memtomem/memtomem"
_FetchJSON = Callable[[str, float], tuple[int, Any]]
# Both HTTP boundaries deliberately handle the full protocol-error family.
# Callers decide whether to retry; persistent protocol/configuration errors
# must end in a diagnostic refusal, not escape the gate as a raw traceback.
# Decode errors have separate policies. ``_request_json``, which serves the PyPI
# metadata checks and the MCP registry version lookup, treats a JSON or Unicode
# decoding error as terminal; CI polling aborts on the third consecutive API error
# (two retries). The OpenCode PyPI probe retries this family and 429/5xx a bounded
# number of times (``_retry_transient``); the MCP registry version lookup does not.
_HTTP_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)
_TRANSIENT_ATTEMPTS = 3
_TRANSIENT_DELAY_SECONDS = 2.0


def _retry_transient(fetch_json: _FetchJSON, *, sleep: Callable[[float], None]) -> _FetchJSON:
    """Retry a transport failure or a 429/5xx answer; pass every other outcome through.

    Only for a probe whose sole passing answer is a complete, valid 200 from the call
    that ends the retries: a failed attempt it discards could not have passed anyway.
    """

    def fetch(url: str, timeout: float) -> tuple[int, Any]:
        attempts = _TRANSIENT_ATTEMPTS
        for attempt in range(1, attempts + 1):
            try:
                status, payload = fetch_json(url, timeout)
            except _ProbePending as exc:
                if attempt == attempts:
                    raise
                reason = str(exc)
            else:
                if attempt == attempts or not (status == 429 or 500 <= status < 600):
                    return status, payload
                reason = f"HTTP {status} at {url}"
            delay = _TRANSIENT_DELAY_SECONDS * attempt
            print(
                f"Retrying in {delay:g}s after attempt {attempt} of {attempts}: {reason}",
                file=sys.stderr,
            )
            sleep(delay)
        raise AssertionError("unreachable")

    return fetch


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: a 3xx raises ``HTTPError`` with its own status."""

    # Overridden here and not at ``redirect_request``: urllib parses ``Location`` before
    # it calls that, and a malformed one raises a bare ``ValueError``.
    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _open_without_redirects(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def _request_json(url: str, timeout: float, *, follow_redirects: bool = True) -> tuple[int, Any]:
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "memtomem-release-preflight"}
    )
    open_url = urllib.request.urlopen if follow_redirects else _open_without_redirects
    try:
        with open_url(request, timeout=timeout) as response:  # noqa: S310
            if response.status != 200:
                return response.status, None
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        # Readiness depends on the HTTP status, not a registry's error-body shape.
        exc.close()
        return exc.code, None
    except (json.JSONDecodeError, UnicodeError) as exc:
        # Treat malformed release metadata as invalid rather than spend the
        # readiness window retrying a potentially persistent payload defect.
        # Transport truncation reported as IncompleteRead remains pending below.
        raise ReleaseCheckError(f"invalid JSON from {url}: {exc}") from exc
    except _HTTP_TRANSPORT_ERRORS as exc:
        raise _ProbePending(f"could not confirm {url}: {exc}") from exc


def _contains_mcp_name(description: str, server_name: str) -> bool:
    # Match registry v1.8.1 internal/validators/registries/mcpname.go: a name
    # must terminate, but an unspaced HTML comment close is also a boundary.
    return (
        re.search(
            re.escape(f"mcp-name: {server_name}") + r"(?=$|[^A-Za-z0-9._/-]|-->|--!>)",
            description,
        )
        is not None
    )


def _probe_pypi_release(
    version: str,
    *,
    fetch_json: _FetchJSON,
    timeout: float = 10,
    server_name: str | None = None,
) -> None:
    url = f"https://pypi.org/pypi/memtomem/{urllib.parse.quote(version, safe='')}/json"
    status, payload = fetch_json(url, timeout)
    if status == 404:
        raise _ProbePending(f"memtomem=={version} is absent from PyPI (HTTP 404 at {url})")
    if status == 429 or 500 <= status < 600:
        raise _ProbePending(f"could not confirm memtomem=={version}: HTTP {status} at {url}")
    if status != 200:
        raise ReleaseCheckError(f"cannot verify memtomem=={version}: HTTP {status} at {url}")
    info = payload.get("info") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        raise ReleaseCheckError(f"invalid PyPI metadata for memtomem=={version} at {url}: no info")
    if info.get("name") != "memtomem" or info.get("version") != version:
        raise ReleaseCheckError(f"PyPI package/version mismatch for memtomem=={version} at {url}")
    if server_name is not None:
        description = info.get("description")
        if not isinstance(description, str):
            raise ReleaseCheckError(f"invalid PyPI description for memtomem=={version} at {url}")
        if not _contains_mcp_name(description, server_name):
            raise _ProbePending(
                f"memtomem=={version} at {url} lacks the complete ownership token "
                f"'mcp-name: {server_name}'"
            )


def _contract_core_requirement(repo_root: Path) -> tuple[str, str]:
    """The core version the plugin contract pins, and the launch requirement it renders to."""
    core = _load_toml(repo_root / "packages/memtomem-plugin-assets/contract.toml").get("core")
    if not isinstance(core, dict) or not isinstance(core.get("version"), str):
        raise ReleaseCheckError("plugin contract has no core.version")
    version = version_from_tag(f"v{core['version']}")
    extras = core.get("mcp_extras")
    if not isinstance(extras, list) or not all(
        isinstance(extra, str) and re.fullmatch(r"[A-Za-z0-9_-]+", extra) for extra in extras
    ):
        raise ReleaseCheckError("plugin contract has invalid core.mcp_extras")
    return version, f"memtomem[{','.join(extras)}]=={version}"


def _contract_launch_python(repo_root: Path) -> str:
    """The interpreter every bundle's launch line asks uv for."""
    hermes = _load_toml(repo_root / "packages/memtomem-plugin-assets/contract.toml").get("hermes")
    python = hermes.get("python") if isinstance(hermes, dict) else None
    # A pinned minor only: an open range lets uv pick a Python newer than the classifiers.
    if not isinstance(python, str) or not re.fullmatch(r"3\.\d+", python):
        raise ReleaseCheckError("plugin contract has no pinned-minor hermes.python")
    return python


def _contract_launch_args(repo_root: Path) -> tuple[str, list[str]]:
    """The core version the contract pins, and the launch arguments it renders to."""
    version, requirement = _contract_core_requirement(repo_root)
    python = _contract_launch_python(repo_root)
    return version, ["--python", python, "--from", requirement, "memtomem-server"]


def validate_opencode_pypi(
    repo_root: Path,
    *,
    fetch_json: _FetchJSON | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Require the core version actually pinned by OpenCode to exist on PyPI."""
    version, requirement = _contract_core_requirement(repo_root)
    generated = (repo_root / "packages/opencode-memtomem/src/generated.ts").read_text(
        encoding="utf-8"
    )
    for field, expected in (("CORE_VERSION", version), ("MCP_REQUIREMENT", requirement)):
        values = re.findall(rf'^export const {field} = "([^"\n]*)";$', generated, re.MULTILINE)
        if values != [expected]:
            raise ReleaseCheckError(f"OpenCode generated {field} does not match {expected!r}")
    # The server builds its command from this array, not from MCP_REQUIREMENT, so the
    # array is what decides which core the published package launches. Only the
    # renderer's own shape is accepted: the name once, as a one-line export. A copy in a
    # comment beside a reformatted export would otherwise be the one compared.
    _, launch = _contract_launch_args(repo_root)
    arrays = re.findall(
        r"^export const MCP_LAUNCH_ARGS = (\[[^\n]*\]) as const;$", generated, re.MULTILINE
    )
    try:
        rendered = [json.loads(array) for array in arrays]
    except ValueError:
        rendered = []
    if generated.count("MCP_LAUNCH_ARGS") != 1 or rendered != [launch]:
        raise ReleaseCheckError(f"OpenCode generated MCP_LAUNCH_ARGS does not match {launch!r}")
    try:
        _probe_pypi_release(
            version, fetch_json=_retry_transient(fetch_json or _request_json, sleep=sleep)
        )
    except ReleaseCheckError as exc:
        raise ReleaseCheckError(
            f"OpenCode cannot publish while memtomem=={version} is unverified: {exc}. "
            f"Wait for / approve the PyPI v{version} release, confirm propagation, "
            "then rerun the OpenCode release."
        ) from exc
    return version


_CLAUDE_PLUGIN = "packages/memtomem-claude-plugin"
_CLAUDE_TAG_RE = re.compile(r"^claude-plugin-v(?P<version>\d+\.\d+\.\d+)$")


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseCheckError(f"cannot read {label}: {exc}") from exc
    if not isinstance(document, dict):
        raise ReleaseCheckError(f"{label} is not a JSON object")
    return document


def _claude_launch_pin(repo_root: Path) -> str:
    """The core version the Claude plugin launches, once its launch command is the rendered one.

    The plugin contract already says what the launch command must be, and the
    OpenCode gate already validates it. Comparing the shipped ``.mcp.json``
    with that leaves no requirement syntax to recognise here.
    """
    version, args = _contract_launch_args(repo_root)
    expected = {"command": "uvx", "args": args}
    label = f"{_CLAUDE_PLUGIN}/.mcp.json"
    servers = _load_json_object(repo_root / label, label).get("mcpServers")
    if not isinstance(servers, dict) or list(servers) != ["memtomem"]:
        raise ReleaseCheckError(f"{label} must define exactly one server, named memtomem")
    server = servers["memtomem"]
    launch = {key: server.get(key) for key in expected} if isinstance(server, dict) else server
    if launch != expected:
        raise ReleaseCheckError(
            f"{label} launches {launch!r}; the plugin contract expects {expected!r}"
        )
    return version


def validate_claude_plugin(
    tag: str, repo_root: Path, *, fetch_json: _FetchJSON | None = None
) -> str:
    """Require a Claude plugin tag to name the shipped version and an installable core."""
    match = _CLAUDE_TAG_RE.fullmatch(tag)
    if match is None:
        raise ReleaseCheckError(f"unsupported tag {tag!r}; expected claude-plugin-vX.Y.Z")
    label = f"{_CLAUDE_PLUGIN}/.claude-plugin/plugin.json"
    version = _load_json_object(repo_root / label, label).get("version")
    if version != match.group("version"):
        raise ReleaseCheckError(f"tag {tag!r} does not match {label} version {version!r}")
    core = _claude_launch_pin(repo_root)
    try:
        _probe_pypi_release(core, fetch_json=fetch_json or _request_json)
    except ReleaseCheckError as exc:
        raise ReleaseCheckError(
            f"the Claude plugin cannot be published while memtomem=={core} is unverified: {exc}. "
            f"Wait for / approve the PyPI v{core} release, confirm propagation, "
            "then rerun the Claude plugin release."
        ) from exc
    return version


def validate_registry_publish(
    tag: str,
    repo_root: Path,
    *,
    timeout_seconds: float = 300,
    interval_seconds: float = 10,
    fetch_json: _FetchJSON | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Read-only gate: exact released ownership and an unused registry version."""
    if not _PROD_TAG_RE.fullmatch(tag):
        raise ReleaseCheckError("MCP registry publication requires a production vX.Y.Z tag")
    for label, value in (("timeout", timeout_seconds), ("interval", interval_seconds)):
        if not math.isfinite(value) or value <= 0:
            raise ReleaseCheckError(f"{label} must be finite and greater than zero")
    version = validate_contract(tag, repo_root, require_registry_manifest=True)
    manifest = json.loads((repo_root / "server.json").read_text(encoding="utf-8"))
    if manifest.get("name") != _REGISTRY_SERVER_NAME:
        raise ReleaseCheckError(f"server.json name must be {_REGISTRY_SERVER_NAME}")
    package = next(
        row
        for row in manifest["packages"]
        if row["registryType"] == "pypi" and row["identifier"] == "memtomem"
    )
    if package.get("registryBaseUrl", "https://pypi.org") != "https://pypi.org":
        raise ReleaseCheckError("server.json must use production PyPI https://pypi.org")
    lookup_json = fetch_json or functools.partial(_request_json, follow_redirects=False)
    fetch_json = fetch_json or _request_json
    deadline = monotonic() + timeout_seconds
    last_error = "no successful PyPI probe"
    while (remaining := deadline - monotonic()) > 0:
        try:
            _probe_pypi_release(
                version,
                fetch_json=fetch_json,
                timeout=min(10, remaining),
                server_name=_REGISTRY_SERVER_NAME,
            )
            break
        except _ProbePending as exc:
            last_error = str(exc)
            print(f"Waiting for PyPI: {last_error}", file=sys.stderr)
            sleep(min(interval_seconds, max(0, deadline - monotonic())))
    else:
        raise ReleaseCheckError(
            f"timed out after {timeout_seconds:g}s: {last_error}; "
            "confirm the released PyPI description before retrying registry publication"
        )
    # Deleted versions are immutable too; the default API hides them.
    name = urllib.parse.quote(_REGISTRY_SERVER_NAME, safe="")
    url = (
        f"https://registry.modelcontextprotocol.io/v0.1/servers/{name}/versions/{version}"
        "?include_deleted=true"
    )
    # One attempt on purpose: this gate passes on 404, and a retry can discard a response
    # urllib has already begun to read (a timeout while reading the headers raises from
    # urlopen like a refused connection) and then pass on a later 404. A transient failure
    # needs a job rerun.
    # 404 is the documented absence answer of this exact-version route. No second probe
    # backs it: a server-list lookup that also returned 404 could not tell a missing server
    # from a broken route, so the log names the route that was read as absence instead.
    # No redirect is followed, so a 404 counts only when the requested route answers it.
    status, _ = lookup_json(url, 10)
    if status == 200:
        raise ReleaseCheckError(
            f"{_REGISTRY_SERVER_NAME} version {version} is already listed at {url}; "
            "refusing a second publish (including deprecated or deleted versions)"
        )
    if status != 404:
        raise ReleaseCheckError(
            f"cannot confirm registry version is unused: HTTP {status} at {url}"
        )
    print(f"Treating HTTP 404 for requested URL {url} as version absence", file=sys.stderr)
    return version


def version_from_tag(tag: str) -> str:
    """Return the distribution version encoded by a supported release tag."""
    for pattern in (_PROD_TAG_RE, _TEST_TAG_RE):
        match = pattern.fullmatch(tag)
        if match:
            return match.group("version")
    raise ReleaseCheckError(f"unsupported release tag {tag!r}; expected vX.Y.Z or test-vX.Y.ZaN")


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseCheckError(f"cannot read valid TOML from {path}: {exc}") from exc


def project_version(repo_root: Path) -> str:
    pyproject = repo_root / "packages" / "memtomem" / "pyproject.toml"
    value = _load_toml(pyproject).get("project", {}).get("version")
    if not isinstance(value, str) or not value:
        raise ReleaseCheckError(f"missing project.version in {pyproject}")
    return value


def lock_version(repo_root: Path) -> str:
    lock_path = repo_root / "uv.lock"
    packages = _load_toml(lock_path).get("package", [])
    matches = [
        row
        for row in packages
        if isinstance(row, dict)
        and row.get("name") == "memtomem"
        and row.get("source") == {"editable": "packages/memtomem"}
    ]
    if len(matches) != 1:
        raise ReleaseCheckError(
            f"expected one editable memtomem package in {lock_path}, found {len(matches)}"
        )
    value = matches[0].get("version")
    if not isinstance(value, str) or not value:
        raise ReleaseCheckError(f"missing memtomem version in {lock_path}")
    return value


# Transcribed from the pinned schema, read rather than assumed:
#
#   Package.required = [registryType, identifier, transport], with no
#   ``if``/``then``/``allOf``/``dependentRequired`` anywhere in the definition
#   — the requirement does not vary by registryType, so pypi, oci and mcpb
#   records are all held to the same three keys. ``registryType`` itself has
#   no enum, so it is deliberately not checked against a list.
#
#   Every argument is a PositionalArgument or a NamedArgument. Both require
#   ``type``; NamedArgument also requires ``name``; PositionalArgument
#   requires ``value`` or ``valueHint`` (an ``anyOf``).
_PACKAGE_REQUIRED_KEYS = ("registryType", "identifier", "transport")
_ARGUMENT_TYPES = frozenset({"positional", "named"})


def _check_package_shape(package: dict, where: str, manifest_path: Path) -> None:
    """Reject a package entry the registry would reject at publish time.

    An ``isinstance(row, dict)`` sweep is not a shape check: ``{}`` clears it,
    then fails the ``registryType`` / ``identifier`` selection below and is
    never looked at again, leaving the count of real pypi entries at 1. A
    manifest carrying a malformed sibling therefore passed a check whose whole
    job is to fail closed — measured, ``('0.6.3', '0.6.3')``, accepted. So
    validate the shape of *every* entry, not only of the one we go on to read.

    The alternative is validating the document against the pinned schema with
    ``jsonschema``. That is strictly better coverage and was deliberately not
    taken: it adds a dependency to the release path, which runs
    ``--no-project`` on a bare interpreter. These checks are the subset that
    matters here, and the schema URL in ``server.json`` stays the source they
    are transcribed from.
    """
    missing = [key for key in _PACKAGE_REQUIRED_KEYS if key not in package]
    if missing:
        raise ReleaseCheckError(
            f"{where} in {manifest_path} is missing required key(s): {', '.join(missing)}"
        )
    for field in ("packageArguments", "runtimeArguments"):
        # ``field not in package``, not ``get(field) is None``: an explicit
        # ``"runtimeArguments": null`` is a present field carrying an invalid
        # value, and conflating it with an absent one let it skip every check
        # below. Absent is fine; null is a malformed record.
        if field not in package:
            continue
        arguments = package[field]
        if not isinstance(arguments, list):
            raise ReleaseCheckError(f"{where}.{field} in {manifest_path} is not an array")
        for position, argument in enumerate(arguments):
            at = f"{where}.{field}[{position}]"
            if not isinstance(argument, dict):
                raise ReleaseCheckError(f"{at} in {manifest_path} is not an object: {argument!r}")
            kind = argument.get("type")
            # ``isinstance`` before membership, not for tidiness: ``{"type": []}``
            # is unhashable and turns the ``in`` test into an uncaught TypeError
            # — a crash where the contract is supposed to produce a refusal.
            if not isinstance(kind, str) or kind not in _ARGUMENT_TYPES:
                raise ReleaseCheckError(
                    f"{at} in {manifest_path} has type {kind!r}, "
                    f"not one of {sorted(_ARGUMENT_TYPES)}"
                )
            if kind == "named":
                if "name" not in argument:
                    raise ReleaseCheckError(f"{at} in {manifest_path} is named but has no name")
                if not isinstance(argument["name"], str):
                    raise ReleaseCheckError(
                        f"{at} in {manifest_path} has a non-string name: {argument['name']!r}"
                    )
                # Stricter than the schema on purpose. ``NamedArgument.name``
                # is a plain ``string`` with no ``minLength`` or ``pattern``,
                # so ``""`` validates — and produces a flag that is not a
                # flag. This validator only ever runs against our own record,
                # where that is a defect to catch at tag time, not a foreign
                # record we would be wrong to reject.
                if not argument["name"]:
                    raise ReleaseCheckError(f"{at} in {manifest_path} has an empty name")
            # PositionalArgument is an ``anyOf`` over these two: one of them
            # has to be there or the entry contributes nothing to the command
            # line and is schema-invalid besides.
            if kind == "positional" and "value" not in argument and "valueHint" not in argument:
                raise ReleaseCheckError(
                    f"{at} in {manifest_path} is positional but has neither value nor valueHint"
                )


def registry_manifest_versions(repo_root: Path) -> tuple[str, str]:
    """Return (server version, pypi package version) from ``server.json``.

    The MCP registry rejects a record whose server version and packaged
    distribution version disagree, and it resolves the distribution from PyPI
    at publish time. Both therefore ride the same release tag as
    ``pyproject.toml`` and ``uv.lock`` — a fourth place a version can drift,
    so the release contract owns it rather than the publish step discovering
    it (the marker in ``packages/memtomem/README.md`` is verified against the
    *released* PyPI description, which is far too late to fix).
    """
    manifest_path = repo_root / "server.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseCheckError(f"cannot read valid JSON from {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ReleaseCheckError(f"{manifest_path} must contain a JSON object")
    server_version = manifest.get("version")
    if not isinstance(server_version, str) or not server_version:
        raise ReleaseCheckError(f"missing version in {manifest_path}")
    packages = manifest.get("packages")
    if not isinstance(packages, list):
        raise ReleaseCheckError(f"missing packages array in {manifest_path}")
    # A non-object entry is a malformed manifest, not a non-match: skipping it
    # would let ``[{valid}, null]`` pass a check whose whole job is to fail closed.
    for position, row in enumerate(packages):
        if not isinstance(row, dict):
            raise ReleaseCheckError(
                f"packages[{position}] in {manifest_path} is not an object: {row!r}"
            )
        _check_package_shape(row, f"packages[{position}]", manifest_path)
    pypi = [
        row
        for row in packages
        if row.get("registryType") == "pypi" and row.get("identifier") == "memtomem"
    ]
    if len(pypi) != 1:
        raise ReleaseCheckError(
            f"expected one pypi memtomem package in {manifest_path}, found {len(pypi)}"
        )
    package_version = pypi[0].get("version")
    if not isinstance(package_version, str) or not package_version:
        raise ReleaseCheckError(f"missing pypi package version in {manifest_path}")
    return server_version, package_version


def validate_contract(tag: str, repo_root: Path, *, require_registry_manifest: bool = False) -> str:
    """Validate tag, member metadata, lock metadata, and changelog parity.

    ``require_registry_manifest`` is opt-in because this validator runs against
    two different trees. A release validates the tree it is cutting, which must
    carry ``server.json``. The SBOM workflow runs *current* tooling against an
    **immutable historical checkout** (``release-sbom.yml`` checks out the tag
    into ``release/``), and every tag predating the manifest legitimately has no
    such file — making it mandatory there would break backfills for the whole
    existing release history. The release workflow passes the flag; a guard test
    pins that it keeps doing so, so the opt-in cannot rot into a silent skip.
    """
    expected = version_from_tag(tag)
    actual_project = project_version(repo_root)
    actual_lock = lock_version(repo_root)
    if require_registry_manifest:
        actual_server, actual_server_package = registry_manifest_versions(repo_root)
    else:
        actual_server = actual_server_package = expected
    if actual_project != expected:
        raise ReleaseCheckError(
            f"tag version {expected} does not match package version {actual_project}"
        )
    if actual_lock != expected:
        raise ReleaseCheckError(f"tag version {expected} does not match lock version {actual_lock}")
    if actual_server != expected:
        raise ReleaseCheckError(
            f"tag version {expected} does not match server.json version {actual_server}"
        )
    if actual_server_package != expected:
        raise ReleaseCheckError(
            f"tag version {expected} does not match server.json pypi package version "
            f"{actual_server_package}"
        )
    changelog = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    if not re.search(rf"^## \[{re.escape(expected)}\](?:\s|$)", changelog, re.MULTILINE):
        raise ReleaseCheckError(f"CHANGELOG.md has no release heading for {expected}")
    return expected


_PLUGIN_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
# tools/render_plugin_assets.py writes the provider's plugin.yaml version as one JSON-quoted
# scalar; reading that rendered line back needs no YAML parser (this tool runs --no-project).
_RENDERED_YAML_VERSION_RE = re.compile(r'^version: "([^"\\\n]*)"$', re.MULTILINE)


def _json_manifest_version(raw: str) -> object:
    return json.loads(raw).get("version")


def _rendered_yaml_manifest_version(raw: str) -> object:
    versions = _RENDERED_YAML_VERSION_RE.findall(raw)
    if len(versions) != 1:
        raise ValueError("expected exactly one rendered version line")
    return versions[0]


class _HermesPackage(NamedTuple):
    path: str
    manifest: str
    contract_key: str
    read_version: Callable[[str], object]
    unreadable: str


# Every package a catalog pins by commit SHA and manifest version: the Hermes catalog's two,
# and the OpenClaw bundle, which ClawHub publishes from a release commit under its manifest
# version. The tuple keeps its Hermes name; the check is the same for all three.
_HERMES_PACKAGES = (
    _HermesPackage(
        "packages/memtomem-hermes-plugin",
        "plugin.json",
        "hermes_version",
        _json_manifest_version,
        "is not a JSON object",
    ),
    _HermesPackage(
        "packages/memtomem-hermes-memory",
        "plugin.yaml",
        "hermes_memory_version",
        _rendered_yaml_manifest_version,
        "has no single rendered version line",
    ),
    _HermesPackage(
        "packages/memtomem-openclaw-bundle",
        ".codex-plugin/plugin.json",
        "openclaw_version",
        _json_manifest_version,
        "is not a JSON object",
    ),
)


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git and hand back the result; callers decide what each exit code means."""
    try:
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReleaseCheckError(f"cannot run git {args[0]}: {exc}") from exc


def _git_ok(repo_root: Path, *args: str) -> str:
    result = _git(repo_root, *args)
    if result.returncode != 0:
        raise ReleaseCheckError(
            f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout


def _hermes_manifest_version(repo_root: Path, package: _HermesPackage, rev: str, label: str) -> str:
    manifest = f"{package.path}/{package.manifest}"
    raw = _git_ok(repo_root, "show", f"{rev}:{manifest}")
    try:
        version = package.read_version(raw)
    except (ValueError, AttributeError) as exc:
        raise ReleaseCheckError(f"{manifest} at {label} {package.unreadable}") from exc
    if not isinstance(version, str) or not _PLUGIN_VERSION_RE.fullmatch(version):
        raise ReleaseCheckError(f"{manifest} at {label} has invalid version {version!r}")
    return version


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _previous_production_tag(tag: str, repo_root: Path) -> str:
    """The highest ``vX.Y.Z`` tag below *tag*'s version; test tags never count."""
    expected = _version_tuple(version_from_tag(tag))
    candidates = []
    for line in _git_ok(repo_root, "tag", "--list").splitlines():
        match = _PROD_TAG_RE.fullmatch(line.strip())
        if match and _version_tuple(match.group("version")) < expected:
            candidates.append((_version_tuple(match.group("version")), match.group(0)))
    if not candidates:
        raise ReleaseCheckError(
            f"no production tag older than {tag} "
            "(a shallow clone or a checkout without tags has none)"
        )
    return max(candidates)[1]


def previous_changelog_release(changelog: str, current: str) -> str | None:
    """The highest ``## [X.Y.Z]`` CHANGELOG heading below *current*.

    The docs guard reads this as the release a bump leaves behind, so it and
    ``validate_changelog_baseline`` share this one parse.
    """
    released = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.MULTILINE)
    older = [version for version in released if _version_tuple(version) < _version_tuple(current)]
    return max(older, key=_version_tuple) if older else None


def validate_changelog_baseline(tag: str, repo_root: Path) -> str:
    """Refuse a CHANGELOG whose previous release is not the previous production tag.

    ``test_no_doc_still_names_the_previous_release`` takes the previous release
    from the CHANGELOG headings. An unreleased heading below this tag moves that
    baseline up, and a released heading rewritten out of the parse moves it down;
    either way the docs guard checks for the wrong old version and passes. The
    tags are the release record, so the headings are held to them here.

    Returns the previous production tag.
    """
    baseline = _previous_production_tag(tag, repo_root)
    changelog = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    found = previous_changelog_release(changelog, version_from_tag(tag))
    if found != version_from_tag(baseline):
        heading = f"'## [{found}]'" if found else "missing"
        raise ReleaseCheckError(
            f"the highest CHANGELOG.md release heading below {tag} is {heading}, but the previous "
            f"production tag is {baseline}; an unreleased heading, or a released one not "
            "written as '## [X.Y.Z]', would make the docs guard check the wrong old version"
        )
    return baseline


def validate_hermes_version_bump(tag: str, repo_root: Path) -> str | None:
    """Refuse a pinned package that changed since the last release under the same version.

    Hermes installs a package at a commit SHA and its catalog entry pins the
    manifest version, and a ClawHub release of the OpenClaw bundle is a commit
    under its manifest version, so changed content under an unchanged version is
    invisible to anyone reading that version. The comparison is the *delivered* manifest,
    committed HEAD against the previous release commit; contract-to-manifest
    parity is the supply-chain tests' job. A version-only bump is allowed. Every
    package in ``_HERMES_PACKAGES`` is checked on its own.

    Returns the baseline tag, or None when the baseline predates every package.
    """
    # The verdict speaks for HEAD, so a package directory that differs from HEAD
    # would make it describe something other than what is on disk.
    for package in _HERMES_PACKAGES:
        dirty = _git_ok(
            repo_root, "status", "--porcelain", "--untracked-files=all", "--", package.path
        )
        if dirty.strip():
            raise ReleaseCheckError(
                f"{package.path} has uncommitted changes; commit them before the release check"
            )

    baseline = _previous_production_tag(tag, repo_root)
    base_commit = _git_ok(repo_root, "rev-parse", "--verify", f"refs/tags/{baseline}^{{commit}}")
    base_commit = base_commit.strip()

    ancestry = _git(repo_root, "merge-base", "--is-ancestor", base_commit, "HEAD")
    if ancestry.returncode == 1:
        raise ReleaseCheckError(
            f"previous release {baseline} is not an ancestor of HEAD; cannot tell what the "
            "pinned plugin packages changed since it"
        )
    if ancestry.returncode != 0:
        raise ReleaseCheckError(
            f"git merge-base failed ({ancestry.returncode}): {ancestry.stderr.strip()}"
        )

    present = [
        _check_hermes_package(repo_root, package, base_commit, baseline)
        for package in _HERMES_PACKAGES
    ]
    return baseline if any(present) else None


def _check_hermes_package(
    repo_root: Path, package: _HermesPackage, base_commit: str, baseline: str
) -> bool:
    """Refuse *package* if it changed since *baseline* without a higher version.

    Returns whether the package existed at the baseline (False = its first release).
    """
    # Only a successful, empty listing establishes absence; a failed one refuses.
    if not _git_ok(repo_root, "ls-tree", base_commit, "--", package.path).strip():
        return False

    # A configured external diff or textconv driver can report "no difference" for
    # changed bytes, so both are switched off: the question is about the blobs.
    diff = _git(
        repo_root,
        "diff",
        "--quiet",
        "--no-ext-diff",
        "--no-textconv",
        base_commit,
        "HEAD",
        "--",
        package.path,
    )
    if diff.returncode == 0:
        return True
    if diff.returncode != 1:
        raise ReleaseCheckError(f"git diff failed ({diff.returncode}): {diff.stderr.strip()}")
    previous = _hermes_manifest_version(repo_root, package, base_commit, baseline)
    current = _hermes_manifest_version(repo_root, package, "HEAD", "HEAD")
    if _version_tuple(current) <= _version_tuple(previous):
        raise ReleaseCheckError(
            f"{package.path} changed since {baseline} but its version is {current} "
            f"(was {previous}); bump [plugins] {package.contract_key} in "
            "packages/memtomem-plugin-assets/contract.toml and re-render"
        )
    return True


def _metadata_from_wheel(
    path: Path, *, package: str = "memtomem", dist_info: str | None = None
) -> email.message.Message:
    """The wheel's METADATA, after refusing an unsafe or unexpected member.

    Top-level members are *package* plus a ``.dist-info`` directory; with
    *dist_info* given, that one directory name exactly.
    """
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            parts = Path(name).parts
            if not parts or name.startswith(("/", "\\")) or ".." in parts:
                raise ReleaseCheckError(f"wheel contains unsafe member {name!r}")
            if dist_info is None:
                expected_top = parts[0] == package or parts[0].endswith(".dist-info")
            else:
                expected_top = parts[0] in (package, dist_info)
            if not expected_top:
                raise ReleaseCheckError(f"wheel contains unexpected top-level member {name!r}")
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ReleaseCheckError(f"expected one METADATA in {path}, found {len(names)}")
        return email.message_from_bytes(archive.read(names[0]))


def _metadata_from_sdist(
    path: Path, *, allowlist: frozenset[str] | set[str] = _SDIST_TOP_LEVEL_ALLOWLIST
) -> email.message.Message:
    with tarfile.open(path, mode="r:gz") as archive:
        roots: set[str] = set()
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if not parts or member.name.startswith(("/", "\\")) or ".." in parts:
                raise ReleaseCheckError(f"sdist contains unsafe member {member.name!r}")
            roots.add(parts[0])
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                raise ReleaseCheckError(f"sdist contains unsupported member {member.name!r}")
            if len(parts) > 1 and parts[1] not in allowlist:
                raise ReleaseCheckError(f"sdist contains unexpected member {member.name!r}")
        if len(roots) != 1:
            raise ReleaseCheckError(f"sdist must contain exactly one root directory, found {roots}")
        members = [member for member in archive.getmembers() if member.name.endswith("/PKG-INFO")]
        if len(members) != 1:
            raise ReleaseCheckError(f"expected one PKG-INFO in {path}, found {len(members)}")
        extracted = archive.extractfile(members[0])
        if extracted is None:
            raise ReleaseCheckError(f"cannot read PKG-INFO from {path}")
        return email.message_from_bytes(extracted.read())


def _normalized_requirement(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _requirement_name(value: str) -> str:
    match = re.match(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*", value, re.IGNORECASE)
    if match is None:
        raise ReleaseCheckError(f"cannot determine requirement name from {value!r}")
    return match.group(0).lower().replace("_", "-").replace(".", "-")


def security_metadata_contract(repo_root: Path) -> tuple[set[str], dict[str, str]]:
    """Derive security-sensitive artifact requirements from project metadata."""
    pyproject = repo_root / "packages" / "memtomem" / "pyproject.toml"
    project = _load_toml(pyproject).get("project", {})
    dependencies = project.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(
        isinstance(item, str) for item in dependencies
    ):
        raise ReleaseCheckError(f"project.dependencies in {pyproject} must be a list of strings")
    by_name = {_requirement_name(item): _normalized_requirement(item) for item in dependencies}
    missing_direct = _SECURITY_DIRECT_NAMES - by_name.keys()
    if missing_direct:
        raise ReleaseCheckError(
            f"{pyproject} misses security-sensitive direct dependencies: {sorted(missing_direct)}"
        )

    optional = project.get("optional-dependencies", {})
    if not isinstance(optional, dict):
        raise ReleaseCheckError(f"project.optional-dependencies in {pyproject} must be a table")
    urllib3_by_extra: dict[str, str] = {}
    for extra in {"onnx", "langfuse"}:
        values = optional.get(extra, [])
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ReleaseCheckError(f"optional dependency {extra!r} in {pyproject} must be a list")
        matches = [item for item in values if _requirement_name(item) == "urllib3"]
        if len(matches) != 1:
            raise ReleaseCheckError(
                f"optional dependency {extra!r} in {pyproject} must declare urllib3 exactly once"
            )
        urllib3_by_extra[extra] = _normalized_requirement(matches[0])
    if len(set(urllib3_by_extra.values())) != 1:
        raise ReleaseCheckError(f"urllib3 requirements for onnx and langfuse differ in {pyproject}")
    urllib3_by_extra["all"] = urllib3_by_extra["onnx"]
    return {
        _normalized_requirement(by_name[name]) for name in _SECURITY_DIRECT_NAMES
    }, urllib3_by_extra


def _validate_metadata(
    message: email.message.Message,
    expected: str,
    label: str,
    direct_contract: set[str],
    urllib3_contract: dict[str, str],
) -> None:
    if message.get("Name", "").lower() != "memtomem":
        raise ReleaseCheckError(f"{label} metadata has unexpected Name: {message.get('Name')!r}")
    if message.get("Version") != expected:
        raise ReleaseCheckError(
            f"{label} metadata version {message.get('Version')!r} does not match {expected}"
        )
    requirements = {
        _normalized_requirement(value) for value in message.get_all("Requires-Dist", [])
    }
    missing_direct = direct_contract - requirements
    if missing_direct:
        raise ReleaseCheckError(f"{label} metadata misses direct floors: {sorted(missing_direct)}")
    urllib3_extras: dict[str, str] = {}
    for requirement in requirements:
        requirement_value, separator, marker = requirement.partition(";")
        if _requirement_name(requirement_value) != "urllib3" or not separator:
            continue
        match = re.search(r"extra==[\'\"]([^\'\"]+)[\'\"]", marker)
        if match:
            urllib3_extras[match.group(1)] = requirement_value
    missing_extras = {
        extra
        for extra in _REQUIRED_URLLIB3_EXTRAS
        if urllib3_extras.get(extra) != urllib3_contract[extra]
    }
    if missing_extras:
        raise ReleaseCheckError(
            f"{label} metadata misses expected urllib3 extras: {sorted(missing_extras)}"
        )


def validate_artifacts(dist: Path, expected: str, repo_root: Path) -> tuple[Path, Path]:
    """Validate exactly one wheel and sdist plus their published metadata contract."""
    wheels = sorted(dist.glob("memtomem-*.whl"))
    sdists = sorted(dist.glob("memtomem-*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise ReleaseCheckError(
            f"expected one wheel and one sdist in {dist}; found {len(wheels)} and {len(sdists)}"
        )
    direct_contract, urllib3_contract = security_metadata_contract(repo_root)
    _validate_metadata(
        _metadata_from_wheel(wheels[0]), expected, "wheel", direct_contract, urllib3_contract
    )
    _validate_metadata(
        _metadata_from_sdist(sdists[0]), expected, "sdist", direct_contract, urllib3_contract
    )
    return wheels[0], sdists[0]


# ---------------------------------------------------------------------------
# langchain-memtomem (ADR-0042): its own tags, version line and artifacts.
# ---------------------------------------------------------------------------

_LANGCHAIN = "packages/langchain-memtomem"
_LANGCHAIN_NAME = "langchain-memtomem"
_LANGCHAIN_MODULE = "langchain_memtomem"
_LANGCHAIN_PROD_TAG_RE = re.compile(r"^langchain-v(?P<version>\d+\.\d+\.\d+)$")
# Same one-shot rule as ``_TEST_TAG_RE``: the attempt suffix is dropped, so a
# second ``aN`` for a version TestPyPI already has is refused below.
_LANGCHAIN_TEST_TAG_RE = re.compile(r"^test-langchain-v(?P<version>\d+\.\d+\.\d+)a\d+$")
_LANGCHAIN_SDIST_ALLOWLIST = frozenset(
    {
        ".gitignore",
        "CHANGELOG.md",
        "LICENSE",
        "PKG-INFO",
        "README.md",
        "docs",
        "pyproject.toml",
        "src",
    }
)
# Files whose absence would make the sdist a different product: the protocol
# document is the package's contract (ADR-0042), the rest is what PyPI shows.
_LANGCHAIN_SDIST_REQUIRED = (
    "CHANGELOG.md",
    "LICENSE",
    "PKG-INFO",
    "README.md",
    "docs/protocol.md",
    "pyproject.toml",
    f"src/{_LANGCHAIN_MODULE}/__init__.py",
)
_PYPI_INDEXES = {False: "https://pypi.org", True: "https://test.pypi.org"}


def langchain_version_from_tag(tag: str) -> tuple[str, bool]:
    """The version a ``langchain-v*`` or ``test-langchain-v*`` tag names, and if it is a test."""
    for pattern, is_test in ((_LANGCHAIN_PROD_TAG_RE, False), (_LANGCHAIN_TEST_TAG_RE, True)):
        match = pattern.fullmatch(tag)
        if match:
            return match.group("version"), is_test
    raise ReleaseCheckError(
        f"unsupported tag {tag!r}; expected langchain-vX.Y.Z or test-langchain-vX.Y.ZaN"
    )


def _requirement_clauses(value: str) -> tuple[str, frozenset[str]]:
    """``name`` and its specifier clauses, whitespace-free and order-independent.

    Hatchling writes ``memtomem>=0.7.3,<0.8`` as ``memtomem<0.8,>=0.7.3`` in
    METADATA, so a string comparison would refuse an identical requirement.
    Extras, markers and URLs are refused: the package declares none, and a
    comparison that ignored them would accept a changed one.
    """
    compact = re.sub(r"\s+", "", value)
    if any(char in compact for char in ";[@"):
        raise ReleaseCheckError(f"requirement {value!r} has extras, a marker or a URL")
    name = _requirement_name(compact)
    rest = compact[len(name) :]
    clauses = frozenset(rest.split(",")) if rest else frozenset()
    if not all(re.fullmatch(r"(?:>=|<=|==|!=|~=|<|>)[0-9][0-9A-Za-z.*+!-]*", c) for c in clauses):
        raise ReleaseCheckError(f"cannot parse requirement {value!r}")
    return name, clauses


def _langchain_project(repo_root: Path) -> dict[str, Any]:
    project = _load_toml(repo_root / _LANGCHAIN / "pyproject.toml").get("project")
    if not isinstance(project, dict) or project.get("name") != _LANGCHAIN_NAME:
        raise ReleaseCheckError(f"{_LANGCHAIN}/pyproject.toml does not declare {_LANGCHAIN_NAME}")
    return project


def _langchain_requirements(repo_root: Path) -> dict[str, frozenset[str]]:
    dependencies = _langchain_project(repo_root).get("dependencies")
    if not isinstance(dependencies, list) or not all(isinstance(d, str) for d in dependencies):
        raise ReleaseCheckError(f"{_LANGCHAIN}/pyproject.toml dependencies must be strings")
    parsed = [_requirement_clauses(item) for item in dependencies]
    by_name = dict(parsed)
    if len(by_name) != len(parsed):
        raise ReleaseCheckError(f"{_LANGCHAIN}/pyproject.toml names a dependency twice")
    return by_name


def langchain_core_bounds(repo_root: Path) -> tuple[str, str]:
    """The ``memtomem`` floor and upper bound, which must be written ``>=X.Y.Z,<A.B``."""
    clauses = _langchain_requirements(repo_root).get("memtomem")
    if clauses is None:
        raise ReleaseCheckError(f"{_LANGCHAIN}/pyproject.toml does not depend on memtomem")
    floors = [c[2:] for c in clauses if c.startswith(">=")]
    uppers = [c[1:] for c in clauses if c.startswith("<") and not c.startswith("<=")]
    if (
        len(clauses) != 2
        or len(floors) != 1
        or len(uppers) != 1
        or not re.fullmatch(r"\d+\.\d+\.\d+", floors[0])
        or not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", uppers[0])
    ):
        raise ReleaseCheckError(
            f"the memtomem requirement must be exactly '>=X.Y.Z,<A.B'; found {sorted(clauses)}"
        )
    return floors[0], uppers[0]


class LangchainContract(NamedTuple):
    version: str
    floor: str
    upper: str
    core: str


def validate_langchain_contract(tag: str, repo_root: Path) -> LangchainContract:
    """Refuse a tag whose version the package does not carry everywhere.

    ``core`` is the workspace memtomem the checkout's manifest and ``uv.lock``
    both carry. The SBOM names memtomem at that version, as the workspace
    member the lock graph was resolved against, so the two must agree.
    """
    version, _ = langchain_version_from_tag(tag)
    declared = _langchain_project(repo_root).get("version")
    if declared != version:
        raise ReleaseCheckError(f"tag {tag!r} does not match {_LANGCHAIN} version {declared!r}")
    init = (repo_root / _LANGCHAIN / "src" / _LANGCHAIN_MODULE / "__init__.py").read_text(
        encoding="utf-8"
    )
    runtime = re.findall(r'^__version__ = "([^"\n]*)"$', init, re.MULTILINE)
    if runtime != [version]:
        raise ReleaseCheckError(f"{_LANGCHAIN_MODULE}.__version__ is {runtime!r}, not {version!r}")
    lock_rows = [
        row
        for row in _load_toml(repo_root / "uv.lock").get("package", [])
        if isinstance(row, dict)
        and row.get("name") == _LANGCHAIN_NAME
        and row.get("source") == {"editable": _LANGCHAIN}
    ]
    if [row.get("version") for row in lock_rows] != [version]:
        raise ReleaseCheckError(
            f"uv.lock must hold one editable {_LANGCHAIN_NAME} at {version}; run `uv lock`"
        )
    changelog = (repo_root / _LANGCHAIN / "CHANGELOG.md").read_text(encoding="utf-8")
    heading = rf"^## \[{re.escape(version)}\] — \d{{4}}-\d{{2}}-\d{{2}}$"
    if len(re.findall(heading, changelog, re.MULTILINE)) != 1:
        raise ReleaseCheckError(
            f"{_LANGCHAIN}/CHANGELOG.md needs one '## [{version}] — YYYY-MM-DD' heading"
        )
    floor, upper = langchain_core_bounds(repo_root)
    core = project_version(repo_root)
    locked_core = lock_version(repo_root)
    if locked_core != core:
        raise ReleaseCheckError(
            f"uv.lock holds the workspace memtomem at {locked_core}, the manifest at {core}; "
            "run `uv lock`"
        )
    # CI installs this wheel beside the checkout's own core wheel, so a floor
    # above that version, or an upper bound at or below it, was never tested.
    if not _version_tuple(floor) <= _version_tuple(core) < _version_tuple(upper):
        raise ReleaseCheckError(
            f"memtomem>={floor},<{upper} does not admit the checkout's memtomem {core}"
        )
    return LangchainContract(version, floor, upper, core)


def langchain_release_notes(tag: str, repo_root: Path) -> str:
    """The GitHub Release body for a production tag: what the SBOM is, then the CHANGELOG entry."""
    if not _LANGCHAIN_PROD_TAG_RE.fullmatch(tag):
        raise ReleaseCheckError(f"release notes are for production tags only, got {tag!r}")
    contract = validate_langchain_contract(tag, repo_root)
    version = contract.version
    lines = (repo_root / _LANGCHAIN / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
    heading = re.compile(rf"^## \[{re.escape(version)}\] — \d{{4}}-\d{{2}}-\d{{2}}$")
    # The contract has already required exactly one such heading.
    start = next(index for index, line in enumerate(lines) if heading.fullmatch(line)) + 1
    end = next(
        (index for index in range(start, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    entry = "\n".join(lines[start:end]).strip()
    if not entry:
        raise ReleaseCheckError(f"{_LANGCHAIN}/CHANGELOG.md has an empty [{version}] entry")
    asset = f"{_LANGCHAIN_NAME}-{version}.cdx.json"
    return (
        f"`{_LANGCHAIN_NAME}` {version} on PyPI: "
        f"https://pypi.org/project/{_LANGCHAIN_NAME}/{version}/\n\n"
        f"`{asset}` is a CycloneDX 1.5 SBOM of the dependency graph `uv.lock` held at this "
        "tag, without dev dependencies. It is not what a resolver installs from the "
        f"package's version ranges, such as `memtomem>={contract.floor},<{contract.upper}`. "
        "`memtomem` "
        f"appears as the workspace member at this tag, version {contract.core}, with no "
        "PyPI purl.\n\n"
        f"{entry}\n"
    )


def _require_unpublished(name: str, version: str, *, test: bool, fetch_json: _FetchJSON) -> None:
    """Refuse a version the index already has: ``skip-existing`` would make it a silent no-op."""
    base = _PYPI_INDEXES[test]
    url = f"{base}/pypi/{name}/{urllib.parse.quote(version, safe='')}/json"
    status, _ = fetch_json(url, 10)
    if status == 200:
        raise ReleaseCheckError(
            f"{name}=={version} is already on {base}; publishing would upload nothing. "
            "Release a new version instead of re-tagging"
        )
    if status != 404:
        raise ReleaseCheckError(
            f"cannot confirm {name}=={version} is unpublished: HTTP {status} at {url}"
        )


def validate_langchain_pypi(
    tag: str, repo_root: Path, *, fetch_json: _FetchJSON | None = None
) -> str:
    """Require the memtomem floor on PyPI and the tag's version unused on its target index."""
    fetch_json = fetch_json or _request_json
    version, test = langchain_version_from_tag(tag)
    floor, _ = langchain_core_bounds(repo_root)
    try:
        _probe_pypi_release(floor, fetch_json=fetch_json)
    except ReleaseCheckError as exc:
        raise ReleaseCheckError(
            f"{_LANGCHAIN_NAME} cannot be published while its floor memtomem=={floor} is "
            f"unverified: {exc}. Publish memtomem {floor} first and confirm propagation"
        ) from exc
    _require_unpublished(_LANGCHAIN_NAME, version, test=test, fetch_json=fetch_json)
    return floor


def validate_langchain_artifacts(dist: Path, version: str, repo_root: Path) -> tuple[Path, Path]:
    """Exactly this version's wheel and sdist, nothing else in *dist*, metadata = pyproject."""
    stem = f"{_LANGCHAIN_MODULE}-{version}"
    wheel, sdist = dist / f"{stem}-py3-none-any.whl", dist / f"{stem}.tar.gz"
    # The publish action uploads the whole directory: a stray file is a stray
    # upload. ``uv build --out-dir`` writes a one-line ``.gitignore`` there.
    present = sorted(path.name for path in dist.iterdir() if path.name != ".gitignore")
    if present != sorted([wheel.name, sdist.name]):
        raise ReleaseCheckError(
            f"{dist} must hold exactly {wheel.name} and {sdist.name}; found {present}"
        )
    expected = _langchain_requirements(repo_root)
    requires_python = _langchain_project(repo_root).get("requires-python")
    wheel_meta = _metadata_from_wheel(
        wheel, package=_LANGCHAIN_MODULE, dist_info=f"{stem}.dist-info"
    )
    sdist_meta = _metadata_from_sdist(sdist, allowlist=_LANGCHAIN_SDIST_ALLOWLIST)
    for label, message in (("wheel", wheel_meta), ("sdist", sdist_meta)):
        if message.get("Name") != _LANGCHAIN_NAME or message.get("Version") != version:
            raise ReleaseCheckError(
                f"{label} metadata is {message.get('Name')!r} {message.get('Version')!r}, "
                f"not {_LANGCHAIN_NAME} {version}"
            )
        if message.get("Requires-Python") != requires_python:
            raise ReleaseCheckError(f"{label} Requires-Python differs from pyproject")
        found = [_requirement_clauses(value) for value in message.get_all("Requires-Dist", [])]
        if len(dict(found)) != len(found) or dict(found) != expected:
            raise ReleaseCheckError(f"{label} Requires-Dist {found!r} differs from pyproject")
    with tarfile.open(sdist, mode="r:gz") as archive:
        names = {member.name for member in archive.getmembers() if member.isfile()}
    missing = [rel for rel in _LANGCHAIN_SDIST_REQUIRED if f"{stem}/{rel}" not in names]
    if missing:
        raise ReleaseCheckError(f"{sdist.name} lacks {missing}")
    return wheel, sdist


def _request_runs(repository: str, sha: str, token: str) -> list[dict[str, Any]]:
    encoded_sha = urllib.parse.quote(sha, safe="")
    url = (
        f"https://api.github.com/repos/{repository}/actions/workflows/ci.yml/runs"
        f"?event=push&head_sha={encoded_sha}&per_page=20"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "memtomem-release-preflight",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ReleaseCheckError("GitHub workflow-runs response is not a JSON object")
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        raise ReleaseCheckError("GitHub workflow-runs response has no workflow_runs list")
    return [row for row in runs if isinstance(row, dict)]


def wait_for_exact_main_ci(
    *,
    repository: str,
    sha: str,
    token: str,
    timeout_seconds: float,
    interval_seconds: float,
    fetch_runs: Callable[[str, str, str], list[dict[str, Any]]] = _request_runs,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait for the exact main-push CI run, failing closed on errors or failures."""
    deadline = monotonic() + timeout_seconds
    consecutive_errors = 0
    while monotonic() < deadline:
        try:
            rows = fetch_runs(repository, sha, token)
            consecutive_errors = 0
        except (
            *_HTTP_TRANSPORT_ERRORS,
            json.JSONDecodeError,
            UnicodeError,
            ReleaseCheckError,
        ) as exc:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                raise ReleaseCheckError(
                    f"GitHub Actions API failed {consecutive_errors} consecutive times: {exc}"
                ) from exc
            sleep(interval_seconds)
            continue

        exact = [
            row
            for row in rows
            if row.get("head_sha") == sha
            and row.get("head_branch") == "main"
            and row.get("event") == "push"
        ]
        successes = [
            row
            for row in exact
            if row.get("status") == "completed" and row.get("conclusion") == "success"
        ]
        if successes:
            return successes[0]
        failures = [
            row
            for row in exact
            if row.get("status") == "completed" and row.get("conclusion") in _TERMINAL_FAILURES
        ]
        if failures:
            run = failures[0]
            raise ReleaseCheckError(
                f"exact main CI run {run.get('id')} completed as {run.get('conclusion')}"
            )
        sleep(interval_seconds)
    raise ReleaseCheckError(
        f"timed out after {timeout_seconds:g}s waiting for successful main CI at {sha}"
    )


def _write_github_output(path: str | None, key: str, value: str) -> None:
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(f"{key}={value}\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    # ``allow_abbrev=False`` because ``--require-registry-manifest`` is a
    # safety gate whose presence is audited by reading the workflow, and
    # argparse accepts any unambiguous prefix — ``--require`` alone enables
    # it. An audit that scans for the full spelling would miss every
    # abbreviation, so the parser is narrowed until the spelling is the only
    # one that works, rather than the audit being taught to enumerate them.
    contract = subparsers.add_parser("contract", allow_abbrev=False)
    contract.add_argument("--tag", required=True)
    contract.add_argument("--repo-root", type=Path, default=Path.cwd())
    contract.add_argument("--github-output")
    contract.add_argument(
        "--require-registry-manifest",
        action="store_true",
        help=(
            "Also require server.json to match the tag. Off by default so SBOM "
            "backfills can validate historical tags that predate the manifest."
        ),
    )
    contract.add_argument(
        "--require-hermes-version-bump",
        action="store_true",
        help=(
            "Also refuse a Hermes or OpenClaw plugin package that changed since the previous "
            "release tag without a version bump. Needs full tag history."
        ),
    )
    contract.add_argument(
        "--require-changelog-baseline",
        action="store_true",
        help=(
            "Also require the highest CHANGELOG release heading below the tag to be "
            "the previous release tag. Needs full tag history."
        ),
    )

    artifacts = subparsers.add_parser("artifacts", allow_abbrev=False)
    artifacts.add_argument("--dist", type=Path, required=True)
    artifacts.add_argument("--version", required=True)
    artifacts.add_argument("--repo-root", type=Path, default=Path.cwd())

    registry = subparsers.add_parser("registry", allow_abbrev=False)
    registry.add_argument("--tag", required=True)
    registry.add_argument("--repo-root", type=Path, default=Path.cwd())
    registry.add_argument("--timeout-seconds", type=float, default=300)
    registry.add_argument("--interval-seconds", type=float, default=10)

    opencode = subparsers.add_parser("opencode-pypi", allow_abbrev=False)
    opencode.add_argument("--repo-root", type=Path, default=Path.cwd())

    claude_plugin = subparsers.add_parser("claude-plugin", allow_abbrev=False)
    claude_plugin.add_argument("--tag", required=True)
    claude_plugin.add_argument("--repo-root", type=Path, default=Path.cwd())

    langchain_contract = subparsers.add_parser("langchain-contract", allow_abbrev=False)
    langchain_contract.add_argument("--tag", required=True)
    langchain_contract.add_argument("--repo-root", type=Path, default=Path.cwd())
    langchain_contract.add_argument("--github-output")

    langchain_notes = subparsers.add_parser("langchain-notes", allow_abbrev=False)
    langchain_notes.add_argument("--tag", required=True)
    langchain_notes.add_argument("--repo-root", type=Path, default=Path.cwd())
    langchain_notes.add_argument("--out", type=Path, required=True)

    langchain_pypi = subparsers.add_parser("langchain-pypi", allow_abbrev=False)
    langchain_pypi.add_argument("--tag", required=True)
    langchain_pypi.add_argument("--repo-root", type=Path, default=Path.cwd())

    langchain_artifacts = subparsers.add_parser("langchain-artifacts", allow_abbrev=False)
    langchain_artifacts.add_argument("--dist", type=Path, required=True)
    langchain_artifacts.add_argument("--version", required=True)
    langchain_artifacts.add_argument("--repo-root", type=Path, default=Path.cwd())

    wait_ci = subparsers.add_parser("wait-ci", allow_abbrev=False)
    wait_ci.add_argument("--repository", required=True)
    wait_ci.add_argument("--sha", required=True)
    wait_ci.add_argument("--timeout-seconds", type=float, default=2400)
    wait_ci.add_argument("--interval-seconds", type=float, default=15)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "contract":
            version = validate_contract(
                args.tag,
                args.repo_root.resolve(),
                require_registry_manifest=args.require_registry_manifest,
            )
            if args.require_hermes_version_bump:
                validate_hermes_version_bump(args.tag, args.repo_root.resolve())
            if args.require_changelog_baseline:
                validate_changelog_baseline(args.tag, args.repo_root.resolve())
            _write_github_output(args.github_output, "version", version)
            print(version)
        elif args.command == "artifacts":
            wheel, sdist = validate_artifacts(
                args.dist.resolve(), args.version, args.repo_root.resolve()
            )
            print(f"validated {wheel.name} and {sdist.name}")
        elif args.command == "registry":
            version = validate_registry_publish(
                args.tag,
                args.repo_root.resolve(),
                timeout_seconds=args.timeout_seconds,
                interval_seconds=args.interval_seconds,
            )
            print(f"registry publication prerequisites verified for {version}")
        elif args.command == "opencode-pypi":
            version = validate_opencode_pypi(args.repo_root.resolve())
            print(f"OpenCode core pin memtomem=={version} is available on PyPI")
        elif args.command == "langchain-contract":
            contract = validate_langchain_contract(args.tag, args.repo_root.resolve())
            _write_github_output(args.github_output, "version", contract.version)
            _write_github_output(args.github_output, "floor", contract.floor)
            _write_github_output(args.github_output, "core", contract.core)
            print(contract.version)
        elif args.command == "langchain-notes":
            notes = langchain_release_notes(args.tag, args.repo_root.resolve())
            args.out.write_text(notes, encoding="utf-8")
            print(f"wrote release notes for {args.tag} to {args.out}")
        elif args.command == "langchain-pypi":
            floor = validate_langchain_pypi(args.tag, args.repo_root.resolve())
            print(f"memtomem=={floor} is on PyPI and the tag's version is unpublished")
        elif args.command == "langchain-artifacts":
            wheel, sdist = validate_langchain_artifacts(
                args.dist.resolve(), args.version, args.repo_root.resolve()
            )
            print(f"validated {wheel.name} and {sdist.name}")
        elif args.command == "claude-plugin":
            version = validate_claude_plugin(args.tag, args.repo_root.resolve())
            print(f"Claude plugin {version} matches its tag and its core pin is on PyPI")
        else:
            token = os.environ.get("GITHUB_TOKEN", "")
            if not token:
                raise ReleaseCheckError("GITHUB_TOKEN is required for wait-ci")
            run = wait_for_exact_main_ci(
                repository=args.repository,
                sha=args.sha,
                token=token,
                timeout_seconds=args.timeout_seconds,
                interval_seconds=args.interval_seconds,
            )
            print(f"exact main CI succeeded: {run.get('html_url') or run.get('id')}")
    except (*_HTTP_TRANSPORT_ERRORS, UnicodeError, ReleaseCheckError) as exc:
        print(f"release preflight failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
