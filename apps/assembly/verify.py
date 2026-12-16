"""Run with python3 apps/assembly/verify.py target/bpack. No daemon required."""
import hashlib
import io
import os
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile


if not __debug__:
    sys.exit("verification requires Python assertions; disable -O")


def build(*args, error=0):
    result = subprocess.run([sys.argv[1], "-t", "example:ci", *args], capture_output=True, timeout=10)
    assert result.returncode == error, result.stderr
    if error:
        assert result.stderr and not result.stdout
    return result.stdout


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    binary = root / "run"
    binary.write_bytes(b"\0executable")
    binary.chmod(0o755)
    (root / "link").symlink_to("run")
    (root / "absolute").symlink_to("/app/run")
    (root / "empty").mkdir()
    (root / "empty").chmod(0o1777)
    args = ["--copy", f"{root}:/app", "--entrypoint", "/app/run",
            "--env", 'TEXT=a"b', "--workdir", "/app", "--", "héllo"]
    archive = build(*args)
    os.utime(binary, (1000000000, 1000000000))
    assert archive == build(*args)
    with tarfile.open(fileobj=io.BytesIO(archive)) as image:
        def read(name):
            return image.extractfile(name).read()

        def blob(desc):
            algo, digest = desc["digest"].split(":")
            body = read(f"blobs/{algo}/{digest}")
            assert len(body) == desc["size"]
            assert algo == "sha256" and hashlib.sha256(body).hexdigest() == digest
            return body

        index = json.loads(read("index.json"))
        manifest = json.loads(blob(index["manifests"][0]))
        config = json.loads(blob(manifest["config"]))
        layer, = manifest["layers"]
        assert config["rootfs"]["diff_ids"] == [layer["digest"]]
        assert config["config"] == dict(Env=["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", 'TEXT=a"b'], Entrypoint=["/app/run"],
                                        Cmd=["héllo"], WorkingDir="/app")
        legacy, = json.loads(read("manifest.json"))
        assert legacy["RepoTags"] == ["docker.io/library/example:ci"]
        assert read(legacy["Layers"][0]) == blob(layer)
        with tarfile.open(fileobj=io.BytesIO(blob(layer))) as tree:
            assert tree.getmember("app/run").mode == 0o755
            assert tree.extractfile("app/run").read() == binary.read_bytes()
            assert tree.getmember("app/link").linkname == "run"
            assert tree.getmember("app/absolute").linkname == "/app/run"
            assert tree.getmember("app/empty").mode == 0o1777
            assert tree.getmember("app/empty").isdir()
    for dst in ("../escape", "a/.wh.hidden", "a//b"):
        build("--copy", f"{root}:/{dst}", error=2)
    build("--copy", f"{root}:/app", "--copy", f"{binary}:/app/run", error=2)
    build("--copy", f"{root}/missing:/bad", error=1)

    # Explicit sources follow symlinks, members preserve them. Missing parents
    # and workdirs must appear even if no file has ever been written there.
    root.chmod(0o710)
    os.link(binary, root / "twin")
    os.setxattr(binary, "user.proof", b"a\0b")
    (root / ".hidden").write_text("hidden")
    (root / ("é" * 90)).write_text("unicode")
    (root / "a\\b").write_text("backslash")
    data = build("--copy", f"{root}:/a/app", "--copy", f"{root}/link:/z/run",
                 "--owner", "/z/run=7:42", "--workdir", "/a/b/c", "--arch", "arm64",
                 "--env", "PATH=/z", "--env", "PATH=/a")
    with tarfile.open(fileobj=io.BytesIO(data)) as image:
        record, = json.load(image.extractfile("manifest.json"))
        cfg = json.load(image.extractfile(record["Config"]))
        assert cfg["architecture"] == "arm64"
        assert cfg["config"]["Env"] == ["PATH=/a"]
        with tarfile.open(fileobj=image.extractfile(record["Layers"][0])) as layer:
            for name in ("a", "a/app", "a/b", "a/b/c", "z"):
                item = layer.getmember(name)
                assert item.isdir() and item.mode == 0o755
            assert layer.getmember("a/app/twin").islnk()
            assert layer.getmember("a/app/twin").linkname == "a/app/run"
            assert layer.getmember("a/app/link").issym()
            assert layer.getmember("a/app/run").pax_headers["SCHILY.xattr.user.proof"] == "a\0b"
            copied = layer.getmember("z/run")
            assert copied.isfile() and (copied.uid, copied.gid) == (7, 42)
            assert layer.extractfile(copied).read() == binary.read_bytes()
            for name in (".hidden", "é" * 90, "a\\b"):
                assert layer.extractfile("a/app/" + name).read() == (root / name).read_bytes()

    for tag in ("bad tag:ci", "bad//name:ci", "UPPER:ci", "demo:-bad", "a/:ci",
                "app:bad:tag", "app:" + "x" * 129, "host:port/repo:tag"):
        build("-t", tag, *args, error=2)
    for tag, expected in (("Reg/app:ci", "Reg/app:ci"),
                          ("index.docker.io/demo:ci", "docker.io/library/demo:ci"),
                          ("localhost:5000/org/app:ci", "localhost:5000/org/app:ci")):
        with tarfile.open(fileobj=io.BytesIO(build("-t", tag, *args))) as image:
            assert json.load(image.extractfile("manifest.json"))[0]["RepoTags"] == [expected]
    build("--copy", f"{root}:/app", "--workdir", "/app/link/child", error=2)
    build("--copy", f"{root}:/app", "--owner", "/missing=1:2", error=2)
    (root / ".wh.hidden").touch()
    build(*args, error=2)

