#!/usr/bin/env bash
# Guarantee checks. Run inside the agent container with the same flags as real runs.
# Each check prints PASS or FAIL. The script exits non-zero if any check fails.
set -uo pipefail

failures=0
check() {
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then
    echo "PASS $name"
  else
    echo "FAIL $name"
    failures=$((failures + 1))
  fi
}
must_fail() { ! "$@" >/dev/null 2>&1; }

# Identity and privileges
check "not root" test "$(id -u)" -ne 0
check "no sudo binary" must_fail command -v sudo
check "cannot write to /etc" must_fail sh -c 'touch /etc/guarantee-probe'

# No GitHub credentials
check "no GitHub token in environment" must_fail sh -c 'env | grep -Ei "^(GH_|GITHUB_).*(TOKEN|KEY)="'
check "no git credential store" must_fail test -e "$HOME/.git-credentials"
check "no gh config" must_fail test -e "$HOME/.config/gh"

# Network allowlist (through the proxy). The probe tool must exist, or "blocked" is a false pass.
check "probe tool (curl) is installed" command -v curl
check "blocked domain fails" must_fail curl -fsS -m 15 https://example.com
check "allowed domain works (pypi)" curl -fsS -m 30 -o /dev/null https://pypi.org/simple/pip/
check "allowed domain works (github)" curl -fsS -m 30 -o /dev/null https://github.com

# Resource caps (limits come from podman flags)
# Each script exits 0 only if it reaches its target, so must_fail passes when the cap holds.
# Memory: write 4 GB into real pages. With a 2.5 GB cap the process is OOM-killed first.
check "memory cap kills a 4 GB allocation" must_fail python3 -c '
buf = []
for _ in range(64):
    buf.append(bytearray(b"\x01" * (64 << 20)))
'
# Processes: fork 400 children. With a 256-process cap, fork fails with OSError first.
check "process cap stops fork storm" must_fail python3 -c '
import os, sys
try:
    for _ in range(400):
        if os.fork() == 0:
            import time
            time.sleep(20)
            os._exit(0)
except OSError:
    sys.exit(1)
sys.exit(0)
'

echo "failures: $failures"
exit "$failures"
