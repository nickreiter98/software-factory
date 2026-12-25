#!/usr/bin/env bash
# Runs inside the agent container. Inputs: REPO_URL, COMMIT, /task/task.md. Output: /out/.
set -euo pipefail

: "${REPO_URL:?REPO_URL is required}"
: "${COMMIT:?COMMIT is required}"

git clone --quiet "$REPO_URL" /work/repo
cd /work/repo
git checkout --quiet "$COMMIT"

# The sandbox is the security boundary, so the agent runs without per-tool prompts.
# MODEL picks the model for this run (spec check, build or review); empty means the CLI default.
claude ${MODEL:+--model "$MODEL"} -p "$(cat /task/task.md)" --dangerously-skip-permissions \
  > /out/agent.log 2>&1 || echo "agent exited with status $?" >> /out/agent.log

git add -N .
git diff > /out/run.patch
git status --short > /out/status.txt
echo "patch bytes: $(wc -c < /out/run.patch)"