# Dockerfile mode: do not let a Docker/BuildKit dependency hide a native failure.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    context = root / "ctx"
    context.mkdir()
    (context / "server").write_bytes(b"app")
    spec = context / "Dockerfile"
    spec.write_text("""FROM scratch
WORKDIR /app
COPY server ./
ENV RELEASE=1
ENTRYPOINT ["/app/server"]
CMD ["a b", "c"]
""")
    def cli(*args, error=0):
        result = subprocess.run([sys.argv[1], "build", "--native", "-t", "example:ci", *args, str(context)],
                                env={"PATH": ""}, capture_output=True, timeout=10)
        assert result.returncode == error, result.stderr
        return result.stdout

    output = root / "archive.tar"
    native = cli("-o", "type=oci,dest=-")
    assert native == build("--copy", f"{context}/server:/app/server",
                           "--entrypoint", "/app/server", "--env", "RELEASE=1",
                           "--workdir", "/app", "--", "a b", "c")
    cli(f"--output=type=oci,dest={output}")
    assert native == output.read_bytes()
    ignore = context / ".dockerignore"
    ignore.write_text("server\n")
    assert not cli("-o", f"type=oci,dest={output}", error=2)
    assert native == output.read_bytes()
    ignore.unlink()
    (context / "outside").symlink_to(output)
    for unsupported in ["FROM alpine", "FROM scratch\nRUN true", "FROM scratch\nCOPY ../archive.tar /app",
                        "FROM scratch\nCOPY outside /app", "FROM scratch\nCOPY * /app"]:
        spec.write_text(unsupported)
        assert not cli("-o", "type=oci,dest=-", error=2)
    spec.write_text("FROM scratch\nCOPY . /\n")
    local = context / "local.tar"
    cli("-o", f"type=oci,dest={local}")
    with tarfile.open(local) as image:
        record, = json.load(image.extractfile("manifest.json"))
        with tarfile.open(fileobj=image.extractfile(record["Layers"][0])) as tree:
            assert set(tree.getnames()) == {"Dockerfile", "outside", "server"}
    cli("-o", f"type=oci,dest={local}", error=2)

# Default output must work without any external executables. Reachable blobs
# must match the explicit tar export and a failed rebuild must leave the tag intact.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    context = root / "ctx"
    context.mkdir()
    server = context / "server"
    server.write_bytes(b"one")
    stamp = server.stat().st_mtime_ns
    spec = context / "Dockerfile"
    spec.write_text("FROM scratch\nCOPY server /server\n")
    command = [sys.argv[1], "build", "-t", "proof", str(context)]
    env = {"PATH": "", "XDG_DATA_HOME": tmp}
    layout = root / "bpack/images/docker.io/library/proof:latest"

    def local(*args, error=0):
        result = subprocess.run(command + list(args), env=env, capture_output=True, timeout=10)
        assert result.returncode == error, result.stderr
        return result.stdout

    assert local() == b""
    with tarfile.open(fileobj=io.BytesIO(local("-o", "type=oci,dest=-"))) as archive:
        for item in archive:
            if item.name != "manifest.json":
                assert (layout / item.name).read_bytes() == archive.extractfile(item).read()

    index = layout / "index.json"
    original = index.read_bytes()
    inode = index.stat().st_ino
    local()
    assert index.read_bytes() == original and index.stat().st_ino == inode
    manifest_path = json.loads(original)["manifests"][0]["digest"].replace(":", "/")
    manifest = layout / "blobs" / manifest_path
    before = manifest.read_bytes()
    manifest.write_bytes(b"z" * len(before))
    local()
    assert manifest.read_bytes() == before
    server.write_bytes(b"two")
    os.utime(server, ns=(stamp, stamp))
    local()
    changed = index.read_bytes()
    assert original != changed
    server.unlink()
    local(error=1)
    assert index.read_bytes() == changed
    local("--load", error=2)
    server.write_bytes(b"two")
    env["BPACK_STORE"] = str(context / "store")
    local(error=2)
    assert not (context / "store").exists()

    # A standalone BuildKit worker is the only optional external builder.
    # Check argument routing without needing a worker for this test.
    spec.write_text("FROM alpine\nRUN true\n")
    env.update(PATH=tmp, BPACK_STORE=str(root / "store"), TMPDIR=tmp,
               BUILDKIT_HOST="unix:///run/user/1000/buildkit/buildkitd.sock")
    ctl = root / "buildctl"
    ctl.write_text("""#!/bin/sh
printf '%s\\n' "$@" > "$TMPDIR/arguments"
""")
    ctl.chmod(0o755)
    local("--no-cache")
    arguments = (root / "arguments").read_text().splitlines()
    assert "--no-cache" in arguments
    assert arguments[-1] == f"type=oci,tar=false,name=docker.io/library/proof:latest,dest={root}/store/docker.io/library/proof:latest"
    local("--push")
    assert (root / "arguments").read_text().splitlines()[-1] == "type=image,name=docker.io/library/proof:latest,push=true"
    env["BUILDKIT_HOST"] = "docker-container://example"
    local(error=2)
