# bpack

Build Linux OCI images in [Blood](https://github.com/anomalyco/blood) from Dockerfiles without Docker, BuildKit, a daemon,
or a separate container runtime. `bpack` is a statically linked Linux binary.
It executes `RUN` with Linux namespaces, using programs **inside the stage**.

This is an experimental replacement for a subset of `docker build`. The
result can be a local OCI layout, tar archive or published registry image.
The following features describe this checkout; the registry-pinned Thorn
release may lag it.

## Install with Thorn

On Linux x86-64, [Thorn](https://github.com/anomalyco/thorn) builds bpack
from source and installs the static binary.

```sh
thorn registry update
thorn install bpack
bpack --help
```

## Use as a Blood library

`lib/oci` is a self-contained Blood package with `caps: []`. Copy that directory
into a Blood workspace, include it in the workspace members and add
`Dep { name: "oci" }` to the consuming package. No FFI permission, private
packages, CLI, filesystem or environment are needed for this example:

```blood
fn package_app(bytes: Vec<u8>) -> oci.Bundle fails { oci.Invalid } {
    let opts = oci.Options { tag: oci.full_name("demo:v1")?, entry: ["/app"] }
    oci.build(opts, [oci.File { path: "/app", mode: 493, data: bytes.clone() }])?
}
```

The bundle contains a tar archive, its uncompressed layer, and the config and
manifest JSON and raw SHA-256 hex IDs (`image.cid`, `image.mid`). For large
payloads, use `oci.pack` and `oci.describe` to skip allocating a second copy
in the archive. `oci.index` builds a deterministic multi-platform index from
`oci.PlatformManifest` values in memory. See [the independent consumer](examples/embedded/example.blood).

`lib/bpack` adds Dockerfile parsing and the Linux build engine. This package
requires `oci`, the pinned Blood packages from `build.sh` and FFI permission.
`bpack.instructions(text)` parses without doing I/O. `bpack.build(move job)`
takes a `bpack.Build` with explicit context, store, tag and options. It returns
a `Receipt` with `config`, `manifest` (both `sha256:`-prefixed) and `location`.
Use `bpack.image_name` to normalize names for the store APIs. See
[the typed build test](lib/bpack/worker_tests.blood) for service wiring.

The engine does real I/O. General builds fork a worker inside the calling
program; the worker owns namespace changes and registry children. Use a
single-threaded, fork-capable Linux host for these builds. Progress and RUN
output use stderr. The [CLI](apps/cli/main.blood) handles flags, store defaults,
digest files and exit codes.

## Build a Dockerfile

```dockerfile
FROM alpine:3.22 AS build
ARG MESSAGE=hello
WORKDIR /src
COPY . .
RUN mkdir -p /out && echo "$MESSAGE" > /out/index.html

FROM nginx:stable-alpine
COPY --from=build /out/ /usr/share/nginx/html/
```

```sh
bpack build -t site:local --build-arg MESSAGE=welcome .
bpack build -f Dockerfile --target build -t intermediate .
bpack build -t site:local -o type=oci,dest=../site.tar .
```

`bpack build .` also works without a tag. Untagged images use the config
digest as a generated tag. The default output is a directory under
`$BPACK_STORE/<registry>/<repository>:<tag>`, printed on stderr. The store
defaults to `$XDG_DATA_HOME/bpack/images` or `~/.local/share/bpack/images`.
Use a trusted store outside your context. To stream a tar on stdout, pass
`-o type=oci,dest=-`. Progress and the output from `RUN` go to stderr.

### Publish and manage images

```sh
export REGISTRY_AUTH_FILE=/path/outside/context/auth.json
bpack build -t registry.example.org/team/site:v1 \
  -t registry.example.org/team/site:stable --label revision=abc \
  --iidfile ../image.id --push --digestfile ../published.digest .

bpack images
bpack inspect registry.example.org/team/site:v1
bpack tag registry.example.org/team/site:v1 preview:local
bpack push preview:local registry.example.org/team/site:preview
bpack rmi preview:local
bpack prune --dry-run
```

`--authfile` overrides `REGISTRY_AUTH_FILE`. Supply a containers `auth.json`
or Docker `config.json` with inline `auths` entries. No external credential
helpers or login command. Basic and Bearer challenges are supported; credentials
are sent only to the registry itself or Docker Hub's token endpoint for Hub
images. Use explicit registry hostnames for pushes. HTTPS is the default;
explicit `http://127.0.0.1:PORT/...` is available for local testing.

Push checks for existing blobs, uploads missing ones and verifies the published
digest. `--iidfile` records the local config ID. `--digestfile` records the
manifest or index digest after successful publication. Tags publish sequentially;
a failure can leave earlier tags published. Retry with `bpack push` from the
local store. Multiple tags and `--push` require local layout output.

`inspect` prints JSON with verified manifests and configs. `prune` removes
unreferenced blobs from existing image layouts after verifying their reachable
content. It takes an exclusive store lock and preserves named images and build
caches. A dry run lists the same paths without deleting them.

### Multi-platform images

```sh
bpack build --platform linux/amd64 -t site:amd64 .
bpack build --platform linux/arm64 -t site:arm64 .
bpack manifest create site:release site:amd64 site:arm64
bpack push --digestfile ../index.digest site:release registry.example.org/team/site:v1
```

`manifest create` combines local images into a self-contained OCI index,
orders entries by platform and rejects duplicates. Use `FROM --platform=$BUILDPLATFORM`
for native compiler stages and `ARG TARGETARCH` to select cross-compiler output.
The image architecture alone does not cross-compile binaries or emulate a CPU.

### Read-only build inputs

```dockerfile
RUN --mount=type=bind,source=vendor/tools,target=/tools cp /tools/helper /usr/local/bin/
```

Use a local context directory as a read-only input for one `RUN`. `source`
(default `.`) is relative to the context. The snapshot follows the same
ignore rules as `COPY`. Its contents and mode changes invalidate the cached
step. Only files the command writes outside the mount enter the layer.
File mounts, `from=` and writable binds are unsupported.

### Package caches

```dockerfile
RUN --mount=type=cache,id=npm,target=/root/.npm,sharing=locked npm ci
```

Cache mounts persist in the store across builds, including `--no-cache`.
Changing the mount ID or target invalidates the RUN result. Cache contents
are excluded from the result key and image layers. The default is `sharing=shared`;
use `locked` for tools requiring exclusive access. Use distinct IDs for caches
that are incompatible across projects or platforms.

### Supported today

- `FROM scratch`, previous stages, local bpack tags, or registry
  tags and SHA-256 digests. Anonymous or authenticated pulls, Docker Hub shorthand,
  Linux amd64/arm64 platform selection and gzip or uncompressed layers.
- `COPY` from stages or other images, multiple sources, globs, JSON arrays,
  numeric or named `--chown` and octal `--chmod`. Local non-archive `ADD` and
  heredocs for `COPY`, `ADD` and `RUN`.
- `Containerfile` before `Dockerfile`. Ignore rules support `**` and `!`.
  First existing file wins: explicit `--ignorefile`, file-specific
  `.dockerignore`, file-specific `.containerignore`, context `.containerignore`,
  then context `.dockerignore`.
- Shell and JSON `RUN`, `RUN --network=none`, `SHELL`, `ARG`, `ENV`,
  `WORKDIR`, `LABEL`, `USER` for runtime metadata, `CMD`, `ENTRYPOINT`,
  `VOLUME`, `EXPOSE`, `STOPSIGNAL`, `MAINTAINER` (authors label) and
  `HEALTHCHECK` (Docker metadata; OCI consumers may ignore it).
- `bud` alias, `-f`, repeated `-t`, `--target`, `--build-arg KEY=VALUE`, `--platform`,
  `--no-cache`, `--network=none`, `--pull` and OCI output.
- Cached base blobs and RUN results. Where supported, the builder mounts
  unpacked bases as read-only lower layers in a private OverlayFS namespace.
  Other hosts extract into disposable stage directories. A warm layout
  reuses verified blobs while inode, device, size and ctime still match. `--pull` resolves registry references
  again. `--no-cache` re-executes RUN; it does not force downloading base
  layers. Cached RUN results depend on parent layers, command, environment,
  working directory, network mode and the ID mapping, not the current state
  of network resources. There is no automatic cache eviction.

### Execution requirements and limits

Use trusted Dockerfiles, base images, local contexts and build stores. This
is not a hardened isolation boundary for untrusted jobs. `RUN` needs a
native-architecture stage, `/proc`, standard Linux devices and permission
to create user, mount, PID, UTS and IPC namespaces. Some CI sandboxes disable
these. There is no fallback to running a command directly on the host.
Default networking uses the host network. `--network=none` puts RUN steps
in a separate network namespace with loopback only. Registry pulls happen
outside the RUN network.

As an ordinary user, the runner maps a single UID/GID. Ownership in the
materialized build tree cannot represent other users in that mode. For
commands that need to `chown` files to other users, start bpack in an
environment that already provides a mapped root and a subordinate UID/GID
range. bpack uses up to 65,536 mapped IDs. `RUN` after a non-root `USER` is
not supported. The final `USER` is honored in the output configuration.

This is not complete Dockerfile syntax. Stages are built in declaration
order through the selected target. Remote or archive `ADD`, secret mounts,
`ONBUILD`, and emulation are unsupported. Network pulls use TLS 1.3, IPv4 DNS, and `/etc/ssl/certs/ca-certificates.crt`.
Blobs are currently limited to 1 GiB compressed and 2 GiB decompressed.
`--native` explicitly restricts the build to the original Blood-only
scratch packaging path; omit it for general Dockerfiles.

## Package existing files

```sh
bpack -t demo:local --copy ./server:/app/server \
  --workdir /app --entrypoint /app/server > demo.tar
```

Direct mode creates a scratch image. Include any runtime libraries,
certificates and other files your app needs. `--copy ./rootfs:/` packages
a complete prepared filesystem. Use non-overlapping `source:/destination`
mappings. All files, including hidden files, are included. Explicit sources
in this mode resolve symlinks on the host; nested symlinks are preserved.

The Blood-only fast path emits one uncompressed layer with epoch timestamps,
numeric owners (default `0:0`), mode bits, hardlinks within an owner, symlinks,
and Linux `user.*` extended attributes. The layer is buffered in memory.
The in-tree writer emits USTAR with PAX records. `--owner /path=uid:gid`
sets an individual owner. Run `bpack --help` for the other packaging flags.

## Source build

Linux x86-64, Blood 0.0.19, Clang, static system libraries, curl and GNU tar.
All bpack implementation code is Blood. `build.sh` fetches the pinned Blood
`v0.0.19` package sources from [anomalyco/blood](https://github.com/anomalyco/blood)
(verified by SHA-256; set `BLOOD_ROOT` to a local checkout for offline builds),
compiles the Blood compiler's LLVM IR shards, then links them statically. No
other language runtime or external builder is bundled. Linux interfaces such as
namespaces, file metadata and DNS are called through Blood's FFI. The shell
script and Python checks are development tools only.

```sh
./build.sh
target/bpack --help
blood check lib/oci lib/bpack apps/cli examples/embedded
blood test lib/oci
blood test examples/embedded
blood test lib/bpack
python3 apps/assembly/verify_ignore.py target/bpack
python3 apps/assembly/verify_store.py target/bpack
python3 apps/assembly/verify_registry.py target/bpack
python3 apps/assembly/verify.py target/bpack
sh apps/assembly/isolated.sh
```

`isolated.sh` tests scratch assembly inside an empty root containing only
the executable and a Dockerfile. `verify_run.py` exercises a public Alpine
pull, local base, multi-stage RUN, ignores, target selection, build arguments,
cache invalidation, deletions and a failed build with an empty `PATH`.

```sh
python3 apps/assembly/verify_run.py target/bpack
python3 apps/assembly/verify_mounts.py target/bpack
python3 apps/assembly/verify_platform.py target/bpack
# On Linux with subordinate ID ranges configured, test ten pinned Dockerfiles:
unshare --map-auto --map-root-user -m python3 apps/assembly/verify_images.py --no-cache
```

The pinned image test uses `unshare` only to set up the test environment with
multiple mapped IDs. It checks the injected payloads in the output archives.
The pinned recipes are in `benchmarks/oci-linux-amd64.json`. The benchmarks below predate the library split and registry push support.

`apps/assembly/examples.sh` separately stages digest-pinned Alpine, Nginx
and Redis package payloads for direct assembly. Its optional `SMOKE=1`
and `COMPARE=1` modes use Docker externally as a consumer or reference.

## Performance

[Measurements](benchmarks/blood-linux-amd64.json) from the all-Blood
implementation, Docker 29.6.1 / Buildx 0.35.0, Linux amd64, Ryzen 9 9900X.
`python3 benchmarks/standalone.py` runs the ten pinned Dockerfiles above
against the default Docker builder. It requires Docker **only as the
competitor**. bpack runs with an empty `PATH` and `/run` masked, and its
timings include the outer `unshare` setup. Both programs produce local OCI
layouts in independent stores. The script compares runtime configurations,
checks descriptors against their SHA-256 digests and sizes, and verifies the
injected payload after each pair. Runtime import and validation aren't timed.

| Rebuild (six pairs per image) | Geometric mean speedup | Range of median speedups |
| --- | ---: | ---: |
| Identical inputs | 26.3× | 23.2–30.2× |
| One changed payload | 11.7× | 3.2–20.9× |
| One changed payload, `--no-cache` | 7.1× | 3.1–13.7× |

Both sides got the same inputs and alternated running first. An edit reran
`RUN` on five images and reused it on the other five where `RUN` precedes
`COPY`. `--no-cache` reran every command, keeping downloaded layers and
unpacked base images. **These are rebuild numbers.** Docker won all ten
warmups: it had cached bases while bpack started with a new store for each
image. The separate cold-pull results follow. Times are for these
small application changes, not arbitrary compilations or image pushes.

### Cold base images

[Optimized samples](benchmarks/cold-parallel-linux-amd64.json) ·
[Sequential baseline](benchmarks/cold-linux-amd64.json) · [Harness](benchmarks/cold.py)

| Base | Docker Buildx | bpack | Speedup |
| --- | ---: | ---: | ---: |
| Caddy | 1.889 s | 1.079 s | 1.75× |
| Redis | 1.880 s | 1.072 s | 1.75× |
| Nginx | 2.119 s | 1.206 s | 1.76× |
| PostgreSQL | 3.801 s | 2.978 s | 1.28× |
| Apache HTTP Server | 2.225 s | 1.285 s | 1.73× |

Run `python3 benchmarks/cold.py`. Each of six alternating pairs per image
uses a fresh bpack store and a disposable Docker container builder with
zero cached bytes. Both use `--pull --no-cache`. Medians include registry
downloads, unpacking, RUN, COPY and local OCI export. Builder bootstrap,
verification and cleanup are outside the timer. The cold test uses Docker's
container driver to isolate caches, unlike the warm test's default driver.

bpack starts the largest blobs first and fetches up to six concurrently,
with a 256 MiB budget for declared sizes in flight (larger blobs run alone).
Every blob is verified before the reference is published. Layers are still
applied in manifest order. On this host, bpack won 27 of 30 pairs and took
39% less time than Docker across the five images (geometric mean of median
time ratios). The sequential version took 14.6% longer than Docker. Results
include network latency and will vary with registry and host conditions.

### Rootless Podman, `--no-cache`

[Raw data](benchmarks/podman-linux-amd64.json) · [Harness](benchmarks/podman.py)

Median seconds, Linux amd64, Podman 6.1.4 with overlay storage and crun.
Every build executes the Dockerfile instructions again. Each row compares
bpack's local OCI layout with a normal local Podman build and with a direct
Podman OCI layout export (`-t oci:…`). No subsequent import is timed.

| Base | Empty: bpack | Podman local | Podman OCI | Pre-pulled: bpack | Podman local | Podman OCI |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Caddy | 1.162 | 1.994 | 2.275 | 0.054 | 0.697 | 0.903 |
| Redis | 0.948 | 2.005 | 2.266 | 0.044 | 0.841 | 1.101 |
| Nginx | 1.164 | 1.977 | 2.280 | 0.059 | 0.711 | 1.005 |
| PostgreSQL | 3.043 | 4.419 | 5.279 | 0.083 | 0.750 | 1.411 |
| Apache (control) | 1.267 | 2.039 | 2.319 | 0.096 | 0.662 | 0.903 |

Run `python3 benchmarks/podman.py` and then `python3 benchmarks/podman.py --apache-control`.
The six trials rotate through all six orders. Each starts with three fresh,
independent stores, pulls the same digest-pinned base, then builds again
with a new payload on the populated stores. Engine initialization and output
checks are outside timing. All three use `--network=none` for RUN. Podman
local retains a runnable image in its own storage; OCI export can incur
additional compression and I/O. The harness checks runtime configuration
and the copied file. It needs an existing rootless Podman installation with
registry policy for public Docker Hub images and mapped subordinate IDs.

The original Apache config test spent about five seconds trying to resolve
Podman's generated hostname offline. For the table and aggregate comparison
we used `httpd -t -C "ServerName localhost"` on both sides. The original
samples remain under `images.httpd`; the rerun is `apache_control`.
Across these five cases bpack took 41% less time than local Podman from
empty stores and 91% less with pre-pulled bases (geometric means of the
median ratios). These Dockerfiles run short checks, not large compilations.

### Rootless Buildah, `--no-cache`

[Raw data](benchmarks/buildah-linux-amd64.json) · [Harness](benchmarks/podman.py)

`python3 benchmarks/podman.py --engine buildah` uses the same five recipes,
Apache hostname control, six orders, independent stores and output checks
as the Podman comparison. Buildah 1.46.0, Linux amd64, overlay and crun.
Median seconds; local means `buildah build` to container storage and OCI
means `buildah build -t oci:…` to an OCI layout like bpack's.

| Base | Empty: bpack | Buildah local | Buildah OCI | Pre-pulled: bpack | Buildah local | Buildah OCI |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Caddy | 1.065 | 1.353 | 1.487 | 0.052 | 0.252 | 0.215 |
| Redis | 0.920 | 1.267 | 1.407 | 0.044 | 0.253 | 0.223 |
| Nginx | 1.136 | 1.412 | 1.644 | 0.057 | 0.232 | 0.204 |
| PostgreSQL | 3.322 | 3.216 | 4.153 | 0.083 | 0.249 | 0.218 |
| Apache | 1.296 | 1.477 | 1.845 | 0.094 | 0.248 | 0.219 |

Compared with local Buildah, bpack took 16% less time starting empty and
74% less with pre-pulled bases (geometric means of median ratios).
Local Buildah was faster on the cold PostgreSQL median. Comparing OCI
layout to OCI layout, bpack took 29% and 71% less time respectively.
