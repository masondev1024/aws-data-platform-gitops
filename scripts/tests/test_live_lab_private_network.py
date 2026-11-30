"""Offline tests for the private EKS operator/worker and destroy boundaries."""
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "platform/live-lab/scripts"
sys.path.insert(0, str(SCRIPTS))
import check_apply_watchdog as watchdog
import check_private_kube
import live_lab_lifecycle
import private_network as net


def topology():
    owner = "123456789012"
    cfg = dict(aws_account_id=owner, lab_vpc_id="vpc-1", nat_gateway_id="nat-1", worker_route_table_id="rtb-w",
               session_subnet_cidr="10.1.16.0/20", availability_zones=["az-a", "az-c"], private_operator_cidr="10.2.1.5/32",
               management_probe_ip="10.1.0.8", session_id="live-net", approval_id="SS0-a")
    vpc = dict(OwnerId=owner, VpcId="vpc-1", IsDefault=False, CidrBlockAssociationSet=[
        dict(CidrBlock="10.1.0.0/16", CidrBlockState=dict(State="associated"))])
    nat = dict(VpcId="vpc-1", NatGatewayId="nat-1", State="available", ConnectivityType="public", SubnetId="egress")
    igw = dict(OwnerId=owner, InternetGatewayId="igw-1", Attachments=[dict(VpcId="vpc-1", State="available")])
    tables = [
        dict(RouteTableId="rtb-w", VpcId="vpc-1", OwnerId=owner, Associations=[dict(SubnetId="probe")],
             Routes=[dict(DestinationCidrBlock="0.0.0.0/0", NatGatewayId="nat-1", State="active"),
                     dict(DestinationCidrBlock="10.2.0.0/16", GatewayId="vgw-1", State="active")]),
        dict(RouteTableId="rtb-public", VpcId="vpc-1", OwnerId=owner, Associations=[dict(Main=True)],
             Routes=[dict(DestinationCidrBlock="0.0.0.0/0", GatewayId="igw-1", State="active")])]
    eni = dict(OwnerId=owner, VpcId="vpc-1", SubnetId="probe", PrivateIpAddresses=[dict(PrivateIpAddress="10.1.0.8")])
    return cfg, vpc, [], tables, nat, igw, eni


@pytest.mark.parametrize("fault", ["wrong-vpc", "nat-route", "nat-subnet-igw", "return-path", "blackhole", "probe-route",
                                   "reservation", "subnet-in-use", "broad-source", "public-source", "competing-alb"])
def test_private_topology(fault):
    args = topology()
    cfg, vpc, subnets, tables, nat, igw, eni = args
    net.check_topology(*args)
    if fault == "wrong-vpc":
        nat["VpcId"] = "vpc-other"
    elif fault == "nat-route":
        tables[0]["Routes"][0]["NatGatewayId"] = "nat-other"
    elif fault == "nat-subnet-igw":
        tables[1]["Routes"][0]["GatewayId"] = "igw-other"
    elif fault == "return-path":
        tables[0]["Routes"].pop()
    elif fault == "blackhole":
        tables[0]["Routes"].append(dict(DestinationCidrBlock=cfg["private_operator_cidr"], State="blackhole", GatewayId="vgw-old"))
    elif fault == "probe-route":
        eni["SubnetId"] = "other"
    elif fault == "reservation":
        cfg["session_subnet_cidr"] = "10.4.0.0/20"
    elif fault == "subnet-in-use":
        subnets.append(dict(CidrBlock="10.1.20.0/24", AvailabilityZone="az-a"))
    elif fault == "broad-source":
        cfg["private_operator_cidr"] = "10.2.1.0/24"
    elif fault == "public-source":
        cfg["private_operator_cidr"] = "8.8.8.8/32"
    else:
        subnets.append(dict(CidrBlock="10.1.100.0/24", Tags=[dict(Key="kubernetes.io/role/elb", Value="1")]))
    with pytest.raises(ValueError):
        net.check_topology(*args)


@pytest.mark.parametrize("extra", [{"IpRanges": [{"CidrIp": "0.0.0.0/0"}]},
                                   {"UserIdGroupPairs": [{"GroupId": "sg-other"}]},
                                   {"PrefixListIds": [{"PrefixListId": "pl-other"}]}])
def test_probe_rejects_broad_or_alternative_source_in_any_sg(extra):
    source = "10.2.1.5/32"
    rule = dict(IpProtocol="tcp", FromPort=443, ToPort=443, IpRanges=[{"CidrIp": source}])
    groups = [{"IpPermissions": [rule]}]
    net.check_probe_ingress(groups, source)
    with pytest.raises(ValueError):
        net.check_probe_ingress(groups + [{"IpPermissions": [dict(rule, **extra)]}], source)


