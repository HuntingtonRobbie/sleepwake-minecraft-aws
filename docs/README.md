# Technical reference (CS 446)

Reference notes on the cloud-computing side of the project, kept as source material for the
report and presentation. They describe what the system does and why, with numbers and pointers
into the code.

| Document | Covers |
| --- | --- |
| [sleep-wake.md](sleep-wake.md) | Architecture, the sleep/wake state machine, the wake sequence and its T0–T4 timing, idle shutdown, failure handling, measured results, the experiment, deployment and operations |
| [security.md](security.md) | Threat model, every control (network, IAM, host, application, data, cost), what was verified on the live account, test coverage, known gaps |
| [cost.md](cost.md) | Cost model from AWS list prices: fixed vs. per-hour costs, sleep/wake vs. always-on, the caps that bound the bill |

Facts were checked against the code and the live AWS account on **2026-11-29** (us-east-1). Live values that change (hours used, costs) are dated where they appear.

## One-paragraph summary

A game server is a stateful, single-writer workload: one process owns the world and every player
must connect to it. Running it 24/7 costs about $67/month at list price (instance, public IPv4,
disk), while the group plays a few hours a week. The project splits the service into an
always-on **front door** (a t4g.micro, about $0.32/day including its public IP) and an on-demand
**back end** (a c7i-flex.large,
stopped when idle). The front door speaks enough of the application protocol to answer health
and status queries itself, authenticate a user before spending money, start the back end through
the EC2 API, and relay traffic once it is up. It stops the back end again after 10 minutes with
no authenticated users. A cold start measured 40.7 s from request to playable. Most of the
engineering beyond that is about making a public endpoint that can start paid infrastructure
safe against abuse: least-privilege IAM, security-group chaining, no inbound admin ports,
authentication before scale-up, rate limits and a hard monthly ceiling on running hours.
