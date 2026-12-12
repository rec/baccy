import json
import wave
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError
from ufor.journal import audio_stream_parts

from baccy.match import MatchExpression
from baccy.models import PathSource, ResolvedSource, Settings
from baccy.upload import publish_sessions


@pytest.mark.parametrize('destination', ['s3:archive', 'ssh:host:/srv'])
def test_transfer_interrupt_does_not_record_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destination: str
) -> None:
    root = tmp_path / 'recs'
    session = root / 'project' / 'session'
    (session / 'audio').mkdir(parents=True)
    with wave.open(str(session / 'audio' / 'master.wav'), 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(48_000)
        audio.writeframes(b'\0\0' * 48_000)
    (session / 'session-record.jsonl').write_text(
        '\n'.join(
            json.dumps(value)
            for value in [
                {
                    'type': 'file_started',
                    'media_type': 'audio',
                    'stream_id': 'master',
                    'timestamp': '2026-09-26T10:40:08Z',
                    'format': 'wav',
                    'source': 'device',
                    'track_name': 'master',
                    'source_channels': [1],
                    'path': 'audio/master.wav',
                },
                {
                    'type': 'file_finished',
                    'media_type': 'audio',
                    'stream_id': 'master',
                    'path': 'audio/master.wav',
                    'frame_count': 48_000,
                    'sample_rate': 48_000,
                },
            ]
        )
        + '\n'
    )
    if destination.startswith('s3:'):

        class Client:
            def head_object(self, Bucket: str, Key: str) -> dict[str, object]:
                raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')

            def upload_file(self, *args: object, **kwargs: object) -> None:
                raise KeyboardInterrupt

        monkeypatch.setattr('baccy.s3.s3_client', lambda destination: Client())
    else:

        def run(command: list[str]) -> None:
            if command[0] == 'scp':
                raise KeyboardInterrupt

        monkeypatch.setattr('baccy.transport._run', run)
    source = ResolvedSource(
        source=PathSource(kind='path', name='recs', path=root), root=root
    )
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'main',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': destination,
                }
            ],
        }
    )

    with pytest.raises(KeyboardInterrupt):
        publish_sessions([source], settings, False)

    events = settings.backup_root / 'events.jsonl'
    assert not events.exists() or '"result":"uploaded"' not in events.read_text()


def test_upload_rules_prefer_named_main_track_and_skip_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / 'recs'
    session = root / 'project name' / '2026-09-20' / '12-00-00'
    session.mkdir(parents=True)
    records: list[dict[str, object]] = []
    for channel in range(1, 5):
        path = f'audio/{channel}.flac'
        audio = session / path
        audio.parent.mkdir(exist_ok=True)
        audio.write_bytes(b'audio')
        records.extend(
            [
                {
                    'type': 'file_started',
                    'media_type': 'audio',
                    'stream_id': str(channel),
                    'timestamp': '2026-09-20T12:00:00Z',
                    'format': 'flac',
                    'source': 'device',
                    'track_name': 'master mix' if channel == 1 else f'track {channel}',
                    'source_channels': [channel],
                    'path': path,
                },
                {
                    'type': 'file_finished',
                    'media_type': 'audio',
                    'stream_id': str(channel),
                    'path': path,
                    'frame_count': 0 if channel == 1 else 5_808_000,
                    'sample_rate': 48_000,
                },
            ]
        )
    (session / 'session-record.jsonl').write_text(
        ''.join(json.dumps(record) + '\n' for record in records)
    )
    calls: list[list[str]] = []
    monkeypatch.setattr('baccy.transport._run', lambda command: calls.append(command))
    source = ResolvedSource(
        source=PathSource(kind='path', name='recs', path=root), root=root
    )
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'main',
                    'match': 'main and duration > 120',
                    'encoding': {'format': 'source'},
                    'destination': 'ssh:user@host:/srv/recs',
                }
            ],
        }
    )

    writes = []
    first = publish_sessions([source], settings, False, on_write=writes.append)
    second = publish_sessions([source], settings, False)

    assert [result.status for result in first] == ['uploaded']
    assert [result.status for result in second] == ['unchanged']
    assert [result.status for result in writes] == ['writing']
    assert [call[0] for call in calls].count('scp') == 1
    assert [call[0] for call in calls].count('ssh') == 2
    temporary = next(c for c in calls if c[0] == 'scp')[-1]
    assert temporary.startswith(
        'user@host:/srv/recs/project-name/2026-09-20/12-00-00/audio/.baccy-'
    )
    assert calls[-1][-1].endswith(
        ' /srv/recs/project-name/2026-09-20/12-00-00/audio/1.flac'
    )
    warning = (
        'warning: zero frame count in completed audio record: '
        f'{session / "audio/1.flac"}\n'
    )
    assert capsys.readouterr().err == warning * 2
    events = [
        json.loads(line)
        for line in (tmp_path / 'backup' / 'events.jsonl').read_text().splitlines()
    ]
    assert {event['rule'] for event in events} == {'main'}


