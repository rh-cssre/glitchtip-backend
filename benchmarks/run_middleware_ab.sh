#!/usr/bin/env bash
# A/B/C the web image across arms (e.g. master vs. inline middleware). Each arm
# is a pre-built image with the code baked in, so this can drive a remote
# Docker/podman host through DOCKER_HOST.
#
#   ARMS="a b c" bash benchmarks/run_middleware_ab.sh
#
# Images are amw-bench-<arm>. For every round, CPU limit and arm (order
# rotates each round) it recreates the web container, warms up, then for each
# workload runs a fixed number of requests and records the web container's CPU
# time (cgroup cpu.stat), its peak thread count and peak memory. After all
# workloads it records the RSS of the idle server.
#
# Env: PROJECT, ARMS, CPUS_LIST, ROUNDS, MODES, API_N, API_C, STORE_N, STORE_C,
# KEEP=1 to leave the stack up. One TSV line per run in $OUT.
set -euo pipefail

cd "$(dirname "$0")/.."
PROJECT=${PROJECT:-amw-bench}
C="docker compose -p $PROJECT -f benchmarks/compose.middleware.yml"
ARMS=${ARMS:-"a b"}
CPUS_LIST=${CPUS_LIST:-"1 2"}
ROUNDS=${ROUNDS:-6}
MODES=${MODES:-"api session store"}
API_N=${API_N:-4000}
API_C=${API_C:-16}
STORE_N=${STORE_N:-3000}
STORE_C=${STORE_C:-16}
OUT=${OUT:-benchmarks/middleware_ab_$(date +%Y%m%d_%H%M%S).tsv}
export BENCH_IMAGE=${BENCH_IMAGE:-amw-bench-b}

cleanup() { [ "${KEEP:-0}" = 1 ] || $C down -v >/dev/null 2>&1 || true; }
trap cleanup EXIT

web_id() { $C ps -q web; }
cpu_usec() { docker exec "$(web_id)" awk '/^usage_usec/{print $2}' /sys/fs/cgroup/cpu.stat; }
rss_kib() {
    docker exec "$(web_id)" sh -c \
        'cat /proc/[0-9]*/status 2>/dev/null | awk "/^VmRSS/{t+=\$2} END{print t}"'
}

sample() {
    local id; id=$(web_id)
    while :; do
        docker exec "$id" sh -c \
            'cat /proc/[0-9]*/status 2>/dev/null | awk "/^Threads/{t+=\$2} END{print t}"; cat /sys/fs/cgroup/memory.current' \
            2>/dev/null | paste -sd' '
        sleep 0.5
    done
}

start_web() {
    WEB_IMAGE=amw-bench-$1 WEB_CPUS=$2 $C up -d --force-recreate --no-deps web >/dev/null
    for _ in $(seq 1 240); do
        if $C exec -T bench python -c "import httpx2,sys; sys.exit(httpx2.get('http://web:8000/_health/',timeout=3).status_code>=500)" >/dev/null 2>&1; then
            return
        fi
        sleep 1
    done
    echo "web never became healthy" >&2
    $C logs --tail 50 web >&2
    exit 1
}

wait_idle() {
    # The in-process worker drains the ingest queue after the HTTP load ends;
    # wait for 3 consecutive seconds under 8% of a CPU.
    local quiet=0 a b
    a=$(cpu_usec)
    for _ in $(seq 1 600); do
        sleep 1
        b=$(cpu_usec)
        if [ $((b - a)) -lt 80000 ]; then quiet=$((quiet + 1)); else quiet=0; fi
        a=$b
        [ "$quiet" -ge 3 ] && return 0
    done
    echo "warning: web never went idle" >&2
}

load() { $C exec -T bench python benchmarks/bench_middleware.py --cookie "$COOKIE" "$@"; }

