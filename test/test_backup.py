import errno
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO

import pytest

from baccy.backup import BackupLock, run_backup
from baccy.catalog import Catalog
from baccy.copy import _write_stream
from baccy.importer import _verify_session, import_recs
from baccy.models import PathSource, Settings


@pytest.fixture(autouse=True)
def disable_network_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('baccy.backup.NetworkDiscovery.discover', lambda self: [])


def _settings(
    source: Path, destination: Path, stability_seconds: float = 0
) -> Settings:
    return Settings(
        backup_root=destination,
        discover_removable=False,
        stability_seconds=stability_seconds,
        sources=[PathSource(kind='path', name='source', path=source)],
    )


def test_backup_copies_metadata_before_media_and_then_skips_it(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'audio.wav').write_bytes(b'audio')
    (source / 'recording.toml').write_text('format = "recs"\n')
    (source / 'session-record.jsonl').write_text('{"type":"header"}\n')
    destination = tmp_path / 'backup'

    first = run_backup(_settings(source, destination))
    second = run_backup(_settings(source, destination))

    assert [r.relative_path for r in first.results] == [
        Path('recording.toml'),
        Path('session-record.jsonl'),
        Path('audio.wav'),
    ]
    assert first.copied == 3
    assert second.unchanged == 3
    assert (destination / 'photo' / 'source' / 'audio.wav').read_bytes() == b'audio'


def test_backup_copies_project_sessions_to_the_canonical_project_directory(
    tmp_path: Path,
) -> None:
    source = tmp_path / 'source'
    session = source / 'concert' / 'session'
    session.mkdir(parents=True)
    (session / 'recording.toml').write_text('format = "recs"\n')
    (session / 'session-record.jsonl').write_text('{"type":"header"}\n')
    destination = tmp_path / 'backup'
    settings = Settings.model_validate(
        {
            'backup_root': destination,
            'discover_removable': False,
            'stability_seconds': 0,
            'sources': [{'kind': 'path', 'name': 'source', 'path': source}],
        }
    )

    run_backup(settings)

    assert (
        destination / 'audio' / 'concert' / 'session' / 'recording.toml'
    ).read_text() == ('format = "recs"\n')
    assert not (destination / 'photo' / 'source' / 'concert').exists()


@pytest.mark.parametrize('name', ['photo.jpg', 'events.jsonl'])
@pytest.mark.parametrize('shift_seconds', [-3600, 3600])
def test_backup_skips_hashing_verified_files_after_timestamp_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, shift_seconds: int
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    path = source / name
    path.write_bytes(b'unchanged content\n')
    old = time.time_ns() - 7_200_000_000_000
    os.utime(path, ns=(old, old))
    destination = tmp_path / 'backup'
    settings = _settings(source, destination)
    run_backup(settings)
    backup = destination / 'photo' / 'source' / name
    original = backup.stat()
    shifted = path.stat().st_mtime_ns + shift_seconds * 1_000_000_000
    os.utime(path, ns=(shifted, shifted))

    verified = run_backup(settings)

    assert verified.unchanged == 1
    assert backup.stat().st_mtime_ns == original.st_mtime_ns
    record = Catalog(destination).latest('source', Path(name))
    assert record is not None
    assert record['mtime_ns'] == path.stat().st_mtime_ns

    def forbid_hash(path: Path) -> str:
        pytest.fail('verified unchanged files must not be hashed again')

    monkeypatch.setattr('baccy.copy.sha256', forbid_hash)

    assert run_backup(settings).unchanged == 1


def test_backup_defers_recent_ordinary_files(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'audio.wav').write_bytes(b'audio')

    result = run_backup(_settings(source, tmp_path / 'backup', stability_seconds=3600))

    assert result.deferred == 1
    assert result.copied == 0


def test_backup_lock_is_at_backup_root(tmp_path: Path) -> None:
    with BackupLock(tmp_path) as lock:
        assert lock.path == tmp_path / '.lock'
        assert lock.path.exists()


