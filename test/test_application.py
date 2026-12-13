import logging
import os
import plistlib
import subprocess
from pathlib import Path

import pytest
from reccy.protocol import rpc
from reccy.services import models, renderers

from baccy.application import (
    BACCY_SERVICE,
    Application,
    DaemonApplication,
    _install_service_release,
)
from baccy.models import BackupSummary, FileResult, RecognizedSource


def test_application_schedules_sync_request(tmp_path: Path) -> None:
    application = DaemonApplication(home=tmp_path, platform=models.Platform.macos)

    assert application.rpc_command(rpc.Request(command='sync')) == {'scheduled': True}
    assert application.sync_requested.is_set()


def test_daemon_adds_homebrew_to_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    homebrew = tmp_path / 'homebrew'
    homebrew.mkdir()
    monkeypatch.setattr('baccy.application._HOMEBREW_BIN', homebrew)
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    application = DaemonApplication(home=tmp_path, platform=models.Platform.macos)

    application.on_started()

    assert os.environ['PATH'] == f'{homebrew}:/usr/bin:/bin'


def test_application_renders_launch_agent(tmp_path: Path) -> None:
    application = Application(home=tmp_path, platform=models.Platform.macos)
    metadata = application.service_metadata(['watch', '--config', '/tmp/baccy.toml'])

    definition = renderers.macos_launch_agent(
        metadata, application.paths, BACCY_SERVICE
    )
    plist = plistlib.loads(definition.content.encode())

    assert definition.path == tmp_path / 'Library/LaunchAgents/com.swirly.baccy.plist'
    assert plist['Label'] == 'com.swirly.baccy'
    assert plist['RunAtLoad'] is True
    assert plist['KeepAlive'] is True
    assert plist['ProgramArguments'][-3:] == ['watch', '--config', '/tmp/baccy.toml']


def test_application_renders_launch_agent_with_release_interpreter(
    tmp_path: Path,
) -> None:
    application = Application(home=tmp_path, platform=models.Platform.macos)
    executable = tmp_path / 'release' / 'venv' / 'bin' / 'python'
    metadata = application.service_metadata(['watch'], executable)

    definition = renderers.macos_launch_agent(
        metadata, application.paths, BACCY_SERVICE
    )
    plist = plistlib.loads(definition.content.encode())

    assert plist['ProgramArguments'][0] == str(executable)


def test_install_service_release_builds_isolated_wheels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        if command[1] == 'build':
            wheels = Path(command[command.index('--out-dir') + 1])
            wheels.mkdir(exist_ok=True)
            name = 'reccy' if command[-1].endswith('/reccy') else 'baccy'
            (wheels / f'{name}-0.1.0-py3-none-any.whl').touch()
        elif command[1] == 'venv':
            executable = Path(command[-1]) / 'bin' / 'python'
            executable.parent.mkdir(parents=True)
            executable.touch()
        return subprocess.CompletedProcess(command, 0, b'', b'')

    monkeypatch.setattr('baccy.application.subprocess.run', run)
    monkeypatch.setattr('baccy.application.time.time_ns', lambda: 123)

    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    executable = _install_service_release(tmp_path)

    assert executable == (
        tmp_path
        / 'Library'
        / 'Application Support'
        / 'baccy'
        / 'releases'
        / '123'
        / 'venv'
        / 'bin'
        / 'python'
    )
    assert [command[1] for command in commands] == ['build', 'build', 'venv', 'pip']
    assert Path(commands[0][-1]) == Path(__file__).parents[2] / 'reccy'
    assert Path(commands[1][-1]) == Path(__file__).parents[1]
    assert commands[-1][2] == 'install'
    assert '--no-sources' in commands[-1]


