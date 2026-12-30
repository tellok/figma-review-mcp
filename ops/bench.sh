set -eu
: "${FIGMA_SECRETS_DIR:?Set an absolute private HTTP credentials directory}"
cd "${BENCH_ROOT:?Set a private benchmark directory}"
umask 077
d=$(mktemp -d "$PWD/review-bench.XXXXXX")
echo "$d"
mkdir "$d/data"
cat >"$d/client.mjs"
uid=$(id -u)
gid=$(id -g)
test "$uid" != 0 || { echo "Run as a non-root user" >&2; exit 1; }
cid=$(docker run -d --rm --user "$uid:$gid" --cpus=2 --memory="${FIGMA_MEMORY_LIMIT:-256m}" \
  --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 48 \
  --tmpfs "/ipc:rw,noexec,nosuid,nodev,mode=0700,uid=$uid,gid=$gid" \
  -v "$d/data:/cache" -v "$d/client.mjs:/app/client.mjs:ro" \
  -v "$FIGMA_SECRETS_DIR:/run/figma:ro" -e MCP_TRANSPORT=http "$1")
trap 'docker logs "$cid"; docker stop -t 35 "$cid" >/dev/null' EXIT
docker exec -e FILE="$2" -e BASE="$3" -e HEAD="$4" "$cid" node client.mjs
docker exec "$cid" sh -c 'grep -E "VmHWM|VmRSS" /proc/1/status'
du -sk "$d/data"
