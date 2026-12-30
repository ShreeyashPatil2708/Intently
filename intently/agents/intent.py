"""Intent agent: decide what the application is *for*.

Two passes run over the same evidence:

  rules  - a weighted keyword vote. Deterministic, offline, explainable, and
           the authority whenever its evidence is strong.
  llm    - one classification call. Catches purposes the keyword table has
           never seen, and is optional in every sense: with no API key the
           rules pass stands alone and the pipeline is unaffected.

When the two disagree, both answers are kept and the disagreement is surfaced.
Hiding it would mean presenting a coin-flip as a conclusion. On criticality
specifically the *more cautious* of the two wins: if one pass thinks this
handles money and the other does not, the cost of over-provisioning is a few
dollars and the cost of under-provisioning is someone's data.
"""

from __future__ import annotations

import re

from intently.contracts import (
    Archetype,
    Criticality,
    Evidence,
    Intent,
    IntentResult,
    ScanResult,
    Signal,
)
from intently.llm import provider as llm_provider
from intently.llm.prompts import INTENT_SYSTEM, build_intent_user_prompt

# Rules whose combined weight is at or above this are treated as strong enough
# that the LLM does not get to overrule them.
STRONG_EVIDENCE = 5.0

# ---------------------------------------------------------------------------
# Keyword tables
#
# Weights are relative, not calibrated probabilities. The ordering is what
# matters: "/checkout" should outweigh "/users", because every application has
# users and only a shop has a checkout.
# ---------------------------------------------------------------------------

ROUTE_KEYWORDS: list[tuple[str, Intent, float]] = [
    ("checkout", Intent.ECOMMERCE, 3.0),
    ("cart", Intent.ECOMMERCE, 2.5),
    ("order", Intent.ECOMMERCE, 2.0),
    ("refund", Intent.ECOMMERCE, 2.0),
    ("product", Intent.ECOMMERCE, 1.5),
    ("catalog", Intent.ECOMMERCE, 1.5),
    ("inventory", Intent.ECOMMERCE, 1.0),
    ("shipping", Intent.ECOMMERCE, 1.0),
    ("coupon", Intent.ECOMMERCE, 1.0),
    ("ledger", Intent.FINTECH, 3.0),
    ("wallet", Intent.FINTECH, 3.0),
    ("transfer", Intent.FINTECH, 3.0),
    ("kyc", Intent.FINTECH, 3.0),
    ("payout", Intent.FINTECH, 2.5),
    ("transaction", Intent.FINTECH, 2.0),
    ("statement", Intent.FINTECH, 1.5),
    ("balance", Intent.FINTECH, 1.5),
    ("prescription", Intent.HEALTHCARE, 3.0),
    ("patient", Intent.HEALTHCARE, 3.0),
    ("diagnosis", Intent.HEALTHCARE, 2.5),
    ("clinical", Intent.HEALTHCARE, 2.5),
    ("appointment", Intent.HEALTHCARE, 2.0),
    ("medication", Intent.HEALTHCARE, 2.0),
    ("subscription", Intent.SAAS, 2.0),
    ("billing", Intent.SAAS, 1.5),
    ("tenant", Intent.SAAS, 2.0),
    ("workspace", Intent.SAAS, 1.5),
    ("organization", Intent.SAAS, 1.0),
    ("post", Intent.BLOG, 2.0),
    ("article", Intent.BLOG, 2.0),
    ("blog", Intent.BLOG, 2.5),
    ("comment", Intent.BLOG, 1.0),
    ("tag", Intent.BLOG, 0.5),
    ("admin", Intent.INTERNAL_TOOL, 1.0),
    ("internal", Intent.INTERNAL_TOOL, 1.5),
    ("report", Intent.INTERNAL_TOOL, 0.5),
]

