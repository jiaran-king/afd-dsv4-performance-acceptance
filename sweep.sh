#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")" && pwd -P)

usage() {
    cat <<'EOF'
Usage: ./sweep.sh --site site.env [options]

Run an open-loop RPS sweep (SLA Goodput / Pareto curve) and optional closed-loop
concurrency saturation sweep comparing Dual EP8 (8K MBT) vs AFD 12A+4F (16K MBT)
on a single Ascend 910C without modifying the frozen v0.3.0 acceptance scripts.

Options:
  --site FILE                   Path to site.env (required)
  --baseline-rps CSV            Baseline RPS grid (default: 2,3,3.5,4,4.5,5)
  --afd-rps CSV                 AFD 12A+4F RPS grid (default: 2,3,4,5,5.5,6,6.5,7)
  --concurrencies CSV           Closed-loop concurrency grid (default: 16,32; empty to skip)
  --arrival fixed|poisson       Open-loop arrival process (default: fixed)
  --routing POLICY              Dual-EP8 routing: least-inflight-tokens|least-inflight-reqs|round-robin
                                (default: least-inflight-tokens)
  --duration SEC                Target duration per RPS point in seconds (default: 240)
  --concurrency-duration SEC    Target duration per concurrency point in seconds (default: 180)
  --min-requests N              Minimum requests per sweep point (default: 300)
  --stop-ttft-ms MS             Stop higher RPS points for an arm once steady mean TTFT exceeds MS
                                or point is unstable (default: 8000; 0 disables early stop)
  --drain-seconds SEC           Pause between consecutive sweep points (default: 10)
  --arms CSV                    Arms to run: baseline,afd12 (default: baseline,afd12)
  --plot                        Generate Pareto PNG/SVG if matplotlib is installed
  --help                        Show this message
EOF
}

site_arg=
baseline_rps="2,3,3.5,4,4.5,5"
afd_rps="2,3,4,5,5.5,6,6.5,7"
concurrencies="16,32"
arrival="fixed"
routing="least-inflight-tokens"
duration="240"
concurrency_duration="180"
min_requests="300"
stop_ttft_ms="8000"
drain_seconds="10"
arms_csv="baseline,afd12"
plot_flag=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --site) site_arg=${2:?}; shift 2 ;;
        --baseline-rps) baseline_rps=${2-}; shift 2 ;;
        --afd-rps) afd_rps=${2-}; shift 2 ;;
        --concurrencies) concurrencies=${2-}; shift 2 ;;
        --arrival) arrival=${2:?}; shift 2 ;;
        --routing) routing=${2:?}; shift 2 ;;
        --duration) duration=${2:?}; shift 2 ;;
        --concurrency-duration) concurrency_duration=${2:?}; shift 2 ;;
        --min-requests) min_requests=${2:?}; shift 2 ;;
        --stop-ttft-ms) stop_ttft_ms=${2:?}; shift 2 ;;
        --drain-seconds) drain_seconds=${2:?}; shift 2 ;;
        --arms) arms_csv=${2:?}; shift 2 ;;
        --plot) plot_flag=(--plot); shift ;;
        *) printf 'Unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ -z "$site_arg" ]]; then
    usage >&2
    exit 2
fi

export SITE_FILE
SITE_FILE=$(cd -- "$(dirname -- "$site_arg")" && printf '%s/%s\n' "$(pwd -P)" "$(basename -- "$site_arg")")
source "$root/scripts/environment.sh"
activate_cann

mkdir -p "$root/runs"
export CASE_RUN_DIR="$root/runs/sweep-$(date -u +%Y%m%dT%H%M%SZ)-$$"
run=$CASE_RUN_DIR
lock="$root/runs/.active"
group=

stop_group() {
    case "$group" in
        baseline) python3 -B "$root/scripts/stop.py" "$run/baseline-p" p0 p1 --wait 45 ;;
        afd12)
            python3 -B "$root/scripts/stop.py" "$run/afd12-p" \
                prefill_attention_node0 prefill_ffn_node0 --wait 45
            ;;
    esac || return
    group=
}

if ! mkdir "$lock"; then
    printf 'Another run owns %s.\n' "$lock" >&2
    if [[ -r "$lock/run-dir" ]]; then cat "$lock/run-dir" >&2; fi
    exit 1
