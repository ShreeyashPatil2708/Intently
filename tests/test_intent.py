"""Intent classification, including how the rules and LLM passes are merged.

The merge policy is the subtle part and is what these tests mostly cover:
who wins a disagreement, what happens when the model is unreachable, and
whether criticality errs on the cautious side.
"""

from __future__ import annotations

import pytest

from intently.agents import intent as intent_mod
from intently.agents.intent import (
    classify,
    classify_by_rules,
    infer_archetype,
    score,
)
from intently.agents.scanner import scan
from intently.contracts import (
    Archetype,
    Criticality,
    Dependency,
    Intent,
    Route,
    ScanResult,
)
from intently.llm.provider import Provider, ProviderConfig

ENABLED = ProviderConfig(Provider.GROQ, "https://x/v1", "test-key", "test-model")


@pytest.fixture(scope="module")
def shop():
    return classify_by_rules(scan("sample-apps/shop"))


@pytest.fixture(scope="module")
def blog():
    return classify_by_rules(scan("sample-apps/blog"))


def fake_llm(monkeypatch, reply: dict | None, model: str = "test-model"):
    monkeypatch.setattr(
        intent_mod.llm_provider, "complete_json",
        lambda *a, **k: (reply, model),
    )


# ------------------------------------------------------------- rules pass


def test_shop_is_ecommerce_and_critical(shop):
    assert shop.intent is Intent.ECOMMERCE
    assert shop.criticality is Criticality.CRITICAL
    assert shop.archetype is Archetype.WEB_POSTGRES
    assert "pci-dss" in shop.compliance
    assert shop.confidence > 0.85


def test_blog_is_low_criticality_static(blog):
    assert blog.intent is Intent.BLOG
    assert blog.criticality is Criticality.LOW
    assert blog.archetype is Archetype.STATIC_SITE
    assert blog.compliance == []


def test_signals_cite_the_lines_that_produced_them(shop):
    routes = [s for s in shop.signals if s.kind == "route"]
    assert routes
    for signal in routes:
        assert signal.evidence is not None and signal.evidence.line


def test_thin_evidence_is_less_confident_than_thick_evidence(shop, blog):
    """One '/posts' route must not be as convincing as a whole checkout flow."""
    assert blog.confidence < shop.confidence
    assert max(score(blog.signals).values()) < max(score(shop.signals).values())


def test_a_template_with_generic_crud_is_honestly_unknown():
    """Refusing to guess is a correct answer, not a failure."""
    result = classify_by_rules(
        ScanResult(
            repo="t",
            frameworks=["FastAPI"],
            databases=["postgres"],
            routes=[Route(path="/users"), Route(path="/login"), Route(path="/items")],
        )
    )
    assert result.intent is Intent.UNKNOWN
    assert result.confidence == 0.0
    # Unknown must not mean careless.
    assert result.criticality is Criticality.STANDARD


def test_payment_sdk_forces_critical_even_when_intent_reads_as_saas():
    """A SaaS app that charges cards still cannot afford to lose its database."""
    result = classify_by_rules(
        ScanResult(
            repo="t",
            frameworks=["Django"],
            databases=["postgres"],
            routes=[Route(path="/subscriptions"), Route(path="/tenants")],
            dependencies=[Dependency(name="stripe", ecosystem="pypi")],
        )
    )
    assert result.criticality is Criticality.CRITICAL
    assert "pci-dss" in result.compliance


def test_payment_sdk_alone_does_not_decide_shop_versus_fintech():
    """Stripe votes for both; the routes beside it break the tie."""
    base = dict(repo="t", frameworks=["Express"], databases=["postgres"],
                dependencies=[Dependency(name="stripe", ecosystem="npm")])
    shoplike = classify_by_rules(ScanResult(**base, routes=[Route(path="/cart"), Route(path="/checkout")]))
    fintechlike = classify_by_rules(ScanResult(**base, routes=[Route(path="/ledger"), Route(path="/transfers")]))
    assert shoplike.intent is Intent.ECOMMERCE
    assert fintechlike.intent is Intent.FINTECH


# ------------------------------------------------------------- archetypes


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"frameworks": ["React", "Vite"], "build_output_dir": "dist"}, Archetype.STATIC_SITE),
        ({"frameworks": ["FastAPI"], "databases": ["postgres"]}, Archetype.WEB_POSTGRES),
        ({"frameworks": ["Express"], "routes": [Route(path="/health")]}, Archetype.WEB_STATELESS),
        ({"has_dockerfile": True}, Archetype.WEB_STATELESS),
        ({}, Archetype.WORKER_QUEUE),
    ],
)
def test_archetype_inference(kwargs, expected):
    assert infer_archetype(ScanResult(repo="t", **kwargs)) is expected


