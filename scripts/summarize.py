#!/usr/bin/env python3
"""Usage: python3 scripts/summarize.py <workdir>"""
import glob, json, os, sys

F, BLOCK = 52428800, 16384
w = sys.argv[1]
peers = {}
for p in glob.glob(os.path.join(w, "*.jsonl")):
    name = os.path.basename(p)[:-len(".jsonl")]
    ev = [json.loads(l) for l in open(p) if l.strip()]
    stats = [e for e in ev if e["ev"] == "stats"]
    last = stats[-1] if stats else {"down_bytes": 0, "up_bytes": 0}
    t = {e["ev"]: e["t_ns"] for e in ev if e["ev"] in ("start", "complete")}
    peers[name] = {
        "down": last["down_bytes"], "up": last["up_bytes"],
        "time": (t["complete"] - t["start"]) / 1e9 if "complete" in t and "start" in t else None,
        "hash_fail": sum(e["ev"] == "hash_fail" for e in ev),
        "sent": [e["idx"] for e in ev if e["ev"] == "piece_sent"],
    }

leech = sorted((k for k in peers if k != "seed"), key=lambda s: int(s[1:]))
print(f"{'PEER':<6}{'down_bytes':>12}{'discarded':>11}{'up_bytes':>12}{'time(s)':>9}{'hash_fail':>10}")
for k in leech:
    v = peers[k]
    disc = v["down"] - F if v["time"] is not None else "--"
    tm = f"{v['time']:.2f}" if v["time"] is not None else "--"
    print(f"{k:<6}{v['down']:>12}{disc:>11}{v['up']:>12}{tm:>9}{v['hash_fail']:>10}")
s = peers["seed"]
print(f"{'seed':<6}{s['down']:>12}{'--':>11}{s['up']:>12}{'--':>9}{'--':>10}")

sum_down = sum(peers[k]["down"] for k in leech)
sum_up = sum(v["up"] for v in peers.values())
times = [peers[k]["time"] for k in leech if peers[k]["time"] is not None]
print(f"\nΣdown (leechers) = {sum_down}   Σup (all) = {sum_up}")
print(f"seed offload = {1 - s['up'] / sum_down:.3f}" if sum_down else "")
if times:
    print(f"D = {max(times):.2f} s   spread = {(max(times) - min(times)) / max(times):.3f}")
if s["sent"]:
    print(f"seed piece_sent = {len(s['sent'])}  (sent more than once: {len(s['sent']) - len(set(s['sent']))})")

ok = True
def check(cond, msg):
    global ok
    print(("PASS  " if cond else "FAIL  ") + msg)
    ok = ok and cond

check(len(times) == len(leech), f"all {len(leech)} leechers completed")
for k in leech:
    d = peers[k]["down"] - F
    check(d >= 0 and d % BLOCK == 0, f"{k}: discarded = {d} (>= 0, multiple of {BLOCK})")
check(sum_up >= sum_down and (sum_up - sum_down) % BLOCK == 0,
      f"Σup - Σdown = {sum_up - sum_down} (>= 0, multiple of {BLOCK})")
sys.exit(0 if ok else 1)