# Payment SDKs are intentionally split across two intents. A payment SDK alone
# does not distinguish a shop from a money-movement product; the routes beside
# it do, so each SDK votes for both and lets the routes break the tie.
DEP_KEYWORDS: list[tuple[str, Intent, float]] = [
    ("razorpay", Intent.ECOMMERCE, 2.0),
    ("razorpay", Intent.FINTECH, 1.0),
    ("stripe", Intent.ECOMMERCE, 2.0),
    ("stripe", Intent.FINTECH, 1.0),
    ("paypal", Intent.ECOMMERCE, 2.0),
    ("braintree", Intent.ECOMMERCE, 2.0),
    ("paddle", Intent.SAAS, 2.0),
    ("shopify", Intent.ECOMMERCE, 3.0),
    ("medusa", Intent.ECOMMERCE, 3.0),
    ("saleor", Intent.ECOMMERCE, 3.0),
    ("woocommerce", Intent.ECOMMERCE, 3.0),
    ("plaid", Intent.FINTECH, 3.0),
    ("dwolla", Intent.FINTECH, 3.0),
    ("wise", Intent.FINTECH, 2.0),
    ("fhir", Intent.HEALTHCARE, 3.0),
    ("hl7", Intent.HEALTHCARE, 3.0),
    ("pydicom", Intent.HEALTHCARE, 3.0),
    ("contentful", Intent.BLOG, 2.0),
    ("sanity", Intent.BLOG, 1.5),
    ("gatsby", Intent.BLOG, 1.5),
    ("@11ty/eleventy", Intent.BLOG, 2.5),
    ("hexo", Intent.BLOG, 2.5),
]

ENV_KEYWORDS: list[tuple[str, Intent, float]] = [
    ("RAZORPAY", Intent.ECOMMERCE, 1.5),
    ("STRIPE", Intent.ECOMMERCE, 1.5),
    ("PAYPAL", Intent.ECOMMERCE, 1.5),
    ("PLAID", Intent.FINTECH, 2.0),
    ("FHIR", Intent.HEALTHCARE, 2.0),
    ("HIPAA", Intent.HEALTHCARE, 2.0),
]

# Dependencies that imply a regulated workload regardless of the intent label.
PAYMENT_DEPS = {"razorpay", "stripe", "paypal", "braintree", "square", "paddle",
                "plaid", "dwolla", "adyen", "payu", "cashfree"}
HEALTH_DEPS = {"fhir", "hl7", "pydicom", "fhirclient", "hl7apy"}

SERVER_FRAMEWORKS = {
    "FastAPI", "Flask", "Django", "Starlette", "Tornado", "Express", "Koa",
    "Fastify", "Gin", "Fiber", "Rails", "Sinatra", "Laravel", "Spring Boot",
    "Next.js", "Nuxt",
}

# Next.js and Nuxt can be either a static export or a server. Without a
# Dockerfile or a data store we treat them as static.
AMBIGUOUS_FRAMEWORKS = {"Next.js", "Nuxt"}

CRITICALITY_BY_INTENT = {
    Intent.FINTECH: Criticality.CRITICAL,
    Intent.HEALTHCARE: Criticality.CRITICAL,
    Intent.ECOMMERCE: Criticality.CRITICAL,
    Intent.SAAS: Criticality.STANDARD,
    Intent.API: Criticality.STANDARD,
    Intent.INTERNAL_TOOL: Criticality.LOW,
    Intent.BLOG: Criticality.LOW,
    Intent.STATIC: Criticality.LOW,
    Intent.UNKNOWN: Criticality.STANDARD,  # cautious when we do not know
}


# ---------------------------------------------------------------------------
# Rules pass
# ---------------------------------------------------------------------------


def _implied_compliance(intent: Intent, dep_names: set[str]) -> set[str]:
    """Regimes implied by the verdict and the dependency list.

    Shared by both passes so the rules verdict and a model-revised verdict
    cannot end up with inconsistent compliance flags.
    """
    implied: set[str] = set()
    if dep_names & PAYMENT_DEPS or intent is Intent.ECOMMERCE:
        implied.add("pci-dss")
    if dep_names & HEALTH_DEPS or intent is Intent.HEALTHCARE:
        implied.add("hipaa")
    return implied


def _match(haystack: str, needle: str) -> bool:
    """Word-ish containment, so 'order' matches '/orders' but not 'reorder_x'."""
    return re.search(rf"(?<![a-z0-9]){re.escape(needle)}", haystack, re.I) is not None


