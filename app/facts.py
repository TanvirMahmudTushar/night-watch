"""Built-in facts and history features (Rule Language §1.5, §1.6, §2)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from .keywords import BUILTINS, EVENT_FIELDS, FEATURES, MONEY_OUT, Feature

DHAKA = timezone(timedelta(hours=6))
_MISSING = object()


def get_path(obj, path: str):
    """Dotted lookup; returns None when any part is absent or null."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def same_value(a, b) -> bool:
    """JSON equality where values of different types differ (true != 1)."""
    if a is None or b is None:
        return False
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def _dkey(v):
    """Hashable key for distinct counting, type-aware."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        return ("n", v)
    if isinstance(v, str):
        return ("s", v)
    return ("o", repr(v))


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def dhaka_dt(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, DHAKA)


class FactContext:
    """Computes facts for one event that reached the rule engine."""

    def __init__(self, session, event: dict, ts: int, available: int | None):
        self.s = session
        self.e = event
        self.t = ts
        self.available = available
        self._cache: dict = {}

    def get(self, name: str):
        v = self._cache.get(name, _MISSING)
        if v is _MISSING:
            try:
                v = self._compute(name)
            except Exception:  # never raise out of a fact: missing instead
                v = None
            self._cache[name] = v
        return v

    # ------------------------------------------------------------------ #
    def _compute(self, name: str):
        if name.startswith("event."):
            # only fields the keyword table defines; anything else counts as missing (§1.4)
            return get_path(self.e, name[6:]) if name in EVENT_FIELDS else None
        if name in BUILTINS:
            return self._builtin(name)
        spec = FEATURES.get(name)
        if spec is not None:
            return self._feature(spec)
        return None  # anything the table does not define reads missing

    def _builtin(self, name: str):
        e, typ = self.e, self.e.get("type")
        out = typ in MONEY_OUT
        if name == "account.balance":
            return self.available if out else None
        if name == "txn.hour":
            return dhaka_dt(self.t).hour if out else None
        if name == "txn.geo_is_home":
            geo = e.get("geo")
            if not out or geo is None:
                return None
            return geo == get_path(e, "customer.home_geo")
        if name == "txn.amount_pct_of_monthly_avg":
            amt = e.get("amount")
            avg = get_path(e, "customer.avg_monthly_out") or 0
            if not out or not _is_num(amt) or not _is_num(avg):
                return None
            return int(amt * 100 // max(1, avg))
        if typ != "TRANSFER":
            return None
        cp = e.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            return (dhaka_dt(self.t).date() - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            acc = cp.get("account_id")
            return acc is not None and acc in self.s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            acc = cp.get("account_id")
            cust = get_path(e, "customer.id")
            if acc is None or cust is None:
                return None
            for ev, ts in reversed(self.s.history):
                if (ev.get("type") == "BENEFICIARY_ADD"
                        and same_value(get_path(ev, "customer.id"), cust)
                        and same_value(get_path(ev, "beneficiary.account_id"), acc)):
                    return (self.t - ts) // 60
            return None
        return None

    def _feature(self, f: Feature):
        key_val = get_path(self.e, f.key)
        if key_val is None:
            return None  # current event has no value at the key: missing
        lo = self.t - f.window * 60 if f.window is not None else None

        def qualifies(ev, ts) -> bool:
            if ev.get("type") not in f.types:
                return False
            if lo is not None and not (lo <= ts <= self.t):
                return False
            if not same_value(get_path(ev, f.key), key_val):
                return False
            return f.filt is None or f.filt(ev)

        if f.kind in ("last", "mins_since"):
            for ev, ts in reversed(self.s.history):
                if qualifies(ev, ts):
                    if f.kind == "mins_since":
                        return (self.t - ts) // 60
                    return get_path(ev, f.value)
            return None

        items = [ev for ev, ts in self.s.history if qualifies(ev, ts)]
        if f.include_current and qualifies(self.e, self.t):
            items.append(self.e)

        if f.kind == "count":
            return len(items)
        if f.kind == "distinct":
            return len({_dkey(v) for v in (get_path(ev, f.value) for ev in items) if v is not None})
        vals = [v for v in (get_path(ev, f.value) for ev in items) if _is_num(v)]
        if f.kind == "sum":
            return int(sum(vals))
        if f.kind == "max":
            return max(vals) if vals else None
        return None
