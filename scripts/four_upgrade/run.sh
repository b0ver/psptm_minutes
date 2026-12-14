#!/usr/bin/env bash
# Disposable Docker-only upgrade rehearsal. No external network, models or live data.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ! -e .env && ! -e secrets && ! -e data ]]
old=(
sha256:7e201d8902bc7655ce9d66a822964c36a33288946804fd8eb64b7ac16f47ff35
sha256:a07a31ba67a5234dd0ce470cedb9533d114affdeca45311396a64f843b2e7e0b
sha256:c47de07dabd4d0371e2f92ce55a62d7485c807436c2a17e3e1ffe0977dd4a1d6
)
new=(
sha256:f56498978dbdd01b9e887c2ee6fa140f330e478ac91cf10d1051e1d309a2e06e
sha256:2fc5042f93a50585a0acc6d2d564771b94a3f1dd8bc32affb2d40a3f132b31c8
sha256:52f1966a9c995b5e137f87a464c0bae107b66bdcd0bfdc09a39bd872f8cc43eb
)
pg=sha256:029660641a0cfc575b14f336ba448fb8a75fd595d42e1fa316b9fb4378742297
for id in "${old[@]}" "${new[@]}" "$pg"; do
    [[ $(docker image inspect -f '{{.Id}}' "$id") == "$id" ]]
done
prefix="minutes-$(cat /proc/sys/kernel/random/uuid)"
label="minutes.drill=$prefix"
cleanup() {
    local ids vols
    ids=$(docker ps -aq --no-trunc --filter "label=$label")
    if [[ -n $ids ]]; then docker rm -f $ids >/dev/null; fi
    vols=$(docker volume ls -q --filter "label=$label")
    if [[ -n $vols ]]; then docker volume rm $vols >/dev/null; fi
    echo drill_removed
}
trap cleanup EXIT
trap 'exit 124' TERM INT
pin=()
for i in {0..4}; do
    docker volume create --label "$label" --opt type=tmpfs --opt device=tmpfs \
      --opt o=size=64m,uid=10001,gid=10001,mode=0700 "$prefix-$i" >/dev/null
    pin+=(-v "$prefix-$i:/keep$i:ro,nocopy")
done
base=(--label "$label" --pull never --log-driver none --cpu-shares 64 --cpus 0.45 --pids-limit 128)
db=$(docker run -d "${base[@]}" --network none --memory 384m "${pin[@]}" \
    --tmpfs /var/lib/postgresql/data -e POSTGRES_DB=minutes -e POSTGRES_USER=minutes -e POSTGRES_PASSWORD=test-only "$pg")
args=("${base[@]}" --network "container:$db" --read-only --cap-drop ALL --security-opt no-new-privileges
  --memory 768m --tmpfs /tmp:size=128m,mode=1777 -e DB_HOST=127.0.0.1 -e DB_PASSWORD_FILE=/run/test-db
  -e DATA_DIR=/data -e OPENBLAS_NUM_THREADS=1 -e TELEGRAM_ENABLED=0 -e HOME=/tmp
  -v "$PWD/tests/db-password:/run/test-db:ro" -v "$PWD/scripts/four_upgrade:/fixture:ro" --entrypoint python)
app=("${args[@]}" -e PYTHONPATH=/app -v "$prefix-0:/data:nocopy")
for i in {1..30}; do
    if docker exec "$db" pg_isready -h 127.0.0.1 -U minutes -d minutes >/dev/null; then break; fi
    sleep 1
done
docker run --rm "${app[@]}" "${old[0]}" -B -m app.db
exercise() {
    local slots=$1 mode=$2 before=$3 after=$4 runtime=$5 worker=$6 agent=$7
    local api a i agents=()
    echo phase "$slots" "$mode" "$before" "$after"
    docker run --rm -i "${app[@]}" "$runtime" -B - <scripts/ops/schema_check.py
    api=$(docker run -d "${app[@]}" -e MINUTES_RECORDERS="$slots" "$runtime" -B /fixture/fixture.py api "$slots")
    for ((i=1; i<=slots; i++)); do
        a=$(docker run -d "${args[@]}" -e PYTHONPATH=/agent -e MINUTES_SLOT="$i" \
          -e MINUTES_API_URL=http://127.0.0.1:8080 -v "$prefix-$i:/data:nocopy" "$agent" -B /fixture/fixture.py agent "$i")
        agents+=("$a")
    done
    docker exec -i "$api" python -B - "$slots" <<'PY'
import sys,time,urllib.request
for url in ["127.0.0.1:8080"]+[f"127.0.0.{i+2}:8090" for i in range(int(sys.argv[1]))]:
    for _ in range(40):
        try:
            with urllib.request.urlopen("http://"+url+"/healthz",timeout=2) as r:
                assert r.status==200
            break
        except OSError:
            time.sleep(.5)
    else: raise RuntimeError("health_failed_"+url)
PY
    if (( before )); then docker exec "$api" python -B /fixture/fixture.py check "$before"; fi
    if (( mode )); then
        docker exec "$api" python -B /fixture/fixture.py write "$mode"
        docker run --rm "${app[@]}" "$worker" -B /fixture/fixture.py drain "$slots"
        docker exec "$api" python -B /fixture/fixture.py reports "$slots"
        docker exec "$api" python -B /fixture/fixture.py check "$after"
    fi
    for a in "${agents[@]}"; do docker exec -i "$a" python -B - <scripts/ops/agent_idle.py; done
    docker stop -t 8 "${agents[@]}" "$api" >/dev/null
}
exercise 1 1 0 1 "${old[@]}"
docker exec -i "$db" psql -X -U minutes -d minutes -v ON_ERROR_STOP=1 -q <scripts/ops/migrations/four_recorders.sql
exercise 4 4 0 5 "${new[@]}"
exercise 1 6 5 6 "${old[@]}"
exercise 4 0 6 6 "${new[@]}"
echo drill_passed
