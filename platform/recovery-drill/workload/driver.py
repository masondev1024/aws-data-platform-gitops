"""Compare two isolated 10,000-application cohorts against the same raffle service."""

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import time

from common import SIZE, TOTAL, canonical, digest, load, logical_id, pair, require, save, valid_run, write_once
import source
import traffic


def identity(args, arm):
    return {"session_id": args.session, "run_id": args.run_id, "arm": arm,
            "topic": f"raffle.{args.session}.{args.run_id}.{arm}"}


def inspect_arm(folder, ident):
    oracle = load(folder / "oracle.json")
    applied = load(folder / "apply.json")
    for evidence in (oracle, applied):
        require(all(evidence.get(k) == v for k, v in ident.items()), "cohort identity mismatch")
    require(applied["submitted"] == applied["acknowledged"] == oracle["unique_entries"] == TOTAL,
            "incomplete HTTP acknowledgements or source ledger")
    raw = (folder / "source.jsonl").read_bytes()
    require(digest(raw) == oracle["source_sha256"], "changed MySQL manifest")
    rows = [json.loads(line) for line in raw.splitlines()]
    keys = [(r["logical_user"], r["logical_item"]) for r in rows]
    require(keys == [(u, i) for u in range(1, SIZE + 1) for i in range(1, SIZE + 1)]
            and digest(canonical(keys).encode()) == oracle["normalized_sha256"], "changed normalized IDs")
    require(all(r["logical_entry"] == n for n, r in enumerate(rows, 1)), "invalid logical mapping")
    seen = set()
    with (folder / "apply.jsonl").open() as journal:
        for line in journal:
            row = json.loads(line)
            seq = row["sequence"]
            require(all(row.get(k) == v for k, v in ident.items()) and
                    type(seq) is int and 0 <= seq < TOTAL and seq not in seen and
                    row["logical_entry"] == logical_id(*pair(seq)) and
                    row["http_status"] == 200 and row["outcome"] == "acked", "unmatched HTTP receipt")
            seen.add(seq)
    require(len(seen) == TOTAL, "incomplete HTTP receipt journal")
    return oracle, applied, rows


def compare(args, root):
    runs = [inspect_arm(root / arm, identity(args, arm)) for arm in ("baseline", "candidate")]
    (b, ba, br), (c, ca, cr) = runs
    require(b["normalized_sha256"] == c["normalized_sha256"], "different application populations")
    for field in ("offered_rate_per_s", "workers", "api_target_sha256", "writer_target_sha256"):
        require(ba[field] == ca[field], "offered workload differs between arms")
    for field in ("event_id", "entry_id", "item_id", "user_id"):
        require({r[field] for r in br}.isdisjoint(r[field] for r in cr), "overlapping physical cohorts")
    return {"session_id": args.session, "run_id": args.run_id, "matched_logical_pairs": TOTAL,
            "normalized_sha256": b["normalized_sha256"], "baseline": ba, "candidate": ca}


def integer(lo, hi):
    def parse(value):
        n = int(value)
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"expected {lo}..{hi}")
        return n
    return parse


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--session", default=os.getenv("DRILL_SESSION_ID"), required=not os.getenv("DRILL_SESSION_ID"))
    cli.add_argument("--run-id", required=True)
    cli.add_argument("--arm", choices=("baseline","candidate"))
    cli.add_argument("--output-dir", required=True, type=Path)
    cli.add_argument("--deadline-seconds", type=integer(1,7200), default=1200)
    cli.add_argument("--deadline-epoch", type=int, help="absolute runner cleanup cutoff (Unix seconds)")
    cmd = cli.add_subparsers(dest="command", required=True)
    for name in ("seed","oracle","compare"):
        cmd.add_parser(name)
    mark = cmd.add_parser("mark-fault")
    mark.add_argument("--commit", required=True, type=Path, help="extracted RAFFLE_SINK_COMMIT object")
    timing = cmd.add_parser("timeline")
    timing.add_argument("--analysis-run", type=Path)
    timing.add_argument("--analysis-uid")
    for name in ("apply", "probe"):
        sub = cmd.add_parser(name)
        sub.add_argument("--base-url", required=True, type=traffic.endpoint)
        sub.add_argument("--ca", help="custom HTTPS CA certificate PEM, when needed")
        if name == "apply":
            sub.add_argument("--workers", type=integer(1,16), default=4)
            sub.add_argument("--rate", type=integer(1,200), default=25, help="planned applications per second")
        else:
            sub.add_argument("--seconds", type=integer(1,7100), default=300)
            sub.add_argument("--interval", type=integer(1,30), default=1)
    sub = cmd.add_parser("confirm-data")
    sub.add_argument("--readback", required=True, type=Path)
    args = cli.parse_args(argv)
    if args.command != "compare" and args.arm is None:
        cli.error("--arm required for arm-specific evidence")
    os.umask(0o077)
    # An interrupted load may have committed the last POST. Never resend it.
    signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
    budget = args.deadline_seconds
    if args.deadline_epoch is not None:
        budget = min(budget, int(args.deadline_epoch - time.time()))
        if budget < 1:
            cli.error("cleanup cutoff reached")
    signal.alarm(budget)
    try:
        valid_run(args.session)
        root = args.output_dir / valid_run(args.run_id)
        if args.command == "compare":
            result = compare(args, root)
        else:
            ident = identity(args, args.arm)
            folder = root / args.arm
            if args.command == "seed":
                folder.mkdir(mode=0o700, parents=True, exist_ok=False)
                save(folder / "identity.json", ident)
                result = {**ident, **source.seed(args.session, args.run_id, args.arm)}
                save(folder / "seed.json", result)
            else:
                require(load(folder / "identity.json") == ident, "directory belongs to a different arm")
                if args.command == "apply":
                    require(load(folder / "seed.json")["items"] == 100, "fixture incomplete")
                    result = traffic.apply(args, ident, folder)
                    save(folder / "apply.json", result)
                    require(result["acknowledged"] == TOTAL, "some POSTs not acknowledged; inspect source independently")
                elif args.command == "oracle":
                    result = source.export(args.session, args.run_id, args.arm, folder)
                elif args.command == "probe":
                    result = traffic.probe(args, ident, folder)
                elif args.command == "mark-fault":
                    from timing import mark_fault
                    result = mark_fault(folder, ident, args.commit)
                else:
                    from timing import confirm_data, timeline
                    if args.command == "confirm-data":
                        result = confirm_data(folder, ident, args.readback)
                    else:
                        result = timeline(folder, ident, args.analysis_run, args.analysis_uid)
                        write_once(folder / "timeline.json", (canonical(result) + "\n").encode(), derived=True)
        print(canonical(result), flush=True)
        return 0
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        # DB, HTTP and parse errors may carry raw parameters; keep operator output bounded.
        print(f"{args.command} failed ({type(exc).__name__}): " +
              (str(exc) if type(exc) is ValueError else "check inputs and existing evidence"), file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"{args.command} failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    raise SystemExit(main())
