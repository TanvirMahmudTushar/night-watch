"""Night state, ordering and the decision pipeline (Problem Statement §6, §10)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import defaultdict

from .facts import FactContext, dhaka_dt
from .keywords import GRADED_FACTS, MONEY_IN, MONEY_OUT
from .ruleeval import evaluate, facts_read
from .validate import ValidationError

log = logging.getLogger("nightwatch.engine")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
DEFAULT_DEFAULT = {"decision": "APPROVE", "reason": "NONE"}
# Extra wait on top of gap_timeout_ms before giving a missing seq up. Safe by the spec: a late copy of a
# truly dropped event arrives at least 4 s after the grader gave its slot up, so it is still STALE; the
# grace only rescues events that the network delayed a little (TLS handshakes, jitter).
GAP_GRACE_S = float(os.getenv("GAP_GRACE_MS", "1500")) / 1000.0
REQUEST_BUDGET_S = 6.0  # leave headroom under the grader's 8 s per request (network included)


def canonical(ev: dict) -> str:
    """Identity of a delivery: the payload without the network stamp."""
    body = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _fmt(v) -> str:
    return json.dumps(v, ensure_ascii=False)


class Rule:
    __slots__ = ("id", "priority", "when", "decision", "reason", "freeze", "stop")

    def __init__(self, meta: dict, comp: dict):
        self.id = meta["id"]
        self.priority = meta.get("priority", 0)
        self.when = comp["when"]
        then = comp["then"]
        self.decision = then["decision"]
        self.reason = then.get("reason", "NONE")
        self.freeze = bool(then.get("freeze", False)) and self.decision == "DECLINE"
        self.stop = bool(comp.get("stop", False))


class RulesetHandle:
    """A ruleset as received plus its (possibly still running) compilation."""

    def __init__(self, raw, prev: "RulesetHandle | None", compiler):
        self.raw = raw if isinstance(raw, dict) else {}
        self.prev = prev
        rules = self.raw.get("rules") or []
        self.metas = [r for r in rules if isinstance(r, dict) and "id" in r]
        self.compiler = compiler
        self.task = compiler.compile_ruleset(self.raw)
        self.started = time.monotonic()
        self._rules: list[Rule] | None = None

    @property
    def default(self) -> dict:
        d = self.raw.get("default")
        return d if isinstance(d, dict) and d.get("decision") else DEFAULT_DEFAULT

    def _retry_if_incomplete(self):
        """A finished compile that missed enabled rules is relaunched (cached rules are free)."""
        if not self.task.done() or time.monotonic() - self.started < 3.0:
            return
        res = None if self.task.cancelled() or self.task.exception() else self.task.result()
        if any(m.get("enabled") is True and (res is None or m["id"] not in res) for m in self.metas):
            log.warning("recompiling incomplete ruleset %s", self.raw.get("version"))
            self.task = self.compiler.compile_ruleset(self.raw)
            self.started = time.monotonic()

    async def wait(self, deadline: float):
        if self._rules is not None:
            return self._rules
        self._retry_if_incomplete()
        try:
            res = await asyncio.wait_for(asyncio.shield(self.task), max(0.05, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            log.warning("compile not ready before deadline; falling back")
            return None
        except Exception:
            log.exception("compile failed")
            return None
        if res is None:
            return None
        rules = []
        for m in self.metas:
            if m.get("enabled") is True and m["id"] in res:
                try:
                    rules.append(Rule(m, res[m["id"]]))
                except Exception:
                    log.exception("bad compiled rule %s", m.get("id"))
        rules.sort(key=lambda r: (r.priority, r.id))
        if all(m.get("enabled") is not True or m["id"] in res for m in self.metas):
            self._rules = rules  # complete: freeze it; partial results are recomputed later
        return rules


class Session:
    def __init__(self, sid: str, start_event: dict, compiler):
        cfg = start_event["config"]
        self.sid = sid
        self.compiler = compiler
        self.balances: dict[str, int] = {}
        for a in cfg["accounts"]:
            self.balances[a["account_id"]] = a["balance"]
        self.capacity = cfg["hold_capacity_per_hour"]
        self.gap_s = cfg["gap_timeout_ms"] / 1000.0 + GAP_GRACE_S
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}
        self.holds_used: dict[str, int] = defaultdict(int)
        self.fraud_payees: set[str] = set()
        self.history: list[tuple[dict, int]] = []
        self.by_seq: dict[int, dict] = {}
        self.handle: RulesetHandle | None = None
        # sequencing
        self.next_seq = start_event["seq"]
        self.processed: dict[int, tuple[str, int, dict]] = {}
        self.pending: dict[int, tuple[str, dict, int, float, asyncio.Future]] = {}
        self.inflight: tuple[int, str, asyncio.Future] | None = None
        self.skipped: set[int] = set()
        self.draining = False
        self.timer: asyncio.TimerHandle | None = None
        self.timer_seq: int | None = None
        self.last_active = time.monotonic()

    # ------------------------------------------------------------------ #
    # sequencing
    # ------------------------------------------------------------------ #
    async def submit(self, ev: dict, ts: int, arrived: float):
        self.last_active = time.monotonic()
        seq = ev["seq"]
        canon = canonical(ev)
        if seq in self.processed:
            c, status, body = self.processed[seq]
            if c != canon:
                raise ValidationError(409, "PAYLOAD_MISMATCH")
            return status, body
        if self.inflight and self.inflight[0] == seq:
            if self.inflight[1] != canon:
                raise ValidationError(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(self.inflight[2])
        if seq in self.pending:
            if self.pending[seq][0] != canon:
                raise ValidationError(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(self.pending[seq][4])
        if seq < self.next_seq or seq in self.skipped:
            raise ValidationError(409, "STALE_SEQ")
        self._check_accounts(ev)
        if ev["type"] == "RULES_UPDATE" and isinstance(ev.get("rules"), dict):
            # warm the compile cache now: an early (out-of-order) update is ready by its turn
            self.compiler.compile_ruleset(ev["rules"])
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (canon, ev, ts, arrived, fut)
        self._kick()
        return await asyncio.shield(fut)

    def _check_accounts(self, ev: dict):
        typ = ev["type"]
        if typ in MONEY_IN or typ in MONEY_OUT:
            if ev["account_id"] not in self.balances:
                raise ValidationError(400, "UNKNOWN_ACCOUNT")
            if typ == "TRANSFER" and ev.get("rail") == "INTERNAL":
                if ev["counterparty"]["account_id"] not in self.balances:
                    raise ValidationError(400, "UNKNOWN_ACCOUNT")

    def _kick(self):
        if not self.draining:
            self.draining = True
            asyncio.get_running_loop().create_task(self._drain())

    async def _drain(self):
        try:
            while self.next_seq in self.pending:
                seq = self.next_seq
                canon, ev, ts, arrived, fut = self.pending.pop(seq)
                self.inflight = (seq, canon, fut)
                try:
                    status, body = await self._process(ev, ts, arrived)
                except Exception:
                    log.exception("processing failed for %s seq %s", self.sid, seq)
                    status, body = 200, dict(ACK)
                self.processed[seq] = (canon, status, body)
                self.next_seq = seq + 1
                self.inflight = None
                if not fut.done():
                    fut.set_result((status, body))
        finally:
            self.draining = False
            self.inflight = None
        self._arm_timer()

    def _arm_timer(self):
        """Start the gap timer for the missing `next_seq` if later events wait."""
        if not self.pending or self.next_seq in self.pending:
            self._cancel_timer()
            return
        if self.timer is not None and self.timer_seq == self.next_seq:
            return  # already counting down for this gap
        self._cancel_timer()
        self.timer_seq = self.next_seq
        self.timer = asyncio.get_running_loop().call_later(self.gap_s, self._on_gap, self.next_seq)

    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
        self.timer = None
        self.timer_seq = None

    def _on_gap(self, seq: int):
        self.timer = None
        self.timer_seq = None
        if self.draining or seq != self.next_seq or seq in self.pending or not self.pending:
            if not self.draining:
                self._arm_timer()
            return
        # every seq still missing below the first buffered event has been missing for the whole wait
        first_waiting = min(self.pending)
        log.info("session %s: giving up seq %s..%s", self.sid, seq, first_waiting - 1)
        for s in range(seq, first_waiting):
            self.skipped.add(s)
        self.next_seq = first_waiting
        self._kick()

    # ------------------------------------------------------------------ #
    # processing (called strictly in seq order)
    # ------------------------------------------------------------------ #
    def _remember(self, ev: dict, ts: int):
        self.history.append((ev, ts))
        self.by_seq[ev["seq"]] = ev

    async def _process(self, ev: dict, ts: int, arrived: float):
        typ = ev["type"]
        if typ == "SESSION_START":
            self.handle = RulesetHandle(ev["config"].get("rules"), None, self.compiler)
            self._remember(ev, ts)
            return 200, dict(ACK)
        if typ == "RULES_UPDATE":
            self.handle = RulesetHandle(ev.get("rules"), self.handle, self.compiler)
            self._remember(ev, ts)
            return 200, dict(ACK)
        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
            self._remember(ev, ts)
            return 200, dict(ACK)
        if typ in MONEY_IN:
            acct = ev["account_id"]
            self.balances[acct] += ev["amount"]
            self._remember(ev, ts)
            bal = self.balances[acct]
            return 200, {
                "decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                "actions": [], "balance_after": bal,
                "explanation": f"APPROVE: incoming {typ} of {ev['amount']} credited to {acct}; balance {bal}.",
            }
        if typ in MONEY_OUT:
            body = await self._money_out(ev, ts, arrived)
            self._remember(ev, ts)
            return 200, body
        self._remember(ev, ts)
        return 200, dict(ACK)

    def _verdict(self, ev: dict):
        ref, verdict = ev["ref_seq"], ev["verdict"]
        hold = self.holds.get(ref)
        if hold and hold["open"]:
            hold["open"] = False
            if verdict == "FRAUD":
                self.balances[hold["account"]] += hold["amount"]       # released
            elif hold["to"] is not None:
                self.balances[hold["to"]] += hold["amount"]            # captured, internal credit
        target = self.by_seq.get(ref)
        if verdict == "FRAUD" and target is not None and target.get("type") == "TRANSFER":
            payee = (target.get("counterparty") or {}).get("account_id")
            if payee is not None:
                self.fraud_payees.add(payee)

    async def _effective_rules(self, deadline: float):
        h = self.handle
        while h is not None:
            rules = await h.wait(deadline)
            if rules is not None:
                return h.default, rules
            h = h.prev
        return (self.handle.default if self.handle else DEFAULT_DEFAULT), []

    async def _money_out(self, ev: dict, ts: int, arrived: float) -> dict:
        acct, amt = ev["account_id"], ev["amount"]
        avail = self.balances[acct]
        if acct in self.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                    "actions": [], "balance_after": avail,
                    "explanation": f"DECLINE: account {acct} is frozen."}
        if avail < amt:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                    "actions": [], "balance_after": avail,
                    "explanation": f"DECLINE: available balance {avail} is lower than amount {amt}."}

        default, rules = await self._effective_rules(arrived + REQUEST_BUDGET_S)
        ctx = FactContext(self, ev, ts, avail)
        matched: list[Rule] = []
        for r in rules:
            if evaluate(r.when, ctx.get):
                matched.append(r)
                if r.stop:
                    break
        names: list[str] = []
        for r in rules:
            facts_read(r.when, names)
        facts = {n: ctx.get(n) for n in names if n in GRADED_FACTS}

        if matched:
            decision = max((r.decision for r in matched), key=lambda d: SEVERITY.get(d, 0))
            reasons = []
            for r in matched:  # only rules whose decision won contribute reasons (organiser clarification)
                if r.decision == decision and r.reason not in reasons:
                    reasons.append(r.reason)
            if len(reasons) > 1 and "NONE" in reasons:
                reasons.remove("NONE")
            source = ", ".join(r.id for r in matched)
        else:
            decision = default.get("decision", "APPROVE")
            reasons = [default.get("reason", "NONE")]
            source = "default"
        matched_ids = [r.id for r in matched]

        # step 5: analyst capacity, by the Dhaka hour the held event happened in
        if decision == "HOLD":
            hour_key = dhaka_dt(ts).strftime("%Y-%m-%dT%H")
            if self.holds_used[hour_key] >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.holds_used[hour_key] += 1

        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        # step 7: money effect
        internal_to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.balances[acct] -= amt
            if internal_to is not None:
                self.balances[internal_to] += amt
        elif decision == "HOLD":
            self.balances[acct] -= amt
            self.holds[ev["seq"]] = {"account": acct, "amount": amt, "to": internal_to, "open": True}

        fact_txt = ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())
        expl = f"{decision} by {source} ({', '.join(reasons)})"
        if fact_txt:
            expl += f"; facts: {fact_txt}."
        else:
            expl += "."
        return {
            "decision": decision, "reason_codes": reasons, "matched_rules": matched_ids,
            "actions": actions, "balance_after": self.balances[acct],
            "facts": facts, "explanation": expl,
        }


class Engine:
    def __init__(self, compiler):
        self.compiler = compiler
        self.sessions: dict[str, Session] = {}

    async def handle(self, ev: dict, ts: int, arrived: float):
        sid = ev["session_id"]
        sess = self.sessions.get(sid)
        if sess is None:
            if ev["type"] != "SESSION_START":
                raise ValidationError(400, "UNKNOWN_SESSION")
            sess = Session(sid, ev, self.compiler)
            self.sessions[sid] = sess
        return await sess.submit(ev, ts, arrived)

    def gc(self, max_idle_s: float = 6 * 3600):
        now = time.monotonic()
        for sid in [s for s, v in self.sessions.items()
                    if now - v.last_active > max_idle_s and not v.pending and not v.draining]:
            del self.sessions[sid]
