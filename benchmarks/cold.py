"""Cold OCI exports: a disposable Docker builder and a fresh bpack store per pair."""
import argparse
import json
import os
from pathlib import Path
import platform
import secrets
import statistics
import subprocess
import tempfile

from standalone import BINARY, ROOT, fixture, inspect, sha, specs, timed


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=120).strip()


def pair(name, first):
    builder = "bpack-cold-" + secrets.token_hex(8)
    tag = f"bpack-cold:{name}"
    with tempfile.TemporaryDirectory(dir=ROOT / "target") as tmp:
        folder = Path(tmp)
        store = folder / "store"
        context = folder / "context"
        context.mkdir()
        marker = secrets.token_hex(20)
        (context / "Dockerfile").write_text(specs[name]["dockerfile"])
        (context / "payload").write_text(fixture(name, marker)[1])
        layouts = {"docker": folder / "docker", "bpack": store / "docker.io/library" / tag}
        commands = {
            "docker": ["docker", "buildx", "build", "--builder", builder, "--provenance=false",
                       "--output", f"type=oci,tar=false,dest={layouts['docker']}"],
            "bpack": ["unshare", "--map-auto", "--map-root-user", "-m", "sh", "-ec",
                      'mount -t tmpfs tmpfs /run; test ! -S /var/run/docker.sock; PATH="" exec "$@"',
                      "bench", str(BINARY), "build"],
        }
        env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_EXPORTER_OTLP_")}
        env.update(BPACK_STORE=str(store), TMPDIR=tmp, OTEL_TRACES_EXPORTER="none")
        docker("buildx", "create", "--driver", "docker-container", "--name", builder)
        try:
            # Bootstrap outside the timer. No application image or stage cache yet.
            details = docker("buildx", "inspect", "--bootstrap", builder)
            version = next(x.split()[-1] for x in details.splitlines() if "BuildKit version:" in x)
            du = docker("buildx", "du", "--builder", builder)
            if du.splitlines()[-1].split()[-1] != "0B" or store.exists():
                raise RuntimeError(f"expected empty caches: {du}")
            sample = {"first": first, "worker": version, "initial_cache": du.splitlines()[-1].split()[-1]}
            for key in (first, "docker" if first == "bpack" else "bpack"):
                args = commands[key] + ["--pull", "--no-cache", "--platform", "linux/amd64",
                                        "-t", tag, str(context)]
                sample[key], hit = timed(args, env)
                if hit:
                    raise RuntimeError("unexpected RUN cache hit")
            a, b = (inspect(layouts[k], tag, name, marker) for k in commands)
            if a != b:
                raise ValueError((name, a, b))
            return sample
        finally:
            try:
                docker("buildx", "rm", "--force", builder)
            finally:
                subprocess.run(["unshare", "--map-auto", "--map-root-user", "rm", "-rf", "--",
                                str(store)], check=True)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("enable assertions to check the images")
    parser = argparse.ArgumentParser()
    parser.add_argument("names", nargs="*", default=["caddy", "redis", "nginx", "postgres", "httpd"])
    parser.add_argument("--rounds", type=int, default=6)
    args = parser.parse_args()
    if args.rounds < 2 or args.rounds % 2:
        parser.error("use an even number of rounds >= 2")
    out = ROOT / "target/standalone-cold.json"
    rows = {name: {"reference": specs[name]["reference"], "digest": specs[name]["digest"],
                   "dockerfile": specs[name]["dockerfile"], "samples_ms": []} for name in args.names}
    report = dict(binary=sha(BINARY.read_bytes()), kernel=platform.release(),
                  docker=docker("version", "--format", "{{.Server.Version}}"),
                  buildx=docker("buildx", "version"), images=rows)
    for i in range(args.rounds):
        for j, name in enumerate(rows):
            sample = pair(name, ("docker", "bpack")[(i+j) % 2])
            rows[name]["samples_ms"].append(sample)
            print(i+1, name, sample, flush=True)
            out.write_text(json.dumps(report, indent=2) + "\n")
    for name, row in rows.items():
        d, b = (statistics.median(s[k] for s in row["samples_ms"]) for k in ("docker", "bpack"))
        print(f"{name}: Docker {d:.1f} ms, bpack {b:.1f} ms, {d/b:.2f}x")
