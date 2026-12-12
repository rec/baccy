import hashlib
import json
import subprocess
import wave
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from baccy.backup import BackupLock, run_backup
from baccy.catalog import Catalog
from baccy.importer import import_recs
from baccy.models import PathSource, ResolvedSource, Settings
from baccy.sync import sync
from baccy.upload import publish_sessions
from baccy.upload_plan import ArtifactPlan


def test_upload_reports_every_missing_source_before_contacting_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    session.mkdir(parents=True)
    records = []
    for name in ['first.flac', 'second.flac']:
        records.extend(
            [
                {
                    'type': 'file_started',
                    'media_type': 'audio',
                    'stream_id': name,
                    'timestamp': '2026-09-24T20:00:00Z',
                    'format': 'flac',
                    'source': 'device',
                    'source_channels': [1],
                    'path': f'audio/{name}',
                },
                {
                    'type': 'file_finished',
                    'media_type': 'audio',
                    'stream_id': name,
                    'path': f'audio/{name}',
                    'frame_count': 48_000,
                    'sample_rate': 48_000,
                },
            ]
        )
    (session / 'session-record.jsonl').write_text(
        ''.join(json.dumps(record) + '\n' for record in records)
    )
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'archive',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': 's3:archive',
                }
            ],
        }
    )
    monkeypatch.setattr(
        'baccy.transport.upload',
        lambda plan, path: pytest.fail('preflight must not upload'),
    )

    source = ResolvedSource(
        source=PathSource(kind='path', name='audio', path=root), root=root
    )
    results = publish_sessions([source], settings, dry_run=False)

    assert [result.relative_path for result in results] == [
        Path('project/session/audio/first.flac'),
        Path('project/session/audio/second.flac'),
    ]
    assert [result.status for result in results] == ['failed', 'failed']


def test_unchanged_publication_reuses_recorded_source_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    monkeypatch.setattr('baccy.transport.upload', lambda plan, path: True)
    settings = _settings(tmp_path)
    source = _source(root)

    assert publish_sessions([source], settings, dry_run=False)[0].status == 'uploaded'
    monkeypatch.setattr(
        'baccy.upload_plan.sha256',
        lambda *args: pytest.fail('unchanged source should not be rehashed'),
    )

    assert publish_sessions([source], settings, dry_run=False)[0].status == 'unchanged'


def test_import_can_commit_during_encoding_and_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'discover_removable': False,
            'uploads': [
                {
                    'name': 'archive',
                    'match': 'True',
                    'encoding': {'format': 'mp3', 'bitrate_kbps': 128},
                    'destination': 's3:archive',
                }
            ],
        }
    )
    root = settings.backup_root
    outgoing = root / 'audio' / 'project' / 'outgoing'
    _session(outgoing, 'audio.wav')
    with wave.open(str(outgoing / 'audio.wav'), 'wb') as audio:
        audio.setparams((1, 2, 48_000, 48_000, 'NONE', 'not compressed'))
        audio.writeframes(b'\0\0' * 48_000)

    incoming = tmp_path / 'incoming'
    for name in ('during-encode', 'during-upload'):
        journal = incoming / name / 'session-record.jsonl'
        journal.parent.mkdir(parents=True)
        journal.write_text(
            '{"type":"header","project_name":"project",'
            '"started_at":"2026-09-24T20:00:00Z"}\n{"type":"footer"}\n'
        )

    def commit_import(name: str) -> None:
        # A nonblocking probe fails the test instead of deadlocking on regression.
        with BackupLock(root):
            pass
        assert import_recs([incoming / name], settings, False, None).copied == 1

    def encode(command: list[str], **kwargs: object) -> None:
        assert command[0] == 'ffmpeg'
        commit_import('during-encode')
        Path(command[-1]).write_bytes(b'encoded')

    def transfer(plan: ArtifactPlan, path: Path) -> bool:
        with pytest.raises(RuntimeError, match=r'\.publish\.lock'):
            sync([], settings)
        commit_import('during-upload')
        return True

    monkeypatch.setattr('baccy.backup.NetworkDiscovery.discover', lambda self: [])
    monkeypatch.setattr('baccy.upload.subprocess.run', encode)
    monkeypatch.setattr('baccy.transport.upload', transfer)
    monkeypatch.setattr('baccy.catalog._COMPACT_AFTER', 1)

    assert run_backup(settings).uploaded == 1
    catalog = Catalog(root)
    for name in ('during-encode', 'during-upload'):
        relative = Path('audio/project/2026/09/24') / name
        assert catalog.latest(str(incoming / name), relative, 'import') is not None


