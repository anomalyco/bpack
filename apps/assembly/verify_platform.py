"""Cross-build on Linux amd64. Optional second argument: a local amd64 Alpine OCI layout."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

if not __debug__:
    sys.exit("enable assertions to run the suite")

binary = Path(sys.argv[1] if len(sys.argv) > 1 else "target/bpack").resolve()
base = "alpine:3.22@sha256:9db2934886712d877c932e07249c75a59e6ca27adfbccc05261987a17bef2d63"
with tempfile.TemporaryDirectory(dir=binary.parent) as temp:
    root = Path(temp)
    ctx = root / "context"
    ctx.mkdir()
    store = root / "images"
    if len(sys.argv) > 2:
        base = "demo:alpine"
        shutil.copytree(sys.argv[2], store / "docker.io/library" / base)
    env = {"PATH": "", "HOME": str(root), "BPACK_STORE": str(store)}
    output = root / "image.tar"
    recipe = ctx / "Dockerfile"

    def build(platform, *flags, fail=False):
        proc = subprocess.run([binary, "build", "--network=none", "--platform", platform,
                               "-o", f"type=oci,dest={output}", *flags, ctx],
                              env=env, capture_output=True, timeout=150)
        assert proc.returncode == (2 if fail else 0), proc.stderr
        return proc.stderr

    def check(arch, contents):
        with tarfile.open(output) as image:
            entry, = json.load(image.extractfile("manifest.json"))
            config = json.load(image.extractfile(entry["Config"]))
            assert config["architecture"] == arch, config
            with tarfile.open(fileobj=image.extractfile(entry["Layers"][-1])) as layer:
                assert layer.extractfile("result").read() == contents

    recipe.write_text(f"""FROM --platform=$BUILDPLATFORM {base} AS builder
RUN echo ready >/marker
ARG BUILDPLATFORM
ARG TARGETPLATFORM
RUN test -f /marker && echo "$BUILDPLATFORM $TARGETPLATFORM" >/result
FROM builder AS inherited
FROM scratch
COPY --from=inherited /result /result
""")
    build("linux/amd64", "--target", "builder")
    assert build("linux/arm64").count(b"  cached") == 1
    check("arm64", b"linux/amd64 linux/arm64\n")
    for target in ("builder", "inherited"):
        assert build("linux/arm64", "--target", target).count(b"  cached") == 2
        check("amd64", b"linux/amd64 linux/arm64\n")

    recipe.write_text("""FROM --platform=linux/arm64 scratch AS foreign
RUN true
FROM scratch
""")
    assert b"RUN requires a native amd64 stage" in build("linux/amd64", "--target", "foreign", fail=True)
print("cross-platform stages passed")
