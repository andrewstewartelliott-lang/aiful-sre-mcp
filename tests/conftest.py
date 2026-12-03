from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastmcp import Client
from kubernetes import client as k

from aiful_sre_mcp.config import Settings
from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.server import create_server

NOW = datetime.now(UTC)


def meta(name, namespace="shop", minutes_ago=600, **kw):
    return k.V1ObjectMeta(
        name=name,
        namespace=namespace,
        creation_timestamp=NOW - timedelta(minutes=minutes_ago),
        **kw,
    )


def container(name="app", image="shop/checkout:1.4.2", mem_limit="512Mi"):
    return k.V1Container(
        name=name,
        image=image,
        resources=k.V1ResourceRequirements(
            requests={"cpu": "250m", "memory": "256Mi"}, limits={"cpu": "1", "memory": mem_limit}
        ),
        liveness_probe=k.V1Probe(),
    )


def make_pod(name, crash=False, node="node-a", owner="checkout-7d9f8b6c5d"):
    if crash:
        state = k.V1ContainerState(
            waiting=k.V1ContainerStateWaiting(reason="CrashLoopBackOff", message="back-off 5m0s")
        )
        last = k.V1ContainerState(
            terminated=k.V1ContainerStateTerminated(
                reason="OOMKilled", exit_code=137, finished_at=NOW - timedelta(minutes=2)
            )
        )
        cs = k.V1ContainerStatus(
            name="app",
            ready=False,
            restart_count=12,
            image="i",
            image_id="x",
            state=state,
            last_state=last,
        )
    else:
        cs = k.V1ContainerStatus(
            name="app",
            ready=True,
            restart_count=0,
            image="i",
            image_id="x",
            state=k.V1ContainerState(running=k.V1ContainerStateRunning(started_at=NOW)),
        )
    return k.V1Pod(
        metadata=meta(
            name,
            labels={"app": "checkout"},
            owner_references=[
                k.V1OwnerReference(api_version="apps/v1", kind="ReplicaSet", name=owner, uid="u")
            ],
        ),
        spec=k.V1PodSpec(containers=[container()], node_name=node),
        status=k.V1PodStatus(phase="Running", container_statuses=[cs], start_time=NOW),
    )


def make_node(name, ready=True, disk_pressure=False):
    conds = [
        k.V1NodeCondition(
            type="Ready",
            status="True" if ready else "False",
            reason="KubeletReady" if ready else "NodeStatusUnknown",
        ),
        k.V1NodeCondition(type="DiskPressure", status="True" if disk_pressure else "False"),
    ]
    return k.V1Node(
        metadata=meta(
            name,
            namespace=None,
            labels={"node-role.kubernetes.io/control-plane": ""}
            if name == "cp"
            else {"topology.kubernetes.io/zone": "eu-west-1a"},
        ),
        spec=k.V1NodeSpec(),
        status=k.V1NodeStatus(
            conditions=conds,
            allocatable={"cpu": "4", "memory": "16Gi", "pods": "110"},
            capacity={"cpu": "4", "memory": "16Gi"},
            node_info=k.V1NodeSystemInfo(
                kubelet_version="v1.35.1",
                architecture="amd64",
                boot_id="b",
                container_runtime_version="c",
                kernel_version="k",
                kube_proxy_version="",
                machine_id="m",
                operating_system="linux",
                os_image="o",
                system_uuid="s",
            ),
        ),
    )


def make_event(reason, obj_kind, obj_name, minutes_ago=5, type_="Warning", msg="something"):
    return k.CoreV1Event(
        metadata=meta(f"ev-{reason}-{obj_name}", minutes_ago=minutes_ago),
        involved_object=k.V1ObjectReference(kind=obj_kind, name=obj_name, namespace="shop"),
        reason=reason,
        message=msg,
        type=type_,
        count=3,
        last_timestamp=NOW - timedelta(minutes=minutes_ago),
    )


def make_deployment(ready=1):
    return k.V1Deployment(
        metadata=meta("checkout"),
        spec=k.V1DeploymentSpec(
            replicas=2,
            selector=k.V1LabelSelector(match_labels={"app": "checkout"}),
            strategy=k.V1DeploymentStrategy(type="RollingUpdate"),
            template=k.V1PodTemplateSpec(spec=k.V1PodSpec(containers=[container()])),
        ),
        status=k.V1DeploymentStatus(
            replicas=2,
            ready_replicas=ready,
            updated_replicas=2,
            available_replicas=ready,
            conditions=[
                k.V1DeploymentCondition(
                    type="Available",
                    status="False",
                    reason="MinimumReplicasUnavailable",
                    message="Deployment does not have minimum availability.",
                )
            ]
            if ready < 2
            else [],
        ),
    )


def make_replicaset(name, revision, image):
    return k.V1ReplicaSet(
        metadata=meta(
            name,
            annotations={"deployment.kubernetes.io/revision": str(revision)},
            owner_references=[
                k.V1OwnerReference(
                    api_version="apps/v1", kind="Deployment", name="checkout", uid="d"
                )
            ],
        ),
        spec=k.V1ReplicaSetSpec(
            selector=k.V1LabelSelector(match_labels={"app": "checkout"}),
            template=k.V1PodTemplateSpec(spec=k.V1PodSpec(containers=[container(image=image)])),
        ),
        status=k.V1ReplicaSetStatus(
            replicas=2 if revision == 3 else 0, ready_replicas=1 if revision == 3 else 0
        ),
    )


