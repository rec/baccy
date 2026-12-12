import hashlib
import json
import logging
import os
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from itertools import chain
from pathlib import Path, PurePosixPath
from threading import Event

from botocore.exceptions import BotoCoreError, ClientError

from . import models, transport, upload_plan
from .catalog import Catalog
from .copy import sha256, write_stream
from .match import MatchExpression
from .recs import open_session_file

_COMMAND_TIMEOUT_SECONDS = 4 * 60 * 60
_LOGGER = logging.getLogger(__name__)


def publish_sessions(
    sources: list[models.ResolvedSource],
    settings: models.Settings,
    dry_run: bool,
    sync: bool = False,
    directories: list[Path] | None = None,
    on_write: Callable[[models.FileResult], None] | None = None,
    catalog: Catalog | None = None,
    on_scan: Callable[[int], None] | None = None,
    verify: bool = False,
    stop: Event | None = None,
) -> list[models.FileResult]:
    if catalog is None:
        catalog = Catalog(settings.backup_root)
    if not dry_run:
        catalog.compact_if_needed()
    results: list[models.FileResult] = []
    expressions = {rule.name: MatchExpression(rule.match) for rule in settings.uploads}
    remote_targets: dict[str, dict[str, int]] = {}
    artifacts: list[upload_plan.ArtifactPlan] = []
    incomplete_projects: set[str] = set()
    scanned = 0
    for source in sources:
        with catalog.without_archive_lock():
            journals = sorted(source.root.glob('**/session-record.jsonl'))
        for journal in journals:
            if stop is not None and stop.is_set():
                return results
            relative_session = journal.parent.relative_to(source.root)
            if not relative_session.parts:
                continue
            project_root = source.root / relative_session.parts[0]
            if directories is not None and not any(
                project_root.is_relative_to(d) or d.is_relative_to(project_root)
                for d in directories
            ):
                continue
            scanned += 1
            if on_scan is not None:
                on_scan(scanned)
            project_name = relative_session.parts[0]
            plans, failures = _publish_session(
                source.source.name,
                journal.parent,
                relative_session,
                project_name,
                settings,
                expressions,
                catalog,
                dry_run,
            )
            artifacts.extend(plans)
            if failures:
                incomplete_projects.add(project_name)
            results.extend(failures)
    upload_plan.retain_sources(artifacts)
    with catalog.without_archive_lock():
        pages = [
            (page, landing_page.upload)
            for landing_page in settings.landing_pages
            for page in upload_plan._landing_page_plans(
                artifacts, landing_page, settings
            )
        ]
    destinations = {p.destination for p in artifacts}
    destinations.update(p.destination for p, _ in pages)
    identities = {d: upload_plan._destination_identity(d) for d in destinations}
    targets = Counter(
        (identities[p.destination], p.target.as_posix())
        for p in chain(artifacts, (v for v, _ in pages))
    )
    incomplete_audio: set[tuple[str, str, PurePosixPath]] = set()
    selected_groups: set[tuple[str, str, PurePosixPath]] = set()
    for plan in artifacts:
        if stop is not None and stop.is_set():
            return results
        group = (plan.project, plan.rule.name, plan.target.parent)
        if directories is not None and not any(
            plan.session_root.is_relative_to(d) for d in directories
        ):
            incomplete_audio.add(group)
            continue
        selected_groups.add(group)
        key = (
            identities[plan.destination],
            plan.target.as_posix(),
        )
        if targets[key] > 1:
            results.append(
                models.FileResult(
                    source=plan.project,
                    relative_path=Path(plan.target),
                    status='deferred',
                    destination=_display_destination(plan.destination),
                    detail='upload target collides with another artifact',
                )
            )
            incomplete_audio.add(group)
            continue
        try:
            outcome = _materialize_and_upload(
                plan,
                key[0],
                catalog,
                dry_run,
                sync,
                remote_targets,
                on_write,
                verify,
            )
            results.extend(outcome)
            if any(
                result.status not in {'uploaded', 'unchanged', 'would_upload'}
                for result in outcome
            ):
                incomplete_audio.add(group)
        except (
            BotoCoreError,
            ClientError,
            OSError,
            subprocess.SubprocessError,
        ) as error:
            results.extend(
                _record_failure(
                    catalog, plan.project, Path(plan.target), str(error), dry_run
                )
            )
            incomplete_audio.add(group)
    for plan, upload_name in pages:
        if stop is not None and stop.is_set():
            return results
        if (plan.project, upload_name, plan.target.parent) not in selected_groups:
            continue
        key = (
            identities[plan.destination],
            plan.target.as_posix(),
        )
        if targets[key] > 1:
            results.append(
                _landing_page_result(
                    plan, 'deferred', 'upload target collides with another artifact'
                )
            )
            continue
        if (
            plan.project in incomplete_projects
            or (plan.project, upload_name, plan.target.parent) in incomplete_audio
        ):
            results.append(
                _landing_page_result(
                    plan, 'deferred', 'linked audio upload is incomplete'
                )
            )
            continue
        try:
            results.extend(
                _materialize_and_upload_landing_page(
                    plan,
                    key[0],
                    catalog,
                    dry_run,
                    sync,
                    remote_targets,
                    on_write,
                    verify,
                )
            )
        except (
            BotoCoreError,
            ClientError,
            OSError,
            subprocess.SubprocessError,
        ) as error:
            results.append(_landing_page_result(plan, 'failed', str(error)))
    return results


