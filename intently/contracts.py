"""The data contracts every Intently agent speaks.

These models are the seams between the five agents. They are defined before
any agent is written and are deliberately frozen early: during the 35-hour
build, work only parallelises across people if the shapes between stages are
already settled.

    ScanResult   -> what is in the repo        (scanner)
    IntentResult -> what the app is for        (intent)
    ArchPlan     -> what we will build         (planner)
    CostEstimate -> what it will cost          (cost)

Nothing here imports anything outside the standard library and pydantic, so
contracts can be read and validated without a database, a network, or AWS.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import IntEnum, StrEnum
from typing import Literal

from pydantic import BaseModel, Field, computed_field


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------


class Intent(StrEnum):
    """What the application is *for*, not what it is built with.

    This is the heart of the product: the same Django app is a different
    deployment problem depending on whether it takes payments or serves blog
    posts, and that distinction is never visible in the dependency list alone.
    """

    ECOMMERCE = "ecommerce"
    FINTECH = "fintech"
    HEALTHCARE = "healthcare"
    SAAS = "saas"
    API = "api"
    INTERNAL_TOOL = "internal_tool"
    BLOG = "blog"
    STATIC = "static"
    UNKNOWN = "unknown"


class Criticality(IntEnum):
    """How much failure costs, which is what actually drives the design.

    Intent maps onto this, and this maps onto the rung ladder. Keeping it as a
    separate axis means a cautious user can raise it by hand without having to
    lie about what their app does.
    """

    LOW = 1  # downtime is an inconvenience: a blog, a demo, an internal tool
    STANDARD = 2  # downtime costs customers: most SaaS and APIs
    CRITICAL = 3  # downtime or data loss costs money or trust: money, health


class Archetype(StrEnum):
    """The deployable shape of the app, which selects a template family."""

    STATIC_SITE = "static_site"  # S3 + CloudFront, no compute
    WEB_STATELESS = "web_stateless"  # container, no database
    WEB_POSTGRES = "web_postgres"  # container + managed Postgres
    WORKER_QUEUE = "worker_queue"  # background consumer, no public ingress


class Rung(StrEnum):
    """A step on the degradation ladder, cheapest last.

    The planner never designs one architecture. It produces this ladder and
    lets the budget pick, which is what makes the cap an input rather than a
    number we report after the fact.
    """

    RELIABLE = "reliable"
    BALANCED = "balanced"
    LEAN = "lean"


class ReasonDriver(StrEnum):
    """Why a decision was made, so the UI can group reasons honestly."""

    INTENT = "intent"  # "payments, so Multi-AZ"
    BUDGET = "budget"  # "NAT gateway dropped, $40.88/mo exceeds the cap"
    STACK = "stack"  # "Postgres detected, so RDS"
    DEFAULT = "default"  # "arm64 unless the image requires x86"


# --------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------


class Evidence(BaseModel):
    """A citation into the scanned repository.

    Every claim Intently makes about an app must point at the line that
    justifies it. This is what separates a classification from a guess, and it
    is what lets a user correct a wrong call instead of just distrusting it.
    """

    file: str
    line: int | None = None
    excerpt: str = ""

    def __str__(self) -> str:
        return f"{self.file}:{self.line}" if self.line else self.file


class Signal(BaseModel):
    """One observed fact that points toward an intent."""

    kind: str  # "dependency", "route", "table", "env_var", "keyword"
    value: str  # "razorpay", "/checkout", "orders"
    weight: float = Field(default=1.0, ge=0.0, le=5.0)
    suggests: Intent | None = None
    evidence: Evidence | None = None


class Reason(BaseModel):
    """A human-readable justification attached to a design decision."""

    text: str
    driver: ReasonDriver
    evidence: list[Evidence] = Field(default_factory=list)
    saved_usd: float | None = None  # set when the driver is BUDGET


# --------------------------------------------------------------------------
# Stage 1 - scan
# --------------------------------------------------------------------------


class Route(BaseModel):
    path: str
    method: str = "GET"
    evidence: Evidence | None = None


class Dependency(BaseModel):
    name: str
    version: str = ""
    ecosystem: Literal["npm", "pypi", "go", "maven", "cargo", "unknown"] = "unknown"
    evidence: Evidence | None = None


class ScanResult(BaseModel):
    """Everything the static scan could learn, with no interpretation applied."""

    repo: str
    ref: str = ""
    scanned_at: datetime = Field(default_factory=_now)

    languages: dict[str, int] = Field(default_factory=dict)  # name -> bytes
    frameworks: list[str] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list)
    routes: list[Route] = Field(default_factory=list)
    env_vars: list[str] = Field(default_factory=list)
    databases: list[str] = Field(default_factory=list)  # "postgres", "redis"

    has_dockerfile: bool = False
    dockerfile_path: str = ""
    has_migrations: bool = False
    listens_on_port: int | None = None
    build_output_dir: str = ""  # "dist", "build" -> hints a static site

    file_count: int = 0
    loc: int = 0
    warnings: list[str] = Field(default_factory=list)

    def dependency_names(self) -> set[str]:
        return {d.name.lower() for d in self.dependencies}

    def route_paths(self) -> list[str]:
        return [r.path for r in self.routes]


# --------------------------------------------------------------------------
# Stage 2 - intent
# --------------------------------------------------------------------------


class IntentResult(BaseModel):
    """What the app is for, how sure we are, and why.

    Both the rules pass and the LLM pass record their own answer. When they
    disagree we keep both and say so rather than silently preferring one:
    a disagreement is a signal the user should see, not a bug to hide.
    """

    intent: Intent
    confidence: float = Field(ge=0.0, le=1.0)
    criticality: Criticality
    archetype: Archetype

    signals: list[Signal] = Field(default_factory=list)
    rationale: str = ""
    compliance: list[str] = Field(default_factory=list)  # "pci-dss", "hipaa"

    decided_by: Literal["rules", "llm", "rules+llm"] = "rules"
    rules_intent: Intent | None = None
    llm_intent: Intent | None = None
    llm_model: str = ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def disagreement(self) -> bool:
        """True when rules and the LLM reached different conclusions."""
        return (
            self.rules_intent is not None
            and self.llm_intent is not None
            and self.rules_intent != self.llm_intent
        )


# --------------------------------------------------------------------------
# Stage 3 - plan
# --------------------------------------------------------------------------


class ResourceSpec(BaseModel):
    """One Terraform module instance with its filled-in variables.

    The AI never writes HCL. It selects a module name and the planner fills
    these params from deterministic rules, which is what keeps two runs over
    the same repo and cap byte-identical.
    """

    module: str  # "ecs-fargate", "rds-postgres", "alb"
    name: str  # instance name within the plan
    params: dict[str, object] = Field(default_factory=dict)


class Candidate(BaseModel):
    """One rung of the ladder, priced, with a verdict."""

    rung: Rung
    resources: list[ResourceSpec] = Field(default_factory=list)
    reasons: list[Reason] = Field(default_factory=list)
    estimate: "CostEstimate | None" = None
    fits: bool = False
    rejected_because: str = ""


class ArchPlan(BaseModel):
    """The chosen design, plus the rungs we turned down and why.

    Showing the rejected rungs matters more than showing the chosen one: it is
    the only direct evidence that the budget cap actually changed the outcome.
    """

    region: str
    cap_usd: float
    intent: IntentResult

    feasible: bool
    rung: Rung | None = None
    resources: list[ResourceSpec] = Field(default_factory=list)
    reasons: list[Reason] = Field(default_factory=list)
    estimate: "CostEstimate | None" = None

    rejected: list[Candidate] = Field(default_factory=list)
    min_viable_cap_usd: float | None = None  # set when feasible is False

    @computed_field  # type: ignore[prop-decorator]
    @property
    def modules(self) -> list[str]:
        return sorted({r.module for r in self.resources})


# --------------------------------------------------------------------------
# Stage 4 - cost
# --------------------------------------------------------------------------


class CostLine(BaseModel):
    """One priced component, traceable back to the AWS price list.

    Two figures are carried because autoscaling means a design has no single
    price. `monthly_usd` is what it costs sitting idle; `monthly_max_usd` is
    what it costs with every autoscaling dimension at its ceiling. The budget
    gate judges the second one.
    """

    resource: str  # "rds-postgres"
    component: str  # "db.t4g.micro instance-hours"
    quantity: float
    unit: str
    unit_price_usd: float
    monthly_usd: float  # at baseline / minimum capacity
    monthly_max_usd: float = 0.0  # at maximum autoscaled capacity
    price_key: str = ""  # key in pricing/<region>.json
    source_url: str = ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def scales_with_load(self) -> bool:
        return round(self.monthly_max_usd, 2) > round(self.monthly_usd, 2)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def annual_usd(self) -> float:
        return round(self.monthly_usd * 12, 2)


class CostEstimate(BaseModel):
    """What a plan costs per month, at rest and at full autoscale."""

    region: str
    cap_usd: float
    lines: list[CostLine] = Field(default_factory=list)
    monthly_baseline_usd: float = 0.0
    monthly_at_max_scale_usd: float = 0.0
    priced_at: datetime = Field(default_factory=_now)
    price_table_fetched_at: str = ""
    assumptions: list[str] = Field(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def within_cap(self) -> bool:
        """A plan fits only if its *worst case* fits.

        Checking the baseline would let us approve a design that quietly
        breaches the cap the first time it autoscales, which is exactly the
        failure the product exists to prevent.
        """
        return self.monthly_at_max_scale_usd <= self.cap_usd

    @computed_field  # type: ignore[prop-decorator]
    @property
    def headroom_usd(self) -> float:
        return round(self.cap_usd - self.monthly_at_max_scale_usd, 2)


# --------------------------------------------------------------------------
# Run envelope
# --------------------------------------------------------------------------


class RunStatus(StrEnum):
    PENDING = "pending"
    SCANNING = "scanning"
    CLASSIFYING = "classifying"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    INFEASIBLE = "infeasible"
    FAILED = "failed"


class Run(BaseModel):
    """One end-to-end pass: a repo plus a cap, and everything we concluded."""

    id: str
    repo: str
    cap_usd: float
    region: str = "ap-south-1"
    status: RunStatus = RunStatus.PENDING
    created_at: datetime = Field(default_factory=_now)

    scan: ScanResult | None = None
    intent: IntentResult | None = None
    plan: ArchPlan | None = None
    terraform_dir: str = ""
    error: str = ""


Candidate.model_rebuild()
ArchPlan.model_rebuild()
