#!/usr/bin/env bash
# From clean release archive on the isolated Bender staging host. Lab JSON via stdin.
set -euo pipefail
umask 077
[[ "$PWD" == /mnt/models/psptm-minutes-lab/svet47-stage-1218/* ]]
project="stage47x${BASHPID}"
export STAGE_PROFILE=minutes-draft-47 DRAFT47_FULL=1
export DRAFT47_STAGE_IMAGE="$RELEASE_RUNTIME"
set -- "$RELEASE_RUNTIME" "$RELEASE_GPU" "$RELEASE_TELEMOST"
stage() { docker compose --env-file /dev/null -p "$project" -f compose.draft47-stage.yaml -f compose.draft47-images.yaml "$@"; }
ids(){ docker ps -aq --filter "label=com.docker.compose.project=$project"; }
finish(){
    for id in $(ids);do
        test "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$id")" = "$PWD" || exit 2
    done
    stage down >/dev/null 2>&1
    test -z "$(ids)"
    echo stage_removed
}
check(){
    for s in api worker analysis-worker recorder; do
        case $s in
            worker) img=$RELEASE_GPU;;
            recorder) img=$RELEASE_TELEMOST;;
            *) img=$RELEASE_RUNTIME;;
        esac
        id=$(stage ps -aq "$s")
        test "$(docker inspect -f '{{.Image}}' "$id")" = "$(docker image inspect -f '{{.Id}}' "$img")"
    done
    test "$(docker wait "$(stage ps -aq recorder)")" = 0
    test "$(stage ps -q db)" = "$db"
}
snapshot(){
    for i in {1..30}; do
        if stage exec -T worker python -IB -c 'import socket;socket.create_connection(("127.0.0.1",8080),1).close()' 2>/dev/null;then break;fi
        sleep 1
    done
    stage exec -T worker python -B draft47_long.py "$1" |awk '/^snapshot /{print $2}'
}
test -z "$(ids)"
stage config -q </dev/null
test "$(python3 -IB ../guard.py </dev/null|cut -d' ' -f1)" = probe_ok
trap finish EXIT
stage up -d --pull never </dev/null >/dev/null 2>&1
db=$(stage ps -q db)
test "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$db")" = none
check
cid=$(stage ps -q worker)
printf '{"mode":"staging","worker":"%s","gpu":"%s","project":"%s"}' "$cid" "$(docker inspect -f '{{.Image}}' "$cid")" "$project" > "../$project.json"
stage exec -T worker python -B draft47_long.py seed
python3 -IB scripts/ops/draft47_service.py "../$project.json" "$(sha256sum "../$project.json"|cut -d' ' -f1)" --once
stage exec -T worker python -B draft47_long.py check
before=$(snapshot check)
[[ "$before" =~ ^[0-9a-f]{64}$ ]]
for mode in rollback check;do
    if [[ "$mode" == rollback ]];then
        export STAGE_PROFILE=legacy DRAFT47_FULL=0
        for role in runtime gpu telemost;do
            ref=$(python3 -IB -c 'import json,sys;print(json.load(open("release/four-20261214/manifest.json"))["images"][sys.argv[1]])' "$role")
            export "RELEASE_${role^^}=$ref"
        done
    else
        export STAGE_PROFILE=minutes-draft-47 DRAFT47_FULL=1
        export RELEASE_RUNTIME="$1" RELEASE_GPU="$2" RELEASE_TELEMOST="$3"
    fi
    stage up -d --no-deps --force-recreate --pull never api worker analysis-worker recorder >/dev/null 2>&1
    check
    test "$(snapshot "$mode")" = "$before"
    echo "$mode snapshot_equal $before"
done
