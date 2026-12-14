#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ! -e .env && ! -e secrets && ! -e data ]]
project="minutesfourbrowser$$"
dc=(docker compose --env-file /dev/null -p "$project" -f compose.four-browser-test.yaml)
"${dc[@]}" config -q
owned() { docker ps -aq --filter "label=com.docker.compose.project=$project"; }
existing=$(owned)
[[ -z "$existing" ]]
cleanup() {
    "${dc[@]}" down -t 5 >/dev/null 2>&1 || exit 1
    remaining=$(owned)
    [[ -z "$remaining" ]] || exit 1
    echo test_containers_removed
}
trap cleanup EXIT
echo "$project"
if ! "${dc[@]}" up -d --wait --wait-timeout 80 --pull never --no-build >init.log 2>&1; then
    "${dc[@]}" ps -a --format '{{.Service}} {{.State}} {{.Health}}'
    exit 1
fi
timeout 190 "${dc[@]}" exec -T api python -Bu /fixture/journey.py </dev/null
