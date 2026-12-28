"""Linux RUN mount integration. Optional second argument: a local Alpine OCI layout."""
from concurrent.futures import ThreadPoolExecutor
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

    def recipe(body):
        (ctx / "Dockerfile").write_text(f"FROM {base}\n{body}\n")

    def build(name="result", *options, fail=False):
        output = root / f"{name}.tar"
        proc = subprocess.run([binary, "build", "--network=none", "-t", name, *options,
                               "-o", f"type=oci,dest={output}", ctx],
                              env=env, capture_output=True, timeout=150)
        assert proc.returncode == (2 if fail else 0), proc.stderr
        return proc.stderr

    def result(name="result"):
        with tarfile.open(root / f"{name}.tar") as archive:
            entry, = json.load(archive.extractfile("manifest.json"))
            with tarfile.open(fileobj=archive.extractfile(entry["Layers"][-1])) as layer:
                assert layer.getnames() == ["result"], layer.getnames()
                return layer.extractfile("result").read()

    step = "RUN --mount=type=cache,id=one,target=/new/cache echo x >>/new/cache/log && cat /new/cache/log >/result"
    recipe(step)
    build()
    assert result() == b"x\n"
    assert b"  cached" in build()
    build("result", "--no-cache")
    assert result() == b"x\nx\n"
    recipe(step.replace("id=one", "id=two"))
    assert b"  cached" not in build()
    assert result() == b"x\n"

    recipe("""RUN mkdir /existing && echo original >/existing/value
RUN --mount=type=cache,id=one,target=/existing --mount=type=cache,target=/second test ! -e /existing/value && cp /existing/log /second/log
RUN test "$(cat /existing/value)" = original && test ! -e /second
RUN --mount=type=cache,target=/second cat /second/log >/result""")
    build()
    assert result() == b"x\nx\n"

    recipe("""RUN --mount=type=cache,id=counter,target=/count,sharing=locked n=$(cat /count/n || echo 0); sleep 0.3; echo $((n+1)) >/count/n && cp /count/n /result""")
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda name: build(name, "--no-cache"), ("first", "second")))
    assert sorted(map(result, ("first", "second"))) == [b"1\n", b"2\n"]

    inputs = ctx / "vendor" / "tools"
    inputs.mkdir(parents=True)
    (ctx / ".dockerignore").write_text("vendor/tools/ignored\n")
    (inputs / "ignored").write_text("hidden")
    (inputs / "value").write_text("one")
    bind = "--mount=type=bind,source=vendor/tools,target=/new/tools"
    recipe(f"RUN {bind} test ! -e /new/tools/ignored && ! touch /new/tools/extra && cat /new/tools/value >/result")
    build()
    assert result() == b"one"
    assert not (inputs / "extra").exists()
    (inputs / "ignored").write_text("still hidden")
    assert b"  cached" in build()
    (inputs / "value").write_text("two")
    assert b"  cached" not in build()
    assert result() == b"two"

    (inputs / "value").chmod(0o755)
    assert b"  cached" not in build()
    recipe("RUN --mount=target=/src test -x /src/vendor/tools/value && cat /src/vendor/tools/value >/result")
    build()
    assert result() == b"two"

    recipe(f"""RUN mkdir /existing && echo original >/existing/value
RUN --mount=type=bind,src=vendor/tools,dst=/existing,ro --mount=type=cache,target=/out cp /existing/value /out/value
RUN --mount=type=cache,target=/out test "$(cat /existing/value)" = original && cat /out/value >/result""")
    build()
    assert result() == b"two"

    (ctx / "link").symlink_to(inputs)
    for spec in ("source=../outside", "source=/tmp", "source=link", "source=vendor/tools/value",
                 "source=missing", "rw", "from=builder", "id=cache", "sharing=locked",
                 "source=vendor,src=tools", "source=. --mount=type=cache,target=/data/sub"):
        recipe(f"RUN --mount=type=bind,target=/data,{spec} true")
        build(fail=True)

    for spec in ("id=x", "target=/", "target=/../bad", "target=/dev/x",
                 "target=/x,sharing=unknown", "target=/x --mount=type=cache,target=/x/y"):
        recipe(f"RUN --mount=type=cache,{spec} true")
        build(fail=True)
    recipe("RUN ln -s /tmp /alias\nRUN --mount=type=cache,target=/alias/sub true")
    assert b"invalid RUN mount point" in build(fail=True)
print("RUN mounts passed")
