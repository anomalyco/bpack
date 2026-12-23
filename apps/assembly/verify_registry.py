"""Run with python3 apps/assembly/verify_registry.py target/bpack."""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit


if not __debug__:
    sys.exit("verification requires Python assertions; disable -O")

BLOBS = "/v2/test/demo/blobs/"
MANIFESTS = "/v2/test/demo/manifests/"


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, data=b"", **headers):
        self.send_response(status)
        self.send_header("Content-Length", len(data))
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def handle_req(self):
        url = urlsplit(self.path)
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        auth = self.headers.get("Authorization")
        calls.append((self.command, url.path))
        if url.path == "/token":
            if not auth:
                return self.answer(401)
            assert self.command == "GET" and auth == "Basic dTpw"
            assert parse_qs(url.query) == {
                "scope": [f"repository:test/demo:{actions}"], "service": ["example"]
            }
            return self.answer(200, b'{"access_token":"ok.test"}')

        if not auth:
            challenge = 'Basic realm="reg"' if basic else f'Bearer realm="http://{host}/token",service="example"'
            return self.answer(401, WWW_Authenticate=challenge)
        assert auth == ("Basic dTpw" if basic else "Bearer ok.test")
        if self.command == "POST":
            assert url.path == BLOBS + "uploads/"
            return self.answer(202, Location="/upload?state=fixture")
        if url.path == "/upload":
            assert self.command == "PUT"
            assert parse_qs(url.query) == {"state": ["fixture"], "digest": [digest(data)]}
            assert self.headers["Content-Type"] == "application/octet-stream"
            blobs[digest(data)] = data
            return self.answer(201, Docker_Content_Digest=digest(data))

        assert url.path.startswith((BLOBS, MANIFESTS))
        ref = url.path.rsplit("/", 1)[1]
        store = blobs if url.path.startswith(BLOBS) else manifests
        if self.command == "PUT":
            assert store is manifests
            assert ref == "latest" or ref == digest(data)
            doc = json.loads(data)
            assert self.headers["Content-Type"] == doc["mediaType"]
            # A registry must be able to resolve every descriptor at publication.
            if "manifests" in doc:
                assert all(d["digest"] in manifests for d in doc["manifests"])
            else:
                assert all(d["digest"] in blobs for d in [doc["config"], *doc["layers"]])
            manifests[ref] = data
            if fallback:
                return self.answer(201)
            return self.answer(201, Docker_Content_Digest=digest(b"wrong" if bad else data))
        if ref not in store:
            return self.answer(404)
        if fallback and self.command == "HEAD":
            return self.answer(200, store[ref])
        return self.answer(200, store[ref], Docker_Content_Digest=digest(store[ref]))

    do_HEAD = do_PUT = do_POST = do_GET = handle_req


def index(rows):
    return {"mediaType": "application/vnd.oci.image.index.v1+json", "schemaVersion": 2,
            "manifests": rows}


def fixture(layout):
    folder = layout / "blobs/sha256"
    folder.mkdir(parents=True)
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')

    def desc(obj, media=None):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        (folder / digest(data)[7:]).write_bytes(data)
        return {"mediaType": media or obj["mediaType"], "digest": digest(data), "size": len(data)}

    # Both images share a valid empty tar layer.
    layer = desc(bytes(1024), "application/vnd.oci.image.layer.v1.tar")

    def image(arch):
        platform = {"architecture": arch, "os": "linux"}
        config = desc({**platform, "config": {}, "rootfs": {"type": "layers", "diff_ids": [layer["digest"]]}},
                      "application/vnd.oci.image.config.v1+json")
        manifest = desc({"mediaType": "application/vnd.oci.image.manifest.v1+json", "schemaVersion": 2,
                         "config": config, "layers": [layer]})
        return {**manifest, "platform": platform}

    arm, amd = image("arm64"), image("amd64")
    root = desc(index([arm, amd]))
    (layout / "index.json").write_text(json.dumps(index([root])))
    return root["digest"], arm["digest"], amd["digest"], layer["digest"]


with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Handler) as server:
    work = Path(tmp)
    host = f"127.0.0.1:{server.server_port}"
    target = f"http://{host}/test/demo:latest"
    authfile = work / "auth.json"
    authfile.write_text(json.dumps({"auths": {host: {"auth": "YTpi"}, f"https://{host}/test": {"auth": "dTpw"}}}))
    ctx = work / "context"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text(f"FROM {target}\n")
    source = work / "source"
    root, arm, amd, layer = fixture(source / "docker.io/library/demo:latest")
    digestfile = work / "digest"
    push = ["push", "--authfile", authfile, "--digestfile", digestfile, "demo:latest", target]
    calls = []

    def run(store, *args, error=None):
        calls.clear()
        env = {"PATH": "", "HOME": tmp, "BPACK_STORE": str(store), "XDG_CACHE_HOME": tmp}
        result = subprocess.run([sys.argv[1], *args], env=env, capture_output=True, text=True, timeout=20)
        assert "dTpw" not in result.stderr and "ok.test" not in result.stderr
        if error:
            assert result.returncode > 0 and error in result.stderr, (args, result, calls)
        else:
            assert result.returncode == 0, (args, result.stderr, calls)
            assert calls[0] == calls[1 if basic else 2], calls  # challenge and retry
            assert calls.count(("GET", "/token")) == (0 if basic else 1), calls
        return result.stdout.strip()

    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for basic in (True, False):
            blobs, manifests = {}, {}
            bad = fallback = False
            actions = "pull,push"
            digestfile.unlink(missing_ok=True)
            run(source, "push", "demo:latest", target, error="registry auth")
            assert not blobs and not manifests
            assert run(source, *push) == root
            assert digestfile.read_text().strip() == root
            assert digest(manifests["latest"]) == root
            assert set(manifests) == {"latest", arm, amd}
            assert len(blobs) == calls.count(("PUT", "/upload")) == 3

            fallback = True
            assert run(source, *push) == root
            assert ("GET", BLOBS + layer) in calls
            assert ("GET", MANIFESTS + "latest") in calls
            assert not any(method == "POST" or path == "/upload" for method, path in calls)

            fallback = False
            bad = True
            digestfile.unlink()
            run(source, *push, error="registry digest mismatch")
            assert not digestfile.exists()

            bad = False
            actions = "pull"
            fresh = work / ("basic" if basic else "bearer")
            run(fresh, "build", "--authfile", authfile, "--pull", "--platform", "linux/amd64",
                "-t", "output", ctx)
            config = json.loads(manifests[amd])["config"]["digest"]
            assert ("GET", MANIFESTS + amd) in calls and ("GET", MANIFESTS + arm) not in calls
            assert sorted(path for method, path in calls if path.startswith(BLOBS)) == sorted(
                [BLOBS + config, BLOBS + layer])
            output = fresh / "docker.io/library/output:latest"
            assert (output / "index.json").is_file()
            assert (output / "blobs/sha256" / layer[7:]).read_bytes() == blobs[layer]
            # Exercise CLI build + publication and the literal COPY fast-path boundary.
            actions = "pull,push"
            (ctx / "Containerfile").write_text("FROM scratch\nCOPY <<EOF /message\nhello\nEOF\n")
            run(fresh, "bud", "--push", "--authfile", authfile, "--digestfile", digestfile, "-t", target, ctx)
            assert digestfile.read_text().strip() == digest(manifests["latest"])
            (ctx / "Containerfile").unlink()
    finally:
        server.shutdown()

print("registry push and pull passed")
