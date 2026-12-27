#!/bin/sh
# Install memtomem on macOS or Linux and set it up.
#
#   curl -fsSL https://raw.githubusercontent.com/memtomem/memtomem/main/native/install/install.sh | sh
#
# It downloads one program, checks it against the SHA-256 of its release, puts it in ~/.local/bin
# and runs `mm setup`. It needs no Python and no root, asks nothing, writes only under your home
# directory, and can be run again at any time: that repairs or upgrades. Arguments go to
# `mm setup`: `... | sh -s -- --preset minimal`.
#
#   ... | sh -s -- --uninstall     removes the program; your memories and settings stay
#
# Environment:
#   MEMTOMEM_VERSION    install this release instead of the one below
#   MEMTOMEM_BASE_URL   download the archive and SHA256SUMS from here
#   MEMTOMEM_BIN_DIR    install here instead of ~/.local/bin
#   HTTPS_PROXY         used for every download, like https_proxy
#
# The whole script is functions called on the last line, inside braces: a download that stops
# anywhere before the closing one is a syntax error and runs nothing.

main() {
    set -eu

    version="${MEMTOMEM_VERSION:-0.8.0}"
    base="${MEMTOMEM_BASE_URL:-https://github.com/memtomem/memtomem/releases/download/native-v$version}"
    base="${base%/}"
    names="memtomem memtomem-server memtomem-hook"
    tab="$(printf '\t')"

    [ -n "${HOME:-}" ] || fail "HOME is not set, so there is nowhere to install to."
    case "${MEMTOMEM_BIN_DIR:-}" in
        '') bin="$HOME/.local/bin" ;;
        /*) bin="${MEMTOMEM_BIN_DIR%/}" ;;
        *) fail "MEMTOMEM_BIN_DIR is not an absolute path: $MEMTOMEM_BIN_DIR" ;;
    esac
    # What was put where, and which links to a Python memtomem made room for it. The parts of a
    # line are separated by tabs.
    case "${XDG_DATA_HOME:-}" in
        /*) receipt="$XDG_DATA_HOME/memtomem/install-receipt" ;;
        *) receipt="$HOME/.local/share/memtomem/install-receipt" ;;
    esac

    if [ "${1:-}" = --uninstall ]; then
        [ $# = 1 ] || fail "--uninstall takes no other argument."
        uninstall
        return
    fi

    # curl and wget read the lower-case names; wget reads nothing else.
    https_proxy="${https_proxy:-${HTTPS_PROXY:-${all_proxy:-${ALL_PROXY:-}}}}"
    no_proxy="${no_proxy:-${NO_PROXY:-}}"
    if [ -n "$https_proxy" ]; then export https_proxy; else unset https_proxy; fi
    if [ -n "$no_proxy" ]; then export no_proxy; else unset no_proxy; fi

    pick_target
    check_places

    work="$(mktemp -d "${TMPDIR:-/tmp}/memtomem-install.XXXXXX")"
    trap 'rm -rf "$work" "$bin/.mm.new"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    archive="mm-$version-$target.tar.gz"
    say "memtomem: downloading $version for $target"
    download "$base/SHA256SUMS" "$work/SHA256SUMS"
    # The line of this archive, and nothing else in its place.
    expected="$(sed -n "s/^\([0-9a-f]\{64\}\)  $archive\$/\1/p" "$work/SHA256SUMS")"
    [ "${#expected}" = 64 ] ||
        fail "the release has no checksum for $archive, so nothing was installed."
    download "$base/$archive" "$work/$archive"
    actual="$(sha256 "$work/$archive")"
    [ "$actual" = "$expected" ] ||
        fail "the download does not match its checksum, so it was not used.
  expected $expected
  received ${actual:-nothing}
  Run this command again; if that does not help, something on the way changes the file."
    (cd "$work" && tar -xzf "$archive") || fail "could not unpack $archive (is tar installed?)."
    install_program "$work/mm-$version-$target/mm"
    rm -rf "$work"
    trap - EXIT TERM
    say "memtomem: installed $("$bin/mm" --version </dev/null) in $bin"
    add_to_path

    say ""
    # A Ctrl-C ends the model download, which `mm setup` reports; this script then goes on.
    trap : INT
    status=0
    "$bin/mm" setup "$@" </dev/null || status=$?
    if [ "$on_path" = no ]; then
        say "Open a new terminal to use 'mm' and to start your agents."
    fi
    return "$status"
}

say() { printf '%s\n' "$*"; }

fail() {
    printf 'memtomem install: %s\n' "$*" >&2
    exit 1
}

# The release archive for this machine. The Linux program needs no libc, so one build serves
# glibc and musl systems alike.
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
        Darwin)
            macos="$(sw_vers -productVersion 2>/dev/null | cut -d . -f 1)"
            [ "${macos:-14}" -ge 14 ] || fail "memtomem needs macOS 14 or later; this is $macos."
            target="$arch-apple-darwin"
            ;;
        Linux) target="$arch-unknown-linux-musl" ;;
        *) fail "unsupported system: $os (on Windows, use install.ps1)." ;;
    esac
}

# Whether $1 is a file this script put there.
is_own() { [ -f "$receipt" ] && grep -qxF "file$tab$1" "$receipt"; }

# Whether $1 is the link that uv or pipx made to a Python memtomem.
is_python() {
    [ -L "$1" ] || return 1
    case "$(readlink "$1")" in
        */tools/memtomem/bin/* | */venvs/memtomem/bin/*) return 0 ;;
        *) return 1 ;;
    esac
}

# Another program's file is never replaced. Asked before anything is downloaded.
check_places() {
    for name in mm $names; do
        path="$bin/$name"
        if [ -e "$path" ] || [ -L "$path" ]; then
            is_own "$path" || is_python "$path" ||
                fail "$path belongs to another program, so nothing was installed.
  To install memtomem beside it, set MEMTOMEM_BIN_DIR to another directory."
        fi
    done
}

install_program() {
    mkdir -p "$bin" "$(dirname "$receipt")"
    # Tried where it stays: a temporary directory can forbid running programs.
    cp "$1" "$bin/.mm.new"
    chmod 755 "$bin/.mm.new"
    "$bin/.mm.new" --version >/dev/null 2>&1 </dev/null ||
        fail "the program does not run on this system ($(uname -sr)), so nothing was installed."
    # Written before the change, so that a run which stops halfway can be repeated and undone.
    {
        if [ -f "$receipt" ]; then cat "$receipt"; fi
        for name in mm $names; do
            if is_python "$bin/$name"; then
                printf 'python\t%s\t%s\n' "$bin/$name" "$(readlink "$bin/$name")"
            fi
            printf 'file\t%s\n' "$bin/$name"
        done
    } | awk '!seen[$0]++' >"$receipt.new"
    mv -f "$receipt.new" "$receipt"
    # Renamed into place: a server that is running keeps the old file until it ends.
    mv -f "$bin/.mm.new" "$bin/mm"
    for name in $names; do
        rm -f "$bin/.$name.new"
        ln -s mm "$bin/.$name.new"
        mv -f "$bin/.$name.new" "$bin/$name"
    done
}

uninstall() {
    if [ ! -f "$receipt" ]; then
        say "Nothing to remove: this script has not installed memtomem for this user."
        return
    fi
    undone=yes
    program="$(sed -n "s/^file$tab\(.*\/mm\)$/\1/p" "$receipt" | head -n 1)"
    if [ -x "$program" ]; then
        "$program" setup --undo </dev/null || undone=no
    fi
    while IFS="$tab" read -r kind path _; do
        if [ "$kind" = file ]; then rm -f "$path"; fi
    done <"$receipt"
    # What was a link to a Python memtomem is one again, if that is still there.
    while IFS="$tab" read -r kind path link; do
        if [ "$kind" = python ] && [ -e "$link" ]; then
            ln -s "$link" "$path"
            say "Restored $path of the Python memtomem."
        fi
        if [ "$kind" = profile ] && [ -f "$path" ]; then remove_from_profile "$path"; fi
    done <"$receipt"
    rm -f "$receipt"
    rmdir "$(dirname "$receipt")" 2>/dev/null || true
    say "Removed memtomem's program. Your memories and settings are still in ~/.memtomem and your
notes folder; downloaded search models are in ~/.memtomem/cache."
    if [ "$undone" = no ]; then
        say "An agent's entry was left; see above."
    fi
}

mark="# Added by the memtomem installer"

# The startup file of the user's shell gets the directory, once, unless PATH has it.
add_to_path() {
    on_path=yes
    case ":$PATH:" in
        *":$bin:"*)
            first="$(command -v mm || true)"
            [ "$first" = "$bin/mm" ] ||
                say "PATH: 'mm' is still $first; put $bin before its directory to use this one."
            return
            ;;
    esac
    on_path=no
    PATH="$bin:$PATH"
    export PATH
    line="export PATH=\"$bin:\$PATH\""
    case "${SHELL:-/bin/sh}" in
        */zsh) profile="${ZDOTDIR:-$HOME}/.zshenv" ;;
        */bash) profile="$HOME/.bashrc" ;;
        */fish)
            profile="${XDG_CONFIG_HOME:-$HOME/.config}/fish/conf.d/memtomem.fish"
            line="fish_add_path \"$bin\""
            ;;
        *) profile="$HOME/.profile" ;;
    esac
    # bash reads .bashrc for a new window, and one of these when it is a login shell.
    second=
    if [ "$profile" = "$HOME/.bashrc" ]; then
        for file in .bash_profile .bash_login .profile; do
            if [ -f "$HOME/$file" ]; then second="$HOME/$file"; break; fi
        done
        second="${second:-$HOME/.bash_profile}"
    fi
    add_line "$profile"
    [ -z "$second" ] || add_line "$second"
}

