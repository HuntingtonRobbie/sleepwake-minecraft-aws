#!/usr/bin/env python3
"""Billing + security audit for the AWS account (read-only; changes nothing).

  python3 infra/audit.py            # in CloudShell
Cost Explorer charges $0.01 per API request; this makes about 5.

Billing: month-to-date cost by service, credits applied, forecast, last 3 months,
budgets, and anything in ANY region that bills while idle (instances, unattached
volumes, idle Elastic IPs, NAT gateways, load balancers, snapshots, databases).
Security: root MFA/keys, EBS default encryption, open security-group ports,
IMDSv2 and disk encryption on instances, S3 public-access blocks.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json


def _money(x) -> float:
    return round(float(x), 2)


async def billing_audit(aws) -> dict:
    today = dt.date.today()
    start = today.replace(day=1)
    end = today + dt.timedelta(days=1)  # End is exclusive
    out: dict = {"period": f"{start}..{today}"}

    # Usage only (before credits), so the breakdown shows what each service actually cost.
    r = await aws("ce", "GetCostAndUsage", TimePeriod={"Start": str(start), "End": str(end)},
                  Granularity="MONTHLY", Metrics=["UnblendedCost"],
                  Filter={"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Usage"]}},
                  GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}])
    by_service = {}
    for res in r["ResultsByTime"]:
        for g in res["Groups"]:
            by_service[g["Keys"][0]] = by_service.get(g["Keys"][0], 0) + float(g["Metrics"]["UnblendedCost"]["Amount"])
    out["mtd_by_service"] = {k: _money(v) for k, v in sorted(by_service.items(), key=lambda kv: -kv[1]) if abs(v) >= 0.005}

    r = await aws("ce", "GetCostAndUsage", TimePeriod={"Start": str(start), "End": str(end)},
                  Granularity="MONTHLY", Metrics=["UnblendedCost"],
                  GroupBy=[{"Type": "DIMENSION", "Key": "RECORD_TYPE"}])
    out["mtd_by_record_type"] = {g["Keys"][0]: _money(g["Metrics"]["UnblendedCost"]["Amount"])
                                 for res in r["ResultsByTime"] for g in res["Groups"]}

    three_back = (start - dt.timedelta(days=62)).replace(day=1)
    r = await aws("ce", "GetCostAndUsage", TimePeriod={"Start": str(three_back), "End": str(end)},
                  Granularity="MONTHLY", Metrics=["UnblendedCost"],
                  GroupBy=[{"Type": "DIMENSION", "Key": "RECORD_TYPE"}])
    out["monthly_history"] = {res["TimePeriod"]["Start"]: {g["Keys"][0]: _money(g["Metrics"]["UnblendedCost"]["Amount"])
                                                            for g in res["Groups"]}
                              for res in r["ResultsByTime"]}

    month_end = (start + dt.timedelta(days=32)).replace(day=1)
    try:
        f = await aws("ce", "GetCostForecast", TimePeriod={"Start": str(end), "End": str(month_end)},
                      Metric="UNBLENDED_COST", Granularity="MONTHLY")
        out["forecast_rest_of_month"] = _money(f["Total"]["Amount"])
    except Exception as e:
        out["forecast_rest_of_month"] = f"unavailable ({str(e)[:80]})"

    account = (await aws("sts", "GetCallerIdentity"))["Account"]
    try:
        b = await aws("budgets", "DescribeBudgets", AccountId=account)
        out["budgets"] = [{"name": x["BudgetName"], "limit": x["BudgetLimit"]["Amount"],
                           "actual": x.get("CalculatedSpend", {}).get("ActualSpend", {}).get("Amount")}
                          for x in b.get("Budgets", [])]
    except Exception as e:
        out["budgets"] = f"unavailable ({str(e)[:80]})"
    return out


async def _region_resources(aws, region: str) -> dict:
    async def call(service, op, **p):
        return await aws(service, op, region=region, **p)

    res: dict = {}
    calls = await asyncio.gather(
        call("ec2", "DescribeInstances", Filters=[{"Name": "instance-state-name",
                                                   "Values": ["pending", "running", "stopping", "stopped"]}]),
        call("ec2", "DescribeVolumes"),
        call("ec2", "DescribeAddresses"),
        call("ec2", "DescribeNatGateways", Filter=[{"Name": "state", "Values": ["available", "pending"]}]),
        call("ec2", "DescribeSnapshots", OwnerIds=["self"]),
        call("elbv2", "DescribeLoadBalancers"),
        call("rds", "DescribeDBInstances"),
        call("ec2", "DescribeSecurityGroups"),
        return_exceptions=True)
    inst, vols, eips, nats, snaps, elbs, rds, sgs = calls

    if not isinstance(inst, Exception):
        res["instances"] = [{
            "id": i["InstanceId"], "type": i["InstanceType"], "state": i["State"]["Name"],
            "name": next((t["Value"] for t in i.get("Tags", []) if t["Key"] == "Name"), ""),
            "public_ip": i.get("PublicIpAddress"),
            "imdsv2_required": i.get("MetadataOptions", {}).get("HttpTokens") == "required",
            "hop_limit": i.get("MetadataOptions", {}).get("HttpPutResponseHopLimit"),
        } for r in inst["Reservations"] for i in r["Instances"]]
    if not isinstance(vols, Exception):
        res["volumes"] = [{"id": v["VolumeId"], "gb": v["Size"], "type": v["VolumeType"], "state": v["State"],
                           "encrypted": v["Encrypted"]} for v in vols["Volumes"]]
    if not isinstance(eips, Exception):
        res["elastic_ips"] = [{"ip": a["PublicIp"], "attached_to": a.get("InstanceId")} for a in eips["Addresses"]]
    if not isinstance(nats, Exception):
        res["nat_gateways"] = [n["NatGatewayId"] for n in nats["NatGateways"]]
    if not isinstance(snaps, Exception):
        res["snapshots"] = {"count": len(snaps["Snapshots"]), "gb": sum(s["VolumeSize"] for s in snaps["Snapshots"])}
    if not isinstance(elbs, Exception):
        res["load_balancers"] = [l["LoadBalancerName"] for l in elbs["LoadBalancers"]]
    if not isinstance(rds, Exception):
        res["databases"] = [d["DBInstanceIdentifier"] for d in rds["DBInstances"]]
    if not isinstance(sgs, Exception):
        open_rules = []
        for g in sgs["SecurityGroups"]:
            for p in g.get("IpPermissions", []):
                world = any(r.get("CidrIp") == "0.0.0.0/0" for r in p.get("IpRanges", [])) or \
                    any(r.get("CidrIpv6") == "::/0" for r in p.get("Ipv6Ranges", []))
                if world and not (p.get("IpProtocol") == "tcp" and p.get("FromPort") == 25565 == p.get("ToPort")):
                    open_rules.append({"group": g["GroupName"], "id": g["GroupId"], "proto": p.get("IpProtocol"),
                                       "ports": f"{p.get('FromPort', 'all')}-{p.get('ToPort', 'all')}"})
        res["world_open_ports_other_than_25565"] = open_rules
    errors = [str(c)[:120] for c in calls if isinstance(c, Exception)]
    if errors:
        res["errors"] = errors
    return {k: v for k, v in res.items() if v not in ([], {"count": 0, "gb": 0})}


async def resources_audit(aws) -> dict:
    regions = [r["RegionName"] for r in (await aws("ec2", "DescribeRegions"))["Regions"]]
    results = await asyncio.gather(*[_region_resources(aws, r) for r in regions], return_exceptions=True)
    return {r: v for r, v in zip(regions, results) if v and not isinstance(v, Exception)} | \
           {r: f"error: {v}" for r, v in zip(regions, results) if isinstance(v, Exception)}


async def account_security(aws) -> dict:
    out: dict = {}
    s = (await aws("iam", "GetAccountSummary"))["SummaryMap"]
    out["root_mfa_enabled"] = bool(s.get("AccountMFAEnabled"))
    out["root_access_keys_present"] = bool(s.get("AccountAccessKeysPresent"))
    out["iam_users"] = s.get("Users")
    try:
        out["ebs_encryption_by_default_us_east_1"] = (await aws("ec2", "GetEbsEncryptionByDefault"))["EbsEncryptionByDefault"]
    except Exception as e:
        out["ebs_encryption_by_default_us_east_1"] = f"unavailable ({e})"
    account = (await aws("sts", "GetCallerIdentity"))["Account"]
    try:
        pab = await aws("s3control", "GetPublicAccessBlock", AccountId=account)
        out["s3_account_public_access_block"] = pab["PublicAccessBlockConfiguration"]
    except Exception as e:
        out["s3_account_public_access_block"] = f"not set ({str(e)[:60]})"
    return out


async def audit(aws) -> dict:
    billing, resources, security = await asyncio.gather(
        billing_audit(aws), resources_audit(aws), account_security(aws), return_exceptions=True)
    return {"billing": billing if not isinstance(billing, Exception) else f"error: {billing}",
            "resources_by_region": resources if not isinstance(resources, Exception) else f"error: {resources}",
            "account_security": security if not isinstance(security, Exception) else f"error: {security}"}


if __name__ == "__main__":
    import boto3

    _clients: dict = {}

    async def aws(service, op, region="us-east-1", **params):
        from botocore import xform_name
        key = (service, region)
        if key not in _clients:
            _clients[key] = boto3.client(service, region_name=region)
        name = xform_name(op)
        return await asyncio.to_thread(getattr(_clients[key], name), **params)

    print(json.dumps(asyncio.run(audit(aws)), indent=2, default=str))
