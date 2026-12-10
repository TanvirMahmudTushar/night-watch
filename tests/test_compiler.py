"""Normalisation / validation of model output (no network)."""
import pytest

from app.compiler import BadRule, _extract_json, norm_rule


def r(when, decision="HOLD", reason="NONE", freeze=False, stop=False):
    return {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def test_aliases_and_numbers():
    out = norm_rule(r({"all": [{"fact": "f.out_count_60m", "op": "gte", "value": 2.0},
                               {"fact": "f.cash_count_10m", "op": "is_missing", "value": 5}]}))
    assert out["when"] == {"all": [{"fact": "f.out_cnt_60m", "op": "gte", "value": 2},
                                   {"fact": "f.cashouts_10m", "op": "is_missing", "value": None}]}


def test_freeze_only_on_decline():
    assert norm_rule(r({"all": []}, "HOLD", freeze=True))["then"]["freeze"] is False
    assert norm_rule(r({"all": []}, "DECLINE", freeze=True))["then"]["freeze"] is True


@pytest.mark.parametrize("bad", [
    r({"fact": "event.amount", "op": "between", "value": 1}),
    r({"fact": "event.amount", "op": "in", "value": "x"}),
    r({"fact": "event.amount", "op": "gt", "value": True}),
    r({"all": "x"}),
    r({"fact": "x", "op": "eq", "value": 1}, decision="BLOCK"),
    r({"fact": "x", "op": "eq", "value": 1}, reason="FRAUD"),
    {"when": {"all": []}, "then": {"decision": "HOLD", "reason": "NONE"}},
])
def test_rejects_invalid(bad):
    with pytest.raises(BadRule):
        norm_rule(bad)


def test_extract_json_fenced():
    assert _extract_json('```json\n{"rules": []}\n```') == {"rules": []}
    assert _extract_json('sure: {"rules": [1]} done') == {"rules": [1]}
