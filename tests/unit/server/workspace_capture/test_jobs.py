from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import UUID

import pytest
from kubernetes import client as k8s
from kubernetes.client import ApiException

from server.workspace_capture.contract import Capture
from server.workspace_capture.jobs import SourceJobs

IMAGE = f'ghcr.io/openhands/enterprise-server@sha256:{"a" * 64}'
CREDENTIAL_NAMESPACE = 'runtime-pods'
RUNTIME_ID = '1234567890abcdef'
CLAIM = f'runtime-{RUNTIME_ID}'
UID = '12345678-4321-1234-4321-123456789abc'
SANDBOX = 'sandbox123'


@pytest.fixture
def capture():
    conversation = UUID('ba487e9c-4389-495f-932c-c7e8f4d0b170')
    requested_at = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
    return Capture(
        Capture.key_for(conversation, SANDBOX),
        conversation,
        SANDBOX,
        RUNTIME_ID,
        f'/workspace/project/{conversation.hex}',
        requested_at,
        requested_at + timedelta(minutes=25),
    )


@pytest.fixture
def jobs(monkeypatch):
    with k8s.ApiClient() as client:
        jobs = SourceJobs(client, IMAGE)
        monkeypatch.setattr(jobs, '_core', Mock(spec=k8s.CoreV1Api))
        monkeypatch.setattr(jobs, '_snapshots', Mock(spec=k8s.CustomObjectsApi))
        monkeypatch.setattr(jobs, '_jobs', Mock(spec=k8s.BatchV1Api))
        yield jobs


@pytest.fixture
def claim(jobs):
    claim = k8s.V1PersistentVolumeClaim(
        metadata=k8s.V1ObjectMeta(
            name=CLAIM,
            namespace=CREDENTIAL_NAMESPACE,
            uid=UID,
            labels={'runtime_id': RUNTIME_ID, 'session_id': SANDBOX},
        ),
        spec=k8s.V1PersistentVolumeClaimSpec(
            access_modes=['ReadWriteOnce'],
            volume_mode='Filesystem',
            volume_name='validated-pd',
            storage_class_name='standard-rwo',
            resources=k8s.V1VolumeResourceRequirements(requests={'storage': '25Gi'}),
        ),
        status=k8s.V1PersistentVolumeClaimStatus(
            phase='Bound', capacity={'storage': '25Gi'}
        ),
    )
    jobs._core.read_namespaced_persistent_volume_claim.return_value = claim
    jobs._core.list_namespaced_pod.return_value = k8s.V1PodList(
        items=[], metadata=k8s.V1ListMeta()
    )
    return claim


@pytest.fixture
def snapshot(jobs):
    snapshot = {
        'metadata': {
            'name': CLAIM,
            'namespace': CREDENTIAL_NAMESPACE,
            'uid': UID,
            'labels': {'runtime_id': RUNTIME_ID},
        },
        'spec': {
            'volumeSnapshotClassName': 'pd-snapshot-class',
            'source': {'persistentVolumeClaimName': CLAIM},
        },
        'status': {
            'readyToUse': True,
            'restoreSize': '25Gi',
            'boundVolumeSnapshotContentName': f'snapcontent-{UID}',
        },
    }
    jobs._core.read_namespaced_persistent_volume_claim.side_effect = ApiException(404)
    jobs._snapshots.get_namespaced_custom_object.return_value = snapshot
    return snapshot


def _runtime_pod(node_name):
    return k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(
            labels={'runtime_id': RUNTIME_ID, 'session_id': SANDBOX}
        ),
        spec=k8s.V1PodSpec(
            node_name=node_name,
            containers=[k8s.V1Container(name='runtime')],
            volumes=[
                k8s.V1Volume(
                    name='workspace',
                    persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(
                        claim_name=CLAIM
                    ),
                )
            ],
            tolerations=[
                k8s.V1Toleration(
                    key='sysbox-runtime',
                    value='not-running',
                    operator='Equal',
                    effect='NoSchedule',
                ),
                k8s.V1Toleration(key='irrelevant', operator='Exists'),
            ],
        ),
    )