def _publish_session(
    source_name: str,
    session_root: Path,
    relative_session: Path,
    project_name: str,
    settings: models.Settings,
    expressions: dict[str, MatchExpression],
    catalog: Catalog,
    dry_run: bool,
) -> tuple[list[upload_plan.ArtifactPlan], list[models.FileResult]]:
    try:
        with catalog.without_archive_lock():
            segments = upload_plan._completed_segments(
                session_root / 'session-record.jsonl'
            )
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
        return [], _record_failure(
            catalog,
            project_name,
            Path(source_name) / relative_session / 'session-record.jsonl',
            str(error),
            dry_run,
        )
    missing = [
        models.FileResult(
            source=project_name,
            relative_path=relative_session / segment.path,
            status='failed',
            detail='completed source backup is missing',
        )
        for segment in segments
        if not (session_root / segment.path).is_file()
    ]
    if missing:
        return [], missing
    with catalog.without_archive_lock():
        return upload_plan._artifact_plans(
            segments,
            source_name,
            session_root,
            relative_session,
            project_name,
            settings,
            expressions,
        )


def _materialize_and_upload_landing_page(
    plan: upload_plan.LandingPagePlan,
    destination_id: str,
    catalog: Catalog,
    dry_run: bool,
    sync: bool,
    remote_targets: dict[str, dict[str, int]],
    on_write: Callable[[models.FileResult], None] | None,
    verify: bool,
) -> list[models.FileResult]:
    if not plan.identity:
        return [_landing_page_result(plan, 'failed', plan.content)]
    if dry_run:
        return [_landing_page_result(plan, 'would_upload')]
    if sync:
        with catalog.without_archive_lock():
            if destination_id not in remote_targets:
                remote_targets[destination_id] = transport.remote_targets(
                    plan.destination
                )
            remote_size = remote_targets[destination_id].get(plan.target.as_posix())
            metadata_matches = remote_size == len(plan.content.encode()) and (
                not isinstance(plan.destination, models.S3Destination)
                or transport.remote_s3_identity(plan.destination, plan.target)
                == plan.identity
            )
            if metadata_matches and verify:
                metadata_matches = transport.remote_hash(
                    plan.destination, plan.target
                ) == (hashlib.sha256(plan.content.encode()).hexdigest())
        if metadata_matches:
            return [_landing_page_result(plan, 'unchanged')]
    elif (
        record := catalog.latest_target(destination_id, plan.target.as_posix())
    ) and record.get('relative_path') == plan.identity:
        return [_landing_page_result(plan, 'unchanged')]
    if on_write is not None:
        on_write(_landing_page_result(plan, 'writing'))
    path = _materialize_landing_page(plan, catalog.path.parent)
    try:
        with catalog.without_archive_lock():
            uploaded = transport.upload(plan, path)
            if verify and transport.remote_hash(
                plan.destination, plan.target
            ) != sha256(path):
                raise OSError('uploaded page checksum mismatch')
    except (BotoCoreError, ClientError, OSError, subprocess.SubprocessError) as error:
        return [_landing_page_result(plan, 'failed', str(error))]
    if sync:
        remote_targets[destination_id][plan.target.as_posix()] = path.stat().st_size
    if uploaded:
        try:
            catalog.append(
                {
                    'operation': 'landing_page',
                    'source': plan.project,
                    'relative_path': plan.identity,
                    'result': 'uploaded',
                    'destination': destination_id,
                    'target': plan.target.as_posix(),
                    'artifact_size': path.stat().st_size,
                }
            )
        except OSError as error:
            return [
                _landing_page_result(
                    plan,
                    'failed',
                    f'remote page is present but local catalog update failed: {error}',
                )
            ]
        return [_landing_page_result(plan, 'uploaded')]
    return [_landing_page_result(plan, 'unchanged')]


