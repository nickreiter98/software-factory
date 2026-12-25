# Sandbox (M1)

One agent run inside a locked container. The output is a patch file on disk. Nothing is pushed.

## Setup (once, on the Pi)

These need root, so run them yourself:

```bash
sudo apt install -y podman                  # rootless container runtime

# Let your user session delegate the memory controller, so per-run memory caps work.
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf
sudo systemctl daemon-reload
# Log out and back in (or reboot) so the delegation takes effect.
```

(The memory controller step is not needed: the kernel disables memory cgroups on this Pi, so per-process limits are used instead.)

Then log Claude in once, inside the volume the agent will use. Build the image first, then start an interactive session and type `/login` at its prompt:

```bash
podman build -t factory-agent sandbox/agent
podman volume create factory-claude
podman run -it --rm --network podman -v factory-claude:/home/agent/.claude \
  --entrypoint claude factory-agent
```

## Usage

```bash
sandbox/run.sh --guarantees                                   # must print all PASS
sandbox/run.sh <repo-url> <commit> <task.md> out/run-1        # one agent run
# out/run-1/run.patch is the result. Review it, then `git apply` it in a checkout.
```

## What each run enforces

| Guarantee | How |
| --- | --- |
| Not root, no privilege gain | `--user` 1000, `--cap-drop ALL`, `no-new-privileges` |
| No GitHub credentials | none are passed in; checked by `guarantees.sh` |
| Egress only to the allowlist | agent network is `--internal`; traffic goes via the tinyproxy filter in `proxy/filter` |
| Memory 2.5 GB per process, processes 256, 2 CPUs | `ulimit -v` in `run.sh`; podman limits in `run.sh` |
| Container is removed after the run | `--rm`; proxy stopped by a shell trap |

## Known limits

- Memory is capped per process, not for the whole container. The Pi's kernel boots with the memory cgroup disabled (`cgroup_disable=memory` in the device-tree bootargs), so `podman --memory` is unavailable. Many processes together could exceed 2.5 GB; the 256-process cap is the only backstop.
- The Claude login lives in the `factory-claude` volume. A misbehaving agent can read it and spend your Claude allowance. It cannot reach GitHub with it.
- `--dangerously-skip-permissions` is on because the container is the boundary. Permission prompts would stall a run.
- Verified end to end once: `run.sh` gave the agent the playground task (add an icon to `legal.html`), produced a patch, and the patch passed lint, types and all 14 tests on the `m0` branch. The guarantee checks pass 12 of 12 through `run.sh`.
- The agent's log shows a harmless "Claude configuration file not found" warning for `.claude.json`.
- Before a run, the login volume must be owned by uid 1000 as seen from inside the container. The login step was done with the wrong mapping; it was fixed by re-owning the volume with a helper container.
