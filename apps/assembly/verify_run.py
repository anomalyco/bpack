"""Optional integration: HTTPS registry, rootless RUN, stage cache and local bases."""
import io
import json
import os
from pathlib import Path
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
    env = {"PATH": "", "HOME": str(root), "BPACK_STORE": str(root / "images")}
    recipe = ctx / "Dockerfile"
    output = root / "result.tar"

    def build(*options, fail=False):
        proc = subprocess.run([binary, "build", *options, ctx], env=env,
                              capture_output=True, timeout=150)
        assert (proc.returncode == 2 if fail else proc.returncode == 0), proc.stderr
        return proc.stderr

    def result():
        with tarfile.open(output) as image:
            legacy, = json.load(image.extractfile("manifest.json"))
            config = json.load(image.extractfile(legacy["Config"]))["config"]
            assert config["Entrypoint"] == ["/app/entry"]
            assert config["Labels"] == {"purpose": "test"}
            assert config["ExposedPorts"] == {"8080/tcp": {}}
            layer, = legacy["Layers"]
            with tarfile.open(fileobj=io.BytesIO(image.extractfile(layer).read())) as tree:
                assert tree.getmember("app/entry").mode == 0o755
                return tree.extractfile("app/entry").read()

    recipe.write_text(f"FROM {base}\nENV DEFAULT=base\n")
    build("-t", "local-base")
    recipe.write_text("""ARG BASE=local-base
FROM ${BASE} AS compiler
ARG MESSAGE
WORKDIR /src
COPY . .
RUN test ! -e ignored/file && test -f ignored/keep && test ! -e nested/temp.txt && \\
    mkdir /out && echo "$DEFAULT:$MESSAGE:$(cat input)" >/out/entry
RUN ["sh","-c","rm input && test -f /out/entry"]
FROM scratch
COPY --chmod=0755 --from=compiler /out/ /app/
LABEL purpose=test
EXPOSE 8080
ENTRYPOINT ["/app/entry"]
""")
    (ctx / "ignored").mkdir()
    (ctx / "ignored/keep").touch()
    (ctx / "ignored/file").touch()
    (ctx / "nested").mkdir()
    (ctx / "nested/temp.txt").touch()
    (ctx / ".dockerignore").write_text("ignored\n!ignored/keep\n**/temp.txt\n")
    src = ctx / "input"
    src.write_text("one")
    flags = ["-t", "test", "--network=none", "-o", f"type=oci,dest={output}"]
    first = [*flags, "--build-arg", "MESSAGE=a"]
    build(*first)
    assert result() == b"base:a:one\n"
    assert build(*first).count(b"  cached") == 2
    assert result() == b"base:a:one\n"
    assert b"  cached" not in build(*first, "--no-cache")
    build(*flags, "--build-arg", "MESSAGE=b")
    assert result() == b"base:b:one\n"
    stamp = src.stat().st_mtime_ns
    src.write_text("two")
    os.utime(src, ns=(stamp, stamp))
    build(*first)
    assert result() == b"base:a:two\n"
    build(*first, "--target", "compiler")
    with tarfile.open(output) as archive:
        entry, = json.load(archive.extractfile("manifest.json"))
        with tarfile.open(fileobj=archive.extractfile(entry["Layers"][-1])) as layer:
            assert "src/.wh.input" in layer.getnames()

    recipe.write_text("FROM local-base\nRUN echo changed >/etc/alpine-release\n")
    build(*flags, "--no-cache")
    with tarfile.open(output) as archive:
        entry, = json.load(archive.extractfile("manifest.json"))
        with tarfile.open(fileobj=archive.extractfile(entry["Layers"][-1])) as layer:
            assert layer.extractfile("etc/alpine-release").read() == b"changed\n"
    previous = output.read_bytes()
    # A comma in the store path forces plain extraction instead of OverlayFS.
    env["BPACK_STORE"] = str(Path(env["BPACK_STORE"]).rename(root / "images,plain"))
    build(*flags, "--no-cache")
    assert output.read_bytes() == previous

    recipe.write_text("FROM local-base\nRUN exit 17\n")
    assert b"exit status 17" in build(*first, fail=True)
    assert output.read_bytes() == previous
print("standalone Dockerfile integration passed")
