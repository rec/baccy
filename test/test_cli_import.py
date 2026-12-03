from pathlib import Path
from shutil import copy2

import pytest
from pytest import CaptureFixture, MonkeyPatch

from baccy.cli import main


def test_import_command_moves_project_sessions_from_their_header(
    tmp_path: Path, capsys: CaptureFixture[str], monkeypatch: MonkeyPatch
) -> None:
    source = tmp_path / 'incoming-project'
    session = source / '2026' / '09' / '24' / '20-00-00'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","project_name":"concert"}\n'
    )
    backup = tmp_path / 'backup'
    config = tmp_path / 'baccy.toml'
    config.write_text(f'backup_root = "{backup}"\n')
    relative = 'audio/concert/2026/09/24/20-00-00'

    def copy_file(source_path: str, destination_path: str) -> str:
        progress = capsys.readouterr()
        assert progress.out == ''
        assert progress.err.splitlines() == [
            f'import waiting for archive lock at {backup}',
            f'import scanning {source} for sessions',
            f'import [1/1] copying {relative}',
            f'import [1/1] copying {relative} (session-record.jsonl)',
        ]
        return copy2(source_path, destination_path)

    monkeypatch.setattr('shutil.copy2', copy_file)
    monkeypatch.setattr('baccy.importer._PROGRESS_INTERVAL_SECONDS', 0)
    assert main(['--config', str(config), 'import', str(source)]) == 0

    destination = backup / relative
    assert capsys.readouterr().out == f'copied: {relative}\n'
    assert (destination / 'session-record.jsonl').exists()
    assert not session.exists()


def test_import_command_does_not_publish_sessions(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    source = tmp_path / 'incoming-project'
    session = source / '2026' / '09' / '24' / '20-00-00'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","project_name":"concert"}\n'
    )
    config = tmp_path / 'baccy.toml'
    config.write_text(
        f'backup_root = "{tmp_path / "backup"}"\n'
        '[[uploads]]\n'
        'name = "archive"\n'
        'match = "True"\n'
        'encoding = { format = "flac" }\n'
        'destination = "s3:archive"\n'
    )

    def publish_sessions(*args: object, **kwargs: object) -> None:
        raise AssertionError('import must not publish')

    monkeypatch.setattr(
        'baccy.importer.publish_sessions', publish_sessions, raising=False
    )

    assert main(['--config', str(config), 'import', str(source)]) == 0


def test_import_command_copies_direct_session_with_project_override(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    session = tmp_path / '20-00-00'
    session.mkdir()
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","started_at":"2026-09-24T20:00:00Z"}\n'
    )
    backup = tmp_path / 'backup'
    config = tmp_path / 'baccy.toml'
    config.write_text(f'backup_root = "{backup}"\n')

    assert (
        main(
            [
                '--config',
                str(config),
                'import',
                str(session),
                '--copy',
                '--project',
                'concert',
            ]
        )
        == 0
    )

    assert session.exists()
    assert (
        backup
        / 'audio'
        / 'concert'
        / '2026'
        / '09'
        / '24'
        / '20-00-00'
        / 'session-record.jsonl'
    ).exists()


def test_global_dry_run_previews_import_without_writing(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    source = tmp_path / 'incoming-project'
    session = source / '2026' / '09' / '24' / '20-00-00'
    session.mkdir(parents=True)
    (session / 'session-record.jsonl').write_text(
        '{"type":"header","project_name":"concert"}\n'
    )
    backup = tmp_path / 'backup'
    config = tmp_path / 'baccy.toml'
    config.write_text(f'backup_root = "{backup}"\n')

    assert main(['--dry-run', '--config', str(config), 'import', str(source)]) == 0

    assert capsys.readouterr().out == 'would_copy: audio/concert/2026/09/24/20-00-00\n'
    assert session.exists()
    assert not backup.exists()


@pytest.mark.parametrize('dry_run', [False, True])
@pytest.mark.parametrize('metadata', ['.DS_Store', 'recs-recovery-report.toml'])
def test_import_reports_existing_sessions_and_continues(
    tmp_path: Path, capsys: CaptureFixture[str], dry_run: bool, metadata: str
) -> None:
    source = tmp_path / 'pi-recordings'
    backup = tmp_path / 'backup'
    config = tmp_path / 'baccy.toml'
    config.write_text(f'backup_root = "{backup}"\nverbose = false\n')
    project = Path('-default-/2026/11/28')
    identical, conflicting, missing = (
        project / name for name in ('10-00-00', '11-00-00', '12-00-00')
    )
    for relative in (identical, conflicting, missing):
        session = source / relative
        session.mkdir(parents=True)
        (session / 'session-record.jsonl').write_text('{"type":"header"}\n')
        (session / '.note').write_text('original')
    for relative, content in ((identical, 'original'), (conflicting, 'modified')):
        session = backup / 'audio' / relative
        session.mkdir(parents=True)
        (session / 'session-record.jsonl').write_text('{"type":"header"}\n')
        (session / '.note').write_text(content)
    for relative in (identical, conflicting):
        (backup / 'audio' / relative / metadata).write_bytes(b'archive metadata')

    flags = ['--dry-run'] if dry_run else []
    assert main([*flags, '--config', str(config), 'import', str(source)]) == 1

    status = 'would_copy' if dry_run else 'copied'
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        f'unchanged: audio/{identical}',
        f'failed: audio/{conflicting} '
        f'(import conflict: session differs from {source / conflicting})',
        f'{status}: audio/{missing}',
    ]
    for line in [
        f'import [1/3] comparing audio/{identical}',
        f'import [2/3] comparing audio/{conflicting}',
        f'import [3/3] {"checking" if dry_run else "copying"} audio/{missing}',
    ]:
        assert line in captured.err.splitlines()
    assert (source / identical / '.note').read_text() == 'original'
    assert (backup / 'audio' / identical / metadata).read_bytes() == b'archive metadata'
    assert (source / conflicting / '.note').read_text() == 'original'
    assert (backup / 'audio' / conflicting / '.note').read_text() == 'modified'
    assert (source / missing).exists() is dry_run
    assert (backup / 'audio' / missing).exists() is not dry_run