def _landing_page_result(
    plan: upload_plan.LandingPagePlan, status: str, detail: str | None = None
) -> models.FileResult:
    return models.FileResult(
        source=plan.project,
        relative_path=Path(plan.target),
        status=status,
        destination=_display_destination(plan.destination),
        detail=detail,
    )


def _materialize_landing_page(
    plan: upload_plan.LandingPagePlan, backup_root: Path
) -> Path:
    output = backup_root / 'artifacts' / plan.identity / 'index.html'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(plan.content)
    return output


def _materialize_and_upload(
    plan: upload_plan.ArtifactPlan,
    destination_id: str,
    catalog: Catalog,
    dry_run: bool,
    sync: bool,
    remote_targets: dict[str, dict[str, int]],
    on_write: Callable[[models.FileResult], None] | None,
    verify: bool,
) -> list[models.FileResult]:
    record = catalog.latest_target(destination_id, plan.target.as_posix())
    revision = upload_plan.source_revision(plan)
    if not sync or (verify and not dry_run):
        plan = upload_plan.identify(plan, revision, record, catalog)
    if dry_run:
        return [
            models.FileResult(
                source=plan.project,
                relative_path=Path(plan.target),
                status='would_upload',
                destination=_display_destination(plan.destination),
            )
        ]
    metadata_matches = False
    if sync:
        if destination_id not in remote_targets:
            with catalog.without_archive_lock():
                remote_targets[destination_id] = transport.remote_targets(
                    plan.destination
                )
        targets = remote_targets[destination_id]

        expected_size = (
            revision[2]
            if plan.rule.encoding.format == 'source'
            else record.get('artifact_size')
            if record is not None
            else None
        )
        remote_size = targets.get(plan.target.as_posix())
        metadata_matches = remote_size is not None and (
            remote_size == expected_size
            if isinstance(expected_size, int)
            else remote_size > 0
        )
        if metadata_matches and record is not None:
            if record.get('source_revision') != revision:
                metadata_matches = False
            else:
                if not plan.source_hash:
                    plan = upload_plan.identify(plan, revision, record, catalog)
                metadata_matches = plan.identity == record.get('relative_path')
        if (
            metadata_matches
            and isinstance(plan.destination, models.S3Destination)
            and (record is not None)
        ):
            with catalog.without_archive_lock():
                metadata_matches = transport.remote_s3_identity(
                    plan.destination, plan.target
                ) == record.get('relative_path')
        if metadata_matches and not verify:
            return [
                models.FileResult(
                    source=plan.project,
                    relative_path=Path(plan.target),
                    status='unchanged',
                    destination=_display_destination(plan.destination),
                )
            ]
        if not plan.source_hash:
            plan = upload_plan.identify(plan, revision, record, catalog)
    elif record and record.get('relative_path') == plan.identity:
        return [
            models.FileResult(
                source=plan.project, relative_path=Path(plan.target), status='unchanged'
            )
        ]
    try:
        with _artifact(plan, catalog) as artifact:
            artifact_size = artifact.stat().st_size
            with catalog.without_archive_lock():
                digest = None
                if verify:
                    digest = (
                        plan.source_hash
                        if plan.rule.encoding.format == 'source'
                        else sha256(artifact)
                    )
                    if (
                        metadata_matches
                        and transport.remote_hash(plan.destination, plan.target)
                        == digest
                    ):
                        return [
                            models.FileResult(
                                source=plan.project,
                                relative_path=Path(plan.target),
                                status='unchanged',
                                destination=_display_destination(plan.destination),
                            )
                        ]
                if on_write is not None:
                    on_write(
                        models.FileResult(
                            source=plan.project,
                            relative_path=Path(plan.target),
                            status='writing',
                            destination=_display_destination(plan.destination),
                        )
                    )
                uploaded = transport.upload(plan, artifact)
                if (
                    verify
                    and transport.remote_hash(plan.destination, plan.target) != digest
                ):
                    raise OSError('uploaded audio checksum mismatch')
        if upload_plan.source_revision(plan) != revision:
            return [
                models.FileResult(
                    source=plan.project,
                    relative_path=Path(plan.target),
                    status='deferred',
                    detail='source changed during upload',
                )
            ]
    except (BotoCoreError, ClientError, OSError, subprocess.SubprocessError) as error:
        return _record_failure(
            catalog, plan.project, Path(plan.identity), str(error), dry_run
        )
    if sync:
        remote_targets[destination_id][plan.target.as_posix()] = artifact_size
    status = 'uploaded' if uploaded else 'unchanged'
    try:
        event: dict[str, object] = {
            'source': plan.project,
            'relative_path': plan.identity,
            'size': revision[2],
            'mtime_ns': revision[3],
            'source_revision': revision,
            'source_hash': plan.source_hash,
            'operation': 'upload',
            'result': status,
            'destination': destination_id,
            'target': plan.target.as_posix(),
            'artifact_size': artifact_size,
        }
        if uploaded:
            event.update(
                {'rule': plan.rule.name, 'encoding': plan.rule.encoding.model_dump()}
            )
        catalog.append(event)
    except OSError as error:
        return [
            models.FileResult(
                source=plan.project,
                relative_path=Path(plan.target),
                status='failed',
                destination=_display_destination(plan.destination),
                detail=f'remote file present; catalog update failed: {error}',
            )
        ]
    return [
        models.FileResult(
            source=plan.project,
            relative_path=Path(plan.target),
            status=status,
            destination=_display_destination(plan.destination),
        )
    ]