@pytest.mark.parametrize('shared', [False, True])
def test_capture_claim(jobs, capture, claim, shared):
    if shared:
        jobs._core.list_namespaced_pod.return_value.items = [_runtime_pod('sysbox-one')]
    else:
        claim.metadata.labels = {'runtime_id': RUNTIME_ID, 'session-id': SANDBOX}

    job = jobs.prepare(capture)
    assert job is not None
    jobs._snapshots.get_namespaced_custom_object.assert_not_called()
    read = jobs._core.read_namespaced_persistent_volume_claim.call_args
    assert read.args == (CLAIM, CREDENTIAL_NAMESPACE)
    pods = jobs._core.list_namespaced_pod.call_args
    assert pods.args == (CREDENTIAL_NAMESPACE,)
    assert pods.kwargs['label_selector'] == f'runtime_id={RUNTIME_ID}'
    assert pods.kwargs['limit'] == 32

    body = k8s.ApiClient().sanitize_for_serialization(job)
    assert body['metadata'] == {
        'name': f'workspace-delete-capture-{capture.key[:38]}',
        'namespace': CREDENTIAL_NAMESPACE,
        'labels': {'app.kubernetes.io/name': 'workspace-delete-capture'},
        'annotations': {'openhands.dev/capture-key': capture.key},
    }
    assert {k: v for k, v in body['spec'].items() if k != 'template'} == {
        'activeDeadlineSeconds': 600,
        'backoffLimit': 1,
        'completionMode': 'NonIndexed',
        'completions': 1,
        'parallelism': 1,
        'podReplacementPolicy': 'Failed',
        'ttlSecondsAfterFinished': 300,
    }
    pod = body['spec']['template']['spec']
    assert pod['serviceAccountName'] == 'workspace-recovery'
    assert pod['automountServiceAccountToken'] is False
    assert pod['enableServiceLinks'] is False
    assert pod['restartPolicy'] == 'Never'
    assert pod['securityContext'] == {
        'fsGroup': 10001,
        'fsGroupChangePolicy': 'OnRootMismatch',
        'runAsGroup': 10001,
        'runAsNonRoot': True,
        'runAsUser': 10001,
        'seccompProfile': {'type': 'RuntimeDefault'},
        'supplementalGroups': [42420],
    }
    source, scratch = pod['volumes']
    assert scratch == {'name': 'scratch', 'emptyDir': {'sizeLimit': '10Gi'}}
    assert 'nodeName' not in pod
    if shared:
        assert source == {
            'name': 'source',
            'persistentVolumeClaim': {'claimName': CLAIM, 'readOnly': True},
        }
        assert pod['affinity']['podAffinity'][
            'requiredDuringSchedulingIgnoredDuringExecution'
        ] == [
            {
                'labelSelector': {'matchLabels': {'runtime_id': RUNTIME_ID}},
                'topologyKey': 'kubernetes.io/hostname',
            }
        ]
        assert pod['tolerations'] == [
            {
                'effect': 'NoSchedule',
                'key': 'sysbox-runtime',
                'operator': 'Equal',
                'value': 'not-running',
            }
        ]
    else:
        _assert_clone(pod)
        assert 'affinity' not in pod
        assert 'tolerations' not in pod
    (worker,) = pod['containers']
    assert worker['image'] == IMAGE
    assert worker['command'] == ['python', '-m', 'server.workspace_capture.collect']
    assert 'args' not in worker
    assert {entry['name']: entry['value'] for entry in worker['env']} == {
        'CAPTURE_KEY': capture.key,
        'CAPTURE_RUNTIME_ID': RUNTIME_ID,
        'CAPTURE_SOURCE_KIND': 'persistent_volume_claim',
        'CAPTURE_SOURCE_UID': UID,
        'TMPDIR': '/scratch',
        'GCP_PROJECT': 'staging-sample',
        'WORKSPACE_DELETE_CAPTURE_DESTINATION': 'gs://staging-example/raw/workspace-v1',
        'LITELLM_LOCAL_MODEL_COST_MAP': 'True',
        'OPENHANDS_SUPPRESS_BANNER': '1',
    }
    assert worker['volumeMounts'] == [
        {'name': 'source', 'mountPath': '/source', 'readOnly': True},
        {'name': 'scratch', 'mountPath': '/scratch'},
    ]


