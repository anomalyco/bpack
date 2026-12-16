#!/usr/bin/env bash
# Bring just the tar dependency into this workspace, without modifying its checkout.
set -euo pipefail
cd "$(dirname "$0")"
rev=196ad6cbe2a7b7203af44d0b5605242ba60f27f2
mkdir -p target vendor
stage=$(mktemp -d target/vendor.XXXXXX)
trap 'rm -rf "$stage"' EXIT
if [[ -n ${BLOOD_ROOT:-} ]]; then
    git -C "$BLOOD_ROOT" archive "$rev" pkg/tar | tar -x -C "$stage"
else
    gh api "repos/anomalyco/blood-private/tarball/$rev" |
        tar -xz -C "$stage" --strip-components=1 --wildcards '*/pkg/tar/*'
fi
git apply --directory="$stage" tar-xattrs.patch
if [[ -e vendor/tar ]]; then
    diff -qr vendor/tar "$stage/pkg/tar" || {
        echo 'vendor/tar differs from the pinned dependency; move it aside and retry' >&2
        exit 1
    }
else
    mv "$stage/pkg/tar" vendor/tar
fi
blood load .
blood build assembly.main -o target/bpack
