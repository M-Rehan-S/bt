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

REFERENCE_SHA=$(sha1sum "$SEED_FILE" | awk '{print $1}')
FAIL=0
for i in $(seq 0 $((N - 1))); do
    NAME="l$((i + 1))"
    OUT=${LEECHER_OUTS[$i]}
    if [[ ! -f "$OUT" ]]; then
        echo "FAIL $NAME: output file missing"
        FAIL=$((FAIL + 1))
        continue
    fi
    GOT_SHA=$(sha1sum "$OUT" | awk '{print $1}')
    if [[ "$GOT_SHA" == "$REFERENCE_SHA" ]]; then
        echo "PASS $NAME: SHA-1 $GOT_SHA"
    else
        echo "FAIL $NAME: SHA-1 $GOT_SHA (expected $REFERENCE_SHA)"
        FAIL=$((FAIL + 1))
    fi
done

if [[ "$FAIL" -ne 0 ]]; then
    echo "RESULT: FAIL ($FAIL/$N leechers failed SHA-1 verification)"
    exit 1
fi
echo "RESULT: PASS ($N/$N SHA-1 checks passed)"
