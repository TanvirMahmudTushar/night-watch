"""Evaluation of compiled conditions (Rule Language §1.3, §1.4)."""
from __future__ import annotations

import unicodedata

from .facts import same_value


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def leaf(fact_value, op: str, value) -> bool:
    if op == "is_missing":
        return fact_value is None
    if fact_value is None:
        return False
    if op == "eq":
        return same_value(fact_value, value)
    if op == "neq":
        # false when the type differs: only a same-typed, different value is true
        if _is_num(fact_value) and _is_num(value):
            return fact_value != value
        if isinstance(fact_value, bool) or isinstance(value, bool):
            return isinstance(fact_value, bool) and isinstance(value, bool) and fact_value != value
        return type(fact_value) is type(value) and fact_value != value
    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_num(fact_value) and _is_num(value)):
            return False
        if op == "gt":
            return fact_value > value
        if op == "gte":
            return fact_value >= value
        if op == "lt":
            return fact_value < value
        return fact_value <= value
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(same_value(fact_value, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact_value, str) or not isinstance(value, list):
            return False
        hay = _norm(fact_value)
        return any(isinstance(x, str) and _norm(x) in hay for x in value)
    return False


def evaluate(cond, get) -> bool:
    """`get(name)` returns the fact value (None when missing)."""
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(evaluate(c, get) for c in (cond["all"] or []))
    if "any" in cond:
        return any(evaluate(c, get) for c in (cond["any"] or []))
    if "not" in cond:
        return not evaluate(cond["not"], get)
    if "fact" in cond:
        return leaf(get(cond["fact"]), cond.get("op"), cond.get("value"))
    return False


def facts_read(cond, out: list) -> list:
    """Fact names read by a condition, in order of first appearance."""
    if isinstance(cond, dict):
        if "all" in cond or "any" in cond:
            for c in cond.get("all", cond.get("any")) or []:
                facts_read(c, out)
        elif "not" in cond:
            facts_read(cond["not"], out)
        elif "fact" in cond and cond["fact"] not in out:
            out.append(cond["fact"])
    return out
