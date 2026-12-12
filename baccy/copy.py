import hashlib
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

from .catalog import Catalog
from .models import Candidate, FileResult, NetworkSource, VolumeSource
from .recs import open_session_file

_CHUNK_SIZE = 1024 * 1024


def copy_candidate(
    candidate: Candidate,
    backup_root: Path,
    catalog: Catalog,
    stability_seconds: float,
    now_ns: int | None = None,
) -> FileResult:
    return _process_candidate(
        candidate, backup_root, catalog, stability_seconds, now_ns, False
    )


def preview_candidate(
    candidate: Candidate,
    backup_root: Path,
    catalog: Catalog,
    stability_seconds: float,
    now_ns: int | None = None,
) -> FileResult:
    return _process_candidate(
        candidate, backup_root, catalog, stability_seconds, now_ns, True
    )


def _process_candidate(
    candidate: Candidate,
    backup_root: Path,
    catalog: Catalog,
    stability_seconds: float,
    now_ns: int | None,
    preview: bool,
) -> FileResult:
    now = time.time_ns() if now_ns is None else now_ns
    source = candidate.path
    before = source.stat(follow_symlinks=False)
    if not _is_regular_file(before):
        return _result(candidate, 'deferred', 'source is no longer a regular file')
    if candidate.active:
        return _result(candidate, 'deferred', 'recs audio file is still being written')
    if _matches_catalog(candidate, before, backup_root, catalog):
        return _result(candidate, 'unchanged')
    if (
        source.suffix != '.jsonl'
        and now - before.st_mtime_ns < stability_seconds * 1_000_000_000
    ):
        return _result(
            candidate, 'deferred', 'source is still within the stability interval'
        )
    if source.suffix == '.jsonl' and not _has_complete_final_line(
        source, before.st_size
    ):
        return _result(candidate, 'deferred', 'JSONL source has a partial final line')
    if preview:
        return _result(candidate, 'would_copy')
    return _copy_snapshot(candidate, before, backup_root, catalog)


def _copy_snapshot(
    candidate: Candidate,
    before: os.stat_result,
    backup_root: Path,
    catalog: Catalog,
) -> FileResult:
    destination = _destination(candidate, backup_root)
    previous = destination_state(destination)
    ensure_destination_parent(backup_root, backup_root)
    temporary = None
    try:
        with catalog.without_archive_lock():
            temporary, digest = _snapshot(candidate.path, before, backup_root)
        if temporary is None:
            return _result(candidate, 'deferred', digest)
        return commit_snapshot(
            candidate,
            before,
            temporary,
            digest,
            destination,
            previous,
            backup_root,
            catalog,
        )
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _snapshot(
    source: Path, before: os.stat_result, directory: Path
) -> tuple[Path | None, str]:
    # Own the output before opening removable media, which may have disappeared.
    descriptor, name = tempfile.mkstemp(dir=directory, prefix='.baccy-', suffix='.tmp')
    temporary = Path(name)
    keep = False
    try:
        with os.fdopen(descriptor, 'wb') as output:
            with os.fdopen(_open_source(source), 'rb') as input_file:
                if not _same_file(before, os.fstat(input_file.fileno())):
                    return None, 'source changed before copying'
                digest, last = _write_stream(input_file, output, before.st_size)
                output.flush()
                os.fsync(output.fileno())
        after = source.stat(follow_symlinks=False)
        if source.suffix == '.jsonl':
            if not _same_identity(before, after) or after.st_size < before.st_size:
                return None, 'JSONL source was replaced or truncated while copying'
            if before.st_size and last != b'\n':
                return None, 'JSONL source has a partial final line'
            if _sha256_prefix(source, before.st_size) != digest:
                return None, 'JSONL source changed while copying'
        elif not _same_file(before, after):
            return None, 'source changed while copying'
        os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
        keep = True
        return temporary, digest
    finally:
        if not keep:
            temporary.unlink(missing_ok=True)


def _open_source(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW)


def _has_complete_final_line(path: Path, size: int) -> bool:
    if not size:
        return True
    descriptor = _open_source(path)
    try:
        with os.fdopen(descriptor, 'rb', closefd=False) as file:
            file.seek(-1, os.SEEK_END)
            return file.read(1) == b'\n'
    finally:
        os.close(descriptor)


def _write_stream(
    input_file: BinaryIO,
    output_file: BinaryIO,
    size: int,
) -> tuple[str, bytes]:
    digest = hashlib.sha256()
    remaining = size
    last = b''
    while remaining:
        chunk = input_file.read(min(_CHUNK_SIZE, remaining))
        if not chunk:
            raise OSError('source ended while copying')
        output_file.write(chunk)
        digest.update(chunk)
        last = chunk[-1:]
        remaining -= len(chunk)
    return digest.hexdigest(), last


