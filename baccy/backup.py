from __future__ import annotations

import errno
import fcntl
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import TextIO

from . import models
from .catalog import Catalog
from .copy import copy_candidate, preview_candidate
from .discovery import discover_removable_sources, resolve_sources
from .network import NetworkDiscovery, NetworkRecsSource, backup_network_source
from .scan import scan
from .upload import publish_sessions


def run_backup(
    settings: models.Settings,
    dry_run: bool = False,
    network: NetworkDiscovery | None = None,
    network_only: bool = False,
    recognize: Callable[[list[models.RecognizedSource]], None] | None = None,
    recognize_machines: Callable[[list[models.RecognizedSource]], None] | None = None,
    on_write: Callable[[models.FileResult], None] | None = None,
) -> models.BackupSummary:
    _validate_config_roots(settings)
    resolved, unavailable = resolve_sources([] if network_only else settings.sources)
    if settings.discover_removable and not network_only:
        removable = discover_removable_sources(settings.backup_root, resolved)
        resolved.extend(removable)
    else:
        removable = []
    _validate_roots(settings.backup_root, resolved)
    discovery = NetworkDiscovery() if network is None else network
    discovery.verbose = settings.verbose
    network_sources = discovery.discover()
    network_sources = [
        s.model_copy(update={'extra_roots': settings.network_paths.get(s.mac, [])})
        for s in network_sources
    ]
    if recognize_machines is not None:
        recognize_machines(
            [
                models.RecognizedSource(
                    source=machine.name, label=machine.host, kind='machine'
                )
                for machine in discovery.new_machines
            ]
        )
    if recognize is not None:
        recognize(
            [
                models.RecognizedSource(
                    source=source.source.name,
                    label=(
                        source.source.expected_name or source.root.name
                        if isinstance(source.source, models.VolumeSource)
                        else source.root.name
                    ),
                    kind='disk',
                )
                for source in removable
            ]
            + [
                models.RecognizedSource(
                    source=source.name, label=source.host, kind='machine'
                )
                for source in network_sources
            ]
        )
    if (
        network_only
        and not network_sources
        and not discovery.probe_failures
        and not discovery.unavailable_sources
    ):
        return models.BackupSummary.from_results([])
    if dry_run:
        return _run_candidates(
            settings,
            resolved,
            unavailable,
            network_sources,
            discovery,
            dry_run=True,
            on_write=on_write,
        )
    with (
        BackupLock(
            settings.backup_root, stop=discovery.stopping, wait=True, publication=True
        ),
        BackupLock(settings.backup_root, stop=discovery.stopping, wait=True) as lock,
    ):
        if (settings.backup_root / 'rename-progress.json').exists():
            return models.BackupSummary.from_results(
                [
                    models.FileResult(
                        source='rename',
                        status='failed',
                        detail='a rename is pending; rerun the original rename command',
                    )
                ]
            )
        return _run_candidates(
            settings,
            resolved,
            unavailable,
            network_sources,
            discovery,
            dry_run=False,
            on_write=on_write,
            lock=lock,
        )


