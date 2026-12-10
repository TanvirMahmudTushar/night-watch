"""HTTP-level edge cases against a running service (no LLM needed).

usage: python tests/http_edge.py [BASE_URL]
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
FAILS = []


def check(name, cond, info=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  -> {info}"))
    if not cond:
        FAILS.append(name)


def ts(m, s=0):
    return f"2026-12-10T{22 + m // 60:02d}:{m % 60:02d}:{s:02d}+06:00"


class N:
    def __init__(self, gap=1500, cap=5, rules=None):
        self.sid = "E-" + uuid.uuid4().hex[:8]
        self.cfg = {"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
                    "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
                    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 80000},
                                 {"account_id": "A-2", "customer_id": "C-2", "balance": 1000}],
                    "rules": rules or {"version": "R0", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}

    def ev(self, seq, typ, m, **kw):
        e = {"session_id": self.sid, "seq": seq, "type": typ, "ts": ts(m), "received_at": ts(m, 2)}
        e.update(kw)
        return e

    def tr(self, seq, m, amount, **kw):
        base = dict(customer=CUST, account_id="A-1", amount=amount, rail="NPSB", device_id="D-1", geo="Dhaka",
                    counterparty={"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None})
        base.update(kw)
        return self.ev(seq, "TRANSFER", m, **base)


async def post(c, body, raw=None, headers=None):
    r = await c.post(BASE + "/decide", content=raw if raw is not None else json.dumps(body, ensure_ascii=False).encode(),
                     headers=headers or {"Content-Type": "application/json"})
    try:
        return r.status_code, r.json(), r.headers.get("content-type", "")
    except Exception:
        return r.status_code, {"_raw": r.text[:200]}, r.headers.get("content-type", "")


async def main():
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(BASE + "/health")
        check("GET /health 200 {status:ok}", r.status_code == 200 and r.json() == {"status": "ok"}, r.text)

        # ---- malformed / validation ----
        for name, raw, code in [("not json", b"hello", "MALFORMED_JSON"), ("empty body", b"", "MALFORMED_JSON"),
                                ("json array", b"[1,2]", "MALFORMED_JSON"), ("json string", b'"x"', "MALFORMED_JSON"),
                                ("truncated", b'{"session_id": "S"', "MALFORMED_JSON"), ("empty object", b"{}", "MISSING_FIELD")]:
            s, b, ct = await post(c, None, raw)
            check(f"{name} -> 400 {code}", s == 400 and b == {"error": code} and "json" in ct, (s, b, ct))

        n = N()
        s, b, _ = await post(c, n.tr(2, 5, 100))
        check("unknown session -> 400 UNKNOWN_SESSION", (s, b) == (400, {"error": "UNKNOWN_SESSION"}), (s, b))
        s, b, _ = await post(c, n.ev(1, "SESSION_START", 0, config=n.cfg), headers={"Content-Type": "text/plain"})
        check("SESSION_START (text/plain header) -> ACK", s == 200 and b == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}, (s, b))
        s, b, _ = await post(c, n.ev(1, "SESSION_START", 0, config=n.cfg))
        check("duplicate SESSION_START -> same ACK", s == 200 and b["decision"] == "ACK", (s, b))
        cfg2 = dict(n.cfg, hold_capacity_per_hour=9)
        s, b, _ = await post(c, n.ev(1, "SESSION_START", 0, config=cfg2))
        check("SESSION_START other payload -> 409 PAYLOAD_MISMATCH", (s, b) == (409, {"error": "PAYLOAD_MISMATCH"}), (s, b))

        bad_cases = [
            ("missing type", lambda e: e.pop("type"), "MISSING_FIELD"),
            ("null amount", lambda e: e.update(amount=None), "MISSING_FIELD"),
            ("missing customer", lambda e: e.pop("customer"), "MISSING_FIELD"),
            ("missing counterparty.first_seen key", lambda e: e["counterparty"].pop("first_seen"), "MISSING_FIELD"),
            ("unknown type", lambda e: e.update(type="WIRE"), "UNKNOWN_TYPE"),
            ("amount 0", lambda e: e.update(amount=0), "INVALID_FIELD"),
            ("amount string", lambda e: e.update(amount="100"), "INVALID_FIELD"),
            ("amount float", lambda e: e.update(amount=100.5), "INVALID_FIELD"),
            ("rail unknown", lambda e: e.update(rail="SWIFT"), "INVALID_FIELD"),
            ("bad ts", lambda e: e.update(ts="2026-12-10T25:00:00+06:00"), "INVALID_FIELD"),
            ("seq string", lambda e: e.update(seq="2"), "INVALID_FIELD"),
            ("seq 0", lambda e: e.update(seq=0), "INVALID_FIELD"),
            ("first_seen bad date", lambda e: e["counterparty"].update(first_seen="yesterday"), "INVALID_FIELD"),
            ("segment unknown", lambda e: e["customer"].update(segment="VIP"), "INVALID_FIELD"),
            ("memo number", lambda e: e.update(memo=5), "INVALID_FIELD"),
            ("unknown account", lambda e: e.update(account_id="A-404"), "UNKNOWN_ACCOUNT"),
            ("internal to unknown", lambda e: (e.update(rail="INTERNAL"), e["counterparty"].update(account_id="A-404")), "UNKNOWN_ACCOUNT"),
        ]
        for name, mut, code in bad_cases:
            e = json.loads(json.dumps(n.tr(2, 5, 100)))
            mut(e)
            s, b, _ = await post(c, e)
            check(f"{name} -> {code}", b == {"error": code} and s == 400, (s, b))

        # invalid events do not take the seq's turn: a valid seq 2 is still accepted
        s, b, _ = await post(c, n.tr(2, 5, 100, memo=None))
        check("valid seq 2 after invalid copies -> APPROVE 79900",
              s == 200 and b.get("decision") == "APPROVE" and b.get("balance_after") == 79900 and "explanation" in b, (s, b))
        s, b, _ = await post(c, n.tr(2, 5, 100, memo=None))
        check("duplicate -> identical answer", b.get("balance_after") == 79900, b)
        s, b, _ = await post(c, n.tr(2, 5, 999))
        check("same seq, other payload -> 409 PAYLOAD_MISMATCH", (s, b) == (409, {"error": "PAYLOAD_MISMATCH"}), (s, b))

        # extra unknown fields are ignored; Bangla memo
        s, b, _ = await post(c, n.tr(3, 6, 100, memo="টাকা পাঠাও bhai", extra_field={"x": 1}))
        check("unknown fields + Bangla memo -> APPROVE", s == 200 and b.get("balance_after") == 79800, (s, b))

        # every non-money type -> plain ACK
        acks = [n.ev(4, "LOGIN", 7, customer=CUST, device_id="D-1", geo="Dhaka", success=True),
                n.ev(5, "DEVICE_CHANGE", 8, customer=CUST, old_device_id="D-1", new_device_id="D-2"),
                n.ev(6, "SIM_SWAP", 9, customer=CUST),
                n.ev(7, "PASSWORD_RESET", 10, customer=CUST, device_id="D-2", method="SMS_OTP"),
                n.ev(8, "BENEFICIARY_ADD", 11, customer=CUST, beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}),
                n.ev(9, "ANALYST_VERDICT", 12, ref_seq=3, verdict="LEGIT"),
                n.ev(10, "RULES_UPDATE", 13, rules={"version": "R1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []})]
        for e in acks:
            s, b, _ = await post(c, e)
            check(f"{e['type']} -> plain ACK", s == 200 and b == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}, (s, b))

        # money in, card, bill, cash-out
        s, b, _ = await post(c, n.ev(11, "SALARY_CREDIT", 14, customer=CUST, account_id="A-1", amount=200, source="ACME"))
        check("SALARY_CREDIT -> APPROVE NONE +200", b.get("decision") == "APPROVE" and b.get("balance_after") == 80000 and b.get("reason_codes") == ["NONE"], b)
        s, b, _ = await post(c, n.ev(12, "REMITTANCE_IN", 15, customer=CUST, account_id="A-1", amount=1000, source_country="AE"))
        check("REMITTANCE_IN -> APPROVE +1000", b.get("balance_after") == 81000, b)
        s, b, _ = await post(c, n.ev(13, "CARD_TXN", 16, customer=CUST, account_id="A-1", amount=500, card_id="K-1",
                                     merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="POS"))
        check("CARD_TXN -> APPROVE -500", b.get("balance_after") == 80500, b)
        s, b, _ = await post(c, n.ev(14, "BILL_PAY", 17, customer=CUST, account_id="A-1", amount=500, biller_category="ELECTRICITY"))
        check("BILL_PAY -> APPROVE -500", b.get("balance_after") == 80000, b)
        s, b, _ = await post(c, n.ev(15, "MFS_CASHOUT", 18, customer=CUST, account_id="A-1", amount=90000, agent_id="AG", geo="Dhaka"))
        check("MFS_CASHOUT over balance -> INSUFFICIENT_FUNDS", b.get("reason_codes") == ["INSUFFICIENT_FUNDS"] and b.get("balance_after") == 80000 and b.get("matched_rules") == [], b)
        s, b, _ = await post(c, n.ev(16, "MFS_CASHOUT", 19, customer=CUST, account_id="A-1", amount=80000, agent_id="AG", geo="Dhaka"))
        check("MFS_CASHOUT exact balance -> APPROVE 0", b.get("decision") == "APPROVE" and b.get("balance_after") == 0, b)

        # ---- ordering: dropped event, late copy, burst ----
        n2 = N(gap=1500)
        await post(c, n2.ev(1, "SESSION_START", 0, config=n2.cfg))
        t0 = time.monotonic()
        r4, r5 = await asyncio.gather(post(c, n2.tr(4, 6, 100)), post(c, n2.tr(5, 7, 100)))
        # seq 2 and 3 are both missing: two gap timeouts
        dt = time.monotonic() - t0
        check(f"two dropped seqs given up in {dt:.1f}s (<8s)", dt < 8 and r4[1].get("balance_after") == 79900 and r5[1].get("balance_after") == 79800, (r4, r5))
        s, b, _ = await post(c, n2.tr(2, 4, 100))
        check("late copy of dropped seq -> 409 STALE_SEQ", (s, b) == (409, {"error": "STALE_SEQ"}), (s, b))
        s, b, _ = await post(c, n2.tr(2, 4, 100))
        check("second late copy -> 409 STALE_SEQ", (s, b) == (409, {"error": "STALE_SEQ"}), (s, b))

        n3 = N(gap=1500)
        await post(c, n3.ev(1, "SESSION_START", 0, config=n3.cfg))
        evs = [n3.tr(i, 1 + i, 1000) for i in range(2, 32)]
        import random
        random.seed(3)
        order = evs[:]
        random.shuffle(order)
        order += random.sample(evs, 8)  # duplicates inside the burst
        t0 = time.monotonic()
        res = await asyncio.gather(*(post(c, e) for e in order))
        dt = time.monotonic() - t0
        ok = all(b.get("balance_after") == 80000 - 1000 * (e["seq"] - 1) for e, (s, b, _) in zip(order, res))
        check(f"38-request shuffled burst with duplicates correct in {dt:.2f}s", ok and dt < 8,
              [(e["seq"], b) for e, (s, b, _) in zip(order, res)][:5])

    print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED: ' + ', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
