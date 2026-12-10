"""Judge simulator: grade a live service the way the hidden grader would.

* Nights use 18 unseen English rule texts (tests/compile_eval.py) with random priorities,
  disabled rules and a mid-night RULES_UPDATE; the server must compile them itself.
* Expected answers come from an oracle: the in-process engine fed the hand-written gold
  rules, in seq order, with dropped events skipped.
* Delivery is messy: SESSION_START alone, out-of-order waves (stagger <= 100 ms),
  duplicates, dropped events whose late copies arrive >= 7 s later (409 STALE_SEQ),
  broken variants before the real event (400s), payload mismatches (409), several nights at once.
* Every graded field is compared: status, decision, reason_codes, matched_rules, actions,
  balance_after and each facts value.

usage: [JUDGE_SALT=word] python tests/judge.py [BASE_URL] [NIGHTS] [SEED]
"""
from __future__ import annotations

import asyncio
import copy
import os
import random
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("GAP_GRACE_MS", "0")  # oracle only: no network jitter in-process
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import logging  # noqa: E402

import httpx  # noqa: E402

from app.engine import Engine  # noqa: E402
from app.validate import ValidationError, validate_event  # noqa: E402
from compile_eval import CASES  # noqa: E402

logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
NIGHTS = int(sys.argv[2]) if len(sys.argv) > 2 else 6
SEED = int(sys.argv[3]) if len(sys.argv) > 3 else 2027
DHAKA = timezone(timedelta(hours=6))
SALT = os.getenv("JUDGE_SALT", "")  # set to force a cold compile of never-seen texts
GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


class GoldCompiler:
    def compile_ruleset(self, raw):
        async def run():
            return {r["id"]: r["compiled"] for r in raw.get("rules", []) if "compiled" in r}
        return asyncio.get_running_loop().create_task(run())


def ruleset(rng: random.Random, version: str):
    rules = []
    for cid, text, when, then, stop in CASES:
        rules.append({"id": "R-" + cid, "priority": rng.randint(1, 30), "enabled": rng.random() > 0.15,
                      "text": f"{text} {SALT}".strip(), "compiled": {"when": when, "then": then, "stop": stop}})
    rng.shuffle(rules)
    return {"version": version, "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": rules}


def strip_gold(e: dict) -> dict:
    """What the server sees: rule texts only."""
    e = copy.deepcopy(e)
    rs = e.get("config", {}).get("rules") if e["type"] == "SESSION_START" else e.get("rules")
    for r in (rs or {}).get("rules", []):
        r.pop("compiled", None)
    return e


