"""Combine same-observer timestamps only after validating the independent sink proof."""

import json
import re

from common import TOTAL, canonical, digest, load, require, save, stamp


DIFFERENCES = ("missing_event_ids", "extra_event_ids", "duplicate_event_ids", "missing_entry_ids",
               "extra_entry_ids", "duplicate_entry_ids", "payload_mismatches", "missing_windows",
               "extra_windows", "mismatched_windows", "absolute_window_count_delta", "invalid_envelopes")


def same_arm(evidence, ident):
    require(all(evidence.get(k) == v for k, v in ident.items()), "different drill session, run, arm or topic")


def source_and_range(folder, ident):
    oracle, relay = load(folder / "oracle.json"), load(folder / "relay.json")
    for doc in (oracle, relay):
        same_arm(doc, ident)
    sha = digest((folder / "source.jsonl").read_bytes())
    require(sha == oracle["source_sha256"] == relay["source_sha256"], "producer/source digest mismatch")
    require(oracle["unique_entries"] == relay["unique_db_marks"] == TOTAL, "incomplete source or relay")
    interval = {}
    for side, field in (("start", "starting_offsets"), ("end", "ending_offsets")):
        envelope = relay[field]
        require(set(envelope) == {ident["topic"]}, "relay offsets belong to a different topic")
        part = envelope[ident["topic"]]
        require(set(part) == {"0", "1", "2"} and all(type(n) is int and 0 <= n < 2**63 for n in part.values()),
                "expected three explicit partition offsets")
        interval[side] = part
    sizes = [interval["end"][p] - n for p, n in interval["start"].items()]
    records = sum(sizes)
    require(min(sizes) >= 0 and type(relay["acknowledged_records"]) is int
            and TOTAL <= relay["acknowledged_records"] <= records, "relay range/ACK evidence inconsistent")
    return sha, digest(canonical([ident["topic"], interval]).encode()), records


def mark_fault(folder, ident, path):
    observed = stamp()
    commit = load(path)
    same_arm(commit, ident)
    _, range_hash, records = source_and_range(folder, ident)
    require(commit["fault_armed"] is True and commit["epoch"] == 0 and commit["physical_records"] == records
            and commit["range_sha256"] == range_hash and type(commit["snapshot_id"]) is int
            and commit["snapshot_id"] > 0 and isinstance(commit["table"], str) and commit["table"],
            "not the armed post-commit marker for this range")
    result = {**ident, "observed": observed, "range_sha256": range_hash, "table": commit["table"],
              "snapshot_id": commit["snapshot_id"], "transport_duplicates": records - TOTAL}
    save(folder / "fault.json", result)
    return result


def confirm_data(folder, ident, path):
    observed = stamp()
    verdict, fault = load(path), load(folder / "fault.json")
    same_arm(verdict, ident)
    same_arm(fault, ident)
    sha, range_hash, _ = source_and_range(folder, ident)
    require(verdict.get("manifest_sha256") == sha and verdict.get("range_sha256") == range_hash == fault["range_sha256"]
            and verdict.get("table") == fault["table"] and verdict["phase"] == "post_replay"
            and verdict["checkpoint"]["completed"] is True and type(verdict["snapshot_id"]) is int
            and verdict["snapshot_id"] > 0 and verdict["source_rows"] == TOTAL, "unbound sink readback")
    receipt_snapshot = verdict["checkpoint"].get("receipt_snapshot_id")
    require(type(receipt_snapshot) is int and receipt_snapshot == verdict["snapshot_id"],
            "checkpoint receipt belongs to a different snapshot")
    require(ident["arm"] != "candidate" or verdict["snapshot_id"] == fault["snapshot_id"],
            "candidate replay changed the committed snapshot")
    counts = verdict["counts"]
    require(all(type(counts[k]) is int and counts[k] >= 0 for k in (*DIFFERENCES, "fact_count")),
            "invalid reconciliation counts")
    clean = counts["fact_count"] == TOTAL and all(counts[k] == 0 for k in DIFFERENCES)
    require(verdict["status"] == ("reconciled" if clean else "corruption_detected"), "contradictory sink verdict")
    elapsed(fault["observed"], observed)
    result = {**ident, "observed": observed, "status": verdict["status"], "counts": counts,
              "table": verdict["table"], "snapshot_id": verdict["snapshot_id"], "manifest_sha256": sha,
              "range_sha256": range_hash, "verified_at_utc": verdict["verified_at_utc"]}
    save(folder / "data.json", result)
    return result


