#!/bin/sh
# Build the statically linked bpack executable from Blood LLVM IR shards.
# Clang only compiles Blood's generated IR.
set -eu
cd "$(dirname "$0")"

BLOOD_VERSION=0.0.19
BLOOD_SRC_SHA256=3e63ea13f5e72df13263e733975a7276aa9685b774a0806da41d4df758cc7859
BLOOD_SRC_URL="https://github.com/anomalyco/blood/archive/refs/tags/v${BLOOD_VERSION}.tar.gz"
PKGS="pkg/http pkg/tls pkg/tar pkg/schedule pkg/verify"

mkdir -p target
work=$(mktemp -d target/build.XXXXXX)
trap 'rm -rf "$work"' EXIT

fetch_deps() {
    if [ -f pkg/.blood-version ] && [ "$(cat pkg/.blood-version)" = "$BLOOD_VERSION" ]; then
        return 0
    fi
    rm -rf pkg
    if [ -n "${BLOOD_ROOT:-}" ]; then
        # shellcheck disable=SC2086
        git -C "$BLOOD_ROOT" archive "v${BLOOD_VERSION}" $PKGS > "$work/modules.tar"
        tar -xf "$work/modules.tar" -C "$work"
    else
        archive="target/blood-v${BLOOD_VERSION}.tar.gz"
        if [ ! -f "$archive" ]; then
            curl -fsSL --retry 3 --max-time 180 -o "$work/blood.tar.gz" "$BLOOD_SRC_URL"
            mv "$work/blood.tar.gz" "$archive"
        fi
        printf '%s  %s\n' "$BLOOD_SRC_SHA256" "$archive" | sha256sum -c -
        mkdir -p "$work/pkg"
        set --
        for p in $PKGS; do
            set -- "$@" "blood-${BLOOD_VERSION}/$p"
        done
        tar -xzf "$archive" -C "$work/pkg" --strip-components=2 "$@"
    fi
    rm -rf "$work/pkg/http/h3"
    printf '%s\n' "$BLOOD_VERSION" > "$work/pkg/.blood-version"
    mv "$work/pkg" pkg
}

fetch_deps

if [ "${1:-}" = "--deps-only" ]; then
    exit 0
fi

got=$(blood --version 2>/dev/null || true)
case "$got" in
    "blood ${BLOOD_VERSION} "*) ;;
    *)
        printf 'expected blood %s, got: %s\n' "$BLOOD_VERSION" "${got:-not found}" >&2
        exit 1
        ;;
esac

blood build bpack_cli.main --release --emit ir -o "$work/ir"
flags=$(sed -n 's/^cflags: //p' "$work/ir/MANIFEST.txt")
test -n "$flags"
export flags
mkdir -p "$work/ir/.obj"
sed -n 's/^\([0-9][0-9][0-9][0-9]-[^ ]*\.ll\) [0-9].*/\1/p' "$work/ir/MANIFEST.txt" |
    xargs -P "${JOBS:-8}" -I{} sh -c 'exec "${CC:-clang}" $flags -c "$2/$1" -o "$2/.obj/$1.o"' _ {} "$work/ir"
"${CC:-clang}" -static -Wl,--gc-sections -s "$work"/ir/.obj/*.o -lm -o "$work/bpack"
mv "$work/bpack" target/bpack
