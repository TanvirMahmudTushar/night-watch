"""Replay a Night Watch night file against a running service and diff answers.

usage: python tests/replay.py NIGHT.json [BASE_URL] [--session-suffix X]
Sequential deliveries wait for their answer; an out-of-order block is sent
concurrently in the order listed by `waves[block].order` (staggered ~20 ms).
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def diff(exp_status, exp_body, status, body) -> list[str]:
    errs = []
    if status != exp_status:
        errs.append(f"status {status} != {exp_status}")
    if "error" in exp_body:
        if body.get("error") != exp_body["error"]:
            errs.append(f"error {body.get('error')} != {exp_body['error']}")
        return errs
    for k in GRADED:
        if k in exp_body and body.get(k) != exp_body[k]:
            errs.append(f"{k}: got {body.get(k)!r} want {exp_body[k]!r}")
    for k, v in (exp_body.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(k, "<absent>")
        if got != v or type(got) is not type(v):
            errs.append(f"facts[{k}]: got {got!r} want {v!r}")
    return errs


async def send(client, base, ev):
    r = await client.post(f"{base}/decide", content=json.dumps(ev, ensure_ascii=False).encode())
    try:
        body = r.json()
    except Exception:
        body = {"_raw": r.text}
    return r.status_code, body


async def replay(path: str, base: str, suffix: str | None = None) -> tuple[int, int]:
    night = json.load(open(path, encoding="utf-8"))
    sid_map = {}
    if suffix is not None:
        for d in night["deliveries"]:
            s = d["event"].get("session_id") if isinstance(d["event"], dict) else None
            if s and s not in sid_map:
                sid_map[s] = f"{s}-{suffix}"
    waves = night.get("waves", [])
    dels = night["deliveries"]
    checks = fails = 0
    async with httpx.AsyncClient(timeout=15) as client:
        i = 0
        while i < len(dels):
            d = dels[i]
            if d.get("wave") == "ooo":
                blk = d.get("block", 0)
                group = []
                while i < len(dels) and dels[i].get("wave") == "ooo" and dels[i].get("block", 0) == blk:
                    group.append(dels[i])
                    i += 1
                order = waves[blk]["order"] if blk < len(waves) else [g["event"]["seq"] for g in group]
                by_seq = {}
                for g in group:
                    by_seq.setdefault(g["event"]["seq"], []).append(g)
                seq_order = []
                for s in order:
                    seq_order.extend(by_seq.pop(s, []))
                for rest in by_seq.values():
                    seq_order.extend(rest)
                tasks = []
                for g in seq_order:
                    ev = dict(g["event"])
                    if ev.get("session_id") in sid_map:
                        ev["session_id"] = sid_map[ev["session_id"]]
                    tasks.append((g, asyncio.create_task(send(client, base, ev))))
                    await asyncio.sleep(0.02)
                for g, t in tasks:
                    status, body = await t
                    checks += 1
                    errs = diff(g["status"], g["body"], status, body)
                    tag = f"seq {g['event'].get('seq')} {g['event'].get('type')} (ooo)"
                    if errs:
                        fails += 1
                        print("FAIL", tag, errs)
                    else:
                        print("ok  ", tag, body.get("decision", body.get("error")))
            else:
                ev = dict(d["event"]) if isinstance(d["event"], dict) else d["event"]
                if isinstance(ev, dict) and ev.get("session_id") in sid_map:
                    ev["session_id"] = sid_map[ev["session_id"]]
                status, body = await send(client, base, ev)
                checks += 1
                errs = diff(d["status"], d["body"], status, body)
                tag = f"seq {d['event'].get('seq')} {d['event'].get('type')}"
                if errs:
                    fails += 1
                    print("FAIL", tag, errs)
                else:
                    print("ok  ", tag, body.get("decision", body.get("error")))
                i += 1
    print(f"{path}: {checks - fails}/{checks} deliveries correct")
    return checks, fails


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    suffix = uuid.uuid4().hex[:6] if "--fresh" in sys.argv else None
    base = args[1] if len(args) > 1 else "http://127.0.0.1:8000"
    _, f = asyncio.run(replay(args[0], base.rstrip("/"), suffix))
    sys.exit(1 if f else 0)
