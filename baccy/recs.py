import json
import os
import stat
from io import BufferedReader
from pathlib import Path


def open_session_file(root: Path, path: Path) -> BufferedReader:
    relative = path.relative_to(root)
    if not relative.parts or '..' in relative.parts:
        raise ValueError(f'invalid session path: {path}')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(
            relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    finally:
        os.close(directory)
    source = os.fdopen(descriptor, 'rb')
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        source.close()
        raise OSError(f'not a regular session file: {path}')
    return source


def files_being_written(directory: Path) -> list[Path]:
    root = directory.resolve()
    journal = root / 'session-record.jsonl'
    open_files: set[tuple[str, str]] = set()
    has_footer = False
    with open_session_file(root, journal) as source:
        for line in source:
            if not line.endswith(b'\n'):
                break
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f'invalid recs record in {journal}')
            record_type = record.get('type')
            if record_type == 'footer':
                has_footer = True
                continue
            if record_type not in {'file_started', 'file_finished', 'file_discarded'}:
                continue
            stream_id = record.get('stream_id')
            relative_path = record.get('path')
            if not isinstance(stream_id, str) or not isinstance(relative_path, str):
                raise ValueError(f'invalid file lifecycle record in {journal}')
            path = (root / relative_path).resolve()
            if not path.is_relative_to(root):
                raise ValueError(
                    f'file path escapes session directory: {relative_path}'
                )
            identity = stream_id, relative_path
            if record_type == 'file_started':
                open_files.add(identity)
            else:
                open_files.discard(identity)
    paths = {root / path for _, path in open_files}
    if not has_footer:
        paths.add(journal)
    return sorted(paths)
