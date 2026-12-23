"""Run with python3 apps/assembly/verify_ignore.py target/bpack."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile


if not __debug__:
    sys.exit("verification requires Python assertions; disable -O")

binary = Path(sys.argv[1]).resolve()


def build(*flags, error=False):
    result = subprocess.run(
        [binary, "build", "-t", "ignore:test", "-o", "type=oci,dest=-", *flags, ctx],
        cwd=root, env=dict(os.environ, BPACK_STORE=str(root / "store")),
        capture_output=True, timeout=15,
    )
    if error:
        assert result.returncode > 0 and result.stderr and not result.stdout, result.stderr
        return
    assert result.returncode == 0, result.stderr
    # Inspect every exported layer: a later deletion can't undo a disclosure.
    files = set()
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as image:
        record, = json.load(image.extractfile("manifest.json"))
        for layer in record["Layers"]:
            with tarfile.open(fileobj=image.extractfile(layer)) as tree:
                files.update(item.name for item in tree if not item.isdir())
    return files


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    ctx = root / "context"
    ctx.mkdir()
    spec = ctx / "Dockerfile"
    spec.write_text("FROM scratch\nCOPY data /app/\n")
    data = ctx / "data"
    data.mkdir()
    names = {"docker", "container", "side-container", "side-docker", "custom"}
    for name in names:
        (data / name).touch()

    def expect(omitted, *flags):
        found = build(*flags)
        assert found == {f"app/{name}" for name in names - {omitted}}, (omitted, found)

    # Each higher-priority file replaces, rather than extends, the previous one.
    (ctx / ".dockerignore").write_text("data/docker\n")
    expect("docker")
    default = ctx / ".containerignore"
    default.write_text("data/container\n")
    expect("container")
    build("--native", error=True)
    custom_spec = ctx / "nested/Containerfile.dev"
    custom_spec.parent.mkdir()
    custom_spec.write_bytes(spec.read_bytes())
    flags = ("-f", custom_spec)
    (custom_spec.parent / ".containerignore").write_text("data/docker\n")
    expect("container", *flags)
    Path(f"{custom_spec}.containerignore").write_text("data/side-container\n")
    expect("side-container", *flags)
    sidecar = Path(f"{custom_spec}.dockerignore")
    sidecar.write_text("data/side-docker\n")
    expect("side-docker", *flags)
    expect("container")
    override = root / "rules"
    override.write_text("data/custom\n")
    expect("custom", *flags, "--ignorefile", "rules")
    expect("custom", f"--ignorefile={override}")
    override.write_text("")
    expect(None, *flags, "--ignorefile", override)
    build("--ignorefile", "missing", error=True)
    build("--ignorefile", data, error=True)
    for bad in (b"!", b"unseen/[", b"[]", b"[z-a]", b"oops\\", b"\xff"):
        sidecar.write_bytes(bad)
        build(*flags, error=True)

    (ctx / ".dockerignore").unlink()
    default.unlink()
    override.write_text("data/custom\n")
    expect("custom", "--ignorefile", override)
    build("--native", "--ignorefile", override, error=True)
    build("--ignorefile", "missing", error=True)
    default.symlink_to(override)
    build(error=True)
    default.unlink()
    default.write_text("data/container\n")
    expect("container")
    spec.write_text("FROM scratch\nCOPY data/container /leak\n")
    build(error=True)
    spec.write_text("FROM scratch\nCOPY data/c* /app/\n")
    assert build() == {"app/custom"}
    spec.write_text("FROM scratch\nCOPY . /app/\n")
    for name in ("sub/keep", "sub/drop", "sub/other.key", "sub/tempé", "sub/test2", "sub/test4",
                 "sub/深.txt", "#literal", "!literal", "root.key"):
        path = data / name
        path.parent.mkdir(exist_ok=True)
        path.touch()
    default.write_text(
        "# comment\r\n*\r\n!/data/sub/\r\n!data/*.key\n**/*.key\n!data/sub/other.key\n"
        "data/sub/drop\n**/temp?\n**/test[1-3]\n**/[深].txt\n!data/\\#literal\n"
    )
    assert build() == {"app/data/sub/keep", "app/data/sub/other.key", "app/data/sub/test4",
                       "app/data/#literal"}
    default.write_text("**/*.key\n**/\\!literal\n**/\\#literal\n")
    copied = build("--no-cache")
    assert "app/data/sub/keep" in copied
    assert not any(name.endswith((".key", "!literal", "#literal")) for name in copied)
    spec.write_text("FROM scratch AS src\nCOPY data/custom /hidden\nFROM scratch\nCOPY --from=src /hidden /kept\n")
    default.write_text("hidden\n")
    assert build() == {"kept"}