def elapsed(start, end):
    require(start["boot_id"] == end["boot_id"] and end["mono_ns"] >= start["mono_ns"],
            "timestamps must be ordered on the same observer boot")
    return (end["mono_ns"] - start["mono_ns"]) / 1e9


def samples(path, ident):
    if path.exists():
        with path.open() as f:
            for line in f:
                row = json.loads(line)
                same_arm(row, ident)
                yield row


def availability(rows, origin, success):
    before, after = [], []
    spans_boundary = 0
    for row in rows:
        start, end = row["started"], row["finished"]
        require(start["boot_id"] == origin["boot_id"], "probe belongs to another clock")
        elapsed(start, end)
        if end["mono_ns"] <= origin["mono_ns"]:
            before.append(row)
        elif start["mono_ns"] >= origin["mono_ns"]:
            after.append(row)
        else:
            spans_boundary += 1
    after.sort(key=lambda r: r["finished"]["mono_ns"])
    before.sort(key=lambda r: r["finished"]["mono_ns"])
    result = {"pre_samples": len(before), "post_samples": len(after), "straddling_samples": spans_boundary,
              "first_post_success_s": None, "recovery_s": None}
    first_ok = next((r for r in after if success(r)), None)
    if first_ok:
        result["first_post_success_s"] = elapsed(origin, first_ok["finished"])
    failure = next((r for r in after if not success(r)), None)
    if not after:
        result["status"] = "unobserved"
    elif not before or not success(before[-1]):
        result["status"] = "no_healthy_prefault_sample"
    elif not failure:
        result["status"] = "no_interruption_observed"
    else:
        # Require a NEW successful request started after the failed sample completed.
        good = min((r for r in after if success(r) and r["started"]["mono_ns"] >= failure["finished"]["mono_ns"]),
                   key=lambda r: r["finished"]["mono_ns"], default=None)
        result["status"] = "observed_recovery" if good else "no_recovery_observed"
        if good:
            result["recovery_s"] = elapsed(origin, good["finished"])
    return result


def gate(path, uid):
    if not path and not uid:
        return {"status": "unobserved"}
    require(path and uid, "supply both current AnalysisRun and its independently captured UID")
    doc = load(path)
    meta = doc["metadata"]
    require(doc["kind"] == "AnalysisRun" and doc["apiVersion"].startswith("argoproj.io/")
            and re.fullmatch(r"[0-9a-f-]{36}", uid) and meta["uid"] == uid, "unbound canary gate")
    return {"status": doc["status"]["phase"], "uid": uid, "namespace": meta["namespace"], "name": meta["name"]}


def timeline(folder, ident, analysis_run=None, analysis_uid=None):
    fault = load(folder / "fault.json")
    same_arm(fault, ident)
    origin = fault["observed"]
    ready = availability(samples(folder / "probe.jsonl", ident), origin, lambda r: r["ok"] is True)
    writes = availability(samples(folder / "apply.jsonl", ident), origin, lambda r: r["outcome"] == "acked")
    data = {"status": "unobserved", "recovery_s": None}
    if (folder / "data.json").exists():
        d = load(folder / "data.json")
        same_arm(d, ident)
        latency = elapsed(origin, d["observed"])
        data = {"status": d["status"], "recovery_s": latency if d["status"] == "reconciled" else None,
                "verdict_observed_s": latency, "snapshot_id": d["snapshot_id"], "observed": d["observed"]}
    return {**ident, "origin": origin, "time_basis": "runner observation of armed commit to observed response/verdict",
            "api_readiness": ready, "application_post": writes, "data": data, "canary_gate": gate(analysis_run, analysis_uid)}
