#!/usr/bin/env bash
# From a clean project root on Bender. Synthetic fixture only, no inference.
set -euo pipefail
umask 077
test "$#" = 1
proof=$1
export DRAFT47_STAGE_IMAGE=sha256:66f7b9136bc53c4af6513fd55efc87aaf40739e0381a25308fdcf4cf8e96c340
export STAGE_PROFILE=minutes-draft-47
project="svet47check${BASHPID}"
ids() { docker ps -aq --filter "label=com.docker.compose.project=$project"; }
stage() { docker compose --env-file /dev/null -p "$project" -f compose.draft47-stage.yaml "$@"; }
worker() { stage exec -T worker python -B "$@"; }
finish() {
    for id in $(ids); do
        test "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$id")" = "$PWD" || exit 2
    done
    stage down >/dev/null 2>&1
    test -z "$(ids)"
}
test -z "$(ids)"
stage config -q
python3 -IB scripts/ops/draft47_relay.py export "$proof" >/dev/null
trap finish EXIT
stage up -d --pull never >/dev/null 2>&1
test "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$(stage ps -q db)")" = none
worker draft47_telegram_stage.py </dev/null &
flow=$!
python3 -IB scripts/ops/draft47_relay.py export "$proof" | worker draft47_relay.py deliver
wait "$flow"
worker draft47_stage.py check
export STAGE_PROFILE=legacy
stage up -d --no-deps --force-recreate --pull never worker >/dev/null 2>&1
worker draft47_stage.py legacy
