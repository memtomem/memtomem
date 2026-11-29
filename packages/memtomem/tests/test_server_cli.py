"""CLI-facing behavior for ``memtomem-server``."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest


# Network configuration is passed to ``mcp.run()`` as keyword arguments
# rather than written onto ``mcp.settings`` — the 2.0 SDK dropped
# host/port/paths/transport-security from the settings object and takes them
# per-run. The one process-wide value ``main()`` writes is the transport it
# records for ``mem_project_bind``; the fixture below restores it.


@pytest.fixture(autouse=True)
def _restore_server_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from memtomem.server import context as server_context

    monkeypatch.setattr(server_context, "_server_transport", None)


def _run_kwargs(
    calls: list[tuple[tuple[object, ...], dict[str, object]]],
) -> dict[str, object]:
    """The single ``mcp.run()`` call's kwargs."""
    assert len(calls) == 1, f"expected exactly one mcp.run() call, got {calls}"
    args, kwargs = calls[0]
    assert args == (), f"mcp.run() takes the transport by keyword, got positional {args}"
    return kwargs


def _isolate_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> list[tuple[Callable, tuple[object, ...], dict[str, object]]]:
    import memtomem._runtime_paths as runtime_paths

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    callbacks: list[tuple[Callable, tuple[object, ...], dict[str, object]]] = []

    monkeypatch.setattr(runtime_paths, "ensure_runtime_dir", lambda: runtime_dir)
    monkeypatch.setattr(
        "atexit.register",
        lambda fn, *args, **kwargs: callbacks.append((fn, args, kwargs)) or fn,
    )
    return callbacks


def _run_callbacks(callbacks: list[tuple[Callable, tuple[object, ...], dict[str, object]]]) -> None:
    for fn, args, kwargs in reversed(callbacks):
        fn(*args, **kwargs)


def _contract_extra_tools() -> str:
    import tomllib

    root = Path(__file__).resolve().parents[3]
    contract = root / "packages/memtomem-plugin-assets/contract.toml"
    core = tomllib.loads(contract.read_text(encoding="utf-8"))["core"]
    assert core["extra_tools"], "contract lists no extra tools; the expectation would be vacuous"
    return ",".join(core["extra_tools"])


