#!/bin/bash
# First-boot setup for the listener (Amazon Linux 2023, arm64).
# Run as root from the unpacked listener/ directory. Idempotent.
# Env: GAME_INSTANCE_ID (required), AWS_REGION, IDLE_MINUTES,
#      ALLOWLIST (names allowed to wake/join; blank = public), MAX_WAKES_PER_HOUR,
#      MAX_HOURS_PER_MONTH (game-server running-hour ceiling), ACCESS_BUCKET (ban list /
#      whitelist mirror), LOCKOUT_ALLOW (names that may join during maintenance), HIBERNATE
set -euxo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
: "${GAME_INSTANCE_ID:?GAME_INSTANCE_ID is required}"

dnf install -y python3 python3-boto3 python3-cryptography || { dnf install -y python3-pip && pip3 install boto3 cryptography; }

id mclistener >/dev/null 2>&1 || useradd --system --no-create-home --shell /sbin/nologin mclistener
mkdir -p /opt/mc-listener /var/lib/mc-listener
install -m 0644 "$HERE/listener.py" "$HERE/mcproto.py" "$HERE/mojang.py" "$HERE/access.py" /opt/mc-listener/
[ -f "$HERE/trial.py" ] && install -m 0755 "$HERE/trial.py" "$HERE/analyze.py" /opt/mc-listener/
if [ -f "$HERE/resource-pack.zip" ]; then install -m 0644 "$HERE/resource-pack.zip" /opt/mc-listener/; fi
chown mclistener:mclistener /var/lib/mc-listener

# Player-facing TCP tuning (this box sends every byte the players receive). BBR keeps the send
# rate up on long, slightly lossy paths (EU players) instead of halving it on each loss like CUBIC;
# fq paces packets out instead of bursting; no slow start after idle, so the burst of chunk data
# after a teleport isn't throttled as if the connection were new.
cat > /etc/sysctl.d/90-mc-latency.conf <<'SYSCTL'
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.ipv4.tcp_slow_start_after_idle = 0
SYSCTL
echo tcp_bbr > /etc/modules-load.d/tcp_bbr.conf
modprobe tcp_bbr || true
sysctl --system >/dev/null || true

cat > /etc/mc-listener.env <<ENVFILE
GAME_INSTANCE_ID=${GAME_INSTANCE_ID}
AWS_REGION=${AWS_REGION:-us-east-1}
IDLE_MINUTES=${IDLE_MINUTES:-10}
WAKE_LOG=/var/lib/mc-listener/wakes.csv
ALLOWLIST=${ALLOWLIST:-}
MAX_WAKES_PER_HOUR=${MAX_WAKES_PER_HOUR:-6}
PER_ACCOUNT_WAKES_PER_HOUR=3
VERIFY_ACCOUNTS=1
MAX_HOURS_PER_MONTH=${MAX_HOURS_PER_MONTH:-120}
PROXY_PROTOCOL=auto
USAGE_FILE=/var/lib/mc-listener/usage.json
TRANSFER_JOIN=1
ACCESS_BUCKET=${ACCESS_BUCKET:-}
LOCKOUT_ALLOW=${LOCKOUT_ALLOW:-}
HIBERNATE=${HIBERNATE:-0}
RTT_LOG=/var/lib/mc-listener/rtt.csv
ENVFILE
chgrp mclistener /etc/mc-listener.env
chmod 640 /etc/mc-listener.env

install -m 0644 "$HERE/mc-listener.service" /etc/systemd/system/mc-listener.service
systemctl daemon-reload
systemctl enable mc-listener.service
systemctl restart mc-listener.service
echo "listener setup complete"
