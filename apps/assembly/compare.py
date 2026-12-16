"""Compare the three scratch fixtures with an independent BuildKit export."""
import hashlib
import io
import json
import os
import random
import stat
import statistics
import tempfile
import time
import subprocess
import sys
import tarfile
from pathlib import Path


if not __debug__:
    sys.exit("comparison requires Python assertions; disable -O")


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def check_archive(archive, tag):
    """Verify both import paths and return the two IDs used by Docker engines."""
    with tarfile.open(fileobj=io.BytesIO(archive)) as image:
        def read(name):
            return image.extractfile(name).read()

        def path(desc):
            return "blobs/" + desc["digest"].replace(":", "/")

        def document(desc, kind):
            assert desc["mediaType"] == f"application/vnd.oci.image.{kind}.v1+json"
            data = read(path(desc))
            assert len(data) == desc["size"] and digest(data) == desc["digest"]
            return json.loads(data)

        assert json.loads(read("oci-layout"))["imageLayoutVersion"] == "1.0.0"
        index = json.loads(read("index.json"))
        assert index["schemaVersion"] == 2
        desc, = index["manifests"]
        assert desc["annotations"]["io.containerd.image.name"] == tag
        assert desc["annotations"]["org.opencontainers.image.ref.name"] == tag.rsplit(":", 1)[1]
        manifest = document(desc, "manifest")
        assert manifest["schemaVersion"] == 2 and manifest["mediaType"] == desc["mediaType"]
        cfg = manifest["config"]
        document(cfg, "config")
        layer, = manifest["layers"]
        assert json.loads(read("manifest.json")) == [
            {"Config": path(cfg), "RepoTags": [tag], "Layers": [path(layer)]}
        ]
        names = ["oci-layout", "index.json", "manifest.json", path(desc), path(cfg), path(layer)]
        assert sorted(image.getnames()) == sorted(names)
        assert archive[image.offset:] == bytes(1024)
        return desc["digest"], cfg["digest"]


def unpack(archive):
    with tarfile.open(fileobj=io.BytesIO(archive)) as image:
        def blob(desc):
            data = image.extractfile("blobs/" + desc["digest"].replace(":", "/")).read()
            assert len(data) == desc["size"] and digest(data) == desc["digest"]
            return data

        desc, = json.load(image.extractfile("index.json"))["manifests"]
        manifest = json.loads(blob(desc))
        config = json.loads(blob(manifest["config"]))
        layers = manifest["layers"]
        assert config["rootfs"] == {"type": "layers", "diff_ids": [d["digest"] for d in layers]}
        runtime = config["config"]
        for key in ("Cmd", "Entrypoint"):
            runtime.setdefault(key, [])
        entries = {}
        times = {}
        for layer in layers:
            assert layer["mediaType"] == "application/vnd.oci.image.layer.v1.tar"
            # Only the ownership override and WORKDIR can revisit entries.
            seen = set()
            with tarfile.open(fileobj=io.BytesIO(blob(layer))) as tree:
                for m in tree:
                    assert m.name not in seen and not Path(m.name).name.startswith(".wh."), m.name
                    seen.add(m.name)
                    if m.name in entries:
                        assert (m.isdir() and entries[m.name][0] == tarfile.DIRTYPE) or m.name == "etc/shadow"
                    attrs = {k: v for k, v in m.pax_headers.items() if k not in
                             ("mtime", "atime", "ctime", "path", "linkpath", "size")}
                    entries[m.name] = (m.type, m.mode, m.uid, m.gid, m.linkname, m.size,
                                       digest(tree.extractfile(m).read()) if m.isfile() else None, attrs)
                    times[m.name] = m.mtime
    return (config["os"], config["architecture"], runtime), entries, times


def staged_tree(root):
    """Independent oracle for the declared root-owned, epoch-normalized COPY subset."""
    result = {}
    for path in root.rglob("*"):
        st = path.lstat()
        mode = stat.S_IMODE(st.st_mode)
        target, size, checksum = "", 0, None
        if stat.S_ISREG(st.st_mode):
            kind = tarfile.REGTYPE
            size = st.st_size
            checksum = digest(path.read_bytes())
        elif stat.S_ISDIR(st.st_mode):
            kind = tarfile.DIRTYPE
        elif stat.S_ISLNK(st.st_mode):
            kind = tarfile.SYMTYPE
            target = os.readlink(path)
        else:
            raise ValueError(f"unexpected file type: {path}")
        result[str(path.relative_to(root))] = (kind, mode, 0, 0, target, size, checksum, {})
    return result


RECIPES = {
    "alpine": 'CMD ["/bin/sh"]',
    "nginx": 'EXPOSE 80\nSTOPSIGNAL SIGQUIT\nENTRYPOINT ["/usr/sbin/nginx"]\nCMD ["-g","daemon off;"]',
    "redis": 'USER 1001:1001\nWORKDIR /data\nVOLUME ["/data"]\nEXPOSE 6379\nENTRYPOINT ["/usr/bin/redis-server"]',
}


