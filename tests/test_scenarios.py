"""In-process scenario tests for the engine (no LLM: rules carry their compiled form).

run: python -m pytest -q tests
"""
from __future__ import annotations

import asyncio
import copy
import json
import time

import pytest

from app.engine import Engine
from app.validate import ValidationError, validate_event


class FakeCompiler:
    """Uses rule['compiled'] instead of calling an LLM."""

    def compile_ruleset(self, raw):
        async def run():
            return {r["id"]: r["compiled"] for r in raw.get("rules", []) if "compiled" in r}
        return asyncio.get_running_loop().create_task(run())


CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 20000, "home_geo": "Rajshahi"}
CUST2 = dict(CUST, id="C-2")


def rule(rid, prio, when, decision, reason="NONE", freeze=False, stop=False, enabled=True):
    return {"id": rid, "priority": prio, "enabled": enabled, "text": rid,
            "compiled": {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze},
                         "stop": stop}}


def ts(minute: int, sec: int = 0) -> str:
    h, m = divmod(minute, 60)
    return f"2026-12-10T{22 + h:02d}:{m:02d}:{sec:02d}+06:00"


class Night:
    def __init__(self, sid="S-T", rules=None, capacity=5, accounts=None, gap_ms=300):
        self.eng = Engine(FakeCompiler())
        self.sid = sid
        self.cfg = {
            "night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": capacity, "gap_timeout_ms": gap_ms,
            "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
                                     {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}],
            "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"},
                      "rules": rules or []},
        }

    def ev(self, seq, typ, minute, **kw):
        e = {"session_id": self.sid, "seq": seq, "type": typ, "ts": ts(minute), "received_at": ts(minute, 1)}
        e.update(kw)
        return e

    async def send(self, e):
        try:
            t = validate_event(e)
            return await self.eng.handle(copy.deepcopy(e), t, time.monotonic())
        except ValidationError as err:
            return err.status, {"error": err.code}

    async def start(self):
        return await self.send(self.ev(1, "SESSION_START", 0, config=self.cfg))


def transfer(n: Night, seq, minute, amount, payee="X-1", first_seen=None, rail="NPSB", acct="A-1", cust=CUST, **kw):
    return n.ev(seq, "TRANSFER", minute, customer=cust, account_id=acct, amount=amount, rail=rail,
                device_id="D-1", geo="Dhaka",
                counterparty={"account_id": payee, "bank": "B", "name": "N", "first_seen": first_seen}, **kw)


def run(coro):
    return asyncio.run(coro)


def test_ledger_hold_verdict_freeze():
    async def go():
        n = Night(rules=[
            rule("R1", 10, {"fact": "event.amount", "op": "gte", "value": 8000}, "DECLINE",
                 "ACCOUNT_TAKEOVER", freeze=True, stop=True),
            rule("R2", 20, {"fact": "f.out_count_10m", "op": "gte", "value": 1}, "HOLD", "MULE_ACTIVITY"),
            rule("R3", 30, {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}, "HOLD",
                 "SOCIAL_ENGINEERING_SCAM", enabled=False),
        ])
        assert (await n.start())[0] == 200
        s, b = await n.send(transfer(n, 2, 5, 1000))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 9000
        assert b["facts"] == {"f.out_count_10m": 0}, b["facts"]
        s, b = await n.send(transfer(n, 3, 6, 500))
        assert b["decision"] == "HOLD" and b["reason_codes"] == ["MULE_ACTIVITY"] and b["balance_after"] == 8500
        s, b = await n.send(n.ev(4, "ANALYST_VERDICT", 7, ref_seq=3, verdict="FRAUD"))
        assert b["decision"] == "ACK"
        s, b = await n.send(transfer(n, 5, 8, 8500))
        assert b["decision"] == "DECLINE" and b["matched_rules"] == ["R1"]
        assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["balance_after"] == 9000
        s, b = await n.send(transfer(n, 6, 9, 10))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
        s, b = await n.send(n.ev(7, "SALARY_CREDIT", 10, customer=CUST, account_id="A-1", amount=100, source="X"))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 9100
        # confirmed fraud flag set by the FRAUD verdict on seq 3's payee
        sess = n.eng.sessions["S-T"]
        assert "X-1" in sess.fraud_payees
    run(go())


