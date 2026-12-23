"""Run with python3 apps/assembly/verify_store.py target/bpack."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile


if not __debug__:
    sys.exit("verification requires Python assertions; disable -O")


INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def verify(name):
    """Walk this tag's layout independently, including indexes stored as blobs."""
    ref = f"docker.io/library/{name}:latest"
    layout = store / ref
    assert json.loads((layout / "oci-layout").read_bytes())["imageLayoutVersion"] == "1.0.0"
    index = json.loads((layout / "index.json").read_bytes())
    assert index["schemaVersion"] == 2
    entry, = index["manifests"]
    assert entry["annotations"]["io.containerd.image.name"] == ref

    def blob(desc):
        algo, digest = desc["digest"].split(":")
        data = (layout / "blobs" / algo / digest).read_bytes()
        assert len(data) == desc["size"], desc
        assert algo == "sha256" and hashlib.sha256(data).hexdigest() == digest, desc
        return data

    def walk(desc):
        doc = json.loads(blob(desc))
        assert doc["schemaVersion"] == 2
        if desc["mediaType"] == INDEX:
            leaves = {}
            for child in doc["manifests"]:
                images = walk(child)
                if child["mediaType"] == MANIFEST:
                    platform = child["platform"]
                    assert platform["os"] == "linux"
                    assert set(images) == {platform["architecture"]}
                assert leaves.keys().isdisjoint(images), child
                leaves.update(images)
            assert leaves
            return leaves

        assert desc["mediaType"] == MANIFEST
        assert doc["config"]["mediaType"] == "application/vnd.oci.image.config.v1+json"
        cfg = json.loads(blob(doc["config"]))
        arch = cfg["architecture"]
        assert cfg["os"] == "linux"
        assert cfg["config"]["Labels"]["k"] == "v"
        layer, = doc["layers"]
        assert layer["mediaType"] == "application/vnd.oci.image.layer.v1.tar"
        assert cfg["rootfs"]["diff_ids"] == [layer["digest"]]
        with tarfile.open(fileobj=io.BytesIO(blob(layer))) as tree:
            payload = tree.extractfile("payload").read()
        return {arch: (desc["digest"], doc["config"]["digest"], payload)}

    leaves = walk(entry)
    # Check identity without assuming a particular inspect JSON envelope.
    info = json.dumps(json.loads(cli("inspect", name)))
    ids = {entry["digest"]}
    for mid, config, _ in leaves.values():
        ids.update((mid, config))
    assert any(digest in info for digest in ids), info
    return entry["digest"], leaves


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    store = root / "images"
    context = root / "context"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM scratch\nCOPY payload /payload\n")
    env = {"PATH": "", "BPACK_STORE": str(store), "HOME": tmp, "XDG_CACHE_HOME": tmp}

    def cli(*args, fail=False):
        result = subprocess.run([sys.argv[1], *args], env=env, capture_output=True, timeout=10)
        if fail:
            assert result.returncode > 0 and result.stderr, (args, result)
        else:
            assert result.returncode == 0, (args, result.stderr)
        return result.stdout

    def build(arch, payload, *names):
        (context / "payload").write_bytes(payload)
        iid = root / f"{names[0]}.iid"
        tags = [arg for name in names for arg in ("-t", name)]
        cli("build", "--platform", f"linux/{arch}", *tags, "--label", "k=v",
            "--iidfile", iid, context)
        digest, images = verify(names[0])
        assert set(images) == {arch}
        manifest, config, data = images[arch]
        assert digest == manifest and data == payload
        assert iid.read_text().strip() == config
        for name in names[1:]:
            assert verify(name) == (digest, images)
        return images

    def listed(*names):
        output = cli("images").decode()
        for name in ("one", "two", "arm", "other", "multi", "alias"):
            assert (name + ":latest" in output) == (name in names), output

    amd = build("amd64", b"first", "one", "two")
    arm = build("arm64", b"second", "arm")
    listed("one", "two", "arm")
    cli("tag", "one", "alias")
    cli("rmi", "one")
    cli("inspect", "one", fail=True)
    listed("two", "alias", "arm")
    assert verify("alias") == verify("two") == (amd["amd64"][0], amd)

    # Use distinct manifests so rejecting duplicate digests alone isn't enough.
    build("amd64", b"different", "other")
    cli("manifest", "create", "multi", "two", "other", fail=True)
    listed("two", "alias", "arm", "other")
    cli("manifest", "create", "multi", "two", "arm")
    multi = verify("multi")
    assert multi[1] == {**amd, **arm}
    cli("manifest", "create", "multi", "two", "other", fail=True)
    assert verify("multi") == multi

    # Replace a single-platform alias with an index, then delete every source.
    cli("tag", "multi", "alias")
    assert verify("alias") == multi
    for name in ("two", "arm", "other", "multi"):
        cli("rmi", name)
        cli("inspect", name, fail=True)
    listed("alias")
    assert verify("alias") == multi
    # Resolve an external image's platform and owners from the destination
    # without adding an implicit stage or leaking the host account database.
    (context / "Dockerfile").write_text("""FROM scratch AS roots
COPY <<EOF /etc/passwd
app:x:1701:42::/app:/bin/sh
EOF
COPY <<EOF /etc/group
staff:x:43:
EOF
FROM roots
COPY --chown=app --from=alias /payload /primary
COPY --from=alias --chown=app:staff /payload /staff
COPY --from=0 /etc/group /original
""")
    for arch, expected in (("amd64", b"first"), ("arm64", b"second")):
        data = cli("build", "--platform", f"linux/{arch}", "-o", "type=oci,dest=-", context)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            record, = json.load(archive.extractfile("manifest.json"))
            for path, name, gid in zip(record["Layers"][-3:-1], ("primary", "staff"), (42, 43), strict=True):
                with tarfile.open(fileobj=archive.extractfile(path)) as tree:
                    member = tree.getmember(name)
                    assert (member.uid, member.gid) == (1701, gid)
                    assert tree.extractfile(member).read() == expected

    # Layout replacement leaves old blobs; never prune the live index or its children.
    stale = store / "docker.io/library/alias:latest/blobs/sha256" / hashlib.sha256(b"old").hexdigest()
    stale.write_bytes(b"old")
    preview = cli("prune", "--dry-run")
    assert str(stale).encode() in preview and stale.exists()
    assert cli("prune") == preview and not stale.exists()
    assert not cli("prune", "--dry-run")
    assert verify("alias") == multi
    cli("rmi", "alias")
    listed()
    cli("inspect", "alias", fail=True)
