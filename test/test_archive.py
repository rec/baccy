import hashlib
import json
import wave
from pathlib import Path
from typing import BinaryIO

import pytest
from ufor.codec import parse_score
from ufor.recording import AudioStream, RecordingScore

from baccy import archive
from baccy.cli import main


def test_restore_without_originals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / 'sources'
    base.mkdir()
    first, second = base / 'first', base / 'second'
    _recording(first, 'continued_at', second)
    _recording(second, 'continued_from', first)
    source = _manifest(base, 'session', 'first')
    original = (first / 'recording.toml').read_bytes()
    (base / 'incident.json').write_text('{"dropped":3}')
    slides = base / 'slides.json'
    slides.write_text(
        json.dumps(
            dict(
                version=1,
                host='slides',
                run='evening',
                files=[dict(role='observation', path='incident.json')],
                playback=[
                    dict(
                        timebase=dict(name='ms', rate=dict(numerator=1000)),
                        session_timebase=dict(
                            name='frames', rate=dict(numerator=48000)
                        ),
                        anchor=dict(
                            source=dict(timebase='ms', tick=0),
                            session=dict(timebase='frames', tick=96000),
                            timing_source='measured',
                        ),
                        events=[
                            dict(tick=t, ordinal=i, action=a, playback_tick=1000)
                            for i, (t, a) in enumerate(
                                [(1000, 'pause'), (6000, 'resume')]
                            )
                        ],
                    )
                ],
            )
        )
    )
    package = tmp_path / 'show'
    destination = tmp_path / 'different'
    reference = tmp_path / 'reference.wav'
    _render(first / 'take.wav', reference)
    assert main(['archive', 'create', str(package), str(source), str(slides)]) == 0
    assert (first / 'recording.toml').read_bytes() == original
    base.rename(tmp_path / 'offline')
    assert main(['archive', 'inspect', str(package)]) == 0
    assert main(['archive', 'verify', str(package)]) == 0
    assert main(['archive', 'restore', str(package), str(destination)]) == 0
    capsys.readouterr()
    package.rename(tmp_path / 'disconnected')
    restored = archive.verify(destination)
    assert restored.hosts[1].contribution.playback[0].session_ticks() == [
        144000,
        384000,
    ]
    assert (destination / '2/incident.json').read_text() == '{"dropped":3}'
    assert (destination / '1/first/recording.toml').read_bytes() == original
    entry = destination / '1/first/portable.toml'
    score = parse_score(entry.read_text())
    assert isinstance(score, RecordingScore)
    stream = score.body.streams[0]
    assert isinstance(stream, AudioStream)
    assert stream.gaps[0].end == 48100
    next_index = entry.parent / score.body.continued_at[0]
    following = parse_score(next_index.read_text())
    assert isinstance(following, RecordingScore)
    assert following.body.continued_from
    assert (next_index.parent / following.body.continued_from).samefile(entry)
    assert (next_index.parent / 'take.wav').is_file()
    rendered = tmp_path / 'restored.wav'
    _render(entry.parent / 'take.wav', rendered)
    assert reference.read_bytes() == rendered.read_bytes()


def test_recs_reopens_relocated_chain(tmp_path: Path) -> None:
    reader = pytest.importorskip('recs.recording.read')
    finalize = pytest.importorskip('recs.recording.finalize')
    files = pytest.importorskip('recs.recording.files')
    root = tmp_path / 'originals'
    root.mkdir()
    first, second = root / 'one', root / 'two'
    for path, field, other in [
        (first, 'continued_at', second),
        (second, 'continued_from', first),
    ]:
        _capture(path, field, other)
        finalize.finalize_recording(path / 'session-record.jsonl')
    archive.create(tmp_path / 'package', [_manifest(root, 'session', 'one')])
    root.rename(tmp_path / 'offline')
    archive.restore(tmp_path / 'package', tmp_path / 'restored')
    chain = reader.read_recording_chain(tmp_path / 'restored/1/one/portable.toml')
    assert [p.parent.name for p, _ in chain] == ['one', 'two']
    for path, document in chain:
        assert document.body.state == 'sealed'
        assert document.body.streams[0].gaps[0].start == 48000
        verified = files.verify_recording(document, path.parent)
        assert verified.audio_frames == 48000
        assert verified.gap_frames == 100