def test_stdio_direct_terminal_prints_help_and_exits(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from memtomem import server as server_mod

    monkeypatch.setattr(server_mod, "_is_direct_stdio_terminal", lambda: True)
    monkeypatch.setattr(
        server_mod.mcp,
        "run",
        lambda *args, **kwargs: pytest.fail("stdio TTY launch must not run the server"),
    )

    with pytest.raises(SystemExit) as exc:
        server_mod.main(["--transport", "stdio"])

    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "memtomem-server is an MCP stdio server." in out
    assert "No MCP client is connected; exiting." in out
    assert "--url http://127.0.0.1:8000/mcp" in out
    # The registration it suggests carries the variable the `harvest` workflow
    # needs (#2972). The value comes from contract.toml, not LAUNCH_ENV (the
    # constant the code reads), so a renderer or code drift fails here.
    extra_tools = _contract_extra_tools()
    lines = out.splitlines()
    assert f'  env: {{"MEMTOMEM_EXTRA_TOOLS": "{extra_tools}"}}' in lines
    # Both launch forms ask uv for Python 3.12: without it the launch can stop before the
    # server starts when uv picks an older Python (#3493).
    pin = f"memtomem[all]=={server_mod._memtomem_version}"
    args_lines = [line for line in lines if line.startswith("  args: ")]
    assert args_lines == [
        f'  args: ["--python", "3.12", "--isolated", "--from", "{pin}", "memtomem-server"]'
    ]
    examples = [line for line in lines if "claude mcp add" in line]
    assert examples == [
        f"  claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS={extra_tools} "
        f"-- uvx --python 3.12 --isolated --from '{pin}' memtomem-server"
    ]
    assert "-- memtomem-server\n" not in out
    # Direct server launches should point users to MCP setup/network transports.
    assert "mm status" not in out


def test_stdio_pipe_runs_without_terminal_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from memtomem import server as server_mod

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_is_direct_stdio_terminal", lambda: False)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    from memtomem.server import context as server_context

    try:
        server_mod.main(["--transport", "stdio"])
    finally:
        _run_callbacks(callbacks)

    assert calls == [((), {})]
    assert "MCP stdio server" not in capsys.readouterr().out
    # mem_project_bind is refused on anything but a recorded stdio transport.
    assert server_context._get_server_transport() == "stdio"


def test_http_transport_alias_runs_streamable_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memtomem import server as server_mod
    from memtomem.server import context as server_context

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    try:
        server_mod.main(
            [
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "8765",
                "--url",
                "https://mcp.example.test/custom-mcp",
            ]
        )
    finally:
        _run_callbacks(callbacks)

    kwargs = _run_kwargs(calls)
    assert kwargs["transport"] == "streamable-http"
    # The normalized name, so mem_project_bind refuses the shared-context transport.
    assert server_context._get_server_transport() == "streamable-http"
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8765
    assert kwargs["streamable_http_path"] == "/custom-mcp"
    security = kwargs["transport_security"]
    assert "mcp.example.test" in security.allowed_hosts
    assert "https://mcp.example.test" in security.allowed_origins


def test_sse_transport_folds_mount_path_into_both_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memtomem import server as server_mod

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    try:
        server_mod.main(
            [
                "--transport",
                "sse",
                "--host",
                "0.0.0.0",
                "--port",
                "8766",
                "--url",
                "https://mcp.example.test/memtomem/events",
            ]
        )
    finally:
        _run_callbacks(callbacks)

    # 1.x mounted the SSE app under ``mount_path`` and served ``sse_path``
    # beneath it. 2.0 has no ``mount_path``, so the prefix is folded into
    # both routes: the same GET path, and the same advertised message
    # endpoint, as before.
    kwargs = _run_kwargs(calls)
    assert kwargs["transport"] == "sse"
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 8766
    assert kwargs["sse_path"] == "/memtomem/events"
    assert kwargs["message_path"] == "/memtomem/messages/"


def test_network_url_trailing_slash_is_normalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memtomem import server as server_mod

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    try:
        server_mod.main(
            [
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "8767",
                "--url",
                "https://mcp.example.test/mcp/",
            ]
        )
    finally:
        _run_callbacks(callbacks)

    kwargs = _run_kwargs(calls)
    assert kwargs["transport"] == "streamable-http"
    assert kwargs["streamable_http_path"] == "/mcp"


def test_disable_dns_rebinding_protection_skips_allowed_hosts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memtomem import server as server_mod

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    try:
        server_mod.main(
            [
                "--transport",
                "http",
                "--url",
                "https://mcp.example.test/mcp",
                "--disable-dns-rebinding-protection",
            ]
        )
    finally:
        _run_callbacks(callbacks)

    kwargs = _run_kwargs(calls)
    assert kwargs["transport"] == "streamable-http"
    security = kwargs["transport_security"]
    assert security.enable_dns_rebinding_protection is False
    assert security.allowed_hosts == []
    assert security.allowed_origins == []


def test_sse_transport_uses_default_endpoint_when_url_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memtomem import server as server_mod

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    try:
        server_mod.main(["--transport", "sse", "--host", "127.0.0.1", "--port", "8768"])
    finally:
        _run_callbacks(callbacks)

    kwargs = _run_kwargs(calls)
    assert kwargs["transport"] == "sse"
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8768
    # No mount prefix in the default URL: the SDK defaults, verbatim.
    assert kwargs["sse_path"] == "/sse"
    assert kwargs["message_path"] == "/messages/"
    security = kwargs["transport_security"]
    assert "127.0.0.1" in security.allowed_hosts
    assert "http://127.0.0.1:8768" in security.allowed_origins


def test_http_transport_uses_default_endpoint_when_url_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memtomem import server as server_mod

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    try:
        server_mod.main(["--transport", "http", "--host", "127.0.0.1", "--port", "8769"])
    finally:
        _run_callbacks(callbacks)

    kwargs = _run_kwargs(calls)
    assert kwargs["transport"] == "streamable-http"
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8769
    assert kwargs["streamable_http_path"] == "/mcp"
    security = kwargs["transport_security"]
    assert "127.0.0.1" in security.allowed_hosts
    assert "http://127.0.0.1:8769" in security.allowed_origins


def test_default_network_url_uses_loopback_for_wildcard_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memtomem import server as server_mod

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    try:
        server_mod.main(["--transport", "http", "--host", "0.0.0.0", "--port", "8770"])
    finally:
        _run_callbacks(callbacks)

    kwargs = _run_kwargs(calls)
    assert kwargs["transport"] == "streamable-http"
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 8770
    assert kwargs["streamable_http_path"] == "/mcp"
    security = kwargs["transport_security"]
    assert "0.0.0.0" not in security.allowed_hosts
    assert "0.0.0.0:*" not in security.allowed_hosts
    assert "http://127.0.0.1:8770" in security.allowed_origins
    assert "http://0.0.0.0:8770" not in security.allowed_origins


def test_network_url_requires_endpoint_path() -> None:
    from memtomem import server as server_mod

    with pytest.raises(SystemExit) as exc:
        server_mod.main(["--transport", "http", "--url", "https://mcp.example.test/"])

    assert "must include an endpoint path" in str(exc.value)


@pytest.mark.parametrize("url", ["file:///tmp/mcp", "127.0.0.1:8000/mcp"])
def test_network_url_requires_full_http_url(url: str) -> None:
    from memtomem import server as server_mod

    with pytest.raises(SystemExit) as exc:
        server_mod.main(["--transport", "http", "--url", url])

    assert "must be a full http(s) URL" in str(exc.value)


def test_network_banner_prints_internal_and_public_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from memtomem import server as server_mod

    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: None)

    try:
        server_mod.main(
            [
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "8771",
                "--url",
                "https://mcp.example.test/mcp",
            ]
        )
    finally:
        _run_callbacks(callbacks)

    out = capsys.readouterr().out
    assert "Transport: http (streamable-http)" in out
    assert "Internal URL: http://127.0.0.1:8771/mcp" in out
    assert "Public URL:   https://mcp.example.test/mcp" in out
    # The no-first-party-auth posture must fire at bind time for every network
    # transport, mirroring the ``--help`` epilog (ADR-0029). This is
    # unconditional — not gated on the wildcard-host hint — so a loopback bind
    # with a public ``--url`` still surfaces it.
    assert "no first-party authentication" in out
    # Symmetric with the stdio TTY guard test — the hint should not pollute
    # network-server output.
    assert "memtomem-server is an MCP stdio server." not in out


