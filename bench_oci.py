"""Shared timing boundary: both clients end with a persistent local OCI layout."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile


def commands(worker, binary, tags, root, native=False):
    os.environ["BPACK_STORE"] = str(root / "bpack")
    layouts = {"bpack": root / "bpack/docker.io/library" / tags["bpack"], "docker": root / "docker"}
    output = f"type=oci,tar=false,dest={layouts['docker']}"
    if native:
        output += ",compression=uncompressed"
    return {
        "docker": ["docker", "buildx", "build", "--builder", worker,
                   "--provenance=false", "--output", output],
        "bpack": [str(binary), "build"],
    }, layouts


def inspect_layout(folder, tag, load=False):
    def checked(desc):
        algorithm, sha = desc["digest"].split(":")
        assert algorithm == "sha256" and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)
        path = folder / "blobs/sha256" / sha
        assert path.stat().st_size == desc["size"]
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(chunk)
        assert h.hexdigest() == sha, path
        members.append(path)
        return path

    members = [folder / "oci-layout", folder / "index.json"]
    assert json.loads(members[0].read_text())["imageLayoutVersion"] == "1.0.0"
    entry, = json.loads(members[1].read_text())["manifests"]
    assert entry["annotations"]["io.containerd.image.name"] == "docker.io/library/" + tag
    manifest = json.loads(checked(entry).read_bytes())
    config = json.loads(checked(manifest["config"]).read_bytes())
    layers = [checked(layer) for layer in manifest["layers"]]
    assert len(layers) == len(config["rootfs"]["diff_ids"])
    if load:
        # Optional consumer check, strictly after timing. Include only reachable blobs.
        with tempfile.TemporaryFile(dir=folder.parent) as stream:
            with tarfile.open(fileobj=stream, mode="w") as tar:
                for path in dict.fromkeys(members):
                    tar.add(path, arcname=str(path.relative_to(folder)))
            stream.seek(0)
            subprocess.run(["docker", "load"], stdin=stream, stdout=subprocess.DEVNULL, check=True)
        loaded = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}}", tag])
        assert loaded.decode().strip() in (entry["digest"], manifest["config"]["digest"])
    return config


def read_payload(folder, name):
    def blob(desc):
        return folder / "blobs" / desc["digest"].replace(":", "/")

    entry, = json.loads((folder / "index.json").read_text())["manifests"]
    manifest = json.loads(blob(entry).read_bytes())
    for layer in reversed(manifest["layers"]):
        with tarfile.open(blob(layer)) as archive:
            try:
                member = archive.getmember(name.lstrip("/"))
            except KeyError:
                continue
            return archive.extractfile(member).read()
    raise AssertionError(f"missing {name}")