def test_recursive_scores_and_missing_sample(tmp_path: Path) -> None:
    root = tmp_path / 'library'
    _capture(root, 'continued_at', tmp_path / 'unused')
    source = _manifest(root, 'score', 'preset.toml')
    (root / 'preset.toml').write_text(
        'kind="preset"\nname="one"\ntitle="One"\nscore={path="base.toml"}\n'
    )
    (root / 'base.toml').write_text(_RECORDING)
    archive.create(tmp_path / 'show', [source])
    (root / 'take.wav').rename(tmp_path / 'removed.wav')
    incomplete = archive.create(tmp_path / 'incomplete', [source])
    assert 'take.wav' in incomplete.hosts[0].missing
    assert archive.verify(tmp_path / 'incomplete').incomplete
    root.rename(tmp_path / 'offline')
    report = archive.restore(tmp_path / 'show', tmp_path / 'restored').hosts[0]
    assert report.material['preset.toml'] == 'replay inputs'
    assert report.dependencies['recs:/preset.toml']['base.toml'] == 'recs:/base.toml'
    assert set(report.files) == {'preset.toml', 'base.toml', 'take.wav'}


@pytest.mark.parametrize('altered', [True, False])
def test_bad_payload_never_publishes_restore(tmp_path: Path, altered: bool) -> None:
    manifest = _manifest(tmp_path, 'asset', 'sample')
    (tmp_path / 'sample').write_bytes(b'original')
    package = tmp_path / 'show'
    archive.create(package, [manifest])
    sample = package / '1/sample'
    if altered:
        sample.write_bytes(b'modified')
    else:
        sample.rename(tmp_path / 'removed')
    destination = tmp_path / 'new'
    with pytest.raises(ValueError, match='1/sample'):
        archive.restore(package, destination)
    assert not destination.exists()


def test_unknown_version_preserves_evidence_without_following_events(
    tmp_path: Path,
) -> None:
    manifest = _manifest(tmp_path, 'session', 'take')
    take = tmp_path / 'take'
    take.mkdir()
    raw = (
        b'{"type":"header","version":6,"continued_at":"unknown-format"}\n'
        b'{"type":"new_media","path":"new-take"}\n{"type":"footer"}\n'
    )
    (take / 'session-record.jsonl').write_bytes(raw)
    (take / 'new-take').write_bytes(b'future')
    package = tmp_path / 'show'
    destination = tmp_path / 'restored'
    assert main(['archive', 'create', str(package), str(manifest)]) == 3
    assert main(['archive', 'verify', str(package)]) == 3
    assert main(['archive', 'restore', str(package), str(destination)]) == 3
    assert (destination / '1/take/session-record.jsonl').read_bytes() == raw
    assert not (destination / '1/take/new-take').exists()
    (package / '1/take/session-record.jsonl').write_bytes(raw + b'changed')
    assert main(['archive', 'verify', str(package)]) == 1


@pytest.mark.parametrize(
    'header', ['{"type":"import"}', '{"type":"header","version":3}']
)
def test_legacy_journal_uses_stored_frame_count(tmp_path: Path, header: str) -> None:
    manifest = _manifest(tmp_path, 'session', 'take')
    take = tmp_path / 'take'
    take.mkdir()
    (take / 'session-record.jsonl').write_text(
        header + '\n'
        '{"type":"file_started","stream_id":"audio:a","path":"clip"}\n'
        '{"type":"file_finished","stream_id":"audio:a","path":"clip","frame_count":1}\n'
        '{"type":"footer"}\n'
    )
    (take / 'clip').write_bytes(b'a')
    package = tmp_path / 'show'
    assert not archive.create(package, [manifest]).incomplete
    assert not archive.verify(package).incomplete
    assert (package / '1/take/clip').read_bytes() == b'a'


