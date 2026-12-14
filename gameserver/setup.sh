#!/bin/bash
# First-boot setup for the game server (Amazon Linux 2023, x86_64).
# Run as root from the unpacked gameserver/ directory. Idempotent.
# Env: MC_VERSION (blank = latest stable Paper), PLUGINS (comma list of Modrinth slugs),
#      MOTD, VIEW_DISTANCE, MAX_PLAYERS, AFK_MINUTES (kick idle players),
#      ALLOWLIST (names -> whitelist; blank = public server), OPS (names to make operator),
#      PACK_URL + PACK_SHA1 (optional server resource pack, served by the listener),
#      BUCKET (artifact bucket; the ban list / whitelist is published to state/access.json there)
set -euxo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
MC=/opt/minecraft

# Java: recent Paper needs Java 25; fall back to 21 for older versions.
dnf install -y java-25-amazon-corretto-headless || dnf install -y java-21-amazon-corretto-headless
dnf install -y nftables

id minecraft >/dev/null 2>&1 || useradd --system --home-dir "$MC" --create-home --shell /sbin/nologin minecraft
mkdir -p "$MC"
install -m 0755 "$HERE/start.sh" "$HERE/mc-cmd" "$HERE/fetch_paper.py" "$HERE/init-commands.sh" "$HERE/publish_access.py" "$MC/"

if [ ! -f "$MC/server.jar" ]; then
  python3 "$MC/fetch_paper.py" "$MC" "${MC_VERSION:-}" --plugins="${PLUGINS:-}"
fi
# No plugin usage telemetry (bStats), in case any plugins are installed.
mkdir -p "$MC/plugins/bStats"
[ -f "$MC/plugins/bStats/config.yml" ] || printf 'enabled: false\nlogFailedRequests: false\nlogSentData: false\nlogResponseStatusText: false\n' > "$MC/plugins/bStats/config.yml"

echo "eula=true" > "$MC/eula.txt"
# Optional server list icon (64x64 PNG); the listener caches it to show while asleep.
if [ -f "$HERE/server-icon.png" ] && [ ! -f "$MC/server-icon.png" ]; then
  install -m 0644 "$HERE/server-icon.png" "$MC/server-icon.png"
fi

if [ -n "${ALLOWLIST:-}" ]; then WL=true; SPAWN=0; else WL=false; SPAWN=16; fi
if [ ! -f "$MC/server.properties" ]; then
  RCON_PW=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
  cat > "$MC/server.properties" <<PROPS
motd=${MOTD:-Sleep/Wake Minecraft on AWS}
max-players=${MAX_PLAYERS:-10}
view-distance=${VIEW_DISTANCE:-8}
simulation-distance=5
sync-chunk-writes=false
network-compression-threshold=256
online-mode=true
difficulty=normal
spawn-protection=${SPAWN}
white-list=${WL}
enforce-whitelist=${WL}
player-idle-timeout=${AFK_MINUTES:-15}
enforce-secure-profile=true
enable-query=false
enable-rcon=true
rcon.port=25575
rcon.password=${RCON_PW}
enable-status=true
PROPS
fi
# The listener holds players while the server boots, then transfers them in (1.20.5+ clients).
if grep -q '^accepts-transfers=' "$MC/server.properties"; then
  sed -i 's/^accepts-transfers=.*/accepts-transfers=true/' "$MC/server.properties"
else
  echo 'accepts-transfers=true' >> "$MC/server.properties"
fi
# Optional server resource pack (only if resourcepack/ was bundled; served by the listener).
# Re-applied on every setup run so a new pack hash takes effect.
if [ -n "${PACK_URL:-}" ]; then
  sed -i '/^resource-pack=/d;/^resource-pack-sha1=/d;/^require-resource-pack=/d' "$MC/server.properties"
  cat >> "$MC/server.properties" <<PACK
resource-pack=${PACK_URL}
resource-pack-sha1=${PACK_SHA1:-}
require-resource-pack=false
PACK
fi

# All players arrive from the listener's IP, so Bukkit's per-IP login throttle
# (default 4 s) would reject a second player joining right after the first.
if [ ! -f "$MC/bukkit.yml" ]; then
  printf 'settings:\n  connection-throttle: -1\n' > "$MC/bukkit.yml"
fi

# Paper settings (Paper fills in every other key on first start):
#  - proxy-protocol: the listener sends each player's real IP, so bans, logs and
#    plugins see real addresses instead of the listener's
#  - anti-xray: hides ores from x-ray clients/resource packs
mkdir -p "$MC/config"
if [ ! -f "$MC/config/paper-global.yml" ]; then
  printf 'proxies:\n  proxy-protocol: true\n' > "$MC/config/paper-global.yml"
fi
if [ ! -f "$MC/config/paper-world-defaults.yml" ]; then
  printf 'anticheat:\n  anti-xray:\n    enabled: true\n    engine-mode: 1\n' > "$MC/config/paper-world-defaults.yml"
fi

# One-time console commands (op / whitelist), run over RCON once the server is up.
if [ ! -f "$MC/init-commands.done" ]; then
  : > "$MC/init-commands.txt"
  for n in $(echo "${OPS:-}" | tr ',' ' '); do echo "op $n" >> "$MC/init-commands.txt"; done
  for n in $(echo "${ALLOWLIST:-}" | tr ',' ' '); do echo "whitelist add $n" >> "$MC/init-commands.txt"; done
  [ -s "$MC/init-commands.txt" ] || rm -f "$MC/init-commands.txt"
fi

# Host firewall (defense in depth behind the security group):
#  - RCON (25575) reachable from localhost only
#  - the minecraft user (server + plugins) cannot reach instance metadata, so a
#    malicious plugin cannot take the instance role's credentials
MC_UID=$(id -u minecraft)
mkdir -p /etc/nftables
cat > /etc/nftables/sleepwake.nft <<NFT
table inet sleepwake {
  chain input {
    type filter hook input priority 0; policy accept;
    iif "lo" accept
    tcp dport 25575 drop
  }
  chain output {
    type filter hook output priority 0; policy accept;
    meta skuid ${MC_UID} ip daddr 169.254.169.254 reject
  }
}
NFT
touch /etc/sysconfig/nftables.conf
grep -q sleepwake.nft /etc/sysconfig/nftables.conf || echo 'include "/etc/nftables/sleepwake.nft"' >> /etc/sysconfig/nftables.conf
systemctl enable nftables
systemctl restart nftables

chown -R minecraft:minecraft "$MC"
chmod 600 "$MC/server.properties"

install -m 0644 "$HERE/minecraft.service" /etc/systemd/system/minecraft.service
# Ban list / whitelist -> S3 for the listener, every minute and at shutdown.
echo "BUCKET=${BUCKET:-}" > /etc/sleepwake.env
install -m 0644 "$HERE/sleepwake-publish-access.service" "$HERE/sleepwake-publish-access.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now minecraft.service
systemctl enable --now sleepwake-publish-access.timer
echo "game server setup complete"
