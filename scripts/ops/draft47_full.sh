#!/usr/bin/env bash
# On Bender only. One authorized lab transcript as JSON on stdin. No live DB export.
set -euo pipefail
umask 077
[[ "$PWD" == /mnt/models/psptm-minutes-lab/svet47-stage-1218/* ]]
export DRAFT47_STAGE_IMAGE=sha256:66f7b9136bc53c4af6513fd55efc87aaf40739e0381a25308fdcf4cf8e96c340
export STAGE_PROFILE=minutes-draft-47 DRAFT47_FULL=1
project="stage47x${BASHPID}"
stage() { docker compose --env-file /dev/null -p "$project" -f compose.draft47-stage.yaml "$@"; }
ids() { docker ps -aq --filter "label=com.docker.compose.project=$project"; }
finish() {
    for id in $(ids); do
        test "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$id")" = "$PWD" || exit 2
    done
    stage down >/dev/null 2>&1
    test -z "$(ids)"
    echo stage_removed
}
test -z "$(ids)"
stage config -q </dev/null
test "$(python3 -IB ../guard.py </dev/null | cut -d' ' -f1)" = probe_ok
trap finish EXIT
stage up -d --pull never </dev/null >/dev/null 2>&1
test "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$(stage ps -q db)")" = none
stage exec -T worker python -B draft47_long.py seed
python3 -IB scripts/ops/draft47_broker.py "$(stage ps -q worker)"
stage exec -T worker python -B draft47_long.py check
bash scripts/ops/draft47_restore.sh "$project"
