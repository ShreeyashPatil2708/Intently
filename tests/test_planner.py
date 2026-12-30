"""Planner and cost-engine behaviour: the budget gate itself.

The invariants here are the product's actual promises. If any of these break,
Intently is lying to its user about what the plan costs or what it protects.
"""

from __future__ import annotations

import pytest

from intently.agents.cost import UnpricedModule, estimate
from intently.agents.intent import classify_by_rules
from intently.agents.planner import LADDER_ORDER, build_rung, plan
from intently.agents.scanner import scan
from intently.contracts import (
    Archetype,
    Criticality,
    Intent,
    IntentResult,
    ReasonDriver,
    ResourceSpec,
    Rung,
)
from intently.prices import load


@pytest.fixture(scope="module")
def prices():
    return load("ap-south-1")


@pytest.fixture(scope="module")
def shop_intent():
    return classify_by_rules(scan("sample-apps/shop"))


@pytest.fixture(scope="module")
def blog_intent():
    return classify_by_rules(scan("sample-apps/blog"))


def _intent(**kwargs) -> IntentResult:
    base = dict(intent=Intent.SAAS, confidence=0.8, criticality=Criticality.STANDARD,
                archetype=Archetype.WEB_POSTGRES)
    return IntentResult(**{**base, **kwargs})


# ------------------------------------------------------- the budget gate


def test_a_plan_never_exceeds_its_cap(prices, shop_intent):
    """The one invariant the whole product rests on."""
    for cap in (5, 10, 24, 30, 40, 60, 80, 120, 200, 500):
        result = plan(shop_intent, float(cap), prices)
        if result.feasible:
            assert result.estimate.monthly_at_max_scale_usd <= cap, cap


def test_the_gate_judges_max_scale_not_baseline(prices, shop_intent):
    """A design that only fits while idle has not fitted.

    At a $60 cap the 'balanced' rung costs $51.85 idle but $74.13 at full
    autoscale. Approving on the idle figure would breach the cap the first
    time it scaled.
    """
    result = plan(shop_intent, 60.0, prices)
    balanced = [c for c in result.rejected if c.rung is Rung.BALANCED]
    assert balanced, "balanced should have been rejected at a $60 cap"
    rejected = balanced[0].estimate
    assert rejected.monthly_baseline_usd < 60 < rejected.monthly_at_max_scale_usd


def test_a_bigger_cap_never_buys_a_worse_design(prices, shop_intent):
    """Monotonicity: raising the budget must not move the design down a rung."""
    seen: list[tuple[float, int]] = []
    for cap in (25, 40, 80, 120, 200, 400):
        result = plan(shop_intent, float(cap), prices)
        if result.feasible:
            seen.append((cap, LADDER_ORDER.index(result.rung)))
    ranks = [rank for _, rank in seen]
    assert ranks == sorted(ranks, reverse=True), seen


def test_an_impossible_cap_is_refused_with_a_number(prices, shop_intent):
    """Refusing to deploy is a feature, but it has to be actionable."""
    result = plan(shop_intent, 10.0, prices)
    assert not result.feasible
    assert result.rung is None
    assert result.resources == []
    assert result.min_viable_cap_usd == pytest.approx(23.25, abs=0.01)
    assert "23" in result.reasons[0].text


def test_rejected_rungs_are_recorded_with_the_overage(prices, shop_intent):
    """Showing what the cap ruled out is the evidence it did anything."""
    result = plan(shop_intent, 40.0, prices)
    assert {c.rung for c in result.rejected} == {Rung.RELIABLE, Rung.BALANCED}
    for candidate in result.rejected:
        assert not candidate.fits
        assert "exceeds" in candidate.rejected_because


# --------------------------------------------------- intent drives design


def test_a_critical_app_with_budget_gets_multi_az(prices, shop_intent):
    result = plan(shop_intent, 200.0, prices)
    assert result.rung is Rung.RELIABLE
    db = next(r for r in result.resources if r.module == "rds-postgres")
    assert db.params["multi_az"] is True
    assert any(r.module == "network" and r.params["nat_gateway"] for r in result.resources)


def test_a_blog_does_not_get_multi_az_just_because_it_could(prices, blog_intent):
    """Spending the cap is not the same as needing to.

    A static blog with a $500 budget should still cost about a dollar.
    """
    result = plan(blog_intent, 500.0, prices)
    assert result.rung is Rung.LEAN
    assert result.modules == ["s3-cloudfront"]
    assert result.estimate.monthly_at_max_scale_usd < 5.0


