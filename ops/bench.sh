set -eu
: "${FIGMA_API_KEY:?Set a private test credential}"
cd "${BENCH_ROOT:?Set a private benchmark directory}"
umask 077
d=$(mktemp -d "$PWD/review-bench.XXXXXX")
echo "$d"
mkdir "$d/ipc" "$d/data"
cat >"$d/client.mjs"
w=$(docker run -d --cpus=2 --memory=256m --read-only -v "$d/ipc:/ipc" -v "$d/data:/cache" "$1")
trap 'docker logs "$w"; docker rm -f "$w"' EXIT
sleep 2
docker run --rm --cpus=2 --memory=256m --read-only -v "$d/ipc:/ipc" -v "$d/client.mjs:/app/client.mjs:ro" -e SNAPSHOT_SOCKET=/ipc/snapshot.sock -e FIGMA_API_KEY -e FILE="$3" -e BASE="$4" -e HEAD="$5" "$2" node client.mjs
docker exec "$w" sh -c 'grep VmHWM /proc/1/status; grep -E "VmRSS" /proc/1/status'
du -sk "$d/data"