def test_missing_source_does_not_block_another_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    missing = root / 'project' / 'missing'
    present = root / 'project' / 'present'
    _session(missing, 'missing.flac')
    _session(present, 'present.flac')
    (present / 'present.flac').write_bytes(b'audio')
    settings = _settings(tmp_path)
    monkeypatch.setattr('baccy.transport.upload', lambda plan, path: True)

    results = publish_sessions([_source(root)], settings, dry_run=False)

    assert [(result.relative_path, result.status) for result in results] == [
        (Path('project/missing/missing.flac'), 'failed'),
        (Path('project/present/present.flac'), 'uploaded'),
    ]


def test_upload_rejects_collisions_between_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    for name in ('first', 'second'):
        session = root / 'project' / name
        _session(session, f'{name} + 20260924-200000.flac')
        (session / f'{name} + 20260924-200000.flac').write_bytes(b'audio')
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'mp3',
                    'match': 'True',
                    'encoding': {'format': 'mp3', 'bitrate_kbps': 128},
                    'destination': 's3:archive',
                }
            ],
        }
    )
    monkeypatch.setattr(
        'baccy.transport.upload', lambda plan, path: pytest.fail('colliding upload')
    )

    results = publish_sessions([_source(root)], settings, dry_run=True, sync=True)

    assert [result.status for result in results] == ['deferred', 'deferred']
    assert {result.relative_path for result in results} == {
        Path('project/20260924-200000.mp3')
    }


def test_upload_rejects_a_landing_page_target_collision(tmp_path: Path) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'index.html')
    (session / 'index.html').write_bytes(b'audio')
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'archive',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': 's3:archive',
                }
            ],
            'landing_pages': [{'upload': 'archive', 'destination': 's3:archive'}],
        }
    )

    results = publish_sessions([_source(root)], settings, dry_run=True, sync=True)

    assert [result.status for result in results] == ['deferred', 'deferred']
    assert {result.relative_path for result in results} == {
        Path('project/session/index.html')
    }


def test_landing_pages_in_separate_directories_upload_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    for name in ('first', 'second'):
        session = root / 'project' / name
        _session(session, 'audio.flac')
        (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings.model_validate(
        _settings(tmp_path).model_dump()
        | {'landing_pages': [{'upload': 'archive', 'destination': 's3:archive'}]}
    )
    monkeypatch.setattr('baccy.transport.upload', lambda plan, path: True)

    results = publish_sessions([_source(root)], settings, dry_run=False)

    assert [(result.relative_path, result.status) for result in results] == [
        (Path('project/first/audio.flac'), 'uploaded'),
        (Path('project/second/audio.flac'), 'uploaded'),
        (Path('project/first/index.html'), 'uploaded'),
        (Path('project/second/index.html'), 'uploaded'),
    ]


def test_scoped_sync_defers_shared_index_and_detects_collisions(tmp_path: Path) -> None:
    root = tmp_path / 'audio'
    config = _settings(tmp_path).model_dump()
    config['uploads'][0]['encoding'] = {'format': 'mp3', 'bitrate_kbps': 128}
    config['landing_pages'] = [{'upload': 'archive', 'destination': 's3:archive'}]
    settings = Settings.model_validate(config)
    selected = root / 'project/first'
    _session(selected, 'one.wav')
    (selected / 'one.wav').write_bytes(b'one')
    for session, filename in [('second', 'two.wav'), ('third', 'one.wav')]:
        directory = root / 'project' / session
        _session(directory, filename)
        (directory / filename).write_bytes(b'two')
        results = publish_sessions(
            [_source(root)], settings, True, sync=True, directories=[selected]
        )
        assert results[0].status == (
            'would_upload' if session == 'second' else 'deferred'
        )
        assert results[1].status == 'deferred'


def test_page_republishes_when_template_reverts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project/session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings.model_validate(
        _settings(tmp_path).model_dump()
        | {'landing_pages': [{'upload': 'archive', 'destination': 's3:archive'}]}
    )
    pages: list[str] = []
    monkeypatch.setattr(
        'baccy.transport.upload',
        lambda plan, path: (
            path.suffix != '.html' or pages.append(path.read_text()) or True
        ),
    )
    for template in ('first', 'second', 'first'):
        monkeypatch.setattr(
            'baccy.upload_plan._DEFAULT_LANDING_PAGE_TEMPLATE', template
        )
        publish_sessions([_source(root)], settings, False)
    assert pages == ['first', 'second', 'first']


def test_landing_page_waits_for_failed_audio_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings.model_validate(
        _settings(tmp_path).model_dump()
        | {'landing_pages': [{'upload': 'archive', 'destination': 's3:archive'}]}
    )

    def failed_upload(plan: object, path: Path) -> bool:
        raise OSError('upload failed')

    monkeypatch.setattr('baccy.transport.upload', failed_upload)

    results = publish_sessions([_source(root)], settings, dry_run=False)

    assert [result.status for result in results] == ['failed', 'deferred']
    assert results[1].detail == 'linked audio upload is incomplete'


def test_upload_reports_failed_catalog_write_after_remote_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    monkeypatch.setattr('baccy.transport.upload', lambda plan, path: True)

    def failed_append(self: Catalog, value: dict[str, object]) -> None:
        raise OSError('catalog unavailable')

    monkeypatch.setattr(Catalog, 'append', failed_append)

    results = publish_sessions([_source(root)], _settings(tmp_path), dry_run=False)

    assert [result.status for result in results] == ['failed']
    assert results[0].detail == (
        'remote file present; catalog update failed: catalog unavailable'
    )


def test_encoder_timeout_is_reported_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'mp3',
                    'match': 'True',
                    'encoding': {'format': 'mp3', 'bitrate_kbps': 128},
                    'destination': 'ssh:host:/srv/audio',
                }
            ],
        }
    )

    def timeout(command: list[str], **kwargs: object) -> None:
        assert kwargs['timeout'] == 4 * 60 * 60
        raise subprocess.TimeoutExpired(command, kwargs['timeout'])

    monkeypatch.setattr('baccy.upload.subprocess.run', timeout)

    results = publish_sessions([_source(root)], settings, dry_run=False)

    assert [result.status for result in results] == ['failed']
    assert 'timed out' in str(results[0].detail)