@pytest.mark.parametrize(
    ('section', 'field', 'value'),
    [
        ('metadata', 'labels', {'runtime_id': 'other-runtime'}),
        (
            'metadata',
            'labels',
            {'runtime_id': RUNTIME_ID, 'session_id': 'other-sandbox'},
        ),
        (
            'metadata',
            'labels',
            {'runtime_id': RUNTIME_ID, 'session-id': 'other-sandbox'},
        ),
        ('metadata', 'deletion_timestamp', datetime(2026, 12, 24, 9, tzinfo=UTC)),
        ('status', 'phase', 'Pending'),
        ('spec', 'volume_mode', 'Block'),
    ],
)
def test_reject_invalid_claim_without_snapshot_fallback(
    jobs, capture, claim, section, field, value
):
    setattr(getattr(claim, section), field, value)
    assert jobs.prepare(capture) is None
    jobs._core.list_namespaced_pod.assert_not_called()
    jobs._snapshots.get_namespaced_custom_object.assert_not_called()
    jobs._jobs.create_namespaced_job.assert_not_called()


@pytest.mark.parametrize('nodes', [(None,), ('node-one', 'node-two')])
def test_retry_when_live_claim_placement_is_ambiguous(jobs, capture, claim, nodes):
    jobs._core.list_namespaced_pod.return_value.items = [
        _runtime_pod(node) for node in nodes
    ]
    assert jobs.prepare(capture) is None
    jobs._jobs.create_namespaced_job.assert_not_called()


def test_waits_until_terminating_runtime_pod_releases_claim(jobs, capture, claim):
    pod = _runtime_pod('sysbox-one')
    pod.metadata.deletion_timestamp = capture.requested_at
    pod_list = jobs._core.list_namespaced_pod.return_value
    pod_list.items = [pod]
    assert jobs.prepare(capture) is None

    pod_list.items = []
    job = jobs.prepare(capture)
    assert job is not None
    assert job.spec.template.spec.affinity is None


@pytest.mark.parametrize('node', [None, 'sysbox-one', 'other-node'])
def test_terminating_pod_is_not_an_affinity_target(jobs, capture, claim, node):
    live = _runtime_pod('sysbox-one')
    live.spec.tolerations = []
    terminating = _runtime_pod(node)
    terminating.metadata.deletion_timestamp = capture.requested_at
    jobs._core.list_namespaced_pod.return_value.items = [live, terminating]

    job = jobs.prepare(capture)

    if node == 'other-node':
        assert job is None
    else:
        assert job is not None
        assert job.spec.template.spec.affinity is not None
        assert job.spec.template.spec.tolerations is None


def test_capture_snapshot(jobs, capture, snapshot):
    job = jobs.prepare(capture)
    assert job is not None
    call = jobs._snapshots.get_namespaced_custom_object.call_args
    assert call.args == (
        'snapshot.storage.k8s.io',
        'v1',
        CREDENTIAL_NAMESPACE,
        'volumesnapshots',
        CLAIM,
    )
    jobs._core.list_namespaced_pod.assert_not_called()
    pod = k8s.ApiClient().sanitize_for_serialization(job)['spec']['template']['spec']
    assert 'affinity' not in pod
    assert 'tolerations' not in pod
    assert pod['volumes'][0] == {
        'name': 'source',
        'ephemeral': {
            'volumeClaimTemplate': {
                'spec': {
                    'accessModes': ['ReadWriteOnce'],
                    'storageClassName': 'standard-rwo',
                    'resources': {'requests': {'storage': '25Gi'}},
                    'dataSource': {
                        'apiGroup': 'snapshot.storage.k8s.io',
                        'kind': 'VolumeSnapshot',
                        'name': CLAIM,
                    },
                },
            },
        },
    }
    env = {entry['name']: entry['value'] for entry in pod['containers'][0]['env']}
    assert env['CAPTURE_SOURCE_KIND'] == 'volume_snapshot'
    assert env['CAPTURE_SOURCE_UID'] == UID