def _run_candidates(
    settings: models.Settings,
    resolved: list[models.ResolvedSource],
    unavailable: list[models.Source],
    network_sources: list[NetworkRecsSource],
    network: NetworkDiscovery,
    dry_run: bool,
    on_write: Callable[[models.FileResult], None] | None,
    lock: BackupLock | None = None,
) -> models.BackupSummary:
    results: list[models.FileResult] = []
    for source in unavailable:
        results.append(models.FileResult(source=source.name, status='unavailable'))
    for source in getattr(network, 'unavailable_sources', []):
        results.append(
            models.FileResult(
                source=source.name,
                status='unavailable',
                detail='network host disappeared',
            )
        )
    for machine, detail in getattr(network, 'probe_failures', []):
        results.append(
            models.FileResult(
                source=machine.name,
                status='diagnostic',
                detail=f'SSH probe of {machine.host} failed: {detail}',
            )
        )
    catalog = Catalog(settings.backup_root, lock.without_archive_lock if lock else None)
    with catalog.without_archive_lock():
        candidates = [
            candidate.model_copy(update={'project': _project_name(candidate)})
            for source in resolved
            for candidate in scan(source)
        ]
    if not dry_run:
        catalog.compact_if_needed()
    storage_exhausted = False
    for candidate in candidates:
        if network.stopping.is_set():
            break
        try:
            result = (
                preview_candidate(
                    candidate,
                    settings.backup_root,
                    catalog,
                    settings.stability_seconds,
                )
                if dry_run
                else copy_candidate(
                    candidate,
                    settings.backup_root,
                    catalog,
                    settings.stability_seconds,
                )
            )
        except OSError as error:
            result = models.FileResult(
                source=candidate.source.source.name,
                relative_path=candidate.relative_path,
                status='failed',
                detail=str(error),
            )
            if not dry_run and error.errno not in {errno.ENOSPC, errno.EROFS}:
                catalog.append(
                    {
                        'source': candidate.source.source.name,
                        'relative_path': candidate.relative_path.as_posix(),
                        'result': 'failed',
                        'detail': str(error),
                    }
                )
            results.append(result)
            if error.errno in {errno.ENOSPC, errno.EROFS}:
                storage_exhausted = True
                break
        else:
            results.append(result)
        if result.status == 'deferred' and not dry_run:
            catalog.append_deferred(
                result.source, candidate.relative_path, result.detail
            )
    if storage_exhausted:
        return models.BackupSummary.from_results(results, discovered=len(candidates))
    network_results: list[models.FileResult] = []
    for source in network_sources:
        if network.stopping.is_set():
            break
        network_results.extend(
            backup_network_source(
                source,
                settings.backup_root,
                catalog,
                dry_run,
                recording_tracks_allowed=settings.recording_tracks_allowed,
                stop=network.stopping,
            )
        )
    for result in network_results:
        results.append(result)
        if (
            result.status == 'deferred'
            and result.relative_path is not None
            and not dry_run
        ):
            catalog.append_deferred(result.source, result.relative_path, result.detail)
    publication = (
        []
        if network.stopping.is_set() or not settings.uploads
        else publish_sessions(
            _upload_sources(settings.backup_root),
            settings,
            dry_run,
            on_write=on_write,
            catalog=catalog,
            stop=network.stopping,
        )
    )
    for result in publication:
        results.append(result)
        if (
            result.status == 'deferred'
            and result.relative_path is not None
            and not dry_run
        ):
            catalog.append_upload_deferred(
                result.source, result.relative_path, result.detail
            )
    return models.BackupSummary.from_results(
        results,
        discovered=len(candidates)
        + sum(result.relative_path is not None for result in network_results),
    )


def _upload_sources(root: Path) -> list[models.ResolvedSource]:
    return [
        models.ResolvedSource(
            source=models.PathSource(kind='path', name='audio', path=root / 'audio'),
            root=root / 'audio',
        ),
    ]


def _project_name(candidate: models.Candidate) -> str | None:
    for parent in candidate.path.parents:
        if not parent.is_relative_to(candidate.source.root):
            break
        if (parent / 'session-record.jsonl').is_file():
            relative_session = parent.relative_to(candidate.source.root)
            return relative_session.parts[0] if relative_session.parts else None
    return None


class BackupLock:
    def __init__(
        self,
        backup_root: Path,
        *,
        wait: bool = False,
        publication: bool = False,
        stop: Event | None = None,
    ) -> None:
        self.path = backup_root / ('.publish.lock' if publication else '.lock')
        self.wait = wait
        self.stop = stop
        self.file: TextIO | None = None

    def __enter__(self) -> BackupLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open('a')
        try:
            self._acquire(self.file.fileno())
        except (OSError, RuntimeError) as error:
            self.file.close()
            self.file = None
            if isinstance(error, BlockingIOError):
                raise RuntimeError(
                    f'backup root is already locked: {self.path}'
                ) from error
            raise
        return self

    def _acquire(self, descriptor: int) -> None:
        if self.stop is None or not self.wait:
            fcntl.flock(
                descriptor,
                fcntl.LOCK_EX if self.wait else fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
            return
        while not self.stop.is_set():
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                self.stop.wait(0.1)
        raise RuntimeError('backup stopped while waiting for archive lock')

    @contextmanager
    def without_archive_lock(self) -> Generator[None]:
        assert self.file is not None
        descriptor = self.file.fileno()
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        try:
            yield
        finally:
            self._acquire(descriptor)
            if (self.path.parent / 'rename-progress.json').exists():
                raise ValueError(
                    'a rename is pending; rerun the original rename command'
                )

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if file := self.file:
            fcntl.flock(file.fileno(), fcntl.LOCK_UN)
            file.close()


def _validate_roots(backup_root: Path, sources: list[models.ResolvedSource]) -> None:
    destination = backup_root.resolve()
    roots = [source.root.resolve() for source in sources]
    for root in roots:
        if destination.is_relative_to(root) or root.is_relative_to(destination):
            raise ValueError('backup root and source roots must not overlap')
    for index, root in enumerate(roots):
        if any(
            root.is_relative_to(other) or other.is_relative_to(root)
            for other in roots[:index]
        ):
            raise ValueError('source roots must not overlap')


def _validate_config_roots(settings: models.Settings) -> None:
    sources = [
        models.ResolvedSource(source=source, root=source.path)
        for source in settings.sources
        if isinstance(source, models.PathSource)
    ]
    _validate_roots(settings.backup_root, sources)
