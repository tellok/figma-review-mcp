set -eu
docker --context desktop-linux info --format '{{.Name}} {{.Architecture}}' | grep '^docker-desktop aarch64$'
docker --context desktop-linux build --platform linux/arm64 -t local/figma-review-mcp:1.0.1 .
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o "$d/figscan" snapshot/scanner/main.go
cp snapshot/*.py snapshot/report.html "$d"
sed -n '/^FROM python/,$p' snapshot/Dockerfile |sed 's|--from=build /figscan|figscan|' > "$d/Dockerfile"
docker --context desktop-linux build --platform linux/arm64 -t local/figma-review-worker:1 "$d"
docker --context desktop-linux run --rm -v "$PWD/snapshot:/tests:ro" -e PYTHONPATH=/tests local/figma-review-worker:1 python -m unittest -v test_engine