@pytest.mark.parametrize("fault", ["public", "wrong-host", "wrong-ca", "no-ca", "proxy", "tls-override", "insecure"])
def test_live_kube_identity(fault):
    cluster = {"endpoint": "https://private.eks", "certificateAuthority": {"data": "expected"},
               "resourcesVpcConfig": {"endpointPrivateAccess": True, "endpointPublicAccess": False}}
    conn = {"server": cluster["endpoint"], "certificate-authority-data": "expected"}
    check_private_kube.verify(cluster, conn)
    if fault == "public":
        cluster["resourcesVpcConfig"]["endpointPublicAccess"] = True
    else:
        key, value = {"wrong-host": ("server", "https://other"), "wrong-ca": ("certificate-authority-data", "other"),
                      "no-ca": ("certificate-authority-data", ""), "proxy": ("proxy-url", "http://proxy"),
                      "tls-override": ("tls-server-name", "other"), "insecure": ("insecure-skip-tls-verify", True)}[fault]
        conn[key] = value
    with pytest.raises(ValueError):
        check_private_kube.verify(cluster, conn)


@pytest.mark.parametrize("kind", ["aws_vpc", "aws_internet_gateway", "aws_nat_gateway", "aws_kms_key",
                                  "aws_kms_key_policy", "aws_eip", "aws_route"])
def test_owned_tags_never_authorize_managed_foundation_teardown(tmp_path, kind):
    path = tmp_path / "state.json"
    res = {"address": f"{kind}.lab", "type": kind, "mode": "managed", "values": {
        "tags_all": {"Project": "kyobo-platform-live-lab", "Session": "live", "Approval": "approval"}, "id": "shared"}}
    state = {"values": {"root_module": {"resources": [res]}}}
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="managed foundation"):
        live_lab_lifecycle.validate_state(path, "live", "approval")
    path.write_text(json.dumps({"prior_state": state, "resource_changes": [
        dict(res, change={"actions": ["delete"], "before": res["values"]})]}))
    with pytest.raises(ValueError):
        live_lab_lifecycle.validate_state(path, "live", "approval", destroy_plan=True)


@pytest.mark.parametrize("mode,process_run,status,ok", [("start", "run1", "active", True),
                                ("--wait", "run1", "active", False), ("start", "old-run", "active", False),
                                ("start", "run1", "incomplete", False)])
def test_apply_requires_actual_foreground_pid_session_run_and_start(tmp_path, monkeypatch, mode, process_run, status, ok):
    # Launch a real harmless foreground Bash process with the canonical CLI.
    monkeypatch.setattr(watchdog, "__file__", str(tmp_path / "check_apply_watchdog.py"))
    script = tmp_path / "deadline_watchdog.sh"
    script.write_text("read -r _\n")
    session, run = "lab-session", "run1"
    with subprocess.Popen(["bash", str(script), "--armed", session, process_run, mode], stdin=subprocess.PIPE) as proc:
        try:
            now = int(time.time())
            cfg = dict(session_id=session, aws_region="ap-northeast-2", session_started_epoch=now, max_session_hours=2.5)
            prefix = "deadline-watchdog-lab-session-run1"
            meta = dict(status=status, session_id=session, region=cfg["aws_region"], watchdog_pid=proc.pid,
                        cleanup_deadline_epoch=now + 500)
            for fname, content in [(prefix + ".pid", str(proc.pid) + "\n"), (prefix + "-status.json", json.dumps(meta))]:
                path = tmp_path / fname
                path.write_text(content)
                path.chmod(0o600)
            if ok:
                watchdog.verify(cfg, tmp_path, run)
                with pytest.raises(ValueError):
                    watchdog.verify(cfg, tmp_path, run, now=now + 500)
                with pytest.raises(ValueError):
                    watchdog.verify(cfg, tmp_path, run, override=now + 200)
                path.chmod(0o644)
                with pytest.raises(ValueError):
                    watchdog.verify(cfg, tmp_path, run)
            else:
                with pytest.raises(ValueError):
                    watchdog.verify(cfg, tmp_path, run)
        finally:
            proc.terminate()


@pytest.mark.parametrize("fault", [None, "public-api", "wrong-key", "public-ip", "wrong-route", "foreign-sg",
                                   "foreign-association", "wrong-node-subnet", "wrong-cluster-subnet", "db-egress"])
