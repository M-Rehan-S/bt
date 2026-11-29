#!/usr/bin/env bash
# localtest.sh N
# Runs tracker + seed + N leechers on localhost, waits for all leechers to
# log "complete", then prints a summary table and verifies sha1sum.
#
# Usage: bash scripts/localtest.sh [N]   (default N=3)

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
N=${1:-3}

if ! [[ "$N" =~ ^[1-9][0-9]*$ ]]; then
    echo "Usage: $0 N   (N = number of leechers, positive integer)" >&2
    exit 1
fi

BIN_TRACKER="$REPO_DIR/bin/tracker"
BIN_CLIENT="$REPO_DIR/bin/client"
TORRENT="$REPO_DIR/payload.torrent"
SEED_FILE="$REPO_DIR/testdata/payload.bin"

for f in "$BIN_TRACKER" "$BIN_CLIENT" "$TORRENT" "$SEED_FILE"; do
    if [[ ! -f "$f" ]]; then
        echo "Missing: $f  (run 'make build' first)" >&2
        exit 1
    fi
done

TMPDIR_BASE="$(mktemp -d /tmp/localtest.XXXXXX)"
echo "Working dir: $TMPDIR_BASE"

TRACKER_PORT=6999   # changed from 8000 to avoid conflicts; override via TRACKER_PORT env
TRACKER_PORT=${TRACKER_PORT:-6999}
SEED_PORT=6881
TRACKER_URL="http://127.0.0.1:${TRACKER_PORT}/announce"
TIMEOUT=120

# ── process tracking ──────────────────────────────────────────────────────────
PIDS=()

