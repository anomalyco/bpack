"""Compare standalone bpack with Docker Buildx; no shared builder or output store."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import secrets
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/assembly"))
from verify_images import fixture, specs

BINARY = ROOT / "target/bpack"
PHASES = ("warmup", "unchanged", "edit", "no_cache")


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def inspect(folder, tag, name, marker, podman_ref=None):
    def read(desc):
        alg, digest = desc["digest"].split(":")
        assert alg == "sha256" and len(digest) == 64 and digest.isalnum()
        data = (folder / "blobs" / alg / digest).read_bytes()
        assert len(data) == desc["size"] and sha(data) == desc["digest"]
        return data

    assert json.loads((folder / "oci-layout").read_text())["imageLayoutVersion"] == "1.0.0"
    entries = json.loads((folder / "index.json").read_text())["manifests"]
    if podman_ref is None:
        entry, = entries
        assert entry["annotations"]["io.containerd.image.name"] == "docker.io/library/" + tag
    else:
        entry, = [d for d in entries if d.get("annotations", {}).get("org.opencontainers.image.ref.name") == podman_ref]
    manifest = json.loads(read(entry))
    cfg = json.loads(read(manifest["config"]))
    assert (cfg["os"], cfg["architecture"]) == ("linux", "amd64")
    assert len(manifest["layers"]) == len(cfg["rootfs"]["diff_ids"])
    path, contents = fixture(name, marker)
    seen = False
    for layer in reversed(manifest["layers"]):
        data = read(layer)
        if not seen:
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                try:
                    member = tar.getmember(path)
                except KeyError:
                    continue
                assert tar.extractfile(member).read() == contents.encode()
                seen = True
    assert seen, (name, path)
    runtime = cfg["config"]
    runtime.pop("ArgsEscaped", None)  # legacy Windows-only flag
    for field in ("Entrypoint", "Cmd"):
        runtime.setdefault(field, [])
    return runtime


def timed(command, env):
    start = time.perf_counter_ns()
    proc = subprocess.run(command, env=env, capture_output=True, timeout=300)
    elapsed = round((time.perf_counter_ns() - start) / 1e6, 3)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode(errors="replace")[-1500:])
    return elapsed, b"  cached\n" in proc.stderr


def bench(name, folder, index, rounds, builder):
    spec = specs[name]
    tag = "bpack-comparison:" + name
    ctx = folder / "context"
    ctx.mkdir(parents=True)
    (ctx / "Dockerfile").write_text(spec["dockerfile"])
    layouts = {"docker": folder / "docker", "bpack": folder / "store/docker.io/library" / tag}
    commands = {
        "docker": ["docker", "buildx", "build", "--builder", builder, "--provenance=false",
                   "--output", f"type=oci,tar=false,dest={layouts['docker']}"],
        # Charge namespace setup to bpack. No helper executable available on its PATH.
        "bpack": ["unshare", "--map-auto", "--map-root-user", "-m", "sh", "-ec",
                  'mount -t tmpfs tmpfs /run; test ! -S /var/run/docker.sock; PATH="" exec "$@"',
                  "bench", str(BINARY), "build"],
    }
    env = {**os.environ, "BPACK_STORE": str(folder / "store"),
           "TMPDIR": str(folder), "OTEL_TRACES_EXPORTER": "none"}
    for key in list(env):
        if key.startswith("OTEL_EXPORTER_OTLP_"):
            del env[key]
    row = {"reference": spec["reference"], "digest": spec["digest"], "dockerfile": spec["dockerfile"]}
    for phase in PHASES:
        samples = []
        flags = ["--no-cache"] if phase == "no_cache" else []
        for i in range(1 if phase == "warmup" else rounds):
            # Both clients get exactly the same bytes. Each has its own build
            # cache. Vary size as well as content so stat caches see every edit.
            if phase != "unchanged":
                marker = phase + secrets.token_hex(16 + i)
                (ctx / "payload").write_text(fixture(name, marker)[1])
            order = list(commands)[::1 if (index + i) % 2 else -1]
            sample = {"first": order[0]}
            for k in order:
                command = commands[k] + flags + ["--platform", "linux/amd64", "-t", tag, str(ctx)]
                sample[k], cached = timed(command, env)
                if k == "bpack":
                    sample["run_cached"] = cached
                    if phase == "no_cache":
                        assert not cached
            configs = [inspect(layouts[k], tag, name, marker) for k in commands]
            assert configs[0] == configs[1], (name, configs[0], configs[1])
            samples.append(sample)
        row[phase] = samples
        d, b = (statistics.median(s[k] for s in samples) for k in commands)
        print(f"{name:10} {phase:10} Docker {d:8.1f} bpack {b:8.1f} ms  {d/b:.2f}x", flush=True)
    return row


if __name__ == "__main__":
    if not __debug__:
        sys.exit("assertions required")
    parser = argparse.ArgumentParser()
    parser.add_argument("names", nargs="*")
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--builder", default="default")
    args = parser.parse_args()
    if args.rounds < 2 or args.rounds % 2:
        parser.error("use an even number of rounds >= 2")
    meta = dict(binary=sha(BINARY.read_bytes()), kernel=platform.release(), builder=args.builder,
                docker=subprocess.check_output(["docker", "version", "--format", "{{.Server.Version}}"], text=True).strip(),
                buildx=subprocess.check_output(["docker", "buildx", "version"], text=True).strip())
    failed = []
    for name in args.names or specs:
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "target") as tmp:
                try:
                    result = bench(name, Path(tmp), list(specs).index(name), args.rounds, args.builder)
                finally:
                    # Cached base directories can belong to subordinate IDs.
                    subprocess.run(["unshare", "--map-auto", "--map-root-user", "rm", "-rf", "--",
                                    str(Path(tmp) / "store")], check=True)
            (ROOT / f"target/standalone-{name}.json").write_text(json.dumps({**meta, **result}, indent=2) + "\n")
        except Exception as exc:
            print(name, "FAILED", exc, flush=True)
            failed.append(name)
    if failed:
        sys.exit(f"failed: {failed}")
