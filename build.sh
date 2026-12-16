#!/bin/sh
# Blood 0.0.3 uses LLVM IR shards. Clang only compiles Blood's generated IR.
set -eu
cd "$(dirname "$0")"
mkdir -p target
work=$(mktemp -d target/build.XXXXXX)
trap 'rm -rf "$work"' EXIT
rev=ff7e32020816e83f4051bace43b664bdb99cfd96
if [ ! -d pkg ]; then
    : "${BLOOD_ROOT:?set BLOOD_ROOT to a Blood compiler source checkout}"
    git -C "$BLOOD_ROOT" archive "$rev" pkg/http pkg/tls pkg/tlsio pkg/tar pkg/verify pkg/diff > "$work/modules.tar"
    tar -xf "$work/modules.tar" -C "$work" --wildcards 'pkg/*/*.blood'
    mv "$work/pkg" pkg
fi
blood load .
blood build assembly.main --emit-ir -o "$work/ir"
flags=$(sed -n 's/^cflags: //p' "$work/ir/MANIFEST.txt")
test -n "$flags"
export flags
printf '%s\n' "$work"/ir/*.ll | xargs -P "${JOBS:-8}" -I{} sh -c 'exec "${CC:-clang}" $flags -c "$1" -o "$1.o"' _ {}
"${CC:-clang}" -static -Wl,--gc-sections -s "$work"/ir/*.o -lm -o "$work/bpack"
mv "$work/bpack" target/bpack
