#!/usr/bin/env python3
"""Publish the game server's ban list and whitelist to S3 for the listener.

While the game server is asleep, the listener decides who may wake it. This copies what it
needs (banned players and IPs, whitelist, ops, and whether the whitelist is enforced) into one
small JSON object, s3://$BUCKET/state/access.json, and uploads it only when it changed.

Runs as root (the minecraft user can't reach instance metadata, so it has no AWS credentials):
every minute from sleepwake-publish-access.timer, and once more when the server stops
(ExecStopPost in minecraft.service). The instance role may write only this one object.
"""

import hashlib
import json
import os
import subprocess
import sys

MC = "/opt/minecraft"
STATE = "/var/lib/sleepwake/access.sha256"
KEY = "state/access.json"


def load(name):
    try:
        with open(os.path.join(MC, name)) as fh:
            return json.load(fh)
    except Exception:
        return []


def props():
    out = {}
    try:
        with open(os.path.join(MC, "server.properties")) as fh:
            for line in fh:
                if "=" in line and not line.startswith("#"):
                    k, v = line.rstrip("\n").split("=", 1)
                    out[k] = v
    except OSError:
        pass
    return out


def env_bucket():
    bucket = os.environ.get("BUCKET", "")
    if not bucket and os.path.exists("/etc/sleepwake.env"):
        for line in open("/etc/sleepwake.env"):
            if line.startswith("BUCKET="):
                bucket = line.split("=", 1)[1].strip()
    return bucket


def main():
    bucket = env_bucket()
    if not bucket:
        print("no BUCKET configured; nothing to publish")
        return 0
    p = props()
    keep = ("uuid", "name", "ip", "expires", "reason")
    data = {
        "whitelist_enforced": p.get("white-list") == "true" and p.get("enforce-whitelist", "false") == "true",
        "whitelist": [{k: e[k] for k in keep if k in e} for e in load("whitelist.json")],
        "ops": [{k: e[k] for k in keep if k in e} for e in load("ops.json")],
        "banned_players": [{k: e[k] for k in keep if k in e} for e in load("banned-players.json")],
        "banned_ips": [{k: e[k] for k in keep if k in e} for e in load("banned-ips.json")],
    }
    body = json.dumps(data, sort_keys=True).encode()
    digest = hashlib.sha256(body).hexdigest()
    try:
        if open(STATE).read().strip() == digest and "--force" not in sys.argv:
            return 0
    except OSError:
        pass
    subprocess.run(["aws", "s3", "cp", "-", f"s3://{bucket}/{KEY}", "--content-type", "application/json",
                    "--only-show-errors"], input=body, check=True)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as fh:
        fh.write(digest)
    print(f"published access list: {len(data['banned_players'])} banned players, "
          f"{len(data['banned_ips'])} banned IPs, whitelist {'on' if data['whitelist_enforced'] else 'off'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
