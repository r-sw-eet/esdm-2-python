#!/usr/bin/env bash
# The real stores of the tests: PostgreSQL, EventSourcingDB, MongoDB and a MongoDB with a login, data in memory.
# Usage: eval "$(scripts/stores.sh up)"   then   scripts/stores.sh down
set -euo pipefail

prefix="${ESDM2PYTHON_TEST_PREFIX:-esdm2python-test}"
token=secret

down() {
    docker ps -aq --filter "name=^${prefix}-" | xargs -r docker rm -f -v >/dev/null
}

port() {
    docker port "${prefix}-$1" "$2/tcp" | head -1 | sed 's/.*://'
}

wait_for() {
    for _ in $(seq 120); do
        if "$@" >/dev/null 2>&1; then return 0; fi
        sleep 0.5
    done
    echo "no answer from: $*" >&2
    exit 1
}

up() {
    down
    run() { docker run -d --name "${prefix}-$1" "${@:2}" >/dev/null; }
    run pg -p 127.0.0.1::5432 --tmpfs /var/lib/postgresql/data -e POSTGRES_USER=app -e POSTGRES_PASSWORD=app \
        -e POSTGRES_DB=app postgres:16-alpine -c max_connections=400 -c fsync=off
    run esdb -p 127.0.0.1::3000 --tmpfs /tmp:mode=1777 thenativeweb/eventsourcingdb:1.3.0 run --api-token="$token" \
        --data-directory-temporary --http-enabled --https-enabled=false
    run mongo -p 127.0.0.1::27017 --ulimit nofile=64000:64000 --tmpfs /data/db mongo:7 --setParameter enableTestCommands=1
    run mongo-auth -p 127.0.0.1::27017 --tmpfs /data/db -e MONGO_INITDB_ROOT_USERNAME=app \
        -e MONGO_INITDB_ROOT_PASSWORD=app mongo:7
    wait_for docker exec "${prefix}-pg" pg_isready -h 127.0.0.1 -U app -d app
    wait_for docker exec "${prefix}-mongo" mongosh --quiet --eval 'db.adminCommand("ping").ok'
    wait_for docker exec "${prefix}-mongo-auth" mongosh --quiet -u app -p app --eval 'db.adminCommand("ping").ok' 127.0.0.1
    wait_for curl -fsS "http://127.0.0.1:$(port esdb 3000)/api/v2/system/ping"
    cat <<ENV
export ESDM2PYTHON_TEST_PREFIX=$prefix
export ESDM2PYTHON_TEST_PG=127.0.0.1:$(port pg 5432)
export ESDM2PYTHON_TEST_ESDB=http://127.0.0.1:$(port esdb 3000)
export ESDM2PYTHON_TEST_MONGO=mongodb://127.0.0.1:$(port mongo 27017)
export ESDM2PYTHON_TEST_MONGO_AUTH="mongodb://app:app@127.0.0.1:$(port mongo-auth 27017)/?authSource=admin"
ENV
}

case "${1:-}" in
    up) up ;;
    down) down ;;
    *) echo "usage: stores.sh up|down" >&2; exit 64 ;;
esac