def make_night(rng: random.Random, sid: str):
    t0 = datetime(2026, 12, 10, 22, 0, tzinfo=DHAKA) + timedelta(minutes=rng.randint(0, 110))
    clock = [t0]
    custs = {
        "C-1": dict(segment="ELDERLY", age_band="60+", last_active_days=2, avg_monthly_out=20000),
        "C-2": dict(segment="SALARIED", age_band="26-35", last_active_days=400, avg_monthly_out=30000),
        "C-3": dict(segment="STUDENT", age_band="18-25", last_active_days=1, avg_monthly_out=5000),
        "C-4": dict(segment="BUSINESS", age_band="36-45", last_active_days=3, avg_monthly_out=90000),
    }
    acct = {c: "A-" + c[2:] for c in custs}
    homes = {"C-1": "Rajshahi", "C-2": "Dhaka", "C-3": "Khulna", "C-4": "Dhaka"}

    def cust(c):
        return dict(id=c, account_age_days=700, home_geo=homes[c], **custs[c])

    evs: list[dict] = []

    def iso(d):
        return d.isoformat()

    def add(typ, **kw):
        clock[0] += timedelta(seconds=rng.randint(5, 120))
        e = {"session_id": sid, "seq": len(evs) + 1, "type": typ, "ts": iso(clock[0]),
             "received_at": iso(clock[0] + timedelta(seconds=rng.randint(0, 4)))}
        e.update(kw)
        evs.append(e)
        return e

    add("SESSION_START", config={
        "night_start": iso(t0), "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": rng.randint(1, 3), "gap_timeout_ms": 1500,
        "accounts": [{"account_id": a, "customer_id": c, "balance": rng.choice([30000, 80000, 250000])}
                     for c, a in acct.items()],
        "rules": ruleset(rng, "R-1")})
    money_seqs = []
    for _ in range(rng.randint(30, 45)):
        c = rng.choice(list(custs))
        a = acct[c]
        k = rng.random()
        memo = rng.choice([None, None, "rent", "Lottery win", "পুরস্কার", "PRIZE money", "school fees"])
        extra = {} if memo is None else {"memo": memo}
        if k < 0.30:
            internal = rng.random() < 0.2
            payee = rng.choice([x for x in acct.values() if x != a]) if internal else rng.choice(["X-1", "X-1", "X-2", "X-3"])
            e = add("TRANSFER", customer=cust(c), account_id=a, amount=rng.choice([800, 5000, 20000, 45000, 120000]),
                    rail="INTERNAL" if internal else rng.choice(["NPSB", "BEFTN", "RTGS"]),
                    device_id=rng.choice(["D-1", "D-9x"]), geo=rng.choice(["Dhaka", "Rajshahi"]),
                    counterparty={"account_id": payee, "bank": "B", "name": "N",
                                  "first_seen": None if rng.random() < 0.5 else "2026-03-05"}, **extra)
            money_seqs.append(e["seq"])
        elif k < 0.42:
            e = add("MFS_CASHOUT", customer=cust(c), account_id=a, amount=rng.choice([2000, 9000, 25000]),
                    agent_id=rng.choice(["AG-1", "AG-2", "AG-3", "AG-4"]), geo="Dhaka", **extra)
            money_seqs.append(e["seq"])
        elif k < 0.54:
            e = add("CARD_TXN", customer=cust(c), account_id=a, amount=rng.choice([40, 90, 100, 3500]), card_id="K-" + c,
                    merchant={"id": "M-1", "category": "GAMES", "country": rng.choice(["BD", "SG"])},
                    entry_mode=rng.choice(["ONLINE", "POS"]))
            money_seqs.append(e["seq"])
        elif k < 0.58:
            e = add("BILL_PAY", customer=cust(c), account_id=a, amount=rng.choice([600, 15000]), biller_category="POWER")
            money_seqs.append(e["seq"])
        elif k < 0.63:
            add(rng.choice(["SALARY_CREDIT", "REMITTANCE_IN"]), customer=cust(c), account_id=a,
                amount=rng.choice([5000, 60000]), **({"source": "ACME"} if rng.random() < 0.5 else {}))
            if evs[-1]["type"] == "REMITTANCE_IN":
                evs[-1].pop("source", None)
                evs[-1]["source_country"] = "AE"
            elif "source" not in evs[-1]:
                evs[-1]["source"] = "ACME"
        elif k < 0.71:
            add("LOGIN", customer=cust(c), device_id=rng.choice(["D-1", "D-9x"]), geo="Dhaka", success=rng.random() < 0.4)
        elif k < 0.74:
            add("PASSWORD_RESET", customer=cust(c), device_id="D-9x", method=rng.choice(["CALL_CENTER", "OTP"]))
        elif k < 0.77:
            add("DEVICE_CHANGE", customer=cust(c), old_device_id="D-1", new_device_id="D-9x")
        elif k < 0.80:
            add("SIM_SWAP", customer=cust(c))
        elif k < 0.83:
            add("BENEFICIARY_ADD", customer=cust(c), beneficiary={"account_id": rng.choice(["X-1", "X-2"]), "bank": "B", "name": "N"})
        elif k < 0.93 and money_seqs:
            add("ANALYST_VERDICT", ref_seq=rng.choice(money_seqs), verdict=rng.choice(["FRAUD", "LEGIT"]))
        elif k < 0.96:
            add("RULES_UPDATE", rules=ruleset(rng, f"R-{len(evs)}"))
    add("SESSION_END")
    return evs


