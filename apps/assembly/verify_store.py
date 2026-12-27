"""Run with python3 apps/assembly/verify_store.py target/bpack."""
import gzip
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

    # Every gzip layer keeps its diff ID, with or without a tag.
    dockerfile = context / "Dockerfile"
    dockerfile.write_text("FROM scratch\nCOPY payload /payload\n")
    gz = "application/vnd.oci.image.layer.v1.tar+gzip"

    def packed(*args, compression="gzip", media=gz):
        data = cli("build", "--compression", compression, *args, "-o", "type=oci,dest=-", context)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            read = lambda name: archive.extractfile(name).read()
            blob = lambda desc: read("blobs/sha256/" + desc["digest"][7:])
            entry, = json.loads(read("index.json"))["manifests"]
            manifest = json.loads(blob(entry))
            diffs = json.loads(blob(manifest["config"]))["rootfs"]["diff_ids"]
            for layer, diff in zip(manifest["layers"], diffs, strict=True):
                body = blob(layer)
                assert layer["mediaType"] == media and layer["size"] == len(body)
                assert layer["digest"] == "sha256:" + hashlib.sha256(body).hexdigest()
                plain = gzip.decompress(body) if media == gz else body
                assert diff == "sha256:" + hashlib.sha256(plain).hexdigest()
        return [layer["digest"][7:] for layer in manifest["layers"]], diffs

    first, (diff,) = packed()
    receipt = store / ".cache/gzip" / diff[7:]
    made = receipt.stat().st_ino
    assert packed("-t", "zipped") == (first, [diff])
    assert receipt.stat().st_ino == made, "an unchanged layer was compressed again"
    assert packed(compression="none", media="application/vnd.oci.image.layer.v1.tar") == ([diff[7:]], [diff])
    cli("build", "--compression", "zstd", context, fail=True)
    cli("build", "--native", "--compression", "gzip", "-t", "zipped", context, fail=True)

    # A damaged blob or receipt is made again.
    cached = store / ".cache/blobs/sha256" / first[0]
    good = receipt.read_text()
    cached.write_bytes(b"damaged")
    assert packed()[0] == first and gzip.decompress(cached.read_bytes())
    plain = json.dumps({"mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": diff,
                        "size": (store / ".cache/blobs/sha256" / diff[7:]).stat().st_size})
    for damaged in ("", good[:20], plain):
        receipt.write_text(damaged)
        assert packed()[0] == first and receipt.read_text() == good

    # A compressed base layer is used as it is.
    cli("build", "--compression", "gzip", "-t", "zipped", context)
    (context / "extra").write_text("extra")
    dockerfile.write_text("FROM zipped\nCOPY extra /extra\n")
    assert packed()[0][0] == first[0]

    # A base whose diff ID isn't its layer's digest can't fill the cache.
    dockerfile.write_text("FROM scratch\nCOPY extra /extra\n")
    cli("build", "-t", "wrong", context)
    layout = store / "docker.io/library/wrong:latest"

    def rewrite(desc, change):
        doc = json.loads((layout / "blobs/sha256" / desc["digest"][7:]).read_bytes())
        change(doc)
        body = json.dumps(doc).encode()
        desc.update(digest="sha256:" + hashlib.sha256(body).hexdigest(), size=len(body))
        (layout / "blobs/sha256" / desc["digest"][7:]).write_bytes(body)

    index = json.loads((layout / "index.json").read_bytes())
    rewrite(index["manifests"][0], lambda manifest: rewrite(
        manifest["config"], lambda config: config["rootfs"].update(diff_ids=[diff])))
    (layout / "index.json").write_text(json.dumps(index))
    dockerfile.write_text("FROM wrong\nLABEL k=v\n")
    cli("build", "--compression", "gzip", context, fail=True)
    assert receipt.read_text() == good
    cli("rmi", "wrong")
    cli("rmi", "zipped")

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
