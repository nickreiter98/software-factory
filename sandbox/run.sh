#!/usr/bin/env bash
# Run one agent in a sandbox and collect its patch.
#
#   sandbox/run.sh <repo-url> <commit> <task-file> <out-dir>
#   sandbox/run.sh --guarantees
#
# Needs: rootless podman, the one-time Claude login in the factory-claude volume (see README).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
NET=factory-agent-net
CLAUDE_VOLUME=factory-claude
# Limits per run. Memory is capped per process (ulimit -v, 2.5 GB), not per container:
# the Pi's kernel boots with the memory cgroup disabled, so podman --memory cannot be used.
LIMITS=(--pids-limit 256 --cpus 2)
WRAP=(bash -c 'ulimit -v 2621440; exec "$0" "$@"')
HARDENING=(--userns=keep-id:uid=1000,gid=1000 --cap-drop ALL --security-opt no-new-privileges --read-only
           --tmpfs /tmp:rw,size=512m --tmpfs /work:rw,size=2g
           --tmpfs /home/agent/.cache:rw,size=512m --tmpfs /home/agent/.npm:rw,size=512m
           --tmpfs /home/agent/.config:rw,size=64m)

podman image exists factory-agent || podman build -t factory-agent "$HERE/agent"
podman image exists factory-proxy || podman build -t factory-proxy "$HERE/proxy"
# The agent network has no DNS: podman's internal DNS cannot forward public names, and a resolver
# listed first would make the proxy's lookups fail. The agent reaches the proxy by IP (see start_proxy).
podman network exists "$NET" || podman network create --internal --disable-dns --subnet 10.90.0.0/24 "$NET" >/dev/null
podman volume exists "$CLAUDE_VOLUME" || podman volume create "$CLAUDE_VOLUME" >/dev/null

run_id="$(date +%s)-$RANDOM"
proxy="factory-proxy-$run_id"

start_proxy() {
  # The proxy sits on the default network (for the internet) and the internal network (for the agent).
  # The proxy needs a resolver that can look up public names. The internal network's DNS
  # (dns.podman) cannot, so the proxy gets the rootless default network's forwarder explicitly.
  # 169.254.1.1 is podman's default gateway for rootless networking; check it if podman changes.
  podman run -d --rm --name "$proxy" --dns 169.254.1.1 --network podman --network "$NET" factory-proxy >/dev/null
  # Do not start the agent until the proxy accepts connections; otherwise the first clone races it.
  for _ in $(seq 30); do
    podman logs "$proxy" 2>&1 | grep -q "Accepting connections" && break
    sleep 1
  done
  podman logs "$proxy" 2>&1 | grep -q "Accepting connections" || { echo "proxy did not start" >&2; exit 1; }
  # Listening is not enough: the first DNS lookup can fail while the network settles.
  for _ in $(seq 30); do
    podman exec "$proxy" getent hosts github.com >/dev/null 2>&1 && break
    sleep 1
  done
  podman exec "$proxy" getent hosts github.com >/dev/null 2>&1 || { echo "proxy cannot resolve github.com" >&2; exit 1; }
  trap 'podman logs "$proxy" > "${PROXY_LOG:-/dev/null}" 2>&1 || true; podman stop -t 2 "$proxy" >/dev/null 2>&1 || true' EXIT
  # The agent network has no DNS, so the agent addresses the proxy by its IP on that network.
  PROXY_IP="$(podman inspect -f "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" "$proxy")"
  [[ -n "$PROXY_IP" ]] || { echo "proxy has no address on $NET" >&2; exit 1; }
  agent_env=(-e HTTPS_PROXY=http://"$PROXY_IP":8888 -e HTTP_PROXY=http://"$PROXY_IP":8888
             -e NO_PROXY=localhost,127.0.0.1 -e CLAUDE_CONFIG_DIR=/home/agent/.claude)
}

if [[ "${1:-}" == "--guarantees" ]]; then
  start_proxy
  podman run --rm --name "agent-guarantees-$run_id" --network "$NET" "${LIMITS[@]}" "${HARDENING[@]}" \
    "${agent_env[@]}" -v "$CLAUDE_VOLUME":/home/agent/.claude factory-agent "${WRAP[@]}" /usr/local/bin/guarantees.sh
  exit $?
fi

repo_url="${1:?repo url}"; commit="${2:?commit}"; task="${3:?task file}"; out="${4:?out dir}"
mkdir -p "$out"
task_abs="$(realpath "$task")"; out_abs="$(realpath "$out")"

PROXY_LOG="$out_abs/proxy.log"
start_proxy
podman run --rm --name "agent-$run_id" --network "$NET" "${LIMITS[@]}" "${HARDENING[@]}" \
  "${agent_env[@]}" \
  -e REPO_URL="$repo_url" -e COMMIT="$commit" -e MODEL="${MODEL:-}" \
  -v "$CLAUDE_VOLUME":/home/agent/.claude \
  -v "$task_abs":/task/task.md:ro \
  -v "$out_abs":/out:rw \
  factory-agent "${WRAP[@]}" /usr/local/bin/agent-run.sh
echo "patch: $out_abs/run.patch"
