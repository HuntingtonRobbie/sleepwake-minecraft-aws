# Security

## 1. What is being protected

| Asset | Why it matters |
| --- | --- |
| **The AWS bill** | A public endpoint that can start paid compute is a *denial-of-wallet* target. This is the main risk specific to this design |
| AWS account and credentials | Instance roles can call AWS APIs; leaked credentials could be used beyond this project |
| The instances | Could be abused for spam, scanning or crypto-mining if compromised |
| Game data (world, player data on EBS) | Griefing, loss, tampering |
| Players | Their IP addresses (seen by the server), their accounts (never handled: we see only a Mojang yes/no and public profile) |
| Availability | Players should be able to wake and play |

## 2. Threat model

Trust boundaries: the internet → listener (public, port 25565 only) → game server (private
traffic from the listener only) → AWS APIs (through IAM roles) → third-party services (Mojang
session server, PaperMC/Modrinth downloads, all over HTTPS).

| # | Threat | Attacker | Controls (section) | Residual risk |
| --- | --- | --- | --- | --- |
| T1 | Wake the server repeatedly to run up the bill | Anyone on the internet, including banned players | Authenticate before wake (4.1), ban list / whitelist mirror (4.6), wake rate limits (4.2), monthly hour cap (4.3), idle stop counts only authenticated players (4.4), AFK kick, budgets | Bounded: ≤ 130 game-server hours/month (≈ $11.7, see [cost.md](cost.md)) |
| T2 | Keep the server awake with idle bots | Anyone | Idle detection uses the server's authenticated player count, not TCP sockets (4.4); AFK kick after 15 min; hard cap | Someone with a real account could play to the cap |
| T3 | Connection floods, slowloris, scanner noise | Anyone | Per-IP and global connection limits, handshake timeouts (4.5); AWS Shield Standard (automatic L3/L4) | Volumetric DDoS could make the listener unreachable; it can't make it start the game server |
| T4 | Direct access to the game server, bypassing the listener | Anyone | Game SG only accepts 25565 from the listener SG (3.1) | — |
| T5 | Spoofed player IPs via the PROXY header | Anyone | Only the listener can reach the game server (3.1), so only it can send the header | — |
| T6 | Admin access via SSH / brute force | Anyone | No SSH, no port 22, no key pairs; admin via SSM Session Manager with IAM auth (3.3) | — |
| T7 | Compromised game server / malicious plugin steals AWS credentials | Supply chain (third-party plugins) | Game role can only read the artifacts prefix + SSM core (3.2); the `minecraft` Unix user can't reach instance metadata (5.2); IMDSv2 with hop limit 1 (5.1); systemd sandbox (5.3) | A process running as root could still read the role (which can do very little) |
| T8 | Compromised instance used for spam/scans/C2 | Any of the above | Egress limited to TCP 443 (+ listener → game 25565) (3.1) | HTTPS to anywhere is still allowed |
| T9 | Listener role misused to control other resources | Compromised listener | Start/Stop allowed on **one instance ARN** only (3.2) | Can stop/start the game server (its job) and describe EC2 |
| T10 | Data exposure at rest / in transit to S3 | Account-level misconfig | EBS encryption (default on), S3 Block Public Access (account + bucket), HTTPS-only bucket policy (6) | — |
| T11 | Griefing / cheating in game | Players | Mojang online mode, optional whitelist, block logging with rollback, anticheat (7) | Game moderation is ongoing |
| T12 | Unnoticed cost or config drift | Owner error | `infra/audit.py`, budgets, tags, teardown script (8) | Budgets alert, they don't stop spend; the hour cap does |

## 3. Network and identity

### 3.1 Security groups (verified live 2026-11-29)

| Group | Inbound | Outbound |
| --- | --- | --- |
| `sleepwake-listener-sg` (`sg-0f67…47f9`) | TCP 25565 from `0.0.0.0/0` | TCP 443 to `0.0.0.0/0`; TCP 25565 to `sleepwake-game-sg` |
| `sleepwake-game-sg` (`sg-0892…9101`) | TCP 25565 **from `sleepwake-listener-sg` only** | TCP 443 to `0.0.0.0/0` |

- **SG-to-SG reference** instead of an IP range: the rule follows the listener even if its
  private IP changes, and nothing else in the VPC qualifies.