BROKEN = [  # (mutation, expected status, expected error) - applied to a money-out event
    (lambda e: e.pop("amount"), 400, "MISSING_FIELD"),
    (lambda e: e.__setitem__("amount", str(e["amount"])), 400, "INVALID_FIELD"),
    (lambda e: e.__setitem__("amount", 0), 400, "INVALID_FIELD"),
    (lambda e: e.__setitem__("type", "WIRE_OUT"), 400, "UNKNOWN_TYPE"),
    (lambda e: e.__setitem__("account_id", "A-404"), 400, "UNKNOWN_ACCOUNT"),
    (lambda e: e.__setitem__("session_id", "NOPE-" + uuid.uuid4().hex[:6]), 400, "UNKNOWN_SESSION"),
    (lambda e: e["customer"].pop("segment"), 400, "MISSING_FIELD"),
    (lambda e: e.__setitem__("ts", "2026-12-10 23:00:00"), 400, "INVALID_FIELD"),
]


async def oracle(evs: list[dict], dropped: set[int]):
    eng = Engine(GoldCompiler())
    out = {}
    for e in evs:
        if e["seq"] in dropped:
            continue
        e = copy.deepcopy(e)
        if e["type"] == "SESSION_START":
            e["config"]["gap_timeout_ms"] = 10
        try:
            out[e["seq"]] = await eng.handle(e, validate_event(e), time.monotonic())
        except ValidationError as err:
            out[e["seq"]] = (err.status, {"error": err.code})
    return out


def diff(exp, got):
    """Return the names of graded fields that differ."""
    (es, eb), (gs, gb) = exp, got
    if es != gs:
        return [f"status {es}!={gs}"]
    if "error" in eb or "error" in gb:
        return [] if eb.get("error") == gb.get("error") else [f"error {eb.get('error')}!={gb.get('error')}"]
    bad = [k for k in GRADED if eb.get(k) != gb.get(k)]
    ef, gf = eb.get("facts") or {}, gb.get("facts") or {}
    bad += [f"facts.{k}" for k in sorted(set(ef) | set(gf)) if ef.get(k, "<absent>") != gf.get(k, "<absent>")]
    if ef or gf or eb.get("decision") != "ACK":
        if not isinstance(gb.get("explanation"), str) or not gb.get("explanation"):
            bad.append("explanation")
    return bad


