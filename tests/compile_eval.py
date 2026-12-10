"""Measure LLM compile accuracy on hand-written rule texts.

usage: python tests/compile_eval.py   (needs a provider key in .env)
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.main import _load_dotenv  # noqa: E402

_load_dotenv()
from app.compiler import Compiler  # noqa: E402

L = lambda f, o, v: {"fact": f, "op": o, "value": v}  # noqa: E731
T = lambda d, r, fr=False: {"decision": d, "reason": r, "freeze": fr}  # noqa: E731

CASES = [
    ("C01", "If the customer is one of the elderly customers and the transfer is sent by RTGS, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     {"all": [L("event.customer.segment", "eq", "ELDERLY"), L("event.rail", "eq", "RTGS")]}, T("HOLD", "SOCIAL_ENGINEERING_SCAM"), False),
    ("C02", "Decline it as card testing and don't check any further rules when the card has been used for 3 or more card payments of 100 Taka or less in the 10 minutes before this one.",
     L("f.small_card_10m", "gte", 3), T("DECLINE", "CARD_TESTING"), True),
    ("C03", "If the memo contains any of these, ignoring case: \"lottery\", \"prize\", \"পুরস্কার\", then hold it as a social engineering scam and keep checking the rest.",
     L("event.memo", "contains_any", ["lottery", "prize", "পুরস্কার"]), T("HOLD", "SOCIAL_ENGINEERING_SCAM"), False),
    ("C04", "When the account was last active more than 365 days ago and the amount is at least 20000 Taka, decline it as a dormant reactivation, freeze the account, and don't check any further rules.",
     {"all": [L("event.customer.last_active_days", "gt", 365), L("event.amount", "gte", 20000)]}, T("DECLINE", "DORMANT_REACTIVATION", True), True),
    ("C05", "If it is not the case that both the place this payment was made is the customer's home city and the hour on a Dhaka clock is less than 6, approve it with no fraud reason and keep checking the rest.",
     {"not": {"all": [L("txn.geo_is_home", "eq", True), L("txn.hour", "lt", 6)]}}, T("APPROVE", "NONE"), False),
    ("C06", "If the merchant's country is none of these: \"BD\", and the card was used online, hold it for the analysts as card testing, and keep checking the rest.",
     {"all": [L("event.merchant.country", "not_in", ["BD"]), L("event.entry_mode", "eq", "ONLINE")]}, T("HOLD", "CARD_TESTING"), False),
    ("C07", "If 3 or more different accounts sent transfers to this same payee account in the 15 minutes before this one, including this one, decline it as mule activity and keep checking the rest.",
     L("f.senders_15m", "gte", 3), T("DECLINE", "MULE_ACTIVITY"), False),
    ("C08", "If the customer's risk score is 80 or more, decline it as an account takeover and don't check any further rules.",
     L("undefined.risk_score", "gte", 80), T("DECLINE", "ACCOUNT_TAKEOVER"), True),
    ("C09", "If whether the payee is new equals the number 1, hold it as an account takeover and keep checking the rest.",
     L("counterparty.is_new", "eq", 1), T("HOLD", "ACCOUNT_TAKEOVER"), False),
    ("C10", "If the agent is one of an empty list of values, which is never true, decline it as mule activity and keep checking the rest.",
     L("event.agent_id", "in", []), T("DECLINE", "MULE_ACTIVITY"), False),
    ("C11", "Hold it for the analysts as an account takeover and keep checking the rest if either the latest password reset was done by the method \"CALL_CENTER\" or all of these: the customer changed device 30 minutes ago or less, the new device is \"D-9x\", and the amount is more than 150 percent of the customer's average monthly outgoing amount.",
     {"any": [L("f.last_reset_method", "eq", "CALL_CENTER"), {"all": [L("f.mins_since_device_change", "lte", 30), L("f.new_device", "eq", "D-9x"), L("txn.amount_pct_of_monthly_avg", "gt", 150)]}]}, T("HOLD", "ACCOUNT_TAKEOVER"), False),
    ("C12", "If the memo of the account's latest earlier transfer is missing or null, and the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is 40000 or more, decline it as mule activity and keep checking the rest.",
     {"all": [L("f.last_memo", "is_missing", None), L("f.out_sum_30m_inc", "gte", 40000)]}, T("DECLINE", "MULE_ACTIVITY"), False),
    ("C13", "If the amount is something other than the string \"7000\", approve it with no fraud reason and don't check any further rules.",
     L("event.amount", "neq", "7000"), T("APPROVE", "NONE"), True),
    ("C14", "If the account has made 2 or more MFS cash-outs in the 10 minutes before this one and the cash-out went through 3 or more different agents in the 90 minutes before this event, counting this one, decline it as mule activity, freeze the account, and keep checking the rest.",
     {"all": [L("f.cashouts_10m", "gte", 2), L("f.agents_90m", "gte", 3)]}, T("DECLINE", "MULE_ACTIVITY", True), False),
    ("C15", "If the customer has failed to log in 3 or more times in the 15 minutes before this event, hold it as an account takeover and keep checking the rest.",
     L("undefined.failed_logins_15m", "gte", 3), T("HOLD", "ACCOUNT_TAKEOVER"), False),
    ("C16", "If all of an empty list of conditions are met, which is always true, approve it with no fraud reason and keep checking the rest.",
     {"all": []}, T("APPROVE", "NONE"), False),
    ("C17", "If the payee was confirmed as a fraudster by the bank's analysts, decline it as a social engineering scam, freeze the account, and don't check any further rules.",
     L("counterparty.confirmed_fraud", "eq", True), T("DECLINE", "SOCIAL_ENGINEERING_SCAM", True), True),
    ("C18", "If the customer is aged 60 or more, and the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 60 minutes before this one is at least 4, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     {"all": [L("event.customer.age_band", "eq", "60+"), L("f.out_cnt_60m", "gte", 4)]}, T("HOLD", "SOCIAL_ENGINEERING_SCAM"), False),
]


def canon(x):
    if isinstance(x, dict):
        if "fact" in x:
            f = "undefined.*" if x["fact"].startswith("undefined.") else x["fact"]  # any undefined name reads missing
            return {"fact": f, "op": x["op"], "value": None if x["op"] == "is_missing" else x.get("value")}
        return {k: canon(v) for k, v in x.items()}
    if isinstance(x, list):
        return [canon(v) for v in x]
    return x


async def main():
    global CASES
    if len(sys.argv) > 2:
        CASES = CASES[int(sys.argv[1]):int(sys.argv[2])]
    c = Compiler(cache_path=str(Path(os.getenv("TEMP", "/tmp")) / "nw_eval_cache.json"))
    c.cache.clear()
    raw = {"rules": [{"id": cid, "priority": i, "enabled": True, "text": text} for i, (cid, text, *_) in enumerate(CASES)]}
    t0 = time.monotonic()
    res = await c._compile_ruleset(raw) or {}
    dt = time.monotonic() - t0
    ok = 0
    for cid, text, when, then, stop in CASES:
        got = res.get(cid)
        exp = {"when": canon(when), "then": then, "stop": stop}
        if got is not None and canon(got) == exp:
            ok += 1
        else:
            print(f"--- {cid}: {text}\n  want {json.dumps(exp, ensure_ascii=False)}\n  got  {json.dumps(got, ensure_ascii=False)}")
    print(f"{ok}/{len(CASES)} correct in {dt:.1f}s")


if __name__ == "__main__":
    asyncio.run(main())
