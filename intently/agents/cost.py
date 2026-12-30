"""Cost agent: price a set of Terraform module instances.

One function per module, each turning filled-in parameters into priced lines
that cite the exact key in the committed price table. Two totals come out: the
cost sitting idle, and the cost with every autoscaling dimension pinned to its
ceiling.

The budget gate judges the ceiling, not the idle figure. Approving on the idle
figure would let a design pass that quietly breaches the cap the first time it
scales up -- which is the precise failure this product exists to prevent.
"""

from __future__ import annotations

from collections.abc import Callable

from intently.contracts import CostEstimate, CostLine, ResourceSpec
from intently.prices import PriceTable

# A load balancer with no traffic still bills for some capacity; assuming zero
# LCUs would understate every design that has one.
ASSUMED_BASELINE_LCU = 1.0
ASSUMED_MAX_LCU = 3.0

# Default monthly data volumes, used only for the usage-metered components
# (CloudFront egress, NAT data processing). They are assumptions, not
# measurements, and are reported as such.
ASSUMED_CDN_EGRESS_GB = 10.0
ASSUMED_CDN_REQUESTS = 100_000.0
ASSUMED_NAT_GB = 10.0


def _line(prices: PriceTable, resource: str, component: str, key: str,
          quantity: float, monthly: float, monthly_max: float | None = None) -> CostLine:
    return CostLine(
        resource=resource,
        component=component,
        quantity=round(quantity, 4),
        unit=prices.unit(key),
        unit_price_usd=prices.unit_price(key),
        monthly_usd=round(monthly, 2),
        monthly_max_usd=round(monthly if monthly_max is None else monthly_max, 2),
        price_key=key,
        source_url=prices.source_url(key),
    )


# ---------------------------------------------------------------------------
# One pricer per module
# ---------------------------------------------------------------------------


def _price_network(spec: ResourceSpec, prices: PriceTable) -> list[CostLine]:
    """VPC, subnets, route tables, internet gateway and security groups.

    All free. The NAT gateway is the only part of a VPC that costs money, and
    it is priced here because whether one exists is the single biggest fixed
    cost decision in the whole plan.
    """
    if not spec.params.get("nat_gateway"):
        return []
    count = float(spec.params.get("nat_gateway_count", 1))
    hours = prices.hours_per_month
    lines = [
        _line(prices, spec.module, f"NAT gateway x{int(count)} (hours)",
              "nat_gateway_hour", count * hours,
              prices.unit_price("nat_gateway_hour") * hours * count)
    ]
    gb = float(spec.params.get("nat_processed_gb", ASSUMED_NAT_GB))
    lines.append(
        _line(prices, spec.module, "NAT data processed", "nat_gateway_gb", gb,
              prices.unit_price("nat_gateway_gb") * gb)
    )
    return lines


def _price_alb(spec: ResourceSpec, prices: PriceTable) -> list[CostLine]:
    hours = prices.hours_per_month
    baseline_lcu = float(spec.params.get("baseline_lcu", ASSUMED_BASELINE_LCU))
    max_lcu = float(spec.params.get("max_lcu", ASSUMED_MAX_LCU))
    return [
        _line(prices, spec.module, "load balancer hours", "alb_hour", hours,
              prices.unit_price("alb_hour") * hours),
        _line(prices, spec.module, "capacity units (LCU)", "alb_lcu_hour",
              baseline_lcu * hours,
              prices.unit_price("alb_lcu_hour") * hours * baseline_lcu,
              prices.unit_price("alb_lcu_hour") * hours * max_lcu),
    ]


def _price_fargate(spec: ResourceSpec, prices: PriceTable) -> list[CostLine]:
    """ECS Fargate tasks, billed per vCPU-hour and GB-hour.

    arm64 is the default because it is ~44% cheaper for identical capacity;
    x86 is priced only when an image has no arm64 build.
    """
    requested = str(spec.params.get("cpu_architecture", "arm64")).lower()
    arch = "arm" if requested in ("arm64", "arm", "aarch64") else "x86"
    vcpu = float(spec.params["vcpu"])
    memory_gb = float(spec.params["memory_gb"])
    min_tasks = float(spec.params.get("min_tasks", 1))
    max_tasks = float(spec.params.get("max_tasks", min_tasks))
    hours = prices.hours_per_month

    vcpu_key, mem_key = f"fargate_{arch}_vcpu_hour", f"fargate_{arch}_gb_hour"
    per_task_vcpu = prices.unit_price(vcpu_key) * vcpu * hours
    per_task_mem = prices.unit_price(mem_key) * memory_gb * hours

    return [
        _line(prices, spec.module, f"{arch} vCPU-hours ({vcpu} vCPU x {int(min_tasks)}-{int(max_tasks)} tasks)",
              vcpu_key, vcpu * min_tasks * hours,
              per_task_vcpu * min_tasks, per_task_vcpu * max_tasks),
        _line(prices, spec.module, f"{arch} GB-hours ({memory_gb} GB x {int(min_tasks)}-{int(max_tasks)} tasks)",
              mem_key, memory_gb * min_tasks * hours,
              per_task_mem * min_tasks, per_task_mem * max_tasks),
    ]