def collect_signals(scan: ScanResult) -> list[Signal]:
    """Gather every keyword hit, each citing the line that produced it.

    Hits are de-duplicated per (kind, keyword, intent) so that four
    RAZORPAY_* environment variables do not count as four separate pieces of
    evidence for the same conclusion.
    """
    signals: list[Signal] = []
    seen: set[tuple[str, str, Intent]] = set()

    def add(kind: str, keyword: str, value: str, intent: Intent, weight: float,
            evidence: Evidence | None) -> None:
        key = (kind, keyword, intent)
        if key in seen:
            return
        seen.add(key)
        signals.append(
            Signal(kind=kind, value=value, weight=weight, suggests=intent, evidence=evidence)
        )

    for route in scan.routes:
        for keyword, intent, weight in ROUTE_KEYWORDS:
            if _match(route.path, keyword):
                add("route", keyword, route.path, intent, weight, route.evidence)

    for dep in scan.dependencies:
        name = dep.name.lower()
        for keyword, intent, weight in DEP_KEYWORDS:
            if keyword in name:
                add("dependency", keyword, dep.name, intent, weight, dep.evidence)

    for var in scan.env_vars:
        for keyword, intent, weight in ENV_KEYWORDS:
            if keyword in var.upper():
                add("env_var", keyword, var, intent, weight, None)

    return signals


def score(signals: list[Signal]) -> dict[Intent, float]:
    totals: dict[Intent, float] = {}
    for signal in signals:
        if signal.suggests is not None:
            totals[signal.suggests] = totals.get(signal.suggests, 0.0) + signal.weight
    return totals


def infer_archetype(scan: ScanResult) -> Archetype:
    """Decide the deployable shape, which selects the template family."""
    server = {f for f in scan.frameworks if f in SERVER_FRAMEWORKS}
    real_server = server - AMBIGUOUS_FRAMEWORKS
    has_store = bool(scan.databases) and scan.databases != ["aws-sdk"]

    # A frontend build with nothing to run behind it.
    if not real_server and not has_store and not scan.has_dockerfile:
        if scan.build_output_dir or (scan.frameworks and not server):
            return Archetype.STATIC_SITE

    if has_store and any(db in ("postgres", "mysql") for db in scan.databases):
        return Archetype.WEB_POSTGRES
    if scan.routes or real_server or scan.has_dockerfile:
        return Archetype.WEB_STATELESS if not has_store else Archetype.WEB_POSTGRES
    return Archetype.WORKER_QUEUE


def _confidence(totals: dict[Intent, float]) -> float:
    """Confidence combines separation with how much evidence there is at all.

    Separation alone is not enough. A lone "/posts" route is unopposed, so it
    scores a perfect margin and a perfect share -- but one weak keyword is not
    grounds for 95% confidence. The volume term damps that: a verdict only
    reaches full confidence once the evidence behind it is substantial.
    """
    if not totals:
        return 0.0
    ranked = sorted(totals.values(), reverse=True)
    top = ranked[0]
    runner_up = ranked[1] if len(ranked) > 1 else 0.0
    total = sum(ranked)

    share = top / total if total else 0.0
    margin = (top - runner_up) / top if top else 0.0
    separation = 0.5 * share + 0.5 * margin

    # Saturates at STRONG_EVIDENCE: below it, confidence is scaled back.
    volume = min(1.0, top / STRONG_EVIDENCE)
    damped = separation * (0.5 + 0.5 * volume)

    return round(max(0.10, min(0.95, damped)), 2)


def classify_by_rules(scan: ScanResult) -> IntentResult:
    """The deterministic pass. Always available, no network, no keys."""
    signals = collect_signals(scan)
    totals = score(signals)
    archetype = infer_archetype(scan)

    if totals:
        intent = max(totals, key=lambda k: totals[k])
        confidence = _confidence(totals)
    elif archetype is Archetype.STATIC_SITE:
        intent, confidence = Intent.STATIC, 0.60
    else:
        intent, confidence = Intent.UNKNOWN, 0.0

    criticality = CRITICALITY_BY_INTENT[intent]
    compliance = _implied_compliance(intent, scan.dependency_names())

    # A regulated workload forces a careful posture even when the routes read
    # as something tamer -- a SaaS app that charges cards still touches
    # cardholder data and still cannot afford to lose its database.
    if compliance:
        criticality = max(criticality, Criticality.CRITICAL)

    ranked = sorted(totals.items(), key=lambda kv: -kv[1])
    runner_up = f", runner-up {ranked[1][0]} {ranked[1][1]:.1f}" if len(ranked) > 1 else ""
    rationale = (
        f"{intent} by keyword score {totals.get(intent, 0.0):.1f}{runner_up}"
        if totals
        else f"no purpose keywords matched; archetype {archetype} implies {intent}"
    )

    return IntentResult(
        intent=intent,
        confidence=confidence,
        criticality=criticality,
        archetype=archetype,
        signals=signals,
        rationale=rationale,
        compliance=sorted(compliance),
        decided_by="rules",
        rules_intent=intent,
    )