fi
finish() {
    local status=$?
    trap - EXIT
    if stop_group; then
        rm -f -- "$lock/run-dir"
        rmdir -- "$lock" || status=1
    else
        printf 'Check the processes recorded at %s before a fresh run.\n' "$run" >&2
        status=1
    fi
    exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

printf '%s\n' "$run" > "$lock/run-dir"
mkdir "$run"
printf 'Throughput sweep artifacts are in %s\n' "$run"

python3 -B - "$run/sweep-config.json" \
    "$baseline_rps" "$afd_rps" "$concurrencies" "$arrival" "$routing" \
    "$duration" "$concurrency_duration" "$min_requests" "$stop_ttft_ms" "$arms_csv" <<'PY'
import json, sys
from pathlib import Path

out, b_rps, a_rps, concs, arrival, routing, dur, cdur, min_req, stop_ms, arms = sys.argv[1:]
cfg = {
    "baseline_rps": [float(x) for x in b_rps.split(",") if x.strip()],
    "afd_rps": [float(x) for x in a_rps.split(",") if x.strip()],
    "concurrencies": [int(x) for x in concs.split(",") if x.strip()],
    "arrival": arrival,
    "routing": routing,
    "duration_s": float(dur),
    "concurrency_duration_s": float(cdur),
    "min_requests": int(min_req),
    "stop_ttft_ms": float(stop_ms),
    "arms": [x.strip() for x in arms.split(",") if x.strip()],
}
Path(out).write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
PY

ports=(7100 7101 12321 12421 1239)
python3 -B "$root/scripts/preflight.py" "$P_MODEL_DIR" "$P_DEVICES" \
    "$VLLM_SOURCE" "$ASCEND_SOURCE" "$CANN_ROOT" "$P_NODE_IP" "$run/preflight.json" "${ports[@]}"

archive=()
if [[ -n ${WORKLOAD_ARCHIVE:-} ]]; then archive=(--archive "$WORKLOAD_ARCHIVE"); fi
python3 -B "$root/scripts/prepare-workload.py" "${archive[@]}"
bash "$root/scripts/prepare-runtime.sh"

workload="$runtime/workload"
dataset="$workload/formal-candidate/requests.jsonl"

healthy() {
    curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$1/health" >/dev/null 2>&1
}

wait_ready() {
    local arm=$1 p_run=$2
    local deadline=$((SECONDS + ${STARTUP_TIMEOUT_SECONDS:-1200}))
    until healthy 7100 && { [[ "$arm" != baseline ]] || healthy 7101; }; do
        if (( SECONDS >= deadline )); then
            printf 'Timed out waiting for %s. See %s.\n' "$arm" "$p_run" >&2
            exit 1
        fi
        for pid_file in "$p_run"/pids/*.pid; do
            if [[ -s "$pid_file" ]] && ! kill -0 "$(<"$pid_file")" 2>/dev/null; then
                printf 'Service exited during startup. See %s.\n' "$p_run" >&2
                exit 1
            fi
        done
        sleep 5
    done
}

collect_metrics() {
    local boundary=$1 out_dir=$2
    shift 2
    local port path
    for port in "$@"; do
        path="$out_dir/$boundary-$port.metrics"
        if ! curl --noproxy '*' -fsS --max-time 15 "http://127.0.0.1:$port/metrics" > "$path"; then
            rm -f -- "$path"
        fi
    done
}

should_stop_rps() {
    local summary_json=$1
    python3 -B - "$summary_json" "$stop_ttft_ms" <<'PY'
import json, sys
data = json.loads(open(sys.argv[1]).read())
limit = float(sys.argv[2])
if limit <= 0:
    sys.exit(1)
m = data["steady"] or data["full"]
ttft = m.get("mean_ttft_ms")
if (not data.get("stable", True)) or (ttft is not None and ttft > limit):
    sys.exit(0)
sys.exit(1)
PY
}

IFS=, read -r -a arms <<< "$arms_csv"
for arm in "${arms[@]}"; do
    arm=$(printf '%s' "$arm" | tr -d '[:space:]')
    [[ -n "$arm" ]] || continue
    group=$arm
    p_run="$run/$arm-p"
    points_dir="$run/$arm-points"
    mkdir -p "$points_dir"

    case "$arm" in
        baseline)
            bash "$root/scripts/launch.sh" p0 baseline-p
            bash "$root/scripts/launch.sh" p1 baseline-p
            ports_list=(7100 7101)
            endpoints=(--endpoint http://127.0.0.1:7100 --endpoint http://127.0.0.1:7101)
            rps_csv="$baseline_rps"
            ;;
        afd12)
            bash "$root/scripts/launch.sh" afd afd12-p 12a4f
            ports_list=(7100)
            endpoints=(--endpoint http://127.0.0.1:7100)
            rps_csv="$afd_rps"
            ;;
        *)
            printf 'Unsupported arm: %s (expected baseline or afd12)\n' "$arm" >&2
            exit 2
            ;;
    esac

    wait_ready "$arm" "$p_run"

    # Quick smoke + runtime integrity verification (identical to reproduce.sh)
    if [[ "$arm" == baseline ]]; then
        python3 -B "$root/scripts/smoke.py" --endpoint http://127.0.0.1:7100 --dataset "$dataset" --output "$p_run/p0-short" --max-prompt-tokens 4096
        python3 -B "$root/scripts/smoke.py" --endpoint http://127.0.0.1:7101 --dataset "$dataset" --output "$p_run/p1-short" --max-prompt-tokens 4096
    else
        python3 -B "$root/scripts/smoke.py" --endpoint http://127.0.0.1:7100 --dataset "$dataset" --output "$p_run/short" --max-prompt-tokens 4096
    fi
    python3 -B "$root/scripts/runtime-maps.py" "$p_run" > "$p_run/native-maps.json"
    python3 -B "$root/scripts/verify-native.py" "$p_run/native-maps.json" "$runtime" "$arm"
    if [[ "$arm" == afd12 ]]; then
        python3 -B "$root/scripts/shared_expert_dp.py" "$p_run/attention-ranks" \
            "$afd_install/afd_plugin/compat/npu/feature_validation.py" > "$p_run/attention-layout.json"
    fi

    # Warmup once before sweeping points
    python3 -B "$root/scripts/replay.py" "${endpoints[@]}" \
        --workload "$workload/warmup/requests.jsonl" --out "$run/$arm-warmup" --order fixed

    if [[ "$arm" == afd12 ]]; then
        python3 -B "$root/scripts/graph_replay.py" "$p_run/graph-counters" before
    fi

    # 1. Open-loop RPS Sweep
    if [[ -n "$rps_csv" ]]; then
        IFS=, read -r -a rps_list <<< "$rps_csv"
        for rps in "${rps_list[@]}"; do
            rps=$(printf '%s' "$rps" | tr -d '[:space:]')
            [[ -n "$rps" ]] || continue
            tag="rps-$(printf '%s' "$rps" | tr '.' '_')"
            point_out="$points_dir/$tag"
            mkdir -p "$point_out"
            printf '\n=== [%s] Open-loop RPS=%s (%s, routing=%s) ===\n' "$arm" "$rps" "$arrival" "$routing"
            collect_metrics pre "$point_out" "${ports_list[@]}"
            status=0
            python3 -B "$root/scripts/throughput_client.py" \
                --mode rps --rps "$rps" --arrival "$arrival" --routing "$routing" \
                --duration "$duration" --min-requests "$min_requests" \
                "${endpoints[@]}" --workload "$dataset" --out "$point_out/client" || status=$?
            collect_metrics post "$point_out" "${ports_list[@]}"
            printf '%s\n' "$status" > "$point_out/exit-code"
            if (( status != 0 )); then
                printf '[%s] Point %s exited with status %s; stopping higher RPS points.\n' "$arm" "$tag" "$status" >&2
                break
            fi
            if should_stop_rps "$point_out/client/summary.json"; then
                printf '[%s] Point %s crossed saturation/TTFT stop threshold (%s ms); stopping higher RPS points.\n' \
                    "$arm" "$tag" "$stop_ttft_ms"
                break
            fi
            sleep "$drain_seconds"
        done
    fi

    # 2. Closed-loop Concurrency Saturation Sweep (optional)
    if [[ -n "$concurrencies" ]]; then
        IFS=, read -r -a conc_list <<< "$concurrencies"
        for conc in "${conc_list[@]}"; do
            conc=$(printf '%s' "$conc" | tr -d '[:space:]')
            [[ -n "$conc" ]] || continue
            tag="conc-$conc"
            point_out="$points_dir/$tag"
            mkdir -p "$point_out"
            printf '\n=== [%s] Closed-loop Concurrency=%s (routing=%s) ===\n' "$arm" "$conc" "$routing"
            collect_metrics pre "$point_out" "${ports_list[@]}"
            status=0
            python3 -B "$root/scripts/throughput_client.py" \
                --mode concurrency --concurrency "$conc" --routing "$routing" \
                --duration "$concurrency_duration" --min-requests "$min_requests" \
                "${endpoints[@]}" --workload "$dataset" --out "$point_out/client" || status=$?
            collect_metrics post "$point_out" "${ports_list[@]}"
            printf '%s\n' "$status" > "$point_out/exit-code"
            sleep "$drain_seconds"
        done
    fi

    if [[ "$arm" == afd12 ]]; then
        python3 -B "$root/scripts/graph_replay.py" "$p_run/graph-counters" after
    fi

    stop_group
done

python3 -B "$root/scripts/throughput_report.py" "$run" "${plot_flag[@]+"${plot_flag[@]}"}"
printf '\nThroughput sweep complete. Summary: %s/throughput-summary.md\n' "$run"
