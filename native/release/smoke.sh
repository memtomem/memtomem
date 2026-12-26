#!/bin/sh
# Starts one finished executable on this machine and uses it once, with a home of its own.
#
#   smoke.sh <mm> [<directory with cached models>]
#
# Plain sh and no other tools than those of a minimal image. With models it also indexes and
# searches with the default embedding model.
set -eu
mm=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
home=$(mktemp -d)
trap 'rm -rf "$home"' EXIT
# Nothing of the caller's memtomem is read or written.
for name in $(env | sed -n 's/^\(MEMTOMEM_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
cd "$home"
# The resident process leaves on its own soon after the last question.
export HOME="$home" MEMTOMEM_NATIVE_IDLE_SECONDS=5

fail() { echo "FAILED: $1" >&2; exit 1; }

"$mm" --version | grep -q '^memtomem ' || fail "--version"
mkdir -p "$home/notes" "$home/.memtomem"
printf '# Deploy\n\nThe canary window is forty minutes.\n\n# Lunch\n\nNoodles on Friday.\n' > "$home/notes/a.md"
provider=none dimension=0
if [ -n "${2:-}" ]; then
  provider=onnx dimension=384
  export MEMTOMEM_FASTEMBED_CACHE="$2" HF_HUB_OFFLINE=1
fi
cat > "$home/.memtomem/config.json" <<JSON
{"indexing": {"auto_discover": false, "memory_dirs": ["$home/notes"]},
 "embedding": {"provider": "$provider", "model": "multilingual-e5-small", "dimension": $dimension}}
JSON
"$mm" index "$home/notes" || fail "index"
"$mm" search "canary window" --format json > "$home/out" || fail "search"
grep -q 'forty minutes' "$home/out" || { cat "$home/out" >&2; fail "search found nothing"; }
printf '%s\n%s\n%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | "$mm" serve-stdio > "$home/mcp" || fail "serve-stdio"
grep -q 'mem_search' "$home/mcp" || { cat "$home/mcp" >&2; fail "no tools"; }
echo "ok: $("$mm" --version) on $(uname -sm), $provider"
