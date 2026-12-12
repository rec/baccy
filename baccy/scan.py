import json
from collections.abc import Collection, Iterable
from pathlib import Path, PurePosixPath

from .models import Candidate, ResolvedSource
from .recs import files_being_written


def scan(source: ResolvedSource, errors: list[str] | None = None) -> list[Candidate]:
    candidates: dict[Path, Candidate] = {}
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
            candidates[relative_path] = Candidate(
                source=source,
                path=path,
                relative_path=relative_path,
                priority=_priority(path),
            )
    active = _active_recs_audio(sessions, candidates.values())
    return sorted(
        [
            c.model_copy(
                update={
                    'active': c.path.resolve() in active,
                    'session': next(
                        (
                            p.relative_to(source.root)
                            for p in c.path.parents
                            if p in sessions and p != source.root
                        ),
                        None,
                    ),
                }
            )
            for c in candidates.values()
        ],
        key=lambda c: (c.priority, c.relative_path.as_posix()),
    )


def _files(directory: Path, errors: list[str] | None) -> Iterable[Path]:
    try:
        children = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError as error:
        if errors is None:
            raise
        errors.append(f'{directory}: {error}')
        return
    for path in children:
        if path.is_symlink():
            continue
        if path.is_dir():
            yield from _files(path, errors)
        elif path.is_file():
            yield path


def _selected(relative_path: Path, source: ResolvedSource) -> bool:
    value = PurePosixPath(relative_path)
    includes = source.source.include
    excludes = source.source.exclude
    included = any(value.match(p) for p in includes)
    excluded = any(value.match(p) for p in excludes)
    return included and not excluded


def _priority(path: Path) -> int:
    if path.suffix == '.toml':
        return 0
    if path.suffix == '.jsonl':
        return 1
    return 2


def _active_recs_audio(
    sessions: set[Path], candidates: Collection[Candidate]
) -> set[Path]:
    values = candidates
    active: set[Path] = set()
    for session in sessions:
        try:
            active.update(files_being_written(session))
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            active.update(
                value.path.resolve()
                for value in values
                if value.path.is_relative_to(session)
                and value.path.suffix.casefold() in {'.wav', '.flac'}
            )
    return {path for path in active if path.suffix.casefold() in {'.wav', '.flac'}}