def test_failed_remote_listing_does_not_block_another_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'bad',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': 'ssh:bad:/srv/audio',
                },
                {
                    'name': 'good',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': 'ssh:good:/srv/audio',
                },
            ],
        }
    )

    def targets(destination: object) -> dict[str, int]:
        if 'bad' in str(destination):
            raise OSError('remote listing failed')
        return {'project/session/audio.flac': 5}

    monkeypatch.setattr('baccy.transport.remote_targets', targets)

    results = publish_sessions([_source(root)], settings, dry_run=False, sync=True)

    assert [result.status for result in results] == ['failed', 'unchanged']


def test_ssh_listing_failure_is_not_treated_as_an_empty_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'archive',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': 'ssh:host:/srv/audio',
                }
            ],
        }
    )
    monkeypatch.setattr(
        'baccy.upload.subprocess.run',
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 255, b'', b'host key verification failed'
        ),
    )
    monkeypatch.setattr(
        'baccy.transport.upload', lambda plan, path: pytest.fail('must not upload')
    )

    results = publish_sessions([_source(root)], settings, dry_run=False, sync=True)

    assert [result.status for result in results] == ['failed']
    assert results[0].detail == 'host key verification failed'


def test_s3_sync_uses_recorded_identity_without_downloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = _settings(tmp_path)

    class FakeS3:
        body = b''

        def get_object(self, **kwargs: object) -> dict[str, object]:
            return {'Body': self}

        def iter_chunks(self, chunk_size: int) -> list[bytes]:
            return [self.body]

        def close(self) -> None:
            pass

        def __init__(self) -> None:
            self.objects: dict[str, dict[str, object]] = {}
            self.uploads = 0

        def head_object(self, Bucket: str, Key: str) -> dict[str, object]:
            if Key not in self.objects:
                raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')
            return self.objects[Key]

        def upload_file(
            self,
            Filename: str,
            Bucket: str,
            Key: str,
            Config: object,
            ExtraArgs: dict[str, object],
        ) -> None:
            self.uploads += 1
            self.body = Path(Filename).read_bytes()
            self.objects[Key] = {
                'ContentLength': Path(Filename).stat().st_size,
                'Metadata': ExtraArgs['Metadata'],
            }

    client = FakeS3()
    monkeypatch.setattr('baccy.s3.s3_client', lambda destination: client)
    monkeypatch.setattr(
        'baccy.transport.remote_targets',
        lambda destination: {'project/session/audio.flac': 5},
    )
    source = _source(root)

    assert publish_sessions([source], settings, dry_run=False)[0].status == 'uploaded'
    assert publish_sessions([source], settings, dry_run=False, sync=True)[0].status == (
        'unchanged'
    )
    assert client.uploads == 1

    client.objects['project/session/audio.flac']['Metadata'] = {
        'baccy-identity': 'wrong'
    }
    assert publish_sessions([source], settings, dry_run=False, sync=True)[0].status == (
        'uploaded'
    )
    assert client.uploads == 2
    client.body = b'wrong'
    assert (
        publish_sessions([source], settings, False, sync=True, verify=True)[0].status
        == 'uploaded'
    )
    assert client.body == b'audio'
    assert client.uploads == 3


