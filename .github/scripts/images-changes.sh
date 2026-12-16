#!/usr/bin/env bash
# Decide what the "Images" workflow has to do for a list of changed files (stdin, one path per line).
# Prints for $GITHUB_OUTPUT:
#   code=<true|false>   run the unit tests
#   images=<json>       names of the images to build (and merge into multi-arch tags)
#   matrix=<json>       one entry per image and platform, each with the native runner to build it on
#
# Each image is rebuilt only when a file that is COPY'd into it (see its Dockerfile) changes. Markdown never counts.
# If you change what a Dockerfile copies, update the patterns below.
set -euo pipefail

files="$(grep -v '\.md$' || true)"
has() { grep -Eq "$1" <<<"$files"; }

# CI-only changes (the workflow or this script) re-run the tests but never rebuild images: the images are
# built from builder/, operator/ and runtime/ only.
code=false
has '^(builder|operator|runtime|tests|scripts)/|^\.github/(workflows/images\.yaml|scripts/images-changes\.sh)$' && code=true

images=()
matrix=()
add() { # name context dockerfile platforms...
  local name=$1 context=$2 file=$3
  shift 3
  images+=("\"$name\"")
  for platform in "$@"; do
    case "$platform" in
      linux/amd64) runner=ubuntu-latest ;;
      linux/arm64) runner=ubuntu-24.04-arm ;;
    esac
    matrix+=("{\"image\":\"$name\",\"context\":\"$context\",\"file\":\"$file\",\"platform\":\"$platform\",\"runner\":\"$runner\",\"arch\":\"${platform#linux/}\"}")
  done
}

# edge-builder: context builder (everything in it); runs on amd64 build nodes only
if has '^builder/'; then
  add edge-builder builder builder/Dockerfile.builder linux/amd64
fi
# edge-runtime: runtime/ plus builder/{bundle,render,registry_client}.py (context .); amd64 edge nodes only
if has '^runtime/|^builder/(bundle|render|registry_client)\.py$'; then
  add edge-runtime . runtime/Dockerfile linux/amd64
fi
# edge-operator: operator/ plus builder/{schema,render,builder,registry_client}.py and nginx_template.conf (context .);
# multi-arch because it may be scheduled on arm64 hades-01
if has '^operator/|^builder/(schema|render|builder|registry_client)\.py$|^builder/nginx_template\.conf$'; then
  add edge-operator . operator/Dockerfile linux/amd64 linux/arm64
fi

join() { local IFS=,; echo "[$*]"; }
echo "code=$code"
echo "images=$(join "${images[@]:-}")"
echo "matrix=$(join "${matrix[@]:-}")"