def test_terraform_network_plan_shape(fault):
    # Terraform 1.14.8 / AWS 5.100.0. Proposed values are from a mocked Terraform
    # test plan (only the unsupported ephemeral secret was substituted). Expressions
    # are from terraform show -json of a provider-free targeted saved plan of the
    # original module. Preserve unknown-ID nulls and the actual traversal encodings.
    from validate_session_plan import check_network_plan
    f = json.loads((Path(__file__).parent / "fixtures/live_lab_network_plan.json").read_text())
    vals, expr = f["proposed"], f["expressions"]
    if fault == "public-api":
        vals["aws_eks_cluster.lab"]["vpc_config"][0]["endpoint_public_access"] = True
    elif fault == "wrong-key":
        vals["aws_eks_cluster.lab"]["encryption_config"][0]["provider"][0]["key_arn"] = "foreign"
    elif fault == "public-ip":
        vals["aws_subnet.public[1]"]["map_public_ip_on_launch"] = True
    elif fault == "wrong-route":
        vals["aws_route_table_association.workers[1]"]["route_table_id"] = "rtb-other"
    elif fault == "foreign-sg":
        vals["aws_security_group.private_operator_api"]["ingress"][0]["security_groups"] = ["sg-other"]
    elif fault == "foreign-association":
        expr["aws_route_table_association.workers"]["subnet_id"]["references"] = ["aws_subnet.public"]
    elif fault == "wrong-node-subnet":
        expr["aws_eks_node_group.lab"]["subnet_ids"]["references"] = ["aws_subnet.public"]
    elif fault == "wrong-cluster-subnet":
        expr["aws_eks_cluster.lab"]["vpc_config"][0]["subnet_ids"]["references"] = ["aws_subnet.public"]
    elif fault == "db-egress":
        vals["aws_route_table.private_db"]["route"] = [{"cidr_block": "0.0.0.0/0", "nat_gateway_id": "nat-other"}]
    resources = {addr: {"type": addr.split(".")[0], "values": v} for addr, v in vals.items()}
    configs = [{"address": addr, "expressions": e} for addr, e in expr.items()]
    if fault:
        with pytest.raises(ValueError):
            check_network_plan(resources, f["variables"], configs)
    else:
        check_network_plan(resources, f["variables"], configs)


@pytest.mark.parametrize("corruption", [None, "foreign-sg", "foreign-db", "unknown-rule", "foreign-route", "foreign-subnet"])
def test_cleanup_proves_exact_untagged_network_objects(tmp_path, corruption):
    tags = {"Project": "kyobo-platform-live-lab", "Session": "live-1", "Approval": "approval"}
    def resource(address, **values):
        return dict(address=address, mode="managed", type=address.split(".")[0], values=values)
    rule = resource("aws_vpc_security_group_ingress_rule.db_mysql_from_eks_nodes", id="sgr-1",
                    security_group_id="sg-db", referenced_security_group_id="sg-nodes")
    association = resource("aws_route_table_association.workers[0]", route_table_id="rtb-worker",
                           subnet_id="subnet-worker", id="rtbassoc-owned")
    resources = [resource("aws_eks_cluster.lab", tags_all=tags, vpc_config=[{"cluster_security_group_id": "sg-nodes"}]),
                 resource("aws_security_group.db", tags_all=tags, id="sg-db"),
                 resource("aws_subnet.workers[0]", tags_all=tags, id="subnet-worker"), rule, association]
    if corruption == "foreign-sg":
        rule["values"]["referenced_security_group_id"] = "sg-foreign"
    elif corruption == "foreign-db":
        rule["values"]["security_group_id"] = "sg-foreign"
    elif corruption == "unknown-rule":
        rule["address"] += "_extra"
    elif corruption == "foreign-route":
        association["values"]["route_table_id"] = "rtb-other"
    elif corruption == "foreign-subnet":
        association["values"]["subnet_id"] = "subnet-other"
    path, cfg = tmp_path / "state.json", tmp_path / "inputs.json"
    cfg.write_text(json.dumps(dict(lab_vpc_id="vpc-lab", worker_route_table_id="rtb-worker", nat_gateway_id="nat-owner",
                                   eks_secrets_key_arn="kms-owner", session_id="live-1", approval_id="approval")))
    path.write_text(json.dumps({"values": {"root_module": {"resources": resources}}}))
    if corruption:
        with pytest.raises(ValueError):
            live_lab_lifecycle.validate_state(path, "live-1", "approval", cfg)
    else:
        assert live_lab_lifecycle.validate_state(path, "live-1", "approval", cfg) == len(resources)
