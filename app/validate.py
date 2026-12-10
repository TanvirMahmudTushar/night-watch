"""Request validation (Problem Statement §7, §8.4)."""
from __future__ import annotations

import re
from datetime import date, datetime

from .keywords import EVENT_TYPES

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ValidationError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def bad(code: str, status: int = 400):
    raise ValidationError(status, code)


def parse_ts(s) -> int | None:
    if not isinstance(s, str) or not TS_RE.match(s):
        return None
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _str(v) -> bool:
    return isinstance(v, str)


def _date_or_null(v) -> bool:
    if v is None:
        return True
    if not isinstance(v, str) or not DATE_RE.match(v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

# ---- checkers: return True when the (present, non-null) value is valid ---- #
def c_str(v): return _str(v)
def c_int(v): return _is_int(v)
def c_nonneg(v): return _is_int(v) and v >= 0
def c_pos(v): return _is_int(v) and v > 0
def c_bool(v): return isinstance(v, bool)
def c_ts(v): return parse_ts(v) is not None
def c_obj(v): return isinstance(v, dict)
def c_enum(s): return lambda v: _str(v) and v in s


CUSTOMER = {
    "id": c_str, "segment": c_enum(SEGMENTS), "age_band": c_enum(AGE_BANDS),
    "account_age_days": c_nonneg, "last_active_days": c_nonneg,
    "avg_monthly_out": c_nonneg, "home_geo": c_str,
}
COUNTERPARTY = {"account_id": c_str, "bank": c_str, "name": c_str}
MERCHANT = {"id": c_str, "category": c_str, "country": c_str}
BENEFICIARY = {"account_id": c_str, "bank": c_str, "name": c_str}
ACCOUNT = {"account_id": c_str, "customer_id": c_str, "balance": c_int}
CONFIG = {
    "night_start": c_ts, "night_end": c_ts, "hold_capacity_per_hour": c_nonneg,
    "gap_timeout_ms": c_nonneg, "accounts": None, "rules": c_obj,
}


def _block(obj, spec: dict):
    if not isinstance(obj, dict):
        bad("INVALID_FIELD")
    for k in spec:
        if obj.get(k) is None:
            bad("MISSING_FIELD")
    for k, chk in spec.items():
        if chk is not None and not chk(obj[k]):
            bad("INVALID_FIELD")


def v_customer(v): _block(v, CUSTOMER)


def v_counterparty(v):
    _block(v, COUNTERPARTY)
    if "first_seen" not in v:
        bad("MISSING_FIELD")
    if not _date_or_null(v["first_seen"]):
        bad("INVALID_FIELD")


def v_merchant(v): _block(v, MERCHANT)
def v_beneficiary(v): _block(v, BENEFICIARY)


def v_config(v):
    _block(v, CONFIG)
    accts = v["accounts"]
    if not isinstance(accts, list):
        bad("INVALID_FIELD")
    for a in accts:
        _block(a, ACCOUNT)


def v_rules(v):
    if not isinstance(v, dict):
        bad("INVALID_FIELD")


def _simple(chk):
    def run(v):
        if not chk(v):
            bad("INVALID_FIELD")
    return run


S, I, P, B = _simple(c_str), _simple(c_int), _simple(c_pos), _simple(c_bool)

TYPE_FIELDS = {
    "ANALYST_VERDICT": {"ref_seq": P, "verdict": _simple(c_enum(VERDICTS))},
    "BENEFICIARY_ADD": {"customer": v_customer, "beneficiary": v_beneficiary},
    "BILL_PAY": {"customer": v_customer, "account_id": S, "amount": P, "biller_category": S},
    "CARD_TXN": {"customer": v_customer, "account_id": S, "amount": P, "card_id": S,
                 "merchant": v_merchant, "entry_mode": _simple(c_enum(ENTRY_MODES))},
    "DEVICE_CHANGE": {"customer": v_customer, "old_device_id": S, "new_device_id": S},
    "LOGIN": {"customer": v_customer, "device_id": S, "geo": S, "success": B},
    "MFS_CASHOUT": {"customer": v_customer, "account_id": S, "amount": P, "agent_id": S, "geo": S},
    "PASSWORD_RESET": {"customer": v_customer, "device_id": S, "method": S},
    "REMITTANCE_IN": {"customer": v_customer, "account_id": S, "amount": P, "source_country": S},
    "RULES_UPDATE": {"rules": v_rules},
    "SALARY_CREDIT": {"customer": v_customer, "account_id": S, "amount": P, "source": S},
    "SESSION_END": {},
    "SESSION_START": {"config": v_config},
    "SIM_SWAP": {"customer": v_customer},
    "TRANSFER": {"customer": v_customer, "account_id": S, "amount": P,
                 "rail": _simple(c_enum(RAILS)), "device_id": S, "geo": S,
                 "counterparty": v_counterparty},
}
OPTIONAL_STR = {"MFS_CASHOUT": ("memo",), "TRANSFER": ("memo",)}

ENVELOPE = ("session_id", "seq", "type", "ts", "received_at")


def validate_event(ev) -> int:
    """Validate shape and types; returns ts as epoch seconds.

    Raises ValidationError.  Session/account checks happen in the engine.
    """
    if not isinstance(ev, dict):
        bad("MALFORMED_JSON")
    for k in ENVELOPE:
        if ev.get(k) is None:
            bad("MISSING_FIELD")
    typ = ev["type"]
    if not isinstance(typ, str) or typ not in EVENT_TYPES:
        bad("UNKNOWN_TYPE")
    if not _str(ev["session_id"]):
        bad("INVALID_FIELD")
    if not c_pos(ev["seq"]):
        bad("INVALID_FIELD")
    ts = parse_ts(ev["ts"])
    rcv = parse_ts(ev["received_at"])
    if ts is None or rcv is None or rcv < ts:
        bad("INVALID_FIELD")
    spec = TYPE_FIELDS[typ]
    for k in spec:
        if ev.get(k) is None:
            bad("MISSING_FIELD")
    for k, run in spec.items():
        run(ev[k])
    for k in OPTIONAL_STR.get(typ, ()):
        if ev.get(k) is not None and not _str(ev[k]):
            bad("INVALID_FIELD")
    return ts
