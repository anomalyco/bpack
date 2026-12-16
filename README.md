# bpack

Build Linux container images with [Blood](https://github.com/anomalyco/blood).
For a precompiled application in a `FROM scratch` image, bpack can read a
Dockerfile and write an OCI archive without a daemon, root, or Docker socket.
It can also load directly into Docker or hand more complex builds to BuildKit.

Experimental. The native backend implements a subset of Dockerfile syntax.

## Build

Linux x86-64, Blood 0.0.3, Git, GNU tar and Python 3. The compiler and the
pinned `pkg/tar` dependency currently require access to `anomalyco/blood-private`.
`build.sh` downloads the dependency with the authenticated GitHub CLI, applies
the included PAX xattr patch to an ignored local copy and builds the binary.
Set `BLOOD_ROOT` to an existing Blood Git checkout containing the pinned
commit to skip the download.

```sh
./build.sh
python3 apps/assembly/verify.py target/bpack
```

## Build a Dockerfile

For a local Linux application already compiled as a static binary, use:

```dockerfile
FROM scratch
WORKDIR /app
COPY server ./
ENTRYPOINT ["/app/server"]
```

```sh
# Like docker build -t demo:local ./context, including the local load.
target/bpack build -t demo:local ./context
docker run --rm demo:local

# CI: refuse delegation, require no Docker socket, write an OCI archive.
target/bpack build --native -t demo:local -o type=oci,dest=demo.tar ./context
```

`build` accepts one local context, one `-t/--tag` (defaults to `:latest`
if the tag suffix is omitted), `-f/--file`, `--platform linux/amd64` or
`linux/arm64`, and one of `--load` (default), `--push`, or `-o/--output
type=oci,dest=FILE`. Use `dest=-` for stdout. Keep output outside the context;
an existing output inside it is rejected so it can't become an input. The
default load checks the requested tag in the active Docker engine. If its
image ID matches the freshly built manifest or config digest, the image is
already loaded. Otherwise bpack runs `docker load`. A missing tag or failed
inspection is a miss. Native builds hash the actual layer and config before
this check; BuildKit builds use the exporter's metadata after the solve.
For a load from a local BuildKit socket or docker-container worker, bpack
requests Docker tar output with uncompressed layers to avoid a compression
round trip. Remote transports keep BuildKit's default compression.
`--no-cache` still runs BuildKit and loads its output. Explicit OCI exports
and registry pushes never use the local tag shortcut.

The CLI reports the chosen backend on stderr:

- **Blood:** single-stage `FROM scratch`, literal non-overlapping `COPY`
  sources and destinations, simple `WORKDIR`, `ENV KEY=value`, `USER`,
  `STOPSIGNAL`, single TCP `EXPOSE`, and JSON-array `CMD`/`ENTRYPOINT`.
  It folds the copied files into one deterministic layer. Trusted local
  inputs only. Use `--native` to fail instead of selecting another backend.
- **BuildKit:** other bases, `RUN`, multistage builds, ignore files, complex
  instructions, `--target`, `--build-arg KEY=VALUE`, `--no-cache`, `--pull`
  and `--push` use the original Dockerfile via the external `buildctl`
  client. Use `--buildkit` to force it. Install `buildctl` on PATH and point
  `BUILDKIT_HOST` at your BuildKit service, or use its default socket.
  This backend needs a builder, which can be remote. `--push` publishes
  directly from BuildKit. Unsupported CLI options are errors.

The scratch assembly measurements below do not apply to BuildKit builds,
registry transfers or `docker load`.

## Assemble files without a Dockerfile

```sh
target/bpack -t demo:local --copy ./server:/app/server --copy ./public:/app/public \
  --workdir /app --entrypoint /app/server --env PORT=8080 -- --verbose > demo.tar
docker load -i demo.tar
docker run --rm demo:local
```

Use a self-contained Linux executable. This direct mode produces a **scratch** image: include
any runtime libraries, certificates or other files the program needs. `--arch`
sets the platform label (`amd64` by default, or `arm64`); it doesn't cross-compile.
Builds use only local files and stdout. Docker is just one consumer of the result.

`--copy source:/destination` names the exact path. A directory contributes its
contents there, including hidden files. Use `/` for a whole root tree. Supply
trusted, stable UTF-8 input trees with non-overlapping destinations. Redirect
output **outside** those trees. There is no `.dockerignore` processing.
`--` starts the default command or arguments to the entrypoint.

One uncompressed layer, sorted per directory. We preserve mode bits, nested
symlinks, hardlink identity within an owner, and Linux `user.*` extended
attributes. Explicit source symlinks are resolved on the host. Supply only
trusted paths: there is no Docker context boundary. Directory destinations
and implicit parent directories default to 0755. Image owners default to
0:0; `--owner /path=uid:gid` overrides one entry, including a new WORKDIR.
This works as an ordinary user without changing ownership on disk.

`--env` overrides by name, with Docker's Linux PATH by default. `--user`,
`--expose` (one TCP port), `--volume` (one path) and `--stop-signal` set
runtime metadata. Tags must be explicit; registry hosts support DNS names
and optional numeric ports, not IPv6 literals. The builder sets mtimes to
epoch zero. The layer is buffered in memory plus the current input file.
The archive has an OCI layout and a Docker `manifest.json` over the same blobs.
Direct mode has no Dockerfile execution, base image pulls, registry push or incremental cache.

## Linux examples

Run `bash apps/assembly/examples.sh` on Linux x86_64 with curl, sha256sum
and GNU tar. This stages Alpine minirootfs and selected package payloads
from digest-pinned downloads and writes `alpine.tar`, `nginx.tar` and
`redis.tar` in `target/real/`. These scratch recipes use custom configuration,
not the official Dockerfiles. They do not run APK scripts or update the APK
database. They explicitly restore group 42 on `/etc/shadow`.

`SMOKE=1 bash apps/assembly/examples.sh` checks Docker's loaded ID against
the archive, then exercises Alpine, Nginx on port 80 (including access logs
and graceful stop) and non-root Redis on 6379. Redis uses `/data` as a
volume. Protected mode stays enabled; the test supplies a fresh password
at runtime, connects from a separate container on an internal Docker network
and checks the data after a save and restart. The script removes its test
containers, anonymous volumes and networks and leaves the images loaded.

## Comparing builders

```
COMPARE=1 bash apps/assembly/examples.sh
BENCH=1 ROUNDS=6 bash apps/assembly/examples.sh
```

Requires Python 3, Docker Buildx and an OCI-capable default builder.
`COMPARE` validates the three example exports against BuildKit and an
independent walk of the same input. `BENCH` repeats the checks on every pair
and also exercises 20,000 small files (unchanged and one edit per pair)
and 128 MiB of seeded binary data. Allow space for the BuildKit cache.
Raw samples, warmups, versions, commands, Dockerfiles, sizes and medians
go to `target/real/{case}-{warm,edit}.json`.

Both tools read the same local tree and emit an uncompressed OCI archive
on stdout redirected to a regular file. Wall time includes CLI launch,
BuildKit session, context transfer and export. No image loading, verification,
downloads, staging or service startup is timed. Each case discards a warmup
pair, then alternates first builder; BuildKit can reuse its normal cache.
The edit case changes the size and bytes of the same file before each pair.
This measures repeated CLI-to-archive latency, not cold builds, isolated
codec speed, or the time to compile an application.

The application Dockerfiles use a second COPY to set the group on
`/etc/shadow`, and timestamp rewriting because that COPY changes the mtime of
`/etc`. Synthetic trees use only one COPY. The edit case also needs timestamp
rewriting because incremental BuildKit sync changes the parent mtime. We compare the final filesystem
including timestamps, numeric owners, permissions, contents, path types,
link targets and Linux runtime config. BuildKit can emit more layers, history,
and a Windows-only ArgsEscaped flag. Absent command arrays count as empty.
The test fixtures don't use xattrs: local BuildKit drops `user.*`, so the
standalone verification tests preservation separately. The comparison only
supports these additive scratch recipes, not arbitrary overlay changesets.

## End-to-end build benchmarks

`bench_cli.py` times CLI launch through a locally loaded Docker image, including
the `docker load` step for bpack. It requires Docker with Buildx, `buildctl`,
Python 3.9+, and a C compiler capable of linking a static Linux executable.

Use an existing Buildx `docker-container` builder and point both clients at
the same worker. For example, given a single-node builder named `bench`:

```sh
export BUILDX_BUILDER=bench
export BUILDKIT_HOST=docker-container://buildx_buildkit_bench0
python3 bench_cli.py
```

Native cases compare `bpack build` with `docker build --builder default`.
For `RUN` and multistage cases, bpack invokes `buildctl`; the baseline uses
`docker buildx build --load --provenance=false` on the specified worker.
The script alternates order, discards a warmup pair and records six pairs
per case in `target/cli-perf.json`. Outside the timer it inspects runtime
configuration and runs the images or checks the resulting file. It creates
temporary image tags and removes them afterward. It leaves build caches warm.
The large-file case is 128 MiB plus an executable. The edit case changes one
file's size and contents in a tree of 20,000 small files plus the executable.

### Example run

[Raw samples](benchmarks/cli-linux-amd64.json) include the initial build,
the digest reuse change, and the local Docker exporter (`local_docker_export`).
Linux x86-64, Ryzen 9 9900X, Blood 0.0.3, Docker 29.6.1, Buildx 0.35.0 and
BuildKit 0.33.1 for delegated builds. Medians in milliseconds for the last run:

| Case | Docker | bpack |
| --- | ---: | ---: |
| Single executable | 762 | 19 |
| 128 MiB, unchanged | 638 | 163 |
| 20,000 files, unchanged | 1,006 | 332 |
| One of 20,000 files changed | 4,458 | 1,714 |
| Cached RUN | 736 | 509 |
| RUN with --no-cache | 1,295 | 1,044 |
| Multistage | 822 | 692 |

These are end-to-end repeated builds with the image already tagged after
warmup. The largest wins include avoiding redundant imports. Both clients
use the same BuildKit worker for the last three rows. The uncached result is
particularly noisy: the previous run was 1,007 ms for Docker and 1,031 ms
for bpack, so the latest win doesn't establish a consistent uncached advantage.

### Ten official base images

Run `python3 bench_images.py` with the same `BUILDX_BUILDER` and `BUILDKIT_HOST`
setup. The [raw samples and Dockerfiles](benchmarks/images-linux-amd64.json)
use pinned Linux amd64 manifests from Docker Hub. These are small application
builds **on top of** the official images. Both clients use the same BuildKit
worker, including Docker load time, with no timed registry pushes or startup
checks. The script tests HTTP responses, Redis configuration, PostgreSQL
initialization SQL, or the program's output using the loaded images.

| Base | Unchanged: Docker / bpack (ms) | Independent edit: Docker / bpack (ms) |
| --- | ---: | ---: |
| Nginx stable Alpine | 2100 / 1296 | 1044 / 1096 |
| Redis 7 Alpine | 1902 / 1058 | 952 / 943 |
| PostgreSQL 17 Alpine | 2570 / 1650 | 1474 / 1657 |
| Node 22 Alpine | 2210 / 1385 | 1328 / 1407 |
| Python 3.13 slim | 2052 / 1328 | 1323 / 1358 |
| Ubuntu 24.04 | 1258 / 1053 | 1115 / 1137 |
| Alpine 3.22 | 692 / 604 | 995 / 958 |
| BusyBox 1.37 | 744 / 603 | 988 / 943 |
| Apache HTTP Server 2.4 Alpine | 830 / 631 | 980 / 1001 |
| Caddy 2 Alpine | 849 / 643 | 1056 / 1047 |

Medians of six alternating pairs per column, after warmup. Compare within
columns: the two phases were run separately under different host load. The
unchanged case checks matching runtime config and layer diff IDs. In the
initial shared-edit experiment (`edited`), the second builder won all 40
pairs: it could reuse the first builder's work. That diagnostic is excluded
from the table. The `fresh` phase (`--fresh-only` to run separately) gives
each builder its own random payload of the same length per pair and verifies
the bytes in both loaded images. `fresh_warmup` records its separate warmup.

On this host, bpack reused the existing Docker tag in all 60 unchanged
builds, with 29% less time across the ten images (geometric mean of median
time ratios). With real edits, neither client had a clear overall advantage:
bpack took 2% longer and eight of ten medians were within 5%.
