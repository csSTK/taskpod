#!/usr/bin/env bash
# Installs gVisor (runsc) into the nodes of a kind cluster and creates RuntimeClass `gvisor`.
# For M3 test 3; real clusters install gVisor or Kata through their provider.
set -euo pipefail
CLUSTER="${1:-${TASKPOD_E2E_CLUSTER:-taskpod-e2e}}"
RELEASE="${GVISOR_RELEASE:-20251110.0}"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT

for node in $(kind get nodes --name "$CLUSTER"); do
  arch="$(docker exec "$node" uname -m)"
  url="https://storage.googleapis.com/gvisor/releases/release/${RELEASE}/${arch}"
  for bin in runsc containerd-shim-runsc-v1; do
    curl -fsSL "$url/$bin" -o "$tmp/$bin"
    curl -fsSL "$url/$bin.sha512" -o "$tmp/$bin.sha512"
    (cd "$tmp" && shasum -a 512 -c "$bin.sha512")
    docker cp "$tmp/$bin" "$node:/usr/local/bin/$bin"
    docker exec "$node" chmod 0755 "/usr/local/bin/$bin"
  done
  # containerd 2.x config: register the runsc runtime handler once.
  if ! docker exec "$node" grep -q 'runtimes.runsc' /etc/containerd/config.toml; then
    docker exec "$node" bash -c 'cat >> /etc/containerd/config.toml <<TOML

[plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
TOML'
    docker exec "$node" systemctl restart containerd
  fi
done
kubectl --context "kind-$CLUSTER" wait --for=condition=Ready nodes --all --timeout=120s >/dev/null
kubectl --context "kind-$CLUSTER" apply -f - <<'EOF2'
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: gvisor
handler: runsc
EOF2
echo "gVisor ${RELEASE} installed in kind-${CLUSTER}"
