"""``install.sh`` and ``install.ps1``: what they pin, and how the shell one behaves.

The shell script runs here against stand-ins for uv, mm and curl, so these tests
download nothing. A real installation needs the network and is checked by hand in
containers.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SH = _ROOT / "install.sh"
_PS1 = _ROOT / "install.ps1"

posix_only = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("sh") is None, reason="needs a POSIX shell"
)


def _package_version() -> str:
    pyproject = _ROOT / "packages/memtomem/pyproject.toml"
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]


def test_both_scripts_pin_this_release() -> None:
    """A version bump has to move the installers too."""
    version = re.escape(_package_version())
    assert re.search(rf"MEMTOMEM_VERSION:-{version}\}}", _SH.read_text(encoding="utf-8"))
    assert re.search(
        rf"\$env:MEMTOMEM_VERSION \}} else \{{ '{version}' \}}", _PS1.read_text(encoding="utf-8")
    )


def test_both_scripts_pin_one_uv_and_its_checksums() -> None:
    shell, powershell = _SH.read_text(encoding="utf-8"), _PS1.read_text(encoding="utf-8")
    pinned = re.search(r'uv_version="([\d.]+)"', shell)
    assert pinned and f"$uvVersion = '{pinned.group(1)}'" in powershell
    checksums = dict(re.findall(r"^\s+([\w-]+)\) uv_sha256=([0-9a-f]{64}) ;;$", shell, re.M))
    assert set(checksums) == {
        f"{arch}-{system}"
        for arch in ("aarch64", "x86_64")
        for system in ("apple-darwin", "unknown-linux-gnu")
    }
    windows = re.findall(r"\$uvSha256 = '([0-9a-f]{64})'", powershell)
    assert len({*checksums.values(), *windows}) == 5


@pytest.mark.parametrize("readme", ["README.md", "README.ko.md", "packages/memtomem/README.md"])
def test_readmes_give_the_command_for_each_system(readme: str) -> None:
    text = (_ROOT / readme).read_text(encoding="utf-8")
    base = "https://raw.githubusercontent.com/memtomem/memtomem/main"
    assert f"curl -fsSL {base}/install.sh | sh\n" in text
    assert f'"irm {base}/install.ps1 | iex"\n' in text


def test_the_windows_script_takes_its_arguments_only_from_the_command_line() -> None:
    """An inherited variable could carry ``--undo``, and could not carry a path with a space."""
    script = _PS1.read_text(encoding="utf-8")

    assert "SETUP_ARGS" not in script
    assert script.endswith("\nif ($true) { Install-Memtomem @args }\n")


# ── The shell script, with stand-ins ──────────────────────────────────


class _Machine:
    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.bin = root / "bin"
        self.tools = root / "tools"
        self.log = root / "log"
        for directory in (self.home, self.bin, self.tools):
            directory.mkdir()
        self.log.touch()

    def command(self, directory: Path, name: str, body: str) -> None:
        path = directory / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n{body}\n', encoding="utf-8")
        path.chmod(0o755)

    def with_uv(self, *, setup_exit: int = 0) -> None:
        self.command(
            self.bin,
            "uv",
            f'case "$*" in "tool dir --bin") echo "{self.tools}" ;; "tool dir") echo x ;; esac',
        )
        self.command(self.tools, "mm", f'[ "$2" = --help ] && exit 0; exit {setup_exit}')

    def run(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        path = os.pathsep.join([str(self.bin), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
        return subprocess.run(
            ["sh", "-s", "--", *args],
            input=script,
            env={
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "PATH": path,
                "TMPDIR": str(self.home),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()


@pytest.fixture
def machine(tmp_path: Path) -> _Machine:
    if any(Path("/lib").glob("ld-musl-*")):
        pytest.skip("the script refuses musl systems")
    return _Machine(tmp_path)


@posix_only
def test_an_installed_uv_is_used_and_arguments_reach_setup(machine: _Machine) -> None:
    machine.with_uv()

    result = machine.run(_SH.read_text(encoding="utf-8"), "--preset", "minimal")

    assert result.returncode == 0, result.stderr
    calls = machine.calls()
    assert f"uv tool install --python 3.12 memtomem[all]=={_package_version()}" in calls
    assert calls[-1] == "mm setup --preset minimal"


@posix_only
def test_a_local_wheel_replaces_an_earlier_build(machine: _Machine) -> None:
    machine.with_uv()
    folder = machine.home / "my wheels"
    folder.mkdir()
    wheel = folder / "memtomem-1-py3-none-any.whl"
    wheel.touch()

    result = machine.run(_SH.read_text(encoding="utf-8"), MEMTOMEM_WHEEL=str(wheel))

    assert result.returncode == 0, result.stderr
    install = next(call for call in machine.calls() if call.startswith("uv tool install"))
    assert "--reinstall-package=memtomem memtomem[all] @ file:///" in install
    assert "my%20wheels/memtomem-1-py3-none-any.whl" in install


@posix_only
def test_the_exit_code_is_the_one_setup_gave(machine: _Machine) -> None:
    machine.with_uv(setup_exit=3)

    assert machine.run(_SH.read_text(encoding="utf-8")).returncode == 3


@posix_only
def test_a_download_with_another_checksum_is_not_used(machine: _Machine) -> None:
    machine.command(
        machine.bin,
        "curl",
        f'echo "proxy=$https_proxy" >> "{machine.log}"\n'
        'while [ "$1" != -o ]; do shift; done; echo tampered > "$2"',
    )

    result = machine.run(_SH.read_text(encoding="utf-8"), HTTPS_PROXY="http://proxy.test:1")

    assert result.returncode == 1
    assert "does not match its checksum" in result.stderr
    assert "proxy=http://proxy.test:1" in machine.calls()
    assert list(machine.home.iterdir()) == []  # neither uv nor the temporary directory


@posix_only
def test_a_truncated_script_runs_nothing(machine: _Machine) -> None:
    machine.with_uv()
    script = _SH.read_text(encoding="utf-8")
    call = script.rindex('{ main "$@"')

    for end in [*range(0, call, 400), *range(call, len(script.rstrip()))]:
        machine.run(script[:end])

    assert machine.calls() == []