def test_network_banner_emits_wildcard_host_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from memtomem import server as server_mod

    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: None)

    try:
        server_mod.main(["--transport", "http", "--host", "0.0.0.0", "--port", "8772"])
    finally:
        _run_callbacks(callbacks)

    out = capsys.readouterr().out
    assert "Note: bound on 0.0.0.0 but only loopback Host/Origin headers are" in out
    # Hint must recommend --url only. A bare ``--allowed-host <hostname>``
    # would not match the typical ``Host: <hostname>:<port>`` header — the
    # MCP SDK does exact-match unless the allow-list entry ends in ``:*``
    # (see ``mcp/server/transport_security.py``). Pinning both arms here
    # catches a regression that re-introduces the misleading flag pair.
    assert "Pass --url http://<reachable-host>:<port>/..." in out
    assert "--allowed-host" not in out


def test_network_banner_suppressed_when_url_overrides_wildcard_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mutation-validates the hint gate: --url present means user knows.

    Without the ``args.url is None`` guard in ``_print_network_server_info``,
    the hint would fire whenever ``args.host == "0.0.0.0"`` regardless of
    whether a public ``--url`` was supplied — which would be wrong because
    the URL hostname is in the allow-list. Asserting absence here pins that
    branch.
    """
    from memtomem import server as server_mod

    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: None)

    try:
        server_mod.main(
            [
                "--transport",
                "http",
                "--host",
                "0.0.0.0",
                "--port",
                "8773",
                "--url",
                "https://mcp.example.test/mcp",
            ]
        )
    finally:
        _run_callbacks(callbacks)

    out = capsys.readouterr().out
    assert "bound on 0.0.0.0" not in out


@pytest.mark.parametrize(
    "extra_args",
    [
        pytest.param(["--disable-dns-rebinding-protection"], id="disable-rebind"),
        pytest.param(["--allowed-host", "lan.example.test:*"], id="allowed-host"),
        pytest.param(["--allowed-origin", "http://lan.example.test:9000"], id="allowed-origin"),
    ],
)
def test_network_banner_suppresses_hint_for_advanced_configurations(
    extra_args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The hint must not fire when the user has signalled an advanced setup.

    ``--disable-dns-rebinding-protection`` skips Host/Origin validation
    entirely, and explicit ``--allowed-host`` / ``--allowed-origin``
    values mean the user has already authorized additional headers — so
    "only loopback Host/Origin headers are accepted" would be false. Each
    parametrised case mutation-validates one arm of the gate.
    """
    from memtomem import server as server_mod

    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: None)

    try:
        server_mod.main(["--transport", "http", "--host", "0.0.0.0", "--port", "8774", *extra_args])
    finally:
        _run_callbacks(callbacks)

    out = capsys.readouterr().out
    assert "bound on 0.0.0.0" not in out
    # The rest of the banner should still print — the suppression only
    # drops the hint block, not the whole network-server info.
    assert "Public URL:" in out