def test_criticality_sets_the_ceiling_not_just_the_floor(prices):
    """A low-criticality container app skips the expensive rungs entirely."""
    low = plan(_intent(intent=Intent.BLOG, criticality=Criticality.LOW), 500.0, prices)
    assert low.rung is Rung.LEAN
    assert low.rejected == [], "nothing should be priced above the ceiling"

    high = plan(_intent(intent=Intent.FINTECH, criticality=Criticality.CRITICAL), 500.0, prices)
    assert high.rung is Rung.RELIABLE


# --------------------------------------------- non-negotiables vs budget


def test_a_tight_cap_cannot_strip_backups_from_a_payments_app(prices, shop_intent):
    """Availability is negotiable against budget. Data safety is not.

    The lean rung ships 1 day of retention by default; a regulated workload
    forces it back to 7, because backup storage is free and losing a payments
    database is not the same class of failure as being briefly offline.
    """
    result = plan(shop_intent, 40.0, prices)
    assert result.rung is Rung.LEAN  # availability was traded away
    db = next(r for r in result.resources if r.module == "rds-postgres")
    assert db.params["backup_retention_days"] == 7
    assert db.params["deletion_protection"] is True
    assert db.params["publicly_accessible"] is False
    assert db.params["storage_encrypted"] is True


def test_hardening_is_explained_not_silent(prices, shop_intent):
    result = plan(shop_intent, 40.0, prices)
    texts = " ".join(r.text for r in result.reasons)
    assert "Backup retention raised" in texts
    assert any(r.driver is ReasonDriver.BUDGET for r in result.reasons)
    assert any(r.driver is ReasonDriver.INTENT for r in result.reasons)


def test_a_low_criticality_app_is_not_force_hardened(prices):
    """Not every database needs a week of backups; that would be cargo cult."""
    result = plan(_intent(intent=Intent.BLOG, criticality=Criticality.LOW), 100.0, prices)
    db = next(r for r in result.resources if r.module == "rds-postgres")
    assert db.params["backup_retention_days"] == 1
    assert "deletion_protection" not in db.params


def test_health_data_adds_audit_logging(prices):
    result = plan(
        _intent(intent=Intent.HEALTHCARE, criticality=Criticality.CRITICAL,
                compliance=["hipaa"]),
        300.0, prices,
    )
    db = next(r for r in result.resources if r.module == "rds-postgres")
    assert db.params["audit_logging"] is True


# ------------------------------------------------------------ cost engine


def test_arm64_is_the_default_and_is_cheaper(prices):
    arm = estimate([ResourceSpec(module="ecs-fargate", name="a",
                                 params={"vcpu": 0.5, "memory_gb": 1.0})], prices, 100)
    x86 = estimate([ResourceSpec(module="ecs-fargate", name="a",
                                 params={"vcpu": 0.5, "memory_gb": 1.0,
                                         "cpu_architecture": "x86_64"})], prices, 100)
    assert arm.monthly_baseline_usd < x86.monthly_baseline_usd
    assert arm.monthly_baseline_usd == pytest.approx(10.60, abs=0.05)


def test_every_cost_line_cites_a_price_key_and_source(prices, shop_intent):
    result = plan(shop_intent, 200.0, prices)
    for line in result.estimate.lines:
        assert line.price_key, line.component
        assert line.source_url.startswith("https://pricing."), line.component
        assert line.monthly_usd >= 0


def test_an_unpriced_module_raises_rather_than_costing_nothing(prices):
    """A silent $0 would let an unpriced component slip past the budget gate."""
    with pytest.raises(UnpricedModule):
        estimate([ResourceSpec(module="elasticache", name="cache")], prices, 100)


def test_nat_gateway_alone_blows_a_forty_dollar_cap(prices):
    """The finding the ladder is built around."""
    nat = estimate([ResourceSpec(module="network", name="vpc",
                                 params={"nat_gateway": True})], prices, 40)
    assert nat.monthly_at_max_scale_usd > 40.0
    assert not nat.within_cap


def test_a_free_network_costs_nothing(prices):
    """VPCs, subnets and security groups are free; only NAT is not."""
    free = estimate([ResourceSpec(module="network", name="vpc",
                                  params={"nat_gateway": False})], prices, 40)
    assert free.lines == []
    assert free.monthly_baseline_usd == 0.0


def test_estimates_carry_their_assumptions(prices, shop_intent):
    result = plan(shop_intent, 200.0, prices)
    joined = " ".join(result.estimate.assumptions)
    assert "730 hours" in joined
    assert "Mumbai" in joined
    assert "LCU" in joined


@pytest.mark.parametrize("rung", LADDER_ORDER)
def test_every_rung_of_the_web_ladder_is_priceable(prices, rung):
    resources, _ = build_rung(Archetype.WEB_POSTGRES, rung)
    costing = estimate(resources, prices, 1000)
    assert costing.monthly_baseline_usd > 0
    assert costing.monthly_at_max_scale_usd >= costing.monthly_baseline_usd
