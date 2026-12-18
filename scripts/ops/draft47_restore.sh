#!/usr/bin/env bash
# Exercise rollback in an existing disposable stage only. No database recreation.
set -euo pipefail
umask 077
project=${1:?stage project required}
[[ "$project" =~ ^stage47x[a-z0-9]+$ ]]
export DRAFT47_STAGE_IMAGE=sha256:66f7b9136bc53c4af6513fd55efc87aaf40739e0381a25308fdcf4cf8e96c340
export STAGE_PROFILE=minutes-draft-47 DRAFT47_FULL=1
stage() { docker compose --env-file /dev/null -p "$project" -f compose.draft47-stage.yaml "$@"; }
for service in db worker api analysis-worker; do
    id=$(stage ps -q "$service")
    test "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$id")" = "$PWD"
done
db=$(stage ps -q db)
test "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$db")" = none
probe(){
    for _ in {1..30}; do
        if stage exec -T worker python -IB -c 'import socket;socket.create_connection(("127.0.0.1",8080),1).close()' 2>/dev/null; then break; fi
        sleep 1
    done
    test "$(stage ps -q db)" = "$db"
    stage exec -T worker python -B draft47_long.py "$1" | awk '/^snapshot /{print $2}'
}
before=$(probe check)
[[ "$before" =~ ^[0-9a-f]{64}$ ]]
for mode in rollback check; do
    extra=()
    if [[ "$mode" == rollback ]]; then extra=(-f compose.draft47-rollback.yaml); fi
    stage "${extra[@]}" up -d --no-deps --force-recreate --pull never api worker analysis-worker >/dev/null 2>&1
    for service in api worker analysis-worker; do
        id=$(stage ps -q "$service")
        test "$(docker inspect -f '{{.Image}}' "$id")" = "$DRAFT47_STAGE_IMAGE"
        if [[ "$mode" == rollback ]]; then
            stage exec -T "$service" python -B -c 'import importlib.util;assert importlib.util.find_spec("app.draft47") is None'
        fi
    done
    test "$(probe "$mode")" = "$before"
    echo "$mode snapshot_equal $before"
done
