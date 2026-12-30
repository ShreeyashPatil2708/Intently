# Intently

Give it a GitHub repo and a monthly budget cap. It works out what the app is
*for*, designs an AWS architecture that fits under the cap, shows you the plan,
the price and the reasoning — and deploys only after you approve.

The budget is an **input, not an output**. Existing tools recommend an
architecture and then tell you what it costs. Intently is given the ceiling
first and designs down to it, saying so out loud when the ceiling is too low.

## Why intent matters

The same Django app is a different deployment problem depending on what it
does. Intently looks past the stack to the purpose:

| What it finds in the code | What it understands | What it plans |
|---|---|---|
| `cart`, `/orders`, Razorpay SDK | e-commerce | spiky traffic → load balancer + autoscaling |
| `patient`, `/prescriptions` | healthcare | steady load → private DB, backups, audit logs |
| `wallet`, `ledger`, `/transfers` | fintech | Multi-AZ if the cap allows, careful rollouts |
| React build, no server | static frontend | S3 + CloudFront, no compute to pay for |

## Current scope

This repository is the **thinking slice**:

```
repo URL + cap  →  scan  →  intent  →  plan under cap  →  cost  →  terraform/ on disk
                                                                  (stops before apply)
```

`terraform apply`, the cross-account IAM role and live AWS deployment are
deliberately not here yet.

## Requirements

- **Python 3.11** — not 3.14. Several dependencies have no prebuilt wheels for
  3.14 yet and fall back to compiling Rust from source, which fails.
- Terraform ≥ 1.5 and Docker, for the generator stage.
- No AWS credentials and no API keys are needed to run the pipeline.

## Setup

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env     # optional; works unconfigured
```

With an empty `.env`, the intent agent runs in **rules-only** mode and the
whole pipeline still works end to end. An LLM key improves classification on
unusual repos; it is never required, and a dead API degrades instead of
failing.

## Prices

The budget gate reads a committed price table, not a live API:

```bash
python3 scripts/fetch_prices.py --region ap-south-1   # run online, commit the result
```

This writes `pricing/ap-south-1.json` with a `source_url` and a `fetched_at` on
every line, so any number in an estimate can be traced back to the AWS Price
List Bulk API row it came from. Committing the table buys determinism (same
inputs, same answer), speed (no network in the request path) and offline
operation. The cost is staleness, which is why `fetched_at` is shown to the
user rather than hidden.

Current `ap-south-1` standing charges, which are what shape every design:

| Resource | Rate | Per month (730h) |
|---|---|---|
| NAT Gateway | $0.056/hr | **$40.88** |
| Application Load Balancer | $0.0239/hr | $17.45 + $0.008/LCU-hr |
| RDS `db.t4g.micro` Single-AZ | $0.021/hr | $15.33 + $0.131/GB-mo |
| RDS `db.t4g.small` Multi-AZ | $0.084/hr | $61.32 + $0.262/GB-mo |
| Fargate **arm64** | $0.02383/vCPU-hr + $0.00261/GB-hr | 0.5vCPU/1GB ≈ $10.60 |
| Fargate x86 | $0.04256/vCPU-hr + $0.004655/GB-hr | 0.5vCPU/1GB ≈ $18.93 |

Two of these decide almost everything:

- **A single NAT Gateway costs $40.88/mo**, more than an entire $40 budget,
  before a line of code runs. Below roughly $80 it has to go: tasks run in
  public subnets with `assign_public_ip`, and the database stays private with
  no egress.
- **arm64 Fargate is 44% cheaper than x86**, so Graviton is the default and
  x86 is used only when an image has no arm64 build.

## Layout

```
intently/
  contracts.py     Pydantic models - the seams between agents, defined first
  prices.py        loads the committed price table
  agents/          scanner, intent, planner, cost, generator
  llm/             provider abstraction: groq | openrouter | nim | none
pricing/           committed price tables, one per region
scripts/
  fetch_prices.py  run online, commit the output
terraform/
  modules/         tested modules the generator fills in
  templates/       Jinja2 root modules, one family per archetype
sample-apps/       fixtures the scanner is demonstrated against
```

## Design rule

**The LLM classifies intent and nothing else.** It never sizes an instance,
never picks a module and never writes HCL. Sizing is deterministic rules over
the committed price table, and infrastructure comes from tested templates the
AI fills in rather than writes. That is what makes two runs over the same repo
and the same cap produce byte-identical output.
