"""Planner agent: choose the AWS design, given an intent and a budget ceiling.

This is the part of Intently that does not exist anywhere else.

The planner does not design one architecture and report its price. It builds a
**ladder** of candidate designs for the app's shape, ordered most-careful
first, and lets the budget decide how far down the ladder to walk. If even the
cheapest rung does not fit, it says so and names the minimum cap that would
work, rather than quietly shipping something inadequate.

Two policies shape which rungs are even considered:

* **Criticality sets a ceiling.** A blog does not get Multi-AZ just because
  the budget would allow it. Spending a cap is not the same as needing to.
* **Criticality sets non-negotiables, not a floor.** When a tight cap forces a
  payments app down to the cheapest rung, the things that get traded away are
  *availability* features -- Multi-AZ, a load balancer, spare tasks -- because
  those are what cost money. Data-safety properties (backup retention,
  deletion protection, encryption, a private database) are kept at every rung
  because they are effectively free, and losing data is not the same kind of
  failure as being briefly offline.
"""

from __future__ import annotations

from intently.agents.cost import estimate
from intently.contracts import (
    Archetype,
    ArchPlan,
    Candidate,
    CostEstimate,
    Criticality,
    Intent,
    IntentResult,
    Reason,
    ReasonDriver,
    ResourceSpec,
    Rung,
)
from intently.prices import PriceTable

# The richest rung each criticality level is allowed to reach. Budget can push
# a design below this; nothing pushes it above.
CEILING_BY_CRITICALITY: dict[Criticality, Rung] = {
    Criticality.LOW: Rung.LEAN,
    Criticality.STANDARD: Rung.BALANCED,
    Criticality.CRITICAL: Rung.RELIABLE,
}

LADDER_ORDER = [Rung.RELIABLE, Rung.BALANCED, Rung.LEAN]

DEFAULT_STORAGE_GB = 20


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


# ---------------------------------------------------------------------------
# Rung construction
# ---------------------------------------------------------------------------


def _web_rung(rung: Rung, with_db: bool) -> tuple[list[ResourceSpec], list[Reason]]:
    """Build one rung of the container-app ladder."""
    resources: list[ResourceSpec] = []
    reasons: list[Reason] = []

    if rung is Rung.RELIABLE:
        resources.append(ResourceSpec(module="network", name="vpc", params={
            "az_count": 2, "nat_gateway": True, "nat_gateway_count": 1,
            "private_subnets": True,
        }))
        resources.append(ResourceSpec(module="alb", name="lb", params={
            "https": True, "baseline_lcu": 1.0, "max_lcu": 3.0,
        }))
        resources.append(ResourceSpec(module="ecs-fargate", name="app", params={
            "vcpu": 0.5, "memory_gb": 1.0, "min_tasks": 2, "max_tasks": 4,
            "cpu_architecture": "arm64", "assign_public_ip": False,
            "subnet_tier": "private",
        }))
        reasons += [
            Reason(text="Two tasks across two availability zones, autoscaling to four: "
                        "losing a zone does not take the app down.",
                   driver=ReasonDriver.INTENT),
            Reason(text="Tasks run in private subnets behind a NAT gateway; nothing in "
                        "the compute tier is reachable from the internet directly.",
                   driver=ReasonDriver.INTENT),
        ]
        if with_db:
            resources.append(ResourceSpec(module="rds-postgres", name="db", params={
                "instance_class": "db.t4g.small", "multi_az": True,
                "storage_gb": DEFAULT_STORAGE_GB, "backup_retention_days": 7,
            }))
            reasons.append(
                Reason(text="PostgreSQL is Multi-AZ with a synchronous standby, so a "
                            "zone failure does not lose committed writes.",
                       driver=ReasonDriver.INTENT)
            )

    elif rung is Rung.BALANCED:
        resources.append(ResourceSpec(module="network", name="vpc", params={
            "az_count": 2, "nat_gateway": False, "private_subnets": True,
        }))
        resources.append(ResourceSpec(module="alb", name="lb", params={
            "https": True, "baseline_lcu": 1.0, "max_lcu": 3.0,
        }))
        resources.append(ResourceSpec(module="ecs-fargate", name="app", params={
            "vcpu": 0.5, "memory_gb": 1.0, "min_tasks": 1, "max_tasks": 2,
            "cpu_architecture": "arm64", "assign_public_ip": True,
            "subnet_tier": "public",
        }))
        reasons += [
            Reason(text="A load balancer gives a stable hostname and TLS termination, "
                        "and lets the app scale to a second task under load.",
                   driver=ReasonDriver.STACK),
            Reason(text="No NAT gateway: tasks get public IPs for outbound traffic "
                        "instead. Saves the NAT standing charge; the database stays "
                        "private.",
                   driver=ReasonDriver.BUDGET),
        ]
        if with_db:
            resources.append(ResourceSpec(module="rds-postgres", name="db", params={
                "instance_class": "db.t4g.micro", "multi_az": False,
                "storage_gb": DEFAULT_STORAGE_GB, "backup_retention_days": 7,
            }))
            reasons.append(
                Reason(text="Single-AZ PostgreSQL with 7 days of backups: a zone failure "
                            "means downtime and a restore, not data loss.",
                       driver=ReasonDriver.BUDGET)
            )

    else:  # LEAN
        resources.append(ResourceSpec(module="network", name="vpc", params={
            "az_count": 2, "nat_gateway": False, "private_subnets": True,
        }))
        resources.append(ResourceSpec(module="ecs-fargate", name="app", params={
            "vcpu": 0.25, "memory_gb": 0.5, "min_tasks": 1, "max_tasks": 1,
            "cpu_architecture": "arm64", "assign_public_ip": True,
            "subnet_tier": "public",
        }))
        reasons.append(
            Reason(text="A single task with a public IP and no load balancer. The "
                        "address changes when the task restarts and there is no TLS "
                        "termination in front of it.",
                   driver=ReasonDriver.BUDGET)
        )
        if with_db:
            resources.append(ResourceSpec(module="rds-postgres", name="db", params={
                "instance_class": "db.t4g.micro", "multi_az": False,
                "storage_gb": DEFAULT_STORAGE_GB, "backup_retention_days": 1,
            }))

    if not with_db:
        reasons.append(
            Reason(text="No data store was detected, so no database is provisioned.",
                   driver=ReasonDriver.STACK)
        )
    return resources, reasons


