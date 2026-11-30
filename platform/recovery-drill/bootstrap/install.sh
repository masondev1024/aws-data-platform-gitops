#!/bin/bash
set -euo pipefail
umask 077
[[ "$(id -u)" == 0 && "$(uname -sm)" == 'Linux x86_64' ]]
. /etc/os-release
[[ "$ID" == amzn && "$VERSION_ID" == 2023 ]]
base=/opt/recovery-drill
install -d -m 0700 "$base"/{bootstrap-state,bin,releases,evidence}
command -v aws curl sha256sum flock >/dev/null
exec 9>"$base/bootstrap-state/install.lock"
flock -x 9
work=$(mktemp -d "$base/bootstrap-state/install.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
for name in install.py bundle.py requirements.lock; do
  tar -xzOf "$1" "tree/platform/recovery-drill/bootstrap/$name" > "$work/$name"
done
# AL2023 uses the AMI's release-pinned, GPG-checked repositories.
dnf -qy --setopt=gpgcheck=1 install python3.11 python3.11-pip git openssl jq perl-Digest-SHA >/dev/null
export PATH="$base/venv/bin:$base/bin:/usr/local/bin:/usr/bin:/bin"
if [[ ! -x "$base/venv/bin/python" ]]; then
  /usr/bin/python3.11 -m venv "$base/venv"
fi
"$base/venv/bin/pip" --isolated --disable-pip-version-check install --quiet --no-cache-dir \
  --only-binary=:all: --require-hashes --index-url https://pypi.org/simple -r "$work/requirements.lock"
"$base/venv/bin/pip" check >/dev/null
PYTHONDONTWRITEBYTECODE=1 "$base/venv/bin/python" "$work/install.py" "$@"