@pytest.mark.parametrize(
    ('section', 'field', 'value'),
    [
        ('metadata', 'labels', {'runtime_id': 'other-runtime'}),
        ('metadata', 'uid', ''),
        ('metadata', 'deletionTimestamp', '2026-12-24T09:00:00Z'),
        ('spec', 'volumeSnapshotClassName', 'other-class'),
        ('spec', 'source', {'persistentVolumeClaimName': 'other-claim'}),
        ('status', 'readyToUse', False),
        ('status', 'error', {'message': 'failed'}),
        ('status', 'boundVolumeSnapshotContentName', 'snapcontent-other-uid'),
        ('status', 'restoreSize', '101Gi'),
    ],
)
def test_reject_unusable_snapshot(jobs, capture, snapshot, section, field, value):
    snapshot[section][field] = value
    assert jobs.prepare(capture) is None
    jobs._jobs.create_namespaced_job.assert_not_called()


def test_existing_job_is_idempotent(jobs, capture, claim):
    job = jobs.prepare(capture)
    assert job is not None
    assert jobs.start(job)
    assert jobs._jobs.create_namespaced_job.call_args.args == (
        CREDENTIAL_NAMESPACE,
        job,
    )
    jobs._jobs.create_namespaced_job.side_effect = ApiException(409)
    assert not jobs.start(job)
    assert jobs._jobs.create_namespaced_job.call_args.args == (
        CREDENTIAL_NAMESPACE,
        job,
    )


def test_other_create_errors_propagate(jobs, capture, claim):
    job = jobs.prepare(capture)
    assert job is not None
    jobs._jobs.create_namespaced_job.side_effect = ApiException(403)

    with pytest.raises(ApiException) as error:
        jobs.start(job)

    assert error.value.status == 403


def test_error_is_distinct_from_absent_source(jobs, capture):
    jobs._core.read_namespaced_persistent_volume_claim.side_effect = ApiException(403)
    with pytest.raises(ApiException) as error:
        jobs.prepare(capture)
    assert error.value.status == 403
    jobs._snapshots.get_namespaced_custom_object.assert_not_called()
    jobs._core.read_namespaced_persistent_volume_claim.side_effect = ApiException(404)
    jobs._snapshots.get_namespaced_custom_object.side_effect = ApiException(404)
    assert jobs.prepare(capture) is None
    jobs._jobs.create_namespaced_job.assert_not_called()


def test_waits_until_claim_is_gone_and_snapshot_is_ready(
    jobs, capture, claim, snapshot
):
    claim.metadata.deletion_timestamp = capture.requested_at
    jobs._core.read_namespaced_persistent_volume_claim.side_effect = [
        claim,
        ApiException(404),
        ApiException(404),
    ]
    snapshot['status']['readyToUse'] = False

    assert jobs.prepare(capture) is None
    jobs._snapshots.get_namespaced_custom_object.assert_not_called()
    assert jobs.prepare(capture) is None

    snapshot['status']['readyToUse'] = True
    job = jobs.prepare(capture)
    assert job is not None
    assert job.spec.template.spec.volumes[0].ephemeral is not None


def _listed_job(key, *conditions, terminating=None):
    return k8s.V1Job(
        metadata=k8s.V1ObjectMeta(annotations={'openhands.dev/capture-key': key}),
        status=k8s.V1JobStatus(
            conditions=[
                k8s.V1JobCondition(type=condition, status=status)
                for condition, status in conditions
            ],
            terminating=terminating,
        ),
    )


