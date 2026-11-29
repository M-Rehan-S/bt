#!/usr/bin/env bash
# localtest.sh N [p2p|cs]
# Run a tracker, seed, and N leechers on localhost, then verify every output hash.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
N=${1:-3}
MODE=${2:-p2p}
CLIENT_BIN=${CLIENT_BIN:-"$REPO_DIR/bin/client"}
BIN_TRACKER="$REPO_DIR/bin/tracker"
TORRENT="$REPO_DIR/payload.torrent"
SEED_FILE="$REPO_DIR/testdata/payload.bin"
TRACKER_PORT=${TRACKER_PORT:-6999}
SEED_PORT=${SEED_PORT:-6881}
TIMEOUT=${LOCALTEST_TIMEOUT:-120}

if ! [[ "$N" =~ ^[1-9][0-9]*$ ]] || [[ "$MODE" != p2p && "$MODE" != cs ]]; then
    echo "Usage: $0 N [p2p|cs]" >&2
    exit 2
fi

for f in "$BIN_TRACKER" "$CLIENT_BIN" "$TORRENT" "$SEED_FILE"; do
    if [[ ! -f "$f" ]]; then
        echo "Missing required file: $f (build binaries and prepare payload.torrent first)" >&2
        exit 1
    fi
done
if [[ ! -x "$BIN_TRACKER" || ! -x "$CLIENT_BIN" ]]; then
    echo "Tracker and client binaries must be executable" >&2
    exit 1
fi

# Every invocation gets a fresh, persistent directory for logs and output files.
WORKDIR="$(mktemp -d /tmp/bt-localtest.XXXXXX)"
PIDS=()

stop_processes() {
    local pid
    for pid in "${PIDS[@]:-}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    for pid in "${PIDS[@]:-}"; do
        wait "$pid" 2>/dev/null || true
    done
    PIDS=()
}

