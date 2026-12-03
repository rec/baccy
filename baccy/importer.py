import json
import shutil
import stat
import tempfile
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from .backup import BackupLock
from .catalog import Catalog
from .copy import ensure_destination_parent, sha256
from .models import BackupSummary, FileResult, Settings

_RECOVERY_REPORT = 'recs-recovery-report.toml'
_PROGRESS_INTERVAL_SECONDS = 2


def import_recs(
    directories: list[Path],
    settings: Settings,
    copy_directories: bool,
    project: str | None,
    dry_run: bool = False,
    *,
    on_progress: Callable[[str], None] | None = None,
) -> BackupSummary:
    if project is not None and (
        not project or Path(project).parts != (project,) or project in {'.', '..'}
    ):
        raise ValueError('project must be a single path component')
    if dry_run:
        return _import_sessions(
            directories,
            settings.backup_root,
            copy_directories,
            project,
            None,
            on_progress,
        )
    if on_progress is not None:
        on_progress(f'waiting for archive lock at {settings.backup_root}')
    root = settings.backup_root.resolve()
    moves_archive_files = not copy_directories and any(
        directory.is_relative_to(root) or root.is_relative_to(directory)
        for directory in (p.resolve() for p in directories)
    )
    with (
        BackupLock(settings.backup_root, wait=True, publication=True)
        if moves_archive_files
        else nullcontext(),
        BackupLock(settings.backup_root, wait=True) as lock,
    ):
        if (settings.backup_root / 'rename-progress.json').exists():
            raise ValueError('a rename is pending; rerun the original rename command')
        catalog = Catalog(settings.backup_root, lock.staging)
        catalog.compact_if_needed()
        return _import_sessions(
            directories,
            settings.backup_root,
            copy_directories,
            project,
            catalog,
            on_progress,
        )


def _import_sessions(
    directories: list[Path],
    backup_root: Path,
    copy_directories: bool,
    project: str | None,
    catalog: Catalog | None,
    on_progress: Callable[[str], None] | None,
) -> BackupSummary:
    results: list[FileResult] = []
    previewed: dict[Path, Path] = {}
    for directory in directories:
        if on_progress is not None:
            on_progress(f'scanning {directory} for sessions')
        with catalog.staging() if catalog is not None else nullcontext():
            sessions = _sessions(directory)
        for index, session in enumerate(sessions, 1):
            project_name = (
                project
                or _project_name(session)
                or _directory_project(directory, session)
            )
            if project_name is None:
                raise ValueError(
                    f'cannot determine the project for session: {session}; '
                    'use --project'
                )
            relative = (
                Path('audio')
                / project_name
                / _session_relative(directory, session, project_name)
            )
            destination = backup_root / relative
            existing = previewed.get(destination, destination)
            report = _session_progress(
                on_progress, session, relative, index, len(sessions)
            )
            detail = None
            if existing.is_symlink() or existing.exists():
                status, detail = _compare_session(
                    session, existing, report, archived=existing == destination
                )
            elif catalog is None:
                report('checking', None)
                status = 'would_copy'
                previewed[destination] = session
            else:
                status, detail = _stage_session(
                    session, destination, backup_root, catalog, copy_directories, report
                )
            results.append(
                FileResult(
                    source=project_name,
                    relative_path=relative,
                    status=status,
                    detail=detail,
                )
            )
    return BackupSummary.from_results(results)


def _session_progress(
    on_progress: Callable[[str], None] | None,
    session: Path,
    relative: Path,
    index: int,
    total: int,
) -> Callable[[str, Path | None], None]:
    last_report = time.monotonic()

    def report(action: str, path: Path | None) -> None:
        nonlocal last_report
        if on_progress is None:
            return
        now = time.monotonic()
        if path is not None and now - last_report < _PROGRESS_INTERVAL_SECONDS:
            return
        detail = f' ({path.relative_to(session)})' if path is not None else ''
        on_progress(f'[{index}/{total}] {action} {relative}{detail}')
        last_report = now

    return report


def _stage_session(
    session: Path,
    destination: Path,
    backup_root: Path,
    catalog: Catalog,
    copy_directories: bool,
    report: Callable[[str, Path | None], None],
) -> tuple[str, str | None]:
    def copy_file(source: str, destination: str) -> str:
        report('copying', Path(source))
        return shutil.copy2(source, destination)

    report('copying', None)
    ensure_destination_parent(backup_root, backup_root)
    with tempfile.TemporaryDirectory(
        prefix='.baccy-import-', dir=backup_root
    ) as temporary_directory:
        staged = Path(temporary_directory) / session.name
        with catalog.staging():
            shutil.copytree(
                session, staged, symlinks=not copy_directories, copy_function=copy_file
            )
            _verify_session(session, staged)
        if destination.is_symlink() or destination.exists():
            return _compare_session(session, destination, report, archived=True)
        ensure_destination_parent(backup_root, destination.parent)
        staged.replace(destination)
    catalog.append(
        {
            'operation': 'import',
            'source': str(session),
            'relative_path': destination.relative_to(backup_root).as_posix(),
            'result': 'copied',
        }
    )
    if not copy_directories:
        shutil.rmtree(session)
    return 'copied', None


