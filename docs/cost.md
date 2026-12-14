# Cost model

Prices: AWS Price List API, us-east-1, on-demand Linux, retrieved 2026-11-29. A month is
730 hours. Actual charges in this account are covered by course credits. These are list prices,
used to compare designs.

## 1. Unit prices

| Item | Price |
| --- | --- |
| `c7i-flex.large` (game server: 2 vCPU, 4 GiB) | $0.08479 / hour, **only while running** |
| `t4g.micro` (listener: 2 vCPU, 1 GiB, Graviton) | $0.0084 / hour |
| Public IPv4 address (in use or idle Elastic IP) | $0.005 / hour |
| EBS gp3 storage (3000 IOPS / 125 MB/s included) | $0.08 / GB-month, billed while stopped too |
| EC2 API calls (`StartInstances`, `Describe*`), SSM Run Command / Session Manager | No charge |
| Data transfer in / within one AZ over private IPs | No charge |

## 2. Fixed vs. variable

**Fixed (always billed):**

| Item | Calculation | $/month |
| --- | --- | ---: |
| Listener instance | 730 h × $0.0084 | 6.13 |
| Elastic IP on the listener | 730 h × $0.005 | 3.65 |
| Listener EBS | 8 GB × $0.08 | 0.64 |
| Game server EBS (kept while stopped) | 20 GB × $0.08 | 1.60 |
| **Fixed total** | | **12.02** |

**Variable (per game-server hour):** $0.08479 instance + $0.005 for its public IPv4
(auto-assigned, released while stopped) = **$0.0898 per hour played**.

Monthly cost ≈ **$12.02 + $0.0898 × hours the game server runs**.

## 3. Scenarios

| Game-server hours / month | Sleep/wake | Always-on (one instance, no listener) | Saving |
| ---: | ---: | ---: | ---: |
| 2.4 (actual, November to date) | $12.24 | $67.15 | 82% |
| 10 | $12.92 | $67.15 | 81% |
| 20 | $13.82 | $67.15 | 79% |
| 40 | $15.61 | $67.15 | 77% |
| 120 (soft cap: wakes refused) | $22.79 | $67.15 | 66% |
| 130 (hard cap: forced stop) | $23.69 | $67.15 | 65% |

Always-on = 730 h × ($0.08479 + $0.005) + $1.60 EBS = $67.15.

**Break-even:** $12.02 + $0.0898·h = $67.15 → **h ≈ 614 hours/month** (84% of the month).
Below that, sleep/wake is cheaper. Because the monthly cap stops at 130 h, the design can
never cost more than about **$23.70/month**, whatever anyone does.

## 4. Where the fixed cost goes, and how to cut it

| Fixed item | Share | Option |
| --- | ---: | --- |
| Listener instance | 51% | Already the smallest Graviton instance. A Savings Plan or reserved instance would cut ~30–40% (1-year commitment) |
| Public IPv4 | 30% | AWS has charged for every public IPv4 address since Feb 2024; an IPv6-only listener isn't practical because many players' networks are IPv4-only |
| EBS | 19% | Already gp3 (cheaper than gp2) at minimal sizes |

## 5. Cost-related design decisions

| Decision | Effect on cost |
| --- | --- |
| Stop the instance, not the process | Compute billing actually stops (this is the difference from lazymc) |
| EBS-backed root volume, `DeleteOnTermination` only at teardown | World survives stop/start for $1.60/month instead of paying for a running instance |
| Listener on Graviton `t4g.micro` | Cheapest always-on component that can run Python + boto3 comfortably |
| No NAT gateway, no load balancer, no Global Accelerator | Each would add $16–33/month of fixed cost, more than the whole current fixed cost |
| Idle stop at 10 minutes | At $0.0898/h, each idle hour avoided saves 9 cents; short timeouts add up over a month |
| Monthly hour cap + hard stop | Upper bound on spend (preventive), where budgets are only alerts (detective) |
| Teardown script | Leaves no orphaned billable resources (EIPs, volumes, snapshots) |
| `infra/audit.py` scans every region for idle billable resources | Catches forgotten resources outside us-east-1 |

## 6. Costs not included

- **Data transfer out** to players: the first 100 GB/month to the internet is free across the
  account. A few players for tens of hours stays well under that.
- **Cost Explorer API**: $0.01 per request (`infra/audit.py` makes about 5 per run).
- **Domain name** (optional, any registrar): outside AWS.