def test_gap_timeout_and_stale_and_mismatch():
    async def go():
        n = Night(gap_ms=300)
        await n.start()
        t0 = time.monotonic()
        s, b = await n.send(transfer(n, 3, 6, 100))       # seq 2 missing
        assert time.monotonic() - t0 >= 0.29 and b["decision"] == "APPROVE" and b["balance_after"] == 9900
        s, b = await n.send(transfer(n, 2, 5, 100))       # late copy of the given-up seq
        assert (s, b) == (409, {"error": "STALE_SEQ"})
        s, b = await n.send(transfer(n, 3, 6, 100))       # duplicate
        assert b["balance_after"] == 9900
        s, b = await n.send(transfer(n, 3, 6, 999))       # same seq, other payload
        assert (s, b) == (409, {"error": "PAYLOAD_MISMATCH"})
    run(go())


def test_out_of_order_burst():
    async def go():
        n = Night(gap_ms=1500)
        await n.start()
        evs = [transfer(n, i, 5 + i, 1000) for i in range(2, 12)]
        order = [5, 3, 2, 8, 4, 6, 11, 7, 10, 9]
        tasks = []
        for i in order:
            tasks.append(asyncio.create_task(n.send(evs[i - 2])))
            await asyncio.sleep(0.005)
        res = await asyncio.gather(*tasks)
        by_seq = dict(zip(order, res))
        for i in range(2, 12):
            assert by_seq[i][1]["balance_after"] == 10000 - 1000 * (i - 1)
        # 11th: insufficient
        s, b = await n.send(transfer(n, 12, 20, 1000))
        assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["balance_after"] == 0
    run(go())


def test_capacity_and_internal():
    async def go():
        n = Night(capacity=1, rules=[rule("H", 1, {"fact": "event.amount", "op": "gt", "value": 0}, "HOLD", "MULE_ACTIVITY")])
        await n.start()
        s, b = await n.send(transfer(n, 2, 5, 100, payee="A-2", rail="INTERNAL"))
        assert b["decision"] == "HOLD"
        s, b = await n.send(transfer(n, 3, 6, 100, payee="A-2", rail="INTERNAL"))
        assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] and b["matched_rules"] == ["H"]
        sess = n.eng.sessions["S-T"]
        assert sess.balances["A-2"] == 5100 and sess.balances["A-1"] == 9800
        await n.send(n.ev(4, "ANALYST_VERDICT", 7, ref_seq=2, verdict="LEGIT"))
        assert sess.balances["A-2"] == 5200 and sess.balances["A-1"] == 9800
        await n.send(n.ev(5, "ANALYST_VERDICT", 8, ref_seq=2, verdict="FRAUD"))   # already resolved
        assert sess.balances["A-1"] == 9800
        s, b = await n.send(transfer(n, 6, 70, 100))   # next hour: capacity again
        assert b["decision"] == "HOLD"
    run(go())


