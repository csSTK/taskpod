# Security policy

## Supported versions

Only the latest release gets security fixes. Upgrade to it before you report an issue, if you can.

## Reporting a vulnerability

Report vulnerabilities privately through GitHub:
[Report a vulnerability](https://github.com/csSTK/taskpod/security/advisories/new) (the
**Security** tab, then **Report a vulnerability**).

Please don't open a public issue for a vulnerability.

Include:

- the Taskpod version (chart and image tags);
- your Kubernetes distribution, network plugin and sandbox RuntimeClass, if any;
- the steps to reproduce the issue and what an attacker gains.

This is a project maintained by one person in their spare time. Expect a first reply within a week.
Fixes ship as a new release, and the advisory is published once the release is out.

## Scope

In scope, for example:

- a sandbox pod reaching hosts outside the egress allowlist, or other pods and the Kubernetes API;
- one user's task or session reading another user's Claude token or task data;
- getting around sign-in, sessions or the admin role in the web UI or API;
- a task's Git token being used beyond its one repository or the `claude/**` branches;
- secrets showing up in logs, the task page or the database unredacted.

Not a vulnerability on its own:

- the agent reading its own environment and mounted secrets during its task. This is a known
  limitation, described under [Security](README.md#security) in the README;
- sandboxes sharing the node kernel when no Kata or gVisor RuntimeClass is installed;
- problems that need cluster-admin access or control over the Taskpod install's own Helm values.
