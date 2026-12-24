set -eu
docker --context desktop-linux info --format '{{.Name}} {{.Architecture}}' | grep '^docker-desktop aarch64$'
docker --context desktop-linux build --platform linux/arm64 -t local/figma-review-mcp:1.2.4 .
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
(cd snapshot/scanner && GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o "$d/figscan" .)
cp snapshot/*.py "$d"
sed -n '/^FROM python/,$p' snapshot/Dockerfile |sed 's|--from=build /figscan|figscan|' > "$d/Dockerfile"
docker --context desktop-linux build --platform linux/arm64 -t local/figma-review-worker:1.2.4 "$d"
docker --context desktop-linux run --rm -v "$PWD/snapshot:/tests:ro" -e PYTHONPATH=/tests local/figma-review-worker:1.2.4 python -m unittest -v test_engine
