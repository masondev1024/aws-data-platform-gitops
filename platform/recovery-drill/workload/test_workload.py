"""Pure contract tests; no AWS, HTTP server or DB credentials required."""

from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from common import EVENT, SIZE, TOTAL, canonical, digest, pair, prefix, save, write_matching
from source import oracle_rows
from timing import availability, confirm_data, DIFFERENCES, gate, mark_fault, source_and_range, timeline
from traffic import endpoint

IDENT = dict(session_id="local-run", run_id="id01", arm="candidate", topic="raffle.local-run.id01.candidate")


def moment(n, boot="local"):
    return dict(boot_id=boot, mono_ns=int(n*1e9), utc="2026-01-01T00:00:00+00:00")


def sample(a, b, ok):
    return {**IDENT, "started": moment(a), "finished": moment(b), "ok": ok}


def db_rows():
    users = {i+100: i for i in range(1,SIZE+1)}
    items = {i+200: i for i in range(1,SIZE+1)}
    entries, events = [], []
    for n in range(TOTAL):
        u, i = pair(n)
        entry, user, item = n+301, u+100, i+200
        data = dict(entry_id=entry, user_id=user, item_id=item)
        eid = str(UUID(int=entry, version=4))
        body = dict(data=data, event_version=1, event_id=eid, event_type=EVENT, occurred_at="2026-01-01T00:00:01Z")
        entries.append((entry, user, item))
        events.append((eid, "raffle_entry", entry, EVENT, 1, json.dumps(body)))
    return users, items, entries, events


