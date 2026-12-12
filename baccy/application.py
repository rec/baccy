import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from pydantic import PrivateAttr
from reccy.protocol import ipc, rpc
from reccy.reccy import Reccy, ReccyStatus
from reccy.services import models, spec

from .models import BackupSummary, RecognizedSource
from .notifications import notify, notify_failures

BACCY_SERVICE = spec.load(Path(__file__).with_name('service.toml'))
_LOGGER = logging.getLogger(__name__)


class BaccyStatus(ReccyStatus):
    summary: BackupSummary | None = None
    executable: str = ''


class Application(Reccy):
    name = 'baccy'
    daemon_module = 'baccy'
    service_spec = BACCY_SERVICE
    status_model = BaccyStatus

    _summary: BackupSummary | None = PrivateAttr(default=None)
    _notified_failures: set[tuple[str, str | None, str | None]] = PrivateAttr(
        default_factory=set
    )
    _recognized_sources: dict[str, RecognizedSource] = PrivateAttr(default_factory=dict)
    _recognized_machines: set[str] = PrivateAttr(default_factory=set)
    _pending_completions: set[str] = PrivateAttr(default_factory=set)
    _sync_requested: threading.Event = PrivateAttr(default_factory=threading.Event)
    _previous_service: models.DaemonMetadata | None = PrivateAttr(default=None)
    _installed_executable: Path | None = PrivateAttr(default=None)

    @property
    def installed_executable(self) -> Path | None:
        return self._installed_executable

    @property
    def sync_requested(self) -> threading.Event:
        return self._sync_requested

    def service_metadata(
        self, daemon_argv: list[str], executable: Path | None = None
    ) -> models.DaemonMetadata:
        return (
            super()
            .service_metadata(daemon_argv)
            .model_copy(update={'executable': executable})
        )

    def install_service(self, daemon_argv: list[str], *, manual: bool = False) -> None:
        executable = _install_service_release(self.paths.home)
        controller = self.service_controller()
        if self.paths.metadata.exists():
            self._previous_service = models.DaemonMetadata.model_validate_json(
                self.paths.metadata.read_text()
            )
        else:
            self._previous_service = None
        was_running = controller.status().running
        if was_running:
            controller.stop()
        try:
            controller.install(
                self.service_metadata(daemon_argv, executable), manual=manual
            )
        except (
            OSError,
            ValueError,
            subprocess.SubprocessError,
            KeyboardInterrupt,
        ) as error:
            if self._previous_service is not None and was_running:
                try:
                    controller.start()
                except (OSError, subprocess.SubprocessError) as rollback_error:
                    error.add_note(
                        f'Could not restart previous service: {rollback_error}'
                    )
            raise
        self._installed_executable = executable

    def rollback_service(self) -> None:
        controller = self.service_controller()
        if self._previous_service is not None:
            if controller.status().installed:
                controller.stop()
            controller.install(self._previous_service)
            self._installed_executable = self._previous_service.executable
        else:
            controller.uninstall()
            self._installed_executable = None

    def prune_releases(self) -> None:
        release_root = (
            self.paths.home / 'Library' / 'Application Support' / 'baccy' / 'releases'
        )
        retained = {
            path.parent.parent.parent
            for path in (
                self._installed_executable,
                self._previous_service.executable if self._previous_service else None,
            )
            if path is not None
        }
        for release in release_root.iterdir():
            if (
                release.is_dir()
                and not release.is_symlink()
                and release.name.isdecimal()
                and release not in retained
            ):
                shutil.rmtree(release)

    def record_recognized_sources(
        self, sources: list[RecognizedSource], *, network_only: bool = False
    ) -> None:
        recognized = {source.source: source for source in sources}
        for source in recognized.values():
            if source.source not in self._recognized_sources:
                if source.kind != 'machine':
                    notify(f'Recognized {source.kind} {source.label}; starting backup.')
                _LOGGER.info(
                    'recognized %s %s; starting backup', source.kind, source.label
                )
                self._pending_completions.add(source.source)
        if network_only:
            recognized.update(
                {k: v for k, v in self._recognized_sources.items() if v.kind == 'disk'}
            )
        self._pending_completions.intersection_update(recognized)
        self._recognized_sources = recognized

    def record_recognized_machines(self, machines: list[RecognizedSource]) -> None:
        for machine in machines:
            if machine.source not in self._recognized_machines:
                _LOGGER.info('recognized machine %s', machine.label)
        self._recognized_machines = {m.source for m in machines}

    def record_summary(
        self, summary: BackupSummary, *, pass_kind: str = 'backup'
    ) -> None:
        self._summary = summary
        failures = [result for result in summary.results if result.status == 'failed']
        fingerprints = {
            (
                result.source,
                result.relative_path.as_posix() if result.relative_path else None,
                result.detail,
            )
            for result in failures
        }
        if new_failures := fingerprints - self._notified_failures:
            notify_failures(
                [
                    result
                    for result in failures
                    if (
                        result.source,
                        result.relative_path.as_posix()
                        if result.relative_path
                        else None,
                        result.detail,
                    )
                    in new_failures
                ]
            )
        if pass_kind != 'backup':
            fingerprints.update(
                f
                for f in self._notified_failures
                if pass_kind == 'sync' or not f[0].startswith('network-')
            )
        self._notified_failures = fingerprints
        completed: set[str] = set()
        incomplete = {
            result.source
            for result in summary.results
            if result.status in {'failed', 'unavailable', 'deferred'}
        }
        if pass_kind == 'sync' or 'watch' in incomplete:
            self.publish_status()
            return
        for source in sorted(self._pending_completions - incomplete):
            if (recognized := self._recognized_sources.get(source)) is not None:
                if pass_kind == 'network' and recognized.kind != 'machine':
                    continue
                notify(f'Backup complete for {recognized.kind} {recognized.label}.')
                _LOGGER.info(
                    'backup complete for %s %s', recognized.kind, recognized.label
                )
                completed.add(source)
        self._pending_completions.difference_update(completed)
        self.publish_status()

    def rpc_command(
        self, request: rpc.Request, cancelled: threading.Event | None = None
    ) -> rpc.Result:
        if request.command == 'sync':
            self._sync_requested.set()
            return {'scheduled': True}
        return ipc.Error(type='error', message=f'unknown command {request.command}')

    def status_snapshot(self) -> BaccyStatus:
        return BaccyStatus(
            running=self._started,
            errors=self._errors.copy(),
            summary=self._summary,
            executable=sys.executable,
        )


