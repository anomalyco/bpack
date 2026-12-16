"""Rootless, paired no-cache builds with fresh and pre-pulled base images."""
import argparse
import itertools
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import statistics
import subprocess
import tempfile

from standalone import ROOT, BINARY, fixture, inspect, sha, specs, timed

NAMES = ["caddy", "redis", "nginx", "postgres", "httpd"]
ORDER = list(itertools.permutations(["bpack", "podman_local", "podman_oci"]))


def pod_env(folder):
    env = {**os.environ, "HOME": str(folder), "TMPDIR": str(folder)}
    for key in ("CONTAINERS_STORAGE_CONF", "CONTAINER_HOST", "CONTAINER_CONNECTION",
                "REGISTRY_AUTH_FILE", "CONTAINERS_CONF"):
        env.pop(key, None)
    for name in ("CONFIG", "CACHE", "DATA", "RUNTIME"):
        path = folder / name.lower()
        path.mkdir(mode=0o700, parents=True)
        env["XDG_" + name + ("_DIR" if name == "RUNTIME" else "_HOME")] = str(path)
    policy = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "containers/policy.json"
    if policy.exists():
        dest = folder / "config/containers"
        dest.mkdir()
        shutil.copyfile(policy, dest / "policy.json")
    return env


def pod(env, *args):
    r = subprocess.run(["podman", *args], env=env, capture_output=True, timeout=90)
    if r.returncode:
        raise RuntimeError(r.stderr.decode()[-1200:])
    return r.stdout


def check_local(env, tag, name, marker):
    image, = json.loads(pod(env, "image", "inspect", tag))
    assert image["Os"] == "linux" and image["Architecture"] == "amd64"
    path, expected = fixture(name, marker)
    data = pod(env, "unshare", "sh", "-ec",
               'root=$(podman image mount "$1"); cat "$root/$2"; podman image unmount "$1" >/dev/null',
               "check", tag, path)
    assert data == expected.encode()
    return image["Config"]


def config(c):
    # Normalize empty values and compare all runtime fields used by these fixtures.
    return {k: c.get(k) or None for k in ("Entrypoint", "Cmd", "Env", "WorkingDir", "User",
                                         "ExposedPorts", "Volumes", "StopSignal", "Labels")}


def pair(name, order, folder):
    context = folder / "ctx"
    context.mkdir()
    spec = specs[name]["dockerfile"].replace("FROM ", "FROM docker.io/library/", 1)
    (context / "Dockerfile").write_text(spec)
    tag = "bpack-comparison:" + name
    layout = folder / "oci"
    store = folder / "store"
    envs = {"bpack": {**os.environ, "BPACK_STORE": str(store), "TMPDIR": str(folder)},
            "podman_local": pod_env(folder / "p"), "podman_oci": pod_env(folder / "q")}
    results = {}
    isolated = []
    try:
        for key in ("podman_local", "podman_oci"):
            # Initialize the engine outside timing, and confirm graph storage is isolated.
            info = json.loads(pod(envs[key], "info", "--format", "json"))
            graph = Path(info["store"]["graphRoot"])
            assert graph.resolve().is_relative_to(Path(envs[key]["HOME"]).resolve())
            assert info["host"]["security"]["rootless"]
            assert not pod(envs[key], "images", "-aq").strip()
            isolated.append(key)
            results["storage"] = info["store"]["graphDriverName"]
            results["runtime"] = info["host"]["ociRuntime"]["name"]
        assert not store.exists()
        for phase in ("empty", "prepulled"):
            marker = secrets.token_hex(20)
            (context / "payload").write_text(fixture(name, marker)[1])
            times = {}
            for key in order:
                if key == "bpack":
                    cmd = ["unshare", "--map-auto", "--map-root-user", "-m", "sh", "-ec",
                           'mount -t tmpfs tmpfs /run; test ! -S /var/run/docker.sock; PATH="" exec "$@"',
                           "bench", str(BINARY), "build"]
                    if phase == "empty":
                        cmd.append("--pull")
                    target = tag
                else:
                    cmd = ["podman", "build", "--identity-label=false", "--format", "oci",
                           "--pull=always" if phase == "empty" else "--pull=never"]
                    target = "localhost/" + tag if key == "podman_local" else f"oci:{layout}:{name}"
                cmd += ["--no-cache", "--network=none", "--platform", "linux/amd64", "-t", target, str(context)]
                times[key], hit = timed(cmd, envs[key])
                assert not hit
            bpack = inspect(store / "docker.io/library" / tag, tag, name, marker)
            local = check_local(envs["podman_local"], "localhost/" + tag, name, marker)
            exported = inspect(layout, tag, name, marker, podman_ref=name)
            assert config(bpack) == config(local) == config(exported), (bpack, local, exported)
            results[phase] = times
    finally:
        for key in isolated:
            subprocess.run(["podman", "system", "migrate"], env=envs[key], capture_output=True, timeout=60)
        # Containers and extracted layers may have subordinate-ID ownership.
        subprocess.run(["unshare", "--map-auto", "--map-root-user", "rm", "-rf", "--",
                        str(folder / "p"), str(folder / "q"), str(store)], check=True)
    return results


if __name__ == "__main__":
    if not __debug__:
        sys.exit("assertions required")
    parser = argparse.ArgumentParser()
    parser.add_argument("names", nargs="*", default=NAMES)
    parser.add_argument("--apache-control", action="store_true", help="set ServerName for both builders to avoid the offline hostname timeout")
    args = parser.parse_args()
    if args.apache_control:
        args.names = ["httpd"]
        specs["httpd"]["dockerfile"] = specs["httpd"]["dockerfile"].replace("httpd -t", 'httpd -t -C "ServerName localhost"')
    rows = {n: {"dockerfile": specs[n]["dockerfile"].replace("FROM ", "FROM docker.io/library/", 1),
                "samples_ms": []} for n in args.names}
    report = dict(binary=sha(BINARY.read_bytes()), kernel=platform.release(),
                  podman=subprocess.check_output(["podman", "--version"], text=True).strip(), images=rows)
    output = ROOT / "target" / ("podman-apache-control.json" if args.apache_control else "podman-results.json")
    for i in range(6):
        for j, name in enumerate(rows):
            with tempfile.TemporaryDirectory(dir=ROOT / "target") as tmp:
                sample = pair(name, ORDER[(i + j) % 6], Path(tmp))
            print(name, i+1, sample, flush=True)
            rows[name]["samples_ms"].append(sample)
            output.write_text(json.dumps(report, indent=2) + "\n")
    for name, row in rows.items():
        for phase in ("empty", "prepulled"):
            print(name, phase, {k: statistics.median(s[phase][k] for s in row["samples_ms"]) for k in ORDER[0]})