def test_active_jobs_count_pending_and_terminating(jobs):
    batch = jobs._jobs
    batch.list_namespaced_job.side_effect = [
        k8s.V1JobList(
            items=[
                _listed_job('a' * 64),
                _listed_job('b' * 64, ('FailureTarget', 'True'), terminating=1),
                _listed_job('c' * 64, ('Failed', 'True')),
                _listed_job('d' * 64, ('Complete', 'True')),
            ],
            metadata=k8s.V1ListMeta(_continue='cursor'),
        ),
        k8s.V1JobList(
            items=[
                _listed_job('e' * 64, ('Failed', 'False')),
                _listed_job('f' * 64, ('Failed', 'True'), terminating=1),
            ],
            metadata=k8s.V1ListMeta(),
        ),
    ]
    assert jobs.active() == {'a' * 64, 'b' * 64, 'e' * 64, 'f' * 64}
    assert [
        call.kwargs['_continue'] for call in batch.list_namespaced_job.call_args_list
    ] == [None, 'cursor']
    assert all(
        call.args == (CREDENTIAL_NAMESPACE,)
        and call.kwargs['limit'] == 100
        and call.kwargs['label_selector']
        == 'app.kubernetes.io/name=workspace-delete-capture'
        for call in batch.list_namespaced_job.call_args_list
    )


def test_reject_mutable_image():
    with k8s.ApiClient() as client, pytest.raises(ValueError, match='pinned'):
        SourceJobs(client, 'ghcr.io/openhands/enterprise-server:latest')


@pytest.fixture
def checkpoint(capture):
    paused = capture.requested_at
    return replace(
        capture,
        paused_at=paused,
        key=Capture.key_for(
            capture.conversation_id, capture.sandbox_id, capture.runtime_id, paused
        ),
    )


def test_pause_requires_detached_runtime_pod(jobs, checkpoint, claim):
    pods = jobs._core.list_namespaced_pod.return_value
    pods.items = [_runtime_pod('sysbox-one')]
    assert jobs.prepare(checkpoint) is None
    pods.items = []
    job = jobs.prepare(checkpoint)
    assert job is not None
    pod = k8s.ApiClient().sanitize_for_serialization(job)['spec']['template']['spec']
    _assert_clone(pod)


def _assert_clone(pod):
    source = pod['volumes'][0]
    assert 'persistentVolumeClaim' not in source
    assert source['ephemeral']['volumeClaimTemplate']['spec'] == {
        'accessModes': ['ReadWriteOnce'],
        'storageClassName': 'standard-rwo',
        'resources': {'requests': {'storage': '25Gi'}},
        'dataSource': {'kind': 'PersistentVolumeClaim', 'name': CLAIM},
    }
    collector = pod['containers'][0]
    assert collector['volumeMounts'][0]['readOnly']
    env = {v['name']: v['value'] for v in collector['env']}
    assert env['CAPTURE_SOURCE_KIND'] == 'persistent_volume_claim'
    assert env['CAPTURE_SOURCE_UID'] == UID


@pytest.mark.parametrize(
    ('storage_class', 'size', 'capacity'),
    [
        ('other', '25Gi', '25Gi'),
        ('standard-rwo', '25Gi', None),
        ('standard-rwo', '50Gi', '25Gi'),
        ('standard-rwo', None, '25Gi'),
        ('standard-rwo', '101Gi', '101Gi'),
    ],
)
def test_only_delete_can_mount_an_unclonable_claim(
    jobs, capture, checkpoint, claim, storage_class, size, capacity
):
    claim.spec.storage_class_name = storage_class
    claim.spec.resources = (
        k8s.V1VolumeResourceRequirements(requests={'storage': size}) if size else None
    )
    claim.status.capacity = {'storage': capacity} if capacity else None
    assert jobs.prepare(checkpoint) is None
    job = jobs.prepare(capture)
    assert job is not None
    source = job.spec.template.spec.volumes[0]
    assert source.ephemeral is None
    assert source.persistent_volume_claim.claim_name == CLAIM
    assert source.persistent_volume_claim.read_only


def test_pause_requires_snapshot_from_current_pause(jobs, checkpoint, snapshot):
    assert jobs.prepare(checkpoint) is None
    for stamp in (
        'invalid',
        checkpoint.paused_at.replace(tzinfo=None).isoformat(),
        (checkpoint.paused_at - timedelta(seconds=1)).isoformat(),
    ):
        snapshot['status']['creationTime'] = stamp
        assert jobs.prepare(checkpoint) is None
    snapshot['status']['creationTime'] = checkpoint.paused_at.isoformat()
    assert jobs.prepare(checkpoint) is not None
