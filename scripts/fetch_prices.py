"""Fetch AWS on-demand prices for one region and commit them as a static table.

Why this exists
---------------
Intently's budget gate must be deterministic and must work with no network and
no credentials. So prices are not looked up at request time; they are fetched
once by this script and committed to pricing/<region>.json, with a source URL
and a fetch timestamp on every single line so any number can be audited.

Run this ONLINE, review the diff, commit the result:

    python3 scripts/fetch_prices.py --region ap-south-1

Source: the AWS Price List Bulk API, which is public and needs no credentials.
https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/price-changes.html
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

BULK = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws"
HOURS_PER_MONTH = 730

# CloudFront bills by edge-location group, not by the origin's region.
EDGE_GROUP = {
    "ap-south-1": "India",
    "us-east-1": "United States",
    "eu-west-1": "Europe",
}

REGION_NAMES = {
    "ap-south-1": "Asia Pacific (Mumbai)",
    "us-east-1": "US East (N. Virginia)",
    "eu-west-1": "EU (Ireland)",
}


def offer_url(service: str, region: str, fmt: str = "json") -> str:
    return f"{BULK}/{service}/current/{region}/index.{fmt}"


def get_json(service: str, region: str) -> dict:
    url = offer_url(service, region, "json")
    print(f"  GET {url}", file=sys.stderr)
    with urlopen(url, timeout=300) as r:
        return json.load(r)


def stream_csv(service: str, region: str, match: str) -> tuple[list[str], list[list[str]]]:
    """Stream a bulk CSV and keep only rows containing `match`.

    The EC2 and RDS price lists are hundreds of megabytes, far too large to
    parse as JSON. The CSV form is line-oriented, so we filter as it arrives
    and never hold the whole file in memory.
    """
    url = offer_url(service, region, "csv")
    print(f"  GET {url}  (streaming, filter={match!r})", file=sys.stderr)
    needle = match.lower()
    header: list[str] = []
    kept: list[list[str]] = []
    with urlopen(url, timeout=900) as r:
        buf = io.TextIOWrapper(r, encoding="utf-8", newline="")
        for i, line in enumerate(buf):
            # The bulk CSV carries 5 metadata lines before the real header.
            if i == 5:
                header = next(csv.reader([line]))
                continue
            if i > 5 and needle in line.lower():
                row = next(csv.reader([line]))
                if len(row) == len(header):
                    kept.append(row)
    print(f"    kept {len(kept)} rows", file=sys.stderr)
    return header, kept


def ondemand_prices(doc: dict) -> dict[str, list[dict]]:
    """Index a JSON offer file by usagetype -> list of price dimensions."""
    out: dict[str, list[dict]] = {}
    terms = doc.get("terms", {}).get("OnDemand", {})
    for sku, product in doc.get("products", {}).items():
        usagetype = product.get("attributes", {}).get("usagetype")
        if not usagetype:
            continue
        for offer in terms.get(sku, {}).values():
            for dim in offer.get("priceDimensions", {}).values():
                out.setdefault(usagetype, []).append(
                    {
                        "usd": float(dim["pricePerUnit"]["USD"]),
                        "unit": dim.get("unit", ""),
                        "description": dim.get("description", ""),
                    }
                )
    return out


def pick(dims: list[dict], must_contain: str = "") -> dict:
    """Choose one price dimension, optionally disambiguating by description.

    Several products share a usagetype (every load balancer type bills under
    APS3-LoadBalancerUsage, for example), so the description is the only way
    to tell an Application LB from a Gateway LB.
    """
    want = must_contain.lower()
    matches = [d for d in dims if want in d["description"].lower()] if want else dims
    if not matches:
        raise LookupError(f"no price dimension matching {must_contain!r} in {dims}")
    return matches[0]


def fetch(region: str) -> dict:
    items: dict[str, dict] = {}

    def record(key: str, dim: dict, service: str, unit: str, note: str = "",
               url: str | None = None) -> None:
        items[key] = {
            "usd": round(dim["usd"], 10),
            "unit": unit,
            "aws_description": dim["description"].strip(),
            "source_url": url or offer_url(service, region, "json"),
        }
        if note:
            items[key]["note"] = note

    print("AmazonECS (Fargate)...", file=sys.stderr)
    ecs = ondemand_prices(get_json("AmazonECS", region))
    record("fargate_arm_vcpu_hour", pick(ecs["APS3-Fargate-ARM-vCPU-Hours:perCPU"]),
           "AmazonECS", "vCPU-hour", "Graviton/arm64 - the default; ~44% cheaper than x86")
    record("fargate_arm_gb_hour", pick(ecs["APS3-Fargate-ARM-GB-Hours"]),
           "AmazonECS", "GB-hour")
    record("fargate_x86_vcpu_hour", pick(ecs["APS3-Fargate-vCPU-Hours:perCPU"]),
           "AmazonECS", "vCPU-hour", "x86_64 - only when an image has no arm64 build")
    record("fargate_x86_gb_hour", pick(ecs["APS3-Fargate-GB-Hours"]),
           "AmazonECS", "GB-hour")

    print("AWSELB (ALB)...", file=sys.stderr)
    elb = ondemand_prices(get_json("AWSELB", region))
    record("alb_hour", pick(elb["APS3-LoadBalancerUsage"], "Application LoadBalancer-hour"),
           "AWSELB", "hour")
    record("alb_lcu_hour", pick(elb["APS3-LCUUsage"], "Application load balancer capacity unit"),
           "AWSELB", "LCU-hour")

    print("AmazonEC2 (NAT Gateway)...", file=sys.stderr)
    hdr, rows = stream_csv("AmazonEC2", region, "NAT Gateway")
    ix = {h: i for i, h in enumerate(hdr)}
    nat_hour = nat_gb = None
    for r in rows:
        if r[ix["TermType"]] != "OnDemand":
            continue
        desc, unit, usd = r[ix["PriceDescription"]], r[ix["Unit"]], float(r[ix["PricePerUnit"]])
        # Skip Transit Gateway / CloudWAN variants; we want the plain NAT gateway.
        if "Regional" in desc:
            continue
        if unit == "Hrs" and nat_hour is None:
            nat_hour = {"usd": usd, "unit": unit, "description": desc}
        elif unit == "GB" and nat_gb is None:
            nat_gb = {"usd": usd, "unit": unit, "description": desc}
    if not nat_hour:
        raise LookupError("NAT Gateway hourly price not found")
    record("nat_gateway_hour", nat_hour, "AmazonEC2", "hour",
           f"${nat_hour['usd'] * HOURS_PER_MONTH:.2f}/mo standing charge - the single "
           "largest fixed cost in a default VPC design")
    if nat_gb:
        record("nat_gateway_gb", nat_gb, "AmazonEC2", "GB")

    print("AmazonRDS (PostgreSQL)...", file=sys.stderr)
    hdr, rows = stream_csv("AmazonRDS", region, "db.t4g.")
    ix = {h: i for i, h in enumerate(hdr)}
    for r in rows:
        if r[ix["TermType"]] != "OnDemand":
            continue
        if r[ix["Database Engine"]] != "PostgreSQL":
            continue
        if r[ix["Product Family"]] != "Database Instance":
            continue
        itype, deploy = r[ix["Instance Type"]], r[ix["Deployment Option"]]
        if itype not in ("db.t4g.micro", "db.t4g.small", "db.t4g.medium"):
            continue
        if deploy not in ("Single-AZ", "Multi-AZ"):
            continue
        key = f"rds_pg_{itype.replace('db.', '').replace('.', '_')}_{deploy.lower().replace('-', '')}_hour"
        record(key, {"usd": float(r[ix["PricePerUnit"]]), "unit": "Hrs",
                     "description": r[ix["PriceDescription"]]}, "AmazonRDS", "hour")

    hdr, rows = stream_csv("AmazonRDS", region, "Database Storage")
    ix = {h: i for i, h in enumerate(hdr)}
    for r in rows:
        if r[ix["TermType"]] != "OnDemand" or r[ix["Database Engine"]] != "PostgreSQL":
            continue
        if r[ix["Volume Type"]] != "General Purpose-GP3":
            continue
        deploy = r[ix["Deployment Option"]]
        if deploy not in ("Single-AZ", "Multi-AZ"):
            continue
        key = f"rds_pg_storage_gp3_{deploy.lower().replace('-', '')}_gb_month"
        record(key, {"usd": float(r[ix["PricePerUnit"]]), "unit": "GB-Mo",
                     "description": r[ix["PriceDescription"]]}, "AmazonRDS", "GB-month")

    print("AmazonS3...", file=sys.stderr)
    s3 = ondemand_prices(get_json("AmazonS3", region))
    for ut, dims in s3.items():
        if ut.endswith("TimedStorage-ByteHrs"):
            record("s3_standard_gb_month", pick(dims), "AmazonS3", "GB-month")
            break

    print("AmazonCloudFront...", file=sys.stderr)
    # CloudFront is a global service: the per-region offer file holds only
    # Origin Shield, so egress and request prices come from the global file,
    # scoped to the "India" edge-location group.
    try:
        cf_url = f"{BULK}/AmazonCloudFront/current/index.json"
        print(f"  GET {cf_url}", file=sys.stderr)
        with urlopen(cf_url, timeout=600) as r:
            cf = json.load(r)
        cf_terms = cf.get("terms", {}).get("OnDemand", {})
        for sku, product in cf.get("products", {}).items():
            attrs = product.get("attributes", {})
            ut = attrs.get("usagetype", "")
            # Data-transfer products carry "fromLocation"; request products
            # carry "location". Accept either.
            loc = attrs.get("location") or attrs.get("fromLocation") or ""
            if loc != EDGE_GROUP.get(region, "India"):
                continue
            key = {
                "IN-DataTransfer-Out-Bytes": ("cloudfront_gb_out", "GB"),
                "IN-Requests-Tier2-HTTPS": ("cloudfront_https_request", "request"),
            }.get(ut)
            if not key or key[0] in items:
                continue
            for offer in cf_terms.get(sku, {}).values():
                # Take the first (cheapest-volume) tier: beginRange "0".
                for dim in offer.get("priceDimensions", {}).values():
                    if dim.get("beginRange") != "0":
                        continue
                    record(key[0], {"usd": float(dim["pricePerUnit"]["USD"]),
                                    "unit": dim.get("unit", ""),
                                    "description": dim.get("description", "")},
                           "AmazonCloudFront", key[1],
                           "first pricing tier, India edge locations", url=cf_url)
                    break
                break
    except Exception as exc:  # non-fatal: static sites are ~$1-2/mo regardless
        print(f"  warning: CloudFront lookup failed ({exc})", file=sys.stderr)

    return {
        "region": region,
        "region_name": REGION_NAMES.get(region, region),
        "currency": "USD",
        "hours_per_month": HOURS_PER_MONTH,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "AWS Price List Bulk API (public, no credentials required)",
        "items": dict(sorted(items.items())),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--region", default="ap-south-1")
    ap.add_argument("--out", default=None, help="defaults to pricing/<region>.json")
    args = ap.parse_args()

    table = fetch(args.region)
    out = Path(args.out or f"pricing/{args.region}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(table, indent=2) + "\n")

    print(f"\nwrote {out} with {len(table['items'])} priced items", file=sys.stderr)
    h = table["hours_per_month"]
    for k, v in table["items"].items():
        monthly = f"  (${v['usd'] * h:,.2f}/mo)" if "hour" in v["unit"] else ""
        print(f"  {k:<44} ${v['usd']:<12.8f} per {v['unit']}{monthly}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