def verify(root, tag, blood, reference):
    data = blood.read_bytes()
    check_archive(data, "docker.io/" + tag)
    cfg, files, times = unpack(data)
    expected, other, mtimes = unpack(reference.read_bytes())
    # Dockerfile CMD emits this legacy Windows-only flag.
    if expected[0] == "linux" and expected[2].get("ArgsEscaped") is True:
        del expected[2]["ArgsEscaped"]
    assert cfg == expected, (cfg, expected)
    staged = staged_tree(root)
    if root.name in RECIPES:
        shadow = staged["etc/shadow"]
        staged["etc/shadow"] = (*shadow[:3], 42, *shadow[4:])
    if root.name == "redis":
        staged["data"] = (tarfile.DIRTYPE, 0o755, 1001, 1001, "", 0, None, {})
    for label, entries in [("Blood", files), ("BuildKit", other)]:
        diff = [k for k in entries.keys() | staged.keys() if entries.get(k) != staged.get(k)]
        assert not diff, (label, len(diff), [(k, entries.get(k), staged.get(k)) for k in diff[:3]])
    assert times == mtimes, [(k, times[k], mtimes[k]) for k in times if times[k] != mtimes[k]][:3]
    assert all(t == 0 for t in times.values())
    return len(files), digest(data)


def run_case(root, archive, blood_cmd, change=None):
    tag = blood_cmd[2]
    spec = "FROM scratch\nCOPY . /\n"
    if root.name in RECIPES:
        spec += "COPY --chown=0:42 etc/shadow /etc/shadow\n" + RECIPES[root.name] + "\n"
    output = "type=oci,compression=uncompressed,dest=-"
    if root.name in RECIPES or change:
        # BuildKit retimestamps parent directories on a second COPY or incremental sync.
        output += ",rewrite-timestamp=true"
    docker_cmd = ["docker", "buildx", "build", "--builder", "default", "--provenance=false",
                  "--build-arg", "SOURCE_DATE_EPOCH=0", "-t", tag, "--output",
                  output, "-f", "-", str(root)]
    commands = {"bpack": blood_cmd, "buildx": docker_cmd}
    bench = os.getenv("BENCH") == "1"
    rounds = int(os.getenv("ROUNDS", "6")) if bench else 0
    if bench and (rounds < 2 or rounds % 2):
        raise ValueError("use an even ROUNDS >= 2 to balance order")
    case = root.name + ("-edit" if change else "-warm")
    samples = []
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        outputs = {name: Path(temp) / name for name in commands}
        for i in range(rounds + 1):
            if change:
                # Unique bytes defeat old cache entries. A size change invalidates
                # BuildKit's stat cache even though both builders see epoch mtimes.
                change.write_bytes(os.urandom(257 + i))
                os.utime(change, (0, 0))
            sample = {}
            for name in list(commands)[::1 if i % 2 else -1]:
                stdin = spec.encode() if name == "buildx" else b""
                with outputs[name].open("wb") as out:
                    start = time.perf_counter_ns()
                    proc = subprocess.run(commands[name], input=stdin, stdout=out, stderr=subprocess.PIPE)
                    elapsed = time.perf_counter_ns() - start
                if proc.returncode:
                    sys.exit(proc.stderr.decode())
                sample[name] = round(elapsed / 1e6, 3)
            count, checksum = verify(root, tag, outputs["bpack"], outputs["buildx"])
            if archive is not None:
                assert checksum == digest(archive.read_bytes())
            sample["output_sha256"] = checksum
            samples.append(sample)
        print(case, count, "entries verified")
        if not bench:
            return
        medians = {name: statistics.median(s[name] for s in samples[1:]) for name in commands}
        ratio = medians["buildx"] / medians["bpack"]
        print(f"  bpack {medians['bpack']:.2f} ms, buildx {medians['buildx']:.2f} ms ({ratio:.2f}x)")
        report = dict(case=case, entries=count, dockerfile=spec, commands=commands,
                      output_bytes={n: p.stat().st_size for n, p in outputs.items()},
                      warmup=samples[0], samples_ms=samples[1:], median_ms=medians,
                      binary_sha256=digest(Path(blood_cmd[0]).read_bytes()),
                      kernel=os.uname().release, arch=os.uname().machine,
                      docker=subprocess.check_output(["docker", "version", "--format", "{{.Server.Version}}"], text=True).strip(),
                      buildx=subprocess.check_output(["docker", "buildx", "version"], text=True).strip())
        Path(f"{case}.json").write_text(json.dumps(report, indent=2) + "\n")


def scale(scratch, binary):
    for name in ["many", "large"]:
        root = scratch / name
        root.mkdir()
        if name == "many":
            for i in range(20000):
                path = root / str(i // 200) / str(i)
                if i % 200 == 0:
                    path.parent.mkdir()
                path.write_bytes(i.to_bytes(4, "little") * 64)
        else:
            # 128 MiB: enough to expose full-layer copying and hashing costs.
            rng = random.Random(1)
            for i in range(16):
                (root / str(i)).write_bytes(rng.randbytes(8 * 1024 * 1024))
        for path in root.rglob("*"):
            os.utime(path, (0, 0))
        cmd = [binary, "-t", f"bpack-demo/{name}:test", "--copy", f"{root}:/"]
        run_case(root, None, cmd)
        if name == "many":
            run_case(root, None, cmd, root / "0/0")


if __name__ == "__main__":
    if sys.argv[1] == "--loaded":
        data = Path(sys.argv[2]).read_bytes()
        assert sys.argv[4] in check_archive(data, "docker.io/" + sys.argv[3])
    elif sys.argv[1] == "--scale":
        scale(Path(sys.argv[2]), sys.argv[3])
    else:
        run_case(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:])