# ---------------------------------------------------------------------------
# LLM pass and merge
# ---------------------------------------------------------------------------


def _parse_llm(reply: dict) -> tuple[Intent | None, Criticality | None, float, list[str], str]:
    try:
        intent = Intent(str(reply.get("intent", "")).strip().lower())
    except ValueError:
        intent = None

    criticality = None
    raw = reply.get("criticality")
    if isinstance(raw, (int, float)) and int(raw) in (1, 2, 3):
        criticality = Criticality(int(raw))

    try:
        confidence = max(0.0, min(1.0, float(reply.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0

    compliance = [
        str(c).strip().lower()
        for c in (reply.get("compliance") or [])
        if str(c).strip().lower() in {"pci-dss", "hipaa", "gdpr", "sox"}
    ]
    rationale = str(reply.get("rationale", ""))[:240]
    return intent, criticality, confidence, compliance, rationale


def classify(scan: ScanResult, *, use_llm: bool = True,
             config: llm_provider.ProviderConfig | None = None) -> IntentResult:
    """Classify intent using rules, refined by the LLM when one is configured."""
    result = classify_by_rules(scan)

    config = config or llm_provider.load_config()
    if not use_llm or not config.enabled:
        return result

    reply, model = llm_provider.complete_json(
        INTENT_SYSTEM,
        build_intent_user_prompt(scan, result.rationale),
        config=config,
    )
    if not reply:
        # Unreachable API, rate limit, or unparseable reply: rules stand.
        return result

    llm_intent, llm_criticality, llm_confidence, llm_compliance, llm_rationale = _parse_llm(reply)
    if llm_intent is None:
        return result

    rules_total = score(result.signals).get(result.rules_intent or Intent.UNKNOWN, 0.0)
    result.llm_intent = llm_intent
    result.llm_model = model
    result.decided_by = "rules+llm"

    if llm_intent == result.intent:
        # Independent agreement is worth more than either pass alone.
        result.confidence = round(min(0.97, result.confidence + 0.10), 2)
        result.rationale = llm_rationale or result.rationale
    elif rules_total >= STRONG_EVIDENCE:
        # Strong, citable keyword evidence is not overturned by a model, but
        # the conflict is recorded for the user to see.
        result.confidence = round(max(0.10, result.confidence - 0.10), 2)
        result.rationale = (
            f"{result.rationale}; model said {llm_intent} ({llm_rationale})"
        )
    else:
        # Rules had little to go on, which is exactly the case the model is
        # here for. Confidence is capped: one unverifiable opinion is not
        # grounds for certainty.
        result.intent = llm_intent
        result.confidence = round(min(0.70, max(0.30, llm_confidence)), 2)
        result.rationale = llm_rationale or result.rationale
        result.criticality = CRITICALITY_BY_INTENT[llm_intent]

    # Cautious merge: the more careful reading of criticality wins.
    if llm_criticality is not None:
        result.criticality = max(result.criticality, llm_criticality)

    # Compliance follows the FINAL intent, not the rules-only one. Without
    # this, a repo the model reclassified as healthcare keeps an empty
    # compliance list while its criticality says CRITICAL -- an inconsistency
    # that would show up in the plan's reasons.
    result.compliance = sorted(
        set(result.compliance)
        | set(llm_compliance)
        | _implied_compliance(result.intent, scan.dependency_names())
    )
    if result.intent is Intent.HEALTHCARE or "hipaa" in result.compliance:
        result.criticality = max(result.criticality, Criticality.CRITICAL)
    if "pci-dss" in result.compliance:
        result.criticality = max(result.criticality, Criticality.CRITICAL)

    return result
