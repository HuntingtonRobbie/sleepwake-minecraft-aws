"""Deploy + teardown against moto's in-memory AWS (no real account touched)."""

import asyncio
import json
import os
import sys

import pytest

moto = pytest.importorskip("moto")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "infra"))

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
os.environ["MOTO_IAM_LOAD_MANAGED_POLICIES"] = "true"


def test_deploy_then_teardown(monkeypatch):
    import boto3
    from moto import mock_aws

    with mock_aws():
        import deploy
        import sleepwake_aws as core

        deploy._clients.clear()
        ec2 = boto3.client("ec2", region_name="us-east-1")
        amis = ec2.describe_images(Owners=["amazon"])["Images"]
        monkeypatch.setattr(core, "AMI_X86", amis[0]["ImageId"])
        monkeypatch.setattr(core, "AMI_ARM", amis[1]["ImageId"])

        async def flow():
            await core.ensure_bucket(deploy.aws)
            out = await core.deploy(deploy.aws, allowlist="Steve,alex_2", log=lambda *_: None)
            again = await core.deploy(deploy.aws, allowlist="Steve,alex_2", log=lambda *_: None)  # idempotent
            return out, again

        out, again = asyncio.run(flow())
        assert out["game_instance"] == again["game_instance"]
        assert out["listener_instance"] == again["listener_instance"]
        assert out["address"] == again["address"]

        iam = boto3.client("iam")
        doc = iam.get_role_policy(RoleName="sleepwake-listener-role", PolicyName="start-stop-game-server")["PolicyDocument"]
        if isinstance(doc, str):
            doc = json.loads(doc)
        assert doc["Statement"][0]["Resource"].endswith(out["game_instance"])

        sg = ec2.describe_security_groups(GroupIds=[out["game_sg"]])["SecurityGroups"][0]
        rule = sg["IpPermissions"][0]
        assert rule["FromPort"] == 25565 and rule["UserIdGroupPairs"][0]["GroupId"] == out["listener_sg"]
        assert not rule.get("IpRanges")

        # Outbound: game server HTTPS only; listener HTTPS + 25565 to the game SG only.
        def egress(gid):
            perms = ec2.describe_security_groups(GroupIds=[gid])["SecurityGroups"][0]["IpPermissionsEgress"]
            return sorted((p["IpProtocol"], p.get("FromPort")) for p in perms)
        assert egress(out["game_sg"]) == [("tcp", 443)]
        assert egress(out["listener_sg"]) == [("tcp", 443), ("tcp", 25565)]

        insts = ec2.describe_instances(InstanceIds=[out["game_instance"], out["listener_instance"]])
        for r in insts["Reservations"]:
            for i in r["Instances"]:
                assert i["MetadataOptions"]["HttpTokens"] == "required"
                vol = i["BlockDeviceMappings"][0]["Ebs"]["VolumeId"]
                assert ec2.describe_volumes(VolumeIds=[vol])["Volumes"][0]["Encrypted"]

        # Names end up in user-data shell lines, so anything odd must be refused.
        with pytest.raises(ValueError):
            asyncio.run(core.deploy(deploy.aws, allowlist='x"; rm -rf /', log=lambda *_: None))

        import audit
        report = asyncio.run(audit.audit(lambda s_, op, region="us-east-1", **p: deploy.aws(s_, op, **p)))
        assert "account_security" in report and "billing" in report

        asyncio.run(core.teardown(deploy.aws, log=lambda *_: None))
        live = ec2.describe_instances(Filters=[{"Name": "instance-state-name", "Values": ["running", "stopped", "pending"]}])
        assert not [i for r in live["Reservations"] for i in r["Instances"]]
        assert not ec2.describe_addresses()["Addresses"]
        names = [g["GroupName"] for g in ec2.describe_security_groups()["SecurityGroups"]]
        assert "sleepwake-game-sg" not in names and "sleepwake-listener-sg" not in names
        assert not [r for r in iam.list_roles()["Roles"] if r["RoleName"].startswith("sleepwake")]
