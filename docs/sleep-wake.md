# Sleep/wake architecture

## 1. Problem

| Property of the workload | Consequence |
| --- | --- |
| Stateful, single authoritative process (the world simulation) | Can't be load-balanced or made stateless; one instance must own the data |
| Long-lived TCP sessions on one port (25565) | No HTTP layer to put a managed scale-to-zero service in front of (Lambda, App Runner, ALB rules don't apply) |
| Very bursty use: a handful of players, a few hours a week, mostly evenings | An always-on instance is idle well over 90% of the time |
| Players expect the address to stay the same and the server to "just be there" | Scale-to-zero must be invisible apart from a short start delay |

The design is **scale-to-zero for a stateful TCP service**: keep a tiny always-on component that
can stand in for the service while it is off and bring it back on demand.

## 2. Components

```mermaid
flowchart LR
    P[Players] -->|TCP 25565| EIP[Elastic IP<br/>one fixed address]
    EIP --> L["Listener<br/>t4g.micro (Graviton, arm64)<br/>always on<br/>Python asyncio"]
    L -->|"ec2:StartInstances / StopInstances<br/>(IAM role, this instance only)"| API[EC2 API]
    L -->|"HTTPS: hasJoined?"| MOJ[Mojang session server]
    L -->|"TCP relay to private IP<br/>+ PROXY v2 header"| G["Game server<br/>c7i-flex.large (x86_64)<br/>stopped when idle"]
    G --- EBS[(20 GiB gp3 EBS<br/>encrypted<br/>world persists while stopped)]
    S3[(Private S3 bucket<br/>code tarballs)] -.->|first boot, HTTPS| L
    S3 -.->|first boot, HTTPS| G
    SSM[SSM Session Manager] -.->|admin shell, no SSH| L
    SSM -.-> G
```

| Resource | Configuration | Role |
| --- | --- | --- |
| Listener EC2 | `t4g.micro` (2 vCPU, 1 GiB, arm64), Amazon Linux 2023, 8 GiB gp3 encrypted, us-east-1a | Always-on front door: status replies, authentication, wake, relay, idle stop |
| Game server EC2 | `c7i-flex.large` (2 vCPU, 4 GiB, x86_64), AL2023, 20 GiB gp3 encrypted, us-east-1a | The actual service. Runs only while needed |
| EBS gp3 | 3000 IOPS / 125 MB/s baseline (included in price) | Durable state across stop/start (EBS root volume, not instance store) |
| Elastic IP | Associated with the listener | Stable public endpoint; an optional DNS A record can point a domain name at it |
| Security groups | `sleepwake-listener-sg`, `sleepwake-game-sg` | Network policy (see [security.md](security.md)) |
| IAM roles + instance profiles | `sleepwake-listener-role`, `sleepwake-game-role` | Short-lived credentials via IMDSv2; no access keys on disk |
| S3 | `sleepwake-mc-<account>`, private, HTTPS-only | Artifact store for the code tarballs the instances pull at first boot |
| SSM | `AmazonSSMManagedInstanceCore` on both roles | Shell and remote commands without SSH or open admin ports |
| AWS Budgets | Two $5/month cost budgets with alerts | Billing guardrail |

Both instances sit in the same subnet and Availability Zone, so the relay hop is VPC-internal
over private IPs.

**Why two instance types/architectures.** The listener is I/O-bound and tiny, so it runs on
the cheapest Graviton burstable instance. The game server's simulation loop is largely
single-threaded and needs strong per-core performance and 4 GiB RAM, so it is a
compute-optimized x86 instance. The `flex` variant is cheaper than `c7i.large` and fits a
workload that rarely needs sustained full CPU.

## 3. Listener state machine

The listener keeps a small amount of state (`listener/listener.py`, class `Listener`):
`ready` (back end confirmed answering), `wake_task` (a wake in progress), `active_players`,
`last_activity`, the per-IP/per-account limiter windows, and monthly usage.

```mermaid
stateDiagram-v2
    [*] --> Asleep: listener start, EC2 says stopped
    [*] --> Awake: listener start, EC2 running and server answers
    Asleep --> Asleep: status ping, answered by listener ("asleep")
    Asleep --> Asleep: login refused (unverified, rate limit, monthly cap)
    Asleep --> Waking: verified login, limits OK, StartInstances
    Waking --> Waking: status ping, answered by listener ("starting, ~N s")
    Waking --> Awake: back end answers a status ping (T4)
    Waking --> Asleep: back end never answers (900 s timeout)
    Awake --> Awake: connections relayed to private IP
    Awake --> Asleep: 0 players for IDLE_MINUTES, StopInstances
    Awake --> Asleep: monthly hard cap reached, StopInstances
    Awake --> Asleep: EC2 reports not running (stopped outside the listener)
```

Recovery after a listener restart: on start it calls `DescribeInstances` and, if the instance
is running and answering, goes straight to Awake (`sync_state`). State that would be lost on
restart and matters (monthly usage) is persisted to `/var/lib/mc-listener/usage.json` with an
atomic write-then-rename.

## 4. Handling one connection

Every TCP connection goes through `handle_client`:

1. **Admission** (`admit`): global concurrency (200), per-IP concurrency (8), per-IP new
   connections per minute (30). Rejected connections are closed without reading anything.
2. **Protocol sniff**: the first 4 bytes are read (10 s timeout). `GET ` means HTTP (the one
   file served is an optional resource pack); anything else is parsed as the game protocol.
   Bytes already read are replayed through `PrefixedReader`, so nothing is lost.
3. **Handshake** (10 s timeout). It declares the client's intent: *status* (server-list ping)
   or *login*.
4. **Status**: if Awake, relay to the real server; otherwise answer locally with an
   "asleep" or "starting, rejoin in ~N s" message.
5. **Login**: read the player name. If an allowlist is configured and the name isn't on it,
   refuse. If Awake, relay. If Asleep, **authenticate first** (section 5), check the wake
   limits, then start the back end and disconnect the player with
   "Server is starting up. Rejoin in about N seconds."

### Transfer join: one click instead of "rejoin in N seconds"

The game client gives up on a silent login after about 30 s, and a cold start takes ~40 s, so
simply holding the connection doesn't work. Since 1.20.2 the protocol has a **configuration
phase** between login and play in which the server may send keep-alives (the client then waits
indefinitely), and since 1.20.5 a **Transfer** packet that tells the client to reconnect to a
given host and port. The listener combines them (idea from lazymc's open PR #110, implemented
from the protocol, `park_and_transfer` in `listener/listener.py`):

```mermaid
sequenceDiagram
    participant C as Client
    participant L as Listener
    participant G as Game server
    C->>L: login + encryption (Mojang-verified, section 5)
    L->>L: StartInstances
    L->>C: Login Finished (encrypted)
    C->>L: Login Acknowledged -> configuration phase
    loop every 10 s until the server answers
        L->>C: Keep Alive
    end
    L->>C: Transfer(host the player typed, port)
    C->>L: new connection (handshake intent "transfer")
    L->>G: relayed + PROXY header; normal login on the real server
```

- The listener never pretends to be the game: it only parks the client, so the real server still
  does the full login (Mojang check, whitelist, resource pack).
- Packet layouts differ by version, so only verified ones are used: 26.3 (protocol 777, checked
  against the 26.3 source: Login Finished carries a session UUID, Transfer is packet `0x0C`) and
  1.20.5-1.21.1 (766/767: strict-error-handling flag, Transfer `0x0B`). Other versions get the
  "rejoin in N seconds" message.
- Players who join while a wake is already running are verified and parked too; if the wake
  fails they get a "could not be started" message instead of hanging. Cap: 300 s.
- The game server must set `accepts-transfers=true`.

## 5. Authenticate before scaling up

An unauthenticated "wake" request would let anyone start a paid instance with a made-up name.
The listener performs the game's standard **online-mode handshake** itself
(`listener/mojang.py`):

```mermaid
sequenceDiagram
    participant C as Client
    participant L as Listener
    participant M as Mojang session server
    C->>L: Handshake (login), Login Start (name)
    L->>C: Encryption Request (listener RSA public key, random 4-byte token)
    C->>M: joinServer(hash of shared secret + key) (client proves account ownership)
    C->>L: Encryption Response (secret, token), RSA-encrypted
    Note over C,L: from here the connection is AES-128-CFB8 encrypted
    L->>M: GET hasJoined?username=…&serverId=hash (HTTPS)
    M-->>L: 200 + profile {id, name} (genuine) / 204 (not authenticated)
    alt genuine and within limits
        L->>L: StartInstances (T1)
        L->>C: Disconnect "starting, rejoin in ~N s" (encrypted)
    else
        L->>C: Disconnect "could not verify" (encrypted)
    end
```

- The listener holds a 1024-bit RSA key generated at process start. The game protocol fixes
  that key size, and the key only protects the shared-secret exchange of this one handshake.
- The verified account ID (UUID) is the key for the per-account wake limit. Names can be
  changed; UUIDs can't.
- If Mojang is unreachable, the wake is refused (**fail closed**). Availability of waking
  depends on Mojang; cost safety doesn't.

## 6. Wake sequence and timing

`wake_sequence` records five timestamps per wake to `/var/lib/mc-listener/wakes.csv`:

| Stage | Event | Code |
| --- | --- | --- |
| T0 | Login packet reaches the listener | `handle_client` |
| T1 | `StartInstances` returned | after `ec2.start()` |
| T2 | `DescribeInstances` shows `running` (polled every 2 s) | `while info.state != "running"` |
| T3 | `DescribeInstanceStatus`: instance and system checks both `ok` (informational) | `wait_status`, runs concurrently |
| T4 | The game server answers a status ping on its private IP (playable) | `wait_mc` |

Details that matter:

- **Readiness is defined at the application layer (T4), not by EC2.** T3 (EC2 status checks)
  came 208 s *after* the server was already playable in the first measured wake, so waiting
  for T3 would have quadrupled the start time.
- If the instance is still `stopping` when a wake arrives, the listener waits for `stopped`
  before calling `StartInstances` (EC2 rejects starting a stopping instance).
- The private IP is re-read on every start (`DescribeInstances`). It stays the same for an
  instance in a VPC, but the listener doesn't assume it.
- The ETA shown to players is the **median of the last 5 wake totals + 5 s** (default 90 s
  before any measurement).
- While waking, every further login gets the "starting" message. Only one wake runs at a time.

### First measured cold start (2026-11-29 08:57 UTC, instance stopped for 3.3 h)

| Interval | Seconds | Share |
| --- | ---: | ---: |
| T1−T0 `StartInstances` API call | 1.36 | 3% |
| T2−T1 EC2 `pending` → `running` | 4.20 | 10% |
| T4−T2 OS boot + JVM + game server start | 35.19 | 86% |
| **T4−T0 total (request → playable)** | **40.74** | |
| T3−T2 EC2 status checks (not on the critical path) | 208.31 | |

So EC2 itself accounts for about 6 s; the rest is the guest: boot, `systemd`, the JVM, and
loading the world from EBS. That says where to optimize (section 9).

## 7. Idle shutdown

`idle_watch` runs every 30 s:

1. Housekeeping (prune per-IP history, log a summary of rejections) and usage accounting.
2. `DescribeInstances` to sync state (handles stops done outside the listener).
3. Count players **using the game server's own status reply**, not the listener's count of
   open TCP connections. The server only counts players who authenticated with Mojang and
   passed its whitelist, so a bot that opens a socket and sits on it can't keep the instance
   billing.
4. If the monthly **hard cap** (120 h + 10 h) is reached, stop even with players online.
5. If players > 0, reset the idle timer. If 0 players for `IDLE_MINUTES` (10), call
   `StopInstances`. While the instance is running but the game server has not answered yet in
   this run (in practice, the first boot, which downloads software and generates the world),
   a 30-minute grace period applies instead (`SETUP_GRACE_MINUTES`).

On `StopInstances` the OS shuts down cleanly. `systemd` sends SIGTERM to the game server,
which saves the world to EBS before exiting (`TimeoutStopSec=180` in `minecraft.service`).
The EBS root volume keeps the data while the instance is stopped.

Observed: in the listener log, each of the last 10 automatic stops (2026-11-29 and 30) fired at
10.0–10.1 idle minutes.

## 8. Monthly usage accounting and caps

- Every 30 s, if EC2 reports `pending`, `running` or `stopping` (or a wake is in progress),
  the elapsed time is added to the current UTC month in `usage.json`.
- `MAX_HOURS_PER_MONTH` (120): new wakes are refused once reached.
- `HARD_OVER_HOURS` (10): at 130 h the instance is stopped even with players on.
- Live value on 2026-11-29: **2.42 h used in November** (8697 s).

These turn an open-ended bill into a bounded one; see [cost.md](cost.md).

## 9. Experiment: what drives wake time

**Question.** How long does a player wait, and which stage dominates?

**Method** (`experiment/trial.py`, run on the listener, which has the IAM permission):

1. Stop the game server and wait for `stopped`.
2. Wait a fixed gap (`--gap`, same for every trial) so all runs start from comparable state.
3. Connect to the listener as a client named `trialN`, exactly like a player. Local
   connections are trusted, so they skip the Mojang check and rate limits.
4. Copy the wake row (T0–T4) with a condition label to `results/<label>.csv`.

`experiment/analyze.py` reports **p50 and p95** per stage and condition (linear interpolation
between order statistics, same as numpy's default) plus every raw run. Plan: 10 runs × 2
conditions, changing one variable between conditions. The obvious candidate is world size or
pre-generated area, since T4−T2 (guest boot + server start) is 86% of the total. Instance type
is another, though that changes cost too.

Status: **done 2026-12-05** (variable: normal stop vs. EC2 hibernation; raw data in
`experiment/results/exp1/`). 20/20 runs ok, alternating blocks of 5, 60 s gap, 1 discarded warm-up.

| Stage (s) | Stop p50 | Stop p95 | Hibernate p50 | Hibernate p95 |
| --- | --- | --- | --- | --- |
| Total T4−T0 | 48.5 | 50.0 | 9.9 | 11.4 |
| T1−T0 | 0.9 | 1.0 | 0.9 | 0.9 |
| T2−T1 | 4.2 | 5.4 | 4.2 | 5.4 |
| T4−T2 | 43.4 | 44.1 | 4.8 | 5.3 |
| T3−T2 (not on the critical path) | 152.5 | 160.2 | 152.2 | 190.5 |
| Time to stop | 15.8 | 21.5 | 21.0 | 21.0 |

Hibernation removes ~39 s (80%) of the wait, all of it inside T4−T2. Caveats: servers were freshly
started with no players before sleeping (more RAM in use after a long session could slow resume),
60 s sleeps only, trial logins skip the Mojang check.

Levers that could shorten T4−T2 (not all applied):

| Lever | Expected effect | Trade-off |
| --- | --- | --- |
| Smaller / pre-generated world, lower view distance | Less to load at start | Gameplay |
| Faster instance (more per-core speed, more RAM) | Faster JVM start and world load | $/h while running |
| EC2 **hibernation** (RAM saved to EBS) | Skips OS + JVM boot; resumes from memory | **Applied 2026-11-30** (see section 9a). Needs an encrypted root volume and must be enabled at launch, so the game server was cloned to a new instance |
| **Warm pool / stopped standby** | Already what we do (stopped, not terminated) | — |
| Keep running but scale down the instance | Faster resume | Pays for compute all the time |

## 9a. Hibernation

`c7i-flex.large` supports EC2 hibernation. On `StopInstances(Hibernate=True)` the guest writes its
RAM to a swap file on the encrypted EBS root volume (`/swap`, 4 GB, set up by `ec2-hibinit-agent`)
and powers off; on start the kernel restores memory and processes continue where they were, so
the JVM and the loaded world are already in memory.

- Hibernation can only be enabled when an instance is launched. The game server was therefore
  imaged (AMI) and relaunched with `HibernationOptions.Configured=true`. A fresh
  `infra/deploy.py` launches it that way from the start.
- The listener stops with `Hibernate=True` when `HIBERNATE=1` and falls back to a normal stop if
  EC2 refuses (for example right after launch, before hibernation is ready).
- Billing: same as a stopped instance (EBS only); the swap file fits in the existing 20 GB volume.
- `experiment/trial.py --hibernate` puts the server to sleep with hibernation, giving the
  experiment its second condition (normal stop vs. hibernate); it also records how long the stop
  itself took (`stop_s`), since hibernating writes RAM to disk.

First check (2026-11-30, one trial each with `trial.py`, 60 s asleep, same instance):

| Condition | Stop took | T1-T0 | T2-T1 | T4-T2 (guest) | **T4-T0 total** | T3-T2 (status checks) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Normal stop | (not timed) | 0.87 s | 4.19 s | 43.55 s | **48.60 s** | 152.4 s |
| Hibernate | 21.1 s | 0.83 s | 4.21 s | 5.23 s | **10.26 s** | 182.8 s |

Hibernation cuts the guest part (OS + JVM + world load) from ~44 s to ~5 s and the player's wait
by ~80%, at the cost of a slower stop (RAM written to EBS) that nobody waits for. This normal-stop
run is slower than the 40.7 s first wake, plausibly because the new instance's volume was just
restored from a snapshot and EBS loads such blocks lazily on first read; the 10 x 2 experiment
should be run after a few wakes have warmed the volume. The server resumed healthy (19.8 TPS, no
errors, uptime continued from the earlier boot).

## 10. Relay

Once Awake, the listener is a transparent byte pipe (`relay`): two `asyncio` tasks copying
64 KiB chunks each way between the client socket and a socket to the game server's private IP.

- **PROXY protocol v2** header first (`mcproto.proxy_v2_header`). Without it the game server
  would see every player as coming from the listener's private IP, which breaks per-IP bans,
  logs and its per-IP login throttle. The listener auto-detects whether the back end expects
  the header by trying a status ping with a PROXY `LOCAL` header first, then without.
- The game server accepts PROXY headers, so anyone who could reach it directly could spoof
  their IP. The security group (only the listener may connect) is what makes trusting the
  header safe.
- `asyncio` sets `TCP_NODELAY` on its sockets, so small game packets are not delayed by Nagle's
  algorithm.

## 11. Deployment and operations

| Concern | How |
| --- | --- |
| Infrastructure as code | `infra/sleepwake_aws.py`: plain Python against one `aws(service, operation, **params)` coroutine; **idempotent** (re-running reuses existing resources), tags everything `Project=sleepwake` |
| Bootstrap | EC2 user data downloads the tarball from S3 (retries for up to 5 min, because a new instance profile takes time to work) and runs `setup.sh` |
| Build | `infra/build.py` builds `listener.tar.gz` and `gameserver.tar.gz` |
| Teardown | `infra/teardown.py --yes`: terminates instances (volumes deleted with them), releases the EIP, breaks the SG cross-references and deletes them, deletes roles, profiles, bucket, snapshots |
| Remote administration | `infra/ssm_run.py {game,listener} --cmd/--file [--wake]`: SSM `AWS-RunShellScript`, waits for output |
| Process supervision | `systemd` units with `Restart=always` (listener) / `on-failure` (game server) |
| Observability | `journalctl -u mc-listener` (decisions: wakes, refusals, transfers, stops, rejection summaries every 30 s), `wakes.csv`, `usage.json`, `state.json` (last online, cached icon) |
| Maintenance mode | `infra/maintenance.py on "message"` / `off`: the listener refuses logins (except `LOCKOUT_ALLOW`) and shows a maintenance MOTD; no restart |
| Server list while asleep | "last online 2h 5m ago" and the real server's icon (cached from its status reply while awake); "going to sleep" while stopping |
| Billing + posture audit | `infra/audit.py`: read-only. Cost by service, credits, forecast, idle billable resources in **every region**, open SG ports, IMDSv2/encryption, root MFA/keys |
| Tests | 18 `pytest` tests: the listener end-to-end against a fake EC2 and fake game server (full sleep/wake cycle, restart recovery, idle stop, limits, auth, PROXY header, HTTP) and a `moto` test of deploy + teardown |

## 12. Alternatives considered

| Option | Why not |
| --- | --- |
| Always-on instance | ~5× the monthly cost at our usage (see [cost.md](cost.md)) |
| Stop the server **process** but keep the instance (how lazymc works) | The instance keeps billing; saves nothing on EC2 |
| Lambda / API Gateway front door | No raw long-lived TCP; can't relay game traffic |
| ECS/Fargate scale-to-zero | Needs a front door anyway; Fargate storage is ephemeral, so the world would need EFS (latency, cost) |
| Network Load Balancer in front | ~$16+/month fixed (more than the listener), and can't answer the application protocol while the target is down |
| EC2 Auto Scaling (min 0 / max 1) | Fine for stateless fleets. Here the trigger is an application-level login, and the instance must keep its EBS state, so a single stopped instance is simpler |
| Spot instance for the game server | Cheaper, but can be interrupted mid-match |