def _static_rung() -> tuple[list[ResourceSpec], list[Reason]]:
    """A built frontend has nothing to run, so there is nothing to degrade."""
    return (
        [ResourceSpec(module="s3-cloudfront", name="site", params={
            "storage_gb": 1.0, "egress_gb": 10.0, "requests": 100_000,
            "spa_fallback": True,
        })],
        [
            Reason(text="The repository builds to static files, so it is served from S3 "
                        "behind CloudFront. There is no server to pay for, patch, or "
                        "scale.",
                   driver=ReasonDriver.STACK),
            Reason(text="CloudFront provides TLS and global caching at effectively no "
                        "fixed cost; billing is per GB served.",
                   driver=ReasonDriver.DEFAULT),
        ],
    )


def build_rung(archetype: Archetype, rung: Rung) -> tuple[list[ResourceSpec], list[Reason]]:
    if archetype is Archetype.STATIC_SITE:
        return _static_rung()
    if archetype is Archetype.WORKER_QUEUE:
        resources, reasons = _web_rung(rung, with_db=False)
        return [r for r in resources if r.module != "alb"], reasons
    return _web_rung(rung, with_db=archetype is Archetype.WEB_POSTGRES)


# ---------------------------------------------------------------------------
# Non-negotiables
# ---------------------------------------------------------------------------


def harden(resources: list[ResourceSpec], intent: IntentResult) -> list[Reason]:
    """Apply the data-safety properties a budget is never allowed to trade away.

    These are chosen precisely because they are nearly free. Extending backup
    retention to 7 days costs nothing while the backup is smaller than the
    database, and encryption and deletion protection cost nothing at all. So
    there is no budget argument for omitting them, however tight the cap.
    """
    reasons: list[Reason] = []
    regulated = bool(intent.compliance)
    critical = intent.criticality is Criticality.CRITICAL

    for spec in resources:
        if spec.module != "rds-postgres":
            continue

        spec.params.setdefault("storage_encrypted", True)
        spec.params["publicly_accessible"] = False

        if critical or regulated:
            previous = int(spec.params.get("backup_retention_days", 1))
            if previous < 7:
                spec.params["backup_retention_days"] = 7
                reasons.append(
                    Reason(
                        text=(
                            f"Backup retention raised from {previous} to 7 days despite "
                            f"the budget: {intent.intent} data is not something a tight "
                            f"cap should be allowed to risk, and backup storage up to "
                            f"the size of the database is free."
                        ),
                        driver=ReasonDriver.INTENT,
                    )
                )
            if not spec.params.get("deletion_protection"):
                spec.params["deletion_protection"] = True
                reasons.append(
                    Reason(text="Deletion protection enabled on the database; it costs "
                                "nothing and prevents an accidental `terraform destroy` "
                                "from taking the data with it.",
                           driver=ReasonDriver.INTENT)
                )

        if "hipaa" in intent.compliance:
            spec.params["audit_logging"] = True
            reasons.append(
                Reason(text="Database audit logging exported to CloudWatch Logs, as "
                            "health data access needs to be reviewable after the fact.",
                       driver=ReasonDriver.INTENT)
            )

    return reasons