def test_upload_rules_include_main_tracks_on_dry_run(tmp_path: Path) -> None:
    root = tmp_path / 'recs'
    session = root / 'project' / 'session'
    session.mkdir(parents=True)
    (session / 'audio/master + 20260920-120000.wav').parent.mkdir()
    (session / 'audio/master + 20260920-120000.wav').write_bytes(b'audio')
    (session / 'session-record.jsonl').write_text(
        '\n'.join(
            [
                json.dumps(
                    {
                        'type': 'file_started',
                        'media_type': 'audio',
                        'stream_id': 'mic',
                        'timestamp': '2026-09-20T12:00:00Z',
                        'format': 'wav',
                        'source': 'device',
                        'source_channels': [1],
                        'path': 'audio/master + 20260920-120000.wav',
                    }
                ),
                json.dumps(
                    {
                        'type': 'file_finished',
                        'media_type': 'audio',
                        'stream_id': 'mic',
                        'path': 'audio/master + 20260920-120000.wav',
                        'frame_count': 48_000,
                        'sample_rate': 48_000,
                    }
                ),
            ]
        )
        + '\n'
    )
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'main',
                    'match': 'True',
                    'encoding': {'format': 'mp3', 'bitrate_kbps': 128},
                    'destination': 'ssh:host:/srv/recs',
                }
            ],
        }
    )
    source = ResolvedSource(
        source=PathSource(kind='path', name='recs', path=root), root=root
    )

    results = publish_sessions([source], settings, True)

    assert [(result.relative_path, result.status) for result in results] == [
        (Path('project/20260920-120000.mp3'), 'would_upload')
    ]
    assert not (tmp_path / 'backup').exists()


@pytest.mark.parametrize('separate_capture_clock', [False, True])
def test_upload_accepts_headerless_compact_audio_records(
    tmp_path: Path, separate_capture_clock: bool
) -> None:
    root = tmp_path / 'recs'
    session = root / 'project' / 'session'
    audio = session / 'audio' / 'mic.flac'
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b'audio')
    clock = 'capture-clock' if separate_capture_clock else 'mic-clock'
    clock_record = {
        'type': 'clock_observation',
        'timebases': [
            {
                'name': clock,
                'kind': 'physical',
                'rate': {'numerator': 48_000, 'denominator': 1},
            },
        ],
    }
    (session / 'session-record.jsonl').write_text(
        '\n'.join(
            [
                json.dumps(
                    {
                        'type': 'source_online',
                        'timestamp': '2026-09-24T20:00:00Z',
                        'source': 'Mic',
                        'clock_id': 'mic-clock',
                        'channel_count': 1,
                        'sample_rate': 48_000,
                    }
                ),
                *([json.dumps(clock_record)] if separate_capture_clock else []),
                json.dumps(
                    {
                        'type': 'file_started',
                        'timestamp': '2026-09-24T20:00:00Z',
                        'stream_id': 'audio:Mic:1',
                        'clock_id': clock,
                        'path': 'audio/mic.flac',
                        'source_channels': [1],
                    }
                ),
                json.dumps(
                    {
                        'type': 'file_finished',
                        'timestamp': '2026-09-24T20:01:00Z',
                        'stream_id': 'audio:Mic:1',
                        'clock_id': clock,
                        'path': 'audio/mic.flac',
                        'source_channels': [1],
                        'frame_count': 48_000,
                    }
                ),
            ]
        )
        + '\n'
    )
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'archive',
                    'match': 'format == "flac" and device == "Mic" and duration == 1',
                    'encoding': {'format': 'source'},
                    'destination': 's3:archive',
                }
            ],
        }
    )
    source = ResolvedSource(
        source=PathSource(kind='path', name='recs', path=root), root=root
    )

    results = publish_sessions([source], settings, dry_run=True)

    assert [(result.relative_path, result.status) for result in results] == [
        (Path('project/session/audio/mic.flac'), 'would_upload')
    ]


