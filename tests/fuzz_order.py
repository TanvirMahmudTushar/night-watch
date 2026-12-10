"""Differential order fuzzer: a night answered in order must equal the same night
delivered as one shuffled concurrent burst with duplicates.

Uses the Night 0 rule texts (pre-compiled in the seed cache), so no LLM is needed.
usage: python tests/fuzz_order.py [BASE_URL] [NIGHTS]
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import uuid
from pathlib import Path

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
NIGHTS = int(sys.argv[2]) if len(sys.argv) > 2 else 30
n0 = json.loads((Path(__file__).parent / "night0.json").read_text(encoding="utf-8"))
RULES_1 = n0["deliveries"][0]["event"]["config"]["rules"]
RULES_2 = next(d["event"]["rules"] for d in n0["deliveries"] if d["event"]["type"] == "RULES_UPDATE")
CUSTS = {"C-1": "A-1", "C-2": "A-2", "C-3": "A-3"}


def cust(cid):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}


def make_night(rng: random.Random, sid: str):
    t = 0
    evs = []

    def ts(sec):
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return f"2026-12-10T{22 + h:02d}:{m:02d}:{s:02d}+06:00"

    def add(typ, **kw):
        nonlocal t
        t += rng.randint(20, 400)
        e = {"session_id": sid, "seq": len(evs) + 1, "type": typ, "ts": ts(t), "received_at": ts(t + rng.randint(0, 9))}
        e.update(kw)
        evs.append(e)

    add("SESSION_START", config={"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
                                 "hold_capacity_per_hour": rng.randint(0, 3), "gap_timeout_ms": 1500,
                                 "accounts": [{"account_id": a, "customer_id": c, "balance": rng.choice([5000, 60000, 200000])}
                                              for c, a in CUSTS.items()], "rules": RULES_1})
    for _ in range(rng.randint(15, 35)):
        c = rng.choice(list(CUSTS))
        a = CUSTS[c]
        k = rng.random()
        if k < 0.12:
            add("LOGIN", customer=cust(c), device_id=rng.choice(["D-1", "D-2"]), geo="Dhaka", success=rng.random() < 0.4)
        elif k < 0.2:
            add("SIM_SWAP", customer=cust(c))
        elif k < 0.6:
            internal = rng.random() < 0.25
            payee = rng.choice([x for x in CUSTS.values() if x != a]) if internal else rng.choice(["X-1", "X-2", "X-3"])
            add("TRANSFER", customer=cust(c), account_id=a, amount=rng.choice([500, 5000, 20000, 55000]),
                rail="INTERNAL" if internal else "NPSB", device_id="D-1", geo="Dhaka",
                counterparty={"account_id": payee, "bank": "B", "name": "N",
                              "first_seen": None if rng.random() < 0.6 else "2026-01-05"})
        elif k < 0.68:
            add("MFS_CASHOUT", customer=cust(c), account_id=a, amount=rng.choice([1000, 9000]), agent_id="AG-1", geo="Dhaka")
        elif k < 0.76:
            add("SALARY_CREDIT", customer=cust(c), account_id=a, amount=rng.choice([1000, 50000]), source="ACME")
        elif k < 0.88 and len(evs) > 3:
            add("ANALYST_VERDICT", ref_seq=rng.randint(2, len(evs)), verdict=rng.choice(["FRAUD", "LEGIT"]))
        elif k < 0.93:
            add("RULES_UPDATE", rules=RULES_2)
        else:
            add("CARD_TXN", customer=cust(c), account_id=a, amount=rng.choice([50, 3000]), card_id="K-" + c,
                merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE")
    add("SESSION_END")
    return evs


async def post(c, e):
    r = await c.post(BASE + "/decide", json=e)
    return r.status_code, r.json()


async def one(c, rng, idx):
    base_sid = f"FZ-{uuid.uuid4().hex[:6]}"
    evs_a = make_night(rng, base_sid + "-a")
    evs_b = [dict(e, session_id=base_sid + "-b") for e in evs_a]
    # A: strictly sequential
    a = {}
    for e in evs_a:
        a[e["seq"]] = await post(c, e)
    # B: SESSION_START alone, then everything else as one shuffled burst with duplicates
    b = {1: await post(c, evs_b[0])}
    rest = evs_b[1:]
    burst = rest + rng.sample(rest, min(8, len(rest)))
    rng.shuffle(burst)
    tasks = []
    for e in burst:
        tasks.append((e["seq"], asyncio.create_task(post(c, e))))
        await asyncio.sleep(rng.random() * 0.004)
    seen = {}
    for seq, t in tasks:
        res = await t
        if seq in seen and seen[seq] != res:
            return f"night {idx}: duplicate seq {seq} answered differently"
        seen[seq] = res
    b.update(seen)
    for seq in a:
        if a[seq] != b.get(seq):
            return f"night {idx} seq {seq}: in-order {a[seq]} != burst {b.get(seq)}"
    return None


async def main():
    rng = random.Random(2027)
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=1000, max_keepalive_connections=200)) as c:
        results = await asyncio.gather(*(one(c, random.Random(rng.random()), i) for i in range(NIGHTS)))
    errs = [r for r in results if r]
    for e in errs[:5]:
        print("FAIL", e)
    print(f"{NIGHTS - len(errs)}/{NIGHTS} random nights identical in-order vs shuffled burst with duplicates")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
