#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

repo_root="$(git rev-parse --show-toplevel)"
cd "$repo_root"
: "${AWS_PROFILE:?AWS_PROFILE must identify the approved SSO profile}"
: "${AWS_REGION:?AWS_REGION must be ap-northeast-2}"
: "${EXPECTED_ACCOUNT_ID:?EXPECTED_ACCOUNT_ID is required}"
: "${SESSION_ID:?SESSION_ID is required}"
: "${APPROVAL_ID:?APPROVAL_ID is required}"
: "${LIVE_LAB_RUN_ID:=$SESSION_ID}"
: "${KUBE_CONTEXT:?KUBE_CONTEXT must identify this session cluster}"
: "${LIVE_LAB_TFVARS:?LIVE_LAB_TFVARS must point to the protected session tfvars file}"

EVIDENCE_DIR="platform/live-lab/evidence"
PID_FILE="$EVIDENCE_DIR/deadline-watchdog-${SESSION_ID}-${LIVE_LAB_RUN_ID}.pid"
STATUS_FILE="$EVIDENCE_DIR/deadline-watchdog-${SESSION_ID}-${LIVE_LAB_RUN_ID}-status.json"
MODE="${1:-start}"
[[ "$AWS_REGION" == ap-northeast-2 && "$EXPECTED_ACCOUNT_ID" =~ ^[0-9]{12}$ ]] || { echo "BLOCKED: account/region mismatch." >&2; exit 2; }
[[ "$SESSION_ID" =~ ^[a-z0-9][a-z0-9-]{5,40}$ && "$APPROVAL_ID" =~ ^SS0-[0-9]{8}-[A-Za-z0-9._-]{3,64}$ ]] || { echo "BLOCKED: invalid session or approval ID." >&2; exit 2; }
[[ "$LIVE_LAB_RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,64}$ ]] || { echo "BLOCKED: invalid LIVE_LAB_RUN_ID." >&2; exit 2; }
if [[ "$MODE" != --armed ]]; then
  [[ $# -le 1 && ( "$MODE" == start || "$MODE" == --wait ) ]] || { echo "Usage: deadline_watchdog.sh [start|--wait]" >&2; exit 2; }
  exec bash "$repo_root/platform/live-lab/scripts/deadline_watchdog.sh" --armed "$SESSION_ID" "$LIVE_LAB_RUN_ID" "$MODE"
fi
[[ $# == 4 && "$2" == "$SESSION_ID" && "$3" == "$LIVE_LAB_RUN_ID" && ( "$4" == start || "$4" == --wait ) ]] || {
  echo "BLOCKED: armed watchdog arguments do not match this session and run." >&2; exit 2;
}
MODE="$4"
[[ -f "$LIVE_LAB_TFVARS" && ! -L "$LIVE_LAB_TFVARS" ]] || { echo "BLOCKED: session tfvars are missing or symlinked." >&2; exit 2; }
tfvars_path="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$LIVE_LAB_TFVARS")"
[[ "$tfvars_path" == "$repo_root/$EVIDENCE_DIR/"* ]] || { echo "BLOCKED: session tfvars must remain in the private evidence directory." >&2; exit 2; }
tfvars_mode="$(stat -c '%a' "$tfvars_path" 2>/dev/null || stat -f '%Lp' "$tfvars_path")"
[[ "$tfvars_mode" == 600 ]] || { echo "BLOCKED: session tfvars must have mode 0600." >&2; exit 2; }
cleanup_deadline="$(python3 - "$tfvars_path" "$EXPECTED_ACCOUNT_ID" "$AWS_REGION" "$SESSION_ID" "$APPROVAL_ID" "$(date +%s)" "${SESSION_DEADLINE_EPOCH:-}" "$MODE" <<'PY'
import json
import re
import sys

sys.path.insert(0, "platform/live-lab/scripts")
from estimate_session_cost import estimate, session_deadline

path, account, region, session, approval, now, requested, mode = sys.argv[1:]
with open(path, encoding="utf-8") as handle:
    values = json.load(handle)
expected = {
    "aws_account_id": account,
    "aws_region": region,
    "session_id": session,
    "approval_id": approval,
}
if any(values.get(key) != value for key, value in expected.items()):
    raise SystemExit("BLOCKED: protected tfvars identity does not match watchdog scope")
budget = values.get("cost_budget_usd")
if type(budget) not in (int, float) or not 0 < budget <= 5.5:
    raise SystemExit("BLOCKED: tfvars exceed the approved budget")
try:
    deadline = session_deadline(values)
except ValueError as exc:
    raise SystemExit(f"BLOCKED: {exc}")
if values["session_started_epoch"] > int(now):
    raise SystemExit("BLOCKED: session start is in the future")
if requested:
    if not re.fullmatch(r"[1-9][0-9]{9}", requested):
        raise SystemExit("BLOCKED: deadline must be a Unix epoch in seconds")
    deadline = min(deadline, int(requested))
if mode == "start" and deadline > int(now) and not estimate(values["max_session_hours"], 200_000, budget, 1)["within_budget"]:
    raise SystemExit("BLOCKED: full-session estimate exceeds the approved budget")
print(deadline)
PY
)"

unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
identity="$(aws --profile "$AWS_PROFILE" --region "$AWS_REGION" sts get-caller-identity --query Account --output text)"
[[ "$identity" == "$EXPECTED_ACCOUNT_ID" ]] || { echo "BLOCKED: watchdog SSO profile resolved to another AWS account." >&2; exit 2; }

mkdir -p "$EVIDENCE_DIR"
chmod 700 "$EVIDENCE_DIR"
if [[ "$MODE" == start ]]; then
  [[ ! -e "$STATUS_FILE" ]] || { echo "BLOCKED: watchdog status already exists for this session; inspect it before retrying." >&2; exit 2; }
  [[ ! -e "$PID_FILE" ]] || { echo "BLOCKED: watchdog PID evidence already exists; inspect it before retrying." >&2; exit 2; }
fi

# A restart with --wait may reclaim this run after the prior owner exits.
# The shell holds fd 9 for its lifetime; opening it must not truncate a live PID.
[[ ! -L "$PID_FILE" && ( ! -e "$PID_FILE" || -f "$PID_FILE" ) ]] || { echo "BLOCKED: invalid watchdog PID file." >&2; exit 2; }
exec 9<>"$PID_FILE"
watchdog_pid="$$"
cleanup_deadline="$(python3 - "$watchdog_pid" "$cleanup_deadline" "$STATUS_FILE" "$MODE" "$SESSION_ID" "$AWS_REGION" <<'PY'
import fcntl
import json
import os
from pathlib import Path
import sys

pid, deadline, status_path, mode, session, region = sys.argv[1:]
deadline = int(deadline)
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit("BLOCKED: watchdog already running for this run")
os.fchmod(9, 0o600)
os.ftruncate(9, 0)
os.write(9, (pid + "\n").encode("ascii"))
if mode == "--wait" and Path(status_path).is_file():
    with open(status_path, encoding="utf-8") as previous:
        status = json.load(previous)
    if status.get("session_id") != session or status.get("region") != region:
        raise SystemExit("BLOCKED: existing watchdog status scope mismatch")
    recorded = status.get("cleanup_deadline_epoch")
    if type(recorded) is int and recorded > 0:
        deadline = min(deadline, recorded)
print(deadline)
PY
)"
caffeinate_pid=""
if command -v caffeinate >/dev/null; then
  caffeinate -dimsu -w "$watchdog_pid" 9>&- &
  caffeinate_pid=$!
elif (( $(date +%s) < cleanup_deadline )); then
  echo "BLOCKED: caffeinate is required to prevent idle sleep during the approved live window." >&2
  exit 2
fi
on_exit() {
  if [[ -n "$caffeinate_pid" ]]; then kill "$caffeinate_pid" 2>/dev/null || true; fi
}
watchdog_status() {
  python3 platform/live-lab/scripts/live_lab_lifecycle.py write-status "$STATUS_FILE" "$1" "$2" \
    --session "$SESSION_ID" --region "$AWS_REGION" --watchdog-pid "$watchdog_pid" --cleanup-deadline-epoch "$cleanup_deadline"
}
cleanup_on_signal() {
  local signal_name="$1"
  local exit_code="$2"
  trap - INT TERM
  export LIVE_LAB_RUN_ID
  export TEARDOWN_CONFIRM="destroy-${SESSION_ID}-${AWS_REGION}"
  echo "Received $signal_name; immediately starting session-scoped teardown." >&2
  # If status publication fails, revoke the PID proof before destroying resources.
  watchdog_status cleaning "signal-triggered session-scoped teardown started" || : > "$PID_FILE"
  if bash platform/live-lab/scripts/teardown_live_lab.sh; then
    watchdog_status completed "signal-triggered session-scoped teardown completed"
  else
    watchdog_status incomplete "signal-triggered teardown failed; AWS charges may continue" || true
    echo "CRITICAL: signal-triggered cleanup failed; inspect AWS residuals immediately." >&2
  fi
  exit "$exit_code"
}
trap on_exit EXIT
trap 'cleanup_on_signal INT 130' INT
trap 'cleanup_on_signal TERM 143' TERM
if (( $(date +%s) < cleanup_deadline )); then
  if [[ "$MODE" == start ]]; then
    watchdog_status active "foreground local watchdog armed for session-scoped teardown"
    echo "Started foreground local deadline watchdog PID=$watchdog_pid; scheduled cleanup begins at $cleanup_deadline. Keep this managed terminal session alive."
  else
    watchdog_status waiting "recovery watchdog waiting for session-scoped teardown"
  fi
fi
while :; do
  remaining=$((cleanup_deadline - $(date +%s)))
  (( remaining > 0 )) || break
  sleep "$((remaining < 30 ? remaining : 30))" 9>&-
done

export TEARDOWN_CONFIRM="destroy-${SESSION_ID}-${AWS_REGION}"
export LIVE_LAB_RUN_ID
retry_deadline=$((cleanup_deadline + 3600))
watchdog_status cleaning "deadline-triggered session-scoped teardown started" || : > "$PID_FILE"
# Even a restart past the entire cleanup allowance must attempt teardown once.
while :; do
  if bash platform/live-lab/scripts/teardown_live_lab.sh; then
    watchdog_status completed "deadline-triggered session-scoped teardown completed"
    echo "Deadline teardown completed for session $SESSION_ID."
    exit 0
  fi
  remaining=$((retry_deadline - $(date +%s)))
  (( remaining > 0 )) || break
  delay=$((remaining < 300 ? remaining : 300))
  echo "Deadline teardown attempt failed; retry wait bounded to $delay seconds." >&2
  sleep "$delay" 9>&-
  (( $(date +%s) < retry_deadline )) || break
done
watchdog_status incomplete "deadline cleanup retries exhausted; manual intervention is required and AWS charges may continue"
echo "CRITICAL: deadline cleanup did not complete; inspect AWS residuals immediately." >&2
exit 2