echo ">>> stack up ($PROJECT)"
WEB_IMAGE=amw-bench-${ARMS%% *} $C up -d postgres valkey bench >/dev/null
start_web "${ARMS%% *}" 2
echo ">>> seeding"
$C exec -T web python manage.py make_sample_issues >/dev/null 2>&1 || true
COOKIE=$($C exec -T web python manage.py shell -c "
from django.conf import settings
from django.test import Client
from apps.users.models import User
c = Client(); c.force_login(User.objects.get(email='test@example.com'))
print(f'{settings.SESSION_COOKIE_NAME}={c.cookies[settings.SESSION_COOKIE_NAME].value}')
" 2>/dev/null | tail -1)
load --mode store -n 500 -c 8 >/dev/null
wait_idle

printf "round\tcpus\tarm\tmode\tn\twall_s\trps\terrors\tcpu_s\tcpu_ms_per_req\tpeak_threads\tpeak_mem_mib\tidle_rss_mib\n" | tee "$OUT"
read -r -a arm_list <<<"$ARMS"
for round in $(seq 1 "$ROUNDS"); do
    for cpus in $CPUS_LIST; do
        # Rotate the arm order every round so no arm always runs first.
        k=$(( (round - 1) % ${#arm_list[@]} ))
        order=("${arm_list[@]:k}" "${arm_list[@]:0:k}")
        for arm in "${order[@]}"; do
            start_web "$arm" "$cpus"
            lines=()
            for mode in $MODES; do
                if [ "$mode" = store ]; then n=$STORE_N; c=$STORE_C; else n=$API_N; c=$API_C; fi
                load --mode "$mode" -n $((n / 5)) -c "$c" >/dev/null   # warm-up
                wait_idle
                samples=$(mktemp)
                sample >"$samples" & sampler=$!
                before=$(cpu_usec)
                result=$(load --mode "$mode" -n "$n" -c "$c")
                [ "$mode" = store ] && wait_idle
                after=$(cpu_usec)
                kill "$sampler" 2>/dev/null; wait "$sampler" 2>/dev/null || true
                peak_threads=$(awk '{print $1}' "$samples" | sort -n | tail -1)
                peak_mem=$(awk '{print $2}' "$samples" | sort -n | tail -1)
                rm -f "$samples"
                lines+=("$round|$cpus|$arm|$result|$before|$after|$peak_threads|$peak_mem")
            done
            wait_idle
            rss=$(rss_kib)
            for line in "${lines[@]}"; do
                python3 - "$line" "$rss" <<'EOF' | tee -a "$OUT"
import json, sys
rnd, cpus, arm, result, before, after, threads, mem = sys.argv[1].split("|")
r = json.loads(result)
cpu = (int(after) - int(before)) / 1e6
print("\t".join(map(str, [
    rnd, cpus, arm, r["mode"], r["requests"], r["wall_s"], r["rps"], r["errors"],
    round(cpu, 2), round(cpu * 1000 / r["requests"], 3), threads,
    round(int(mem or 0) / 2**20), round(int(sys.argv[2]) / 1024),
])))
EOF
            done
        done
    done
done

echo ">>> summary (median [min-max] per cpus/mode/arm)"
python3 - "$OUT" <<'EOF'
import csv, statistics, sys
rows = list(csv.DictReader(open(sys.argv[1]), delimiter="\t"))
keys = ("cpu_ms_per_req", "rps", "peak_threads", "peak_mem_mib", "idle_rss_mib")
for cpus in sorted({r["cpus"] for r in rows}):
    for mode in sorted({r["mode"] for r in rows}):
        for arm in sorted({r["arm"] for r in rows}):
            sel = [r for r in rows if (r["cpus"], r["mode"], r["arm"]) == (cpus, mode, arm)]
            if not sel:
                continue
            parts = []
            for k in keys:
                vals = [float(r[k]) for r in sel]
                parts.append(f"{k}={statistics.median(vals):g} [{min(vals):g}-{max(vals):g}]")
            print(f"cpus={cpus} {mode:8} {arm}: n={len(sel)} " + " ".join(parts))
EOF