class FakeKube(Kube):
    """A Kube whose API handles are MagicMocks returning real Kubernetes model objects."""

    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.source = "test"
        self.core_api, self.apps_api = MagicMock(), MagicMock()
        self.autoscaling_api, self.custom_api, self.version_api = (
            MagicMock(),
            MagicMock(),
            MagicMock(),
        )

        healthy = make_pod("checkout-7d9f8b6c5d-abcde")
        broken = make_pod("checkout-7d9f8b6c5d-fghij", crash=True, node="node-b")
        self.pods = [healthy, broken]
        nodes = [make_node("node-a"), make_node("node-b", ready=False, disk_pressure=True)]
        events = [
            make_event(
                "BackOff",
                "Pod",
                "checkout-7d9f8b6c5d-fghij",
                msg="Back-off restarting failed container",
            ),
            make_event("NodeNotReady", "Node", "node-b", minutes_ago=30),
            make_event("OldThing", "Pod", "gone", minutes_ago=600),
        ]

        c = self.core_api
        c.list_pod_for_all_namespaces.return_value = k.V1PodList(items=self.pods)
        c.list_namespaced_pod.return_value = k.V1PodList(items=self.pods)
        c.read_namespaced_pod.side_effect = lambda name, ns, **_: next(
            p for p in self.pods if p.metadata.name == name
        )
        c.list_node.return_value = k.V1NodeList(items=nodes)
        c.read_node.side_effect = lambda name, **_: next(
            n for n in nodes if n.metadata.name == name
        )
        c.list_namespace.return_value = k.V1NamespaceList(
            items=[
                k.V1Namespace(
                    metadata=meta("shop", namespace=None),
                    status=k.V1NamespaceStatus(phase="Active"),
                )
            ]
        )
        c.list_event_for_all_namespaces.return_value = k.CoreV1EventList(items=events)
        c.list_namespaced_event.return_value = k.CoreV1EventList(items=events)
        c.read_namespaced_pod_log.return_value = (
            "2026-12-02T10:00:00Z starting\n"
            "2026-12-02T10:00:01Z ERROR connect to db: timeout\n"
            "2026-12-02T10:00:02Z fatal: exiting\n"
        )

        a = self.apps_api
        a.read_namespaced_deployment.return_value = make_deployment()
        a.list_deployment_for_all_namespaces.return_value = k.V1DeploymentList(
            items=[make_deployment()]
        )
        a.list_namespaced_deployment.return_value = k.V1DeploymentList(items=[make_deployment()])
        a.list_stateful_set_for_all_namespaces.return_value = k.V1StatefulSetList(items=[])
        a.list_daemon_set_for_all_namespaces.return_value = k.V1DaemonSetList(items=[])
        a.list_namespaced_replica_set.return_value = k.V1ReplicaSetList(
            items=[
                make_replicaset("checkout-5c6d7e8f9a", 2, "shop/checkout:1.4.1"),
                make_replicaset("checkout-7d9f8b6c5d", 3, "shop/checkout:1.4.2"),
            ]
        )
        self.autoscaling_api.list_namespaced_horizontal_pod_autoscaler.return_value = (
            k.V2HorizontalPodAutoscalerList(items=[])
        )
        self.version_api.get_code.return_value = k.VersionInfo(
            git_version="v1.35.1",
            major="1",
            minor="35",
            build_date="",
            compiler="",
            git_commit="",
            git_tree_state="",
            go_version="",
            platform="",
        )
        self.custom_api.list_cluster_custom_object.side_effect = lambda g, v, plural, **_: {
            "items": [
                {"metadata": {"name": "node-a"}, "usage": {"cpu": "2", "memory": "8Gi"}},
                {"metadata": {"name": "node-b"}, "usage": {"cpu": "500m", "memory": "2Gi"}},
            ]
            if plural == "nodes"
            else [
                {
                    "metadata": {"namespace": "shop", "name": "checkout-7d9f8b6c5d-abcde"},
                    "containers": [{"name": "app", "usage": {"cpu": "100m", "memory": "128Mi"}}],
                },
                {
                    "metadata": {"namespace": "shop", "name": "checkout-7d9f8b6c5d-fghij"},
                    "containers": [{"name": "app", "usage": {"cpu": "50m", "memory": "500Mi"}}],
                },
            ]
        }

        cluster_metrics = self.custom_api.list_cluster_custom_object.side_effect
        self.custom_api.list_namespaced_custom_object.side_effect = lambda g, v, ns, plural, **kw: (
            cluster_metrics(g, v, plural, **kw)
        )

    core = property(lambda self: self.core_api)
    apps = property(lambda self: self.apps_api)
    autoscaling = property(lambda self: self.autoscaling_api)
    custom = property(lambda self: self.custom_api)
    version = property(lambda self: self.version_api)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture
def kube(settings) -> FakeKube:
    return FakeKube(settings)


@pytest.fixture
async def client(settings, kube):
    async with Client(create_server(settings, kube)) as c:
        yield c
