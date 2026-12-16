# bpack

A standalone Linux executable that packages files into OCI container images.
Written in [Blood](https://github.com/anomalyco/blood). No daemon, external
builder, registry, helper programs, or shared libraries are required at runtime.

## Package a binary

```sh
bpack -t demo:local --copy ./server:/app/server \
  --workdir /app --entrypoint /app/server > demo.tar
```

This creates a scratch image. Include any runtime libraries, certificates and
other files your app needs, or start with a statically linked executable.
A directory mapping such as `--copy ./rootfs:/` packages a complete prepared
filesystem. Mappings use `source:/destination` and may not overlap.

## Build a Dockerfile

For a context containing a `server` executable and this `Dockerfile`:

```dockerfile
FROM scratch
WORKDIR /app
COPY server ./
ENTRYPOINT ["/app/server"]
```

```sh
bpack build -t demo:local ./context
bpack build -t demo:local -o type=oci,dest=demo.tar ./context
```

The default is an OCI layout directory, printed on stderr. It lives under
`$BPACK_STORE/<registry>/<repository>:<tag>`; the default store is
`$XDG_DATA_HOME/bpack/images` or `~/.local/share/bpack/images`. Old blobs
remain until the store is removed. For a single tar archive, use
`-o type=oci,dest=FILE` or `-o type=oci,dest=-` for stdout. Keep outputs
outside the context. `-f` selects a Dockerfile; `--platform linux/amd64`
(default) or `--platform linux/arm64` sets metadata, not cross-compilation.

**Supported subset:** single-stage `FROM scratch`, literal non-overlapping
`COPY`, simple `WORKDIR`, `ENV KEY=value`, `USER`, `STOPSIGNAL`, a single
TCP `EXPOSE`, and JSON-array `CMD` and `ENTRYPOINT`. Unsupported builds
fail explicitly. There is no fallback. No `RUN`, pulling base images,
multistage builds, `.dockerignore`, or pushing to registries. Compile your
application first, then package the result. `--native` is accepted but
redundant.

The direct CLI also accepts `--owner /path=uid:gid` for individual entries,
`--arch`, `--env`, `--user`, `--volume`, `--expose`, `--stop-signal`, and
arguments after `--` for the default command.

## Format and constraints

- One uncompressed layer, sorted per directory, epoch timestamps, numeric
  owners (default `0:0`), mode bits, hardlinks within an owner, symlinks,
  and Linux `user.*` extended attributes. The in-tree writer emits USTAR
  with PAX records for long names, large numbers and extended attributes.
- The layer is buffered in memory plus the current input file. Supply
  trusted, stable UTF-8 trees. Hidden files are included. Explicit sources
  in direct mode resolve symlinks on the host; nested symlinks are preserved.
- Output tar files include both an OCI image layout and a Docker-compatible
  `manifest.json` referencing the same blobs. Importing into a runtime is a
  separate operation.

## Build and test

Building from source requires the Blood toolchain with its standard library
(tested on Linux x86-64 with Blood 0.0.3), Clang and static system libraries.
No third-party Blood packages are used. `build.sh` compiles LLVM IR and
links a static executable at `target/bpack`.

```sh
./build.sh
target/bpack --help
python3 apps/assembly/verify.py target/bpack
sh apps/assembly/isolated.sh
```

The Python test uses the standard library. The isolation test requires
unprivileged user namespaces and `chroot`; it packages the binary from an
empty root containing only the binary and Dockerfile, then verifies the
result outside that root.

## Optional examples and comparisons

`bash apps/assembly/examples.sh` stages digest-pinned Alpine, Nginx and Redis
payloads with curl and GNU tar, then builds three scratch images. These are
custom examples, not the official images. All staging happens outside bpack.

`SMOKE=1` uses Docker as an independent runtime to test the images. `COMPARE=1`
compares the filesystem and runtime configuration with Docker Buildx.
`BENCH=1` adds repeated archive-export timings and synthetic small-file and
128 MiB workloads. Only these optional comparisons require Docker. Historical
data in `benchmarks/` predates the standalone implementation and does not
describe this version.
