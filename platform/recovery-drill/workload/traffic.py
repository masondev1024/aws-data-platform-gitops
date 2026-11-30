"""Bounded authenticated HTTP workload and writer-readiness sampling."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
import os
import re
from statistics import quantiles
import threading
import time
from urllib.parse import urlsplit

import requests

from common import EVENT, SIZE, TOTAL, canonical, digest, journal, logical_id, pair, require, stamp
from source import names, read_fixtures, writer_target


def endpoint(value):
    u = urlsplit(value)
    require(u.hostname and not u.username and not u.password and not u.query and not u.fragment
            and u.path in ("", "/"), "expected a base URL without credentials, path or query")
    require(u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")),
            "HTTPS required outside loopback")
    return value.rstrip("/")


def client(ca):
    s = requests.Session()
    s.trust_env = False
    s.verify = ca or True
    return s


def login(client, api, username, password):
    with client.get(api + "/login", timeout=8, allow_redirects=False) as response:
        require(response.status_code == 200, "login page unavailable")
        csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', response.text)
        require(csrf, "missing pre-login CSRF token")
    with client.post(api + "/api/login", json={"username": username, "password": password},
                     headers={"X-CSRFToken": csrf[1], "Referer": api + "/login"},
                     timeout=8, allow_redirects=False) as response:
        require(response.status_code == 200, "fixture login failed")
        body = response.json()
        require(body.get("status") == "success" and isinstance(body.get("csrf_token"), str)
                and body["csrf_token"], "missing authenticated CSRF token")
    if api.startswith("https://"):
        require(any(c.name == "session" and c.secure for c in client.cookies), "expected Secure session cookie")
    return {"X-CSRFToken": body["csrf_token"], "Referer": api + "/"}


def attempt(client, api, headers, item):
    start = stamp()
    try:
        with client.post(api + "/api/apply", json={"item_id": item}, headers=headers,
                         timeout=8, allow_redirects=False) as response:
            status = response.status_code
            try:
                data = response.json()
                ok = isinstance(data, dict) and data.get("status") == "success" and data.get("event_type") == EVENT
            except ValueError:
                ok = False
            outcome = "acked" if status == 200 and ok else "unexpected_response"
    except requests.RequestException:
        status, outcome = None, "transport_unknown"
    return {"started": start, "finished": stamp(), "http_status": status, "outcome": outcome}


def apply(args, identity, folder):
    api = endpoint(args.base_url)
    users, physical_items = read_fixtures(args.session, args.run_id, args.arm)
    require(len(users) == SIZE, "user count mismatch")
    items = {i: physical for physical, i in physical_items.items()}
    usernames = names(args.session, args.run_id, args.arm, "u")
    password = os.environ["TEST_PASSWORD"]
    lags, latency = [], []
    accepted = 0
    with journal(folder / "apply.jsonl") as stream, ExitStack() as stack:
        clients = [stack.enter_context(client(args.ca)) for _ in usernames]
        with ThreadPoolExecutor(min(4, args.workers)) as auth:
            headers = list(auth.map(lambda t: login(t[0], api, t[1], password), zip(clients, usernames)))
        locks = [threading.Lock() for _ in usernames]
        origin = time.monotonic_ns()
        def submit(seq):
            user, item = pair(seq)
            with locks[user-1]:
                result = attempt(clients[user-1], api, headers[user-1], items[item])
            return {**identity, "sequence": seq, "logical_entry": logical_id(user, item),
                    "scheduled_ns": origin + seq * 1_000_000_000 // args.rate, **result}
        def record(done):
            nonlocal accepted
            for f in done:
                row = f.result()
                stream.write(canonical(row) + "\n")
                accepted += row["outcome"] == "acked"
                lags.append((row["started"]["mono_ns"] - row["scheduled_ns"]) / 1e6)
                latency.append((row["finished"]["mono_ns"] - row["started"]["mono_ns"]) / 1e6)
        with ThreadPoolExecutor(args.workers) as pool:
            pending = set()
            for seq in range(TOTAL):
                if len(pending) >= args.workers:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    record(done)
                due = origin + seq * 1_000_000_000 // args.rate
                time.sleep(max(0, (due - time.monotonic_ns()) / 1e9))
                pending.add(pool.submit(submit, seq))
            record(pending)
    return {**identity, "users": SIZE, "items": SIZE, "submitted": len(latency), "acknowledged": accepted,
            "api_target_sha256": digest(api.encode()), "writer_target_sha256": writer_target(),
            "offered_rate_per_s": args.rate, "workers": args.workers, "retries": 0,
            "elapsed_s": (time.monotonic_ns() - origin)/1e9,
            "dispatch_lag_p95_ms": quantiles(lags, n=100, method="inclusive")[94],
            "http_p95_ms": quantiles(latency, n=100, method="inclusive")[94]}


def probe(args, identity, folder):
    api = endpoint(args.base_url)
    stop = time.monotonic() + args.seconds
    samples = 0
    with journal(folder / "probe.jsonl") as stream, client(args.ca) as session:
        while time.monotonic() < stop:
            start = stamp()
            status = None
            try:
                with session.get(api + "/readyz", timeout=2, allow_redirects=False) as response:
                    status = response.status_code
                    ready = status == 200 and response.json().get("status") == "ready"
            except (requests.RequestException, ValueError, AttributeError):
                ready = False
            stream.write(canonical({**identity, "started": start, "finished": stamp(),
                                    "http_status": status, "ok": ready}) + "\n")
            samples += 1
            time.sleep(max(0, min(args.interval, stop-time.monotonic())))
    return {**identity, "sample_count": samples}
