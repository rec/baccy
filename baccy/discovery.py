import json
import plistlib
import subprocess
from collections.abc import Callable
from pathlib import Path

from . import models


def resolve_sources(
    sources: list[models.Source],
    volumes_root: Path = Path('/Volumes'),
    diskutil: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> tuple[list[models.ResolvedSource], list[models.Source]]:
    resolved: list[models.ResolvedSource] = []
    unavailable: list[models.Source] = []
    for source in sources:
        root = resolve_source(source, volumes_root, diskutil)
        if root is None:
            unavailable.append(source)
        else:
            resolved.append(models.ResolvedSource(source=source, root=root))
    return resolved, unavailable


def resolve_source(
    source: models.Source,
    volumes_root: Path,
    diskutil: Callable[..., subprocess.CompletedProcess[bytes]],
) -> Path | None:
    if isinstance(source, models.PathSource):
        return source.path if source.path.is_dir() else None
    if not isinstance(source, models.VolumeSource):
        return None
    return _resolve_volume(source, volumes_root, diskutil)


def discover_removable_sources(
    backup_root: Path,
    configured: list[models.ResolvedSource],
    volumes_root: Path = Path('/Volumes'),
    diskutil: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> list[models.ResolvedSource]:
    try:
        mounts = sorted(volumes_root.iterdir())
    except FileNotFoundError:
        return []
    excluded_roots = [backup_root.resolve(), *(s.root.resolve() for s in configured)]
    seen_uuids = {
        s.source.uuid.casefold()
        for s in configured
        if isinstance(s.source, models.VolumeSource)
    }
    sources: list[models.ResolvedSource] = []
    for mount in mounts:
        if not mount.is_dir() or mount.is_symlink():
            continue
        root = mount.resolve()
        if any(
            root.is_relative_to(excluded) or excluded.is_relative_to(root)
            for excluded in excluded_roots
        ):
            continue
        data = _disk_info(mount, diskutil)
        if data is None or not _is_removable(data):
            continue
        uuid = data.get('VolumeUUID')
        if not isinstance(uuid, str) or not uuid:
            continue
        normalized_uuid = uuid.casefold()
        if normalized_uuid in seen_uuids:
            continue
        errors: list[str] = []
        selections = _automatic_selections(mount, errors)
        if not selections and not errors:
            continue
        volume_name = data.get('VolumeName')
        source = models.VolumeSource(
            kind='volume',
            name=f'removable-{normalized_uuid}',
            uuid=uuid,
            expected_name=volume_name if isinstance(volume_name, str) else mount.name,
        )
        sources.append(
            models.ResolvedSource(
                source=source,
                root=mount,
                selections=selections,
                discovery_errors=errors,
            )
        )
        seen_uuids.add(normalized_uuid)
    return sources


def _resolve_volume(
    source: models.VolumeSource,
    volumes_root: Path,
    diskutil: Callable[..., subprocess.CompletedProcess[bytes]],
) -> Path | None:
    try:
        mounts = sorted(volumes_root.iterdir())
    except FileNotFoundError:
        return None
    for mount in mounts:
        if not mount.is_dir() or mount.is_symlink():
            continue
        if (data := _disk_info(mount, diskutil)) is None:
            continue
        if data.get('VolumeUUID') != source.uuid:
            continue
        root = mount / source.relative_path
        return (
            root
            if root.is_dir() and root.resolve().is_relative_to(mount.resolve())
            else None
        )
    return None


def _disk_info(
    mount: Path,
    diskutil: Callable[..., subprocess.CompletedProcess[bytes]],
) -> dict[str, object] | None:
    try:
        result = diskutil(
            ['diskutil', 'info', '-plist', str(mount)],
            capture_output=True,
            check=False,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    value = plistlib.loads(result.stdout)
    return value if isinstance(value, dict) else None


def _is_removable(data: dict[str, object]) -> bool:
    return data.get('Internal') is not True and (
        data.get('RemovableMedia') is True or data.get('Ejectable') is True
    )


def _automatic_selections(
    root: Path, errors: list[str]
) -> list[models.SourceSelection]:
    selections = [
        models.SourceSelection(
            relative_root=directory.relative_to(root),
            extensions=_PHOTO_EXTENSIONS,
        )
        for directory in _camera_directories(root)
    ]
    selections.extend(
        models.SourceSelection(relative_root=directory.relative_to(root))
        for directory in _recs_session_directories(root, errors)
    )
    return selections


def _camera_directories(root: Path) -> list[Path]:
    try:
        return [
            p
            for p in root.iterdir()
            if p.name.casefold() == 'dcim' and not p.is_symlink() and p.is_dir()
        ]
    except (FileNotFoundError, PermissionError):
        return []


def _recs_session_directories(root: Path, errors: list[str]) -> list[Path]:
    pending = [root]
    sessions: list[Path] = []
    while pending:
        directory = pending.pop()
        try:
            children = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError as error:
            errors.append(f'{directory}: {error}')
            continue
        if any(
            not path.is_symlink()
            and path.name == 'session-record.jsonl'
            and path.is_file()
            and _is_recs_marker(path, errors)
            for path in children
        ):
            sessions.append(directory)
            continue
        for path in children:
            if path.is_symlink():
                continue
            if path.is_dir():
                pending.append(path)
    return sessions


def _is_recs_marker(path: Path, errors: list[str]) -> bool:
    try:
        with path.open() as file:
            value = json.loads(file.readline())
    except OSError as error:
        errors.append(f'{path}: {error}')
        return False
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(value, dict) and value.get('type') == 'header'


_PHOTO_EXTENSIONS = [
    '.3fr',
    '.arw',
    '.cr2',
    '.cr3',
    '.crw',
    '.dng',
    '.erf',
    '.fff',
    '.gpr',
    '.heic',
    '.heif',
    '.iiq',
    '.jpeg',
    '.jpg',
    '.kdc',
    '.mef',
    '.mos',
    '.mrw',
    '.nef',
    '.nrw',
    '.orf',
    '.pef',
    '.png',
    '.raf',
    '.raw',
    '.rwl',
    '.rw2',
    '.sr2',
    '.srw',
    '.srf',
    '.tif',
    '.tiff',
    '.x3f',
]
