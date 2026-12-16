"""Build the ten pinned Dockerfiles with bpack alone."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

root = Path(__file__).resolve().parents[2]
specs = json.loads((root / "benchmarks/oci-linux-amd64.json").read_text())["images"]
web = {"nginx": "usr/share/nginx/html/index.html", "httpd": "usr/local/apache2/htdocs/index.html",
       "caddy": "usr/share/caddy/index.html"}


def fixture(name, marker):
    if name in web:
        return web[name], marker + "\n"
    if name == "redis":
        return "usr/local/etc/redis/bench.conf", f'dbfilename {marker}.rdb\nsave ""\n'
    if name == "postgres":
        return "docker-entrypoint-initdb.d/bench.sql", f"CREATE TABLE proof AS SELECT '{marker}'::text AS value;\n"
    if name == "node":
        return "app/main.js", f'console.log("{marker}")\n'
    if name == "python":
        return "app/main.py", f'print("{marker}")\n'
    return "test.sh", f"echo {marker}\n"


def verify(archive, path, contents):
    with tarfile.open(archive) as outer:
        def blob(d):
            data = outer.extractfile("blobs/" + d["digest"].replace(":", "/")).read()
            assert len(data) == d["size"]
            assert "sha256:" + hashlib.sha256(data).hexdigest() == d["digest"]
            return data

        entry, = json.load(outer.extractfile("index.json"))["manifests"]
        manifest = json.loads(blob(entry))
        cfg = json.loads(blob(manifest["config"]))
        assert len(cfg["rootfs"]["diff_ids"]) == len(manifest["layers"])
        for desc in reversed(manifest["layers"]):
            with tarfile.open(fileobj=io.BytesIO(blob(desc))) as layer:
                if path in layer.getnames():
                    assert layer.extractfile(path).read() == contents.encode()
                    return
    raise AssertionError(f"missing {path}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("names", nargs="*")
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()
    if not __debug__:
        sys.exit("assertions required")
    output = root / "target/dockerfiles"
    failed = []
    for name in args.names or specs:
        ctx = output / name
        ctx.mkdir(parents=True, exist_ok=True)
        path, data = fixture(name, "bpack-proof")
        (ctx / "Dockerfile").write_text(specs[name]["dockerfile"])
        (ctx / "payload").write_text(data)
        result = output / f"{name}.tar"
        command = [root / "target/bpack", "build", "-t", f"bpack-dockerfile/{name}:proof",
                   "-o", f"type=oci,dest={result}"]
        if args.no_cache:
            command.append("--no-cache")
        proc = subprocess.run([*command, ctx], env={**os.environ, "PATH": "",
                              "BPACK_STORE": str(output / "images")}, capture_output=True, timeout=300)
        if proc.returncode:
            print(name, proc.stderr.decode()[-550:], flush=True)
            failed.append(name)
        else:
            verify(result, path, data)
            print(name, "passed", flush=True)
    if failed:
        sys.exit(f"failed: {failed}")


if __name__ == "__main__":
    main()
