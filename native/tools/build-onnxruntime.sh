#!/usr/bin/env bash
# Builds the static ONNX Runtime that mm-embed links, for the machine it runs on.
#
#   macOS (arm64, x86_64)   needs the Xcode command line tools
#   Linux (arm64, x86_64)   run it in the image of release/linux.Dockerfile for a static program,
#                           or in quay.io/pypa/manylinux_2_28_<arch> for glibc 2.28 and later
#   Windows (x86_64)        run it from Git Bash inside a Visual Studio 2022 developer prompt
#
# It downloads the source of one release, checks it, builds only the operators listed in
# onnxruntime-ops.config, and writes lib/ and include/ to the output directory:
#
#   build-onnxruntime.sh [--target <rust-triple>] [--out <dir>] [--work <dir>]
#
# The version is the one the Python package resolves to. Another version, compiler or set of
# compile flags can change the last bits of a vector, so rerun the parity tests after a change.
# native/.cargo/config.toml repeats the macOS version and the Windows C runtime chosen here.
set -euo pipefail

VERSION=1.24.4
SOURCE_SHA256=0cf4d2ee4392fbb8aedaabc6b2ba11b4a680d1071fa4f75546c2289ca5b404cf
# Build tools come from PyPI at fixed versions, not from the machine.
CMAKE_VERSION=4.5.1
NINJA_VERSION=1.13.0

here=$(cd "$(dirname "$0")" && pwd)
target=""
out=""
work=""
while [ $# -gt 0 ]; do
  case "$1" in
    --target) target=$2; shift 2 ;;
    --out) out=$2; shift 2 ;;
    --work) work=$2; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

case "$(uname -s)" in
  Darwin) os=macos ;;
  Linux) os=linux ;;
  MINGW* | MSYS* | CYGWIN*) os=windows ;;
  *) echo "unsupported system: $(uname -s)" >&2; exit 2 ;;
esac
if [ -z "$target" ]; then
  case "$os-$(uname -m)" in
    macos-arm64) target=aarch64-apple-darwin ;;
    macos-x86_64) target=x86_64-apple-darwin ;;
    linux-aarch64 | linux-x86_64)
      target=$(uname -m)-unknown-linux-gnu
      [ -e "/lib/ld-musl-$(uname -m).so.1" ] && target=$(uname -m)-unknown-linux-musl
      ;;
    windows-x86_64) target=x86_64-pc-windows-msvc ;;
    *) echo "no target for $(uname -m)" >&2; exit 2 ;;
  esac
fi
out=${out:-$here/../third_party/onnxruntime/$target}
work=${work:-$here/../target/onnxruntime}
mkdir -p "$work" "$out/lib" "$out/include"
work=$(cd "$work" && pwd)
out=$(cd "$out" && pwd)

# ONNX Runtime's build script needs Python 3.10 or later.
python=""
for candidate in "${PYTHON:-}" python3.12 python3.13 python3.11 python3 python; do
  if [ -n "$candidate" ] && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    python=$candidate
    break
  fi
done
[ -n "$python" ] || { echo "Python 3.10 or later is needed to build ONNX Runtime" >&2; exit 1; }

archive=$work/onnxruntime-$VERSION.tar.gz
[ -f "$archive" ] || {
  curl --fail --location --silent --show-error --output "$archive.part" \
    "https://github.com/microsoft/onnxruntime/archive/refs/tags/v$VERSION.tar.gz"
  mv "$archive.part" "$archive"
}
"$python" - "$archive" "$SOURCE_SHA256" <<'PY'
import hashlib, sys
with open(sys.argv[1], "rb") as f:
    actual = hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else hashlib.sha256(f.read()).hexdigest()
if actual != sys.argv[2]:
    sys.exit(f"ONNX Runtime source checksum mismatch: {actual}")
PY
source=$work/onnxruntime-$VERSION
[ -d "$source" ] || { mkdir -p "$source.part" && tar -xzf "$archive" -C "$source.part" --strip-components 1 && mv "$source.part" "$source"; }

# Reading the CPU's features happens while the program starts, and an unknown CPU (a virtual
# machine's) makes that write to stderr, which belongs to mm's own messages.
"$python" - "$source/onnxruntime/core/common/cpuid_info.cc" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
noisy = 'std::cerr << "onnxruntime cpuid_info warning: " << message << "\\n";'
quiet = "static_cast<void>(message);"
if noisy in text:
    open(path, "w", encoding="utf-8", newline="").write(text.replace(noisy, quiet))
elif quiet not in text:
    sys.exit("cpuid_info.cc has changed; check what it writes to stderr")
PY

