#!/usr/bin/env python3
"""Validate client JSONL logs against LOGSPEC.md section 6."""

import argparse
import json
from pathlib import Path
import sys


EVENT_FIELDS = {
    "start": {},
    "piece_ok": {"idx": int, "from": str},
    "hash_fail": {"idx": int, "from": str},
    "piece_sent": {"idx": int, "to": str},
    "stats": {
        "down_bytes": int,
        "up_bytes": int,
        "down_wire": int,
        "up_wire": int,
    },
    "complete": {},
}
COUNTERS = ("down_bytes", "up_bytes", "down_wire", "up_wire")
NUM_PIECES = 200


def is_type(value, expected):
    # bool is a subclass of int in Python, but is not a valid numeric counter.
    if expected is int:
        return type(value) is int
    return isinstance(value, expected)


def validate(path):
    errors = []
    events = []

    def fail(line_no, message):
        errors.append(f"{path}:{line_no}: {message}")

    try:
        with path.open(encoding="utf-8") as stream:
            for line_no, raw in enumerate(stream, 1):
                if not raw.strip():
                    fail(line_no, "blank line is not a JSON event")
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError as exc:
                    fail(line_no, f"invalid JSON: {exc.msg}")
                    continue
                if not isinstance(event, dict):
                    fail(line_no, "event must be a JSON object")
                    continue
                events.append((line_no, event))
    except OSError as exc:
        return [f"{path}: cannot read log: {exc}"]

    if not events:
        return [f"{path}: log is empty or contains no JSON events"]

    peer_name = None
    previous_time = None
    previous_stats = None
    starts = []
    completes = []
    all_piece_ok = []

    for line_no, event in events:
        for field, expected in (("t_ns", int), ("peer", str), ("ev", str)):
            if field not in event:
                fail(line_no, f"missing required field {field!r}")
            elif not is_type(event[field], expected):
                fail(line_no, f"field {field!r} must be {expected.__name__}")

        if not all(field in event for field in ("t_ns", "peer", "ev")):
            continue
        if not all(
            is_type(event[field], expected)
            for field, expected in (("t_ns", int), ("peer", str), ("ev", str))
        ):
            continue

        if peer_name is None:
            peer_name = event["peer"]
        elif event["peer"] != peer_name:
            fail(line_no, f"peer changed from {peer_name!r} to {event['peer']!r}")

        timestamp = event["t_ns"]
        if timestamp < 0:
            fail(line_no, "t_ns must be non-negative")
        if previous_time is not None and timestamp < previous_time:
            fail(line_no, "t_ns decreased")
        previous_time = timestamp

        name = event["ev"]
        if name not in EVENT_FIELDS:
            fail(line_no, f"unknown event {name!r}")
            continue
        if name == "start":
            starts.append(line_no)
        elif name == "complete":
            completes.append(line_no)

        for field, expected in EVENT_FIELDS[name].items():
            if field not in event:
                fail(line_no, f"{name} is missing required field {field!r}")
            elif not is_type(event[field], expected):
                fail(line_no, f"{name}.{field} must be {expected.__name__}")

        if name in ("piece_ok", "hash_fail", "piece_sent") and "idx" in event:
            idx = event["idx"]
            if is_type(idx, int) and not 0 <= idx < NUM_PIECES:
                fail(line_no, f"idx {idx} is outside 0..{NUM_PIECES - 1}")

        if name == "piece_ok" and is_type(event.get("idx"), int):
            all_piece_ok.append((line_no, event["idx"]))

        if name == "stats":
            valid_stats = True
            for counter in COUNTERS:
                value = event.get(counter)
                if counter not in event:
                    continue  # the required-field check above reports it
                if not is_type(value, int):
                    valid_stats = False
                    continue
                if value < 0:
                    fail(line_no, f"{counter} must be non-negative")
            if valid_stats and all(is_type(event.get(key), int) for key in COUNTERS):
                current_stats = {key: event[key] for key in COUNTERS}
                if previous_stats is not None:
                    for counter in COUNTERS:
                        if current_stats[counter] < previous_stats[counter]:
                            fail(line_no, f"{counter} decreased")
                if current_stats["down_wire"] < current_stats["down_bytes"]:
                    fail(line_no, "down_wire is less than down_bytes")
                if current_stats["up_wire"] < current_stats["up_bytes"]:
                    fail(line_no, "up_wire is less than up_bytes")
                previous_stats = current_stats

    if events[0][1].get("ev") != "start":
        fail(events[0][0], "first event must be start")
    if len(starts) != 1:
        fail(starts[1] if len(starts) > 1 else events[0][0], "log must contain exactly one start")
    if len(completes) > 1:
        fail(completes[1], "log contains more than one complete")

    is_seed = peer_name == "seed" or path.stem == "seed"
    if is_seed:
        if all_piece_ok:
            fail(all_piece_ok[0][0], "seed log must not contain piece_ok")
        if completes:
            fail(completes[0], "seed log must not contain complete")
    elif completes:
        complete_line = completes[0]
        indices = {
            idx for line_no, idx in all_piece_ok if line_no < complete_line
        }
        if len(indices) != NUM_PIECES or indices != set(range(NUM_PIECES)):
            fail(
                complete_line,
                f"complete requires {NUM_PIECES} distinct piece_ok indices before it; found {len(indices)}",
            )

    return errors


def collect_paths(inputs):
    paths = []
    for item in inputs:
        path = Path(item)
        if path.is_dir():
            paths.extend(sorted(path.rglob("*.jsonl")))
        else:
            paths.append(path)
    # Keep explicit and directory-discovered paths from being checked twice.
    return list(dict.fromkeys(path.resolve() for path in paths))


def main():
    parser = argparse.ArgumentParser(
        description="Validate JSONL peer logs against LOGSPEC.md section 6."
    )
    parser.add_argument("files_or_dir", nargs="+", help="JSONL file(s) or directory")
    args = parser.parse_args()

    paths = collect_paths(args.files_or_dir)
    if not paths:
        print("ERROR: no JSONL files found", file=sys.stderr)
        return 1

    failed = False
    for path in paths:
        errors = validate(path)
        if errors:
            failed = True
            for error in errors:
                print(f"FAIL: {error}", file=sys.stderr)
        else:
            print(f"OK: {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
