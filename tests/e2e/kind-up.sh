#!/usr/bin/env bash
# Creates a kind cluster and installs Taskpod with the Helm chart, plus one seeded test user.
#
# Required environment:
#   TASKPOD_E2E_REPO               owner/name of the test repository
#   TASKPOD_E2E_APP_ID             GitHub App id (App installed on the test repo)
#   TASKPOD_E2E_APP_KEY_FILE       path to the App's private key (.pem)
#   TASKPOD_E2E_CLAUDE_TOKEN_FILE  file with a token from `claude setup-token`
# Optional:
#   TASKPOD_E2E_CLUSTER (default taskpod-e2e), TASKPOD_E2E_USER (default e2e),
#   TASKPOD_E2E_SKIP_BUILD=1 to reuse the images already loaded
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
CLUSTER="${TASKPOD_E2E_CLUSTER:-taskpod-e2e}"
USER_SUBJECT="${TASKPOD_E2E_USER:-e2e}"
NS=taskpod-system
: "${TASKPOD_E2E_REPO:?}" "${TASKPOD_E2E_APP_ID:?}" "${TASKPOD_E2E_APP_KEY_FILE:?}" "${TASKPOD_E2E_CLAUDE_TOKEN_FILE:?}"

# TASKPOD_E2E_CNI=calico: replace kindnet, which does not enforce NetworkPolicy egress rules
# (DECISIONS.md, M3), with Calico, so the sandbox's default-deny is real.
CNI="${TASKPOD_E2E_CNI:-kindnet}"
CALICO_VERSION=v3.31.2
if ! kind get clusters | grep -qx "$CLUSTER"; then
  if [ "$CNI" = calico ]; then
    kind create cluster --name "$CLUSTER" --config - <<KIND
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
networking:
  disableDefaultCNI: true
  podSubnet: 192.168.0.0/16
KIND
    kubectl --context "kind-$CLUSTER" apply -f \
      "https://raw.githubusercontent.com/projectcalico/calico/${CALICO_VERSION}/manifests/calico.yaml" >/dev/null
    kubectl --context "kind-$CLUSTER" -n kube-system rollout status ds/calico-node --timeout=300s
  else
    kind create cluster --name "$CLUSTER"
  fi
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null

if [ "${TASKPOD_E2E_SKIP_BUILD:-}" != 1 ]; then
  docker build -t taskpod-runner:dev "$ROOT/runner"
  docker build -t taskpod-runner-wavework:dev -f "$ROOT/runner/Dockerfile.wavework" "$ROOT/runner"
  docker build -t taskpod-orchestrator:dev "$ROOT/orchestrator"
fi
kind load docker-image --name "$CLUSTER" taskpod-runner:dev taskpod-runner-wavework:dev taskpod-orchestrator:dev

# The only thing the chart needs up front: the GitHub App key.
kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n "$NS" create secret generic taskpod-github-app --dry-run=client -o yaml \
  --from-file=private-key="$TASKPOD_E2E_APP_KEY_FILE" | kubectl apply -f -

values="$(mktemp)"
trap 'rm -f "$values"' EXIT
cat > "$values" <<EOF
image:
  orchestrator: {repository: taskpod-orchestrator, tag: dev}
  runner: {repository: taskpod-runner, tag: dev}
  runnerWavework: {repository: taskpod-runner-wavework, tag: dev}
git:
  githubApp: {appId: "${TASKPOD_E2E_APP_ID}", privateKeySecretRef: taskpod-github-app}
  allowedRepos: [${TASKPOD_E2E_REPO}]
auth:
  cookieSecure: false   # the tests reach the task page over plain HTTP through port-forward
EOF
helm upgrade --install taskpod "$ROOT/chart/taskpod" -n "$NS" -f "$values" --wait --timeout 5m

# Seed the test user for the CLI-driven suites; the token goes through stdin, never argv.
kubectl -n "$NS" exec -i deploy/taskpod -c orchestrator -- taskpod seed-user --subject "$USER_SUBJECT" \
  < "$TASKPOD_E2E_CLAUDE_TOKEN_FILE"
echo "kind-$CLUSTER ready"
echo "Task page: kubectl -n $NS port-forward svc/taskpod 8080:8080, then http://localhost:8080"
echo "Admin password: kubectl -n $NS get secret taskpod-generated -o jsonpath='{.data.admin-password}' | base64 -d"
