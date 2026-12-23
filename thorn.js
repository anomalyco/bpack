const blood = thorn.import("blood@0.0.19")
const clang = thorn.import("clang-bootstrap")
if (thorn.platform !== "linux-amd64") throw new Error("bpack requires Linux x86-64")

// Keep the Blood packages at the same release as the compiler. Thorn fetches
// the archive outside the sandbox and verifies it before exposing any files.
const modules = thorn.build({
  name: "bpack-modules",
  version: "0.0.19",
  source: {
    url: "https://github.com/anomalyco/blood/archive/refs/tags/v0.0.19.tar.gz",
    sha256: "3e63ea13f5e72df13263e733975a7276aa9685b774a0806da41d4df758cc7859",
  },
  script: `
    mkdir -p "$out/pkg"
    for name in http tls tar schedule verify; do
      cp -R "pkg/$name" "$out/pkg/$name"
    done
    rm -rf "$out/pkg/http/h3"
  `,
})

const library = thorn.build({
  name: "bpack-library",
  version: "0.1.0",
  source: "./lib",
  script: `mkdir -p "$out/lib"; cp -R bpack oci "$out/lib/"`,
})

export default thorn.build({
  name: "bpack",
  version: "0.1.0",
  source: "./apps/cli",
  tools: [blood, clang],
  env: { library: library.path("lib"), modules: modules.path("pkg") },
  script: `
    mkdir -p apps/cli "$out/bin"
    mv *.blood apps/cli/
    cp -R "$library" lib
    cp -R "$modules" pkg
    echo 'Workspace { members: ["pkg/**", "lib/*", "apps/cli"], toolchain: "0.0.19" }' > workspace.blood
    export BLOOD_OBJ_CACHE=0 BLOOD_JOBS=6
    blood build bpack_cli.main --release --emit ir -o ir
    flags=$(sed -n 's/^cflags: //p' ir/MANIFEST.txt)
    test -n "$flags"
    mkdir -p ir/.obj
    sed -n 's/^\\([0-9][0-9][0-9][0-9]-[^ ]*\\.ll\\) [0-9].*/\\1/p' ir/MANIFEST.txt |
      xargs -P 6 -I{} sh -c 'exec clang '"$flags"' -c "ir/$1" -o "ir/.obj/$1.o"' _ {}
    clang -static -Wl,--gc-sections -s ir/.obj/*.o -lm -o "$out/bin/bpack"
    "$out/bin/bpack" --help
  `,
})
