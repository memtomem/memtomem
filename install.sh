#!/bin/sh
# Install memtomem on macOS or Linux and set it up.
#
#   curl -fsSL https://raw.githubusercontent.com/memtomem/memtomem/main/install.sh | sh
#
# It installs uv if it is missing (a pinned release, checked against the SHA-256
# below), installs memtomem with uv, and runs `mm setup`. It asks nothing, needs no
# root, writes only under your home directory, and can be run again at any time.
# Arguments go to `mm setup`: `... | sh -s -- --preset minimal`.
#
# Environment:
#   MEMTOMEM_VERSION   install this release instead of the pinned one
#   MEMTOMEM_WHEEL     install this local wheel file instead of a release
#   MEMTOMEM_EXTRAS    extras to install (default: all)
#   HTTPS_PROXY        used for every download, like https_proxy
#
# The whole script is functions called on the last line, inside braces: a download
# that stops anywhere before the closing one is a syntax error and runs nothing.

main() {
    set -eu

    version="${MEMTOMEM_VERSION:-0.8.0}"
    extras="${MEMTOMEM_EXTRAS:-all}"
    wheel="${MEMTOMEM_WHEEL:-}"
    uv_version="0.12.17"

    # curl and wget read the lower-case names; wget reads nothing else.
    https_proxy="${https_proxy:-${HTTPS_PROXY:-${all_proxy:-${ALL_PROXY:-}}}}"
    no_proxy="${no_proxy:-${NO_PROXY:-}}"
    if [ -n "$https_proxy" ]; then export https_proxy; else unset https_proxy; fi
    if [ -n "$no_proxy" ]; then export no_proxy; else unset no_proxy; fi

    [ -n "${HOME:-}" ] || fail "HOME is not set, so there is nowhere to install to."
    if [ -n "$wheel" ]; then
        [ -f "$wheel" ] || fail "MEMTOMEM_WHEEL names no file: $wheel"
        wheel="$(cd "$(dirname "$wheel")" && pwd)/$(basename "$wheel")"
    fi
    pick_target

    if uv="$(find_uv)"; then
        say "uv: found $uv"
    else
        install_uv
    fi

    if [ -n "$wheel" ]; then
        requirement="memtomem[$extras] @ file://$(printf '%s' "$wheel" | sed 's/%/%25/g; s/ /%20/g')"
        say "memtomem: installing $(basename "$wheel")"
        # Same version number, possibly another build: do not reuse the old one.
        set_reinstall="--reinstall-package=memtomem"
    else
        requirement="memtomem[$extras]==$version"
        say "memtomem: installing $version"
        set_reinstall=""
    fi
    # ${set_reinstall:+...}: no argument at all when it is empty.
    "$uv" tool install --python 3.12 ${set_reinstall:+"$set_reinstall"} "$requirement" </dev/null ||
        fail "uv could not install memtomem (see its message above).
  Behind a proxy, set HTTPS_PROXY. If 'mm' was installed another way, remove that copy first.
  Then run this command again; what is already downloaded is reused."

    bin_dir="$("$uv" tool dir --bin)"
    mm="$bin_dir/mm"
    [ -x "$mm" ] || fail "memtomem was installed, but $mm is missing. Run: $uv tool list"

    on_path=yes
    case ":$PATH:" in
        *":$bin_dir:"*) ;;
        *)
            on_path=no
            # Adds the directory to the shell's startup file; not fatal, `mm` is
            # run by its full path below.
            "$uv" tool update-shell >/dev/null 2>&1 </dev/null || true
            PATH="$bin_dir:$PATH"
            export PATH
            ;;
    esac

    if "$mm" setup --help >/dev/null 2>&1 </dev/null; then
        say ""
        status=0
        "$mm" setup "$@" </dev/null || status=$?
        if [ "$on_path" = no ]; then
            say "Open a new terminal to use 'mm' and to start your agents."
        fi
        return "$status"
    fi
    fail "This memtomem release has no 'mm setup'. Run '$mm init' to finish."
}

say() { printf '%s\n' "$*"; }

fail() {
    printf 'memtomem install: %s\n' "$*" >&2
    exit 1
}