def test_nextjs_without_a_server_or_store_is_treated_as_static():
    """Next.js is genuinely ambiguous, so the surrounding evidence decides."""
    assert infer_archetype(
        ScanResult(repo="t", frameworks=["Next.js", "React"], build_output_dir="dist")
    ) is Archetype.STATIC_SITE
    assert infer_archetype(
        ScanResult(repo="t", frameworks=["Next.js"], databases=["postgres"])
    ) is Archetype.WEB_POSTGRES


# ------------------------------------------------------------ merge policy


def test_no_provider_configured_leaves_rules_untouched():
    result = classify(scan("sample-apps/shop"), config=ProviderConfig(Provider.NONE, "", "", ""))
    assert result.decided_by == "rules"
    assert result.llm_intent is None
    assert not result.disagreement


def test_unreachable_model_degrades_to_rules(monkeypatch):
    """A dead API on demo day must not break the pipeline."""
    fake_llm(monkeypatch, None)
    result = classify(scan("sample-apps/shop"), config=ENABLED)
    assert result.intent is Intent.ECOMMERCE
    assert result.decided_by == "rules"


def test_unparseable_reply_degrades_to_rules(monkeypatch):
    fake_llm(monkeypatch, {"intent": "not-a-real-intent"})
    result = classify(scan("sample-apps/shop"), config=ENABLED)
    assert result.intent is Intent.ECOMMERCE
    assert result.decided_by == "rules"


def test_agreement_raises_confidence(monkeypatch):
    rules = classify_by_rules(scan("sample-apps/shop"))
    fake_llm(monkeypatch, {"intent": "ecommerce", "criticality": 3, "confidence": 0.9,
                           "rationale": "checkout and Razorpay"})
    merged = classify(scan("sample-apps/shop"), config=ENABLED)
    assert merged.confidence > rules.confidence
    assert merged.decided_by == "rules+llm"
    assert not merged.disagreement


def test_strong_rules_are_not_overruled_but_the_conflict_is_recorded(monkeypatch):
    """14.5 points of cited keyword evidence beats one unverifiable opinion."""
    fake_llm(monkeypatch, {"intent": "blog", "criticality": 1, "confidence": 0.9,
                           "rationale": "looks like a CMS"})
    merged = classify(scan("sample-apps/shop"), config=ENABLED)
    assert merged.intent is Intent.ECOMMERCE
    assert merged.llm_intent is Intent.BLOG
    assert merged.disagreement is True
    assert "blog" in merged.rationale


def test_weak_rules_defer_to_the_model_with_capped_confidence(monkeypatch):
    """The unknown-template case is exactly what the model is there for."""
    thin = ScanResult(repo="t", frameworks=["FastAPI"], databases=["postgres"],
                      routes=[Route(path="/users"), Route(path="/items")])
    fake_llm(monkeypatch, {"intent": "saas", "criticality": 2, "confidence": 0.95,
                           "rationale": "multi-tenant CRUD"})
    merged = classify(thin, config=ENABLED)
    assert merged.intent is Intent.SAAS
    assert merged.confidence <= 0.70, "one unverifiable opinion is not certainty"


def test_criticality_merge_takes_the_more_cautious_reading(monkeypatch):
    """Over-provisioning costs dollars; under-provisioning costs someone's data."""
    thin = ScanResult(repo="t", frameworks=["Flask"], databases=["postgres"],
                      routes=[Route(path="/records")])
    fake_llm(monkeypatch, {"intent": "healthcare", "criticality": 3, "confidence": 0.8,
                           "rationale": "patient records"})
    merged = classify(thin, config=ENABLED)
    assert merged.criticality is Criticality.CRITICAL
    assert "hipaa" in merged.compliance


def test_model_cannot_lower_criticality_below_the_rules_verdict(monkeypatch):
    fake_llm(monkeypatch, {"intent": "ecommerce", "criticality": 1, "confidence": 0.9,
                           "rationale": "small shop"})
    merged = classify(scan("sample-apps/shop"), config=ENABLED)
    assert merged.criticality is Criticality.CRITICAL