def test_interrupted_recording_is_evidence(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, 'session', 'take')
    take = tmp_path / 'take'
    take.mkdir()
    log = take / 'session-record.jsonl'
    log.write_text(
        '{"type":"header","version":5}\n{"type":"file_started","stream_id":"midi:a","path":"events"}\n{"type":'
    )
    (take / 'events').write_bytes(b'event')
    report = archive.create(tmp_path / 'show', [manifest]).hosts[0]
    assert len(report.partial) == 3
    assert (
        tmp_path / 'show/1/take/session-record.jsonl'
    ).read_bytes() == log.read_bytes()
    assert 'take/events' in report.files


def test_never_load_python_provider(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, 'score', 'provider.py')
    (tmp_path / 'provider.py').write_text('raise RuntimeError')
    report = archive.create(tmp_path / 'show', [manifest]).hosts[0]
    assert report.external
    assert not report.files


def test_declared_hash_and_links(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, 'asset', 'sample')
    data = json.loads(manifest.read_text())
    data['files'][0]['content'] = {'sha256': hashlib.sha256(b'expected').hexdigest()}
    manifest.write_text(json.dumps(data))
    path = tmp_path / 'sample'
    path.write_bytes(b'wrong')
    with pytest.raises(ValueError, match='content mismatch'):
        archive.create(tmp_path / 'show', [manifest])
    path.rename(tmp_path / 'original')
    path.symlink_to(tmp_path / 'original')
    with pytest.raises(OSError):
        archive.create(tmp_path / 'show', [manifest])
    assert not (tmp_path / 'show').exists()


def test_source_changed_after_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest(tmp_path, 'asset', 'sample')
    sample = tmp_path / 'sample'
    sample.write_bytes(b'old')
    original = archive.write_stream

    def change(source: BinaryIO, output: BinaryIO, size: int) -> tuple[str, bytes]:
        result = original(source, output, size)
        if size == 3:
            sample.write_bytes(b'new')
        return result

    monkeypatch.setattr(archive, 'write_stream', change)
    with pytest.raises(ValueError, match='source changed'):
        archive.create(tmp_path / 'package', [manifest])
    assert not (tmp_path / 'package').exists()


def test_restore_preserves_existing_directory(tmp_path: Path) -> None:
    source = _manifest(tmp_path, 'observation', 'incident')
    (tmp_path / 'incident').write_text('recorded')
    archive.create(tmp_path / 'package', [source])
    existing = tmp_path / 'existing'
    existing.mkdir()
    with pytest.raises(FileExistsError):
        archive.restore(tmp_path / 'package', existing)
    assert not list(existing.iterdir())


def test_unlisted_file_and_unsafe_manifest_are_rejected(tmp_path: Path) -> None:
    source = _manifest(tmp_path, 'asset', 'picture')
    (tmp_path / 'picture').write_bytes(b'image')
    package = tmp_path / 'show'
    archive.create(package, [source])
    (package / 'unlisted').touch()
    with pytest.raises(ValueError, match='unlisted'):
        archive.verify(package)
    index = package / 'inventory.json'
    data = json.loads(index.read_bytes())
    files = data['hosts'][0]['files']
    files['../outside'] = files.pop('picture')
    index.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='declared root'):
        archive.restore(package, tmp_path / 'new')
    assert not (tmp_path / 'new').exists()


