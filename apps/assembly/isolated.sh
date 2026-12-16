#!/bin/sh
# Linux integration test. Run the builder in a root with no loader, helper
# programs, home directory, system configuration, sockets, or /proc.
set -eu
root=$(mktemp -d target/isolated.XXXXXX)
trap 'rm -rf "$root" "$root.tar"' EXIT
mkdir "$root/input"
cp "${1:-target/bpack}" "$root/input/bpack"
printf 'FROM scratch\nCOPY bpack /bpack\nENTRYPOINT ["/bpack"]\n' > "$root/input/Dockerfile"
unshare -Ur env -i "$(command -v chroot)" "$root" /input/bpack \
    build -t proof:self -o type=oci,dest=- /input > "$root.tar"
python3 - "$root" <<'PY'
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile

root = Path(sys.argv[1])
with tarfile.open(str(root) + ".tar") as image:
    def blob(desc):
        data = image.extractfile("blobs/" + desc["digest"].replace(":", "/")).read()
        if len(data) != desc["size"] or "sha256:" + hashlib.sha256(data).hexdigest() != desc["digest"]:
            sys.exit("invalid OCI blob")
        return data

    entry, = json.load(image.extractfile("index.json"))["manifests"]
    manifest = json.loads(blob(entry))
    layer, = manifest["layers"]
    config = json.loads(blob(manifest["config"]))
    if config["rootfs"]["diff_ids"] != [layer["digest"]] or config["config"]["Entrypoint"] != ["/bpack"]:
        sys.exit("invalid OCI configuration")
    with tarfile.open(fileobj=io.BytesIO(blob(layer))) as tree:
        item, = tree.getmembers()
        if item.name != "bpack" or not item.mode & 0o111:
            sys.exit("missing executable")
        if tree.extractfile(item).read() != (root / "input/bpack").read_bytes():
            sys.exit("executable changed")
print("isolated build passed")
PY
