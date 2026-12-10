"""Keyword table of the Night Watch rule language (Rule Language §2).

Everything a compiled rule can read lives here: event types, event field
paths, built-in facts and history features.  Features are described
declaratively by `Feature` specs and computed by `app.facts`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT
OUT4 = frozenset(MONEY_OUT)

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
}
OPERATORS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out",
    "event.customer.home_geo", "event.geo", "event.device_id", "event.rail", "event.memo",
    "event.counterparty.account_id", "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id", "event.merchant.id",
    "event.merchant.category", "event.merchant.country", "event.entry_mode",
    "event.biller_category", "event.source", "event.source_country", "event.success",
    "event.old_device_id", "event.new_device_id", "event.method",
    "event.beneficiary.account_id", "event.beneficiary.bank", "event.beneficiary.name",
    "event.ref_seq", "event.verdict",
}

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _f_failed(e) -> bool:
    return e.get("success") is False


def _f_success(e) -> bool:
    return e.get("success") is True


def _f_big(e) -> bool:
    a = e.get("amount")
    return _is_num(a) and a >= 10000


def _f_small(e) -> bool:
    a = e.get("amount")
    return _is_num(a) and a <= 100


def _f_new_payee(e) -> bool:
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


@dataclass(frozen=True)
class Feature:
    kind: str                      # count | distinct | sum | max | last | mins_since
    types: frozenset               # event types that qualify
    key: str                       # dotted path shared with the current event
    window: Optional[int] = None   # minutes, both ends included
    include_current: bool = False
    filt: Optional[Callable] = field(default=None, compare=False)
    value: Optional[str] = None    # dotted path counted / summed / maxed / returned


def _fs(*t):
    return frozenset(t)


FEATURES: dict[str, Feature] = {
    "f.agents_90m": Feature("distinct", _fs("MFS_CASHOUT"), "account_id", 90, True, None, "agent_id"),
    "f.bills_20m": Feature("count", _fs("BILL_PAY"), "account_id", 20),
    "f.card_30m": Feature("count", _fs("CARD_TXN"), "card_id", 30),
    "f.card_cnt_5m": Feature("count", _fs("CARD_TXN"), "card_id", 5),
    "f.card_count_10m": Feature("count", _fs("CARD_TXN"), "card_id", 10),
    "f.card_max_120m": Feature("max", _fs("CARD_TXN"), "card_id", 120, True, None, "amount"),
    "f.card_max_30m": Feature("max", _fs("CARD_TXN"), "card_id", 30, False, None, "amount"),
    "f.card_txn_15m": Feature("count", _fs("CARD_TXN"), "card_id", 15),
    "f.cash_count_60m": Feature("count", _fs("MFS_CASHOUT"), "customer.id", 60),
    "f.cash_max_45m": Feature("max", _fs("MFS_CASHOUT"), "account_id", 45, False, None, "amount"),
    "f.cashouts_10m": Feature("count", _fs("MFS_CASHOUT"), "account_id", 10),
    "f.cp_senders_30m": Feature("distinct", _fs("TRANSFER"), "counterparty.account_id", 30, True, None, "account_id"),
    "f.cust_amt_60m": Feature("sum", _fs("TRANSFER", "LOGIN"), "customer.id", 60, False, None, "amount"),
    "f.dev_big_60m": Feature("count", _fs("TRANSFER", "MFS_CASHOUT"), "device_id", 60, False, _f_big),
    "f.dev_fail_30m": Feature("count", _fs("LOGIN"), "device_id", 30, False, _f_failed),
    "f.dev_people_60m": Feature("distinct", _fs("LOGIN", "TRANSFER"), "device_id", 60, False, None, "customer.id"),
    "f.devices_60m": Feature("distinct", _fs("LOGIN"), "customer.id", 60, False, None, "device_id"),
    "f.failed_25m": Feature("count", _fs("LOGIN"), "customer.id", 25, False, _f_failed),
    "f.last_memo": Feature("last", _fs("TRANSFER"), "account_id", None, False, None, "memo"),
    "f.last_out_memo": Feature("last", _fs("TRANSFER", "MFS_CASHOUT"), "account_id", None, False, None, "memo"),
    "f.last_reset_method": Feature("last", _fs("PASSWORD_RESET"), "customer.id", None, False, None, "method"),
    "f.mins_since_device_change": Feature("mins_since", _fs("DEVICE_CHANGE"), "customer.id"),
    "f.mins_since_fail": Feature("mins_since", _fs("LOGIN"), "customer.id", None, False, _f_failed),
    "f.mins_since_login": Feature("mins_since", _fs("LOGIN"), "customer.id", None, False, _f_success),
    "f.mins_since_out": Feature("mins_since", OUT4, "account_id"),
    "f.mins_since_reset": Feature("mins_since", _fs("PASSWORD_RESET"), "customer.id"),
    "f.mins_since_sim_swap": Feature("mins_since", _fs("SIM_SWAP"), "customer.id"),
    "f.new_device": Feature("last", _fs("DEVICE_CHANGE"), "customer.id", None, False, None, "new_device_id"),
    "f.out_cnt_60m": Feature("count", OUT4, "account_id", 60),
    "f.out_new_sum_90m": Feature("sum", _fs("TRANSFER"), "account_id", 90, False, _f_new_payee, "amount"),
    "f.out_sum_30m_inc": Feature("sum", OUT4, "account_id", 30, True, None, "amount"),
    "f.payers_60m": Feature("distinct", _fs("TRANSFER"), "counterparty.account_id", 60, False, None, "account_id"),
    "f.senders_15m": Feature("distinct", _fs("TRANSFER"), "counterparty.account_id", 15, True, None, "account_id"),
    "f.senders_to_cp_60m": Feature("distinct", _fs("TRANSFER"), "counterparty.account_id", 60, True, None, "account_id"),
    "f.small_card_10m": Feature("count", _fs("CARD_TXN"), "card_id", 10, False, _f_small),
    "f.tr_max_60m": Feature("max", _fs("TRANSFER"), "account_id", 60, False, None, "amount"),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = Feature("count", _fs("LOGIN"), "customer.id", _n, False, _f_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = Feature("count", OUT4, "account_id", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = Feature("sum", OUT4, "account_id", _n, False, None, "amount")

# Facts that are graded in `facts` (features + built-ins; never event.* fields).
GRADED_FACTS = set(FEATURES) | BUILTINS
KNOWN_FACTS = GRADED_FACTS | EVENT_FIELDS

# Names an LLM might produce for a keyword that has an exactly equivalent
# definition under another name.  Only true synonyms live here: a window the
# table does not define must stay undefined (it reads missing on purpose).
ALIASES = {
    "f.out_count_60m": "f.out_cnt_60m",
    "f.out_cnt_10m": "f.out_count_10m", "f.out_cnt_15m": "f.out_count_15m",
    "f.out_cnt_20m": "f.out_count_20m", "f.out_cnt_25m": "f.out_count_25m",
    "f.out_cnt_30m": "f.out_count_30m",
    "f.failed_logins_25m": "f.failed_25m", "f.failed_20m": "f.failed_logins_20m",
    "f.failed_30m": "f.failed_logins_30m", "f.failed_45m": "f.failed_logins_45m",
    "f.failed_60m": "f.failed_logins_60m",
    "f.card_count_5m": "f.card_cnt_5m", "f.card_count_15m": "f.card_txn_15m",
    "f.card_count_30m": "f.card_30m", "f.card_cnt_10m": "f.card_count_10m",
    "f.card_cnt_15m": "f.card_txn_15m", "f.card_cnt_30m": "f.card_30m",
    "f.card_txn_5m": "f.card_cnt_5m", "f.card_txn_10m": "f.card_count_10m",
    "f.card_txn_30m": "f.card_30m", "f.card_5m": "f.card_cnt_5m",
    "f.card_10m": "f.card_count_10m", "f.card_15m": "f.card_txn_15m",
    # one customer owns exactly one account: customer- and account-keyed cash-out counts coincide
    "f.cash_count_10m": "f.cashouts_10m", "f.cashouts_60m": "f.cash_count_60m",
    "event.counterparty.confirmed_fraud": "counterparty.confirmed_fraud",
    "event.counterparty.is_new": "counterparty.is_new",
    "event.account.balance": "account.balance",
    "event.txn.hour": "txn.hour",
}
