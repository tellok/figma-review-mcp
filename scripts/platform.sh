#!/usr/bin/env bash
set -euo pipefail
image="ghcr.io/tellok/figma-review-mcp"
tag="v$VERSION-$ARCH"
ref="$image:$tag"
dir=.release-tmp
if [[ $1 == resolve ]]; then
  echo "image=$image" >>"$GITHUB_OUTPUT"
  echo "ref=$ref" >>"$GITHUB_OUTPUT"
  echo "tags=[\"$tag\"]" >>"$GITHUB_OUTPUT"
  if docker buildx imagetools inspect "$ref" >"$dir/lookup" 2>"$dir/error"; then
    digest=$(awk '$1=="Digest:" {print $2;exit}' "$dir/lookup")
    [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
    docker pull --platform "linux/$ARCH" "$image@$digest"
    docker tag "$image@$digest" "$ref"
    echo "digest=$digest" >>"$GITHUB_OUTPUT"
  else
    cat "$dir/error" >&2
    grep -Eiq 'not found|manifest unknown|manifest_unknown' "$dir/error"
    echo "build=true" >>"$GITHUB_OUTPUT"
  fi
  exit 0
fi
docker image inspect "$ref" | jq -e --arg arch "$ARCH" --arg source "$SOURCE" --arg version "$VERSION" --arg ref "$ref" '
  .[0] | select(.Os=="linux" and .Architecture==$arch and
    .Config.Labels["org.opencontainers.image.revision"]==$source and
    .Config.Labels["org.opencontainers.image.version"]==$version) |
  {source:$source,version:$version,reference:$ref,imageId:.Id,layers:.RootFS.Layers,
    platform:([.Os,.Architecture,.Variant]|map(select(.!=null and .!=""))|join("/"))}' > "$dir/verified.json"
bash scripts/container-test.sh "$ref" "$ARCH"
# Existing digests were pulled and accepted again. Only new pushes need an archive.
if [[ "${BUILD:-}" != true ]]; then
  exit 0
fi
docker save "$ref" | gzip -n -1 > "$dir/image.tar.gz"
jq --arg hash "sha256:$(sha256sum "$dir/image.tar.gz"|cut -d' ' -f1)" '.archiveHash=$hash' "$dir/verified.json" > "$dir/identity.json"