class SourceTests(unittest.TestCase):
    def test_real_schema_ids_are_normalized_independent_of_arrival_and_physical_ids(self):
        users, items, entries, events = db_rows()
        rows = oracle_rows(users, items, entries[::-1], events[::-1])
        self.assertEqual([r["logical_entry"] for r in rows], list(range(1, TOTAL + 1)))
        self.assertEqual(len({pair(n) for n in range(TOTAL)}), TOTAL)
        self.assertNotEqual(prefix("test-a", "r1", "baseline"), prefix("test-a", "r1", "candidate"))
        self.assertNotEqual(prefix("test-a", "r1", "baseline"), prefix("test-b", "r1", "baseline"))
        self.assertEqual(rows[0]["payload_sha256"], digest(canonical(json.loads(events[0][-1])).encode()))

    def test_equal_counts_cannot_hide_cross_cohort_or_orphan_or_payload_changes(self):
        users, items, entries, events = db_rows()
        wrong = list(events)
        wrong[0] = (*events[0][:2], -1, *events[0][3:])
        with self.assertRaisesRegex(ValueError, "orphan"):
            oracle_rows(users, items, entries, wrong)
        payload = json.loads(events[0][-1])
        payload["data"]["item_id"] = True
        wrong[0] = (*events[0][:-1], json.dumps(payload))
        with self.assertRaisesRegex(ValueError, "payload"):
            oracle_rows(users, items, entries, wrong)
        with self.assertRaisesRegex(ValueError, "crosses"):
            oracle_rows(users, items, [(entries[0][0], -1, entries[0][2]), *entries[1:]], events)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            oracle_rows(users, items, entries, [events[0], *events[:-1]])

    def test_reexport_never_replaces_different_immutable_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "source.jsonl"
            write_matching(path, b"first")
            write_matching(path, b"first")
            with self.assertRaises(ValueError):
                write_matching(path, b"second")
            self.assertEqual(path.read_bytes(), b"first")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_transport_limits(self):
        self.assertEqual(endpoint("http://127.0.0.1:8090/"), "http://127.0.0.1:8090")
        for url in ("http://ordinary.example", "https://me:secret@host", "https://ok/path"):
            with self.assertRaises(ValueError):
                endpoint(url)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        data = b"test source bytes\n"
        (self.folder / "source.jsonl").write_bytes(data)
        self.sha = digest(data)
        save(self.folder / "oracle.json", {**IDENT, "unique_entries": TOTAL, "source_sha256": self.sha})
        start = {"0":0,"1":0,"2":0}
        end = {"0":3400,"1":3400,"2":3300}
        self.range = digest(canonical([IDENT["topic"], {"start":start, "end":end}]).encode())
        self.relay = {**IDENT, "starting_offsets": {IDENT["topic"]: start}, "ending_offsets": {IDENT["topic"]: end},
                      "unique_db_marks": TOTAL, "acknowledged_records":10100, "source_sha256":self.sha}
        save(self.folder / "relay.json", self.relay)
        self.commit = {**IDENT, "range_sha256":self.range, "table":"db.facts", "fault_armed":True,
                       "snapshot_id":123, "epoch":0, "physical_records":10100}
        self.commit_path = self.folder / "commit-input.json"
        save(self.commit_path, self.commit)
        self.verdict = {**IDENT, "phase":"post_replay", "status":"reconciled", "table":"db.facts",
                        "range_sha256":self.range, "snapshot_id":123, "source_rows":TOTAL,
                        "manifest_sha256":self.sha, "checkpoint":{"completed":True,"receipt_snapshot_id":123},
                        "verified_at_utc":moment(4)["utc"], "counts":{"fact_count":TOTAL, **dict.fromkeys(DIFFERENCES,0)}}
        self.path = self.folder / "verdict-input.json"

    def mark(self):
        with patch("timing.stamp", return_value=moment(2)):
            return mark_fault(self.folder, IDENT, self.commit_path)

    def confirm(self):
        self.path.write_text(json.dumps(self.verdict))
        with patch("timing.stamp", return_value=moment(5)):
            return confirm_data(self.folder, IDENT, self.path)

    def test_receipt_boundaries_reject_aliases_and_wrong_digests(self):
        self.assertEqual(source_and_range(self.folder, IDENT), (self.sha, self.range, 10100))
        self.relay["ending_offsets"] = {"other": {"0": 1}}
        (self.folder / "relay.json").write_text(json.dumps(self.relay))
        with self.assertRaises(ValueError):
            self.mark()

    def test_analysis_gate_matches_installed_api_version(self):
        uid = str(UUID(int=32, version=4))
        path = self.folder / "analysis.json"
        doc = {"kind": "AnalysisRun", "apiVersion": "argoproj.io/v1alpha1",
               "metadata": {"uid": uid, "namespace": "test", "name": "canary"},
               "status": {"phase": "Successful"}}
        path.write_text(json.dumps(doc))
        self.assertEqual(gate(path, uid)["status"], "Successful")
        doc["apiVersion"] = "argoproj.io/v2"
        path.write_text(json.dumps(doc))
        with self.assertRaises(ValueError):
            gate(path, uid)

    def test_unobserved_gate_and_api_are_not_data_recovery(self):
        self.assertEqual(self.mark()["transport_duplicates"], 100)
        self.assertEqual(timeline(self.folder, IDENT)["data"]["status"], "unobserved")
        self.confirm()
        t = timeline(self.folder, IDENT)
        self.assertEqual(t["data"]["recovery_s"], 3.0)
        self.assertEqual(t["api_readiness"]["status"], "unobserved")
        self.assertEqual(t["application_post"]["status"], "unobserved")
        self.assertEqual(t["canary_gate"], {"status":"unobserved"})

    def test_corrupt_replay_has_diagnosis_time_only(self):
        self.mark()
        self.verdict["counts"]["duplicate_event_ids"] = 10000
        self.verdict["status"] = "corruption_detected"
        self.confirm()
        data = timeline(self.folder, IDENT)["data"]
        self.assertEqual(data["verdict_observed_s"], 3)
        self.assertIsNone(data["recovery_s"])

    def test_reject_wrong_snapshot_proof(self):
        self.mark()
        for key, bad in (("manifest_sha256","wrong"), ("phase","post_commit"), ("arm","baseline"),
                         ("session_id","other"), ("range_sha256","wrong"), ("checkpoint",{"completed":False}),
                         ("table","unrelated"), ("status","corruption_detected")):
            with self.subTest(key=key), patch.dict(self.verdict, {key:bad}), self.assertRaises(ValueError):
                self.confirm()

    def test_receipt_and_candidate_snapshot_must_match(self):
        self.mark()
        self.verdict["checkpoint"]["receipt_snapshot_id"] = 124
        with self.assertRaisesRegex(ValueError, "checkpoint receipt"):
            self.confirm()
        self.verdict["snapshot_id"] = 124
        with self.assertRaisesRegex(ValueError, "candidate replay"):
            self.confirm()

    def test_sampled_api_recovery_requires_actual_loss_then_new_success(self):
        rows = [sample(0,1,True), sample(1.5,3,True), sample(2.1,4,False), sample(3,4.5,True), sample(5,6,True)]
        result = availability(rows, moment(2), lambda r:r["ok"])
        self.assertEqual(result["straddling_samples"], 1)
        self.assertEqual(result["recovery_s"], 4)
        self.assertEqual(availability([rows[0],rows[4]],moment(2),lambda r:r["ok"])["status"],
                         "no_interruption_observed")
        with self.assertRaises(ValueError):
            availability(rows,moment(2,"other-boot"),lambda r:r["ok"])


if __name__ == "__main__":
    unittest.main()
