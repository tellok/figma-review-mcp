#!/usr/bin/env bash
set -euo pipefail
: "${GITHUB_REF_NAME:?}" "${GITHUB_SHA:?}" "${GITHUB_OUTPUT:?}"
docker buildx create --driver docker-container --use --bootstrap

publish() {
  local component=$1 context=$2
  local image="ghcr.io/tellok/figma-review-$component"
  local ref="$image:$GITHUB_REF_NAME" digest platform
  # On a retry never replace a previously published index. Only a confirmed
  # missing tag permits a build. Fail closed on registry or auth errors.
  if docker buildx imagetools inspect "$ref" >inspect.txt 2>lookup.err; then
    digest=$(awk '$1=="Digest:" {print $2; exit}' inspect.txt)
  else
    cat lookup.err >&2
    grep -Eiq 'not found|manifest unknown|name unknown|404' lookup.err || exit 1
    docker buildx build --platform linux/amd64,linux/arm64 \
      --label "org.opencontainers.image.source=https://github.com/$GITHUB_REPOSITORY" \
      --label "org.opencontainers.image.revision=$GITHUB_SHA" \
      --label "org.opencontainers.image.version=$GITHUB_REF_NAME" \
      --tag "$ref" --metadata-file metadata.json --push "$context"
    digest=$(jq -er '."containerimage.digest"' metadata.json)
  fi
  [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
  docker buildx imagetools inspect "$image@$digest" --raw >index.json
  jq -e '[.manifests[].platform | select(.os != "unknown") |
    .os + "/" + .architecture] | sort == ["linux/amd64","linux/arm64"]' index.json
  for platform in linux/amd64 linux/arm64; do
    docker pull --platform "$platform" "$image@$digest"
    child=$(jq -er --arg p "$platform" '.manifests[] | select((.platform.os + "/" + .platform.architecture) == $p) | .digest' index.json)
    docker pull --platform "$platform" "$image@$child"
    docker image inspect "$image@$child" | jq -e --arg p "$platform" --arg sha "$GITHUB_SHA" \
      '.[0] | (.Os + "/" + .Architecture) == $p and .Config.Labels["org.opencontainers.image.revision"] == $sha'
    echo "Verified $ref $platform $child"
  done
  docker buildx imagetools inspect "$ref" >inspect.txt
  test "$(awk '$1=="Digest:" {print $2; exit}' inspect.txt)" = "$digest"
  echo "$component=$digest" >>"$GITHUB_OUTPUT"
  echo "$ref@$digest" >>"$GITHUB_STEP_SUMMARY"
}

publish mcp .
publish worker snapshot
