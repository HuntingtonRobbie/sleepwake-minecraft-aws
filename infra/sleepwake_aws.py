"""Create / destroy every AWS resource for the sleep/wake Minecraft server.

The core is written against one async function, aws(service, operation, **params),
so the same code runs in CloudShell (deploy.py / teardown.py wrap boto3) or in any
other runner that can make AWS API calls.

Resources (all tagged Project=sleepwake), us-east-1, default VPC:
  S3 bucket         sleepwake-mc-<account>         holds the code tarballs
  IAM role/profile  sleepwake-game-role             SSM access + read artifacts
  IAM role/profile  sleepwake-listener-role         + start/stop the game server only
  Security groups   sleepwake-listener-sg           25565 from anywhere
                    sleepwake-game-sg               25565 only from the listener SG
  EC2               sleepwake-game     c7i-flex.large x86_64, 20 GiB gp3, hibernation enabled
                    sleepwake-listener t4g.micro arm64, 8 GiB gp3
  Elastic IP        sleepwake-listener-eip          the one address players use
"""

from __future__ import annotations

import asyncio
import json
import re

REGION = "us-east-1"
PROJECT = "sleepwake"
TAGS = [
    {"Key": "Project", "Value": PROJECT},
    {"Key": "Course", "Value": "CS446"},
    {"Key": "Owner", "Value": "huntington"},
]
GAME_TYPE = "c7i-flex.large"
LISTENER_TYPE = "t4g.micro"
AMI_X86 = "resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
AMI_ARM = "resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
TRUST = json.dumps({
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}],
})
SSM_POLICY = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"


def err_code(exc: Exception) -> str:
    resp = getattr(exc, "response", None) or {}
    return resp.get("Error", {}).get("Code", "") or str(exc)


def tag_spec(resource: str, name: str) -> list:
    return [{"ResourceType": resource, "Tags": TAGS + [{"Key": "Name", "Value": name}]}]


def bucket_name(account: str) -> str:
    return f"sleepwake-mc-{account}"


def listener_policy(account: str, instance_id: str) -> str:
    return json.dumps({
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "StartStopGameServerOnly", "Effect": "Allow",
             "Action": ["ec2:StartInstances", "ec2:StopInstances"],
             "Resource": f"arn:aws:ec2:{REGION}:{account}:instance/{instance_id}"},
            # Describe* calls do not support resource-level permissions.
            {"Sid": "ReadInstanceState", "Effect": "Allow",
             "Action": ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"], "Resource": "*"},
        ],
    })


def artifacts_policy(bucket: str) -> str:
    return json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": "s3:GetObject",
                       "Resource": f"arn:aws:s3:::{bucket}/artifacts/*"}],
    })


def state_write_policy(bucket: str) -> str:
    """Game server: publish its ban list / whitelist for the listener (this one object only)."""
    return json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": "s3:PutObject",
                       "Resource": f"arn:aws:s3:::{bucket}/state/access.json"}],
    })


def state_read_policy(bucket: str) -> str:
    """Listener: read the game server's ban list / whitelist."""
    return json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": "s3:GetObject",
                       "Resource": f"arn:aws:s3:::{bucket}/state/access.json"}],
    })


def user_data(bucket: str, tarball: str, setup_cmd: str) -> str:
    return f"""#!/bin/bash
set -euxo pipefail
exec > >(tee -a /var/log/sleepwake-setup.log) 2>&1
mkdir -p /opt/sleepwake && cd /opt/sleepwake
for i in $(seq 1 30); do
  aws s3 cp s3://{bucket}/artifacts/{tarball} . --region {REGION} && break
  sleep 10   # a brand-new instance profile can take a minute to work
done
tar xzf {tarball}
{setup_cmd}
"""


# ------------------------------------------------------------------ deploy ----

