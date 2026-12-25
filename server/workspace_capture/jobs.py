import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from kubernetes import client as k8s
from kubernetes.client import ApiException

from server.workspace_capture.contract import DESTINATION_ENV, Capture, destination

NAMESPACE = 'runtime-pods'
APP_LABEL = 'app.kubernetes.io/name'
APP_NAME = 'workspace-delete-capture'
KEY_ANNOTATION = 'openhands.dev/capture-key'
SNAPSHOT_GROUP = 'snapshot.storage.k8s.io'
REQUEST_TIMEOUT = (3, 10)
UID_PATTERN = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')
SYSBOX_TOLERATION = k8s.V1Toleration(
    key='sysbox-runtime',
    operator='Equal',
    value='not-running',
    effect='NoSchedule',
)


@dataclass(frozen=True)
class _Source:
    kind: str
    uid: str
    volume: k8s.V1Volume
    affinity: k8s.V1Affinity | None = None
    tolerations: list[k8s.V1Toleration] | None = None


def _matches_runtime(labels: dict[str, str], capture: Capture) -> bool:
    return labels.get('runtime_id') == capture.runtime_id and all(
        labels.get(key, capture.sandbox_id) == capture.sandbox_id
        for key in ('session_id', 'session-id', 'sandbox_id', 'sandbox-id')
    )