def _compare_session(
    source: Path,
    destination: Path,
    report: Callable[[str, Path | None], None],
    *,
    archived: bool,
) -> tuple[str, str | None]:
    report('comparing', None)
    try:
        identical = _same_session(source, destination, report, archived=archived)
    except OSError as error:
        return 'failed', f'could not compare existing session: {error}'
    if identical:
        return 'unchanged', None
    return 'failed', f'import conflict: session differs from {source}'


def _same_session(
    source: Path,
    destination: Path,
    report: Callable[[str, Path | None], None],
    *,
    archived: bool = False,
) -> bool:
    if destination.is_symlink() or not destination.is_dir():
        return False
    sources = {p.name: p for p in source.iterdir() if p.name != '.DS_Store'}
    destinations = {p.name: p for p in destination.iterdir() if p.name != '.DS_Store'}
    if (
        archived
        and _RECOVERY_REPORT not in sources
        and (recovery_report := destinations.get(_RECOVERY_REPORT)) is not None
        and stat.S_ISREG(recovery_report.lstat().st_mode)
    ):
        del destinations[_RECOVERY_REPORT]
    if sources.keys() != destinations.keys():
        return False
    for name, path in sources.items():
        other = destinations[name]
        first = path.lstat()
        second = other.lstat()
        kind = stat.S_IFMT(first.st_mode)
        if kind != stat.S_IFMT(second.st_mode):
            return False
        if kind == stat.S_IFLNK:
            if path.readlink() != other.readlink():
                return False
        elif kind == stat.S_IFREG:
            report('comparing', path)
            if first.st_size != second.st_size or sha256(path) != sha256(other):
                return False
        elif kind != stat.S_IFDIR or not _same_session(path, other, report):
            return False
    return True


def _sessions(directory: Path) -> list[Path]:
    if not directory.is_dir():
        raise ValueError(f'import path is not a directory: {directory}')
    sessions: list[Path] = []
    pending = [directory]
    while pending:
        current = pending.pop()
        journal = current / 'session-record.jsonl'
        if journal.is_file():
            _project_name(current)
            sessions.append(current)
            continue
        pending.extend(
            path
            for path in current.iterdir()
            if path.is_dir() and not path.is_symlink()
        )
    if not sessions:
        raise ValueError(f'import path contains no recs sessions: {directory}')
    return sorted(sessions)


def _verify_session(source: Path, staged: Path) -> None:
    for path in source.rglob('*'):
        copied = staged / path.relative_to(source)
        if path.is_file() and (
            not copied.is_file() or copied.stat().st_size != path.stat().st_size
        ):
            raise OSError(f'import copy differs from source: {path}')
        if path.is_dir() and not copied.is_dir():
            raise OSError(f'import copy is missing a directory: {path}')


def _project_name(session: Path) -> str | None:
    journal = session / 'session-record.jsonl'
    try:
        with journal.open() as file:
            header = json.loads(file.readline())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f'invalid recs session journal: {journal}') from error
    if not isinstance(header, dict) or header.get('type') != 'header':
        raise ValueError(f'invalid recs session header: {journal}')
    project = header.get('project_name')
    if project is None:
        return None
    if (
        not isinstance(project, str)
        or not project
        or '/' in project
        or project in {'.', '..'}
    ):
        raise ValueError(f'invalid recs project name in {journal}')
    return project


def _directory_project(directory: Path, session: Path) -> str | None:
    if session == directory:
        return None
    relative = session.relative_to(directory)
    name = relative.parts[0] if not relative.parts[0].isdecimal() else directory.name
    if not name or '/' in name or name in {'.', '..'}:
        return None
    return name


def _session_relative(directory: Path, session: Path, project: str) -> Path:
    if session != directory:
        relative = session.relative_to(directory)
        if relative.parts[0] == project:
            return Path(*relative.parts[1:])
        return relative
    try:
        with (session / 'session-record.jsonl').open() as file:
            header = json.loads(file.readline())
        started_at = header['started_at']
        timestamp = datetime.fromisoformat(started_at.replace('Z', '+00:00'))
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError(
            f'cannot determine the date path for session: {session}'
        ) from error
    return (
        Path(f'{timestamp:%Y}') / f'{timestamp:%m}' / f'{timestamp:%d}' / session.name
    )