@pytest.mark.parametrize('same_destination', [False, True])
def test_import_can_publish_while_backup_is_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_destination: bool
) -> None:
    recordings = tmp_path / 'recordings'
    relative = Path('concert/session/session-record.jsonl')
    journal = recordings / relative
    journal.parent.mkdir(parents=True)
    original = '{"type":"header","project_name":"concert"}\n'
    journal.write_text(original)

    source = tmp_path / 'source'
    backup_file = relative if same_destination else Path('photo.jpg')
    (source / backup_file).parent.mkdir(parents=True)
    (source / backup_file).write_text('{"type":"header"}\n')
    settings = _settings(source, tmp_path / 'backup')
    destination = settings.backup_root / 'audio' / relative
    copying = threading.Event()
    resume = threading.Event()

    def pause_copy(
        input_file: BinaryIO, output_file: BinaryIO, size: int
    ) -> tuple[str, bytes]:
        copying.set()
        assert resume.wait(timeout=10)
        return _write_stream(input_file, output_file, size)

    monkeypatch.setattr('baccy.copy._write_stream', pause_copy)
    monkeypatch.setattr('baccy.catalog._COMPACT_AFTER', 1)

    with ThreadPoolExecutor(max_workers=2) as executor:
        backup = executor.submit(run_backup, settings)
        try:
            assert copying.wait(timeout=10)
            imported = executor.submit(import_recs, [recordings], settings, True, None)
            assert imported.result(timeout=5).copied == 1
            assert destination.read_text() == original
        finally:
            resume.set()
        result = backup.result(timeout=10)

    assert destination.read_text() == original
    assert result.deferred == int(same_destination)
    assert result.copied == int(not same_destination)
    catalog = Catalog(settings.backup_root)
    session = (Path('audio') / relative).parent
    assert catalog.latest(str(journal.parent), session, 'import') is not None
    if not same_destination:
        assert catalog.latest('source', backup_file) is not None


def test_import_reports_conflict_if_backup_publishes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relative = Path('concert/session/session-record.jsonl')
    source = tmp_path / 'source'
    (source / relative).parent.mkdir(parents=True)
    original = '{"type":"header"}\n'
    (source / relative).write_text(original)
    recordings = tmp_path / 'recordings'
    (recordings / relative).parent.mkdir(parents=True)
    (recordings / relative).write_text('{"type":"header","project_name":"concert"}\n')
    settings = _settings(source, tmp_path / 'backup')
    destination = settings.backup_root / 'audio' / relative
    ready = threading.Event()
    resume = threading.Event()

    def pause_import(session: Path, staged: Path) -> None:
        _verify_session(session, staged)
        ready.set()
        assert resume.wait(timeout=10)

    monkeypatch.setattr('baccy.importer._verify_session', pause_import)

    with ThreadPoolExecutor(max_workers=2) as executor:
        imported = executor.submit(import_recs, [recordings], settings, True, None)
        try:
            assert ready.wait(timeout=10)
            assert not destination.parent.exists()
            backup = executor.submit(run_backup, settings)
            assert backup.result(timeout=5).copied == 1
        finally:
            resume.set()
        result = imported.result(timeout=10)

    assert result.failed == 1
    assert 'import conflict' in (result.results[0].detail or '')
    assert destination.read_text() == original


def test_disk_full_stops_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'recording.toml').write_text('format = "recs"\n')

    def no_space(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, 'disk full')

    def publish(*args: object, **kwargs: object) -> None:
        raise AssertionError('publication must not start after disk exhaustion')

    monkeypatch.setattr('baccy.backup.copy_candidate', no_space)
    monkeypatch.setattr('baccy.backup.publish_sessions', publish)

    result = run_backup(_settings(source, tmp_path / 'backup'))

    assert result.failed == 1


@pytest.mark.parametrize('name', ['audio.wav', 'session-record.jsonl'])
def test_interrupted_copy_removes_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    (source / name).write_bytes(b'audio\n')

    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr('baccy.copy._write_stream', interrupt)
    backup = tmp_path / 'backup'

    with pytest.raises(KeyboardInterrupt):
        run_backup(_settings(source, backup))

    assert not list(backup.rglob('.baccy-*.tmp'))


