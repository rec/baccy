from collections.abc import Collection, Iterable
from os import scandir
from pathlib import Path, PurePosixPath

from .models import Candidate, ResolvedSource
from .recs import files_being_written


def scan(source: ResolvedSource, errors: list[str] | None = None) -> list[Candidate]:
    paths: dict[Path, Path] = {}
    sessions: set[Path] = set()
    for selection in source.selections:
        for path in _files(source.root / selection.relative_root, errors):
            if path.name == 'session-record.jsonl':
                sessions.add(path.parent)
            relative_path = path.relative_to(source.root)
            if selection.extensions is not None and (
                path.suffix.casefold() not in selection.extensions
            ):
                continue
            if not _selected(relative_path, source):
                continue
            paths[relative_path] = path
    active = _active_recs_audio(sessions, paths.values())
    candidates: list[Candidate] = []
    session_by_parent: dict[Path, Path | None] = {}
    while paths:
        relative, path = paths.popitem()
        session = None
        if sessions:
            parent = path.parent
            if parent not in session_by_parent:
                session_by_parent[parent] = next(
                    (
                        p.relative_to(source.root)
                        for p in path.parents
                        if p in sessions and p != source.root
                    ),
                    None,
                )
            session = session_by_parent[parent]
        candidates.append(
            Candidate(
                source=source,
                path=path,
                relative_path=relative,
                priority=_priority(path),
                active=bool(active) and path.resolve() in active,
                session=session,
            )
        )
    candidates.sort(key=lambda c: (c.priority, c.relative_path.as_posix()))
    return candidates


def _files(directory: Path, errors: list[str] | None) -> Iterable[Path]:
    pending = [directory]
    while pending:
        current = pending.pop()
        try:
            with scandir(current) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(current / entry.name)
                    elif entry.is_file(follow_symlinks=False):
                        yield current / entry.name
        except OSError as error:
            if errors is None:
                raise
            errors.append(f'{current}: {error}')


def _selected(relative_path: Path, source: ResolvedSource) -> bool:
    includes = source.source.include
    excludes = source.source.exclude
    if includes == ['**'] and not excludes:
        return True
    value = PurePosixPath(relative_path)
    included = any(value.match(p) for p in includes)
    excluded = any(value.match(p) for p in excludes)
    return included and not excluded


def _priority(path: Path) -> int:
    if path.suffix == '.toml':
        return 0
    if path.suffix == '.jsonl':
        return 1
    return 2


def _active_recs_audio(sessions: set[Path], paths: Collection[Path]) -> set[Path]:
    active: set[Path] = set()
    for session in sessions:
        try:
            active.update(files_being_written(session))
        except (OSError, ValueError):
            active.update(
                p.resolve()
                for p in paths
                if p.is_relative_to(session)
                and p.suffix.casefold() in {'.wav', '.flac'}
            )
    return {path for path in active if path.suffix.casefold() in {'.wav', '.flac'}}