def test_offline_slide_assets_and_external_dependencies(tmp_path: Path) -> None:
    source = _manifest(tmp_path, 'score', 'slides.json')
    photo = tmp_path / 'photo.jpg'
    photo.write_bytes(b'photo')
    asset = dict(
        name='local',
        encoding='jpg',
        location=dict(kind='relative_file', path='photo.jpg'),
        content=dict(byte_length=5),
    )
    remote = dict(
        name='extra',
        encoding='jpg',
        location=dict(kind='download', url='https://example.org/extra.jpg'),
        content={},
    )
    score = dict(
        kind='slideshow',
        name='slides',
        title='Slides',
        timebase=dict(name='ms', rate=dict(numerator=1000)),
        body=dict(
            assets=[asset, remote],
            items=[dict(name='one', asset='local', duration=1000, alt='scene')],
        ),
    )
    (tmp_path / 'slides.json').write_text(json.dumps(score))
    package = tmp_path / 'show'
    assert main(['archive', 'create', str(package), str(source)]) == 3
    report = archive.verify(package).hosts[0]
    assert report.material['slides.json'] == 'incomplete inputs'
    assert report.external == ['slides.json: extra (download)']
    assert report.files['photo.jpg'].sha256 == hashlib.sha256(b'photo').hexdigest()


def _manifest(root: Path, role: str, path: str) -> Path:
    manifest = root / 'host.json'
    manifest.write_text(
        json.dumps(
            dict(
                version=1,
                host='recs',
                run='evening',
                files=[dict(role=role, path=path)],
            )
        )
    )
    return manifest


def _recording(path: Path, field: str, other: Path) -> None:
    _capture(path, field, other)
    link = str(other / 'recording.toml')
    value = [link] if field == 'continued_at' else link
    (path / 'recording.toml').write_text(
        _RECORDING.replace('[body]', f'[body]\n{field} = {json.dumps(value)}')
    )


def _capture(path: Path, field: str, other: Path) -> None:
    path.mkdir()
    with wave.open(str(path / 'take.wav'), 'wb') as output:
        output.setparams((1, 2, 48000, 48000, 'NONE', ''))
        output.writeframes(b'\x00\x10\x00\xf0' * 24000)
    start = '2026-10-16T22:00:00Z'
    end = '2026-10-16T22:00:01Z'
    common = dict(stream_id='audio:mic:main', clock_id='audio', source_channels=[1])
    link = str(other / 'session-record.jsonl')
    records = [
        dict(
            type='header',
            version=5,
            started_at=start,
            continued_from=link if field == 'continued_from' else None,
        ),
        dict(
            type='file_started',
            timestamp=start,
            frame_count=0,
            path='take.wav',
            sample_rate=48000,
            **common,
        ),
        dict(
            type='file_finished',
            timestamp=end,
            frame_count=48000,
            path='take.wav',
            sample_rate=48000,
            quantity_count=48000,
            **common,
        ),
        dict(
            type='audio_timeline',
            start=0,
            end=48100,
            gaps=[dict(start=48000, end=48100, reason='input_overflow')],
            **common,
        ),
        dict(type='footer', ended_at=end, duration_seconds=1),
    ]
    if field == 'continued_at':
        records.insert(
            -1, dict(type='session_continued_at', timestamp=end, continued_at=link)
        )
    (path / 'session-record.jsonl').write_text(
        ''.join(json.dumps(r) + '\n' for r in records)
    )


def _render(source: Path, destination: Path) -> None:
    with (
        wave.open(str(source), 'rb') as audio,
        wave.open(str(destination), 'wb') as output,
    ):
        output.setparams(audio.getparams())
        samples = memoryview(audio.readframes(48000)).cast('h')
        assert len(samples) == 48000
        output.writeframes(
            b''.join((s // 2).to_bytes(2, 'little', signed=True) for s in samples)
        )


_RECORDING = """
kind = "recording"
name = "take"
title = "Test recording"
[[timebases]]
name = "audio"
rate = { numerator = 48000 }
[[assets]]
name = "take"
encoding = "WAV/PCM_16"
location = { kind = "relative_file", path = "take.wav" }
content = {}
[body]
state = "sealed"
[[body.streams]]
kind = "audio"
name = "main"
source_id = "audio:mic:main"
stream = { timebase = "audio", channels = ["mono"] }
end = 48100
fragments = [{asset="take",start=0,count=48000}]
gaps = [{start=48000,end=48100,reason="input_overflow"}]
"""