class Night:
    def __init__(self, rng: random.Random, idx: int):
        self.rng, self.idx = rng, idx
        self.sid = f"JG-{uuid.uuid4().hex[:8]}"
        self.evs = make_night(rng, self.sid)
        inner = [e["seq"] for e in self.evs[1:-1]]
        self.dropped = set(rng.sample(inner, rng.randint(1, 2)))
        self.score = Counter()
        self.fails: list[str] = []
        self.lat: list[float] = []

    def check(self, cat, exp, got, label):
        bad = diff(exp, got)
        self.score[cat, "ok" if not bad else "bad"] += 1
        if bad:
            self.fails.append(f"night {self.idx} {label} [{cat}]: {', '.join(bad)} | exp={exp[1]} got={got[1]}")

    async def post(self, c, e):
        t = time.monotonic()
        try:
            r = await c.post(BASE + "/decide", json=strip_gold(e))
            res = (r.status_code, r.json())
        except Exception as ex:  # noqa: BLE001
            res = (0, {"error": f"transport {type(ex).__name__}"})
        self.lat.append(time.monotonic() - t)
        return res

    async def run(self, c):
        rng, evs = self.rng, self.evs
        exp = await oracle(evs, self.dropped)
        got: dict[int, tuple] = {}
        cat_of: dict[int, str] = {}

        got[1] = await self.post(c, evs[0])
        cat_of[1] = "ack"
        i, n = 1, len(evs) - 1
        while i < n:
            if rng.random() < 0.4:  # out-of-order wave
                k = rng.randint(3, 7)
                wave = [e for e in evs[i:min(i + k, n)] if e["seq"] not in self.dropped]
                i = min(i + k, n)
                sends = wave + [rng.choice(wave)] if wave and rng.random() < 0.4 else list(wave)
                rng.shuffle(sends)
                tasks = []
                for e in sends:
                    tasks.append((e["seq"], asyncio.create_task(self.post(c, e))))
                    await asyncio.sleep(rng.random() * 0.1)
                for seq, task in tasks:
                    res = await task
                    if seq in got:
                        self.check("duplicate", got[seq], res, f"seq {seq} dup-in-wave")
                    else:
                        got[seq] = res
                        cat_of[seq] = "out_of_order"
                continue
            e = evs[i]
            i += 1
            if e["seq"] in self.dropped:
                continue
            money = "amount" in e and e["type"] not in ("SALARY_CREDIT", "REMITTANCE_IN")
            if money and rng.random() < 0.25:
                mut, st, code = rng.choice(BROKEN)
                b = copy.deepcopy(e)
                mut(b)
                self.check("validation", (st, {"error": code}), await self.post(c, b), f"seq {e['seq']} broken")
            got[e["seq"]] = await self.post(c, e)
            cat_of[e["seq"]] = "sequential"
            if money and rng.random() < 0.15:
                m = copy.deepcopy(e)
                m["amount"] += 1
                self.check("validation", (409, {"error": "PAYLOAD_MISMATCH"}), await self.post(c, m), f"seq {e['seq']} mismatch")
            if rng.random() < 0.1:
                d = copy.deepcopy(e)
                d["received_at"] = d["ts"]  # same payload, new delivery stamp
                self.check("duplicate", got[e["seq"]], await self.post(c, d), f"seq {e['seq']} redelivery")

        got[evs[-1]["seq"]] = await self.post(c, evs[-1])
        cat_of[evs[-1]["seq"]] = "ack"
        await asyncio.sleep(7)  # grader: late copy arrives >= 4 s after the slot was given up
        for s in sorted(self.dropped):
            self.check("late_copy", (409, {"error": "STALE_SEQ"}), await self.post(c, evs[s - 1]), f"seq {s} late")
        for s in rng.sample(sorted(got), min(3, len(got))):  # replay after the night
            self.check("duplicate", got[s], await self.post(c, evs[s - 1]), f"seq {s} replay")

        for s, res in got.items():
            e = evs[s - 1]
            cat = cat_of[s]
            if e["type"] in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
                cat = "money_" + cat
            elif e["type"] in ("SALARY_CREDIT", "REMITTANCE_IN"):
                cat = "credit"
            self.check(cat, exp[s], res, f"seq {s} {e['type']}")
        for s in exp:
            if s not in got:
                self.fails.append(f"night {self.idx} seq {s}: never answered")


async def main():
    rng = random.Random(SEED)
    nights = [Night(random.Random(rng.random()), i) for i in range(NIGHTS)]
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    t = time.monotonic()
    async with httpx.AsyncClient(timeout=10, limits=limits) as c:
        h = await c.get(BASE + "/health")
        print(f"/health -> {h.status_code} {h.text}")
        await asyncio.gather(*(n.run(c) for n in nights))
    total = Counter()
    for n in nights:
        total.update(n.score)
    cats = sorted({k for k, _ in total})
    print(f"\n{'category':<24}{'ok':>6}{'bad':>6}")
    for k in cats:
        print(f"{k:<24}{total[k, 'ok']:>6}{total[k, 'bad']:>6}")
    ok, bad = sum(v for (k, r), v in total.items() if r == "ok"), sum(v for (k, r), v in total.items() if r == "bad")
    lat = sorted(x for n in nights for x in n.lat)
    fails = [f for n in nights for f in n.fails]
    print(f"\n{ok}/{ok + bad} checks passed over {NIGHTS} concurrent nights in {time.monotonic() - t:.1f}s; "
          f"latency p50 {lat[len(lat) // 2]:.2f}s p99 {lat[int(len(lat) * .99)]:.2f}s max {lat[-1]:.2f}s")
    for f in fails[:15]:
        print("FAIL", f[:600])
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