def test_disable_dns_rebinding_protection_pins_empty_allow_lists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The disable-rebind branch must pass allow-lists explicitly, not rely on defaults.

    Mutation-validates the pin: this captures the kwargs passed to
    ``TransportSecuritySettings`` rather than the resulting attributes, so
    a regression that drops the explicit ``allowed_hosts=[]`` /
    ``allowed_origins=[]`` would surface here even if the SDK's current
    default happens to be ``[]``.
    """
    import mcp.server.transport_security as ts_mod

    from memtomem import server as server_mod

    callbacks = _isolate_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(server_mod, "_install_sigterm_handler", lambda *_paths: None)
    monkeypatch.setattr(server_mod.mcp, "run", lambda *args, **kwargs: None)

    captured_kwargs: list[dict[str, object]] = []
    real_cls = ts_mod.TransportSecuritySettings

    def _capture(**kwargs: object) -> object:
        captured_kwargs.append(kwargs)
        return real_cls(**kwargs)

    monkeypatch.setattr(ts_mod, "TransportSecuritySettings", _capture)

    try:
        server_mod.main(
            [
                "--transport",
                "http",
                "--url",
                "https://mcp.example.test/mcp",
                "--disable-dns-rebinding-protection",
            ]
        )
    finally:
        _run_callbacks(callbacks)

    assert len(captured_kwargs) == 1
    kwargs = captured_kwargs[0]
    assert kwargs["enable_dns_rebinding_protection"] is False
    assert kwargs["allowed_hosts"] == []
    assert kwargs["allowed_origins"] == []


class TestHostPatternsAndSsePathHelpers:
    """Direct coverage for the helpers that shape SSE/HTTP Host allow-lists (#2993)."""

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("0.0.0.0", []),
            ("::", []),
            (None, []),
            ("::1", ["[::1]", "[::1]:*"]),
            ("[::1]", ["[::1]", "[::1]:*"]),
            ("example.com", ["example.com", "example.com:*"]),
        ],
    )
    def test_host_patterns(self, host: str | None, expected: list[str]) -> None:
        from memtomem import server as server_mod

        assert server_mod._host_patterns(host) == expected

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/mcp/sse", ("/mcp", "/sse")),
            ("/a/b/sse/", ("/a/b", "/sse")),
            ("/sse", (None, "/sse")),
        ],
    )
    def test_split_sse_url_path(self, path: str, expected: tuple[str | None, str]) -> None:
        from memtomem import server as server_mod

        assert server_mod._split_sse_url_path(path) == expected