def _price_rds_postgres(spec: ResourceSpec, prices: PriceTable) -> list[CostLine]:
    instance_class = str(spec.params["instance_class"])  # "db.t4g.micro"
    multi_az = bool(spec.params.get("multi_az", False))
    storage_gb = float(spec.params.get("storage_gb", 20))
    hours = prices.hours_per_month

    size = instance_class.replace("db.", "").replace(".", "_")
    deployment = "multiaz" if multi_az else "singleaz"
    instance_key = f"rds_pg_{size}_{deployment}_hour"
    storage_key = f"rds_pg_storage_gp3_{deployment}_gb_month"

    lines = [
        _line(prices, spec.module,
              f"{instance_class} {'Multi-AZ' if multi_az else 'Single-AZ'} instance-hours",
              instance_key, hours, prices.unit_price(instance_key) * hours),
        _line(prices, spec.module, f"gp3 storage ({int(storage_gb)} GB)",
              storage_key, storage_gb, prices.unit_price(storage_key) * storage_gb),
    ]
    # Backup storage up to the size of the database is free, and every rung
    # stays inside that allowance, so retention costs nothing to extend.
    return lines


def _price_s3_cloudfront(spec: ResourceSpec, prices: PriceTable) -> list[CostLine]:
    storage_gb = float(spec.params.get("storage_gb", 1))
    egress_gb = float(spec.params.get("egress_gb", ASSUMED_CDN_EGRESS_GB))
    requests = float(spec.params.get("requests", ASSUMED_CDN_REQUESTS))
    return [
        _line(prices, spec.module, f"S3 Standard storage ({storage_gb} GB)",
              "s3_standard_gb_month", storage_gb,
              prices.unit_price("s3_standard_gb_month") * storage_gb),
        _line(prices, spec.module, f"CloudFront egress ({egress_gb} GB)",
              "cloudfront_gb_out", egress_gb,
              prices.unit_price("cloudfront_gb_out") * egress_gb),
        _line(prices, spec.module, f"CloudFront HTTPS requests ({int(requests):,})",
              "cloudfront_https_request", requests,
              prices.unit_price("cloudfront_https_request") * requests),
    ]


PRICERS: dict[str, Callable[[ResourceSpec, PriceTable], list[CostLine]]] = {
    "network": _price_network,
    "alb": _price_alb,
    "ecs-fargate": _price_fargate,
    "rds-postgres": _price_rds_postgres,
    "s3-cloudfront": _price_s3_cloudfront,
}


class UnpricedModule(KeyError):
    """A module the plan uses has no pricer.

    Raised rather than skipped: an unpriced component would make a plan look
    cheaper than it is and could let it through the budget gate.
    """


# ---------------------------------------------------------------------------


def estimate(resources: list[ResourceSpec], prices: PriceTable,
             cap_usd: float) -> CostEstimate:
    """Price a plan. Raises on any module it does not know how to price."""
    lines: list[CostLine] = []
    for spec in resources:
        pricer = PRICERS.get(spec.module)
        if pricer is None:
            raise UnpricedModule(
                f"no pricer for module {spec.module!r}; "
                f"known modules: {', '.join(sorted(PRICERS))}"
            )
        lines.extend(pricer(spec, prices))

    assumptions = [
        f"{prices.hours_per_month} hours per month",
        f"prices for {prices.region_name} fetched {prices.fetched_at[:10]}",
        "excludes data transfer out of AWS, taxes, and support plans",
    ]
    if any(line.resource == "alb" for line in lines):
        assumptions.append(
            f"load balancer assumed at {ASSUMED_BASELINE_LCU:g} LCU idle, "
            f"{ASSUMED_MAX_LCU:g} LCU at peak"
        )
    if any(line.price_key == "cloudfront_gb_out" for line in lines):
        assumptions.append(f"CDN assumed at {ASSUMED_CDN_EGRESS_GB:g} GB egress per month")
    if any(line.price_key == "nat_gateway_gb" for line in lines):
        assumptions.append(f"NAT assumed at {ASSUMED_NAT_GB:g} GB processed per month")

    return CostEstimate(
        region=prices.region,
        cap_usd=cap_usd,
        lines=lines,
        monthly_baseline_usd=round(sum(line.monthly_usd for line in lines), 2),
        monthly_at_max_scale_usd=round(sum(line.monthly_max_usd for line in lines), 2),
        price_table_fetched_at=prices.fetched_at,
        assumptions=assumptions,
    )
