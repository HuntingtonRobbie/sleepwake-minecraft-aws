#!/usr/bin/env python3
"""Deploy everything from AWS CloudShell (or any shell with boto3 and credentials).

  python3 infra/deploy.py [--mc-version 1.21.11] [--idle-minutes 10] [--plugins viaversion,viabackwards]

Safe to re-run: existing resources are found by name and reused.
To push updated code to running instances, see README "Updating the code".
"""

import argparse
import asyncio
import json
import os
import sys

import boto3
from botocore import xform_name

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build  # noqa: E402
import sleepwake_aws as core  # noqa: E402

_clients = {}


async def aws(service: str, op: str, **params):
    client = _clients.setdefault(service, boto3.client(service, region_name=core.REGION))
    name = xform_name(op)
    return await asyncio.to_thread(getattr(client, name), **params)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mc-version", default="", help="Paper/Minecraft version; blank = latest stable")
    ap.add_argument("--plugins", default="",
                    help="comma-separated Modrinth plugin slugs; blank = plain Paper, no plugins")
    ap.add_argument("--idle-minutes", type=int, default=10)
    ap.add_argument("--allowlist", default="",
                    help="names allowed to wake/join (also the in-game whitelist); blank = public server")
    ap.add_argument("--ops", default="", help="comma-separated names to make server operators (moderators)")
    ap.add_argument("--afk-minutes", type=int, default=15, help="kick players idle this long (0 = never)")
    ap.add_argument("--max-hours-per-month", type=int, default=120,
                    help="game-server running-hour ceiling; wakes are refused beyond it")
    ap.add_argument("--max-wakes-per-hour", type=int, default=6)
    ap.add_argument("--budget", type=float, default=25.0, help="monthly budget in USD for e-mail alerts")
    ap.add_argument("--alert-email", default="", help="where budget alerts go; no budget is created without it")
    args = ap.parse_args()
    core.validate_names(args.allowlist)  # fail before creating anything
    core.validate_names(args.ops)

    bucket = await core.ensure_bucket(aws)
    s3 = boto3.client("s3", region_name=core.REGION)
    for name, path in build.build().items():
        s3.upload_file(path, bucket, f"artifacts/{name}")
        print(f"uploaded s3://{bucket}/artifacts/{name}")

    out = await core.deploy(aws, mc_version=args.mc_version, plugins=args.plugins, idle_minutes=args.idle_minutes,
                            allowlist=args.allowlist, max_wakes_per_hour=args.max_wakes_per_hour,
                            ops=args.ops, afk_minutes=args.afk_minutes,
                            max_hours_per_month=args.max_hours_per_month,
                            budget_usd=args.budget, alert_email=args.alert_email,
                            pack_sha1=build.pack_sha1())
    state = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deployed.json")
    with open(state, "w") as fh:
        json.dump(out, fh, indent=2)
    print(json.dumps(out, indent=2))
    print(f"\nFirst boot takes ~5-10 min (Java + Paper download + world generation).")
    print(f"Server address for players: {out['address']}")


if __name__ == "__main__":
    asyncio.run(main())
