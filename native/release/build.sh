#!/usr/bin/env bash
# Builds one release archive of mm for macOS or Linux. release/build.ps1 does it on Windows.
#
#   release/build.sh [--target <rust-triple>] [--out <dir>] [--cache <dir>] [--jobs <n>]
#
#   aarch64-apple-darwin, x86_64-apple-darwin             on a Mac, with rustup
#   aarch64-unknown-linux-musl, x86_64-unknown-linux-musl on any machine with Docker; a machine of
#                                                         the other architecture emulates, slowly
#
# It writes to --out (default native/target/release-archives):
#
#   mm-<version>-<target>/         mm, LICENSE, THIRD-PARTY-NOTICES.txt, sbom.cdx.json
#   mm-<version>-<target>.tar.gz   the same directory
#   mm-<version>-<target>.sha256   of the archive and of the executable
#
# --cache keeps the ONNX Runtime build between runs. MM_DOCKER_ARGS adds options to
# `docker run`. MACOS_SIGN_IDENTITY signs the Mac program before it is measured; notarization is a
# step of the workflow.
set -euo pipefail

# Everything that comes from outside has its version here, in linux.Dockerfile, in
# tools/build-onnxruntime.sh or in Cargo.lock.
RUST_VERSION=1.100.1

native=$(cd "$(dirname "$0")/.." && pwd)
repo=$(cd "$native/.." && pwd)
target=""
out=$native/target/release-archives
cache=""
jobs=""
inside=""
while [ $# -gt 0 ]; do
  case "$1" in
    --target) target=$2; shift 2 ;;
    --out) out=$2; shift 2 ;;
    --cache) cache=$2; shift 2 ;;
    --jobs) jobs=$2; shift 2 ;;
    --inside) inside=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
if [ -z "$target" ]; then
  case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) target=aarch64-apple-darwin ;;
    Darwin-x86_64) target=x86_64-apple-darwin ;;
    Linux-aarch64) target=aarch64-unknown-linux-musl ;;
    Linux-x86_64) target=x86_64-unknown-linux-musl ;;
    *) echo "give --target" >&2; exit 2 ;;
  esac
fi
cache=${cache:-$native/target/release-cache/$target}
mkdir -p "$out" "$cache"
out=$(cd "$out" && pwd)
cache=$(cd "$cache" && pwd)
SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-$(git -C "$repo" log -1 --format=%ct)}
export SOURCE_DATE_EPOCH

case "$target" in
  *-unknown-linux-musl)
    if [ -z "$inside" ]; then
      platform=linux/arm64
      [ "$target" = x86_64-unknown-linux-musl ] && platform=linux/amd64
      image=mm-release-build:${target%%-*}
      docker build --platform "$platform" --build-arg "RUST_VERSION=$RUST_VERSION" \
        --tag "$image" --file "$native/release/linux.Dockerfile" "$native/release"
      exec docker run --rm --platform "$platform" ${jobs:+--cpus "$jobs"} ${MM_DOCKER_ARGS:-} \
        --env SOURCE_DATE_EPOCH --volume "$repo:/src:ro" --volume "$out:/out" \
        --volume "$cache:/cache" "$image" \
        bash /src/native/release/build.sh --inside --target "$target" --out /out --cache /cache
    fi
    ;;
  *-apple-darwin)
    [ "$(uname -s)" = Darwin ] || { echo "$target needs a Mac" >&2; exit 2; }
    export RUSTUP_TOOLCHAIN=$RUST_VERSION
    rustup toolchain install "$RUST_VERSION" --profile minimal --no-self-update \
      --target "$target" >&2
    ;;
  *) echo "no release for $target" >&2; exit 2 ;;
esac

ort=$cache/onnxruntime
# The key names what the library is built from; a change of either file builds it again.
hash() { if command -v sha256sum >/dev/null; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }
key=$(cat "$native/tools/build-onnxruntime.sh" "$native/tools/onnxruntime-ops.config" | hash | cut -c1-16)
if [ "$(cat "$ort/KEY" 2>/dev/null)" != "$key" ]; then
  rm -rf "$ort"
  "$native/tools/build-onnxruntime.sh" --target "$target" --out "$ort" --work "$cache/onnxruntime-work"
  echo "$key" > "$ort/KEY"
fi

export MM_ORT_DIR=$ort MM_REQUIRE_ORT=1 CARGO_TARGET_DIR=$cache/target
# Paths of the build machine stay out of the program, and two machines build the same one.
config=(
  --config "target.$target.rustflags=['--remap-path-prefix=$native=/mm','--remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}=/cargo']"
)
# Everything is downloaded and checked here; the build itself, with its scripts, stays offline.
(cd "$native" && cargo fetch --locked)
export CARGO_NET_OFFLINE=true
(cd "$native" && cargo build "${config[@]}" --release --locked --package mm-cli --bin mm --target "$target")

version=$(sed -n '/^\[workspace.package\]/,/^\[/s/^version = "\(.*\)"/\1/p' "$native/Cargo.toml")
name=mm-$version-$target
rm -rf "${out:?}/$name"
mkdir "$out/$name"
cp "$CARGO_TARGET_DIR/$target/release/mm" "$repo/LICENSE" "$out/$name/"
if [ -n "${MACOS_SIGN_IDENTITY:-}" ] && [ "$(uname -s)" = Darwin ]; then
  codesign --force --options runtime --timestamp --sign "$MACOS_SIGN_IDENTITY" "$out/$name/mm"
fi
(cd "$native" && python3 release/notices.py --target "$target" --ort "$ort" \
  --binary "$out/$name/mm" --version "$version" --out "$out/$name")

python3 - "$out" "$name" "$SOURCE_DATE_EPOCH" <<'PY'
import gzip, hashlib, pathlib, sys, tarfile
out, name, epoch = pathlib.Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
archive = out / f"{name}.tar.gz"
with open(archive, "wb") as raw, gzip.GzipFile("", "wb", 9, raw, epoch) as zipped:
    with tarfile.open(fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path in [out / name, *sorted((out / name).iterdir())]:
            info = tar.gettarinfo(path, str(path.relative_to(out)))
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = epoch
            info.mode = 0o755 if path.is_dir() or path.name == "mm" else 0o644
            with open(path, "rb") if path.is_file() else open("/dev/null", "rb") as data:
                tar.addfile(info, data if path.is_file() else None)
lines = [
    f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(out)}\n"
    for path in (archive, out / name / "mm")
]
(out / f"{name}.sha256").write_text("".join(lines))
sys.stdout.write("".join(lines))
PY
