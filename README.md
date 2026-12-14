# Sleep/Wake Minecraft Server on AWS

A Minecraft Java server on EC2 that **stops itself when nobody is playing** and
**starts when someone tries to join**. A small always-on listener is the front
door: it speaks enough of the Minecraft protocol to show a "sleeping" message
in the server list, start the game server when a player clicks Join, and relay
traffic once the server is up.

CS 446 final project. Inspired by [lazymc](https://github.com/timvisee/lazymc)
(GPL-3.0); all code here was written from scratch. Unlike lazymc, which stops a
server *process* on a machine that keeps billing, this stops the whole EC2
instance, so compute charges stop too.

## Architecture

```
 players ──TCP 25565──▶  Elastic IP ─▶ listener (t4g.micro, always on)
                                         │  asleep: answers pings itself
                                         │  login:  ec2:StartInstances, kick "starting"
                                         │  awake:  relay bytes to private IP
                                         │  idle N min: ec2:StopInstances
                                         ▼
                         game server (c7i-flex.large, Paper)  ── 20 GiB gp3 EBS (world survives stop)
                         SG: 25565 only from the listener's SG
```

| Service | Role |
| --- | --- |
| EC2 (game server) | Runs Paper. Stopped when idle; only its disk bills while stopped. |
| EC2 (listener) | Always-on TCP front door on port 25565. |
| EBS gp3 | Keeps the world and plugins across stop/start. |
| Elastic IP | One fixed address for players, survives listener reboots. |
| Security groups | Game server accepts 25565 only from the listener's group. |
| IAM instance profiles | Listener may start/stop **only** the game server. No access keys anywhere. |
| SSM Session Manager | Shell access to both instances without SSH keys or port 22. |
| S3 (private bucket) | Holds the code tarballs the instances download on first boot. |

## Repository layout

| Path | What it is |
| --- | --- |
| `listener/listener.py` | The listener: status replies, wake sequence, relay, idle stop, T0 to T4 log |
| `listener/mcproto.py` | Minimal Minecraft protocol (VarInt, handshake, status, login disconnect, PROXY v2, transfer) |
| `listener/mojang.py` | Online-mode handshake: checks with Mojang that a player owns the account before waking |
| `listener/access.py` | Reads the game server's ban list / whitelist from S3 so banned players can't wake it |
| `listener/setup.sh`, `mc-listener.service` | First-boot install and systemd unit for the listener |
| `gameserver/setup.sh` | First-boot install: Java, latest stable Paper, server.properties, firewall, systemd |
| `gameserver/fetch_paper.py` | Downloads Paper (Fill v3 API) and optional plugins (Modrinth) |
| `gameserver/start.sh`, `minecraft.service` | JVM launch and systemd unit (SIGTERM = save and exit) |
| `gameserver/mc-cmd` | Send a console command over local RCON (`whitelist add`, `list`, ...) |
| `gameserver/publish_access.py` | Publishes bans / whitelist / ops to S3 every minute and at shutdown |
| `experiment/trial.py` | Wake-time trials: stop, wait, join as a bot, record T0 to T4 |
| `experiment/analyze.py` | p50 / p95 per stage and condition, plus raw runs |
| `experiment/results/exp1/` | Raw wake-time results (normal stop vs. hibernate, 2026-12-05) |
| `infra/sleepwake_aws.py` | All AWS resources: create (`deploy`) and delete (`teardown`) |
| `infra/deploy.py`, `infra/teardown.py` | CloudShell entry points |
| `infra/build.py` | Packs the code tarballs the instances download on first boot |
| `infra/audit.py` | Read-only billing and security audit |
| `infra/ssm_run.py`, `infra/maintenance.py` | Run commands on an instance via SSM; maintenance (lockout) mode |
| `docs/` | Technical reference: sleep/wake design, security, cost |
| `tests/` | Listener end-to-end tests (fake EC2, fake server, fake Mojang) and a moto deploy test |

## Deploy (AWS CloudShell, us-east-1)

1. Open CloudShell in **us-east-1** and get this repository there
   (`git clone <repo-url>` or upload a zip), then `cd` into it.
2. Run one of:
   ```bash
   # Public server: any genuine Minecraft account can wake it and play
   python3 infra/deploy.py --ops "YourName"
   # Private server: only these names can wake it or join (in-game whitelist too)
   python3 infra/deploy.py --ops "YourName" --allowlist "Name1,Name2,Name3"
   # optional: --mc-version 1.21.11  --afk-minutes 15  --max-hours-per-month 120
   #           --max-wakes-per-hour 6  --alert-email you@example.com --budget 25
   ```
   `--ops` makes those players operators (moderators). `--alert-email` creates a
   monthly AWS Budget with e-mail alerts.
3. It prints the **server address** (the Elastic IP). First boot takes about
   5 to 10 minutes: Java, Paper and plugins download and the world generates.
4. Add the address in Minecraft (Multiplayer → Add Server). The listener
   lets the game server keep running for up to 30 minutes after first setup,
   then normal idle rules apply.

Options: `--idle-minutes` (default 10), `--plugins` (default none: a plain
Paper server with a normal survival world; pass Modrinth slugs such as
`viaversion,viabackwards` to add plugins). Re-running `deploy.py` is safe:
existing resources are reused.

Paper's EULA: `gameserver/setup.sh` writes `eula=true`, which accepts the
[Minecraft EULA](https://www.minecraft.net/en-us/eula) on your behalf.

## Operating it

Open a shell on either instance from the EC2 console (**Connect → Session Manager**)
or `aws ssm start-session --target <instance-id>`.

| Task | Command |
| --- | --- |
| Listener log (live) | `sudo journalctl -u mc-listener -f` (on the listener) |
| Wake timings | `cat /var/lib/mc-listener/wakes.csv` (on the listener) |
| First-boot log | `sudo cat /var/log/sleepwake-setup.log` (either instance) |
| Server console log | `sudo journalctl -u minecraft -f` (on the game server) |
| Op / ban / whitelist | `sudo /opt/minecraft/mc-cmd op NAME` / `... ban NAME` / `... whitelist add NAME` |
| Monthly hours used | `cat /var/lib/mc-listener/usage.json` (seconds per month, on the listener) |
| Who is online | `sudo /opt/minecraft/mc-cmd list` |
| Change idle timeout | edit `IDLE_MINUTES` in `/etc/mc-listener.env`, then `sudo systemctl restart mc-listener` |

The game server must be running to use `mc-cmd`: join once to wake it.

### Updating the code

Re-run `python3 infra/deploy.py` (re-uploads the tarballs), then on the instance:

```bash
cd /opt/sleepwake && sudo aws s3 cp s3://sleepwake-mc-<account>/artifacts/listener.tar.gz . \
  && sudo tar xzf listener.tar.gz && sudo GAME_INSTANCE_ID=<game-id> bash listener/setup.sh
```

## Security and abuse protection

The only way in is the Minecraft protocol on TCP 25565 of the listener.

| Layer | Protection |
| --- | --- |
| Network in | Listener SG: TCP 25565 only. Game SG: TCP 25565 only from the listener SG. No SSH/22 anywhere; admin access is SSM Session Manager (IAM-authenticated). |
| Network out | Both SGs allow outbound HTTPS (443) only, plus listener → game 25565. A compromised box can't spam or scan on other ports. |
| Who can wake it | Before starting EC2 the listener performs Minecraft's online-mode handshake itself and asks Mojang's session server whether the player really owns that account (`listener/mojang.py`). Scanners and bots with made-up names get "could not verify" and nothing starts. With `ALLOWLIST` set, only those names are accepted at all. |
| Wake flooding | At most 6 wakes per hour in total and 3 per account. |
| Cost ceiling | `MAX_HOURS_PER_MONTH` (default 120 h ≈ $11 of game-server time): wakes are refused once reached; at +10 h the server is stopped even with players on. Usage is in `/var/lib/mc-listener/usage.json`. |
| AFK | `player-idle-timeout` (default 15 min) kicks idle players, so an AFK player can't keep the server billing. |
| Connection flooding | Per IP: 30 new connections/min and 8 open at once; 200 open in total. Handshake must arrive within 10 s. |
| Keeping it awake on purpose | Idle detection uses the real server's player count (Mojang-authenticated, whitelisted players only), so a bot holding a TCP socket open can't stop the auto-shutdown. |
| In game | `online-mode=true` (Mojang accounts only), whitelist enforced when `ALLOWLIST` is set, spawn protection on public servers, query off. Paper anti-xray on. |
| Plugins | None by default. Any added with `--plugins` run inside the sandbox below and can't reach the instance role. |
| Real player IPs | The listener sends a PROXY protocol v2 header so Paper sees each player's real IP (bans by IP, logs). Detected automatically; falls back to plain relay if Paper isn't expecting it. |
| On the game server | RCON accepts localhost only (nftables). The `minecraft` user can't reach instance metadata, so a bad plugin can't take the instance role. Paper runs as an unprivileged user in a systemd sandbox that can only write `/opt/minecraft`. |
| AWS permissions | Listener role: start/stop **this one instance** + describe. Both roles: read their own code from S3 + SSM. No access keys on disk. IMDSv2 required, hop limit 1. |
| Data | EBS volumes encrypted; S3 bucket private, public access blocked, HTTPS-only policy. |
| Cost | Optional AWS Budget with e-mail alerts; idle auto-stop; teardown script. |

Change the allowlist later: edit `ALLOWLIST=` in `/etc/mc-listener.env` on the
listener and `sudo systemctl restart mc-listener`, and run
`sudo /opt/minecraft/mc-cmd whitelist add NAME` on the game server.

## Billing and security audit

```bash
python3 infra/audit.py > audit.json
```

Read-only. Reports month-to-date cost by service, credits applied, forecast,
the last three months, budgets, anything in **any region** that bills while
idle (instances, unattached volumes, idle Elastic IPs, NAT gateways, load
balancers, snapshots, databases), security-group ports open to the world
other than 25565, IMDSv2 / encryption status, root MFA and root access keys.
Cost Explorer charges $0.01 per request (about 5 per run).

## Experiment: wake time

Each wake logs one row in `/var/lib/mc-listener/wakes.csv`:

| Stage | Event |
| --- | --- |
| T0 | Login reaches the listener |
| T1 | `StartInstances` returned |
| T2 | Instance state is `running` |
| T3 | EC2 status checks pass (informational; can arrive after T4) |
| T4 | Minecraft answers a status ping on the private IP (playable) |

Run trials on the listener (it has the IAM permission to stop and start):

```bash
sudo -u mclistener python3 /opt/mc-listener/trial.py --label fresh-world --runs 10 --gap 60
# change ONE thing (e.g. pre-generate a bigger world), then:
sudo -u mclistener python3 /opt/mc-listener/trial.py --label big-world --runs 10 --gap 60
python3 /opt/mc-listener/analyze.py /var/lib/mc-listener/results/*.csv
```

Each trial takes roughly 3 to 6 minutes (stop, gap, wake, status checks).

Result (2026-12-05, 10 runs each, raw data in `experiment/results/exp1/`): login to playable
was p50 48.5 s / p95 50.0 s after a normal stop and p50 9.9 s / p95 11.4 s after hibernation.
Use `--hibernate` for the hibernation condition.

## Tests

```bash
pip install pytest moto[ec2,iam,s3,sts]
python3 -m pytest -q tests
```

## Before teardown

If you made any AMIs of the instances yourself, deregister them first; `teardown.py`
deletes tagged snapshots but not images, and a snapshot backing an AMI cannot be deleted.

Save `/var/lib/mc-listener/wakes.csv` and `results/`, the listener journal,
screenshots of both instances, security groups and IAM policies, and a
Billing / Cost Explorer screenshot.

## Teardown

```bash
python3 infra/teardown.py --yes
```

Deletes everything tagged `Project=sleepwake`: both instances and their disks
(**including the world**), the Elastic IP, security groups, IAM roles and
instance profiles, and the S3 bucket. Then check the EC2 console for leftovers.

## Credits

- [lazymc](https://github.com/timvisee/lazymc): idea of a protocol-aware sleeping proxy (no code used)
- [PaperMC](https://papermc.io)
- Written with AI assistance (Claude Code); see the report's AI Use Disclosure.
