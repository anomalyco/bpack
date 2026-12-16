#!/usr/bin/env bash
# Run from repo root on Linux x86_64. SMOKE=1 and COMPARE=1 need Docker.
set -euo pipefail
here=$(dirname "$(realpath "$0")")
bin=$(realpath "${1:-target/bpack}")
mkdir -p target/real
cd target/real
base=https://dl-cdn.alpinelinux.org/alpine/v3.22
fetch() {
    if [[ ! -f "$1" ]]; then
        mkdir -p "$(dirname "$1")"
        curl -fsSL "$base/$2" -o "$1"
    fi
    echo "$3  $1" | sha256sum -c -
}
fetch alpine.tgz releases/x86_64/alpine-minirootfs-3.22.8-x86_64.tar.gz 2d7f46af9b7e86ad64ebeba3fe9b75b62dd5b259e708afb2ab21268f627696e5
apk() {
    fetch "pkgs/$1.apk" "$2/x86_64/$1.apk" "$3"
    tar -xpf "pkgs/$1.apk" -C "$root" --exclude='./.*' --exclude='.*' --warning=no-unknown-keyword
}
scratch=$(mktemp -d "$PWD/inputs.XXXXXX")
trap 'rm -rf "$scratch"' EXIT
for name in alpine nginx redis; do
    root=$scratch/$name
    mkdir "$root"
    tar -xpf alpine.tgz -C "$root"
    tag=bpack-demo/$name:3.22
    args=(-t "$tag" --copy "$root:/" --owner /etc/shadow=0:42)
    case $name in
        alpine) args+=(-- /bin/sh) ;;
        nginx)
            apk pcre2-10.46-r1 main e0e0e3c5f3b4a37a77799a7367bb40dd38596be55f56f3bc60f2cb4b584f842c
            apk nginx-1.28.3-r12 main c4181ad9f0fb326564ef79268e5a6f06432f15769c51b8dc14628df9952b241a
            # Use the binary and libraries with our own runtime layout, not APK service files.
            rm -rf "$root/var/lib/nginx" "$root/var/www/localhost" "$root/etc/logrotate.d/nginx"
            mkdir -p "$root/usr/share/nginx/html" "$root/etc/nginx/conf.d"
            ln -s /dev/stdout "$root/var/log/nginx/access.log"
            ln -s /dev/stderr "$root/var/log/nginx/error.log"
            cat > "$root/etc/nginx/nginx.conf" <<'CONF'
user nobody;
pid /run/nginx.pid;
error_log /var/log/nginx/error.log notice;
events {}
http {
    access_log /var/log/nginx/access.log;
    client_body_temp_path /tmp/body;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    include /etc/nginx/conf.d/*.conf;
}
CONF
            cat > "$root/etc/nginx/conf.d/default.conf" <<'CONF'
server {
    listen 80;
    location / { root /usr/share/nginx/html; }
}
CONF
            echo 'hello from blood' > "$root/usr/share/nginx/html/index.html"
            args+=(--expose 80 --stop-signal SIGQUIT --entrypoint /usr/sbin/nginx -- -g 'daemon off;') ;;
        redis)
            apk libgcc-14.2.0-r6 main 04f3467bc967e705221a843fe4d3de5850db826e571686e0c0ed453d38cb5c59
            apk libstdc++-14.2.0-r6 main 939f7c99898f3e8154207a17f4acbe8bc40437e1bb1b43f5525620ca9e452a2e
            apk redis-8.0.4-r0 community 4d588bf457e9a749f381558a9e92df6e68eac260469c45ee03219895d2fe6510
            rm -rf "$root/var/lib/redis" "$root/var/log/redis" "$root/etc/sentinel.conf" "$root/etc/logrotate.d/redis"
            echo 'redis:x:1001:1001:Redis:/data:/sbin/nologin' >> "$root/etc/passwd"
            echo 'redis:x:1001:' >> "$root/etc/group"
            args+=(--user 1001:1001 --workdir /data --owner /data=1001:1001 --volume /data --expose 6379 --entrypoint /usr/bin/redis-server) ;;
    esac
    # Normalize once for both builders, outside the timed region.
    find "$root" -exec touch -h -d @0 {} +
    "$bin" "${args[@]}" > "$scratch/$name.tar"
    mv "$scratch/$name.tar" "$name.tar"
    if [[ ${COMPARE:-0} == 1 || ${BENCH:-0} == 1 ]]; then
        python3 "$here/compare.py" "$root" "$name.tar" "$bin" "${args[@]}"
    fi
    if [[ ${SMOKE:-0} == 1 ]]; then
        bash "$here/smoke.sh" "$name" "$tag"
    fi
done
if [[ ${BENCH:-0} == 1 ]]; then
    python3 "$here/compare.py" --scale "$scratch" "$bin"
fi
