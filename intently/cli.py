"""Command-line entrypoint: run the full thinking slice and print the result.

    python -m intently sample-apps/shop --cap 40

Deliberately dependency-free in its output: no colour libraries, no tables
package. It has to be readable when piped into a file, pasted into a README,
or run on a machine where nothing has been installed yet.
"""

from __future__ import annotations

import argparse
import json
import sys

from intently.agents.intent import classify
from intently.agents.planner import plan
from intently.agents.scanner import scan
from intently.contracts import ArchPlan, ScanResult
from intently.llm.provider import load_config
from intently.prices import load as load_prices

WIDTH = 78


def _rule(char: str = "-") -> str:
    return char * WIDTH


def _heading(text: str) -> str:
    return f"\n{text}\n{_rule('=')}"


def render_scan(result: ScanResult) -> str:
    out = [_heading("1. SCAN")]
    out.append(f"  repo        {result.repo}" + (f" @ {result.ref}" if result.ref else ""))
    out.append(f"  size        {result.file_count} files, {result.loc:,} lines")
    languages = sorted(result.languages, key=lambda k: -result.languages[k])[:4]
    out.append(f"  languages   {', '.join(languages) or 'none detected'}")
    out.append(f"  frameworks  {', '.join(result.frameworks) or 'none detected'}")
    out.append(f"  data stores {', '.join(result.databases) or 'none'}")
    out.append(f"  container   {'Dockerfile at ' + result.dockerfile_path if result.has_dockerfile else 'none'}")
    if result.routes:
        shown = result.routes[:8]
        out.append(f"  routes      {len(result.routes)} found:")
        for route in shown:
            out.append(f"                {route.method:<7} {route.path}")
        if len(result.routes) > len(shown):
            out.append(f"                ... and {len(result.routes) - len(shown)} more")
    for warning in result.warnings:
        out.append(f"  note        {warning}")
    return "\n".join(out)


def render_intent(plan_: ArchPlan) -> str:
    intent = plan_.intent
    out = [_heading("2. INTENT")]
    out.append(f"  purpose     {intent.intent}  ({intent.confidence:.0%} confidence)")
    out.append(f"  criticality {intent.criticality.name.lower()} ({int(intent.criticality)} of 3)")
    out.append(f"  shape       {intent.archetype}")
    out.append(f"  regulated   {', '.join(intent.compliance) or 'no'}")
    out.append(f"  decided by  {intent.decided_by}" + (f" ({intent.llm_model})" if intent.llm_model else ""))
    if intent.disagreement:
        out.append(f"  DISAGREEMENT keyword pass said {intent.rules_intent}, "
                   f"model said {intent.llm_intent}")
    out.append("")
    out.append("  evidence:")
    for signal in sorted(intent.signals, key=lambda s: -s.weight)[:6]:
        where = f"  ({signal.evidence})" if signal.evidence else ""
        out.append(f"    {signal.kind:<11} {signal.value:<22} -> {signal.suggests}{where}")
    if not intent.signals:
        out.append("    (no purpose keywords matched)")
    return "\n".join(out)