@contextmanager
def _artifact(plan: upload_plan.ArtifactPlan, catalog: Catalog) -> Generator[Path]:
    cached = None
    if plan.rule.encoding.format == 'flac':
        cached = catalog.path.parent / 'artifacts' / plan.identity / 'artifact.flac'
        if cached.is_file() and not cached.is_symlink():
            yield cached
            return
    # External tools reopen their inputs by name. Give them a private verified snapshot.
    with tempfile.TemporaryDirectory(dir='/tmp') as directory:
        source = plan.session_root / plan.segment.path
        snapshot = Path(directory) / source.name
        with catalog.without_archive_lock():
            with (
                open_session_file(plan.session_root, source) as stream,
                snapshot.open('xb') as output,
            ):
                digest, _ = write_stream(
                    stream, output, os.fstat(stream.fileno()).st_size
                )
            if digest != plan.source_hash:
                raise OSError(f'source changed before publication: {source}')
        yield _materialize(plan, snapshot, catalog, cached)


def _materialize(
    plan: upload_plan.ArtifactPlan, source: Path, catalog: Catalog, cached: Path | None
) -> Path:
    if plan.rule.encoding.format == 'source':
        return source
    extension = plan.rule.encoding.format
    if extension == 'mp3':
        temporary = output = source.parent / 'encoded.mp3'
        if output == source:
            temporary = output = source.parent / 'converted.mp3'
    else:
        assert cached is not None
        output = cached
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=output.parent, suffix=f'.{extension}', delete=False
        ) as file:
            temporary = Path(file.name)
    try:
        command = ['ffmpeg', '-y', '-i', str(source)]
        if extension == 'mp3':
            command.extend(['-b:a', f'{plan.rule.encoding.bitrate_kbps}k'])
        else:
            command.extend(['-c:a', 'flac'])
        command.append(str(temporary))
        with catalog.without_archive_lock():
            subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=_COMMAND_TIMEOUT_SECONDS,
            )
        if extension != 'mp3':
            temporary.replace(output)
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
        temporary.unlink(missing_ok=True)
        raise
    return output


def _display_destination(destination: models.Destination) -> str:
    if isinstance(destination, models.S3Destination):
        suffix = f'/{destination.prefix}' if destination.prefix else ''
        return f's3:{destination.bucket}{suffix}'
    return f'ssh:{destination.address}'


def _record_failure(
    catalog: Catalog, project: str, path: Path, detail: str, dry_run: bool
) -> list[models.FileResult]:
    if not dry_run:
        try:
            catalog.append(
                {
                    'operation': 'upload',
                    'source': project,
                    'relative_path': path.as_posix(),
                    'result': 'failed',
                    'detail': detail,
                }
            )
        except OSError as error:
            _LOGGER.error('could not record upload failure: %s', error)
    return [
        models.FileResult(
            source=project, relative_path=path, status='failed', detail=detail
        )
    ]
