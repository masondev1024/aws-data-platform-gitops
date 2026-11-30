"""Offline contracts for the operator's cross-arm source comparison."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import paired_cohort as cohort

ACCOUNT = "123456789012"
SESSION = "raffle-offline"
RUN = "test01"
REGION = "ap-northeast-2"
GENERATION = "aaaa1111-aaaa-4111-8111-aaaaaaaaaaaa"
BUCKET = f"rd-{ACCOUNT}-{SESSION}-{REGION}"
PREFIX = f"sessions/{SESSION}/{GENERATION}/"
ARMS = ("baseline", "candidate")


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def source_row(n, offset):
    user, item = divmod(n - 1, 100)
    return dict(logical_user=user + 1, logical_item=item + 1, logical_entry=n, user_id=offset + user + 1,
                item_id=offset + item + 1, entry_id=offset + n, event_id=f"00000000-0000-4000-8000-{offset + n:012x}",
                occurred_at="2026-01-01T00:00:00Z", payload_sha256="a" * 64)


@pytest.fixture(scope="module")
def manifests():
    return {arm: b"".join(canonical(source_row(n, offset)) + b"\n" for n in numbers) for arm, offset, numbers in (
        ("baseline", 0, range(1, 10001)), ("candidate", 20000, range(10000, 0, -1)))}


class Body(BytesIO):
    def __init__(self, raw):
        super().__init__(raw)
        self.read_sizes = []

    def read(self, size=-1):
        assert 0 < size <= cohort.READ_CAP
        self.read_sizes.append(size)
        return super().read(size)


class Campaign:
    def __init__(self, manifests):
        base = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/drill-"
        sid = base + f"managed-data-{SESSION}/{GENERATION}"
        fid = base + f"foundation-{SESSION}/bbbb2222-bbbb-4222-8222-bbbbbbbbbbbb"
        approval = "SS0-20261124-offline"
        self.receipt = dict(session=SESSION, run_id=RUN, managed_data_id=sid, stack_id=fid, account=ACCOUNT,
                            approval=approval, start_epoch=1795482000)
        self.outputs = dict(SessionId=SESSION, ApprovalId=approval, RunId=RUN, FoundationStackId=fid,
                            BucketName=BUCKET, SessionPrefix=PREFIX)
        self.tags = dict(Project="eks-kafka-recovery-drill", Component="managed-data", Session=SESSION,
                         Approval=approval, SessionStartedEpoch="1795482000")
        self.params = dict(SessionId=SESSION, ApprovalId=approval, ExpectedAccountId=ACCOUNT, RunId=RUN,
                           FoundationStackId=fid)
        self.bodies, self.objects, self.summaries = {}, {}, {}
        for arm, lane in zip(ARMS, "BC"):
            folder = f"{PREFIX}{RUN}/{arm}/"
            self.outputs["Prefix" + lane] = f"s3://{BUCKET}/{folder}"
            topic = f"raffle.{SESSION}.{RUN}.{arm}"
            self.outputs["Topic" + lane] = topic
            self.summaries[arm] = dict(arm=arm, session_id=SESSION, run_id=RUN, topic=topic, source_rows=10000)
            self.set_source(arm, manifests[arm])
        self.aws = Mock(region_name=REGION)
        self.cf, self.s3, sts = Mock(), Mock(), Mock()
        sts.get_caller_identity.return_value = {"Account": ACCOUNT}
        self.aws.client.side_effect = {"s3": self.s3, "sts": sts, "cloudformation": self.cf}.__getitem__
        self.cf.describe_stacks.side_effect = self.describe
        self.s3.get_object.side_effect = self.get

    def set_source(self, arm, raw):
        self.summaries[arm]["source_sha256"] = sha256(raw).hexdigest()
        self.bodies[arm] = Body(raw)
        self.objects[arm] = dict(Body=self.bodies[arm], ContentLength=len(raw), VersionId=arm + "-version-1")

    def describe(self, StackName):
        assert StackName == self.receipt["managed_data_id"]
        return {"Stacks": [dict(StackId=StackName, StackName=f"drill-managed-data-{SESSION}", StackStatus="CREATE_COMPLETE",
                                Tags=[dict(Key=k, Value=v) for k, v in self.tags.items()],
                                Outputs=[dict(OutputKey=k, OutputValue=v) for k, v in self.outputs.items()],
                                Parameters=[dict(ParameterKey=k, ParameterValue=v) for k, v in self.params.items()])]}

    def get(self, Bucket, Key, ExpectedBucketOwner):
        assert Bucket == BUCKET and ExpectedBucketOwner == ACCOUNT
        return {f"{PREFIX}{RUN}/{arm}/manifest/source.jsonl": obj for arm, obj in self.objects.items()}[Key]

    def verify(self):
        return cohort.verify_paired_cohort(self.aws, self.receipt, *(self.summaries[a] for a in ARMS))


def test_complete_pair_is_bound_to_both_objects_and_reveals_only_counts_and_hashes(manifests):
    c = Campaign(manifests)
    proof = c.verify()
    pairs = [(u, i) for u in range(1, 101) for i in range(1, 101)]
    expected = dict(user_id=100, item_id=100, entry_id=10000, event_id=10000)
    assert proof == dict(session_id=SESSION, run_id=RUN, managed_data_id=c.receipt["managed_data_id"],
                         matched_logical_pairs=10000, normalized_sha256=sha256(canonical(pairs)).hexdigest(),
                         overlap=dict.fromkeys(expected, 0), arms={
                             a: dict(source_sha256=sha256(manifests[a]).hexdigest(), version_id=a + "-version-1",
                                     source_rows=10000, distinct=expected) for a in ARMS})
    for arm in ARMS:
        assert c.bodies[arm].closed and c.bodies[arm].read_sizes == [len(manifests[arm]) + 1]
    assert c.s3.get_object.call_count == 2 and len(canonical(proof)) < 1500


@pytest.mark.parametrize("domain", ["user_id", "item_id", "entry_id", "event_id"])
def test_reject_one_shared_physical_id_even_with_two_matching_digests(manifests, domain):
    c = Campaign(manifests)
    first, candidate = source_row(1, 0), source_row(1, 20000)
    modified = bytearray()
    for line in manifests["candidate"].splitlines():
        row = json.loads(line)
        if row[domain] == candidate[domain]:
            row[domain] = first[domain]
        modified.extend(canonical(row) + b"\n")
    c.set_source("candidate", bytes(modified))
    with pytest.raises(ValueError, match="physical cohorts overlap"):
        c.verify()


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("logical_user", True, "logical pair"), ("logical_item", 101, "logical pair"), ("logical_entry", 2, "logical pair"),
    ("user_id", 2, "inconsistent"), ("item_id", 2, "inconsistent"), ("entry_id", 2, "repeated entry"),
    ("entry_id", 1.0, "physical identity"), ("entry_id", 2**63, "physical identity"),
    ("event_id", source_row(2, 0)["event_id"], "repeated entry"), ("event_id", "not-a-uuid", "physical identity")])
def test_invalid_row_cannot_certify_a_complete_grid(manifests, field, value, reason):
    _, rest = manifests["baseline"].split(b"\n", 1)
    invalid = source_row(1, 0)
    invalid[field] = value
    with pytest.raises(ValueError, match=reason):
        cohort.inspect_source(canonical(invalid) + b"\n" + rest)


def test_duplicate_keys_pairs_missing_rows_and_non_bijective_mapping(manifests):
    first, rest = manifests["baseline"].split(b"\n", 1)
    for data, message in ((first[:-1] + b',"entry_id":1}\n', "duplicate source JSON"),
                          (first + b"\n" + first + b"\n", "logical pair"), (rest, "incomplete cohort"),
                          (manifests["baseline"].replace(b'"user_id":2}', b'"user_id":1}'), "non-bijective")):
        with pytest.raises(ValueError, match=message):
            cohort.inspect_source(data)


@pytest.mark.parametrize("where,key,value", [
    ("tags", "SessionStartedEpoch", "1700000000"), ("tags", "Component", "bootstrap"),
    ("params", "FoundationStackId", "other"), ("params", "RunId", "other"),
    ("outputs", "BucketName", "foreign"), ("outputs", "PrefixC", "s3://foreign/b/"),
    ("outputs", "SessionPrefix", "sessions/other/"), ("outputs", "FoundationStackId", "other")])
def test_foreign_stack_or_lane_fails_before_s3(manifests, where, key, value):
    c = Campaign(manifests)
    getattr(c, where)[key] = value
    with pytest.raises((ValueError, RuntimeError)):
        c.verify()
    c.s3.get_object.assert_not_called()


@pytest.mark.parametrize("key,value", [("source_rows", 9999), ("arm", "candidate"), ("topic", "elsewhere"),
                                        ("run_id", "other"), ("source_sha256", "A" * 64)])
def test_unbound_summary_fails_before_s3(manifests, key, value):
    c = Campaign(manifests)
    c.summaries["baseline"][key] = value
    with pytest.raises(ValueError, match="arm source summary"):
        c.verify()
    c.s3.get_object.assert_not_called()


@pytest.mark.parametrize("metadata", [{"ContentLength": cohort.READ_CAP}, {"ContentLength": -1},
                                       {"VersionId": "null"}, {"ContentRange": "bytes 0-100/2000"}])
def test_reject_oversized_partial_unversioned_without_reading_body(manifests, metadata):
    c = Campaign(manifests)
    c.objects["baseline"].update(metadata)
    with pytest.raises(ValueError):
        c.verify()
    assert c.bodies["baseline"].closed and not c.bodies["baseline"].read_sizes


@pytest.mark.parametrize("failure", ["digest", "truncated", "longer"])
def test_hash_and_length_cover_actual_bytes(manifests, failure):
    c = Campaign(manifests)
    if failure == "digest":
        c.summaries["baseline"]["source_sha256"] = "f" * 64
    else:
        c.objects["baseline"]["ContentLength"] += 1 if failure == "truncated" else -1
    with pytest.raises(ValueError, match="bytes differ"):
        c.verify()
    assert c.bodies["baseline"].closed and c.s3.get_object.call_count == 1