# musl has no execinfo.h, and a release build does not call what it declares.
"$python" - "$source/onnxruntime/core/platform/posix/stacktrace.cc" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
always = "#include <execinfo.h>\n#endif"
guarded = "#if __has_include(<execinfo.h>)\n#include <execinfo.h>\n#endif\n#endif"
if guarded not in text:
    if always not in text:
        sys.exit("stacktrace.cc has changed; check that it compiles without execinfo.h")
    open(path, "w", encoding="utf-8", newline="").write(text.replace(always, guarded))
PY

[ -d "$work/tools" ] || "$python" -m venv "$work/tools"
bin=$work/tools/bin
[ "$os" = windows ] && bin=$work/tools/Scripts
"$bin/python" -m pip install --quiet --disable-pip-version-check \
  "cmake==$CMAKE_VERSION" "ninja==$NINJA_VERSION" numpy==2.2.6 flatbuffers==25.12.19 packaging==25.0
export PATH="$bin:$PATH"

arguments=(
  --build_dir "$work/build-$target" --config Release --update --build --parallel
  --skip_submodule_sync --skip_tests --compile_no_warning_as_error
  --include_ops_by_config "$here/onnxruntime-ops.config" --disable_ml_ops
  --disable_types float4 float8 optional sparsetensor
)
defines=(onnxruntime_BUILD_UNIT_TESTS=OFF)
case "$os" in
  macos)
    export MACOSX_DEPLOYMENT_TARGET=14.0
    arch=arm64
    [ "$target" = x86_64-apple-darwin ] && arch=x86_64
    arguments+=(--cmake_generator Ninja)
    defines+=("CMAKE_OSX_ARCHITECTURES=$arch")
    ;;
  linux) arguments+=(--cmake_generator Ninja --allow_running_as_root) ;;
  windows)
    # The Rust standard library uses the DLL C runtime unless crt-static is set; the release
    # build sets it, so this side matches.
    arguments+=(--cmake_generator Ninja --enable_msvc_static_runtime)
    ;;
esac
"$bin/python" "$source/tools/ci_build/build.py" "${arguments[@]}" --cmake_extra_defines "${defines[@]}"

# One archive with everything but build-time tools.
release=$work/build-$target/Release
suffix=a
[ "$os" = windows ] && suffix=lib
libraries=()
while IFS= read -r library; do libraries+=("$library"); done < <(
  find "$release" -name "*.$suffix" |
    grep -v -E 'protoc|gtest|gmock|benchmark|absl_flags|protobuf\.(a|lib)$|protobufd?\.(a|lib)$|flatbuffers-build' | sort
)
case "$os" in
  macos) rm -f "$out/lib/libonnxruntime_mm.a"; libtool -static -no_warning_for_no_symbols -o "$out/lib/libonnxruntime_mm.a" "${libraries[@]}" ;;
  linux)
    rm -f "$out/lib/libonnxruntime_mm.a"
    { echo "create $out/lib/libonnxruntime_mm.a"; printf 'addlib %s\n' "${libraries[@]}"; echo save; echo end; } | ar -M
    ranlib "$out/lib/libonnxruntime_mm.a"
    ;;
  windows)
    printf '%s\n' "${libraries[@]}" | while IFS= read -r library; do cygpath -w "$library"; done > "$work/libraries.rsp"
    lib.exe "-OUT:$(cygpath -w "$out/lib/onnxruntime_mm.lib")" "@$(cygpath -w "$work/libraries.rsp")"
    ;;
esac
cp "$source"/include/onnxruntime/core/session/onnxruntime_{,ep_}c_api.h "$out/include/"
cp "$source/LICENSE" "$source/ThirdPartyNotices.txt" "$out/"
echo "$VERSION" > "$out/VERSION"
# What was fetched to build it, as name;url;sha1.
"$python" - "$source/cmake/deps.txt" "$release/_deps" "$out/DEPENDENCIES" <<'PY'
import pathlib, sys
listed, fetched, out = map(pathlib.Path, sys.argv[1:])
names = {"eigen": "eigen3", "json": "nlohmann_json", "microsoft_gsl": "gsl"}
have = {p.name[:-4] for p in fetched.glob("*-src")} - {"protoc_binary"}  # a build tool
lines = [l for l in listed.read_text().splitlines() if l and not l.startswith("#")]
kept = {names.get(l.split(";")[0], l.split(";")[0]): l for l in lines}
if missing := have - kept.keys():
    sys.exit(f"not in deps.txt: {sorted(missing)}")
out.write_text("".join(f"{kept[n]}\n" for n in sorted(have)))
PY
ls -l "$out/lib"
