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
journey() {
    timeout 190 "${dc[@]}" exec -T api python -Bu /fixture/journey.py "$1" </dev/null
}
journey start
api=$("${dc[@]}" ps -q api)
started=$(docker inspect -f '{{.State.StartedAt}}' "$api")
"${dc[@]}" restart --no-deps api
for _ in {1..30}; do
    [[ $(docker inspect -f '{{.State.Health.Status}}' "$api") == healthy ]] && break
    sleep 1
done
[[ $(docker inspect -f '{{.State.Health.Status}}' "$api") == healthy ]]
[[ $(docker inspect -f '{{.State.StartedAt}}' "$api") != "$started" ]]
journey resume
timeout 30 "${dc[@]}" exec -T -e PYTHONPATH=/app -e MINUTES_RECORDERS=1 -e PGOPTIONS=-cdefault_transaction_read_only=on api python -Bu /fixture/legacy.py </dev/null