def render_decision(plan_: ArchPlan) -> str:
    out = [_heading("3. DESIGN")]

    for candidate in plan_.rejected:
        cost = candidate.estimate.monthly_at_max_scale_usd if candidate.estimate else 0
        out.append(f"  rejected    {candidate.rung:<9} ${cost:>8,.2f}/mo   {candidate.rejected_because}")

    if not plan_.feasible:
        out.append("")
        out.append(f"  NO DESIGN FITS ${plan_.cap_usd:,.0f}/mo.")
        out.append(f"  Minimum workable budget: ${plan_.min_viable_cap_usd:,.2f}/mo")
        out.append("")
        out.append("  Nothing was generated and nothing would be deployed.")
        return "\n".join(out)

    estimate = plan_.estimate
    out.append(f"  CHOSEN      {plan_.rung:<9} ${estimate.monthly_at_max_scale_usd:>8,.2f}/mo at full scale")
    out.append("")
    out.append(f"  modules     {', '.join(plan_.modules)}")
    out.append("")
    # Resource and component are separate columns: merging them into one
    # label overflowed and truncated mid-word.
    out.append(f"  {'resource':<14}{'component':<38}{'idle':>10}{'at peak':>10}")
    out.append(f"  {_rule()[:72]}")
    last_resource = ""
    for line in estimate.lines:
        marker = " *" if line.scales_with_load else ""
        resource = "" if line.resource == last_resource else line.resource
        last_resource = line.resource
        component = line.component if len(line.component) <= 37 else line.component[:34] + "..."
        row = (f"  {resource:<14}{component:<38}"
               f"{line.monthly_usd:>10,.2f}{line.monthly_max_usd:>10,.2f}{marker}")
        out.append(row.rstrip())
    out.append(f"  {_rule()[:72]}")
    out.append(f"  {'TOTAL /month':<52}{estimate.monthly_baseline_usd:>10,.2f}"
               f"{estimate.monthly_at_max_scale_usd:>10,.2f}")
    out.append(f"  {'budget cap':<52}{'':>10}{plan_.cap_usd:>10,.2f}")
    out.append(f"  {'headroom':<52}{'':>10}{estimate.headroom_usd:>10,.2f}")
    out.append("")
    out.append("  * scales with load; the budget is judged against the peak column.")
    return "\n".join(out)


def render_reasons(plan_: ArchPlan) -> str:
    out = [_heading("4. WHY")]
    for reason in plan_.reasons:
        prefix = f"  [{reason.driver}]"
        body = reason.text
        if reason.saved_usd:
            body += f"  (saves ${reason.saved_usd:,.2f}/mo)"
        wrapped = _wrap(body, indent=14)
        out.append(f"{prefix:<14}{wrapped}")
        for evidence in reason.evidence:
            out.append(f"{'':<14}  cited: {evidence}")
    return "\n".join(out)


def render_assumptions(plan_: ArchPlan) -> str:
    if not plan_.estimate:
        return ""
    out = [_heading("5. ASSUMPTIONS")]
    for assumption in plan_.estimate.assumptions:
        out.append(f"  - {assumption}")
    return "\n".join(out)


def _wrap(text: str, indent: int) -> str:
    """Wrap to the terminal width, continuation lines aligned under the first."""
    limit = WIDTH - indent
    words, lines, current = text.split(), [], ""
    for word in words:
        if len(current) + len(word) + 1 > limit and current:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    pad = " " * indent
    return f"\n{pad}".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="intently",
        description="Design an AWS architecture for a repository, within a monthly budget.",
        epilog="example: python -m intently sample-apps/shop --cap 40",
    )
    parser.add_argument("repo", help="a GitHub URL or a local directory")
    parser.add_argument("--cap", type=float, required=True,
                        metavar="USD", help="monthly budget ceiling in USD")
    parser.add_argument("--region", default="ap-south-1",
                        help="AWS region (default: ap-south-1)")
    parser.add_argument("--no-llm", action="store_true",
                        help="skip the model call and use keyword rules only")
    parser.add_argument("--json", action="store_true",
                        help="emit the full plan as JSON instead of a report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cap <= 0:
        print("error: --cap must be greater than zero", file=sys.stderr)
        return 2

    try:
        prices = load_prices(args.region)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        scanned = scan(args.repo)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    classified = classify(scanned, use_llm=not args.no_llm)
    planned = plan(classified, args.cap, prices)

    if args.json:
        print(planned.model_dump_json(indent=2))
        return 0 if planned.feasible else 3

    config = load_config()
    mode = "keyword rules only" if args.no_llm or not config.enabled else f"rules + {config.provider}"

    print(_rule("="))
    print(f"  intently   {args.repo}")
    print(f"  budget     ${args.cap:,.2f}/month in {prices.region_name}")
    print(f"  mode       {mode}")
    print(_rule("="))
    print(render_scan(scanned))
    print(render_intent(planned))
    print(render_decision(planned))
    print(render_reasons(planned))
    print(render_assumptions(planned))
    print()

    if planned.feasible:
        print("  Nothing has been created. Terraform generation and deploy are not built yet.")
    print()
    return 0 if planned.feasible else 3


if __name__ == "__main__":
    raise SystemExit(main())
