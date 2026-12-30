#!/usr/bin/env bash
set -euo pipefail
gateway=$(realpath "${1:?path to gateway checkout}")
test "$(git -C "$gateway" rev-parse HEAD)" = 2d6235894c19a0bc2a9f5f16261690d21eaa868a
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
printf '%s\n' fixture-only-token > "$dir/token"
printf '%s\n' fixture-only-key > "$dir/api-key"
MCP_SECRET_DIR="$dir" MCP_TRANSPORT=http node dist/index.js &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" || true; rm -rf "$dir"' EXIT
curl -fsS --retry 10 --retry-connrefused --retry-delay 1 http://127.0.0.1:18283/live
kill -0 "$pid"
# Overlay only the test. No gateway source files are modified.
jq -n --arg dest "$gateway/pkg/gateway/figma_review_test.go" \
  --arg src "$PWD/tests/gateway/figma_test.go" '{Replace:{($dest):$src}}' > "$dir/overlay.json"
go -C "$gateway" test -overlay="$dir/overlay.json" -mod=vendor -count=1 -run '^TestFigmaSkillDiscovery$' -v ./pkg/gateway