def commit_snapshot(
    candidate: Candidate,
    before: os.stat_result,
    temporary: Path,
    digest: str,
    destination: Path,
    previous: tuple[int, int, int, int] | None,
    backup_root: Path,
    catalog: Catalog,
) -> FileResult:
    status = 'copied'
    current = destination_state(destination)
    if current != previous:
        return _result(candidate, 'deferred', 'destination changed while copying')
    ensure_destination_parent(backup_root, destination.parent)
    if current is not None:
        if destination.is_symlink() or not destination.is_file():
            raise OSError(f'destination is not a regular file: {destination}')
        if current[2] == before.st_size:
            with catalog.without_archive_lock():
                identical = sha256(destination) == digest
            if destination_state(destination) != current:
                return _result(
                    candidate, 'deferred', 'destination changed while copying'
                )
            if identical:
                status = 'unchanged'
    relative = destination.relative_to(backup_root)
    source = candidate.source.source
    owner = source_owner(candidate)
    session = (
        Path('audio') / candidate.session if candidate.session is not None else None
    )
    if relative.parts[0] == 'audio':
        existing = catalog.audio_owner(relative)
        if existing not in {f'legacy:{source.name}', owner} and (
            existing is not None or current is not None
        ):
            if status == 'unchanged':
                return _result(candidate, status)
            return _result(
                candidate,
                'failed',
                'archive conflict: different or unknown recording source',
            )
    if status == 'copied':
        os.replace(temporary, destination)
    catalog.append(
        {
            'source': source.name,
            'owner': owner,
            'session': session.as_posix() if session is not None else None,
            'relative_path': candidate.relative_path.as_posix(),
            'size': before.st_size,
            'mtime_ns': before.st_mtime_ns,
            'sha256': digest,
            'destination': destination.relative_to(backup_root).as_posix(),
            'destination_revision': list(destination_state(destination) or ()),
            'copied_at_ns': time.time_ns(),
            'result': status,
        }
    )
    return _result(candidate, status)


def source_owner(candidate: Candidate) -> str:
    source = candidate.source.source
    if isinstance(source, NetworkSource):
        return f'network:{source.mac}:{candidate.source.root}'
    if isinstance(source, VolumeSource):
        return f'volume:{source.uuid.casefold()}'
    return f'path:{source.name}:{candidate.source.root.resolve()}'


def destination_state(path: Path) -> tuple[int, int, int, int] | None:
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    return value.st_dev, value.st_ino, value.st_size, value.st_ctime_ns


def _matches_catalog(
    candidate: Candidate, source: os.stat_result, backup_root: Path, catalog: Catalog
) -> bool:
    record = catalog.latest(candidate.source.source.name, candidate.relative_path)
    if record is None or record.get('owner') != source_owner(candidate):
        return False
    if (
        record.get('size') != source.st_size
        or record.get('mtime_ns') != source.st_mtime_ns
    ):
        return False
    destination = _destination(candidate, backup_root)
    return matches_destination(destination, record)


def matches_destination(destination: Path, record: dict[str, object]) -> bool:
    revision = destination_state(destination)
    return (
        revision is not None
        and not destination.is_symlink()
        and destination.is_file()
        and revision[2] == record.get('size')
        and list(revision) == record.get('destination_revision')
    )


def ensure_destination_parent(backup_root: Path, parent: Path) -> None:
    _ensure_directory(backup_root, parent)


def _destination(candidate: Candidate, backup_root: Path) -> Path:
    if candidate.session is not None or isinstance(
        candidate.source.source, NetworkSource
    ):
        return backup_root / 'audio' / candidate.relative_path
    return (
        backup_root / 'photo' / candidate.source.source.name / candidate.relative_path
    )


def _ensure_directory(backup_root: Path, directory: Path) -> None:
    backup_root.mkdir(parents=True, exist_ok=True)
    if backup_root.is_symlink() or not backup_root.is_dir():
        raise OSError(f'backup root is not a directory: {backup_root}')
    relative = directory.relative_to(backup_root)
    current = backup_root
    for part in relative.parts:
        current /= part
        if current.exists():
            if current.is_symlink() or not current.is_dir():
                raise OSError(f'destination parent is not a directory: {current}')
        else:
            current.mkdir()


def sha256(path: Path, root: Path | None = None) -> str:
    digest = hashlib.sha256()
    with open_session_file(root or path.parent, path) as file:
        for chunk in iter(lambda: file.read(_CHUNK_SIZE), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_prefix(path: Path, size: int) -> str:
    descriptor = _open_source(path)
    try:
        with os.fdopen(descriptor, 'rb', closefd=False) as file:
            digest = hashlib.sha256()
            remaining = size
            while remaining:
                chunk = file.read(min(_CHUNK_SIZE, remaining))
                if not chunk:
                    raise OSError('JSONL source ended while verifying')
                digest.update(chunk)
                remaining -= len(chunk)
            return digest.hexdigest()
    finally:
        os.close(descriptor)


def _same_file(first: os.stat_result, second: os.stat_result) -> bool:
    return _same_identity(first, second) and (
        first.st_size == second.st_size and first.st_mtime_ns == second.st_mtime_ns
    )


def _same_identity(first: os.stat_result, second: os.stat_result) -> bool:
    return first.st_dev == second.st_dev and first.st_ino == second.st_ino


def _is_regular_file(value: os.stat_result) -> bool:
    return stat.S_ISREG(value.st_mode)


def _result(candidate: Candidate, status: str, detail: str | None = None) -> FileResult:
    return FileResult(
        source=candidate.source.source.name,
        relative_path=candidate.relative_path,
        status=status,
        detail=detail,
    )