def test_sync_regenerates_flac_after_source_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project/session'
    _session(session, 'audio.wav')
    source = session / 'audio.wav'
    config = _settings(tmp_path).model_dump()
    config['uploads'][0]['encoding'] = {'format': 'flac'}
    settings = Settings.model_validate(config)
    transfers: list[bytes] = []

    def encode(command: list[str], **kwargs: object) -> None:
        Path(command[-1]).write_bytes(Path(command[3]).read_bytes())

    monkeypatch.setattr('baccy.upload.subprocess.run', encode)
    monkeypatch.setattr('baccy.transport.remote_targets', lambda destination: {})
    monkeypatch.setattr(
        'baccy.transport.upload',
        lambda plan, path: transfers.append(path.read_bytes()) or True,
    )
    for data in (b'first', b'other', b'first'):
        if len(transfers) == 2:
            monkeypatch.setattr(
                'baccy.upload.write_stream',
                lambda *args: pytest.fail('cached FLAC should not stage audio'),
            )
        source.write_bytes(data)
        assert (
            publish_sessions([_source(root)], settings, False, sync=len(transfers) < 2)[
                0
            ].status
            == 'uploaded'
        )
    assert transfers == [b'first', b'other', b'first']


def test_source_replaced_during_transfer_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project/session'
    _session(session, 'audio.flac')
    source = session / 'audio.flac'
    source.write_bytes(b'first')
    transfers: list[bytes] = []

    def transfer(plan: ArtifactPlan, path: Path) -> bool:
        if not transfers:
            source.write_bytes(b'other')
        transfers.append(path.read_bytes())
        return True

    monkeypatch.setattr('baccy.transport.upload', transfer)
    assert [
        publish_sessions([_source(root)], _settings(tmp_path), False)[0].status
        for _ in range(2)
    ] == ['deferred', 'uploaded']
    assert transfers == [b'first', b'other']


def test_publication_rejects_linked_media_parent(tmp_path: Path) -> None:
    root = tmp_path / 'audio'
    session = root / 'project/session'
    _session(session, 'linked/audio.flac')
    (tmp_path / 'audio.flac').write_bytes(b'private')
    (session / 'linked').symlink_to(tmp_path)
    assert (
        publish_sessions([_source(root)], _settings(tmp_path), True)[0].status
        == 'failed'
    )


def test_upload_planning_reuses_hash_until_audio_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    audio = session / 'audio.flac'
    audio.write_bytes(b'audio')
    settings = _settings(tmp_path)
    source = _source(root)
    hashed: list[Path] = []
    monkeypatch.setattr(
        'baccy.upload_plan.sha256', lambda path, root: hashed.append(path) or 'digest'
    )
    assert (
        publish_sessions([source], settings, dry_run=True)[0].status == 'would_upload'
    )
    assert (
        publish_sessions([source], settings, dry_run=True)[0].status == 'would_upload'
    )
    assert hashed == [audio]

    audio.write_bytes(b'changed audio')
    assert (
        publish_sessions([source], settings, dry_run=True)[0].status == 'would_upload'
    )
    assert hashed == [audio, audio]


def test_verified_sync_detects_same_size_remote_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = _settings(tmp_path)
    monkeypatch.setattr(
        'baccy.transport.remote_targets',
        lambda destination: {'project/session/audio.flac': 5},
    )
    uploads: list[Path] = []
    monkeypatch.setattr(
        'baccy.transport.upload',
        lambda plan, path: uploads.append(path) or True,
    )
    monkeypatch.setattr(
        'baccy.transport.remote_hash',
        lambda destination, target: (
            hashlib.sha256(b'audio').hexdigest() if uploads else '0' * 64
        ),
    )

    results = publish_sessions(
        [_source(root)], settings, dry_run=False, sync=True, verify=True
    )

    assert [result.status for result in results] == ['uploaded']
    assert len(uploads) == 1


