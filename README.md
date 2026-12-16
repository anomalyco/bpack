# bpack

Build Linux container images with [Blood](https://github.com/anomalyco/blood).
For a precompiled application in a `FROM scratch` image, bpack can read a
Dockerfile and write an OCI archive without a daemon, root, or Docker socket.
It writes OCI layouts locally and delegates more complex builds to standalone BuildKit.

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
# Build into the local OCI store.
target/bpack build -t demo:local ./context

# CI: refuse delegation, require no Docker socket, write an OCI archive.
target/bpack build --native -t demo:local -o type=oci,dest=demo.tar ./context
```

`build` accepts one local context, one `-t/--tag` (defaults to `:latest`
if the tag suffix is omitted), `-f/--file`, `--platform linux/amd64` or
`linux/arm64`, and either `--push` or `-o type=oci,dest=FILE` for an explicit
output. Use `dest=-` for an archive on stdout.

The default is an OCI image layout at
`$BPACK_STORE/<registry>/<repository>:<tag>`. `BPACK_STORE` defaults to
`$XDG_DATA_HOME/bpack/images` or `~/.local/share/bpack/images`. The printed
directory contains `oci-layout`, `index.json`, and content-addressed blobs.
Use a trusted store outside the build context. Rebuilds update the index;
unreferenced blobs are not garbage collected automatically. Use a disposable
`BPACK_STORE` in CI or export a single archive instead.

Neither backend calls Docker or uses the Docker socket. The former `--load`
option has been removed. To import an image into a runtime, use that runtime's
OCI import tools separately. `--native` guarantees no external builder.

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

### Standalone worker

For Dockerfiles with `RUN`, base images or other advanced instructions,
install the standalone [BuildKit](https://github.com/moby/buildkit) binaries
and [RootlessKit](https://github.com/rootless-containers/rootlesskit) on a
Linux host that supports unprivileged user namespaces and subuid/subgid
mappings. For example, with `XDG_RUNTIME_DIR` set, run in one terminal:

```sh
rootlesskit buildkitd --addr "unix://$XDG_RUNTIME_DIR/buildkit.sock" \
  --oci-worker=true --containerd-worker=false
```

In another:

```sh
export BUILDKIT_HOST="unix://$XDG_RUNTIME_DIR/buildkit.sock"
target/bpack build -t demo:local ./context
python3 apps/assembly/verify_worker.py target/bpack
```

A remote standalone worker also works when a CI runner can't create user
namespaces. Docker-backed BuildKit transports are rejected. Without `buildctl`
and a reachable worker, use the native subset or direct assembly below.

## Assemble files without a Dockerfile

```sh
target/bpack -t demo:local --copy ./server:/app/server --copy ./public:/app/public \
  --workdir /app --entrypoint /app/server --env PORT=8080 -- --verbose > demo.tar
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

## CLI benchmarks: local OCI layouts

`bench_cli.py` and `bench_images.py` compare the time to produce a usable
OCI layout. Both clients get independent output stores. Docker Buildx is a
benchmark opponent, not a dependency of bpack. Set `BUILDKIT_HOST` as above
and register that same standalone worker as a remote Buildx builder:

```sh
docker buildx create --name bpack-reference --driver remote "$BUILDKIT_HOST"
export BUILDX_BUILDER=bpack-reference
python3 bench_cli.py
python3 bench_images.py --smoke
docker buildx rm bpack-reference
```

Use Linux amd64, Python 3.9+ and a C compiler with static libc for the CLI
fixtures. `bench_images.py` builds on ten pinned official base images. Use
`--fresh-only` for independent edits or list names such as `nginx postgres`.
The optional `--smoke` imports both results into Docker after timing to test
the services. Verification is outside the timed region. JSON output is written to `target/cli-oci.json` and
`target/oci-images-*.json`.

Each case discards a warmup pair and alternates first builder over six pairs.
The timer includes CLI startup, context transfer, solve and OCI export. The
ten-image suite checks the OCI descriptors and config on each pair, checks
matching layer diff IDs for identical inputs, and inspects the copied payload
in both outputs for edits. Edit pairs use distinct random data of the same
length, so the second builder cannot reuse the first one's changed layer.
Both clients use the same standalone BuildKit worker for the ten-image suite.
The native scratch cases in `bench_cli.py` use Blood vs Buildx instead.
The previous `cli-linux-amd64.json` and `images-linux-amd64.json` measured
the retired Docker load workflow and aren't comparable with these timings.

### Standalone-worker results

[Raw data](benchmarks/oci-linux-amd64.json), Linux amd64, Blood 0.0.3,
Buildx 0.35.0 vs bpack, BuildKit 0.33.1 on one rootless OCI worker.
Both clients and the worker ran with trace export disabled to remove
machine-specific telemetry latency. Times are medians in milliseconds,
including local OCI export and excluding optional Docker imports.

| Official base | Unchanged: Buildx / bpack | Independent edit: Buildx / bpack |
| --- | ---: | ---: |
| Nginx stable Alpine | 186 / 125 | 355 / 289 |
| Redis 7 Alpine | 187 / 123 | 352 / 288 |
| PostgreSQL 17 Alpine | 199 / 136 | 326 / 267 |
| Node 22 Alpine | 187 / 131 | 465 / 419 |
| Python 3.13 slim | 201 / 132 | 558 / 490 |
| Ubuntu 24.04 | 185 / 122 | 474 / 409 |
| Alpine 3.22 | 186 / 126 | 480 / 410 |
| BusyBox 1.37 | 191 / 120 | 476 / 403 |
| Apache HTTP Server 2.4 Alpine | 189 / 132 | 339 / 279 |
| Caddy 2 Alpine | 184 / 122 | 344 / 290 |

All ten use the same underlying BuildKit execution backend on both sides.
On this host, bpack took 33% less time unchanged and 15% less with edits
(geometric mean of median time ratios). It won 119 of 120 timed pairs.
Each base image was already cached. First builds into an empty output store
split five wins each; these measurements don't predict cold pulls.