@pytest.mark.parametrize('manual', [False, True])
def test_failed_replacement_restores_previous_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool
) -> None:
    application = Application(home=tmp_path, platform=models.Platform.macos)
    old_executable = tmp_path / 'old' / 'venv' / 'bin' / 'python'
    new_executable = tmp_path / 'new' / 'venv' / 'bin' / 'python'
    previous = application.service_metadata(
        ['--config', 'old.toml', 'watch'], old_executable
    )
    application.paths.metadata.parent.mkdir(parents=True)
    application.paths.metadata.write_text(previous.model_dump_json())
    calls: list[str] = []
    install_modes: list[bool] = []

    class Controller:
        def status(self) -> models.StatusResult:
            return models.StatusResult(installed=True, running=True)

        def stop(self) -> None:
            calls.append('stop')

        def install(
            self, metadata: models.DaemonMetadata, *, manual: bool = False
        ) -> None:
            calls.append(str(metadata.executable))
            install_modes.append(manual)

    monkeypatch.setattr(
        'baccy.application._install_service_release', lambda home: new_executable
    )
    monkeypatch.setattr(Application, 'service_controller', lambda self: Controller())

    application.install_service(['--config', 'new.toml', 'watch'], manual=manual)
    application.rollback_service()

    assert calls == ['stop', str(new_executable), 'stop', str(old_executable)]
    assert install_modes == [manual, False]


def test_release_pruning_retains_current_and_previous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = Application(home=tmp_path, platform=models.Platform.macos)
    root = tmp_path / 'Library' / 'Application Support' / 'baccy' / 'releases'
    for name in ('1', '2', '3', 'manual'):
        (root / name).mkdir(parents=True)
    application._installed_executable = root / '3' / 'venv' / 'bin' / 'python'
    application._previous_service = application.service_metadata(
        ['watch'], root / '2' / 'venv' / 'bin' / 'python'
    )

    application.prune_releases()

    assert sorted(path.name for path in root.iterdir()) == ['2', '3', 'manual']


def test_application_persists_last_backup_summary(tmp_path: Path) -> None:
    application = Application(home=tmp_path, platform=models.Platform.macos)
    application.start()
    try:
        application.record_summary(BackupSummary(copied=3))
        assert application.status_snapshot().summary == BackupSummary(copied=3)
    finally:
        application.close()


def test_application_notifies_each_new_failure_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications: list[list[FileResult]] = []
    monkeypatch.setattr('baccy.application.notify_failures', notifications.append)
    application = Application(home=tmp_path, platform=models.Platform.macos)
    failure = FileResult(source='source', status='failed', detail='disk full')
    application.start()
    try:
        application.record_summary(BackupSummary(failed=1, results=[failure]))
        application.record_summary(BackupSummary(failed=1, results=[failure]))
        application.record_summary(BackupSummary())
        application.record_summary(BackupSummary(failed=1, results=[failure]))
    finally:
        application.close()

    assert notifications == [[failure], [failure]]


def test_application_notifies_recognized_disk_and_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications: list[str] = []
    monkeypatch.setattr('baccy.application.notify', notifications.append)
    application = Application(home=tmp_path, platform=models.Platform.macos)
    source = RecognizedSource(source='disk-aabb', label='studio', kind='disk')
    application.start()
    try:
        application.record_recognized_sources([source])
        application.record_summary(BackupSummary(), pass_kind='sync')
        application.record_recognized_sources([], network_only=True)
        application.record_summary(BackupSummary(), pass_kind='network')
        assert len(notifications) == 1
        application.record_recognized_sources([source])
        application.record_summary(BackupSummary())
    finally:
        application.close()

    assert notifications == [
        'Recognized disk studio; starting backup.',
        'Backup complete for disk studio.',
    ]


def test_application_waits_for_success_before_notifying_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    notifications: list[str] = []
    monkeypatch.setattr('baccy.application.notify', notifications.append)
    caplog.set_level(logging.INFO, logger='baccy.application')
    application = Application(home=tmp_path, platform=models.Platform.macos)
    source = RecognizedSource(source='studio', label='studio.local', kind='machine')
    application.start()
    try:
        application.record_recognized_sources([source])
        application.record_summary(
            BackupSummary(
                failed=1,
                results=[FileResult(source='studio', status='failed')],
            )
        )
        application.record_summary(BackupSummary())
    finally:
        application.close()

    assert notifications == ['Backup complete for machine studio.local.']
    assert caplog.text.count('recognized machine studio.local; starting backup') == 1


def test_application_logs_new_ssh_machine_without_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    notifications: list[str] = []
    monkeypatch.setattr('baccy.application.notify', notifications.append)
    caplog.set_level(logging.INFO, logger='baccy.application')
    application = Application(home=tmp_path, platform=models.Platform.macos)
    machine = RecognizedSource(
        source='network-aabb', label='studio.local', kind='machine'
    )

    application.record_recognized_machines([machine])
    application.record_recognized_machines([machine])

    assert notifications == []
    assert caplog.text.count('recognized machine studio.local') == 1