async def ensure_bucket(aws) -> str:
    account = (await aws("sts", "GetCallerIdentity"))["Account"]
    bucket = bucket_name(account)
    try:
        await aws("s3", "CreateBucket", Bucket=bucket)  # us-east-1 takes no LocationConstraint
    except Exception as e:
        if err_code(e) not in ("BucketAlreadyOwnedByYou",):
            raise
    await aws("s3", "PutPublicAccessBlock", Bucket=bucket, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    await aws("s3", "PutBucketTagging", Bucket=bucket, Tagging={"TagSet": TAGS})
    await aws("s3", "PutBucketPolicy", Bucket=bucket, Policy=json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Sid": "HttpsOnly", "Effect": "Deny", "Principal": "*", "Action": "s3:*",
                       "Resource": [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"],
                       "Condition": {"Bool": {"aws:SecureTransport": "false"}}}],
    }))
    return bucket


async def find_instance(aws, name: str) -> dict | None:
    r = await aws("ec2", "DescribeInstances", Filters=[
        {"Name": "tag:Name", "Values": [name]}, {"Name": "tag:Project", "Values": [PROJECT]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}])
    insts = [i for res in r["Reservations"] for i in res["Instances"]]
    return insts[0] if insts else None


async def ensure_role(aws, name: str, inline: dict[str, str]) -> None:
    try:
        await aws("iam", "CreateRole", RoleName=name, AssumeRolePolicyDocument=TRUST,
                  Description="sleepwake Minecraft course project", Tags=TAGS)
    except Exception as e:
        if err_code(e) != "EntityAlreadyExists":
            raise
    await aws("iam", "AttachRolePolicy", RoleName=name, PolicyArn=SSM_POLICY)
    for pname, doc in inline.items():
        await aws("iam", "PutRolePolicy", RoleName=name, PolicyName=pname, PolicyDocument=doc)
    try:
        await aws("iam", "CreateInstanceProfile", InstanceProfileName=name, Tags=TAGS)
    except Exception as e:
        if err_code(e) != "EntityAlreadyExists":
            raise
    prof = await aws("iam", "GetInstanceProfile", InstanceProfileName=name)
    if not any(r["RoleName"] == name for r in prof["InstanceProfile"]["Roles"]):
        await aws("iam", "AddRoleToInstanceProfile", InstanceProfileName=name, RoleName=name)


async def ensure_sg(aws, vpc_id: str, name: str, desc: str) -> str:
    r = await aws("ec2", "DescribeSecurityGroups", Filters=[
        {"Name": "group-name", "Values": [name]}, {"Name": "vpc-id", "Values": [vpc_id]}])
    if r["SecurityGroups"]:
        return r["SecurityGroups"][0]["GroupId"]
    r = await aws("ec2", "CreateSecurityGroup", GroupName=name, Description=desc, VpcId=vpc_id,
                  TagSpecifications=tag_spec("security-group", name))
    return r["GroupId"]


async def authorize(aws, sg_id: str, perm: dict) -> None:
    try:
        await aws("ec2", "AuthorizeSecurityGroupIngress", GroupId=sg_id, IpPermissions=[perm])
    except Exception as e:
        if err_code(e) != "InvalidPermission.Duplicate":
            raise


def _perm_key(p: dict) -> tuple:
    return (p.get("IpProtocol"), p.get("FromPort"), p.get("ToPort"),
            tuple(sorted(r["CidrIp"] for r in p.get("IpRanges", []))),
            tuple(sorted(r.get("CidrIpv6", "") for r in p.get("Ipv6Ranges", []))),
            tuple(sorted(g["GroupId"] for g in p.get("UserIdGroupPairs", []))))