@pytest.mark.parametrize('version', [4, 5])
def test_upload_uses_stored_length_instead_of_session_position(
    tmp_path: Path, version: int
) -> None:
    root = tmp_path / 'recs'
    session = root / 'project' / 'session'
    session.mkdir(parents=True)
    (session / 'mic.flac').write_bytes(b'audio')
    journal = session / 'session-record.jsonl'
    start = dict(
        type='file_started',
        timestamp='2026-09-24T20:00:00Z',
        stream_id='audio:Mic:1',
        path='mic.flac',
        clock_id='mic',
        source_channels=[1],
        sample_rate=48000,
        frame_count=172800000,
    )
    finish = dict(start, type='file_finished', frame_count=173280000)
    header = dict(type='header', version=version, started_at=start['timestamp'])
    settings = Settings.model_validate(
        {
            'backup_root': tmp_path / 'backup',
            'uploads': [
                {
                    'name': 'archive',
                    'match': 'duration == 10',
                    'encoding': {'format': 'source'},
                    'destination': 's3:archive',
                }
            ],
        }
    )
    source = ResolvedSource(
        source=PathSource(kind='path', name='recs', path=root), root=root
    )
    journal.write_text(''.join(json.dumps(r) + '\n' for r in [header, start, finish]))
    (failure,) = publish_sessions([source], settings, dry_run=True)
    assert failure.status == 'failed' and 'quantity count' in failure.detail
    finish['quantity_count'] = 480000
    journal.write_text(''.join(json.dumps(r) + '\n' for r in [header, start, finish]))
    (result,) = publish_sessions([source], settings, dry_run=True)
    assert result.status == 'would_upload'
    discard = dict(start, type='file_discarded')
    journal.write_text(
        ''.join(json.dumps(r) + '\n' for r in [header, start, discard, finish])
    )
    assert publish_sessions([source], settings, dry_run=True) == []


@pytest.mark.parametrize(
    'expression',
    [
        'unknown',
        'duration + 1 > 2',
        'device.lower() == "device"',
        'channels[0] == 1',
        '[item for item in channels]',
        'x' * 513,
        "'x' * 257",
    ],
)
def test_match_expressions_reject_unsafe_syntax(expression: str) -> None:
    with pytest.raises(ValueError):
        MatchExpression(expression)


def test_match_expressions_support_boolean_composition_and_membership() -> None:
    expression = MatchExpression(
        "(main and duration > 120) or (format in ['wav', 'flac'] and not has_player)"
    )

    assert expression.matches(
        {
            'duration': 120,
            'main': False,
            'device': 'device',
            'channels': [1],
            'track': '',
            'format': 'flac',
            'player': None,
            'has_player': False,
        }
    )


def test_config_rejects_legacy_upload_policy(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match='ssh_url'):
        Settings.model_validate(
            {
                'backup_root': tmp_path / 'backup',
                'uploads': [{'ssh_url': 'host:/srv/recs'}],
            }
        )


def test_recorder_stream_ids_preserve_legacy_names_and_canonical_escaping() -> None:
    assert audio_stream_parts('audio:old%20track') == ('legacy', 'old track')
    assert audio_stream_parts('audio:my%20device:L%2FR:take%3A1') == (
        'my device',
        'L/R',
    )
    for bad in ('audio:my device:left', 'audio:device:L%2fR', 'audio:d:t:extra:field'):
        with pytest.raises(ValueError):
            audio_stream_parts(bad)
