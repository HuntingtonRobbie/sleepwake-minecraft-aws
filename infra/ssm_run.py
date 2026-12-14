"""Run a shell script on the listener or game server through SSM and print the output.

Avoids the quoting problems of `aws ssm send-command` by sending the script as JSON.
Uses the default boto3 credential chain (set AWS_PROFILE if you use a named profile).
Finds the instances by the Name tags deploy.py gives them; SLEEPWAKE_GAME_ID /
SLEEPWAKE_LISTENER_ID override that.

    python infra/ssm_run.py game --cmd "cd /opt/minecraft && ./mc-cmd list"
    python infra/ssm_run.py game --file myscript.sh --wake    # start the game server first if stopped
    python infra/ssm_run.py listener --cmd "journalctl -u mc-listener --no-pager | tail -20"

Waking the game server costs money and the listener stops it again after IDLE_MINUTES
with nobody online. Restarting Minecraft kicks anyone who is playing.
"""
import argparse
import os
import sys
import time

import boto3

INSTANCES = {
    "game": ("SLEEPWAKE_GAME_ID", "sleepwake-game"),
    "listener": ("SLEEPWAKE_LISTENER_ID", "sleepwake-listener"),
}


def find_instance_id(ec2, target):
    env, name = INSTANCES[target]
    if os.environ.get(env):
        return os.environ[env]
    r = ec2.describe_instances(Filters=[
        {"Name": "tag:Name", "Values": [name]}, {"Name": "tag:Project", "Values": ["sleepwake"]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}])
    ids = [i["InstanceId"] for res in r["Reservations"] for i in res["Instances"]]
    if not ids:
        sys.exit(f"no instance named {name}; run infra/deploy.py first or set {env}")
    return ids[0]


def wait_ssm_online(ssm, iid, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        info = ssm.describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [iid]}])["InstanceInformationList"]
        if info and info[0]["PingStatus"] == "Online":
            return
        time.sleep(5)
    sys.exit(f"{iid}: SSM agent not online after {timeout}s")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", choices=sorted(INSTANCES), help="which instance")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--cmd", help="shell command(s) to run")
    src.add_argument("--file", help="local bash script to run")
    ap.add_argument("--wake", action="store_true", help="start the instance if it is stopped")
    ap.add_argument("--comment", default="ssm_run.py")
    ap.add_argument("--timeout", type=int, default=900, help="seconds to wait for the command")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    a = ap.parse_args()

    script = a.cmd if a.cmd else open(a.file, encoding="utf-8").read()
    ec2 = boto3.client("ec2", region_name=a.region)
    iid = find_instance_id(ec2, a.target)
    ssm = boto3.client("ssm", region_name=a.region)

    state = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]["State"]["Name"]
    if state != "running":
        if not a.wake:
            sys.exit(f"{a.target} ({iid}) is {state}; pass --wake to start it.")
        print(f"starting {a.target} ({iid}) from {state} ...", file=sys.stderr)
        if state == "stopped":
            ec2.start_instances(InstanceIds=[iid])
        ec2.get_waiter("instance_running").wait(InstanceIds=[iid])
    wait_ssm_online(ssm, iid)

    cid = ssm.send_command(InstanceIds=[iid], DocumentName="AWS-RunShellScript",
                           Comment=a.comment[:100], TimeoutSeconds=max(30, a.timeout),
                           Parameters={"commands": [script],
                                       "executionTimeout": [str(a.timeout)]})["Command"]["CommandId"]
    print(f"command {cid} on {a.target}", file=sys.stderr)
    end = time.time() + a.timeout + 60
    while True:
        time.sleep(3)
        try:
            inv = ssm.get_command_invocation(CommandId=cid, InstanceId=iid)
        except ssm.exceptions.InvocationDoesNotExist:
            continue
        if inv["Status"] not in ("Pending", "InProgress", "Delayed"):
            break
        if time.time() > end:
            sys.exit(f"timed out waiting for {cid}")
    sys.stdout.write(inv["StandardOutputContent"])
    if inv["StandardErrorContent"]:
        sys.stderr.write(inv["StandardErrorContent"])
    print(f"[{inv['Status']}, exit {inv['ResponseCode']}]", file=sys.stderr)
    sys.exit(0 if inv["Status"] == "Success" else 1)


if __name__ == "__main__":
    main()