class DaemonApplication(Application):
    rpc_enabled = True

    def on_started(self) -> None:
        if not _HOMEBREW_BIN.is_dir():
            return
        paths = os.environ.get('PATH', '').split(os.pathsep)
        if str(_HOMEBREW_BIN) not in paths:
            os.environ['PATH'] = os.pathsep.join([str(_HOMEBREW_BIN), *paths])


def _install_service_release(home: Path) -> Path:
    release_root = home / 'Library' / 'Application Support' / 'baccy' / 'releases'
    release = release_root / str(time.time_ns())
    environment = release / 'venv'
    executable = environment / 'bin' / 'python'
    project_root = Path(__file__).parents[1]
    reccy_root = project_root.parent / 'reccy'
    release_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary_directory:
        wheels = Path(temporary_directory)
        subprocess.run(
            ['uv', 'build', '--wheel', '--out-dir', str(wheels), str(reccy_root)],
            check=True,
        )
        subprocess.run(
            ['uv', 'build', '--wheel', '--out-dir', str(wheels), str(project_root)],
            check=True,
        )
        subprocess.run(
            [
                'uv',
                'venv',
                '--no-project',
                '--python',
                sys.executable,
                str(environment),
            ],
            check=True,
        )
        subprocess.run(
            [
                'uv',
                'pip',
                'install',
                '--python',
                str(executable),
                '--no-sources',
                *(str(path) for path in wheels.glob('*.whl')),
            ],
            check=True,
        )
    return executable


_HOMEBREW_BIN = Path('/opt/homebrew/bin')
