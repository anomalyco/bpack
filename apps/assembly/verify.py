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

# Use a minimal Docker stand-in to distinguish a skipped load from a fast load.
# The tag's current ID, not a local receipt or the input timestamps, is authoritative.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    context = root / "context"
    context.mkdir()
    server = context / "server"
    server.write_bytes(b"one")
    stamp = server.stat().st_mtime_ns
    spec = context / "Dockerfile"
    spec.write_text("FROM scratch\nCOPY server /server\n")
    docker = root / "docker"
    docker.write_text("""#!/bin/sh
case "$1" in
    image)
        [ "$2" = inspect ] && [ "$5" = docker.io/library/proof:latest ] || exit 2
        [ -n "$CURRENT" ] || exit 1
        echo "$CURRENT" ;;
    load)
        [ "$2" = -i ] && [ -s "$3" ] || exit 2
        echo imported ;;
    *) exit 2 ;;
esac
""")
    docker.chmod(0o755)
    command = [sys.argv[1], "build", "--native", "-t", "proof", str(context)]
    archive = subprocess.check_output(command + ["-o", "type=oci,dest=-"], env={"PATH": ""})
    with tarfile.open(fileobj=io.BytesIO(archive)) as image:
        desc, = json.load(image.extractfile("index.json"))["manifests"]
        manifest = json.load(image.extractfile("blobs/" + desc["digest"].replace(":", "/")))
        config_id = manifest["config"]["digest"]

    def imports(current):
        result = subprocess.run(command, env={"PATH": tmp, "TMPDIR": tmp, "CURRENT": current},
                                capture_output=True, check=True, timeout=10)
        assert (b"imported" in result.stderr) != (b"Already loaded:" in result.stderr)
        return b"imported" in result.stderr

    assert imports("")
    assert imports("sha256:" + "0" * 64)
    assert not imports(config_id)
    assert not imports(desc["digest"])
    server.write_bytes(b"two")
    os.utime(server, ns=(stamp, stamp))
    assert imports(desc["digest"])
    server.write_bytes(b"one")
    spec.write_text("FROM scratch\nCOPY server /server\nENV VERSION=2\n")
    assert imports(config_id)

    # Even with a matching local tag, delegated builds must solve first. The
    # metadata comes from this invocation, not an earlier local build.
    buildctl = root / "buildctl"
    buildctl.write_text("""#!/bin/sh
echo solved >&2
while [ $# -gt 0 ]; do
    case "$1" in
        --metadata-file) shift; echo "$META" > "$1" ;;
        --output) shift; echo "output=$1" >&2; echo payload > "${1##*dest=}" ;;
    esac
    shift
done
""")
    buildctl.chmod(0o755)
    metadata = json.dumps({"containerimage.digest": desc["digest"],
                           "containerimage.config.digest": config_id})

    def delegated(meta, *flags):
        result = subprocess.run([sys.argv[1], "build", "--buildkit", "-t", "proof", *flags, str(context)],
                                env={"PATH": tmp, "TMPDIR": tmp, "CURRENT": config_id, "META": meta},
                                check=True, capture_output=True, timeout=10)
        assert b"solved" in result.stderr
        return result

    cached = delegated(metadata)
    assert b"Already loaded:" in cached.stderr
    assert b"output=type=docker,compression=uncompressed," in cached.stderr
    assert b"imported" in delegated(metadata, "--no-cache").stderr
    assert b"imported" in delegated("{}").stderr
    assert b"imported" in delegated("invalid json").stderr
    archive = delegated(metadata, "-o", "type=oci,dest=-")
    assert archive.stdout == b"payload\n" and b"output=type=oci," in archive.stderr