cleanup() {
    local pids=("${PIDS[@]:-}")
    for pid in "${pids[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# ── start tracker ─────────────────────────────────────────────────────────────
TRACKER_LOG="$TMPDIR_BASE/tracker.log"
"$BIN_TRACKER" --port "$TRACKER_PORT" --interval 2 >"$TRACKER_LOG" 2>&1 &
PIDS+=($!)
sleep 0.3   # give tracker a moment to bind

# ── start seed ────────────────────────────────────────────────────────────────
SEED_DIR="$TMPDIR_BASE/seed"
mkdir -p "$SEED_DIR"
SEED_LOG="$SEED_DIR/seed.jsonl"

"$BIN_CLIENT" \
    --torrent "$TORRENT" \
    --out     "$SEED_FILE" \
    --seed \
    --port    "$SEED_PORT" \
    --name    seed \
    --log     "$SEED_LOG" \
    --tracker "$TRACKER_URL" \
    >"$SEED_DIR/stdout.txt" 2>"$SEED_DIR/stderr.txt" &
PIDS+=($!)

# ── start N leechers ──────────────────────────────────────────────────────────
LEECHER_PORTS=()
LEECHER_LOGS=()
LEECHER_OUTS=()

for i in $(seq 1 "$N"); do
    PORT=$((SEED_PORT + i))
    NAME="l${i}"
    LDIR="$TMPDIR_BASE/$NAME"
    mkdir -p "$LDIR"
    LLOG="$LDIR/${NAME}.jsonl"
    LOUT="$LDIR/payload.bin"

    LEECHER_PORTS+=("$PORT")
    LEECHER_LOGS+=("$LLOG")
    LEECHER_OUTS+=("$LOUT")

    "$BIN_CLIENT" \
        --torrent "$TORRENT" \
        --out     "$LOUT" \
        --port    "$PORT" \
        --name    "$NAME" \
        --log     "$LLOG" \
        --tracker "$TRACKER_URL" \
        >"$LDIR/stdout.txt" 2>"$LDIR/stderr.txt" &
    PIDS+=($!)
done

# ── wait for all leechers to log "complete" ───────────────────────────────────
echo "Waiting for $N leechers to complete (timeout ${TIMEOUT}s)..."
START_NS=$(date +%s%N)
DEADLINE=$(($(date +%s) + TIMEOUT))

while true; do
    done_count=0
    for log in "${LEECHER_LOGS[@]}"; do
        if [[ -f "$log" ]] && grep -q '"ev":"complete"' "$log" 2>/dev/null; then
            done_count=$((done_count + 1))
        fi
    done
    if [[ "$done_count" -eq "$N" ]]; then
        break
    fi
    if [[ "$(date +%s)" -ge "$DEADLINE" ]]; then
        echo "TIMEOUT: only $done_count/$N leechers completed within ${TIMEOUT}s" >&2
        exit 1
    fi
    sleep 0.5
done

echo "All $N leechers completed. Waiting 2 more seconds..."
sleep 2

# ── sha1sum verification ──────────────────────────────────────────────────────
REFERENCE_SHA=$(sha1sum "$SEED_FILE" | awk '{print $1}')
PASS=0
FAIL=0

echo ""
echo "=== SHA-1 Verification ==="
printf "%-20s  %s\n" "FILE" "RESULT"
for i in $(seq 0 $((N-1))); do
    out="${LEECHER_OUTS[$i]}"
    name="l$((i+1))"
    if [[ ! -f "$out" ]]; then
        printf "%-20s  MISSING\n" "$name"
        FAIL=$((FAIL+1))
        continue
    fi
    got=$(sha1sum "$out" | awk '{print $1}')
    if [[ "$got" == "$REFERENCE_SHA" ]]; then
        printf "%-20s  OK  (%s)\n" "$name" "$got"
        PASS=$((PASS+1))
    else
        printf "%-20s  FAIL (got %s, want %s)\n" "$name" "$got" "$REFERENCE_SHA"
        FAIL=$((FAIL+1))
    fi
done

# ── summary table ─────────────────────────────────────────────────────────────
# Parse start t_ns from seed log (T0 = first start event among leechers)
get_last_stats() {
    local log="$1"
    # last line with ev=stats
    grep '"ev":"stats"' "$log" 2>/dev/null | tail -1
}

get_field() {
    # get_field <json_line> <field_name>
    # Simple grep-based extraction — no jq dependency required
    local line="$1" field="$2"
    echo "$line" | grep -oP "\"${field}\":\K[0-9]+"
}

get_complete_ns() {
    local log="$1"
    grep '"ev":"complete"' "$log" 2>/dev/null | tail -1 | grep -oP '"t_ns":\K[0-9]+'
}

get_start_ns() {
    local log="$1"
    grep '"ev":"start"' "$log" 2>/dev/null | head -1 | grep -oP '"t_ns":\K[0-9]+'
}

FILE_SIZE=52428800   # 50 MiB
BLOCK_SIZE=16384

echo ""
echo "=== Summary Table ==="
printf "%-10s  %12s  %12s  %12s  %10s\n" "PEER" "down_bytes" "discarded" "up_bytes" "time(s)"

# T0 = earliest start t_ns among leechers
T0=""
for log in "${LEECHER_LOGS[@]}"; do
    sn=$(get_start_ns "$log")
    if [[ -n "$sn" ]]; then
        if [[ -z "$T0" ]] || [[ "$sn" -lt "$T0" ]]; then
            T0="$sn"
        fi
    fi
done

TOTAL_DOWN=0
TOTAL_UP=0

for i in $(seq 0 $((N-1))); do
    name="l$((i+1))"
    log="${LEECHER_LOGS[$i]}"
    last_stats=$(get_last_stats "$log")
    down_bytes=$(get_field "$last_stats" "down_bytes")
    up_bytes=$(get_field "$last_stats" "up_bytes")
    complete_ns=$(get_complete_ns "$log")

    down_bytes=${down_bytes:-0}
    up_bytes=${up_bytes:-0}
    discarded=$((down_bytes - FILE_SIZE))
    TOTAL_DOWN=$((TOTAL_DOWN + down_bytes))
    TOTAL_UP=$((TOTAL_UP + up_bytes))

    if [[ -n "$complete_ns" && -n "$T0" ]]; then
        elapsed_ms=$(( (complete_ns - T0) / 1000000 ))
        elapsed_s=$(awk "BEGIN{printf \"%.2f\", $elapsed_ms/1000}")
    else
        elapsed_s="N/A"
    fi

    printf "%-10s  %12s  %12s  %12s  %10s\n" "$name" "$down_bytes" "$discarded" "$up_bytes" "$elapsed_s"
done

# seed stats
if [[ -f "$SEED_LOG" ]]; then
    last_stats=$(get_last_stats "$SEED_LOG")
    seed_down=$(get_field "$last_stats" "down_bytes")
    seed_up=$(get_field "$last_stats" "up_bytes")
    seed_down=${seed_down:-0}
    seed_up=${seed_up:-0}
    TOTAL_UP=$((TOTAL_UP + seed_up))
    printf "%-10s  %12s  %12s  %12s  %10s\n" "seed" "$seed_down" "--" "$seed_up" "--"
fi

echo ""
printf "Total down_bytes (leechers): %s\n" "$TOTAL_DOWN"
printf "Total up_bytes   (all):      %s\n" "$TOTAL_UP"

# ── invariant checks ─────────────────────────────────────────────────────────
echo ""
echo "=== Invariant Checks ==="
INV_PASS=0
INV_FAIL=0

check_inv() {
    local label="$1" ok="$2" detail="$3"
    if [[ "$ok" -eq 1 ]]; then
        printf "  PASS  %s\n" "$label"
        INV_PASS=$((INV_PASS+1))
    else
        printf "  FAIL  %s  (%s)\n" "$label" "$detail"
        INV_FAIL=$((INV_FAIL+1))
    fi
}

for i in $(seq 0 $((N-1))); do
    name="l$((i+1))"
    log="${LEECHER_LOGS[$i]}"
    last_stats=$(get_last_stats "$log")
    down_bytes=$(get_field "$last_stats" "down_bytes")
    down_bytes=${down_bytes:-0}
    surplus=$((down_bytes - FILE_SIZE))

    # down_bytes >= file size
    if [[ "$down_bytes" -ge "$FILE_SIZE" ]]; then ok=1; else ok=0; fi
    check_inv "$name: down_bytes(${down_bytes}) >= FILE_SIZE(${FILE_SIZE})" "$ok" "deficit=$((FILE_SIZE - down_bytes))"

    # surplus is a multiple of BLOCK_SIZE
    if [[ $((surplus % BLOCK_SIZE)) -eq 0 ]]; then ok=1; else ok=0; fi
    check_inv "$name: discarded(${surplus}) % BLOCK_SIZE == 0" "$ok" "remainder=$((surplus % BLOCK_SIZE))"
done

# Σup_bytes >= Σdown_bytes
if [[ "$TOTAL_UP" -ge "$TOTAL_DOWN" ]]; then ok=1; else ok=0; fi
check_inv "Σup_bytes(${TOTAL_UP}) >= Σdown_bytes(${TOTAL_DOWN})" "$ok" "deficit=$((TOTAL_DOWN - TOTAL_UP))"

# difference is a multiple of BLOCK_SIZE
up_down_diff=$((TOTAL_UP - TOTAL_DOWN))
if [[ $((up_down_diff % BLOCK_SIZE)) -eq 0 ]]; then ok=1; else ok=0; fi
check_inv "Σup - Σdown(${up_down_diff}) % BLOCK_SIZE == 0" "$ok" "remainder=$((up_down_diff % BLOCK_SIZE))"

# ── final verdict ─────────────────────────────────────────────────────────────
echo ""
if [[ "$FAIL" -eq 0 && "$INV_FAIL" -eq 0 ]]; then
    echo "RESULT: PASS ($PASS/$N sha1sums OK, $INV_PASS invariants OK)"
elif [[ "$FAIL" -gt 0 ]]; then
    echo "RESULT: FAIL ($FAIL/$N leechers failed sha1sum)"
    exit 1
else
    echo "RESULT: FAIL (sha1sums OK but $INV_FAIL invariants failed)"
    exit 1
fi
