"""Compare local build + load from pinned linux/amd64 Docker Official Images."""
import argparse
import io
import json
import os
from pathlib import Path
import secrets
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

if not __debug__:
    sys.exit("enable assertions to check the images")

BASES = {
    "nginx:stable-alpine": "sha256:e34b30a4e3653605a212b827a52133b54fb40b187547e5899ecd5f0cbe5f9e90",
    "redis:7-alpine": "sha256:e4ee3e03ce8f75471f40937a7c6b2b0e500390b6812fcdf5cb32c01295ded446",
    "postgres:17-alpine": "sha256:a14efa697bb582f59212a4f2005ba9429e8d5d1211c0473420c5355b81413006",
    "node:22-alpine": "sha256:b68355f52e69a1401b0dfa53f8655f4fe906cf92729e6a5a4b25966de109c975",
    "python:3.13-slim": "sha256:e123d49d13f666b842ae2b925bf30703910481c67c89edc0a6b42e09d2b2168d",
    "ubuntu:24.04": "sha256:2cdbdced2e493da98397988c0b9d4da21e8d4e4294a9bda51ee17d2df95e246a",
    "alpine:3.22": "sha256:9db2934886712d877c932e07249c75a59e6ca27adfbccc05261987a17bef2d63",
    "busybox:1.37": "sha256:aa0fa572d0630601cc88d8f42cd617c4703cef2448bef4a1dbfdcd7c64c39e8a",
    "httpd:2.4-alpine": "sha256:2fa9a1c520a1ac027b0d1b7fa643adf1a0e379377707380edddecc5c00e02ac6",
    "caddy:2-alpine": "sha256:fc9cbc100585871d18d4e451cca7021785c90a7006087427ae5ceb3e4efe6424"
}
WEB = {
    "nginx": ("/usr/share/nginx/html/index.html", "nginx -t"),
    "httpd": ("/usr/local/apache2/htdocs/index.html", "httpd -t"),
    "caddy": ("/usr/share/caddy/index.html", "caddy version"),
}


def recipe(name):
    if name in WEB:
        path, check = WEB[name]
        return f"RUN {check}\nCOPY payload {path}\n"
    if name == "redis":
        return ('RUN redis-server --version\nCOPY payload /usr/local/etc/redis/bench.conf\n'
                'CMD ["redis-server","/usr/local/etc/redis/bench.conf"]\n')
    if name == "postgres":
        return "RUN postgres --version\nCOPY payload /docker-entrypoint-initdb.d/bench.sql\n"
    if name == "node":
        return 'WORKDIR /app\nCOPY payload main.js\nRUN node --check main.js\nCMD ["node","main.js"]\n'
    if name == "python":
        return 'WORKDIR /app\nCOPY payload main.py\nRUN python -m py_compile main.py\nCMD ["python","main.py"]\n'
    return 'COPY payload /test.sh\nRUN sh -n /test.sh\nCMD ["sh","/test.sh"]\n'


def payload(name, marker):
    if name in WEB:
        return marker + "\n"
    if name == "redis":
        return f'dbfilename {marker}.rdb\nsave ""\n'
    if name == "postgres":
        return f"CREATE TABLE proof AS SELECT '{marker}'::text AS value;\n"
    if name == "node":
        return f'console.log("{marker}")\n'
    if name == "python":
        return f'print("{marker}")\n'
    return f"echo {marker}\n"


def run(*args, timeout=300):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace")[-1800:])
    return result


def docker(*args):
    return run("docker", *args, timeout=40).stdout.decode().strip()


def smoke(name, image, marker):
    flags = ["--network=none", "--pull=never"]
    if name not in WEB and name not in ("postgres", "redis"):
        assert docker("run", "--rm", *flags, image) == marker
        return
    if name == "postgres":
        flags += ["-e", "POSTGRES_PASSWORD=" + secrets.token_hex(16)]
    cid = docker("run", "-d", *flags, image)
    try:
        if name in WEB:
            cmd, want = ["wget", "-T", "3", "-qO-", "http://127.0.0.1/"], marker
        elif name == "redis":
            cmd, want = ["redis-cli", "--raw", "config", "get", "dbfilename"], "dbfilename\n" + marker + ".rdb"
        else:
            cmd = ["psql", "-U", "postgres", "-Atc", "select value from proof"]
            want = marker
        # Retry only the readiness probe, outside the measurement.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            result = subprocess.run(["docker", "exec", cid, *cmd], capture_output=True, timeout=10)
            if result.returncode == 0 and result.stdout.decode().strip() == want:
                return
            if docker("inspect", "-f", "{{.State.Running}}", cid) != "true":
                break
            time.sleep(0.2)
        raise RuntimeError(f"{name} probe failed: {result.stdout!r} {result.stderr!r}")
    finally:
        docker("rm", "-fv", cid)