async def set_egress(aws, sg_id: str, wanted: list[dict]) -> None:
    """Make the group's outbound rules exactly `wanted` (removes AWS's default allow-all)."""
    sg = (await aws("ec2", "DescribeSecurityGroups", GroupIds=[sg_id]))["SecurityGroups"][0]
    want_keys = {_perm_key(p) for p in wanted}
    have = sg.get("IpPermissionsEgress", [])
    extra = [p for p in have if _perm_key(p) not in want_keys]
    if extra:
        await aws("ec2", "RevokeSecurityGroupEgress", GroupId=sg_id, IpPermissions=extra)
    have_keys = {_perm_key(p) for p in have}
    missing = [p for p in wanted if _perm_key(p) not in have_keys]
    if missing:
        await aws("ec2", "AuthorizeSecurityGroupEgress", GroupId=sg_id, IpPermissions=missing)


HTTPS_OUT = {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}


def validate_names(names: str) -> str:
    """Minecraft names are 3-16 chars of [A-Za-z0-9_]. Anything else is rejected,
    which also keeps the value safe to put into user-data shell lines."""
    out = [n.strip() for n in names.split(",") if n.strip()]
    bad = [n for n in out if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", n)]
    if bad:
        raise ValueError(f"invalid Minecraft name(s): {bad}")
    return ",".join(out)


async def ensure_budget(aws, account: str, limit_usd: float, email: str) -> None:
    """Monthly cost budget with e-mail alerts at 50%, 80% and 100% (actual) and 100% (forecast)."""
    name = "sleepwake-monthly"
    subs = [{"SubscriptionType": "EMAIL", "Address": email}]
    notes = [({"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN",
               "Threshold": t, "ThresholdType": "PERCENTAGE"}) for t in (50.0, 80.0, 100.0)]
    notes.append({"NotificationType": "FORECASTED", "ComparisonOperator": "GREATER_THAN",
                  "Threshold": 100.0, "ThresholdType": "PERCENTAGE"})
    budget = {"BudgetName": name, "BudgetType": "COST", "TimeUnit": "MONTHLY",
              "BudgetLimit": {"Amount": f"{limit_usd:.2f}", "Unit": "USD"}}
    try:
        await aws("budgets", "CreateBudget", AccountId=account, Budget=budget,
                  NotificationsWithSubscribers=[{"Notification": n, "Subscribers": subs} for n in notes])
    except Exception as e:
        if err_code(e) != "DuplicateRecordException":
            raise
        await aws("budgets", "UpdateBudget", AccountId=account, NewBudget=budget)


async def pick_subnet(aws, vpc_id: str) -> str:
    subnets = (await aws("ec2", "DescribeSubnets", Filters=[
        {"Name": "vpc-id", "Values": [vpc_id]}, {"Name": "default-for-az", "Values": ["true"]}]))["Subnets"]
    ok_azs = None
    for itype in (GAME_TYPE, LISTENER_TYPE):
        offers = await aws("ec2", "DescribeInstanceTypeOfferings", LocationType="availability-zone",
                           Filters=[{"Name": "instance-type", "Values": [itype]}])
        azs = {o["Location"] for o in offers["InstanceTypeOfferings"]}
        ok_azs = azs if ok_azs is None else ok_azs & azs
    good = sorted((s for s in subnets if s["AvailabilityZone"] in ok_azs), key=lambda s: s["AvailabilityZone"])
    if not good:
        raise RuntimeError("no default subnet offers both instance types")
    return good[0]["SubnetId"]


async def run_instance(aws, **params) -> dict:
    for attempt in range(20):
        try:
            r = await aws("ec2", "RunInstances", **params)
            return r["Instances"][0]
        except Exception as e:
            # New instance profiles take a few seconds to become usable.
            if "InvalidParameterValue" in err_code(e) or "iamInstanceProfile" in str(e):
                await asyncio.sleep(5)
                continue
            raise
    raise RuntimeError("RunInstances kept failing on the instance profile")


async def deploy(aws, mc_version: str = "", plugins: str = "",
                 idle_minutes: int = 10, allowlist: str = "", max_wakes_per_hour: int = 6,
                 ops: str = "", afk_minutes: int = 15, max_hours_per_month: int = 120,
                 budget_usd: float = 0, alert_email: str = "", pack_sha1: str = "", log=print) -> dict:
    allowlist = validate_names(allowlist)
    ops = validate_names(ops)
    if not re.fullmatch(r"[\w.\-]*", mc_version) or not re.fullmatch(r"[\w,\-]*", plugins):
        raise ValueError("bad mc_version or plugins value")
    if not allowlist:
        log("public server: any genuine Minecraft account can wake and join (rate and monthly-hour limits apply)")
    account = (await aws("sts", "GetCallerIdentity"))["Account"]
    if budget_usd and alert_email:
        await ensure_budget(aws, account, budget_usd, alert_email)
        log(f"budget sleepwake-monthly: ${budget_usd:.2f}/month, alerts to {alert_email}")
    bucket = bucket_name(account)
    vpc_id = (await aws("ec2", "DescribeVpcs", Filters=[{"Name": "is-default", "Values": ["true"]}]))["Vpcs"][0]["VpcId"]
    subnet = await pick_subnet(aws, vpc_id)
    log(f"account {account}, VPC {vpc_id}, subnet {subnet}")

    # Security groups
    lsg = await ensure_sg(aws, vpc_id, "sleepwake-listener-sg", "Minecraft listener: players connect here")
    gsg = await ensure_sg(aws, vpc_id, "sleepwake-game-sg", "Minecraft game server: only the listener may connect")
    await authorize(aws, lsg, {"IpProtocol": "tcp", "FromPort": 25565, "ToPort": 25565,
                               "IpRanges": [{"CidrIp": "0.0.0.0/0", "Description": "players"}]})
    await authorize(aws, gsg, {"IpProtocol": "tcp", "FromPort": 25565, "ToPort": 25565,
                               "UserIdGroupPairs": [{"GroupId": lsg, "Description": "listener relay only"}]})
    # Outbound: HTTPS only (AWS APIs, SSM, S3, Mojang auth, Paper/plugin downloads), plus
    # listener -> game server on 25565. A compromised box can't be used to spam or scan
    # on other ports. (Amazon DNS, NTP and instance metadata are not filtered by SGs.)
    await set_egress(aws, gsg, [HTTPS_OUT])
    await set_egress(aws, lsg, [HTTPS_OUT, {"IpProtocol": "tcp", "FromPort": 25565, "ToPort": 25565,
                                            "UserIdGroupPairs": [{"GroupId": gsg}]}])
    log(f"security groups listener={lsg} game={gsg}")

    # Game server role + instance
    await ensure_role(aws, "sleepwake-game-role", {"read-artifacts": artifacts_policy(bucket),
                                                   "publish-access-list": state_write_policy(bucket)})
    # Elastic IP first: the game server needs the public address for the (optional) resource-pack URL.
    addrs = (await aws("ec2", "DescribeAddresses", Filters=[{"Name": "tag:Name", "Values": ["sleepwake-listener-eip"]}]))["Addresses"]
    if addrs:
        eip = addrs[0]
    else:
        eip = await aws("ec2", "AllocateAddress", Domain="vpc", TagSpecifications=tag_spec("elastic-ip", "sleepwake-listener-eip"))
    pack_url = f"http://{eip['PublicIp']}:25565/resource-pack.zip" if pack_sha1 else ""
    if not re.fullmatch(r"[0-9a-f]{0,40}", pack_sha1):
        raise ValueError("bad pack_sha1")

    game = await find_instance(aws, "sleepwake-game")
    if not game:
        setup = (f'MC_VERSION="{mc_version}" PLUGINS="{plugins}" ALLOWLIST="{allowlist}" OPS="{ops}" '
                 f'PACK_URL="{pack_url}" PACK_SHA1="{pack_sha1}" BUCKET="{bucket}" '
                 f'AFK_MINUTES="{int(afk_minutes)}" bash gameserver/setup.sh')
        game = await run_instance(
            aws, ImageId=AMI_X86, InstanceType=GAME_TYPE, MinCount=1, MaxCount=1,
            IamInstanceProfile={"Name": "sleepwake-game-role"},
            NetworkInterfaces=[{"DeviceIndex": 0, "SubnetId": subnet, "Groups": [gsg],
                                "AssociatePublicIpAddress": True}],  # outbound downloads only
            BlockDeviceMappings=[{"DeviceName": "/dev/xvda",
                                  "Ebs": {"VolumeSize": 20, "VolumeType": "gp3", "DeleteOnTermination": True,
                                          "Encrypted": True}}],
            MetadataOptions={"HttpTokens": "required", "HttpEndpoint": "enabled", "HttpPutResponseHopLimit": 1},
            # Hibernation can only be enabled at launch: the listener then stops the server with
            # Hibernate=True (RAM saved to the encrypted EBS volume), so a wake skips OS and JVM boot.
            HibernationOptions={"Configured": True},
            UserData=user_data(bucket, "gameserver.tar.gz", setup),
            TagSpecifications=tag_spec("instance", "sleepwake-game") + tag_spec("volume", "sleepwake-game-disk"),
        )
        log(f"launched game server {game['InstanceId']}")
    game_id = game["InstanceId"]

    # Listener role (scoped to this game server) + instance + Elastic IP
    await ensure_role(aws, "sleepwake-listener-role", {
        "read-artifacts": artifacts_policy(bucket),
        "start-stop-game-server": listener_policy(account, game_id),
        "read-access-list": state_read_policy(bucket),
    })
    listener = await find_instance(aws, "sleepwake-listener")
    if not listener:
        setup = (f'GAME_INSTANCE_ID="{game_id}" AWS_REGION="{REGION}" IDLE_MINUTES="{int(idle_minutes)}" '
                 f'ALLOWLIST="{allowlist}" MAX_WAKES_PER_HOUR="{int(max_wakes_per_hour)}" '
                 f'MAX_HOURS_PER_MONTH="{int(max_hours_per_month)}" ACCESS_BUCKET="{bucket}" LOCKOUT_ALLOW="{ops}" HIBERNATE=1 '
                 f'bash listener/setup.sh')
        listener = await run_instance(
            aws, ImageId=AMI_ARM, InstanceType=LISTENER_TYPE, MinCount=1, MaxCount=1,
            IamInstanceProfile={"Name": "sleepwake-listener-role"},
            NetworkInterfaces=[{"DeviceIndex": 0, "SubnetId": subnet, "Groups": [lsg],
                                "AssociatePublicIpAddress": True}],
            BlockDeviceMappings=[{"DeviceName": "/dev/xvda",
                                  "Ebs": {"VolumeSize": 8, "VolumeType": "gp3", "DeleteOnTermination": True,
                                          "Encrypted": True}}],
            MetadataOptions={"HttpTokens": "required", "HttpEndpoint": "enabled", "HttpPutResponseHopLimit": 1},
            UserData=user_data(bucket, "listener.tar.gz", setup),
            TagSpecifications=tag_spec("instance", "sleepwake-listener") + tag_spec("volume", "sleepwake-listener-disk"),
        )
        log(f"launched listener {listener['InstanceId']}")
    listener_id = listener["InstanceId"]

    if eip.get("InstanceId") != listener_id:
        for _ in range(60):
            st = (await aws("ec2", "DescribeInstances", InstanceIds=[listener_id]))["Reservations"][0]["Instances"][0]["State"]["Name"]
            if st == "running":
                break
            await asyncio.sleep(5)
        await aws("ec2", "AssociateAddress", AllocationId=eip["AllocationId"], InstanceId=listener_id)
    log(f"players connect to {eip['PublicIp']}:25565")
    return {"account": account, "bucket": bucket, "game_instance": game_id, "listener_instance": listener_id,
            "listener_sg": lsg, "game_sg": gsg, "address": eip["PublicIp"], "allocation_id": eip["AllocationId"]}


# ---------------------------------------------------------------- teardown ----

async def teardown(aws, log=print) -> None:
    account = (await aws("sts", "GetCallerIdentity"))["Account"]
    r = await aws("ec2", "DescribeInstances", Filters=[
        {"Name": "tag:Project", "Values": [PROJECT]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}])
    ids = [i["InstanceId"] for res in r["Reservations"] for i in res["Instances"]]
    if ids:
        await aws("ec2", "TerminateInstances", InstanceIds=ids)
        log(f"terminating {ids} (root volumes are deleted with them)")
        for _ in range(90):
            r = await aws("ec2", "DescribeInstances", InstanceIds=ids)
            if all(i["State"]["Name"] == "terminated" for res in r["Reservations"] for i in res["Instances"]):
                break
            await asyncio.sleep(5)

    for a in (await aws("ec2", "DescribeAddresses", Filters=[{"Name": "tag:Project", "Values": [PROJECT]}]))["Addresses"]:
        if a.get("AssociationId"):
            await aws("ec2", "DisassociateAddress", AssociationId=a["AssociationId"])
        await aws("ec2", "ReleaseAddress", AllocationId=a["AllocationId"])
        log(f"released Elastic IP {a['PublicIp']}")

    r = await aws("ec2", "DescribeSecurityGroups", Filters=[
        {"Name": "group-name", "Values": ["sleepwake-game-sg", "sleepwake-listener-sg"]}])
    groups = r["SecurityGroups"]
    for g in groups:  # the two groups reference each other; drop the rules first
        if g.get("IpPermissions"):
            await aws("ec2", "RevokeSecurityGroupIngress", GroupId=g["GroupId"], IpPermissions=g["IpPermissions"])
        if g.get("IpPermissionsEgress"):
            await aws("ec2", "RevokeSecurityGroupEgress", GroupId=g["GroupId"], IpPermissions=g["IpPermissionsEgress"])
    for g in groups:
        name = g["GroupName"]
        if True:
            for _ in range(12):
                try:
                    await aws("ec2", "DeleteSecurityGroup", GroupId=g["GroupId"])
                    log(f"deleted {name}")
                    break
                except Exception as e:
                    if err_code(e) != "DependencyViolation":
                        raise
                    await asyncio.sleep(10)

    for role in ("sleepwake-game-role", "sleepwake-listener-role"):
        try:
            await aws("iam", "RemoveRoleFromInstanceProfile", InstanceProfileName=role, RoleName=role)
        except Exception:
            pass
        try:
            await aws("iam", "DeleteInstanceProfile", InstanceProfileName=role)
        except Exception:
            pass
        try:
            for p in (await aws("iam", "ListRolePolicies", RoleName=role))["PolicyNames"]:
                await aws("iam", "DeleteRolePolicy", RoleName=role, PolicyName=p)
            await aws("iam", "DetachRolePolicy", RoleName=role, PolicyArn=SSM_POLICY)
            await aws("iam", "DeleteRole", RoleName=role)
            log(f"deleted IAM role {role}")
        except Exception as e:
            if err_code(e) != "NoSuchEntity":
                raise

    bucket = bucket_name(account)
    try:
        objs = (await aws("s3", "ListObjectsV2", Bucket=bucket)).get("Contents", [])
        if objs:
            await aws("s3", "DeleteObjects", Bucket=bucket, Delete={"Objects": [{"Key": o["Key"]} for o in objs]})
        await aws("s3", "DeleteBucket", Bucket=bucket)
        log(f"deleted bucket {bucket}")
    except Exception as e:
        if err_code(e) != "NoSuchBucket":
            raise

    snaps = (await aws("ec2", "DescribeSnapshots", OwnerIds=["self"],
                       Filters=[{"Name": "tag:Project", "Values": [PROJECT]}]))["Snapshots"]
    for s in snaps:
        await aws("ec2", "DeleteSnapshot", SnapshotId=s["SnapshotId"])
    log("teardown complete")
