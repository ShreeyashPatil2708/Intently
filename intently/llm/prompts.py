"""The one prompt Intently sends to a model.

Scope is deliberately narrow: classify the *purpose* of an application from
evidence the scanner already gathered. The model is never asked to choose
instance sizes, pick modules, or write Terraform -- those are rules over a
committed price table, because a demo has to be reproducible and an
infrastructure plan has to be auditable.
"""

from __future__ import annotations

import json

from intently.contracts import ScanResult

INTENT_SYSTEM = """\
You classify what a software application is FOR, based on evidence extracted \
from its source code.

You are not judging the tech stack. Two apps built with identical frameworks \
can have completely different deployment requirements: one takes payments and \
needs multi-AZ redundancy and backups, the other serves blog posts and needs \
neither. Your job is to identify the business purpose so that reliability \
decisions can follow from it.

Reply with a single JSON object and nothing else:

{
  "intent": one of ["ecommerce","fintech","healthcare","saas","api","internal_tool","blog","static","unknown"],
  "criticality": 1 | 2 | 3,
  "confidence": a number from 0.0 to 1.0,
  "compliance": array of any of ["pci-dss","hipaa","gdpr","sox"] that clearly apply,
  "rationale": one sentence, max 200 characters, citing the specific evidence that decided it
}

Criticality means what failure costs, not how complex the app is:
  1 = downtime is an inconvenience (blogs, demos, internal tools)
  2 = downtime costs customers (most SaaS products and APIs)
  3 = downtime or data loss costs money, trust, or safety (payments, money movement, health records)

Rules:
- Judge only from the evidence given. Do not speculate about unseen features.
- Authentication, user accounts and admin pages are present in almost every \
application. They are weak evidence on their own.
- Payment SDKs (Stripe, Razorpay, PayPal, Braintree) combined with cart or \
order routes indicate ecommerce. Payment SDKs combined with ledger, wallet, \
transfer or KYC concepts indicate fintech.
- If the evidence genuinely does not identify a purpose, answer "unknown" with \
low confidence rather than guessing.
"""


def build_intent_user_prompt(scan: ScanResult, rules_summary: str = "") -> str:
    """Render the scan into a compact digest for the model.

    Only the signal-bearing fields are sent. Raw source is deliberately
    excluded: it is large, it is the user's private code, and the scanner has
    already distilled what matters.
    """
    digest = {
        "languages": sorted(scan.languages, key=lambda k: -scan.languages[k])[:5],
        "frameworks": scan.frameworks,
        "data_stores": scan.databases,
        "dependencies": sorted({d.name for d in scan.dependencies})[:60],
        "routes": [f"{r.method} {r.path}" for r in scan.routes][:60],
        "env_var_names": scan.env_vars[:40],
        "has_dockerfile": scan.has_dockerfile,
        "has_migrations": scan.has_migrations,
        "static_build_output": scan.build_output_dir or None,
    }

    parts = [
        "Evidence extracted from the repository:",
        json.dumps(digest, indent=2),
    ]
    if rules_summary:
        parts += [
            "",
            "A deterministic keyword pass over the same evidence concluded:",
            rules_summary,
            "",
            "Treat that as one opinion, not as the answer. Disagree with it if "
            "the evidence supports a different reading, and say why.",
        ]
    return "\n".join(parts)