finish() {
    local status=$?
    trap - EXIT INT TERM
    stop_processes
    echo "WORKDIR: $WORKDIR"
    exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

TRACKER_URL="http://127.0.0.1:${TRACKER_PORT}/announce"
"$BIN_TRACKER" --port "$TRACKER_PORT" --interval 2 \
    >"$WORKDIR/tracker.out" 2>"$WORKDIR/tracker.err" &
PIDS+=("$!")
sleep 0.3

"$CLIENT_BIN" \
    --torrent "$TORRENT" \
    --out "$SEED_FILE" \
    --seed \
    --port "$SEED_PORT" \
    --name seed \
    --log "$WORKDIR/seed.jsonl" \
    --tracker "$TRACKER_URL" \
    >"$WORKDIR/seed.out" 2>"$WORKDIR/seed.err" &
PIDS+=("$!")

LEECHER_LOGS=()
LEECHER_OUTS=()
for i in $(seq 1 "$N"); do
    PORT=$((SEED_PORT + i))
    NAME="l${i}"
    ARGS=(
        --torrent "$TORRENT"
        --out "$WORKDIR/${NAME}.payload.bin"
        --port "$PORT"
        --name "$NAME"
        --log "$WORKDIR/${NAME}.jsonl"
        --tracker "$TRACKER_URL"
    )
    if [[ "$MODE" == cs ]]; then
        ARGS+=(--no-upload)
    fi
    "$CLIENT_BIN" "${ARGS[@]}" \
        >"$WORKDIR/${NAME}.out" 2>"$WORKDIR/${NAME}.err" &
    PIDS+=("$!")
    LEECHER_LOGS+=("$WORKDIR/${NAME}.jsonl")
    LEECHER_OUTS+=("$WORKDIR/${NAME}.payload.bin")
done

echo "Mode: $MODE; waiting for $N leechers (timeout ${TIMEOUT}s)"
DEADLINE=$(($(date +%s) + TIMEOUT))
while true; do
    done_count=0
    for log in "${LEECHER_LOGS[@]}"; do
        if [[ -f "$log" ]] && grep -q '"ev":"complete"' "$log"; then
            done_count=$((done_count + 1))
        fi
    done
    if [[ "$done_count" -eq "$N" ]]; then
        break
    fi
    if [[ "$(date +%s)" -ge "$DEADLINE" ]]; then
        echo "TIMEOUT: $done_count/$N leechers completed" >&2
        exit 1
    fi
    sleep 0.5
done

# Termination flushes each client's final stats line before hash verification.
stop_processes

echo ""
echo "=== Log Validation ==="
if python3 "$REPO_DIR/harness/check_logs.py" "$WORKDIR"; then
    LOG_CHECK_FAIL=0
else
    LOG_CHECK_FAIL=1
fi

get_last_stats() {
    grep '"ev":"stats"' "$1" 2>/dev/null | tail -n 1 || true
}

get_field() {
    local line="$1" field="$2"
    printf '%s\n' "$line" | grep -oP "\"${field}\":\K[0-9]+" || true
}

get_event_ns() {
    local log="$1" event="$2"
    grep "\"ev\":\"${event}\"" "$log" 2>/dev/null \
        | head -n 1 | grep -oP '"t_ns":\K[0-9]+' || true
}

FILE_SIZE=52428800
BLOCK_SIZE=16384
REFERENCE_SHA=$(sha1sum "$SEED_FILE" | awk '{print $1}')
HASH_FAIL=0
LEECHER_DOWN=()
LEECHER_UP=()
LEECHER_COMPLETE=()
LEECHER_TIME_NS=()
T0=""

# T0 is the earliest leecher start, matching the old localtest summary.
for log in "${LEECHER_LOGS[@]}"; do
    start_ns=$(get_event_ns "$log" start)
    if [[ -n "$start_ns" ]] && { [[ -z "$T0" ]] || [[ "$start_ns" -lt "$T0" ]]; }; then
        T0="$start_ns"
    fi
done

echo ""
echo "=== SHA-1 Verification ==="
for i in $(seq 0 $((N - 1))); do
    NAME="l$((i + 1))"
    OUT=${LEECHER_OUTS[$i]}
    if [[ ! -f "$OUT" ]]; then
        echo "FAIL $NAME: output file missing"
        HASH_FAIL=$((HASH_FAIL + 1))
    else
        GOT_SHA=$(sha1sum "$OUT" | awk '{print $1}')
        if [[ "$GOT_SHA" == "$REFERENCE_SHA" ]]; then
            echo "PASS $NAME: SHA-1 $GOT_SHA"
        else
            echo "FAIL $NAME: SHA-1 $GOT_SHA (expected $REFERENCE_SHA)"
            HASH_FAIL=$((HASH_FAIL + 1))
        fi
    fi

    last_stats=$(get_last_stats "${LEECHER_LOGS[$i]}")
    LEECHER_DOWN[$i]=$(get_field "$last_stats" down_bytes)
    LEECHER_UP[$i]=$(get_field "$last_stats" up_bytes)
    LEECHER_DOWN[$i]=${LEECHER_DOWN[$i]:-0}
    LEECHER_UP[$i]=${LEECHER_UP[$i]:-0}
    LEECHER_COMPLETE[$i]=$(get_event_ns "${LEECHER_LOGS[$i]}" complete)
    if [[ -n "${LEECHER_COMPLETE[$i]}" && -n "$T0" ]]; then
        LEECHER_TIME_NS[$i]=$((LEECHER_COMPLETE[$i] - T0))
    else
        LEECHER_TIME_NS[$i]=""
    fi
done

SEED_STATS=$(get_last_stats "$WORKDIR/seed.jsonl")
SEED_DOWN=$(get_field "$SEED_STATS" down_bytes)
SEED_UP=$(get_field "$SEED_STATS" up_bytes)
SEED_DOWN=${SEED_DOWN:-0}
SEED_UP=${SEED_UP:-0}

echo ""
echo "=== Summary Table ==="
printf "%-10s  %12s  %12s  %12s  %10s\n" "PEER" "down_bytes" "discarded" "up_bytes" "time(s)"
TOTAL_DOWN=0
TOTAL_UP=$SEED_UP
MIN_TIME_NS=""
MAX_TIME_NS=""
for i in $(seq 0 $((N - 1))); do
    NAME="l$((i + 1))"
    DOWN=${LEECHER_DOWN[$i]}
    UP=${LEECHER_UP[$i]}
    DISCARDED=$((DOWN - FILE_SIZE))
    TOTAL_DOWN=$((TOTAL_DOWN + DOWN))
    TOTAL_UP=$((TOTAL_UP + UP))
    ELAPSED_NS=${LEECHER_TIME_NS[$i]}
    if [[ -n "$ELAPSED_NS" ]]; then
        ELAPSED_MS=$((ELAPSED_NS / 1000000))
        ELAPSED=$(awk "BEGIN{printf \"%.2f\", $ELAPSED_MS/1000}")
        if [[ -z "$MIN_TIME_NS" || "$ELAPSED_NS" -lt "$MIN_TIME_NS" ]]; then MIN_TIME_NS=$ELAPSED_NS; fi
        if [[ -z "$MAX_TIME_NS" || "$ELAPSED_NS" -gt "$MAX_TIME_NS" ]]; then MAX_TIME_NS=$ELAPSED_NS; fi
    else
        ELAPSED="N/A"
    fi
    printf "%-10s  %12s  %12s  %12s  %10s\n" "$NAME" "$DOWN" "$DISCARDED" "$UP" "$ELAPSED"
done
printf "%-10s  %12s  %12s  %12s  %10s\n" seed "$SEED_DOWN" -- "$SEED_UP" --
printf "\nΣdown (leechers) = %s   Σup (all) = %s\n" "$TOTAL_DOWN" "$TOTAL_UP"

echo ""
echo "=== Extra Metrics ==="
if [[ "$TOTAL_DOWN" -gt 0 ]]; then
    OFFLOAD=$(awk "BEGIN{printf \"%.3f\", 1 - $SEED_UP/$TOTAL_DOWN}")
    printf "Seed offload ratio: %s\n" "$OFFLOAD"
else
    echo "Seed offload ratio: N/A"
fi
if [[ -n "$MIN_TIME_NS" && -n "$MAX_TIME_NS" && "$MAX_TIME_NS" -gt 0 ]]; then
    SPREAD=$(awk "BEGIN{printf \"%.3f\", ($MAX_TIME_NS-$MIN_TIME_NS)/$MAX_TIME_NS}")
    printf "Completion-time spread: %s\n" "$SPREAD"
else
    echo "Completion-time spread: N/A"
fi
DUPLICATE_SEED_SENT=0
declare -A SEED_PIECES_SENT=()
while IFS= read -r idx; do
    if [[ -n "${SEED_PIECES_SENT[$idx]+seen}" ]]; then
        DUPLICATE_SEED_SENT=$((DUPLICATE_SEED_SENT + 1))
    else
        SEED_PIECES_SENT[$idx]=1
    fi
done < <(grep '"ev":"piece_sent"' "$WORKDIR/seed.jsonl" 2>/dev/null \
    | grep -oP '"idx":\K[0-9]+' || true)
printf "Seed pieces sent more than once: %s\n" "$DUPLICATE_SEED_SENT"

echo ""
echo "=== Invariant Checks ==="
INV_PASS=0
INV_FAIL=0
check_inv() {
    local label="$1" ok="$2" detail="$3"
    if [[ "$ok" -eq 1 ]]; then
        printf "  PASS  %s\n" "$label"
        INV_PASS=$((INV_PASS + 1))
    else
        printf "  FAIL  %s (%s)\n" "$label" "$detail"
        INV_FAIL=$((INV_FAIL + 1))
    fi
}

for i in $(seq 0 $((N - 1))); do
    NAME="l$((i + 1))"
    DOWN=${LEECHER_DOWN[$i]}
    UP=${LEECHER_UP[$i]}
    DISCARDED=$((DOWN - FILE_SIZE))
    if [[ "$DOWN" -ge "$FILE_SIZE" ]]; then OK=1; else OK=0; fi
    check_inv "$NAME: down_bytes($DOWN) >= FILE_SIZE($FILE_SIZE)" "$OK" "deficit=$((FILE_SIZE - DOWN))"
    if [[ $((DISCARDED % BLOCK_SIZE)) -eq 0 ]]; then OK=1; else OK=0; fi
    check_inv "$NAME: discarded($DISCARDED) % BLOCK_SIZE == 0" "$OK" "remainder=$((DISCARDED % BLOCK_SIZE))"
    if [[ "$MODE" != cs ]]; then
        continue
    fi
    if [[ "$UP" -eq 0 ]]; then OK=1; else OK=0; fi
    check_inv "$NAME: cs up_bytes == 0" "$OK" "up_bytes=$UP"
done

UP_DOWN_DIFF=$((TOTAL_UP - TOTAL_DOWN))
if [[ "$TOTAL_UP" -ge "$TOTAL_DOWN" ]]; then OK=1; else OK=0; fi
check_inv "Σup($TOTAL_UP) >= Σdown($TOTAL_DOWN)" "$OK" "deficit=$((TOTAL_DOWN - TOTAL_UP))"
if [[ $((UP_DOWN_DIFF % BLOCK_SIZE)) -eq 0 ]]; then OK=1; else OK=0; fi
check_inv "Σup - Σdown($UP_DOWN_DIFF) % BLOCK_SIZE == 0" "$OK" "remainder=$((UP_DOWN_DIFF % BLOCK_SIZE))"
if [[ "$MODE" == cs ]]; then
    EXPECTED_SEED_UP=$((N * FILE_SIZE))
    if [[ "$SEED_UP" -eq "$EXPECTED_SEED_UP" ]]; then OK=1; else OK=0; fi
    check_inv "cs seed up_bytes == N * FILE_SIZE ($EXPECTED_SEED_UP)" "$OK" "seed_up=$SEED_UP"
fi

if [[ "$HASH_FAIL" -eq 0 && "$INV_FAIL" -eq 0 && "$LOG_CHECK_FAIL" -eq 0 ]]; then
    echo "RESULT: PASS ($N/$N SHA-1 checks OK, $INV_PASS invariants OK)"
    exit 0
fi
echo "RESULT: FAIL ($HASH_FAIL/$N SHA-1 failures, $INV_FAIL invariant failures)"
exit 1