- **Default allow-all egress is removed** (`set_egress` revokes AWS's default rule). HTTPS is
  what the instances need (AWS APIs, SSM, S3, Mojang, software downloads). Amazon DNS, NTP and
  instance metadata aren't filtered by security groups, so they keep working.
- No IPv6 rules and no other ports. `infra/audit.py` flags any world-open port other than 25565.
- The game server has a public IPv4 address **for outbound downloads only**. Inbound is still
  only from the listener SG. See section 9 for the trade-off against a NAT gateway or VPC
  endpoints.

### 3.2 IAM (least privilege; verified live)

**Listener role** (`sleepwake-listener-role`):

```json
{ "Sid": "StartStopGameServerOnly", "Effect": "Allow",
  "Action": ["ec2:StartInstances", "ec2:StopInstances"],
  "Resource": "arn:aws:ec2:us-east-1:<account>:instance/<game-instance-id>" },
{ "Sid": "ReadInstanceState", "Effect": "Allow",
  "Action": ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"], "Resource": "*" }
```

plus `s3:GetObject` on `arn:aws:s3:::sleepwake-mc-<account>/artifacts/*` and the AWS-managed
`AmazonSSMManagedInstanceCore`. The `Describe*` calls don't support resource-level permissions,
hence `*`; they are read-only.

**Game server role** (`sleepwake-game-role`): `s3:GetObject` on `artifacts/*`,
`AmazonSSMManagedInstanceCore`, and `s3:PutObject` on **one object**,
`state/access.json` (its ban list / whitelist for the listener, section 4.6). It can't call EC2 at
all, can't list the bucket and can't overwrite the code artifacts.

**Listener** additionally: `s3:GetObject` on that same object only.

- **No long-lived credentials on either instance.** Both get short-lived STS credentials
  through their instance profile.
- Trust policy: only `ec2.amazonaws.com` may assume the roles.
- The policy is generated per deployment with the real instance ID (`listener_policy()` in
  `infra/sleepwake_aws.py`), not hand-edited.

### 3.3 Administration without SSH

- No key pairs are attached and port 22 is closed in both security groups.
- Shell access and remote commands go through **SSM Session Manager / Run Command**. They are
  authenticated and authorized by IAM, logged in CloudTrail, and need no inbound port (the SSM
  agent dials out over 443).
- Operator sign-in uses `aws login` (short-lived session credentials for an IAM user) rather
  than stored access keys.

## 4. Application-layer abuse controls (the listener)

All in `listener/listener.py` unless noted. Defaults come from `/etc/mc-listener.env`
(live values: `VERIFY_ACCOUNTS=1`, `MAX_WAKES_PER_HOUR=6`, `PER_ACCOUNT_WAKES_PER_HOUR=3`,
`MAX_HOURS_PER_MONTH=120`, `IDLE_MINUTES=10`, `ALLOWLIST` empty, i.e. a public server).

### 4.1 Authenticate before spending money

Before any `StartInstances`, the listener runs the game's online-mode handshake and asks
Mojang's session server whether this client really owns the account (`listener/mojang.py`;
sequence diagram in [sleep-wake.md](sleep-wake.md#5-authenticate-before-scaling-up)).

- Made-up names, scanners and bots that don't hold a real, paid account get "could not
  verify" and **nothing starts**.
- Fails closed: if Mojang can't be reached, no wake.
- Clients older than protocol 761 (game version 1.19.3) are told to upgrade rather than
  handled with a weaker path.
- Every disconnect sent after encryption starts is itself encrypted, as the protocol requires.
- Optional `ALLOWLIST`: when set, only listed names can wake the server or be relayed at all.

### 4.2 Wake rate limits

| Limit | Value | Window |
| --- | --- | --- |
| Wakes, all accounts | 6 | rolling hour |
| Wakes per verified account (by UUID) | 3 | rolling hour |

Sliding windows are kept as deques of timestamps. Refusals are explained to the player and
counted in the log.

### 4.3 Monthly ceiling on running hours

`MAX_HOURS_PER_MONTH=120`: wakes are refused once the month's running time reaches 120 h.
At 120 + `HARD_OVER_HOURS` (10) = 130 h the instance is **stopped even with players online**.
Running time is accounted every 30 s from EC2's own state and persisted across restarts.
This is the control that turns the bill from unbounded into bounded. Budgets only alert.

### 4.4 Idle stop that can't be gamed

Idle detection uses the player count the **game server** reports. It counts only players who
completed Mojang authentication (and the whitelist, if any). A bot holding a TCP connection
open through the relay doesn't count, so it can't keep the instance running. Players idle in
game are kicked after 15 minutes (`player-idle-timeout`).

### 4.5 Connection-level limits

| Limit | Value |
| --- | --- |
| New connections per IP | 30 per minute |
| Open connections per IP | 8 |
| Open connections total | 200 |
| Time to send the first bytes / handshake | 10 s each; login start 5 s; encryption response 15 s |

Rejected connections are closed before any parsing. Per-IP history is pruned every 30 s so
scanners can't grow memory without bound, and rejections are logged as one summary line per
30 s instead of one line each. That way a flood doesn't also become a log-volume problem.

### 4.6 Banned players can't wake the server (S3-mirrored ban list)

While the game server sleeps, the listener can't ask it who is banned. The game server publishes
its lists (`banned-players.json`, `banned-ips.json`, `whitelist.json`, `ops.json` and whether the
whitelist is enforced) as one JSON object to `s3://<bucket>/state/access.json`: every minute while
it runs (systemd timer) and once more at shutdown (`ExecStopPost`), only when the content changed
(`gameserver/publish_access.py`). It runs as root because the game process's user is blocked from
instance metadata (5.2) and so has no AWS credentials.

The listener reads the object every 60 s with `If-None-Match` (ETag; unchanged = 304, near-free),
keeps a copy on disk for when S3 is unreachable, and before any wake refuses: banned IPs (before
the Mojang check), banned players by UUID (after it, with the ban reason), expired bans excepted,
and non-whitelisted players when the whitelist is enforced (ops bypass it, as in vanilla). This
pattern, S3 as a small shared-state channel between two instances with one-object IAM grants,
avoids opening RCON or any port between them.

### 4.7 Maintenance mode

`infra/maintenance.py on "message"` creates `/var/lib/mc-listener/lockout` over SSM; while it
exists every login is refused with that message (names in `LOCKOUT_ALLOW` excepted) and the server
list shows a maintenance MOTD, so nobody wakes the server during an update.

### 4.8 Input handling

- The protocol parser (`listener/mcproto.py`) caps VarInts at 5 bytes and packets at 2 MiB, checks string lengths, and raises
  `ProtocolError` on malformed input. All parsing is wrapped so a bad client only ends its own
  connection.
- The HTTP side serves exactly one file by exact name (no path handling, no directory access)
  and answers anything else with 404.
- Deployment parameters that end up in shell (user data) are validated with strict regexes,
  e.g. player names must match `[A-Za-z0-9_]{3,16}` (`validate_names`), so they can't inject
  commands into the bootstrap script.

## 5. Host hardening

### 5.1 Instance metadata

- **IMDSv2 required** (`HttpTokens=required`) with **hop limit 1** on both instances (verified
  live). Session-token metadata access blocks the classic SSRF credential theft, and hop
  limit 1 stops containers or forwarded requests from reaching it.

### 5.2 Host firewall on the game server (nftables, defense in depth)

From `gameserver/setup.sh`:

```
iif "lo" accept
tcp dport 25575 drop                                  # RCON: localhost only
meta skuid <minecraft uid> ip daddr 169.254.169.254 reject   # game process can't reach IMDS
```

The second rule means the game server process and its plugins (third-party code) **can't
obtain the instance role's credentials at all**, even though the role is already minimal.

### 5.3 Process isolation

| Service | User | systemd sandbox |
| --- | --- | --- |
| `mc-listener` | `mclistener` (system user, no shell, no home) | `NoNewPrivileges`, `ProtectSystem=strict` (read-only OS), writes only `/var/lib/mc-listener`, `PrivateTmp`. Port 25565 is unprivileged, so no root needed |
| `minecraft` | `minecraft` (system user, no shell) | `NoNewPrivileges`, `ProtectSystem=strict`, writes only `/opt/minecraft`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`, `ProtectKernelTunables/Modules`, `ProtectControlGroups`, `RestrictSUIDSGID`, `LockPersonality` |

- `/etc/mc-listener.env` is mode 640 (root + the service group).
- `server.properties` (holds the random 24-character RCON password) is mode 600. RCON is
  reachable from localhost only.
- Clean shutdown: SIGTERM → the world is saved before the OS stops (no corruption on stop).

## 6. Data protection

| Control | State (verified 2026-11-29) |
| --- | --- |
| EBS encryption by default (account, us-east-1) | On |
| Both volumes encrypted | Yes (`Encrypted=true` at launch, gp3) |
| S3 Block Public Access, account level | All four settings on |
| S3 Block Public Access, bucket level | All four on (set by deploy) |
| Bucket policy | Deny `s3:*` when `aws:SecureTransport` is false (HTTPS only) |
| Instance → S3 access | `GetObject` on `artifacts/*` only |
| Player data | No passwords or tokens ever reach us; the listener sees a Mojang yes/no and the public profile (UUID, name). Real player IPs are passed to the game server (PROXY v2) for moderation, inside the VPC |

## 7. In-game controls (briefly)

Online mode (Mojang accounts only), `enforce-secure-profile`, query disabled, optional whitelist
mirrored from the listener allowlist, anti-xray. These matter to the community more than to the cloud design.

## 8. Cost governance (security of the bill)

| Control | Type |
| --- | --- |
| Authenticated wakes + rate limits + monthly hour cap + hard stop | **Preventive** (in the listener) |
| Idle stop after 10 min, AFK kick | Preventive |
| Two AWS Budgets ($5/month each) with e-mail alerts | Detective |
| `infra/audit.py`: billable idle resources in **every region**, open ports, IMDSv2, encryption, root MFA/keys | Detective (run on demand) |
| Every resource tagged `Project=sleepwake`, `Course=CS446` | Attribution |
| `infra/teardown.py` removes everything | Corrective |

## 9. Known gaps and trade-offs (honest list)

| Gap | Why it is the way it is | Possible fix |
| --- | --- | --- |
| No CloudTrail **trail** configured; only the default 90-day Event history | Event history covers management events (enough to investigate so far) | Create a trail to S3 (first copy of management events has no CloudTrail charge; S3 storage applies) |
| Two IAM users still have long-term access keys | Created earlier in the course | Delete them; keep using `aws login` (short-lived) |
| Root account sign-in currently needs MFA recovery | MFA codes failed on 2026-11-29; CloudTrail showed no MFA changes and the failures came from the owner's IP | Recover through AWS's alternative-factor flow; keep root unused day to day |
| Game server has a public IPv4 for egress | NAT gateway costs ~$32/month + data; interface VPC endpoints ~$7/month each | Accept, or move to a private subnet with a NAT gateway / endpoints if budget allows |
| Egress allows 443 to any address | Needed for Mojang, downloads, AWS APIs | DNS-filtering proxy or AWS Network Firewall (cost) |
| Third-party plugins downloaded without hash pinning | Fetched over HTTPS from Modrinth/PaperMC at first boot | Pin versions + SHA-256 in `fetch_paper.py` |
| Optional resource pack served over plain HTTP | The server tells clients the pack's SHA-1 and clients check it, so tampering in transit is detected; the content is public anyway | Host on HTTPS (S3 + CloudFront) |
| 1024-bit RSA in the login handshake | Fixed by the game protocol; regenerated at every listener start; protects only the session key exchange | — (protocol constraint) |
| Listener is a single instance in one AZ | It's the cheap always-on part; if it dies, systemd restarts the process. An instance failure needs manual action | CloudWatch alarm with the EC2 `recover` action; or an Auto Scaling group of 1 with EIP re-association at boot |
| Waking depends on Mojang's session server | Required to verify accounts without our own identity system | Fail-closed by design; `VERIFY_ACCOUNTS=0` + allowlist is the fallback |
| DDoS beyond Shield Standard | Shield Advanced is $3000/month | Accept: an attack can deny service, not cost |
| Cloudflare DNS API token stored in a Windows user environment variable on the owner's PC | Local tooling (`infra/cloudflare_dns.py`) | Scope is DNS edit for one zone; rotate if the PC is shared |
| A new ban reaches the listener within ~1-2 minutes, not instantly | Publish every 60 s + listener refresh every 60 s; the game server enforces bans itself immediately while awake | Shorter intervals (S3 requests are fractions of a cent) |
| The transfer join was tested against our own protocol implementation, not yet with a real game client | Packet layouts verified against the 26.3 source; real clients must be tried | First real join will confirm; set `TRANSFER_JOIN=0` to fall back to the rejoin message |

## 10. Test coverage of security behavior

`tests/test_listener.py` runs the real listener against a fake EC2 and a fake game server:

| Test | Shows |
| --- | --- |
| `test_fake_account_cannot_wake` | A login without a valid Mojang session never calls `StartInstances` |
| `test_genuine_account_wakes_server` | The full encrypted handshake works and a verified account wakes the server |
| `test_old_client_told_to_upgrade` | Pre-1.19.3 clients are refused cleanly |
| `test_unlisted_name_cannot_wake`, `test_unlisted_name_not_relayed_when_awake` | Allowlist enforced asleep and awake |
| `test_wake_rate_limit`, `test_per_account_and_monthly_caps` | Global, per-account and monthly limits |
| `test_per_ip_connection_rate_limit` | Connection flooding is cut off per IP |
| `test_idle_bot_connection_does_not_keep_server_awake` | A held-open socket doesn't block the idle stop |
| `test_relay_sends_proxy_header_when_backend_expects_it`, `test_proxy_v2_header_layout` | Correct PROXY v2 header bytes and auto-detection |
| `test_resource_pack_served_over_http_on_game_port` | HTTP path serves exactly one file |
| `tests/test_infra.py::test_deploy_then_teardown` | Deploy creates and teardown removes all resources (`moto`) |

`tests/test_lazymc_features.py` adds: transfer join end to end (held with keep-alives, then
transferred; 26.3 and 1.21.1 layouts; two players on one wake; failed wake disconnects; unsupported
versions get the rejoin message), banned players / IPs / whitelist refused before any wake (ops
bypass), maintenance mode, the sleeping MOTD and cached icon, and the hibernate fallback.

Run them with `python -m pytest -q tests`.
