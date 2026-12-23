# Install matrix (M5)

BUILD_SPEC §18, M5: run the end-to-end suite on kind, on one managed cloud cluster, and on one
on-prem or self-managed cluster, and record the results for each.

So far, only kind has been run, with two network plugins: kindnet (the default) and Calico. The
managed cloud and on-prem runs are deferred past v1 (decided with the project owner). The checklist below says how to do them.

## Results

These results hold for the version in the table. The suite has not been recorded for a later release.

| | kind + kindnet | kind + Calico | Managed cloud | On-prem / self-managed |
| --- | --- | --- | --- | --- |
| Date | 2026-11-17 | 2026-11-17 | open | open |
| Taskpod version | before v0.1.0 | before v0.1.0 | | |
| Kubernetes | v1.37.0 | v1.37.0 | | |
| Network plugin | kindnet v20260820 | Calico v3.31.2 | | |
| NetworkPolicy enforced | **no** (egress not enforced) | yes | | |
| Isolation | plain; gVisor 20251110.0 in M3 test 3 | plain; gVisor 20251110.0 in M3 test 3 | | |
| Preflight | ok, 2 warnings (runtime class, NetworkPolicy) | ok, 1 warning (runtime class) | | |
| Suites run | M3 1, 2, 4; M4 | M1, M1b, M2, M3, M4 (all) | | |
| Result | **8/8 passed** | **28/28 passed** | | |

### kind + kindnet

Fresh cluster, `helm install` with only the required values, ready in 109 s.

```
Taskpod preflight (full), 2026-11-17T08:51:15+00:00          ok=true
  pass kubernetes_version      v1.37.0
  warn runtime_class           no Kata or gVisor RuntimeClass; sandboxes share the node kernel
  pass dns_git_host            github.com
  pass sandbox_access          can create Jobs and Secrets in taskpod-sandbox
  warn networkpolicy_enforced  a direct connection from the sandbox was NOT blocked
  pass egress_proxy            the proxy allows api.anthropic.com and denies other hosts
```

Tests passed: M3 1 (fresh install, task through the UI), 2 (readable preflight failure), 4 (the
proxy allowlist; preflight warns about NetworkPolicy and the task page shows the warning), and
M4 1, 2, 3, 5, 6.

While getting this run to work, three problems turned up and were fixed:
- Squid was OOM-killed at start (fixed: `max_filedescriptors`).
- The pre-upgrade hook failed on the broken proxy that the upgrade itself would replace (fixed:
  it now warns).
- An egress probe miscounted Squid's HTTP 403 as success (fixed: a test bug).

### kind + Calico

Fresh cluster with Calico v3.31.2 instead of kindnet.

```
Taskpod preflight (full), 2026-11-17T09:23:58+00:00          ok=true
  pass kubernetes_version      v1.37.0
  warn runtime_class           no Kata or gVisor RuntimeClass; sandboxes share the node kernel
  pass dns_git_host            github.com
  pass sandbox_access          can create Jobs and Secrets in taskpod-sandbox
  pass networkpolicy_enforced  a direct connection from the sandbox was blocked
  pass egress_proxy            the proxy allows api.anthropic.com and denies other hosts
```

All suites passed: M1 (8), M1b (5), M2 (3), M3 (7), M4 (5). The orchestrator and runner unit
suites (75 and 33 tests) passed as well. gVisor 20251110.0 was installed for M3 test 3: a task
ran under it and recorded `isolation = gvisor`.

The first run failed M3 test 7 and, as a consequence, the M1 and M1b tests after it. Two bugs
were found and fixed:
- **Uninstall cleanup lacked a permission.** The cleanup hook could not delete the preflight
  ConfigMap, which blocked `helm uninstall`. Fixed by granting the right; the hook is now also
  best-effort, so it can never block an uninstall.
- **Admin password after a reinstall.** After uninstall and reinstall on the kept volume, the
  `admin` password in Postgres no longer matched the newly generated one. The orchestrator now
  resets it at startup.