# ---------------------------------------------------------------------------
# The budget-fit loop
# ---------------------------------------------------------------------------


def _ladder_for(intent: IntentResult) -> list[Rung]:
    """Rungs to consider, richest-allowed first.

    The ceiling matters as much as the floor: giving a static blog a Multi-AZ
    database because the budget happened to allow it would be a worse answer,
    not a more generous one.
    """
    if intent.archetype is Archetype.STATIC_SITE:
        return [Rung.LEAN]
    ceiling = CEILING_BY_CRITICALITY[intent.criticality]
    return LADDER_ORDER[LADDER_ORDER.index(ceiling):]


def _intent_reasons(intent: IntentResult, rung: Rung) -> list[Reason]:
    evidence = [s.evidence for s in intent.signals if s.evidence][:3]
    reasons = [
        Reason(
            text=(
                f"Classified as {intent.intent} with {intent.confidence:.0%} confidence, "
                f"so criticality is {intent.criticality.name.lower()} "
                f"({int(intent.criticality)} of 3). That sets the most careful design "
                f"worth considering at '{CEILING_BY_CRITICALITY[intent.criticality]}'."
            ),
            driver=ReasonDriver.INTENT,
            evidence=[e for e in evidence if e is not None],
        )
    ]
    if intent.compliance:
        reasons.append(
            Reason(text=f"Treated as a regulated workload ({', '.join(intent.compliance)}), "
                        f"so data-safety settings are fixed regardless of budget.",
                   driver=ReasonDriver.INTENT)
        )
    if intent.disagreement:
        reasons.append(
            Reason(text=f"The keyword pass and the model disagreed "
                        f"({intent.rules_intent} vs {intent.llm_intent}). The design "
                        f"follows the cited keyword evidence; review the classification "
                        f"before approving.",
                   driver=ReasonDriver.INTENT)
        )
    return reasons


def _budget_reason(rung: Rung, rejected: list[Candidate], estimate_: CostEstimate) -> Reason | None:
    """Explain what the cap actually changed, if anything."""
    if not rejected:
        return None
    richer = rejected[0]
    gap = (richer.estimate.monthly_at_max_scale_usd if richer.estimate else 0.0)
    return Reason(
        text=(
            f"The '{richer.rung}' design would cost ${gap:,.2f}/mo at full scale, over "
            f"the ${estimate_.cap_usd:,.0f} cap, so '{rung}' was chosen at "
            f"${estimate_.monthly_at_max_scale_usd:,.2f}/mo."
        ),
        driver=ReasonDriver.BUDGET,
        saved_usd=round(gap - estimate_.monthly_at_max_scale_usd, 2),
    )


def plan(intent: IntentResult, cap_usd: float, prices: PriceTable) -> ArchPlan:
    """Walk the ladder and return the richest design that fits the cap."""
    rejected: list[Candidate] = []

    for rung in _ladder_for(intent):
        resources, reasons = build_rung(intent.archetype, rung)
        reasons = _intent_reasons(intent, rung) + reasons + harden(resources, intent)
        costing = estimate(resources, prices, cap_usd)

        candidate = Candidate(
            rung=rung, resources=resources, reasons=reasons,
            estimate=costing, fits=costing.within_cap,
        )

        if not costing.within_cap:
            candidate.rejected_because = (
                f"${costing.monthly_at_max_scale_usd:,.2f}/mo at full scale exceeds the "
                f"${cap_usd:,.0f} cap by ${-costing.headroom_usd:,.2f}"
            )
            rejected.append(candidate)
            continue

        if budget_reason := _budget_reason(rung, rejected, costing):
            reasons.append(budget_reason)

        return ArchPlan(
            region=prices.region, cap_usd=cap_usd, intent=intent,
            feasible=True, rung=rung, resources=resources, reasons=reasons,
            estimate=costing, rejected=rejected,
        )

    # Nothing fit. Say so, and name the number that would.
    cheapest = min(
        rejected,
        key=lambda c: c.estimate.monthly_at_max_scale_usd if c.estimate else float("inf"),
    )
    minimum = cheapest.estimate.monthly_at_max_scale_usd if cheapest.estimate else 0.0
    return ArchPlan(
        region=prices.region, cap_usd=cap_usd, intent=intent,
        feasible=False, rejected=rejected,
        min_viable_cap_usd=minimum,
        reasons=[
            Reason(
                text=(
                    f"No design for {_article(intent.intent)} {intent.intent} app fits "
                    f"${cap_usd:,.0f}/mo. The "
                    f"cheapest acceptable option is '{cheapest.rung}' at "
                    f"${minimum:,.2f}/mo. Raise the cap to about ${minimum:,.0f} or "
                    f"reduce what the app needs."
                ),
                driver=ReasonDriver.BUDGET,
            )
        ],
    )