add_line() {
    if [ -f "$1" ] && grep -qF "$line" "$1"; then return; fi
    if mkdir -p "$(dirname "$1")" 2>/dev/null &&
        printf '\n%s\n%s\n' "$mark" "$line" 2>/dev/null >>"$1"; then
        printf 'profile\t%s\n' "$1" >>"$receipt"
        say "PATH: added $bin in $1"
    else
        say "PATH: could not change $1. Add this line to it yourself:
  $line"
    fi
}

# Takes the mark, the line after it and the empty line before it out of $1.
remove_from_profile() {
    awk -v mark="$mark" '
        skip { skip = 0; next }
        $0 == mark { skip = 1; empty = 0; next }
        empty { print ""; empty = 0 }
        $0 == "" { empty = 1; next }
        { print }
        END { if (empty) print "" }
    ' "$1" >"$receipt.profile"
    # Written into the file, which can be a link and has its own permissions.
    if ! cmp -s "$receipt.profile" "$1"; then
        cat "$receipt.profile" >"$1"
        say "PATH: removed the memtomem line from $1"
    fi
    rm -f "$receipt.profile"
}

download() {
    say "  $1"
    case "$1" in https://*) only=https ;; *) only=http,https ;; esac
    code=0
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --proto "=$only" --proto-redir "=$only" --retry 3 --connect-timeout 20 \
            -o "$2" "$1" || code=$?
        untrusted="60 77"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$2" "$1" || code=$?
        untrusted=5
    else
        fail "curl or wget is needed to download memtomem. Install one of them."
    fi
    [ "$code" != 0 ] || return 0
    case " $untrusted " in
        *" $code "*) fail "the certificate of the server could not be checked: $1
  Install your system's ca-certificates package, or behind a company proxy the certificate of
  that proxy. Then run this command again." ;;
    esac
    fail "could not download $1
  Check the connection; behind a proxy, set HTTPS_PROXY. Then run this command again."
}

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d ' ' -f 1
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | cut -d ' ' -f 1
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 "$1" | sed 's/^.*= *//'
    else
        fail "sha256sum, shasum or openssl is needed to check the download."
    fi
}

{ main "$@"; }