class SourceJobs:
    def __init__(self, client: k8s.ApiClient, image: str) -> None:
        if not re.fullmatch(
            r'ghcr\.io/openhands/enterprise-server@sha256:[a-f0-9]{64}', image
        ):
            raise ValueError(
                'Workspace capture requires a pinned enterprise-server image'
            )
        self._image = image
        self._jobs = k8s.BatchV1Api(client)
        self._core = k8s.CoreV1Api(client)
        self._snapshots = k8s.CustomObjectsApi(client)

    def active(self) -> set[str]:
        keys: set[str] = set()
        token = None
        for _ in range(20):
            page = self._jobs.list_namespaced_job(
                NAMESPACE,
                label_selector=f'{APP_LABEL}={APP_NAME}',
                limit=100,
                _continue=token,
                _request_timeout=REQUEST_TIMEOUT,
            )
            for job in page.items:
                status = job.status
                if (
                    status
                    and not status.terminating
                    and any(
                        condition.type in ('Complete', 'Failed')
                        and condition.status == 'True'
                        for condition in status.conditions or []
                    )
                ):
                    continue
                annotations = job.metadata.annotations if job.metadata else None
                key = (annotations or {}).get(KEY_ANNOTATION, '')
                if not re.fullmatch(r'[a-f0-9]{64}', key):
                    raise ValueError(
                        'Missing capture key on active workspace capture Job'
                    )
                keys.add(key)
            token = page.metadata._continue if page.metadata else None
            if not token:
                return keys
        raise RuntimeError('Workspace capture Job list exceeded its page limit')

    def prepare(self, capture: Capture) -> k8s.V1Job | None:
        claim_name = f'runtime-{capture.runtime_id}'
        try:
            claim = self._core.read_namespaced_persistent_volume_claim(
                claim_name, NAMESPACE, _request_timeout=REQUEST_TIMEOUT
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
            source = self._snapshot_source(capture, claim_name)
        else:
            source = self._claim_source(capture, claim_name, claim)
        return self._job(capture, source) if source is not None else None

    def start(self, job: k8s.V1Job) -> bool:
        try:
            self._jobs.create_namespaced_job(
                NAMESPACE, job, _request_timeout=REQUEST_TIMEOUT
            )
        except ApiException as exc:
            if exc.status != 409:
                raise
            return False
        return True

    def _claim_source(
        self, capture: Capture, name: str, claim: k8s.V1PersistentVolumeClaim
    ) -> _Source | None:
        meta, spec, status = claim.metadata, claim.spec, claim.status
        if (
            not meta
            or meta.name != name
            or meta.namespace != NAMESPACE
            or meta.deletion_timestamp
            or not meta.uid
            or not UID_PATTERN.fullmatch(meta.uid)
            or not _matches_runtime(meta.labels or {}, capture)
            or not status
            or status.phase != 'Bound'
            or not spec
            or not spec.volume_name
            or spec.volume_mode not in (None, 'Filesystem')
            or spec.access_modes != ['ReadWriteOnce']
        ):
            return None

        placement = self._claim_placement(capture, name)
        if placement is None:
            return None
        affinity, tolerations = placement
        if affinity is None:
            clone = self._clone_source(claim)
            if clone is not None or capture.paused_at is not None:
                return clone
        return _Source(
            'persistent_volume_claim',
            meta.uid,
            k8s.V1Volume(
                name='source',
                persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(
                    claim_name=name, read_only=True
                ),
            ),
            affinity,
            tolerations,
        )

    def _clone_source(self, claim: k8s.V1PersistentVolumeClaim) -> _Source | None:
        spec = claim.spec
        size = (claim.status.capacity or {}).get('storage')
        if (
            spec.storage_class_name != 'standard-rwo'
            or not size
            or not spec.resources
            or (spec.resources.requests or {}).get('storage') != size
        ):
            return None
        return self._ephemeral_source(
            'persistent_volume_claim',
            claim.metadata.uid,
            size,
            k8s.V1TypedLocalObjectReference(
                kind='PersistentVolumeClaim', name=claim.metadata.name
            ),
        )

    def _claim_placement(
        self, capture: Capture, claim_name: str
    ) -> tuple[k8s.V1Affinity | None, list[k8s.V1Toleration] | None] | None:
        pods = self._core.list_namespaced_pod(
            NAMESPACE,
            label_selector=f'runtime_id={capture.runtime_id}',
            field_selector='status.phase!=Succeeded,status.phase!=Failed',
            limit=32,
            _request_timeout=REQUEST_TIMEOUT,
        )
        if pods.metadata and pods.metadata._continue:
            return None
        if not pods.items:
            return None, None
        if capture.paused_at is not None:
            return None

        nodes = set()
        terminating_nodes = set()
        sysbox = False
        for pod in pods.items:
            meta, spec = pod.metadata, pod.spec
            if meta and meta.deletion_timestamp:
                if spec and spec.node_name:
                    terminating_nodes.add(spec.node_name)
                continue
            if (
                not meta
                or not _matches_runtime(meta.labels or {}, capture)
                or not spec
                or not spec.node_name
                or not any(
                    volume.persistent_volume_claim
                    and volume.persistent_volume_claim.claim_name == claim_name
                    for volume in spec.volumes or []
                )
            ):
                return None
            nodes.add(spec.node_name)
            sysbox |= SYSBOX_TOLERATION in (spec.tolerations or [])
        # The affinity selector can also match a terminating pod on another node.
        if len(nodes) != 1 or terminating_nodes - nodes:
            return None
        term = k8s.V1PodAffinityTerm(
            label_selector=k8s.V1LabelSelector(
                match_labels={'runtime_id': capture.runtime_id}
            ),
            topology_key='kubernetes.io/hostname',
        )
        affinity = k8s.V1Affinity(
            pod_affinity=k8s.V1PodAffinity(
                required_during_scheduling_ignored_during_execution=[term]
            )
        )
        return affinity, [SYSBOX_TOLERATION] if sysbox else None

    def _snapshot_source(self, capture: Capture, name: str) -> _Source | None:
        try:
            snapshot = cast(
                dict[str, Any],
                self._snapshots.get_namespaced_custom_object(
                    SNAPSHOT_GROUP,
                    'v1',
                    NAMESPACE,
                    'volumesnapshots',
                    name,
                    _request_timeout=REQUEST_TIMEOUT,
                ),
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
            return None
        meta = snapshot.get('metadata') or {}
        spec = snapshot.get('spec') or {}
        status = snapshot.get('status') or {}
        uid = meta.get('uid') or ''
        size = status.get('restoreSize') or ''
        if capture.paused_at is not None:
            try:
                if datetime.fromisoformat(status['creationTime']) < capture.paused_at:
                    return None
            except (KeyError, TypeError, ValueError):
                return None
        if (
            meta.get('name') != name
            or meta.get('namespace') != NAMESPACE
            or meta.get('deletionTimestamp')
            or not UID_PATTERN.fullmatch(uid)
            or not _matches_runtime(meta.get('labels') or {}, capture)
            or spec.get('source') != {'persistentVolumeClaimName': name}
            or spec.get('volumeSnapshotClassName') != 'pd-snapshot-class'
            or status.get('readyToUse') is not True
            or status.get('error')
            or status.get('boundVolumeSnapshotContentName') != f'snapcontent-{uid}'
        ):
            return None
        return self._ephemeral_source(
            'volume_snapshot',
            uid,
            size,
            k8s.V1TypedLocalObjectReference(
                api_group=SNAPSHOT_GROUP, kind='VolumeSnapshot', name=name
            ),
        )

    @staticmethod
    def _ephemeral_source(
        kind: str, uid: str, size: str, source: k8s.V1TypedLocalObjectReference
    ) -> _Source | None:
        if not re.fullmatch(r'(?:[1-9][0-9]?|100)Gi', size):
            return None
        claim = k8s.V1PersistentVolumeClaimTemplate(
            spec=k8s.V1PersistentVolumeClaimSpec(
                access_modes=['ReadWriteOnce'],
                storage_class_name='standard-rwo',
                resources=k8s.V1VolumeResourceRequirements(requests={'storage': size}),
                data_source=source,
            )
        )
        volume = k8s.V1Volume(
            name='source',
            ephemeral=k8s.V1EphemeralVolumeSource(volume_claim_template=claim),
        )
        return _Source(kind, uid, volume)

    def _job(self, capture: Capture, source: _Source) -> k8s.V1Job:
        target = destination()
        collector = k8s.V1Container(
            name='collect',
            image=self._image,
            image_pull_policy='IfNotPresent',
            command=['python', '-m', 'server.workspace_capture.collect'],
            working_dir='/app',
            termination_message_path='/dev/termination-log',
            env=[
                k8s.V1EnvVar(name=name, value=value)
                for name, value in {
                    'CAPTURE_KEY': capture.key,
                    'CAPTURE_RUNTIME_ID': capture.runtime_id,
                    'CAPTURE_SOURCE_KIND': source.kind,
                    'CAPTURE_SOURCE_UID': source.uid,
                    'TMPDIR': '/scratch',
                    'GCP_PROJECT': target.project,
                    DESTINATION_ENV: f'gs://{target.bucket}/{target.prefix}',
                    'LITELLM_LOCAL_MODEL_COST_MAP': 'True',
                    'OPENHANDS_SUPPRESS_BANNER': '1',
                }.items()
            ],
            resources=k8s.V1ResourceRequirements(
                requests={
                    'cpu': '250m',
                    'memory': '512Mi',
                    'ephemeral-storage': '512Mi',
                },
                limits={'cpu': '1', 'memory': '1Gi', 'ephemeral-storage': '11Gi'},
            ),
            security_context=k8s.V1SecurityContext(
                allow_privilege_escalation=False,
                capabilities=k8s.V1Capabilities(drop=['ALL']),
                read_only_root_filesystem=True,
            ),
            volume_mounts=[
                k8s.V1VolumeMount(name='source', mount_path='/source', read_only=True),
                k8s.V1VolumeMount(name='scratch', mount_path='/scratch'),
            ],
        )
        pod = k8s.V1PodSpec(
            affinity=source.affinity,
            tolerations=source.tolerations,
            service_account_name='workspace-recovery',
            automount_service_account_token=False,
            enable_service_links=False,
            restart_policy='Never',
            dns_policy='ClusterFirst',
            scheduler_name='default-scheduler',
            termination_grace_period_seconds=30,
            node_selector={'iam.gke.io/gke-metadata-server-enabled': 'true'},
            security_context=k8s.V1PodSecurityContext(
                run_as_non_root=True,
                run_as_user=10001,
                run_as_group=10001,
                fs_group=10001,
                fs_group_change_policy='OnRootMismatch',
                supplemental_groups=[42420],
                seccomp_profile=k8s.V1SeccompProfile(type='RuntimeDefault'),
            ),
            volumes=[
                source.volume,
                k8s.V1Volume(
                    name='scratch',
                    empty_dir=k8s.V1EmptyDirVolumeSource(size_limit='10Gi'),
                ),
            ],
            containers=[collector],
        )
        return k8s.V1Job(
            api_version='batch/v1',
            kind='Job',
            metadata=k8s.V1ObjectMeta(
                name=f'{APP_NAME}-{capture.key[:38]}',
                namespace=NAMESPACE,
                labels={APP_LABEL: APP_NAME},
                annotations={KEY_ANNOTATION: capture.key},
            ),
            spec=k8s.V1JobSpec(
                parallelism=1,
                completions=1,
                completion_mode='NonIndexed',
                backoff_limit=1,
                pod_replacement_policy='Failed',
                active_deadline_seconds=600,
                ttl_seconds_after_finished=300,
                template=k8s.V1PodTemplateSpec(
                    metadata=k8s.V1ObjectMeta(labels={APP_LABEL: APP_NAME}),
                    spec=pod,
                ),
            ),
        )