def test_validation():
    async def go():
        n = Night()
        s, b = await n.send(transfer(n, 2, 5, 100))
        assert b == {"error": "UNKNOWN_SESSION"}
        await n.start()
        e = transfer(n, 2, 5, 100); del e["rail"]
        assert (await n.send(e))[1] == {"error": "MISSING_FIELD"}
        e = transfer(n, 2, 5, 100); e["rail"] = "SWIFT"
        assert (await n.send(e))[1] == {"error": "INVALID_FIELD"}
        e = transfer(n, 2, 5, -5)
        assert (await n.send(e))[1] == {"error": "INVALID_FIELD"}
        e = transfer(n, 2, 5, 10.5)
        assert (await n.send(e))[1] == {"error": "INVALID_FIELD"}
        e = transfer(n, 2, 5, True)
        assert (await n.send(e))[1] == {"error": "INVALID_FIELD"}
        e = transfer(n, 2, 5, 100); e["type"] = "WIRE"
        assert (await n.send(e))[1] == {"error": "UNKNOWN_TYPE"}
        e = transfer(n, 2, 5, 100, acct="A-9")
        assert (await n.send(e))[1] == {"error": "UNKNOWN_ACCOUNT"}
        e = transfer(n, 2, 5, 100, payee="A-9", rail="INTERNAL")
        assert (await n.send(e))[1] == {"error": "UNKNOWN_ACCOUNT"}
        e = transfer(n, 2, 5, 100); e["ts"] = "2026-12-10 22:05:00"
        assert (await n.send(e))[1] == {"error": "INVALID_FIELD"}
        e = transfer(n, 2, 5, 100); del e["counterparty"]["first_seen"]
        assert (await n.send(e))[1] == {"error": "MISSING_FIELD"}
        e = transfer(n, 2, 5, 100); e["memo"] = None
        s, b = await n.send(e)
        assert s == 200 and b["decision"] == "APPROVE"   # null memo is fine; seq 2 now taken
    run(go())


def test_features():
    async def go():
        names = ["f.failed_logins_20m", "f.mins_since_login", "f.devices_60m", "f.dev_people_60m",
                 "f.out_sum_30m_inc", "f.out_sum_30m", "f.senders_15m", "f.payers_60m", "f.last_memo",
                 "f.mins_since_out", "counterparty.mins_since_beneficiary_add", "f.card_30m",
                 "txn.amount_pct_of_monthly_avg", "txn.geo_is_home", "account.balance", "txn.hour",
                 "counterparty.first_seen_days", "f.tr_max_60m", "f.out_new_sum_90m", "f.cust_amt_60m",
                 "undefined.risk_score"]
        when = {"all": [{"fact": x, "op": "is_missing"} for x in names]}
        n = Night(rules=[rule("F", 1, when, "HOLD")], capacity=0)
        await n.start()
        await n.send(n.ev(2, "LOGIN", 1, customer=CUST, device_id="D-1", geo="Dhaka", success=False))
        await n.send(n.ev(3, "LOGIN", 2, customer=CUST, device_id="D-2", geo="Dhaka", success=True))
        await n.send(n.ev(4, "LOGIN", 3, customer=CUST2, device_id="D-1", geo="Dhaka", success=True))
        await n.send(n.ev(5, "BENEFICIARY_ADD", 4, customer=CUST,
                          beneficiary={"account_id": "X-7", "bank": "B", "name": "N"}))
        await n.send(transfer(n, 6, 10, 2000, payee="X-7", memo="rent"))
        await n.send(transfer(n, 7, 12, 1500, payee="X-7", acct="A-2", cust=CUST2))
        s, b = await n.send(transfer(n, 8, 21, 3000, payee="X-7", first_seen="2026-12-01"))
        f = b["facts"]
        assert "undefined.risk_score" not in f
        exp = {"f.failed_logins_20m": 1, "f.mins_since_login": 19, "f.devices_60m": 2, "f.dev_people_60m": 2,
               "f.out_sum_30m_inc": 5000, "f.out_sum_30m": 2000, "f.senders_15m": 2, "f.payers_60m": 2,
               "f.last_memo": "rent", "f.mins_since_out": 11, "counterparty.mins_since_beneficiary_add": 17,
               "f.card_30m": None, "txn.amount_pct_of_monthly_avg": 15, "txn.geo_is_home": False,
               "account.balance": 8000, "txn.hour": 22, "counterparty.first_seen_days": 9,
               "f.tr_max_60m": 2000, "f.out_new_sum_90m": 2000, "f.cust_amt_60m": 2000}
        for k, v in exp.items():
            assert f[k] == v and type(f[k]) is type(v), (k, f[k], v)
        assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] or b["matched_rules"] == []
    run(go())


