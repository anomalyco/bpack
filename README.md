# bpack

Build Linux OCI images from Dockerfiles without Docker, BuildKit, a daemon,
or a separate container runtime. `bpack` is a statically linked Linux binary.
It executes `RUN` with Linux namespaces, using programs **inside the stage**.

This is an experimental replacement for a subset of `docker build`. The
result is an OCI layout or tar archive, not a tag in a Docker daemon.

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

### Supported today

- `FROM scratch`, previous stages, local bpack tags, or public registry
  tags and SHA-256 digests. Anonymous HTTPS pulls, Docker Hub shorthand,
  Linux amd64/arm64 platform selection and gzip or uncompressed layers.
- `COPY` with stage names or numbers, multiple sources, globs, JSON arrays,
  numeric `--chown` and octal `--chmod`. Common `.dockerignore` patterns
  including `**` and `!`, and Dockerfile-specific ignore files.
- Shell and JSON `RUN`, `RUN --network=none`, `SHELL`, `ARG`, `ENV`,
  `WORKDIR`, `LABEL`, `USER` for runtime metadata, `CMD`, `ENTRYPOINT`,
  `VOLUME`, `EXPOSE` and `STOPSIGNAL`.
- `-f`, one `-t`, `--target`, `--build-arg KEY=VALUE`, `--platform`,
  `--no-cache`, `--network=none`, `--pull` and OCI output.
- Cached base blobs and RUN results. `--pull` resolves registry references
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
order through the selected target. No private registry login, push, `ADD`,
secret/cache mounts, heredocs, `ONBUILD`, emulation or multi-platform
indexes as output. Network pulls need a trusted CA bundle and DNS.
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

Linux x86-64, Blood 0.0.3 with its standard library, Go 1.26 with cgo, Clang
and static system libraries. Blood handles the CLI, Dockerfile instruction
parsing, scratch fast path and direct assembly. The linked `engine/` Go code
implements staged Dockerfile evaluation, registry transport, OCI layers and
Linux execution, with a small C binding for the loopback interface. There
are no external Go modules or third-party Blood packages. Only the resulting
`target/bpack` executable is needed on the build machine.

```sh
./build.sh
target/bpack --help
(cd engine && go test ./... && go vet ./...)
python3 apps/assembly/verify.py target/bpack
sh apps/assembly/isolated.sh
```

`isolated.sh` tests scratch assembly inside an empty root containing only
the executable and a Dockerfile. `verify_run.py` exercises a public Alpine
pull, local base, multi-stage RUN, ignores, target selection, build arguments,
cache invalidation, deletions and a failed build with an empty `PATH`.

```sh
python3 apps/assembly/verify_run.py target/bpack
# On Linux with subordinate ID ranges configured, test ten pinned Dockerfiles:
unshare --map-auto --map-root-user -m python3 apps/assembly/verify_images.py --no-cache
```

The second test uses `unshare` only to set up the test environment with
multiple mapped IDs. It checks the injected payloads in the output archives.
The pinned recipes are in `benchmarks/oci-linux-amd64.json`. Historical
timings in that directory predate the current in-process engine.

`apps/assembly/examples.sh` separately stages digest-pinned Alpine, Nginx
and Redis package payloads for direct assembly. Its optional `SMOKE=1`
and `COMPARE=1` modes use Docker externally as a consumer or reference.