def check_payload(image, name, marker):
    paths = {"node": "/app/main.js", "python": "/app/main.py",
             "postgres": "/docker-entrypoint-initdb.d/bench.sql",
             "redis": "/usr/local/etc/redis/bench.conf"}
    path = WEB[name][0] if name in WEB else paths.get(name, "/test.sh")
    cid = docker("create", "--network=none", "--pull=never", image)
    try:
        data = run("docker", "cp", f"{cid}:{path}", "-").stdout
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            assert archive.extractfile(archive.next()).read() == payload(name, marker).encode()
    finally:
        docker("rm", "-v", cid)


def inspect(image):
    item, = json.loads(docker("image", "inspect", image))
    return item["Os"], item["Architecture"], item["RootFS"]["Layers"], item["Config"]


def benchmark(ref, ctx, index):
    name = ref.split(":")[0]
    ctx.mkdir()
    spec = f"FROM {ref}@{BASES[ref]}\n" + recipe(name)
    (ctx / "Dockerfile").write_text(spec)
    commands = {
        "docker": ["docker", "buildx", "build", "--builder", worker, "--load", "--provenance=false"],
        "bpack": [str(binary), "build"],
    }
    tags = {k: f"{prefix}:{name}-{k}" for k in commands}
    record = {"reference": ref, "digest": BASES[ref], "dockerfile": spec}
    try:
        previous = {}
        phases = [("warmup", 1)]
        if not args.fresh_only:
            phases += [("unchanged", 6), ("edited", 4)]
        phases.append(("fresh", 6))
        markers = {}
        for phase, rounds in phases:
            samples = []
            for i in range(rounds):
                if phase in ("warmup", "edited"):
                    marker = secrets.token_hex(8 + i) + phase
                    (ctx / "payload").write_text(payload(name, marker))
                    markers = dict.fromkeys(commands, marker)
                sample = {}
                order = list(commands)[::1 if (i + index) % 2 else -1]
                for k in order:
                    if phase == "fresh":
                        # Disjoint values, same length. No final-layer or local import
                        # reuse across either client, even with a shared content store.
                        markers[k] = secrets.token_hex(16 + i)
                        (ctx / "payload").write_text(payload(name, markers[k]))
                    command = commands[k] + ["--platform", "linux/amd64", "-t", tags[k], str(ctx)]
                    t = time.perf_counter_ns()
                    result = run(*command)
                    sample[k] = round((time.perf_counter_ns() - t) / 1e6, 2)
                    if k == "bpack":
                        assert b"BuildKit:" in result.stderr
                        sample["reused"] = b"Already loaded:" in result.stderr
                images = {k: inspect(t) for k, t in tags.items()}
                first, second = images.values()
                assert first[:2] == second[:2] == ("linux", "amd64")
                assert first[3] == second[3], (ref, phase, i, "runtime config mismatch")
                if phase == "fresh":
                    assert first[2] != second[2] and not sample["reused"]
                    for k, tag in tags.items():
                        check_payload(tag, name, markers[k])
                else:
                    assert first[2] == second[2], (ref, phase, i, "filesystem mismatch")
                for k, image in images.items():
                    if k in previous:
                        assert (image[2] == previous[k]) == (phase == "unchanged")
                    previous[k] = image[2]
                if i == rounds - 1 and phase != "warmup":
                    for k, tag in tags.items():
                        smoke(name, tag, markers[k])
                samples.append(sample)
            record[phase] = samples
            med = {k: statistics.median(s[k] for s in samples) for k in tags}
            print(ref, phase, med, round(med["docker"] / med["bpack"], 2), flush=True)
        return record
    finally:
        subprocess.run(["docker", "image", "rm", *tags.values()], capture_output=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("names", nargs="*", help="optional image names without tags")
    parser.add_argument("--fresh-only", action="store_true", help="only run warmup and independent edits")
    args = parser.parse_args()
    target = Path("target").resolve()
    binary = target / "bpack"
    prefix = "bpack-images-" + uuid.uuid4().hex[:10]
    worker = os.environ["BUILDX_BUILDER"]
    if not os.environ.get("BUILDKIT_HOST"):
        sys.exit("point BUILDKIT_HOST at the same worker as BUILDX_BUILDER")
    os.environ["TMPDIR"] = str(target)
    results = {}
    failed = []
    with tempfile.TemporaryDirectory(dir=target) as tmp:
        for index, ref in enumerate(BASES):
            name = ref.split(":")[0]
            if args.names and name not in args.names:
                continue
            try:
                results[name] = benchmark(ref, Path(tmp) / name, index)
                (target / f"images-{name}{'-fresh' if args.fresh_only else ''}.json").write_text(json.dumps(results[name], indent=2) + "\n")
            except Exception as e:
                print(ref, "FAILED", repr(e), flush=True)
                failed.append(ref)
    if failed or not results:
        sys.exit(f"failed: {failed}")
