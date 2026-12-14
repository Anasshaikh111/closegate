"""Spec parsing — derived fields match what's actually written in matching_spec.json.

Round-trip protection: if matching_spec.json drifts in shape, parsing fails;
if it drifts in values, this test catches the discrepancy.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from closegate_engine.config import (
    MatchingStrategy,
    _extract_always_human_accounts,
    _extract_fuzzy_tolerances,
    _extract_multi_sum_tolerance,
    load_matching_spec,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


def test_materiality_threshold_matches_seed():
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    # Materiality is Decimal end-to-end; compare against canonical Decimal value.
    assert spec.materiality_threshold_usd == Decimal(10000)


def test_always_human_accounts_extracted():
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    assert spec.always_human_accounts == ["1030"]


def test_fuzzy_tolerances_extracted():
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    assert spec.fuzzy_amount_tolerance_usd == Decimal(5)
    # 0.1% expressed as fraction: parsed via Decimal(0.1)/Decimal(100) = 0.001.
    assert spec.fuzzy_amount_tolerance_pct == Decimal("0.001")


def test_multi_sum_tolerance_extracted():
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    assert spec.multi_sum_tolerance_usd == Decimal(1)


def test_aged_exception_days_extracted():
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    assert spec.aged_exception_business_days == 5


def test_strategies_preserved_verbatim():
    raw = json.loads((SEED_DIR / "matching_spec.json").read_text())
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    for original, parsed in zip(raw["strategies"], spec.strategies, strict=True):
        assert parsed.name == original["name"]
        assert parsed.description == original["description"]
        assert parsed.auto_confirm == original["auto_confirm"]


def test_constraint_hard_rules_preserved_verbatim():
    raw = json.loads((SEED_DIR / "matching_spec.json").read_text())
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    assert spec.constraint_hard_rules == raw["constraint_hard_rules"]


def test_override_policy_preserved_verbatim():
    raw = json.loads((SEED_DIR / "matching_spec.json").read_text())
    spec = load_matching_spec(SEED_DIR / "matching_spec.json")
    assert spec.override_policy == raw["override_policy"]


def _strategy(name: str, description: str) -> MatchingStrategy:
    return MatchingStrategy(name=name, description=description, auto_confirm=False)


@pytest.mark.parametrize(
    ("amount", "expected"),
    [("5", "5"), ("5.00", "5.00"), ("1,000.00", "1000.00"), ("1000000", "1000000")],
)
def test_dollar_amount_formats(amount, expected):
    fuzzy = _strategy("fuzzy_match", f"Tolerance: ${amount} or 0.1%, whichever is greater.")
    multi = _strategy("multi_to_one", f"Tolerance on sum: ${amount}.")
    assert _extract_fuzzy_tolerances([fuzzy])[0] == Decimal(expected)
    assert _extract_multi_sum_tolerance([multi]) == Decimal(expected)


@pytest.mark.parametrize("amount", ["1,00", "1,0000", "10,00.00"])
def test_malformed_dollar_amount_raises(amount):
    fuzzy = _strategy("fuzzy_match", f"Tolerance: ${amount} or 0.1%.")
    multi = _strategy("multi_to_one", f"Tolerance on sum: ${amount}.")
    with pytest.raises(ValueError, match="drift"):
        _extract_fuzzy_tolerances([fuzzy])
    with pytest.raises(ValueError, match="drift"):
        _extract_multi_sum_tolerance([multi])


@pytest.mark.parametrize(
    "rules",
    [
        [
            "Matches on the A account (1030) always require human review.",
            "Matches on the B account (2040) always require human review.",
        ],
        ["Matches on accounts (1030) and (2040) always require human review."],
        ["Matches on accounts (1030), (2040) always require human review."],
    ],
)
def test_several_sensitive_accounts(rules):
    assert _extract_always_human_accounts(rules) == ["1030", "2040"]


def test_partly_readable_account_rule_raises():
    rule = "The A (1030) and the B account (2040) always require human review."
    with pytest.raises(ValueError, match="drift"):
        _extract_always_human_accounts([rule])


@pytest.mark.parametrize("missing", ["always require human review", "business days"])
def test_missing_rule_raises(tmp_path, missing):
    raw = json.loads((SEED_DIR / "matching_spec.json").read_text())
    raw["constraint_hard_rules"] = [r for r in raw["constraint_hard_rules"] if missing not in r]
    path = tmp_path / "matching_spec.json"
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="drift"):
        load_matching_spec(path)


@pytest.mark.parametrize("missing", ["fuzzy_match", "multi_to_one"])
def test_missing_strategy_raises(tmp_path, missing):
    raw = json.loads((SEED_DIR / "matching_spec.json").read_text())
    raw["strategies"] = [s for s in raw["strategies"] if s["name"] != missing]
    path = tmp_path / "matching_spec.json"
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="drift"):
        load_matching_spec(path)
