import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, Field
from reccy.paths import legal_url_path

from .backup import BackupLock
from .catalog import append_event
from .models import S3Destination, Settings
from .s3 import (
    head_object,
    object_hash,
    object_key,
    s3_client,
    s3_endpoint_url,
    s3_transfer_config,
)
from .upload_plan import planned_source_uploads


class RemoteRename(BaseModel, frozen=True):
    destination: S3Destination
    source_key: str
    replacement_key: str


class RenameFile(BaseModel, frozen=True):
    session: Path
    source: Path
    replacement: Path
    targets: list[RemoteRename]


class ObjectRevision(BaseModel, frozen=True):
    etag: str
    version: str | None


class RenameProgress(BaseModel, frozen=True):
    pattern: str
    replacement: str
    regular_expression: bool
    files: list[RenameFile]
    originals: list[ObjectRevision]
    copied: dict[int, ObjectRevision] = Field(default_factory=dict)
    renamed: list[str] = Field(default_factory=list)
    journals: list[str] = Field(default_factory=list)
    deleted: list[int] = Field(default_factory=list)


def renamed_files(
    settings: Settings, pattern: str, replacement: str, regular_expression: bool
) -> list[RenameFile]:
    if (pending := _read_progress(settings.backup_root)) is not None:
        if (pending.pattern, pending.replacement, pending.regular_expression) != (
            pattern,
            replacement,
            regular_expression,
        ):
            raise ValueError('finish the pending rename with its original arguments')
        return pending.files
    expression = re.compile(pattern) if regular_expression else None
    values: dict[Path, RenameFile] = {}
    for plan in planned_source_uploads(settings):
        if not isinstance(plan.destination, S3Destination):
            continue
        name = (
            expression.sub(replacement, plan.segment.path.name)
            if expression is not None
            else plan.segment.path.name.replace(pattern, replacement)
        )
        if name == plan.segment.path.name:
            continue
        source = plan.session / plan.segment.path
        new_path = source.with_name(name)
        destination = plan.destination.model_copy(
            update={'endpoint_url': s3_endpoint_url(plan.destination)}
        )
        target = RemoteRename(
            destination=destination,
            source_key=object_key(plan.destination, plan.target),
            replacement_key=object_key(plan.destination, legal_url_path(new_path)),
        )
        value = values.get(source)
        if value is None:
            values[source] = RenameFile(
                session=plan.session,
                source=source,
                replacement=new_path,
                targets=[target],
            )
        elif target not in value.targets:
            values[source] = value.model_copy(
                update={'targets': [*value.targets, target]}
            )
    return sorted(values.values(), key=lambda value: value.source)


def rename_files(
    settings: Settings,
    files: list[RenameFile],
    pattern: str,
    replacement: str,
    regular_expression: bool = False,
) -> bool:
    root = settings.backup_root / 'audio'
    with (
        BackupLock(settings.backup_root, publication=True),
        BackupLock(settings.backup_root, wait=True),
    ):
        progress = _read_progress(settings.backup_root)
        if progress is None:
            _validate_files(root, files)
            try:
                originals = _validate_remote_targets(root, files)
            except (BotoCoreError, ClientError, ValueError) as error:
                _log(settings.backup_root, {'error': str(error)})
                return False
            progress = RenameProgress(
                pattern=pattern,
                replacement=replacement,
                regular_expression=regular_expression,
                files=files,
                originals=originals,
            )
            _write_progress(settings.backup_root, progress)
            _log(settings.backup_root, {'pattern': pattern, 'replacement': replacement})
        elif (progress.pattern, progress.replacement, progress.regular_expression) != (
            pattern,
            replacement,
            regular_expression,
        ) or progress.files != files:
            raise ValueError('finish the pending rename with its original arguments')
        try:
            _finish_rename(settings.backup_root, progress)
        except (BotoCoreError, ClientError, OSError, ValueError) as error:
            _log(settings.backup_root, {'error': str(error)})
            return False
        _progress_path(settings.backup_root).unlink()
    return True


