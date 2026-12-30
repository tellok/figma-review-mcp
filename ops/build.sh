set -eu
export DOCKER_CONTEXT=desktop-linux
docker info --format '{{.Name}} {{.Architecture}}' | grep '^docker-desktop aarch64$'
image=local/figma-review-mcp:1.3.3
docker build --platform linux/arm64 -t "$image" .
bash scripts/container-test.sh "$image" arm64