The rerun of M3 test 7, M1b and M1 passed 14/14.

## Findings that became requirements

- **The network plugin must enforce NetworkPolicy egress rules.** kindnet, kind's default,
  creates the policies but does not enforce egress, so a sandbox can connect anywhere directly.
  Taskpod detects this: the preflight warns `networkpolicy_enforced` and the task page shows a
  warning. On such a cluster the egress allowlist is only advisory. Use Calico, Cilium, or your
  provider's policy-enforcing plugin.
- **The Mac must stay awake while the suite runs on a laptop.** A sleeping Mac freezes the Docker
  VM. That shows up as GitHub 401s (clock skew), dropped connections, and pods that seem to hang.
  Run the suite under `caffeinate -i`.

## Checklist for a managed cloud cluster (EKS, GKE, AKS)

1. **Cluster.** Kubernetes 1.27 or newer, a default StorageClass, and a network plugin that
   enforces NetworkPolicy:
   - **EKS:** VPC CNI with network policy turned on (`enableNetworkPolicy=true`), or Calico.
   - **GKE:** Dataplane V2.
   - **AKS:** Azure CNI with Azure or Cilium network policy.
2. **Isolation.** Optional. GKE Sandbox gives a gVisor RuntimeClass `gvisor`. On AKS, pod
   sandboxing gives Kata (`kata-mshv-vm-isolation`). EKS has no built-in RuntimeClass.
3. **Images.** The chart pulls the public images from `ghcr.io/csstk` by default. For your own
   builds in a private registry, set `image.*` and `image.pullSecrets`.
4. **Install.** Create the App Secret, then
   `helm install taskpod ./chart/taskpod -n taskpod-system --create-namespace -f values.yaml`.
   Use an Ingress with TLS, or run the tests through a port-forward with
   `auth.cookieSecure: false`.
5. **Seed the CLI test user.**
   `kubectl -n taskpod-system exec -i deploy/taskpod -c orchestrator -- taskpod seed-user --subject e2e < claude-token.txt`
6. **Run the suite.** Point `kubectl` at the cluster, then
   `TASKPOD_E2E=1 TASKPOD_E2E_CNI=calico pytest tests/e2e -v`.
   - Set `TASKPOD_E2E_CNI=calico` for any plugin that enforces NetworkPolicy. It only selects
     the enforcing branch of M3 test 4.
   - Skip M3 test 3 (`-k "not test_3"`). Its gVisor install script only works on kind. On GKE
     Sandbox, check isolation by hand instead: a task's `isolation` should be `gvisor`.
7. **Record the results** in the table above:
   - the Kubernetes version (`kubectl version`);
   - the network plugin;
   - the isolation mode of a task;
   - the preflight report:
     `kubectl -n taskpod-system get cm taskpod-preflight -o jsonpath='{.data.report\.json}'`;
   - the test results.

## Checklist for an on-prem or self-managed cluster (k3s, kubeadm, RKE2, OpenShift)

The same steps, plus:

- **k3s.** Its default flannel does not enforce NetworkPolicy, but k3s's built-in network policy
  controller does (it's on by default). Check the preflight result.
- **OpenShift.** The restricted SCC assigns UIDs. The runner expects uid 10001; test with an SCC
  that allows it, or give the sandbox service account `nonroot-v2`.
- **Behind a corporate proxy.** The egress proxy needs a route to `api.anthropic.com`,
  `platform.claude.com` and the Git host. Squid has no upstream proxy configured; add a
  `cache_peer` to `squid.conf` in the chart if you need one.
- **GitHub Enterprise.** Set `git.host`. Set `git.apiHost` if the API is on another host: Taskpod then
  calls `https://<git.apiHost>/api/v3`, or for GitHub Enterprise Cloud with data residency
  (`api.<name>.ghe.com`) the host without a path.
