from pathlib import Path

import pytest

from baccy.catalog import Catalog
from baccy.importer import import_recs
from baccy.models import Settings


@pytest.mark.parametrize('change', ['late', 'rewrite', 'replace'])
def test_move_preserves_changes_after_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    session = tmp_path / 'input' / 'session'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","project_name":"concert"}\n{"type":"footer"}\n'
    )
    (session / 'audio').write_bytes(b'old')
    settings = Settings(backup_root=tmp_path / 'backup')
    append = Catalog.append

    def update(catalog: Catalog, event: dict[str, object]) -> None:
        append(catalog, event)
        if change == 'replace':
            session.rename(tmp_path / 'previous')
            session.mkdir()
        (session / change if change == 'late' else session / 'audio').write_bytes(
            b'new'
        )

    monkeypatch.setattr(Catalog, 'append', update)
    with pytest.raises(OSError, match='differs|replaced'):
        import_recs([session.parent], settings, False, None)
    assert (session / ('late' if change == 'late' else 'audio')).read_bytes() == b'new'
    assert (settings.backup_root / 'audio/concert/session/audio').read_bytes() == b'old'


@pytest.mark.parametrize('copy', [True, False])
def test_import_rejects_directory_cycles(tmp_path: Path, copy: bool) -> None:
    session = tmp_path / 'input' / 'session'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text('{"type":"header"}\n')
    (session / 'loop').symlink_to(session)
    with pytest.raises(ValueError, match='unsupported session entry'):
        import_recs(
            [session.parent], Settings(backup_root=tmp_path / 'backup'), copy, 'concert'
        )


def test_unfinished_session_requires_copy(tmp_path: Path) -> None:
    session = tmp_path / 'input' / 'session'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text('{"type":"header"}\n')
    settings = Settings(backup_root=tmp_path / 'backup')
    assert import_recs([session.parent], settings, False, 'concert').failed == 1
    assert import_recs([session.parent], settings, True, 'concert').copied == 1
    assert session.exists()


@pytest.mark.parametrize('dry_run', [False, True])
@pytest.mark.parametrize('project', ['../escape', '/outside', '.', '..'])
def test_import_rejects_project_paths(
    tmp_path: Path, dry_run: bool, project: str
) -> None:
    settings = Settings(backup_root=tmp_path / 'backup')

    with pytest.raises(ValueError, match='single path component'):
        import_recs(
            [], settings, copy_directories=False, project=project, dry_run=dry_run
        )

    assert not settings.backup_root.exists()


def test_failed_import_does_not_publish_partial_session_or_remove_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = tmp_path / 'input' / 'session'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","project_name":"project",'
        '"started_at":"2026-09-29T12:00:00Z"}\n{"type":"footer"}\n'
    )
    (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings(backup_root=tmp_path / 'backup')

    def partial_copy(source: Path, destination: Path, **kwargs: object) -> None:
        destination.mkdir()
        (destination / 'audio.flac').write_bytes(b'partial')
        raise OSError('copy interrupted')

    monkeypatch.setattr('baccy.importer.shutil.copytree', partial_copy)

    with pytest.raises(OSError, match='copy interrupted'):
        import_recs([session], settings, copy_directories=False, project=None)

    assert (session / 'audio.flac').read_bytes() == b'audio'
    assert not (
        settings.backup_root / 'audio' / 'project' / '2026/09/29/session'
    ).exists()
    assert not list(settings.backup_root.rglob('.baccy-import-*'))


def test_import_rejects_incomplete_staged_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = tmp_path / 'input' / 'session'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","project_name":"project",'
        '"started_at":"2026-09-29T12:00:00Z"}\n{"type":"footer"}\n'
    )
    (session / 'audio.flac').write_bytes(b'audio')
    settings = Settings(backup_root=tmp_path / 'backup')

    def incomplete_copy(source: Path, destination: Path, **kwargs: object) -> None:
        destination.mkdir()
        (destination / 'audio.flac').write_bytes(b'aud')

    monkeypatch.setattr('baccy.importer.shutil.copytree', incomplete_copy)

    with pytest.raises(OSError, match='differs from source'):
        import_recs([session], settings, copy_directories=False, project=None)

    assert (session / 'audio.flac').read_bytes() == b'audio'
    assert not (
        settings.backup_root / 'audio' / 'project' / '2026/09/29/session'
    ).exists()