def test_verified_sync_accepts_matching_remote_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project' / 'session'
    _session(session, 'audio.flac')
    (session / 'audio.flac').write_bytes(b'audio')
    settings = _settings(tmp_path)
    monkeypatch.setattr(
        'baccy.transport.remote_targets',
        lambda destination: {'project/session/audio.flac': 5},
    )

    class Body:
        closed = False

        def iter_chunks(self, chunk_size: int) -> list[bytes]:
            return [b'aud', b'io']

        def close(self) -> None:
            self.closed = True

    body = Body()

    class Client:
        def get_object(self, Bucket: str, Key: str) -> dict[str, object]:
            assert (Bucket, Key) == ('archive', 'project/session/audio.flac')
            return {'Body': body}

    monkeypatch.setattr('baccy.s3.s3_client', lambda destination: Client())
    monkeypatch.setattr(
        'baccy.transport.upload', lambda plan, path: pytest.fail('must not upload')
    )

    results = publish_sessions(
        [_source(root)], settings, dry_run=False, sync=True, verify=True
    )

    assert [result.status for result in results] == ['unchanged']
    assert body.closed


def _session(path: Path, audio_name: str) -> None:
    path.mkdir(parents=True)
    records = [
        {
            'type': 'file_started',
            'media_type': 'audio',
            'stream_id': 'mic',
            'timestamp': '2026-09-24T20:00:00Z',
            'format': 'flac',
            'source': 'device',
            'source_channels': [1],
            'path': audio_name,
        },
        {
            'type': 'file_finished',
            'media_type': 'audio',
            'stream_id': 'mic',
            'path': audio_name,
            'frame_count': 48_000,
            'sample_rate': 48_000,
        },
    ]
    (path / 'session-record.jsonl').write_text(
        ''.join(json.dumps(record) + '\n' for record in records)
    )


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'archive',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': 's3:archive',
                }
            ],
        }
    )


def _source(root: Path) -> ResolvedSource:
    return ResolvedSource(
        source=PathSource(kind='path', name='audio', path=root), root=root
    )


def test_planning_reuses_more_than_16384_source_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baccy.upload_plan import Segment, identify, retain_sources

    rule = _settings(tmp_path).uploads[0]
    from baccy.models import parse_destination

    destination = parse_destination(rule.destination)
    plans = [
        ArtifactPlan(
            project='project',
            source_name='archive',
            session=Path('session'),
            session_root=tmp_path,
            segment=Segment(
                path=Path(f'{i}.flac'),
                timestamp='',
                source='mic',
                channels=[1],
                stored_frames=48000,
                sample_rate=48000,
                track='left',
                format='flac',
            ),
            rule=rule,
            destination=destination,
            target=Path(f'{i}.flac'),
        )
        for i in range(16385)
    ]
    reads = 0

    def digest(path: Path, root: Path) -> str:
        nonlocal reads
        reads += 1
        return 'hash'

    catalog = Catalog(tmp_path)
    revision = [1, 2, 3, 4, 5]
    monkeypatch.setattr('baccy.upload_plan.sha256', digest)
    monkeypatch.setattr('baccy.upload_plan.source_revision', lambda plan: revision)
    for _ in range(2):
        retain_sources(plans)
        for plan in plans:
            identify(plan, revision, None, catalog)
        assert reads == len(plans)
    retain_sources([])


def test_verified_repair_encodes_and_stages_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'audio'
    session = root / 'project/session'
    _session(session, 'audio.wav')
    (session / 'audio.wav').write_bytes(b'audio')
    config = _settings(tmp_path).model_dump()
    config['uploads'][0]['encoding'] = {'format': 'mp3', 'bitrate_kbps': 128}
    settings = Settings.model_validate(config)
    encoded: list[Path] = []
    remote = b'wrong'

    def encode(command: list[str], **kwargs: object) -> None:
        output = Path(command[-1])
        output.write_bytes(b'right')
        encoded.append(output)

    def transfer(plan: ArtifactPlan, path: Path) -> bool:
        nonlocal remote
        remote = path.read_bytes()
        return True

    monkeypatch.setattr('baccy.upload.subprocess.run', encode)
    monkeypatch.setattr(
        'baccy.transport.remote_targets', lambda destination: {'project/audio.mp3': 5}
    )
    monkeypatch.setattr(
        'baccy.transport.remote_hash',
        lambda destination, target: hashlib.sha256(remote).hexdigest(),
    )
    monkeypatch.setattr('baccy.transport.upload', transfer)
    results = publish_sessions([_source(root)], settings, False, sync=True, verify=True)
    assert results[0].status == 'uploaded'
    assert len(encoded) == 1 and not encoded[0].exists()
    assert remote == b'right'
