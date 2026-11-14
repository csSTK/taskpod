#!/usr/bin/env bash
# Creates a kind cluster with a Taskpod M1 install and one seeded user.
#
# Required environment:
#   TASKPOD_E2E_REPO            owner/name of the test repository
#   TASKPOD_E2E_APP_ID          GitHub App id (App installed on the test repo)
#   TASKPOD_E2E_APP_KEY_FILE    path to the App's private key (.pem)
#   TASKPOD_E2E_CLAUDE_TOKEN_FILE  file with a token from `claude setup-token`
# Optional:
#   TASKPOD_E2E_CLUSTER (default taskpod-e2e), TASKPOD_E2E_USER (default e2e)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
CLUSTER="${TASKPOD_E2E_CLUSTER:-taskpod-e2e}"
USER_SUBJECT="${TASKPOD_E2E_USER:-e2e}"
: "${TASKPOD_E2E_REPO:?}" "${TASKPOD_E2E_APP_ID:?}" "${TASKPOD_E2E_APP_KEY_FILE:?}" "${TASKPOD_E2E_CLAUDE_TOKEN_FILE:?}"

kind get clusters | grep -qx "$CLUSTER" || kind create cluster --name "$CLUSTER"
kubectl config use-context "kind-$CLUSTER" >/dev/null

docker build -t taskpod-runner:dev "$ROOT/runner"
docker build -t taskpod-runner-wavework:dev -f "$ROOT/runner/Dockerfile.wavework" "$ROOT/runner"
docker build -t taskpod-orchestrator:dev "$ROOT/orchestrator"
kind load docker-image --name "$CLUSTER" taskpod-runner:dev taskpod-runner-wavework:dev taskpod-orchestrator:dev

kubectl apply -f "$ROOT/deploy/dev/00-namespaces.yaml" -f "$ROOT/deploy/dev/10-rbac.yaml"

# Generated once and kept across re-runs, like the chart's `lookup` in M3.
if ! kubectl -n taskpod-system get secret taskpod-postgres >/dev/null 2>&1; then
  kubectl -n taskpod-system create secret generic taskpod-postgres \
    --from-literal=password="$(openssl rand -hex 24)"
fi
PG_PASSWORD="$(kubectl -n taskpod-system get secret taskpod-postgres -o jsonpath='{.data.password}' | base64 -d)"
MASTER_KEY="$(kubectl -n taskpod-system get secret taskpod-config -o jsonpath='{.data.TASKPOD_MASTER_KEY}' 2>/dev/null | base64 -d || true)"
MASTER_KEY="${MASTER_KEY:-$(openssl rand -base64 32)}"

kubectl -n taskpod-system create secret generic taskpod-config --dry-run=client -o yaml \
  --from-literal=TASKPOD_DATABASE_URL="postgresql+asyncpg://taskpod:${PG_PASSWORD}@taskpod-postgres:5432/taskpod" \
  --from-literal=TASKPOD_MASTER_KEY="$MASTER_KEY" \
  --from-literal=TASKPOD_GITHUB_APP_ID="$TASKPOD_E2E_APP_ID" \
  --from-file=TASKPOD_GITHUB_APP_PRIVATE_KEY="$TASKPOD_E2E_APP_KEY_FILE" \
  --from-literal=TASKPOD_ALLOWED_REPOS="$TASKPOD_E2E_REPO" \
  --from-literal=TASKPOD_RUNNER_IMAGE="taskpod-runner:dev" \
  --from-literal=TASKPOD_RUNNER_IMAGE_WAVEWORK="taskpod-runner-wavework:dev" \
  --from-literal=TASKPOD_SUBMIT_USER="$USER_SUBJECT" \
  | kubectl apply -f -

kubectl apply -f "$ROOT/deploy/dev/20-postgres.yaml"
kubectl -n taskpod-system rollout status statefulset/taskpod-postgres --timeout=180s
kubectl apply -f "$ROOT/deploy/dev/30-orchestrator.yaml"
kubectl -n taskpod-system rollout restart deployment/taskpod
kubectl -n taskpod-system rollout status deployment/taskpod --timeout=180s

# Seed the test user; the token goes through stdin, never through argv.
kubectl -n taskpod-system exec -i deploy/taskpod -- taskpod seed-user --subject "$USER_SUBJECT" \
  < "$TASKPOD_E2E_CLAUDE_TOKEN_FILE"
echo "kind-$CLUSTER ready"
