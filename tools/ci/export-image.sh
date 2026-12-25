#!/usr/bin/env bash
# Write one platform's image out of the index that //:image.push pushes to a file
# for `docker load` or `podman load`, on any machine. //:image.load can't: it
# builds the image anew, for this machine's architecture.
#
#   tools/ci/export-image.sh <arm64|amd64> <name:tag> <output.tar> [bazel flags]
#
# Prints the digest of the index.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
arch=$1 tag=$2 output=$3
shift 3

bazel build "$@" //:image >&2
layout=$(bazel info "$@" execution_root 2>/dev/null)/$(bazel cquery "$@" --output=files //:image 2>/dev/null)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

blob() { echo "blobs/sha256/${1#sha256:}"; }
index=$(jq -r '.manifests[0].digest' "$layout/index.json")
manifest=$(jq -r --arg arch "$arch" \
    '.manifests[] | select(.platform.architecture == $arch) | .digest' "$layout/$(blob "$index")")
jq --arg tag "$tag" '
    def blob: "blobs/sha256/" + ltrimstr("sha256:");
    [{Config: (.config.digest | blob), RepoTags: [$tag], Layers: [.layers[].digest | blob]}]
    ' "$layout/$(blob "$manifest")" > "$work/manifest.json"
mkdir -p "$work/blobs/sha256"
jq -r '.[0] | .Config, .Layers[]' "$work/manifest.json" | while read -r file; do
    cp -L "$layout/$file" "$work/$file"
done
tar -cf "$output" -C "$work" manifest.json blobs
echo "$index"
