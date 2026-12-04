#!/usr/bin/env bash
# Publish the Docker image. Each architecture is built on a machine that has it, since
# emulating the other takes hours, and the two are joined under one name:
#
#   scripts/docker-publish.sh build 0.4.7     # on an amd64 and on an arm64 machine:
#   scripts/docker-publish.sh push 0.4.7      #   build and check, then upload
#   scripts/docker-publish.sh join 0.4.7      # once, anywhere, when both are uploaded
#
# `build` takes a release from a checkout of its tag (git switch --detach v0.4.7).
# `join` makes 0.4.7 and moves `latest` to it. In place of a version, `edge` takes the
# commit checked out, for trying an image before its release, and leaves `latest` alone.
#
# `push` and `join` need `docker login` first. IMAGE names another repository.
set -euo pipefail

die() { printf '\033[1;31m[fail]\033[0m %s\n' "$*" >&2; exit 1; }
log() { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }

usage="usage: scripts/docker-publish.sh build|push|join X.Y.Z|edge"
[[ $# -eq 2 ]] || die "$usage"
step=$1
tag=$2
[[ $tag == edge || $tag =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "$usage"
image=${IMAGE:-urostor/autotranscode}

cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "$(uname -m)" in
  x86_64)        arch=amd64 ;;
  aarch64|arm64) arch=arm64 ;;
  *) die "no image for $(uname -m)" ;;
esac
ours="$image:$tag-$arch"

label() { docker image inspect --format "{{index .Config.Labels \"org.opencontainers.image.$1\"}}" "$ours"; }
# The commit an uploaded image was built from.
uploaded_commit() {
  docker buildx imagetools inspect "$1" \
    --format '{{index .Image.Config.Labels "org.opencontainers.image.revision"}}' \
    || die "$1 is not uploaded yet"
}

case "$step" in
  build)
    [[ -z $(git status --porcelain) ]] || die "the checkout has changes of its own; the image is built from a commit"
    commit=$(git rev-parse HEAD)
    if [[ $tag != edge ]]; then
      [[ $(git rev-parse -q --verify "refs/tags/v$tag^{commit}") == "$commit" ]] \
        || die "this is not a checkout of v$tag: git fetch --tags && git switch --detach v$tag"
    fi
    version=$(sed -nE 's/^__version__ = "(.*)"$/\1/p' autotranscode/__init__.py)
    [[ $tag == edge ]] && version="$version+${commit:0:12}"

    log "Building $ours from ${commit:0:12}"
    # The newest base image, and the packages as they are today: a cached layer would
    # bring back those of the last build.
    docker buildx build --load --pull --no-cache-filter runtime --platform "linux/$arch" \
      --label "org.opencontainers.image.version=$version" \
      --label "org.opencontainers.image.revision=$commit" \
      --tag "$ours" .

    log "Checking it"
    docker run --rm --user 1000:1000 "$ours" doctor || die "doctor found a problem in $ours"
    docker image ls "$image"
    ;;
  push)
    docker image inspect "$ours" >/dev/null 2>&1 || die "$ours is not built here yet"
    log "Uploading $ours, built from $(label revision)"
    docker push "$ours"
    ;;
  join)
    amd64=$(uploaded_commit "$image:$tag-amd64")
    arm64=$(uploaded_commit "$image:$tag-arm64")
    [[ -n $amd64 && $amd64 == "$arm64" ]] \
      || die "the two were built from different commits: amd64 from $amd64, arm64 from $arm64"
    names=(--tag "$image:$tag")
    [[ $tag == edge ]] || names+=(--tag "$image:latest")
    log "Joining them as $image:$tag"
    docker buildx imagetools create "${names[@]}" "$image:$tag-amd64" "$image:$tag-arm64"
    docker buildx imagetools inspect "$image:$tag"
    ;;
  *) die "$usage" ;;
esac
