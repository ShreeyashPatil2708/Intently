"""Guards on the committed price table.

These exist because a wrong price is worse than a missing one: it produces a
confident estimate that is quietly incorrect, and the budget gate approves a
design that breaches the cap in real life.
"""

from __future__ import annotations

import pytest

from intently.prices import PriceNotFound, load

HOURS = 730


@pytest.fixture(scope="module")
def table():
    return load("ap-south-1")


def test_table_loads_with_expected_metadata(table):
    assert table.region == "ap-south-1"
    assert table.region_name == "Asia Pacific (Mumbai)"
    assert table.hours_per_month == HOURS
    assert table.fetched_at, "fetched_at must be set so staleness is visible"


def test_every_price_is_traceable(table):
    """Every number must cite the AWS price list row it came from."""
    for key in table.keys():
        assert table.source_url(key).startswith("https://pricing."), key
        assert table.unit(key), f"{key} has no unit"


def test_no_price_is_zero_or_negative(table):
    for key in table.keys():
        assert table.unit_price(key) > 0, f"{key} priced at {table.unit_price(key)}"


def test_missing_key_raises_rather_than_defaulting_to_zero(table):
    """A silent $0.00 would let an unpriced component pass the budget gate."""
    with pytest.raises(PriceNotFound):
        table.unit_price("nat_gatway_hour")  # deliberate typo


def test_nat_gateway_alone_exceeds_a_40_dollar_cap(table):
    """The finding the whole planner is built around."""
    monthly = table.monthly("nat_gateway_hour")
    assert monthly == pytest.approx(40.88, abs=0.01)
    assert monthly > 40.0


def test_alb_is_roughly_half_of_a_40_dollar_cap(table):
    assert table.monthly("alb_hour") == pytest.approx(17.45, abs=0.01)


def test_arm_fargate_is_materially_cheaper_than_x86(table):
    """Graviton is the default, so this ratio is load-bearing."""
    arm = table.monthly("fargate_arm_vcpu_hour", 0.5) + table.monthly("fargate_arm_gb_hour", 1.0)
    x86 = table.monthly("fargate_x86_vcpu_hour", 0.5) + table.monthly("fargate_x86_gb_hour", 1.0)
    assert arm < x86
    assert arm / x86 < 0.60, f"expected arm64 ~44% cheaper, got {arm / x86:.0%} of x86"


def test_multi_az_postgres_costs_double_single_az(table):
    """Multi-AZ is the main lever intent pulls, so its price must be right."""
    for size in ("micro", "small"):
        single = table.unit_price(f"rds_pg_t4g_{size}_singleaz_hour")
        multi = table.unit_price(f"rds_pg_t4g_{size}_multiaz_hour")
        assert multi == pytest.approx(single * 2, rel=0.01)


def test_keys_the_planner_depends_on_all_exist(table):
    """Fail loudly here rather than deep inside the cost agent."""
    required = {
        "alb_hour",
        "alb_lcu_hour",
        "cloudfront_gb_out",
        "fargate_arm_gb_hour",
        "fargate_arm_vcpu_hour",
        "fargate_x86_gb_hour",
        "fargate_x86_vcpu_hour",
        "nat_gateway_hour",
        "rds_pg_storage_gp3_multiaz_gb_month",
        "rds_pg_storage_gp3_singleaz_gb_month",
        "rds_pg_t4g_micro_multiaz_hour",
        "rds_pg_t4g_micro_singleaz_hour",
        "rds_pg_t4g_small_multiaz_hour",
        "rds_pg_t4g_small_singleaz_hour",
        "s3_standard_gb_month",
    }
    assert required <= set(table.keys()), required - set(table.keys())
