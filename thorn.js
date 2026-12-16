const blood = thorn.import("blood@0.0.4")
const clang = thorn.import("clang-bootstrap@19.1.7")
if (thorn.platform !== "linux-amd64") throw new Error("bpack requires Linux x86-64")

// Keep the Blood modules at the same release as the compiler. Thorn fetches
// the archive outside the sandbox and verifies it before exposing any files.
const modules = thorn.build({
  name: "bpack-modules",
  version: "0.0.4",
  source: {
    url: "https://github.com/anomalyco/blood-private/archive/refs/tags/v0.0.4.tar.gz",
    sha256: "cd17f8809df12bfc050d9abe079d817b047364793574894c1f74a460056366dc",
  },
  script: `
    for name in http tls tlsio tar verify diff; do
      mkdir -p "$out/pkg/$name"
      cp pkg/$name/*.blood "$out/pkg/$name/"
    done
    cp -R pkg/http/refusals "$out/pkg/http/"
  `,
})

export default thorn.build({
  name: "bpack",
  version: "0.1.0",
  source: "./apps/assembly",
  tools: [blood, clang],
  env: { modules: modules.path("pkg") },
  script: `
    mkdir -p apps/assembly "$out/bin"
    mv *.blood apps/assembly/
    cp -R "$modules" pkg
    echo 'Workspace { members: ["pkg/*", "apps/*"] }' > workspace.blood
    export BLOOD_CALLS=off BLOOD_OBJ_CACHE=0 BLOOD_JOBS=6
    blood load .
    blood build assembly.main --emit-ir -o ir
    flags=$(sed -n 's/^cflags: //p' ir/MANIFEST.txt)
    test -n "$flags"
    clang $flags -static -Wl,--gc-sections -s ir/*.ll -lm -o "$out/bin/bpack"
    "$out/bin/bpack" --help
  `,
})