def test_backup_records_one_deferred_event_per_deferral_cycle(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    path = source / 'audio.wav'
    path.write_bytes(b'audio')
    destination = tmp_path / 'backup'
    settings = _settings(source, destination, stability_seconds=3600)

    run_backup(settings)
    run_backup(settings)
    events = [
        json.loads(line)
        for line in (destination / 'events.jsonl').read_text().splitlines()
    ]
    assert [event['result'] for event in events] == ['deferred']

    old = time.time_ns() - 7_200_000_000_000
    os.utime(path, ns=(old, old))
    run_backup(settings)
    path.write_bytes(b'changed')
    run_backup(settings)
    events = [
        json.loads(line)
        for line in (destination / 'events.jsonl').read_text().splitlines()
    ]

    assert [event['result'] for event in events] == ['deferred', 'copied', 'deferred']


def test_backup_dry_run_does_not_write(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'recording.toml').write_text('format = "recs"\n')
    destination = tmp_path / 'backup'

    result = run_backup(_settings(source, destination), dry_run=True)

    assert result.would_copy == 1
    assert result.copied == 0
    assert result.results[0].status == 'would_copy'
    assert not destination.exists()


def test_backup_defers_jsonl_with_partial_final_line(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'session-record.jsonl').write_text('{"type":"header"}')

    result = run_backup(_settings(source, tmp_path / 'backup'))

    assert result.deferred == 1
    assert result.copied == 0


def test_backup_appends_jsonl_without_creating_dot_baccy(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    journal = source / 'session-record.jsonl'
    journal.write_text('{"type":"header"}\n')
    destination = tmp_path / 'backup'
    settings = _settings(source, destination)
    run_backup(settings)
    journal.write_text('{"type":"header"}\n{"type":"event"}\n')

    result = run_backup(settings)

    assert result.copied == 1
    assert (
        destination / 'photo' / 'source' / 'session-record.jsonl'
    ).read_text() == '{"type":"header"}\n{"type":"event"}\n'
    assert not (destination / '.baccy').exists()


def test_backup_defers_active_recs_audio_until_finished(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    journal = source / 'session-record.jsonl'
    journal.write_text('{"type":"file_started","stream_id":"mic","path":"audio.wav"}\n')
    (source / 'audio.wav').write_bytes(b'audio')
    destination = tmp_path / 'backup'
    settings = _settings(source, destination)

    active = run_backup(settings)
    journal.write_text(
        '{"type":"file_started","stream_id":"mic","path":"audio.wav"}\n'
        '{"type":"file_finished","stream_id":"mic","path":"audio.wav"}\n'
    )
    finished = run_backup(settings)

    assert active.deferred == 1
    assert finished.copied == 2
    assert (destination / 'photo' / 'source' / 'audio.wav').read_bytes() == b'audio'


def test_backup_replaces_changed_destination_without_retaining_version(
    tmp_path: Path,
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    path = source / 'recording.toml'
    path.write_text('version = 1\n')
    destination = tmp_path / 'backup'
    settings = _settings(source, destination)
    run_backup(settings)
    path.write_text('version = 2\n')

    result = run_backup(settings)

    assert result.copied == 1
    assert (
        destination / 'photo' / 'source' / 'recording.toml'
    ).read_text() == 'version = 2\n'
    assert not (destination / '.baccy').exists()


def test_backup_preserves_destination_when_source_disappears(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'recording.toml').write_text('format = "recs"\n')
    destination = tmp_path / 'backup'
    settings = _settings(source, destination)
    run_backup(settings)
    (source / 'recording.toml').unlink()
    source.rmdir()

    result = run_backup(settings)

    assert result.unavailable == 1
    assert (destination / 'photo' / 'source' / 'recording.toml').exists()


def test_backup_rejects_overlapping_source_and_destination_without_writing(
    tmp_path: Path,
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    settings = _settings(source, source / 'backup')

    with pytest.raises(ValueError, match='must not overlap'):
        run_backup(settings)

    assert not (source / 'backup').exists()


def test_interrupted_journal_growth_preserves_previous_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    journal = source / 'events.jsonl'
    journal.write_bytes(b'{}\n')
    settings = _settings(source, tmp_path / 'backup')
    run_backup(settings)
    journal.write_bytes(b'{}\n{"event":1}\n')

    def short_write(
        input_file: BinaryIO, output_file: BinaryIO, size: int
    ) -> tuple[str, bytes]:
        output_file.write(input_file.read(size - 1))
        raise OSError('interrupted')

    monkeypatch.setattr('baccy.copy._write_stream', short_write)
    assert run_backup(settings).failed == 1
    assert (settings.backup_root / 'photo/source/events.jsonl').read_bytes() == b'{}\n'


def test_backup_repairs_same_size_damage_and_rejects_link(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    original = source / 'photo.jpg'
    original.write_bytes(b'good')
    settings = _settings(source, tmp_path / 'backup')
    run_backup(settings)
    target = settings.backup_root / 'photo/source/photo.jpg'
    target.write_bytes(b'bad!')
    assert run_backup(settings).copied == 1
    assert target.read_bytes() == b'good'
    target.unlink()
    target.symlink_to(original)
    assert run_backup(settings).failed == 1
    assert original.read_bytes() == b'good'


@pytest.mark.parametrize('names', [('one', 'two'), ('two', 'one')])
def test_distinct_cards_cannot_mix_sessions(
    tmp_path: Path, names: tuple[str, str]
) -> None:
    for name in names:
        session = tmp_path / name / 'project/session'
        session.mkdir(parents=True)
        (session / 'session-record.jsonl').write_text('{"type":"header"}\n')
        (session / 'audio.flac').write_text(name)
    backup = tmp_path / 'backup'
    first, second = names

    def settings(name: str) -> Settings:
        return Settings(
            backup_root=backup,
            discover_removable=False,
            stability_seconds=0,
            sources=[PathSource(kind='path', name=name, path=tmp_path / name)],
        )

    assert run_backup(settings(first)).copied == 2
    (tmp_path / second / 'project/session/extra.wav').write_bytes(b'other')
    result = run_backup(settings(second))
    assert result.unchanged == 1
    assert result.failed == 2
    archived = backup / 'audio/project/session'
    assert (archived / 'audio.flac').read_text() == first
    assert not (archived / 'extra.wav').exists()


def test_filtered_journal_still_protects_recording(tmp_path: Path) -> None:
    root = tmp_path / 'card'
    root.mkdir()
    (root / 'session-record.jsonl').write_text(
        '{"type":"file_started","stream_id":"mic","path":"audio.flac"}\n'
    )
    (root / 'audio.flac').write_bytes(b'audio')
    settings = Settings(
        backup_root=tmp_path / 'backup',
        discover_removable=False,
        stability_seconds=0,
        sources=[PathSource(kind='path', name='one', path=root, include=['*.flac'])],
    )
    assert run_backup(settings).deferred == 1


def test_unreadable_directory_does_not_hide_readable_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'card'
    denied = root / 'denied'
    denied.mkdir(parents=True)
    (root / 'readable').write_text('ok')
    original = Path.iterdir

    def listing(path: Path) -> list[Path]:
        if path == denied:
            raise PermissionError('denied')
        return list(original(path))

    monkeypatch.setattr(Path, 'iterdir', listing)
    result = run_backup(_settings(root, tmp_path / 'backup'))
    assert result.failed == result.copied == 1


def test_imported_session_is_not_owned_by_backup_source(tmp_path: Path) -> None:
    root = tmp_path / 'input'
    session = root / 'concert/session'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","project_name":"concert"}\n'
    )
    audio = session / 'audio.wav'
    audio.write_bytes(b'old')
    settings = _settings(root, tmp_path / 'backup')
    assert import_recs([root], settings, True, None).copied == 1
    audio.write_bytes(b'new')
    assert run_backup(settings).failed == 1
    assert (
        settings.backup_root / 'audio/concert/session/audio.wav'
    ).read_bytes() == b'old'
