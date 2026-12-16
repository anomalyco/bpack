"""End-to-end local build + load comparison. See README for builder setup."""
import io
import json
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

if not __debug__:
    sys.exit("enable assertions to validate the outputs")

target = Path("target").resolve()
binary = target / "bpack"
prefix = "bpack-perf-" + uuid.uuid4().hex[:12]
worker = os.environ["BUILDX_BUILDER"]
os.environ["TMPDIR"] = str(target)
report = {}


def run(*args, stdin=None):
    result = subprocess.run(args, input=stdin, capture_output=True, timeout=300)
    if result.returncode:
        sys.exit(result.stderr.decode(errors="replace"))
    return result


def read_image(tag, path):
    cid = run("docker", "create", tag, "/hello").stdout.strip().decode()
    try:
        data = run("docker", "cp", f"{cid}:{path}", "-").stdout
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            return tar.extractfile(tar.next()).read()
    finally:
        run("docker", "rm", cid)


def verify(tag, case, edit):
    info, = json.loads(run("docker", "image", "inspect", tag).stdout)
    config = info["Config"]
    if case == "multi":
        assert read_image(tag, "/hello") == b"works\n"
    elif edit:
        assert read_image(tag, "/app/0/0") == edit
    else:
        expected = {"small": "built", "run": "runtime-test", "uncached": "runtime-test"}
        args = [] if case in expected else ["ok"]
        out = run("docker", "run", "--rm", "--pull=never", "--network=none", tag, *args)
        assert out.stdout.decode().strip() == expected.get(case, "ok")
    return {key: config.get(key) or None for key in ("Entrypoint", "Cmd", "User", "Env", "WorkingDir")}


def bench(case, context, *extra):
    native = case in ("small", "large", "many", "edit")
    docker = ["docker", "build", "--builder", "default"] if native else [
        "docker", "buildx", "build", "--builder", worker, "--load", "--provenance=false"
    ]
    commands = {"docker": docker, "bpack": [str(binary), "build"]}
    tags = {key: f"{prefix}:{key}-{case}" for key in commands}
    samples = []
    try:
        for i in range(7):
            edit = None
            if case == "edit":
                edit = os.urandom(257 + i)
                (context / "files/0/0").write_bytes(edit)
            sample = {}
            for key in list(commands)[::1 if i % 2 else -1]:
                args = [*commands[key], "-t", tags[key], *extra, str(context)]
                start = time.perf_counter_ns()
                result = run(*args)
                sample[key] = round((time.perf_counter_ns() - start) / 1e6, 2)
                if key == "bpack":
                    assert (b"Blood:" in result.stderr) == native, result.stderr[:160]
            first, second = [verify(tag, case, edit) for tag in tags.values()]
            assert first == second, (first, second)
            samples.append(sample)
        medians = {k: statistics.median(s[k] for s in samples[1:]) for k in tags}
        report[case] = {"warmup": samples[0], "samples_ms": samples[1:], "medians_ms": medians}
        print(case, medians, flush=True)
        (target / "cli-perf.json").write_text(json.dumps(report, indent=2) + "\n")
    finally:
        subprocess.run(["docker", "image", "rm", *tags.values()], capture_output=True)


with tempfile.TemporaryDirectory(dir=target) as tmp:
    root = Path(tmp)
    src = b"#include <stdio.h>\nint main(int n,char **a){return n==2 ? puts(a[1])<0 : 1;}\n"
    run("cc", "-static", "-x", "c", "-", "-o", str(root / "hello"), stdin=src)
    hello = (root / "hello").read_bytes()
    for name in ("small", "run", "multi", "large", "many"):
        context = root / name
        context.mkdir()
        spec = context / "Dockerfile"
        if name in ("small", "run"):
            (context / "hello").write_bytes(hello)
            (context / "hello").chmod(0o755)
            if name == "small":
                spec.write_text('FROM scratch\nCOPY hello /app/\nWORKDIR /app\nENV TEXT=hello\n'
                                'ENTRYPOINT ["/app/hello"]\nCMD ["built"]\n')
            else:
                spec.write_text('FROM scratch\nCOPY hello /hello\nRUN ["/hello", "run-test"]\n'
                                'ENTRYPOINT ["/hello"]\nCMD ["runtime-test"]\n')
        elif name == "multi":
            (context / "excluded").touch()
            (context / ".dockerignore").write_text("excluded\n")
            spec.write_text('FROM alpine:3.22 AS builder\nARG MESSAGE\nCOPY . /src/\n'
                            'RUN test ! -e /src/excluded && echo "$MESSAGE" > /hello\n'
                            'FROM scratch AS result\nCOPY --from=builder /hello /hello\n')
            bench(name, context, "--build-arg", "MESSAGE=works", "--target", "result")
            continue
        else:
            spec.write_text('FROM scratch\nCOPY files /app\nENTRYPOINT ["/app/hello"]\n')
            files = context / "files"
            files.mkdir()
            (files / "hello").write_bytes(hello)
            (files / "hello").chmod(0o755)
            if name == "large":
                rng = random.Random(1)
                for i in range(16):
                    (files / str(i)).write_bytes(rng.randbytes(8 * 1024 * 1024))
            else:
                for i in range(20000):
                    path = files / str(i // 200) / str(i)
                    if i % 200 == 0:
                        path.parent.mkdir()
                    path.write_bytes(i.to_bytes(4, "little") * 64)
        bench(name, context)
        if name == "run":
            bench("uncached", context, "--no-cache")
        if name == "many":
            bench("edit", context)
