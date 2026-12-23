"""Thin async wrapper around the official Kubernetes client.

The client is synchronous; every call runs in a worker thread. The reconcile loop only talks
to this class, so tests can replace it with an in-memory fake.
"""

from __future__ import annotations

import asyncio
import base64
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial

from kubernetes import client, config
from kubernetes.client.rest import ApiException

from taskpod.k8s.jobs import ANNOTATION_GIT_TOKEN_MINTED, CONTAINER, LABEL_TASK
from taskpod.k8s.watch import JobState, LogLine, PodState, job_state_from, parse_log, pod_state_from

# pod_logs(since=…) reads this much further back, for clock skew between the orchestrator and the node.
LOG_SINCE_MARGIN_SECONDS = 60
# The Kubernetes client waits forever by default, so a connection that died without a reset would
# stop the reconcile loop. REQUEST_TIMEOUT: connecting, and each wait for data. CALL_TIMEOUT_SECONDS:
# the whole call, with the client's own retries of reads. Both are far above what a slow API
# server needs; after a timeout the next tick tries again.
REQUEST_TIMEOUT = (10, 45)
CALL_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class SecretInfo:
    name: str
    task_id: str | None
    created: datetime
    annotations: dict[str, str]


def load_config() -> None:
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


class Cluster:
    def __init__(self, sandbox_namespace: str, system_namespace: str):
        self.sandbox_ns = sandbox_namespace
        self.system_ns = system_namespace
        self._core = client.CoreV1Api()
        self._batch = client.BatchV1Api()
        self._node = client.NodeV1Api()

    async def _call(self, fn, *args, **kwargs):
        return await self._in_thread(partial(fn, *args, _request_timeout=REQUEST_TIMEOUT, **kwargs))

    async def _in_thread(self, fn, *args):
        return await asyncio.wait_for(asyncio.to_thread(fn, *args), CALL_TIMEOUT_SECONDS)

    # Per-task Secrets and Jobs, sandbox namespace

    async def create_secret(self, manifest: dict) -> None:
        try:
            await self._call(self._core.create_namespaced_secret, self.sandbox_ns, manifest)
        except ApiException as exc:
            if exc.status != 409:
                raise

    async def create_job(self, manifest: dict) -> None:
        try:
            await self._call(self._batch.create_namespaced_job, self.sandbox_ns, manifest)
        except ApiException as exc:
            if exc.status != 409:
                raise

    async def set_secret_owner(self, secret_name: str, job: JobState) -> None:
        owner = {"apiVersion": "batch/v1", "kind": "Job", "name": job.name, "uid": job.uid}
        await self._call(
            self._core.patch_namespaced_secret, secret_name, self.sandbox_ns,
            {"metadata": {"ownerReferences": [owner]}},
        )

    async def update_git_token(self, secret_name: str, token: str, minted_at: str) -> None:
        body = {
            "metadata": {"annotations": {ANNOTATION_GIT_TOKEN_MINTED: minted_at}},
            "data": {"git-token": base64.b64encode(token.encode()).decode()},
        }
        await self._call(self._core.patch_namespaced_secret, secret_name, self.sandbox_ns, body)

    async def get_job(self, name: str) -> JobState | None:
        try:
            obj = await self._call(self._batch.read_namespaced_job, name, self.sandbox_ns)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return job_state_from(obj)

    async def set_job_deadline(self, name: str, seconds: int) -> None:
        """activeDeadlineSeconds may change while the Job runs; it counts from the Job's start."""
        await self._call(self._batch.patch_namespaced_job, name, self.sandbox_ns,
                         {"spec": {"activeDeadlineSeconds": seconds}})

    async def get_pod(self, job_name: str) -> PodState | None:
        pods = await self._call(
            self._core.list_namespaced_pod, self.sandbox_ns, label_selector=f"job-name={job_name}"
        )
        if not pods.items:
            return None
        newest = max(pods.items, key=lambda p: p.metadata.creation_timestamp)
        return pod_state_from(newest, CONTAINER)

    async def pod_logs(self, pod_name: str, since: datetime | None = None) -> list[LogLine]:
        """The runner's log lines; with `since`, only those from about then on (a few seconds
        earlier, against clock skew: the caller drops lines it already has)."""
        extra = {}
        if since is not None:  # the Python client has no sinceTime, only sinceSeconds
            age = (datetime.now(timezone.utc) - since).total_seconds()
            extra["since_seconds"] = max(1, math.ceil(age) + LOG_SINCE_MARGIN_SECONDS)
        try:
            raw = await self._call(
                self._core.read_namespaced_pod_log, pod_name, self.sandbox_ns,
                container=CONTAINER, timestamps=True, **extra,
            )
        except ApiException as exc:
            if exc.status in (400, 404):  # container not started yet, or pod gone
                return []
            raise
        return parse_log(raw)

    async def delete_job(self, name: str) -> None:
        try:
            await self._call(
                self._batch.delete_namespaced_job, name, self.sandbox_ns,
                propagation_policy="Foreground",
            )
        except ApiException as exc:
            if exc.status != 404:
                raise

    async def delete_secret(self, name: str) -> None:
        try:
            await self._call(self._core.delete_namespaced_secret, name, self.sandbox_ns)
        except ApiException as exc:
            if exc.status != 404:
                raise

    async def list_task_jobs(self) -> list[tuple[str, str]]:
        jobs = await self._call(self._batch.list_namespaced_job, self.sandbox_ns, label_selector=LABEL_TASK)
        return [(j.metadata.name, j.metadata.labels[LABEL_TASK]) for j in jobs.items]

    async def list_task_secrets(self) -> list[SecretInfo]:
        secrets = await self._call(
            self._core.list_namespaced_secret, self.sandbox_ns, label_selector=LABEL_TASK
        )
        return [
            SecretInfo(
                name=s.metadata.name,
                task_id=(s.metadata.labels or {}).get(LABEL_TASK),
                created=s.metadata.creation_timestamp,
                annotations=s.metadata.annotations or {},
            )
            for s in secrets.items
        ]

    async def get_secret_annotations(self, name: str) -> dict[str, str] | None:
        try:
            s = await self._call(self._core.read_namespaced_secret, name, self.sandbox_ns)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return s.metadata.annotations or {}

    # User token Secrets, system namespace

    async def read_user_secret(self, name: str) -> str | None:
        try:
            s = await self._call(self._core.read_namespaced_secret, name, self.system_ns)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        value = (s.data or {}).get("token")
        return base64.b64decode(value).decode() if value else None

    async def write_user_secret(self, name: str, stored: str) -> None:
        body = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name, "namespace": self.system_ns,
                         "labels": {"app.kubernetes.io/managed-by": "taskpod"}},
            "type": "Opaque",
            "stringData": {"token": stored},
        }
        try:
            await self._call(self._core.create_namespaced_secret, self.system_ns, body)
        except ApiException as exc:
            if exc.status != 409:
                raise
            await self._call(self._core.replace_namespaced_secret, name, self.system_ns, body)

    async def user_secret_names(self) -> set[str]:
        secrets = await self._call(self._core.list_namespaced_secret, self.system_ns,
                                   label_selector="app.kubernetes.io/managed-by=taskpod")
        return {s.metadata.name for s in secrets.items if s.metadata.name.startswith("taskpod-user-")}

    async def delete_user_secret(self, name: str) -> None:
        try:
            await self._call(self._core.delete_namespaced_secret, name, self.system_ns)
        except ApiException as exc:
            if exc.status != 404:
                raise

    # Preflight report and uninstall cleanup

    async def read_preflight_report(self) -> dict | None:
        from taskpod import preflight
        return await self._in_thread(preflight.read_report, self.system_ns)

    async def run_preflight(self, *, git=None, settings=None) -> dict:
        from taskpod import preflight
        report = await preflight.run_async("full", git=git, settings=settings)
        await self._in_thread(preflight.write_report, report, self.system_ns)
        return report

    # Isolation

    async def runtime_classes(self) -> list[tuple[str, str]]:
        items = await self._call(self._node.list_runtime_class)
        return [(rc.metadata.name, rc.handler) for rc in items.items]