def test_operators_strict_types():
    from app.ruleeval import leaf
    assert leaf(True, "eq", 1) is False
    assert leaf(True, "neq", 1) is False
    assert leaf(None, "neq", 5) is False
    assert leaf(None, "not_in", ["a"]) is False
    assert leaf("a", "not_in", []) is True
    assert leaf("a", "in", []) is False
    assert leaf("Hello BKASH agent", "contains_any", ["bkash"]) is True
    assert leaf("x", "contains_any", [""]) is True
    assert leaf(5, "contains_any", ["5"]) is False
    assert leaf(7000, "eq", "7000") is False
    assert leaf(5, "gte", 5) and not leaf(5, "gt", 5)
    assert leaf(None, "is_missing", None) and not leaf(0, "is_missing", None)


class FlakyCompiler(FakeCompiler):
    """First compile returns nothing (rate limited), later ones succeed."""

    def __init__(self):
        self.calls = 0

    def compile_ruleset(self, raw):
        self.calls += 1
        if self.calls == 1:
            async def fail():
                return None
            return asyncio.get_running_loop().create_task(fail())
        return super().compile_ruleset(raw)


def test_recompile_after_failure(monkeypatch):
    async def go():
        import app.engine as eng_mod
        n = Night(rules=[rule("H", 1, {"fact": "event.amount", "op": "gt", "value": 0}, "HOLD", "MULE_ACTIVITY")])
        n.eng = Engine(FlakyCompiler())
        await n.start()
        s, b = await n.send(transfer(n, 2, 5, 100))
        assert b["decision"] == "APPROVE" and b["matched_rules"] == []   # rules unavailable: default
        sess = n.eng.sessions["S-T"]
        sess.handle.started -= 10                                           # pretend time passed
        s, b = await n.send(transfer(n, 3, 6, 100))
        assert b["decision"] == "HOLD" and b["matched_rules"] == ["H"]      # recovered
    run(go())


def test_undefined_event_fields_are_missing():
    from app.facts import FactContext

    class S:
        history, fraud_payees = [], set()
    ev = {"type": "TRANSFER", "seq": 4, "received_at": "x", "amount": 5, "customer": {"id": "C"}}
    ctx = FactContext(S(), ev, 0, 10)
    assert ctx.get("event.amount") == 5
    assert ctx.get("event.received_at") is None and ctx.get("event.seq") is None
    assert ctx.get("event.customer") is None and ctx.get("event.customer.id") == "C"


def test_consecutive_drops_single_wait():
    async def go():
        from app.engine import GAP_GRACE_S
        n = Night(gap_ms=200)
        await n.start()
        t0 = time.monotonic()
        s, b = await n.send(transfer(n, 4, 7, 100))          # seq 2 and 3 both lost
        dt = time.monotonic() - t0
        assert b["balance_after"] == 9900
        assert dt < 0.2 + GAP_GRACE_S + 0.3, dt              # one wait, not one per missing seq
        for late in (2, 3):
            assert (await n.send(transfer(n, late, 5, 100))) == (409, {"error": "STALE_SEQ"})
    run(go())


def test_reasons_only_from_winning_decision():
    async def go():
        always = {"all": []}
        n = Night(rules=[rule("A", 1, always, "HOLD", "SOCIAL_ENGINEERING_SCAM"),
                         rule("B", 2, always, "DECLINE", "MULE_ACTIVITY"),
                         rule("C", 3, always, "APPROVE", "NONE"),
                         rule("D", 4, always, "DECLINE", "CARD_TESTING")])
        await n.start()
        s, b = await n.send(transfer(n, 2, 1, 100))
        assert b["decision"] == "DECLINE" and b["matched_rules"] == ["A", "B", "C", "D"]
        assert b["reason_codes"] == ["MULE_ACTIVITY", "CARD_TESTING"]
    run(go())
