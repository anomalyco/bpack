#!/usr/bin/env bash
set -euo pipefail
name=$1 tag=$2
docker load -i "$name.tar"
python3 "$(dirname "$0")/compare.py" --loaded "$name.tar" "$tag" "$(docker image inspect "$tag" --format '{{.Id}}')"
if [[ $name == alpine ]]; then
    docker run --rm --network none --pull never -i "$tag" <<'SH'
set -e
test "$(cat /etc/alpine-release)" = 3.22.8
test "$(stat -c %a /tmp)" = 1777
test "$(stat -c %g /etc/shadow)" = 42
test "$(echo test | tr a-z A-Z)" = TEST
SH
    exit
fi

net=$(docker network create --internal "assembly-test-$$")
cleanup() {
    local status=$?
    if [[ -n ${id:-} ]]; then
        if [[ $status != 0 ]]; then docker logs "$id" || :; fi
        docker rm -fv "$id" >/dev/null
    fi
    docker network rm "$net" >/dev/null
}
trap cleanup EXIT
client() {
    docker run --rm --pull never --network "$net" --entrypoint "$1" "$tag" "${@:2}"
}

if [[ $name == nginx ]]; then
    id=$(docker run -d --network "$net" --network-alias server --pull never "$tag")
    docker exec "$id" nginx -v 2>&1 | grep -F 'nginx/1.28.3'
    client /usr/bin/wget -T 5 -qO- http://server/ | grep -Fx 'hello from blood'
    docker stop -t 5 "$id" >/dev/null
    docker logs "$id" 2>&1 | grep -F 'GET / HTTP' | grep ' 200 '
    test "$(docker inspect -f '{{.State.ExitCode}}' "$id")" = 0
else
    # Only used on this isolated network. Keep Redis protected mode on.
    export REDISCLI_AUTH
    REDISCLI_AUTH=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
    id=$(docker run -d --network "$net" --network-alias server --pull never "$tag" --requirepass "$REDISCLI_AUTH")
    redis() {
        docker run --rm --network "$net" --pull never -e REDISCLI_AUTH \
            --entrypoint /usr/bin/redis-cli "$tag" -h server "$@"
    }
    ready() {
        for i in {1..10}; do
            if redis ping | grep -Fx PONG; then return; fi
        done
        return 1
    }
    ready
    docker exec "$id" redis-server --version | grep -F 'v=8.0.4'
    test "$(docker exec "$id" id -u)" = 1001
    redis set proof blood | grep -Fx OK
    redis save | grep -Fx OK
    docker exec "$id" sh -c 'test -s /data/dump.rdb'
    docker restart -t 5 "$id" >/dev/null
    ready
    redis get proof | grep -Fx blood
fi