# The uv build for this machine, and the SHA-256 its release published.
pick_target() {
    os="$(uname -s)"
    arch="$(uname -m)"
    case "$arch" in
        arm64 | aarch64) arch=aarch64 ;;
        x86_64 | amd64)
            arch=x86_64
            # A shell translated by Rosetta reports the Intel architecture.
            if [ "$os" = Darwin ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ]; then
                arch=aarch64
            fi
            ;;
        *) fail "unsupported processor: $arch (memtomem runs on x86_64 and arm64)." ;;
    esac
    case "$os" in
        Darwin) target="$arch-apple-darwin" ;;
        Linux)
            # sqlite-vec and onnxruntime publish no wheels for musl libc.
            for loader in /lib/ld-musl-*; do
                if [ -e "$loader" ]; then
                    fail "Alpine and other musl-based systems are not supported: memtomem's
  sqlite-vec dependency has no build for them. Nothing was installed.
  Use a glibc-based system or image, such as Debian, Ubuntu or Fedora."
                fi
            done
            target="$arch-unknown-linux-gnu"
            ;;
        *) fail "unsupported system: $os (on Windows, use install.ps1)." ;;
    esac
    case "$target" in
        aarch64-apple-darwin) uv_sha256=85f00cbdc6dd3e97eba4c31b4d014375a9fdfe8f570023b84e5102fc3456896b ;;
        x86_64-apple-darwin) uv_sha256=8dcf05a8c809bb3c471d2b614788ba27a6e41298fc8c31ac84b5f4339fd468e5 ;;
        aarch64-unknown-linux-gnu) uv_sha256=d636d1b678e9e7f367ecb22b46bd1cabbed234d6bc3b4d96365d2b507f72f86c ;;
        x86_64-unknown-linux-gnu) uv_sha256=fa82fd8dde8e8eefdecada6aa0889666556cfceb690d06e0c3bca49eb3070a63 ;;
    esac
}

uv_install_dir() { printf '%s\n' "${XDG_BIN_HOME:-$HOME/.local/bin}"; }

# A uv that works, from PATH or from where this script and uv's own installer put it.
find_uv() {
    for candidate in "$(command -v uv 2>/dev/null || true)" "$(uv_install_dir)/uv"; do
        if [ -n "$candidate" ] && "$candidate" tool dir >/dev/null 2>&1; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

install_uv() {
    say "uv: installing $uv_version"
    work="$(mktemp -d "${TMPDIR:-/tmp}/memtomem-install.XXXXXX")"
    trap 'rm -rf "$work"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    archive="uv-$target.tar.gz"
    url="https://github.com/astral-sh/uv/releases/download/$uv_version/$archive"
    download "$url" "$work/$archive" ||
        fail "could not download $url
  Check the connection; behind a proxy, set HTTPS_PROXY. Then run this command again."
    actual="$(sha256 "$work/$archive")"
    [ "$actual" = "$uv_sha256" ] ||
        fail "the uv download does not match its checksum, so it was not used.
  expected $uv_sha256
  received ${actual:-nothing}"

    tar -xzf "$work/$archive" -C "$work" || fail "could not unpack $archive (is tar installed?)."
    dir="$(uv_install_dir)"
    mkdir -p "$dir"
    for name in uv uvx; do
        # Renamed into place, so a copy that is running is not written over.
        cp "$work/uv-$target/$name" "$dir/.$name.memtomem-new"
        chmod 755 "$dir/.$name.memtomem-new"
        mv -f "$dir/.$name.memtomem-new" "$dir/$name"
    done
    uv="$dir/uv"
    "$uv" --version >/dev/null 2>&1 || fail "$uv does not run on this system."
}

download() {
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --proto '=https' --tlsv1.2 --retry 3 --connect-timeout 20 -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$2" "$1"
    else
        fail "curl or wget is needed to download uv. Install one of them, or uv itself."
    fi
}

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d ' ' -f 1
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | cut -d ' ' -f 1
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 "$1" | sed 's/^.*= *//'
    else
        fail "sha256sum, shasum or openssl is needed to check the uv download."
    fi
}

{ main "$@"; }
