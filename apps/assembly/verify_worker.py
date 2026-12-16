"""Optional integration check. Requires buildctl, a standalone worker and Alpine access."""
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile


if not __debug__:
    sys.exit("enable assertions to verify the build")
ctl = shutil.which("buildctl")
if not ctl or not os.environ.get("BUILDKIT_HOST"):
    sys.exit("put buildctl on PATH and set BUILDKIT_HOST to a standalone worker")

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    context = root / "context"
    context.mkdir()
    marker = secrets.token_hex(16)
    (context / "marker").write_text(marker)
    (context / "ignored").touch()
    (context / ".dockerignore").write_text("ignored\n")
    (context / "Dockerfile").write_text("""FROM alpine:3.22 AS builder
COPY . /input/
RUN test ! -e /input/ignored && cat /input/marker > /result
FROM scratch
COPY --from=builder /result /proof
""")
    # No Docker executable, config, or environment forwarded to the build.
    tools = root / "bin"
    tools.mkdir()
    (tools / "buildctl").symlink_to(ctl)
    env = dict(PATH=str(tools), HOME=tmp, BUILDKIT_HOST=os.environ["BUILDKIT_HOST"],
               BPACK_STORE=str(root / "images"))
    subprocess.run([sys.argv[1], "build", "--no-cache", "-t", "proof", str(context)],
                   env=env, check=True, timeout=180)
    folder = root / "images/docker.io/library/proof:latest"

    def blob(desc):
        return (folder / "blobs" / desc["digest"].replace(":", "/")).read_bytes()

    desc, = json.loads((folder / "index.json").read_text())["manifests"]
    layer, = json.loads(blob(desc))["layers"]
    with tarfile.open(fileobj=io.BytesIO(blob(layer))) as tar:
        assert tar.extractfile("proof").read().decode() == marker
