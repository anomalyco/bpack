#!/bin/sh
# Blood emits LLVM IR; link it here because blood 0.0.3 has no static ELF flag.
set -eu
cd "$(dirname "$0")"
mkdir -p target
work=$(mktemp -d target/build.XXXXXX)
trap 'rm -rf "$work"' EXIT
(cd engine && CGO_ENABLED=1 go build -tags netgo,osusergo -buildmode=c-archive -trimpath -o "../$work/engine.a" .)
blood load .
blood build assembly.main --emit-ir -o "$work/ir"
flags=$(sed -n 's/^cflags: //p' "$work/ir/MANIFEST.txt")
test -n "$flags"
# The compiler-generated flags are a whitespace-delimited argument list.
"${CC:-clang}" $flags -static -Wl,--gc-sections -s "$work"/ir/*.ll "$work/engine.a" -pthread -lm -o "$work/bpack"
mv "$work/bpack" target/bpack
