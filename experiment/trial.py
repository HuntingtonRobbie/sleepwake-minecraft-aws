#!/usr/bin/env python3
"""Wake-time trials. Run ON THE LISTENER (it has the IAM role to stop/start).

Each trial:
  1. stop the game server (if running) and wait until it is "stopped"
  2. wait --gap seconds (kept the same for every trial)
  3. open a login connection to the listener as "trialN", exactly like a player
  4. wait for the listener to log the wake row (T0..T4) and copy it, with the label

Example:
  sudo -u mclistener python3 /opt/mc-listener/trial.py --label fresh-world --runs 10
  sudo -u mclistener python3 /opt/mc-listener/trial.py --label hibernate --runs 10 --hibernate
Results: /var/lib/mc-listener/results/<label>.csv
"""

import argparse
import asyncio
import csv
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcproto as mc  # noqa: E402


def read_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def wait_state(ec2, iid, want, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = ec2.describe_instances(InstanceIds=[iid])
        state = r["Reservations"][0]["Instances"][0]["State"]["Name"]
        if state == want:
            return
        time.sleep(5)
    raise SystemExit(f"timed out waiting for {want}")


def load_env_file(path="/etc/mc-listener.env"):
    """Pick up GAME_INSTANCE_ID etc. from the listener's config when not already set."""
    if os.path.exists(path):
        for line in open(path):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)


def main():
    import boto3

    load_env_file()

    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="condition name, e.g. fresh-world")
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--gap", type=int, default=60, help="seconds to stay stopped before each wake")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=25565)
    ap.add_argument("--wake-log", default=os.environ.get("WAKE_LOG", "/var/lib/mc-listener/wakes.csv"))
    ap.add_argument("--out-dir", default="/var/lib/mc-listener/results")
    ap.add_argument("--instance-id", default=os.environ.get("GAME_INSTANCE_ID"))
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--hibernate", action="store_true",
                    help="put the server to sleep with EC2 hibernation (RAM saved to EBS) instead of a normal stop")
    args = ap.parse_args()
    if not args.instance_id:
        raise SystemExit("set GAME_INSTANCE_ID or pass --instance-id (see /etc/mc-listener.env)")

    ec2 = boto3.client("ec2", region_name=args.region)
    os.makedirs(args.out_dir, exist_ok=True)
    out = os.path.join(args.out_dir, f"{args.label}.csv")

    for run in range(1, args.runs + 1):
        print(f"--- {args.label} run {run}/{args.runs}")
        state = ec2.describe_instances(InstanceIds=[args.instance_id])["Reservations"][0]["Instances"][0]["State"]["Name"]
        stop_s = ""
        if state in ("running", "pending"):
            if state == "pending":
                wait_state(ec2, args.instance_id, "running")
            if args.hibernate:
                time.sleep(30)  # let the server settle after the previous wake before saving its memory
            t_stop = time.time()
            ec2.stop_instances(InstanceIds=[args.instance_id], **({"Hibernate": True} if args.hibernate else {}))
            wait_state(ec2, args.instance_id, "stopped")
            stop_s = f"{time.time() - t_stop:.1f}"
        wait_state(ec2, args.instance_id, "stopped")
        print(f"stopped; waiting {args.gap}s")
        time.sleep(args.gap)

        before = len(read_rows(args.wake_log))
        pid, text = asyncio.run(mc.login_attempt(args.host, args.port, f"trial{run}"))
        print(f"listener replied: {text}")

        deadline = time.time() + 1800
        while len(read_rows(args.wake_log)) <= before:
            if time.time() > deadline:
                raise SystemExit("no wake row logged within 30 min")
            time.sleep(5)
        row = read_rows(args.wake_log)[-1]
        row = {"label": args.label, "run": run, "gap_s": args.gap,
               "stop_mode": "hibernate" if args.hibernate else "stop", "stop_s": stop_s, **row}
        new = not os.path.exists(out)
        with open(out, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)
        print(f"total {row['total_t4_t0']}s  (T1-T0 {row['d_t1_t0']}, T2-T1 {row['d_t2_t1']}, "
              f"T3-T2 {row['d_t3_t2']}, T4-T2 {row['d_t4_t2']})  result={row['result']}")

    print(f"done; results in {out}. Analyze with: python3 analyze.py {args.out_dir}/*.csv")


if __name__ == "__main__":
    main()