def _finish_rename(backup_root: Path, progress: RenameProgress) -> None:
    root = backup_root / 'audio'
    targets = [target for value in progress.files for target in value.targets]
    for index, target in enumerate(targets):
        if index in progress.copied:
            continue
        _log(backup_root, {'s3': f's3:{target.destination.bucket}/{target.source_key}'})
        client = s3_client(target.destination)
        old = head_object(client, target.destination.bucket, target.source_key)
        new = head_object(client, target.destination.bucket, target.replacement_key)
        if old is None:
            raise ValueError(f'S3 source is missing: {target.source_key}')
        original = progress.originals[index]
        if _revision(old) != original:
            raise ValueError(f'S3 source changed: {target.source_key}')
        if new is None:
            client.copy(
                ExtraArgs={'CopySourceIfMatch': original.etag},
                Bucket=target.destination.bucket,
                Key=target.replacement_key,
                CopySource={
                    'Bucket': target.destination.bucket,
                    'Key': target.source_key,
                },
                Config=s3_transfer_config(target.destination),
            )
            new = head_object(client, target.destination.bucket, target.replacement_key)
        if new is None or old.get('ContentLength') != new.get('ContentLength'):
            raise ValueError(f'S3 copy could not be verified: {target.replacement_key}')
        revision = _revision(new)
        if original.etag != revision.etag and (
            (digest := object_hash(client, target.destination, target.source_key))
            is None
            or digest != object_hash(client, target.destination, target.replacement_key)
        ):
            raise ValueError(f'S3 copy could not be verified: {target.replacement_key}')
        progress = progress.model_copy(
            update={'copied': progress.copied | {index: revision}}
        )
        _write_progress(backup_root, progress)
        _log(backup_root, {'ok': True})
    for value in progress.files:
        key = value.source.as_posix()
        if key in progress.renamed:
            continue
        old = root / value.source
        new = root / value.replacement
        if old.exists() and not new.exists():
            old.rename(new)
        elif old.exists() or not new.is_file():
            raise ValueError(f'local rename state is ambiguous: {value.source}')
        progress = progress.model_copy(update={'renamed': [*progress.renamed, key]})
        _write_progress(backup_root, progress)
    sessions: dict[Path, list[RenameFile]] = {}
    for value in progress.files:
        sessions.setdefault(value.session, []).append(value)
    for session, values in sessions.items():
        key = session.as_posix()
        if key in progress.journals:
            continue
        if _rewrite_session(root / session / 'session-record.jsonl', values):
            _log(backup_root, {'message': f'Session {session} rename complete'})
        progress = progress.model_copy(update={'journals': [*progress.journals, key]})
        _write_progress(backup_root, progress)
    for index, target in enumerate(targets):
        if index in progress.deleted:
            continue
        client = s3_client(target.destination)
        new = head_object(client, target.destination.bucket, target.replacement_key)
        if new is None or _revision(new) != progress.copied[index]:
            raise ValueError(f'S3 replacement changed: {target.replacement_key}')
        old = head_object(client, target.destination.bucket, target.source_key)
        if old is not None:
            original = progress.originals[index]
            if _revision(old) != original:
                raise ValueError(f'S3 source changed: {target.source_key}')
            client.delete_object(
                Bucket=target.destination.bucket,
                Key=target.source_key,
                IfMatch=original.etag,
            )
        progress = progress.model_copy(update={'deleted': [*progress.deleted, index]})
        _write_progress(backup_root, progress)


def _validate_files(root: Path, files: list[RenameFile]) -> None:
    sources = {value.source for value in files}
    replacements = {value.replacement for value in files}
    if len(replacements) != len(files):
        raise ValueError('rename replacements are not unique')
    for value in files:
        if any(
            p.is_absolute() or '..' in p.parts
            for p in (value.source, value.replacement)
        ):
            raise ValueError('rename paths must stay within the backup audio directory')
        if (root / value.source).is_symlink() or not (root / value.source).is_file():
            raise ValueError(f'backup audio file does not exist: {value.source}')
        if value.replacement in sources or (root / value.replacement).exists():
            raise ValueError(f'rename target already exists: {value.replacement}')
        journal = root / value.session / 'session-record.jsonl'
        if journal.is_symlink():
            raise ValueError(f'session journal is a symlink: {journal}')
        old = value.source.relative_to(value.session).as_posix()
        if not any(
            isinstance(record := json.loads(line), dict) and record.get('path') == old
            for line in journal.read_text().splitlines()
        ):
            raise ValueError(f'session does not name the file: {value.source}')


def _validate_remote_targets(
    root: Path, files: list[RenameFile]
) -> list[ObjectRevision]:
    revisions: list[ObjectRevision] = []
    targets = [
        (target.destination.bucket, target.replacement_key)
        for value in files
        for target in value.targets
    ]
    if len(set(targets)) != len(targets):
        raise ValueError('S3 rename targets are not unique')
    for value in files:
        local_size = (root / value.source).stat().st_size
        for target in value.targets:
            client = s3_client(target.destination)
            source = head_object(client, target.destination.bucket, target.source_key)
            if source is None:
                raise ValueError(f'S3 source is missing: {target.source_key}')
            revisions.append(_revision(source))
            if source.get('ContentLength') != local_size:
                raise ValueError(
                    f'S3 source size differs from local file: {target.source_key}'
                )
            if (
                head_object(client, target.destination.bucket, target.replacement_key)
                is not None
            ):
                raise ValueError(
                    f'S3 replacement already exists: {target.replacement_key}'
                )
    return revisions


def _revision(metadata: dict[str, object]) -> ObjectRevision:
    etag = metadata.get('ETag')
    if not isinstance(etag, str) or not etag:
        raise ValueError('S3 object has no ETag')
    version = metadata.get('VersionId')
    return ObjectRevision(
        etag=etag, version=version if isinstance(version, str) else None
    )


def _rewrite_session(path: Path, files: list[RenameFile]) -> bool:
    replacements = {
        value.source.relative_to(value.session).as_posix(): (
            value.replacement.relative_to(value.session).as_posix()
        )
        for value in files
    }
    values: list[str] = []
    present: set[str] = set()
    changed = False
    for line in path.read_text().splitlines():
        value = json.loads(line)
        if isinstance(value, dict) and isinstance(name := value.get('path'), str):
            if name in replacements:
                value['path'] = replacements[name]
                changed = True
                present.add(replacements[name])
            else:
                present.add(name)
        values.append(json.dumps(value, separators=(',', ':')))
    if not set(replacements.values()).issubset(present):
        raise ValueError(f'session no longer names every replacement: {path}')
    if changed:
        _atomic_write(path, '\n'.join(values) + '\n')
    return changed


def _progress_path(backup_root: Path) -> Path:
    return backup_root / 'rename-progress.json'


def _read_progress(backup_root: Path) -> RenameProgress | None:
    path = _progress_path(backup_root)
    if not path.exists():
        return None
    return RenameProgress.model_validate_json(path.read_text())


def _write_progress(backup_root: Path, progress: RenameProgress) -> None:
    _atomic_write(_progress_path(backup_root), progress.model_dump_json())


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'w') as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _log(backup_root: Path, value: dict[str, object]) -> None:
    timestamp = datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')
    append_event(backup_root, {'timestamp': timestamp} | value)
