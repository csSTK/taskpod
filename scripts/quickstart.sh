#!/usr/bin/env bash
# Try Taskpod on your machine: a local kind cluster with the published Taskpod chart.
#
#   scripts/quickstart.sh --repos 'your-org/*'      create the cluster and install (or upgrade)
#   scripts/quickstart.sh --down                     delete the cluster again
#
# Options: --version X.Y.Z (default: the newest chart), --cluster NAME (default: taskpod),
#          --calico (a network plugin that enforces NetworkPolicy, so the sandbox egress
#          allowlist is real; slower to start).
# Needs docker, kind, kubectl and helm. For a trial only: no TLS, and without --calico the
# sandboxes are not cut off from the network. See README "Install" for a real installation.
set -euo pipefail

CLUSTER=taskpod
VERSION=""
REPOS=""
CALICO=""
DOWN=""
NS=taskpod-system
CALICO_VERSION=v3.31.2
CHART=oci://ghcr.io/csstk/charts/taskpod

usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --repos) REPOS="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    --cluster) CLUSTER="$2"; shift 2 ;;
    --calico) CALICO=1; shift ;;
    --down) DOWN=1; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 2 ;;
  esac
done

for tool in docker kind kubectl helm; do
  command -v "$tool" >/dev/null || { echo "Install $tool first (see https://kind.sigs.k8s.io for kind)." >&2; exit 1; }
done
docker info >/dev/null 2>&1 || { echo "Docker is not running." >&2; exit 1; }

if [ -n "$DOWN" ]; then
  kind delete cluster --name "$CLUSTER"
  exit 0
fi
[ -n "$REPOS" ] || { echo "Name the repositories Taskpod may work on, e.g. --repos 'your-org/*'." >&2; usage 2; }

step() { printf '\n==> %s\n' "$*"; }

if grep -qx "$CLUSTER" <<<"$(kind get clusters 2>/dev/null)"; then
  step "Using the existing kind cluster $CLUSTER"
  # The network plugin is chosen when the cluster is created.
  if kubectl --context "kind-$CLUSTER" -n kube-system get daemonset calico-node >/dev/null 2>&1; then
    CALICO=1
  elif [ -n "$CALICO" ]; then
    echo "Cluster $CLUSTER runs without Calico, and --calico cannot add it. Delete the cluster first" \
      "(this removes the trial's data): scripts/quickstart.sh --down --cluster $CLUSTER" >&2
    exit 1
  fi
elif [ -n "$CALICO" ]; then
  step "Creating kind cluster $CLUSTER with Calico"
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
  step "Creating kind cluster $CLUSTER"
  kind create cluster --name "$CLUSTER"
fi
CTX="kind-$CLUSTER"

# --set-json keeps each pattern a string (owner/* would otherwise be fine, but commas split).
repos_json="$(printf '%s' "$REPOS" | tr ',' '\n' | sed 's/^ *//; s/ *$//' | sed '/^$/d' \
  | sed 's/.*/"&"/' | paste -sd, -)"
step "Installing Taskpod ${VERSION:-(newest)} for [${REPOS}]"
helm upgrade --install taskpod "$CHART" ${VERSION:+--version "$VERSION"} \
  --kube-context "$CTX" -n "$NS" --create-namespace \
  --set-json "git.allowedRepos=[${repos_json}]" \
  --set auth.cookieSecure=false \
  --wait --timeout 10m

password="$(kubectl --context "$CTX" -n "$NS" get secret taskpod-generated \
  -o jsonpath='{.data.admin-password}' | base64 -d)"

cat <<NEXT

Taskpod is running in kind cluster $CLUSTER.

1. Open it:   kubectl --context $CTX -n $NS port-forward svc/taskpod 8080:8080
              then http://localhost:8080 and log in as admin / $password
2. Admin -> GitHub App -> Create GitHub App (GitHub asks you to confirm; it comes back here).
3. Admin -> Repositories: install the App on your repositories, import the ruleset it offers.
4. My token: paste a token from \`claude setup-token\` (run it on your own machine).
5. Tasks -> New task. The checklist on the Tasks page shows what is still missing.

This trial has no TLS$( [ -n "$CALICO" ] || printf ' and does not enforce the sandbox network allowlist (delete it and use --calico)').
Remove it with: scripts/quickstart.sh --down${CLUSTER:+ --cluster $CLUSTER}
NEXT
